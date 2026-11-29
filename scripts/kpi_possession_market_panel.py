"""Prepare disjoint league schedules, named market inputs, and separate score labels."""

import argparse
from collections import Counter
import csv
from datetime import datetime
import gzip
from hashlib import sha256
from io import StringIO
from itertools import permutations
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'runtime'), str(ROOT)]
from research_program import kpi_sharp_replay as replay
from scripts.kpi_market_history_inputs import (
    LEAGUES, PATHS_ARCHIVE, PATHS_SHA, TOTAL, TOTAL_COLUMNS, WDL, WDL_BOOKS,
    checked, decimal_prices, read_members,
)


MODERN = Path('workspace-updates/20261129-five-league-kpi')
RELEASE_HASHES = {
    'protocol.json': 'ae4f5d813d18ddec3a3cef1e7544acf33e963faba1eae5acd3f1f102b2a576b3',
    'history-inputs.jsonl.gz': '13b2d8f61c824d1672ff1bb9b814832a1e0a69f28e3226385c2dacbaa520d64b',
    'certified-inputs.jsonl.gz': 'e1c25d6d421c6bbdc6be7dd0a3ebbe98a3b46cc349a058e69febfd2f8addb1a3',
    '2025-26-rows.jsonl.gz': 'f9c0799e36b6fcea366dfb7fdf237a814fcf985902c771428a3f10476741d4c1',
    '2026-27-rows.jsonl.gz': '0c46b4cdc610f54c1c11ab75d8ea6577c18a6715e34cef65d7cfab25bc7a3626',
    'certified_archive-rows.jsonl.gz': '897c9e357153e635d1a40447850afbf279c958ac58e306c1a57b7badaca5ead9',
}
EARLY = {'early-fit': ('1011', '1112', '1213', '1314'), 'early-selection': ('1415',),
         'supplementary': ('1516',)}
QUOTE_KEYS = ('match_id', 'line', 'bookmaker', 'wdl_prices', 'total_prices', 'books_wdl', 'books_total')
MATCH_KEYS = ('match_id', 'cohort', 'game_date', 'season', 'stage', 'home', 'away', 'score_basis',
              'home_id', 'away_id', 'evidence_type', 'source_file', 'source_line', 'source_url',
              'source_sha256', 'historical_proxy', 'timestamp_certified', 'quoted_at', 'first_known_at')
RESULT_KEYS = ('home_goals', 'away_goals', 'regulation_status', 'result_evidence_url')
LEGACY_WDL_BOOKS = {**WDL_BOOKS, 'P': 'Pinnacle', 'GB': 'Gamebookers', 'BS': 'Blue Square',
                    'SK': 'Skybet', 'SO': 'Sporting Odds', 'SB': 'Sportingbet',
                    'SJ': 'Stan James', 'SY': 'Stanleybet'}
LEGACY_TOTAL_COLUMNS = {**TOTAL_COLUMNS, 'Gamebookers': ('GBC>2.5', 'GBC<2.5')}
AGGREGATE_AVERAGE = ('BbAv>2.5', 'BbAv<2.5')
AWARDED_FIXTURE = ('1213', 'ita.1', '2012-09-23', 'Cagliari', 'Roma')
AWARD_EVIDENCE = 'https://www.rsssf.org/tablesi/ital2013.html'

# Team IDs and names checked against the pinned StatsBomb 2015/16 metadata.
# Exact unaliased names from that source use their original spelling.
STATSBOMB_TEAM_ALIASES_1516 = {
    'eng.1': {28: 'Bournemouth', 22: 'Leicester', 36: 'Man City', 39: 'Man United',
              37: 'Newcastle', 56: 'Norwich', 30: 'Stoke', 26: 'Swansea',
              38: 'Tottenham', 27: 'West Brom', 40: 'West Ham'},
    'ger.1': {904: 'Leverkusen', 180: 'Dortmund', 185: "M'gladbach", 872: 'Darmstadt',
              184: 'Ein Frankfurt', 186: 'FC Koln', 177: 'Mainz', 171: 'Hamburg',
              178: 'Hannover', 173: 'Hertha', 174: 'Stuttgart'},
    'fra.1': {129: 'Monaco', 160: 'Ajaccio GFCO', 136: 'Nice', 147: 'Marseille',
              131: 'Paris SG', 135: 'St Etienne', 140: 'Caen', 156: 'Reims'},
    'ita.1': {243: 'Milan', 229: 'Roma', 226: 'Verona', 238: 'Inter'},
    'esp.1': {215: 'Ath Bilbao', 212: 'Ath Madrid', 209: 'Celta', 214: 'Espanol', 221: 'Levante',
              223: 'Malaga', 219: 'La Coruna', 360: 'Vallecano', 218: 'Betis',
              210: 'Sociedad', 1041: 'Sp Gijon'},
}


def football_data_team_name(cohort, season, statsbomb_team_id, statsbomb_name):
    """Use a checked alias or the exact StatsBomb name for the oriented join."""
    if season == '1516':
        return STATSBOMB_TEAM_ALIASES_1516.get(cohort, {}).get(int(statsbomb_team_id), statsbomb_name)
    return statsbomb_name


def _release(data_root, name):
    return checked((data_root / MODERN / name).read_bytes(), RELEASE_HASHES[name], name)


def _jsonlines(data):
    return [json.loads(line) for line in gzip.decompress(data).splitlines()]


def _pick_block(rows, spec, known):
    ids = {row['match_id'] for row in rows}
    days = [row['game_date'] for row in rows]
    if (len(rows) != spec['n'] or len(ids) != len(rows) or ids & known
            or min(days) != spec['from'] or max(days) != spec['through']):
        raise ValueError('Published market inputs differ from their registered population')
    known.update(ids)
    return rows


def load_pinned(data_root):
    protocol = json.loads(_release(data_root, 'protocol.json'))
    history = _jsonlines(_release(data_root, 'history-inputs.jsonl.gz'))
    specs = {key: protocol[key] for key in ('fit', 'selection')} | protocol['evaluations']
    known = set()
    groups = {}
    for key, spec in specs.items():
        if key == 'certified_archive':
            rows = _jsonlines(_release(data_root, 'certified-inputs.jsonl.gz'))
        else:
            rows = [row for row in history if spec['from'] <= row['game_date'] <= spec['through']]
        groups[key] = _pick_block(rows, spec, known)
    if len(history) != sum(len(rows) for key, rows in groups.items() if key != 'certified_archive'):
        raise ValueError('Some historical inputs do not have a registered partition')
    return groups


def _date(raw):
    return datetime.strptime(raw, '%d/%m/%y' if len(raw.split('/')[-1]) == 2 else '%d/%m/%Y').date()


def _price_pools(raw, closing):
    wdl, totals = {}, {}
    wdl_marker = 'C' if closing else ''
    for short, book in LEGACY_WDL_BOOKS.items():
        columns = tuple(f'{short}{wdl_marker}{side}' for side in 'HDA')
        prices = decimal_prices(raw, columns, WDL)
        if prices is not None:
            if book in wdl and prices != wdl[book]:
                raise ValueError(f'Conflicting archive aliases for {book}')
            wdl[book] = prices
    for book, close_columns in LEGACY_TOTAL_COLUMNS.items():
        columns = close_columns if closing else tuple(column.replace('C', '') for column in close_columns)
        prices = decimal_prices(raw, columns, TOTAL)
        if prices is not None:
            totals[book] = prices
    return wdl, totals


def _market(raw):
    phases = {phase: _price_pools(raw, closing) for phase, closing in
              (('closing', True), ('pre_closing', False))}
    bookmaker = None
    phase = next((phase for phase, (wdl, _) in phases.items() if wdl), 'closing')
    for candidate, (wdl, totals) in phases.items():
        bookmaker = next((book for book in LEGACY_TOTAL_COLUMNS if book in wdl and book in totals), None)
        if bookmaker is not None:
            phase = candidate
            break
    wdl, totals = phases[phase]
    reason = ('NO_NAMED_TOTAL_AT_2_5' if not any(t for _, t in phases.values()) else
              'NO_NAMED_1X2' if not any(w for w, _ in phases.values()) else
              'NO_COMPLETE_NAMED_SAME_PHASE_PAIR')
    average = decimal_prices(raw, AGGREGATE_AVERAGE, TOTAL)
    return {
        'line': 2.5 if bookmaker else None, 'bookmaker': bookmaker,
        'wdl_prices': wdl.get(bookmaker), 'total_prices': totals.get(bookmaker),
        'books_wdl': wdl, 'books_total': totals, 'market_available': bookmaker is not None,
        'market_reason': None if bookmaker else reason, 'quote_phase': phase if (wdl or totals) else None,
        'aggregate_line': 2.5 if average else None, 'aggregate_total_prices': average,
        'aggregate_total_source': ({'name': 'BetBrain market average', 'columns': list(AGGREGATE_AVERAGE),
                                    'evidence_type': 'unclocked_legacy_aggregate_total'} if average else None),
    }


def regulation_label(raw):
    if all(not (raw.get(key) or '').strip() for key in ('FTHG', 'FTAG', 'FTR')):
        return None, None, 'FULL_TIME_FIELDS_MISSING'
    home, away = int(raw['FTHG']), int(raw['FTAG'])
    result = 'H' if home > away else 'A' if home < away else 'D'
    if min(home, away) < 0 or raw['FTR'] != result:
        raise ValueError('Incompatible full-time goal and result fields')
    if any(not (raw.get(key) or '').strip() for key in ('HTHG', 'HTAG', 'HTR')):
        return None, None, 'REGULATION_HALFTIME_MISSING'
    half_home, half_away = int(raw['HTHG']), int(raw['HTAG'])
    half_result = 'H' if half_home > half_away else 'A' if half_home < half_away else 'D'
    if not (0 <= half_home <= home and 0 <= half_away <= away) or raw['HTR'] != half_result:
        raise ValueError('Incompatible regulation half-time and full-time fields')
    return home, away, 'REGULATION_90'


def panel_rows(content, source, league, season):
    """Preserve each regulation-season fixture, including unpriced/missing labels."""
    try:
        text = content.decode('utf-8-sig')
    except UnicodeDecodeError:
        text = content.decode('cp1252')
    reader = csv.DictReader(StringIO(text))
    cohort = LEAGUES[league]
    observed = datetime.fromisoformat(source['observed_at_utc'])
    if observed.tzinfo is None:
        raise ValueError(f'Source observation time needs a UTC offset for {source["file"]}')
    rows = []
    for raw in reader:
        if not any(raw.get(key) for key in ('Date', 'HomeTeam', 'AwayTeam')):
            continue
        day = _date(raw['Date'])
        home, away = (raw[key].strip() for key in ('HomeTeam', 'AwayTeam'))
        if (raw['Div'] != league or not home or not away or home == away
                or day.year not in (2000 + int(season[:2]), 2000 + int(season[2:]))):
            raise ValueError(f'Fixture identity conflicts with {source["file"]} line {reader.line_num}')
        match_id = 'football-data:' + sha256(f'{cohort}|{day}|{home}|{away}'.encode()).hexdigest()[:24]
        awarded = (season, cohort, day.isoformat(), home, away) == AWARDED_FIXTURE
        hg, ag, regulation = (None, None, 'AWARDED_WITHOUT_PLAY') if awarded else regulation_label(raw)
        rows.append({**_market(raw), 'match_id': match_id, 'cohort': cohort, 'game_date': day.isoformat(),
                     'season': season, 'stage': 'regular', 'score_basis': 'regulation_90',
                     'home': home, 'away': away, 'home_id': f'football-data-team:{cohort}:{home}',
                     'away_id': f'football-data-team:{cohort}:{away}', 'home_goals': hg, 'away_goals': ag,
                     'regulation_status': regulation, 'result_evidence_url': AWARD_EVIDENCE if awarded else None,
                     'source_file': source['file'], 'source_line': reader.line_num, 'source_sha256': source['sha256'],
                     'source_url': source['url'], 'source_observed_at': observed.isoformat(),
                     'archive_received_after_match_day': observed.date() > day,
                     'source_kickoff_local_time': raw.get('Time') or None, 'historical_proxy': True,
                     'timestamp_certified': False, 'quoted_at': None, 'first_known_at': None,
                     'evidence_type': 'historical_legacy_football_data_proxy'})
    names = set(reader.fieldnames or ())
    market_fields = sorted(name for name in names if name.endswith('2.5') or name in ('BbOU', 'Bb1X2') or any(
        name == f'{prefix}{marker}{side}' for prefix in LEGACY_WDL_BOOKS
        for marker in ('', 'C') for side in 'HDA'))
    return rows, market_fields


def _check_league_season(rows, league, label):
    pairs = [(row['home'], row['away']) for row in rows]
    teams = {team for pair in pairs for team in pair}
    expected_teams = 18 if league == 'D1' else 20
    if len(teams) != expected_teams or len(pairs) != len(set(pairs)) or set(pairs) != set(permutations(teams, 2)):
        raise ValueError(f'Incomplete unique home/away fixture universe for {label}')


def load_early(data_root, public_dir):
    archive = checked((data_root / PATHS_ARCHIVE).read_bytes(), PATHS_SHA, PATHS_ARCHIVE)
    archived_files = {f'raw/1516_{league}.csv' for league in LEAGUES}
    members = read_members(archive, archived_files | {'retrieval.json'})
    receipts = {row['file']: row for row in json.loads(members['retrieval.json'])}
    groups = {}
    sources = {}
    for block, seasons in EARLY.items():
        output = []
        for season in seasons:
            for league in LEAGUES:
                name = f'{season}_{league}.csv'
                if season == '1516':
                    raw, source = members[f'raw/{name}'], receipts[name]
                else:
                    raw = (public_dir / name).read_bytes()
                    source = json.loads((public_dir / f'{name}.receipt.json').read_bytes())
                expected_url = f'https://www.football-data.co.uk/mmz4281/{season}/{league}.csv'
                if source['file'] != name or source['url'] != expected_url or source['status'] != 200:
                    raise ValueError(f'Unexpected source receipt for {name}')
                rows, columns = panel_rows(checked(raw, source['sha256'], name), source, league, season)
                _check_league_season(rows, league, name)
                output.extend(rows)
                sources[name] = {**source, 'panel': block, 'market_columns': columns,
                                 'archive_member': f'raw/{name}' if season == '1516' else None,
                                 **summary(rows)}
        groups[block] = output
    return groups, sources


def input_row(row, partition):
    if partition in EARLY:
        return {key: value for key, value in row.items() if key not in RESULT_KEYS}
    output = {key: row[key] for key in set(MATCH_KEYS + QUOTE_KEYS) if key in row}
    output.update(market_available=bool(row['bookmaker']), market_reason=None,
                  quote_phase='closing', aggregate_line=None, aggregate_total_prices=None,
                  aggregate_total_source=None)
    if partition == 'certified_archive':
        evidence = row['market_evidence']
        book = row['bookmaker']
        clocks = {market: evidence['book_quotes'][market][book]['quoted_at'] for market in ('h2h', 'totals')}
        query, cutoff, kickoff = (datetime.fromisoformat(value) for value in
                                  (evidence['query_time'], row['cutoff_at'], row['kickoff_at']))
        if not max(datetime.fromisoformat(clock) for clock in clocks.values()) <= query <= cutoff < kickoff:
            raise ValueError(f'Published certified market clock conflicts for {row["match_id"]}')
        output.update(home=row['home_name'], away=row['away_name'], home_id=row['home'], away_id=row['away'],
                      quote_phase='timestamp_certified', first_known_at=None, timestamp_certified=True,
                      historical_proxy=False, kickoff_at=row['kickoff_at'], cutoff_at=row['cutoff_at'],
                      source_url=evidence['source_url'], source_sha256=evidence['source_sha256'],
                      source_file=evidence['file'], provider_match_id=row['provider_match_id'],
                      query_time=evidence['query_time'], quoted_at=clocks['totals'],
                      primary_market_quoted_at=clocks, market_evidence=evidence,
                      freeze_evidence=row['freeze_evidence'])
    return output


def summary(rows):
    return {'n': len(rows), 'from': min(row['game_date'] for row in rows),
            'through': max(row['game_date'] for row in rows),
            'by_cohort': dict(Counter(row['cohort'] for row in rows)),
            'complete_regulation_labels': sum(row['home_goals'] is not None and row['away_goals'] is not None
                                              for row in rows),
            'regulation_label_unavailable': dict(Counter(row['regulation_status'] for row in rows
                                                        if row['home_goals'] is None and 'regulation_status' in row)),
            'by_primary_book': dict(Counter(row['bookmaker'] or 'missing' for row in rows)),
            'certified_market_clock': sum(row.get('timestamp_certified', 'market_evidence' in row) for row in rows),
            'aggregate_BbAv': sum(row.get('aggregate_total_prices') is not None for row in rows),
            'missing_market': dict(Counter(row['market_reason'] for row in rows if row.get('market_reason')))}


def archived_controls(data_root, panel, rows):
    archived = _jsonlines(_release(data_root, f'{panel}-rows.jsonl.gz'))
    by_id = {row['match_id']: row for row in archived}
    if len(by_id) != len(archived) or set(by_id) != {row['match_id'] for row in rows}:
        raise ValueError(f'Control population differs for {panel}')
    for row in rows:
        saved = by_id[row['match_id']]
        if any(saved[key] != row[key] for key in ('game_date', 'cohort', 'line')):
            raise ValueError(f'Control fixture differs for {row["match_id"]}')
        yield {'match_id': row['match_id'], **{key: saved['predictions'][key] for key in ('B0', 'sharp')}}


def native_controls(rows, *, workers=1, cache=None):
    priced = [row for row in rows if row['market_available']]
    prepared = (replay.load_prepared_baselines(cache, priced) if cache else
                replay.prepare_baselines(priced, workers=workers))
    picks = dict(zip(prepared['match_ids'], prepared['forecasts'], strict=True))
    for row in rows:
        yield {'match_id': row['match_id'], **picks.get(row['match_id'], {'B0': None, 'sharp': None})}


def _write_lines(path, rows):
    body = b''.join(json.dumps(row, ensure_ascii=False, sort_keys=True, separators=(',', ':'),
                               allow_nan=False).encode() + b'\n' for row in rows)
    content = gzip.compress(body, mtime=0)
    path.write_bytes(content)
    return sha256(content).hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--data-root', type=Path, required=True)
    parser.add_argument('--public-dir', type=Path, required=True)
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--selection-cache', type=Path)
    parser.add_argument('--fit-controls', action='store_true')
    parser.add_argument('--workers', type=int, default=1)
    args = parser.parse_args()
    groups = load_pinned(args.data_root)
    early, sources = load_early(args.data_root, args.public_dir)
    args.out.mkdir(parents=True, exist_ok=False)
    panels = {}
    for name, rows in (groups | early).items():
        inputs = [input_row(row, name) for row in rows]
        labels = ({key: row[key] for key in ('match_id', 'score_basis', *RESULT_KEYS) if key in row} for row in rows)
        files = {f'{name}-inputs.jsonl.gz': inputs, f'{name}-labels.jsonl.gz': labels}
        if name in ('2025-26', '2026-27', 'certified_archive'):
            files[f'{name}-controls.jsonl.gz'] = archived_controls(args.data_root, name, inputs)
        if name in ('selection', 'supplementary') or (name == 'fit' and args.fit_controls):
            selected_cache = args.selection_cache if name == 'selection' else None
            files[f'{name}-controls.jsonl.gz'] = native_controls(inputs, workers=args.workers, cache=selected_cache)
        panels[name] = {**summary(rows), 'files': {file: _write_lines(args.out / file, payload)
                                                   for file, payload in files.items()}}
        print(f'{name}: {len(rows)} registered fixtures', flush=True)
    manifest = {'pinned_release': RELEASE_HASHES, 'early_sources': sources, 'panels': panels,
                'statsbomb_1516_team_aliases': STATSBOMB_TEAM_ALIASES_1516,
                'statsbomb_source_commit': '4b73468fc5b0f1950f9f66fada70ad3a4f9327cb'}
    (args.out / 'manifest.json').write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + '\n')


if __name__ == '__main__':
    main()
