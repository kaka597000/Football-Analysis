"""Rebuild local paired non-penalty xG inputs from pinned StatsBomb Open Data."""

import argparse
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date, datetime
from hashlib import sha1, sha256
import json
from math import fsum, isfinite, prod
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Event, Lock
from time import monotonic, sleep
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo


SOURCE = 'statsbomb_open_data'
COMMIT = '4b73468fc5b0f1950f9f66fada70ad3a4f9327cb'
TREE_FINGERPRINT = '2457a42e25de4e4b23c585d524160de3bb79650c17a6c5a8f723da220848cf97'
RAW = f'https://raw.githubusercontent.com/statsbomb/open-data/{COMMIT}/'
TREE = f'https://api.github.com/repos/statsbomb/open-data/git/trees/{COMMIT}?recursive=1'
DOCS = {
    'README.md': 'readme',
    'LICENSE.pdf': 'license',
    'doc/Open Data Events v4.0.0.pdf': 'event_specification',
    'data/competitions.json': 'competition_catalog',
}
LEAGUES = {
    2: ('eng.1', 'Premier League', 'England'),
    7: ('fra.1', 'Ligue 1', 'France'),
    9: ('ger.1', '1. Bundesliga', 'Germany'),
    11: ('esp.1', 'La Liga', 'Spain'),
    12: ('ita.1', 'Serie A', 'Italy'),
}
KEY_SEASONS = ('1415', '1516', '1617', '1718', '1819', '1920', '2021', '2122', '2223', '2324',
               '2425', '2526', '2627')
SIDES = ('home', 'away')
PERIODS = (1, 2)


def compact(record):
    return json.dumps(record, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode()


def raw_url(path):
    return RAW + quote(path)


def write_chunks(path, chunks):
    path.parent.mkdir(parents=True, exist_ok=True)
    checksum = sha256()
    temporary = None
    try:
        with NamedTemporaryFile(dir=path.parent, prefix=f'.{path.name}.', delete=False) as file:
            temporary = Path(file.name)
            for chunk in chunks:
                file.write(chunk)
                checksum.update(chunk)
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return checksum.hexdigest()


class Snapshot:
    """Read only immutable files belonging to the selected public Git snapshot."""

    def __init__(self, cache, offline):
        self.cache = cache
        self.offline = offline
        self.gate = Lock()
        self.stopped = Event()
        self.next_request = 0.0
        tree_file = cache / 'git-tree.json'
        if not tree_file.is_file():
            write_chunks(tree_file, (self.http(TREE),))
        tree = json.loads(tree_file.read_bytes())
        entries = sorted((r['path'], r['mode'], r['type'], r['sha'], r.get('size')) for r in tree['tree'])
        if tree.get('truncated') is not False or sha256(compact(entries)).hexdigest() != TREE_FINGERPRINT:
            raise ValueError('Pinned GitHub tree differs')
        self.blobs = {path: (git_sha, size) for path, _, kind, git_sha, size in entries if kind == 'blob'}

    def http(self, url):
        if self.offline:
            raise FileNotFoundError(f'Uncached pinned URL {url}')
        request = Request(url, headers={'User-Agent': 'football-possession-research/1.0'})
        for attempt in range(3):
            with self.gate:
                if self.stopped.is_set():
                    raise PermissionError('Public source denied access')
                sleep(max(0.0, self.next_request - monotonic()))
                self.next_request = monotonic() + 0.11
            delay = 2 * (attempt + 1)
            try:
                with urlopen(request, timeout=30) as response:
                    return response.read()
            except HTTPError as exc:
                if exc.code in (401, 403):
                    self.stopped.set()
                if exc.code not in (429, 502, 503, 504) or attempt == 2:
                    raise
                retry_after = exc.headers.get('Retry-After', '')
                if retry_after.isdecimal():
                    delay = int(retry_after)
            except (URLError, TimeoutError):
                if attempt == 2:
                    raise
            sleep(delay)

    def read(self, path):
        if path not in self.blobs:
            raise FileNotFoundError(f'No Git blob for {path}')
        expected, size = self.blobs[path]
        file = self.cache / path
        raw = file.read_bytes() if file.is_file() else self.http(raw_url(path))
        hasher = sha1(f'blob {len(raw)}\0'.encode())
        hasher.update(raw)
        if (hasher.hexdigest(), len(raw)) != (expected, size):
            raise ValueError(f'Pinned Git blob differs for {path}')
        if not file.is_file():
            write_chunks(file, (raw,))
        proof = {'source_url': raw_url(path), 'source_sha256': sha256(raw).hexdigest(),
                 'source_git_blob': expected, 'source_bytes': size}
        return raw, proof


@dataclass(frozen=True)
class Fixture:
    record: dict
    team_ids: tuple
    goals: tuple


def league_season(catalog, rows, meta_proof):
    competition_id, season_id = catalog['competition_id'], catalog['season_id']
    season_label = catalog['season_name']
    start, end = map(int, season_label.split('/'))
    if end != start + 1:
        raise ValueError(f'Invalid season {season_label}')
    league, competition, country = LEAGUES[competition_id]
    if (competition, country, 'male') != tuple(catalog[k] for k in
                                                ('competition_name', 'country_name', 'competition_gender')):
        raise ValueError('Unexpected competition identity')
    for raw in rows:
        if raw['competition_stage']['name'] != 'Regular Season':
            continue
        if ((raw['competition']['competition_id'], raw['season']['season_id'], raw['season']['season_name'])
                != (competition_id, season_id, season_label)):
            raise ValueError(f'Match metadata identity changed for {raw["match_id"]}')
        day = date.fromisoformat(raw['match_date'])
        ids = tuple(raw[f'{s}_team'][f'{s}_team_id'] for s in SIDES)
        names = tuple(raw[f'{s}_team'][f'{s}_team_name'] for s in SIDES)
        match_id = raw['match_id']
        goals = tuple(raw[f'{s}_score'] for s in SIDES)
        if (day.year not in (start, end) or len(set(ids)) != 2
                or any(type(number) is not int or number < 1 for number in (match_id, *ids))
                or any(not isinstance(name, str) or not name.strip() for name in names)
                or any(type(goal) is not int or goal < 0 for goal in goals)):
            raise ValueError(f'Invalid match metadata for {match_id}')
        yield Fixture({
            'source': SOURCE, 'league': league, 'season': f'{start % 100:02d}{end % 100:02d}',
            'season_label': season_label, 'source_match_id': str(match_id), 'game_date': day.isoformat(),
            'home_name': names[0], 'away_name': names[1], 'home_team_id': ids[0], 'away_team_id': ids[1],
            'source_competition_id': competition_id, 'source_season_id': season_id,
            'source_match_status': raw['match_status'],
            'metadata_source_url': meta_proof['source_url'], 'metadata_source_sha256': meta_proof['source_sha256'],
            'source_first_known_at': None, 'source_availability': 'public_archive_first_known_unverified',
        }, ids, goals)


def shot_identity(event, team_id, side, record, q, penalty):
    return {
        **{key: record[key] for key in ('source', 'league', 'season', 'source_match_id', 'game_date')},
        'team_name': record[f'{side}_name'], 'team_id': team_id, 'side': side,
        'possession_id': event['possession'], 'possession_team_id': event['possession_team']['id'],
        'period': event['period'], 'event_index': event['index'], 'event_id': event['id'],
        'shot_xg': q, 'shot_type': event['shot']['type']['name'], 'is_penalty': penalty,
    }


def read_event_stream(fixture, events):
    """Return shot primitives and diagnostics from a single full native event array."""
    if not isinstance(events, list) or not events:
        raise ValueError('Expected one nonempty event array')
    sides = dict(zip(fixture.team_ids, SIDES, strict=True))
    limits = defaultdict(list)
    scored, side_counts, penalties = Counter(), Counter(), Counter()
    periods_by_possession, owner_by_possession = {}, {}
    issues, warnings, shots = [], [], []
    seen = set()
    previous_period, previous_possession = 0, 0
    for index, event in enumerate(events, 1):
        event_id, period = event['id'], event['period']
        team = event['team']['id']
        owner, possession = event['possession_team']['id'], event['possession']
        category = event['type']['name']
        if (event['index'] != index or not isinstance(event_id, str) or not event_id or event_id in seen):
            issues.append({'reason': 'event_index_or_id_conflict', 'event_index': index})
        seen.add(event_id)
        if type(period) is not int or period not in PERIODS:
            issues.append({'reason': 'invalid_regulation_period', 'event_index': index, 'period': period})
            continue
        if period < previous_period:
            warnings.append({'reason': 'native_period_decreases', 'event_index': index, 'period': period})
        previous_period = period
        if type(team) is not int or team not in sides or type(owner) is not int or owner not in sides:
            issues.append({'reason': 'unrecognised_stream_team', 'event_index': index})
            continue
        if type(possession) is not int or possession < 1:
            issues.append({'reason': 'invalid_native_possession_id', 'event_index': index})
            continue
        if possession < previous_possession:
            warnings.append({'reason': 'native_possession_id_decreases', 'event_index': index, 'team_id': team,
                             'previous_possession_id': previous_possession, 'possession_id': possession})
        previous_possession = possession
        if owner_by_possession.setdefault(possession, owner) != owner:
            issues.append({'reason': 'native_possession_has_conflicting_owner', 'event_index': index,
                           'possession_id': possession})
        if category in ('Starting XI', 'Half Start', 'Half End'):
            limits[category, period, team].append(index)
        if category == 'Own Goal For':
            scored[team] += 1
        if category != 'Shot' or period not in PERIODS:
            continue
        shot = event['shot']
        outcome = shot['outcome']['name']
        if outcome in ('Own Goal', 'Own Goal For', 'Own Goal Against'):
            issues.append({'reason': 'own_goal_encoded_as_shot', 'event_index': index, 'side': sides[team]})
            continue
        if outcome == 'Goal':
            scored[team] += 1
        subtype = shot['type']
        is_penalty = subtype['name'] == 'Penalty'
        slot = {'event_index': index, 'event_id': event_id, 'side': sides[team], 'team_id': team,
                'possession_id': possession, 'possession_team_id': owner, 'period': period}
        if is_penalty:
            penalties[team] += 1
        else:
            side_counts[team] += 1
        if (subtype['id'] == 88) != is_penalty:
            issues.append({'reason': 'conflicting_shot_type', **slot})
        if team != owner:
            detail = {'reason': 'shooter_is_not_native_possession_team', **slot, 'is_penalty': is_penalty}
            # An independent penalty contribution does not need an attacking chain.
            (warnings if is_penalty else issues).append(detail)
        if not is_penalty:
            key = (team, possession)
            if periods_by_possession.setdefault(key, period) != period:
                issues.append({'reason': 'native_shot_possession_spans_halves', **slot})
        q = shot.get('statsbomb_xg')
        if type(q) not in (int, float) or not isfinite(q) or not 0 <= q <= 1:
            issues.append({'reason': 'missing_or_invalid_shot_xg', **slot, 'is_penalty': is_penalty})
            continue
        shots.append(shot_identity(event, team, sides[team], fixture.record, float(q), is_penalty))

    expected_markers = [('Starting XI', 1), *[(k, p) for k in ('Half Start', 'Half End') for p in PERIODS]]
    for category, period in expected_markers:
        for team in fixture.team_ids:
            markers = limits[category, period, team]
            if len(markers) != 1:
                issues.append({'reason': 'missing_or_duplicate_stream_marker', 'period': period, 'marker': category,
                               'side': sides[team], 'markers_observed': len(markers), 'fixture_wide': True})
    previous_half_end = 0
    for period in PERIODS:
        start = max((i for team in fixture.team_ids for i in limits['Half Start', period, team]), default=len(events))
        end = min((i for team in fixture.team_ids for i in limits['Half End', period, team]), default=0)
        if not previous_half_end < start < end:
            issues.append({'reason': 'invalid_half_start_end_order', 'period': period})
        previous_half_end = max((i for team in fixture.team_ids for i in limits['Half End', period, team]), default=end)
        for shot in shots:
            if shot['period'] == period and not start < shot['event_index'] < end:
                issues.append({'reason': 'shot_outside_half_boundaries', 'side': shot['side'],
                               'period': period, 'event_index': shot['event_index'], 'event_id': shot['event_id']})
    if tuple(scored[team] for team in fixture.team_ids) != fixture.goals:
        issues.append({'reason': 'regulation_event_score_metadata_conflict'})
    return shots, {
        'event_count': len(events), 'issues': issues, 'warnings': warnings,
        'observed_nonpenalty_shots': {sides[t]: side_counts[t] for t in fixture.team_ids},
        'observed_penalty_shots': {sides[t]: penalties[t] for t in fixture.team_ids},
    }


def sum_shots(shots):
    """Hold penalty xG fixed and aggregate each side by the native attacking sequence."""
    stats = {}
    for side in SIDES:
        grouped = defaultdict(list)
        penalty_xg, prior_penalty = [], set()
        post_penalty = 0
        for shot in shots:
            if shot['side'] != side:
                continue
            q = shot['shot_xg']
            key = shot['team_id'], shot['possession_id']
            if shot['is_penalty']:
                penalty_xg.append(q)
                prior_penalty.add(key)
            else:
                grouped[key].append(q)
                post_penalty += key in prior_penalty
        stats.update({
            f'{side}_sum_npxg': fsum(q for group in grouped.values() for q in group),
            f'{side}_pos_npxg': fsum(g[0] if len(g) == 1 else 1 - prod(1 - q for q in g) for g in grouped.values()),
            f'{side}_shot_count': sum(map(len, grouped.values())), f'{side}_possession_count': len(grouped),
            f'{side}_penalty_xg': fsum(penalty_xg), f'{side}_penalty_shots': len(penalty_xg),
            f'{side}_nonpenalty_followups_in_penalty_possession': post_penalty,
        })
    for side, other in (SIDES, SIDES[::-1]):
        for method in ('sum', 'pos'):
            stats[f'{side}_{method}_npxga'] = stats[f'{other}_{method}_npxg']
    return stats


def unavailable_sides(issues):
    return {
        side: sorted({item['reason'] for item in issues
                      if item.get('side', side) == side or item.get('fixture_wide') is True})
        for side in SIDES
    }


def build_match(snapshot, fixture):
    row = fixture.record
    source_path = f"data/events/{row['source_match_id']}.json"
    proof = {'source_url': raw_url(source_path), 'source_sha256': None,
             'source_git_blob': snapshot.blobs.get(source_path, (None, None))[0]}
    try:
        if row['source_match_status'] != 'available':
            raise FileNotFoundError('StatsBomb match status did not mark this match available')
        raw, proof = snapshot.read(source_path)
        shots, audit = read_event_stream(fixture, json.loads(raw))
    except (OSError, ValueError, KeyError, TypeError) as exc:
        audit = {'issues': [{'reason': 'raw_event_stream_unavailable', 'detail': str(exc)}], 'warnings': []}
        shots = []
    side_issues = unavailable_sides(audit['issues'])
    paired = not any(side_issues.values())
    stats = sum_shots(shots)
    for side, other in (SIDES, SIDES[::-1]):
        for key in [k for k in stats if k.startswith(side + '_')]:
            if side_issues[other if key.endswith('_npxga') else side]:
                stats[key] = None
    out = {**row, **proof, **stats, 'event_count': audit.get('event_count'), 'paired_usable': paired}
    for side in SIDES:
        out[f'{side}_available'] = not side_issues[side]
        out[f'{side}_unavailable_reasons'] = side_issues[side]
    for shot in shots:
        shot['source_side_available'] = out[f"{shot['side']}_available"]
        shot['paired_usable'] = paired
    details = {**row, **proof, **audit, 'unavailable_sides': side_issues, 'paired_usable': paired}
    return out, shots, details if audit['issues'] or audit['warnings'] else None


def run(output, snapshot, workers):
    receipts = {}
    for path, key in DOCS.items():
        raw, receipts[key] = snapshot.read(path)
        if key == 'competition_catalog':
            catalog = json.loads(raw)
    groups = {(league, season): [] for league, _, _ in LEAGUES.values() for season in KEY_SEASONS}
    fixtures = []
    match_proofs = []
    for source in catalog:
        competition_id = source['competition_id']
        if competition_id not in LEAGUES or source['competition_gender'] != 'male':
            continue
        raw, proof = snapshot.read(f"data/matches/{competition_id}/{source['season_id']}.json")
        matches = json.loads(raw)
        accepted = list(league_season(source, matches, proof))
        fixtures.extend(accepted)
        match_proofs.append({**proof, 'catalog_count': len(matches), 'regular_season_count': len(accepted)})
        for match in accepted:
            groups.setdefault((match.record['league'], match.record['season']), []).append(match)
    fixtures.sort(key=lambda fixture: (
        fixture.record['game_date'], fixture.record['league'], int(fixture.record['source_match_id'])
    ))
    if len({f.record['source_match_id'] for f in fixtures}) != len(fixtures):
        raise ValueError('Duplicate native match IDs in selected scope')

    matches, shots, diagnostics = [], [], []
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for i, (match, primitives, audit) in enumerate(pool.map(lambda f: build_match(snapshot, f), fixtures), 1):
            matches.append(match)
            shots.extend(primitives)
            if audit is not None:
                diagnostics.append(audit)
            if i % 250 == 0:
                print(f'{i}/{len(fixtures)} native fixtures inspected', flush=True)

    availability = Counter((r['league'], r['season']) for r in matches if r['paired_usable'])
    side_availability = {
        side: Counter((r['league'], r['season']) for r in matches if r[f'{side}_available']) for side in SIDES
    }
    by_group = defaultdict(list)
    for audit in diagnostics:
        by_group[audit['league'], audit['season']].append(audit)
    coverage = []
    for (league, season), group in sorted(groups.items()):
        team_counts = Counter(f.record[f'{s}_name'] for f in group for s in SIDES)
        group_audit = by_group[league, season]
        reasons = Counter()
        for entry in group_audit:
            reasons.update({detail['reason'] for detail in entry['issues']})
        coverage.append({
            'league': league, 'season': season, 'catalog_matches': len(group), 'paired_matches': availability[league, season],
            'home_available': side_availability['home'][league, season],
            'away_available': side_availability['away'][league, season],
            'first_date': min((f.record['game_date'] for f in group), default=None),
            'last_date': max((f.record['game_date'] for f in group), default=None),
            'teams': len(team_counts),
            'teams_in_every_match': [name for name, n in sorted(team_counts.items()) if n == len(group)],
            'rejected_matches_by_reason': dict(reasons),
        })
    output_names = {
        'matches.jsonl': matches, 'shots.jsonl': shots,
        'diagnostics.jsonl': diagnostics, 'rejections.jsonl': [r for r in diagnostics if r['issues']],
    }
    outputs = {name: {'rows': len(rows),
                      'sha256': write_chunks(output / name, (compact(row) + b'\n' for row in rows))}
               for name, rows in output_names.items()}
    audit = {
        'source': SOURCE, 'commit': COMMIT, 'tree_fingerprint_sha256': TREE_FINGERPRINT,
        'data_credit': 'StatsBomb', 'official_brand_assets_url': 'https://statsbomb.com/media-pack/',
        'distribution': 'See the pinned StatsBomb Public Data User Agreement. Event and shot files remain local. '
                        'Attribute non-commercial research and use the official StatsBomb brand logo on publication.',
        'checked_at_beijing': datetime.now(ZoneInfo('Asia/Shanghai')).isoformat(),
        'source_first_known_at': None, 'availability': 'pinned postmatch research archive, no verified public first-known time',
        'possession_definition': 'Nonpenalty event team must equal the native attacking possession team; group by (team_id, possession_id).',
        'counts': 'Shot and possession counts refer to nonpenalty shots and possession groups with at least one such shot.',
        'source_evidence': receipts, 'match_metadata_files': match_proofs, 'coverage': coverage, 'outputs': outputs,
        'fixture_counts': {'catalog': len(fixtures), 'paired': sum(availability.values()),
                           'rejected': len(fixtures) - sum(availability.values())},
        'event_issues': dict(Counter(item['reason'] for r in diagnostics for item in r['issues'])),
        'event_warnings': dict(Counter(item['reason'] for r in diagnostics for item in r['warnings'])),
    }
    write_chunks(output / 'coverage.json', (json.dumps(audit, ensure_ascii=False, indent=2).encode() + b'\n',))
    print(json.dumps(audit['fixture_counts']), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out-dir', type=Path, required=True)
    parser.add_argument('--cache-dir', type=Path)
    parser.add_argument('--offline', action='store_true')
    parser.add_argument('--workers', type=int, default=8, choices=range(1, 9))
    args = parser.parse_args()
    run(args.out_dir, Snapshot(args.cache_dir or (args.out_dir / 'snapshot'), args.offline), args.workers)


if __name__ == '__main__':
    main()
