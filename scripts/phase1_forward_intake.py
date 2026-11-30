"""Capture local pre-match evidence and assemble immutable, as-of feature snapshots."""
import argparse
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
import math
from pathlib import Path
import sys
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'runtime'))
from publication import deliver
from storage_lock import exclusive_lock
from v2_test.data_contract import aware, digest, public_url, safe_content

BJT = timezone(timedelta(hours=8))
HOURS = (24, 6, 1)
SCHEMA = 'WCPP-PHASE1-FORWARD-INPUT-1'


def require(condition, message):
    if not condition:
        raise ValueError(message)


def clock(moment):
    require(moment.tzinfo is not None, 'timezone is required')
    return moment.astimezone(BJT).isoformat()


def read(path):
    return json.loads(Path(path).read_bytes())


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    deliver(path, (json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False) + '\n').encode('utf-8'))


def evidence_bytes(root, file, fingerprint):
    path = (root / file).resolve()
    require(not Path(file).is_absolute() and path.is_relative_to(root.resolve()), 'file outside evidence root')
    content = path.read_bytes()
    require(hashlib.sha256(content).hexdigest() == fingerprint, 'evidence SHA256 mismatch')
    return content


def prior(plan, key):
    item, = [r for r in plan['history'] if r['match_id'] == key]
    day = date.fromisoformat(item['game_date'])
    require(day < date.fromisoformat(plan['game_date']) and key != plan['match_id'], 'history date is not prior')
    zone = ZoneInfo(plan.get('calendar_timezone', 'Asia/Shanghai'))
    require(aware(item['kickoff_at']).astimezone(zone).date() == day, 'prior kickoff and game date disagree')
    require(item['home_id'] != item['away_id'] and bool({item['home_id'], item['away_id']}
            & {plan['home_id'], plan['away_id']}), 'history team mismatch')
    return item


def model_artifact(plan, root, raw, key, host):
    registered = plan['models'][key]
    require(host in registered['source_hosts'] and raw['model_version'] == registered['version']
            and raw['model_sha256'] == registered['sha256'], 'unregistered model release or source')
    public_url(registered['repository_url'])
    require(registered.get('revision') and registered.get('license'), 'model provenance missing')
    require(date.fromisoformat(registered['trained_through']) < date.fromisoformat(plan['game_date']),
            'model training reaches target date')
    evidence_bytes(root, registered['artifact_file'], registered['sha256'])


def finite(value):
    return type(value) in (int, float) and math.isfinite(value)


def goal_shots(plan, item, raw, kind):
    native = kind == 'fotmob'
    sides = {str(item['provider_home_id']): item['home_id'], str(item['provider_away_id']): item['away_id']}
    if native:
        general, header = raw['general'], raw['header']
        status = header['status']
        require(str(general['matchId']) == str(item['provider_match_id'])
                and list(sides) == [str(t['id']) for t in header['teams']]
                and general.get('gender') == 'male' and str(general['leagueId']) == str(item['provider_league_id'])
                and aware(general['matchTimeUTCDate']) == aware(item['kickoff_at']), 'FotMob fixture identity mismatch')
        require(status.get('finished') is True and not status.get('cancelled') and not status.get('awarded')
                and status.get('reason', {}).get('short') == 'FT' and not status.get('whoLostOnPenalties')
                and not any(status.get('halfs', {}).get(k) for k in ('firstExtraHalfStarted', 'secondExtraHalfStarted')),
                'unverified 90-minute final')
        shots = raw['content']['shotmap']['shots']
    else:
        require(raw['match_id'] == item['match_id'] and raw['game_date'] == item['game_date']
                and [raw['home_id'], raw['away_id']] == [item['home_id'], item['away_id']]
                and aware(raw['kickoff_at']) == aware(item['kickoff_at']) and raw['status'] == 'FT90'
                and raw['complete'] is True, 'open xG fixture identity or completeness mismatch')
        sides = {str(v): v for v in sides.values()}
        shots = raw['shots']
    require(isinstance(shots, list), 'shot rows missing')
    observations, ids = [], set()
    periods = {'FirstHalf': 1, 'SecondHalf': 2, 1: 1, 2: 2}
    for seq, s in enumerate(shots):
        raw_id = s.get('id')
        require(type(raw_id) in (int, str), 'missing shot identity')
        ident = str(raw_id).strip()
        team = sides.get(str(s.get('teamId' if native else 'team_id')))
        period = periods.get(s.get('period'))
        require(ident and ident not in ids and team and period, 'invalid shot identity, team or regulation period')
        ids.add(ident)
        xg = s.get('expectedGoals' if native else 'xg')
        require(xg is None or finite(xg) and 0 <= xg <= 1, 'invalid shot xG')
        minute = s['min' if native else 'minute']
        require(type(minute) is int and 0 <= minute <= 130, 'missing shot clock')
        penalty = s.get('penalty') if not native else (s['situation'] == 'Penalty' if s.get('situation') else None)
        require(penalty is None or type(penalty) is bool, 'unidentified penalty flag')
        added = s.get('minAdded') if native else s.get('added_minute')
        require(added is None or type(added) is int and 0 <= added <= 60, 'invalid added minute')
        observations.append({'shot_id': ident, 'team_id': team, 'period': period, 'minute': minute,
                             'added_minute': added,
                             'source_index': seq, 'xg': xg, 'penalty': penalty})
    by_team = {}
    for team in sides.values():
        rows = [s for s in observations if s['team_id'] == team]
        complete = bool(shots) and all(s['xg'] is not None for s in rows)
        known_penalties = complete and all(s['penalty'] is not None for s in rows)
        by_team[team] = {'shots': len(rows), 'valued_shots': sum(s['xg'] is not None for s in rows),
                         'xg': sum(s['xg'] for s in rows) if complete else None,
                         'npxg': sum(s['xg'] for s in rows if not s['penalty']) if known_penalties else None}
    return {'match_id': item['match_id'], 'game_date': item['game_date'], 'teams': by_team, 'shots': observations,
            'possession_eligible': False, 'possession_reason': 'NO_VERIFIED_NATIVE_EVENT_STREAM'}


def odds(plan, raw, captured):
    f = plan['market_identity']
    require(raw['id'] == f['event_id'] and raw['sport_key'] == f['sport_key']
            and [raw['home_team'], raw['away_team']] == [f['home_name'], f['away_name']]
            and aware(raw['commence_time']) == aware(plan['kickoff_at']), 'odds event mismatch')
    markets = {'h2h': '1x2', 'totals': 'totals', 'alternate_totals': 'totals',
               'spreads': 'ah', 'alternate_spreads': 'ah'}
    sides = {f['home_name']: 'home', f['away_name']: 'away', 'Draw': 'draw', 'Over': 'over', 'Under': 'under'}
    expected = {'1x2': {'home', 'draw', 'away'}, 'totals': {'over', 'under'}, 'ah': {'home', 'away'}}
    complete_pairs, rejected = defaultdict(list), []
    for b in raw['bookmakers']:
        book = b.get('key')
        if not isinstance(book, str) or not book.strip() or book.strip().lower() in ('consensus', 'average'):
            rejected.append('UNIDENTIFIED_BOOK')
            continue
        for m in b['markets']:
            market = markets.get(m['key'])
            if not market:
                continue
            if not m.get('last_update') or aware(m['last_update']) > captured:
                rejected.append('MISSING_OR_LATE_MARKET_CLOCK')
                continue
            when = clock(aware(m['last_update']))
            price_by_line = defaultdict(lambda: defaultdict(set))
            for outcome in m['outcomes']:
                side, price = sides.get(outcome['name']), outcome.get('price')
                line = outcome.get('point') if market != '1x2' else None
                if (side not in expected[market] or not finite(price) or price <= 1 or market != '1x2'
                        and (not finite(line) or not (4 * float(line)).is_integer() or market == 'totals' and line < 0)):
                    rejected.append('INVALID_OUTCOME')
                    continue
                if market == 'ah' and side == 'away':
                    line = -line
                price_by_line[line][side].add(float(price))
            for line, prices in price_by_line.items():
                if set(prices) != expected[market] or any(len(v) != 1 for v in prices.values()):
                    rejected.append('INCOMPLETE_OR_CONFLICTING_SAME_LINE_PAIR')
                    continue
                complete_pairs[book.strip().lower(), market, line, when].append(
                    {k: next(iter(v)) for k, v in sorted(prices.items())})
    rows = []
    for (book, market, line, when), pairs in complete_pairs.items():
        if len({digest(x) for x in pairs}) == 1:
            rows.append({'bookmaker': book, 'market': market, 'line': line, 'quoted_at': when,
                         'decimal_odds': pairs[0]})
        else:
            rejected.append('INCOMPLETE_OR_CONFLICTING_SAME_LINE_PAIR')
    return {'rows': rows, 'missing': sorted(set(rejected))}


def extract(plan, meta, raw, root, captured):
    kind, host = meta['kind'], urlsplit(meta['url']).hostname
    if kind in ('fotmob', 'open_xg'):
        item = prior(plan, meta['prior_match_id'])
        require(aware(item['kickoff_at']) + timedelta(minutes=90) <= captured,
                '90-minute final capture predates regulation play')
        if kind == 'fotmob':
            require(host in ('www.fotmob.com', 'fotmob.com', 'data.fotmob.com'), 'unregistered FotMob host')
        else:
            model_artifact(plan, root, raw, 'open_xg', host)
        return goal_shots(plan, item, raw, kind)
    if kind == 'market':
        require(host == 'api.the-odds-api.com', 'unregistered odds host')
        return odds(plan, raw, captured)
    if kind == 'official_xi':
        team = meta['team_id']
        require(team in (plan['home_id'], plan['away_id']) and host in plan['official_hosts'][team],
                'official team origin mismatch')
        adapter = plan.get('official_json', {}).get(team, {})
        paths = adapter.get('paths', {})
        values = {key: source_field(raw, paths.get(key, [key]))
                  for key in ('match_id', 'team_id', 'confirmed', 'published_at', 'starters')}
        require(str(values['match_id']) == str(adapter.get('event_id', plan['match_id']))
                and str(values['team_id']) == str(adapter.get('team_id', team)) and values['confirmed'] is True
                and aware(values['published_at']) <= captured, 'unverified or future lineup')
        require(isinstance(values['starters'], list), 'official starters require a list')
        players = [source_field(p, adapter.get('player_id_path', [])) for p in values['starters']]
        require(all(type(p) in (str, int) and str(p).strip() for p in players), 'unidentified player')
        players = [str(p) for p in players]
        require(len(players) == 11 and len(set(players)) == 11, 'confirmed XI requires eleven distinct player IDs')
        return {'team_id': team, 'starters': players, 'published_at': clock(aware(values['published_at']))}
    if kind == 'ratings':
        model_artifact(plan, root, raw, 'ratings', host)
        require(date.fromisoformat(raw['inputs_through']) < date.fromisoformat(plan['game_date'])
                and aware(raw['built_at']) <= captured and raw['scale'] == plan['models']['ratings']['scale'],
                'rating date or scale mismatch')
        ratings = raw['ratings_by_team']
        for team in (plan['home_id'], plan['away_id']):
            require(isinstance(ratings.get(team), dict) and all(finite(v) for v in ratings[team].values()),
                    'invalid player rating')
        return {'ratings': {t: ratings[t] for t in (plan['home_id'], plan['away_id'])},
                'built_at': clock(aware(raw['built_at'])), 'model_sha256': raw['model_sha256'], 'scale': raw['scale']}
    raise ValueError('unsupported source kind')


def source_field(raw, path):
    require(isinstance(path, list), 'official JSON paths must be arrays')
    for key in path:
        raw = raw[key]
    return raw


def directory(plan, store):
    require(plan['schema'] == SCHEMA and plan['home_id'] != plan['away_id']
            and all(isinstance(plan[k], str) and plan[k].strip() for k in ('match_id', 'home_id', 'away_id')),
            'invalid future target')
    day = date.fromisoformat(plan['game_date'])
    zone = ZoneInfo(plan.get('calendar_timezone', 'Asia/Shanghai'))
    require(aware(plan['kickoff_at']).astimezone(zone).date() == day, 'target kickoff and game date disagree')
    require(len({r['match_id'] for r in plan['history']}) == len(plan['history']), 'duplicate scheduled prior')
    folder = Path(store) / digest(plan['match_id'])
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def integrity(path):
    value = read(path)
    require(digest(value['payload']) == value['sha256'], 'stored evidence has changed')
    return value


def append(path, payload):
    record = {'payload': payload, 'sha256': digest(payload)}
    write(path, record)
    return record


def ingest(plan, meta, evidence_root, store, *, now=None):
    safe_content(meta)
    public_url(meta['url'])
    captured, root = aware(meta['captured_at']), Path(evidence_root)
    require(aware(meta.get('requested_at', meta['captured_at'])) <= captured, 'inverted request time')
    raw = evidence_bytes(root, meta['file'], meta['sha256'])
    facts = extract(plan, meta, json.loads(raw), root, captured)
    folder = directory(plan, store)
    # Same capture retry with a different local filename is the same observation.
    key = digest({k: v for k, v in meta.items() if k != 'file'})
    record = folder / 'observations' / (key + '.json')
    with exclusive_lock(folder / '.lock'):
        observed = now or datetime.now(BJT)
        require(captured <= observed, 'unobserved capture')
        if (folder / 'plan.json').exists():
            require(integrity(folder / 'plan.json')['payload'] == plan, 'target plan already registered differently')
        if record.exists():
            return integrity(record)
        require(observed < aware(plan['kickoff_at']), 'new observations must arrive before kickoff')
        append(folder / 'plan.json', plan)
        retained = folder / 'raw' / meta['sha256']
        retained.parent.mkdir(exist_ok=True)
        deliver(retained, raw)
        return append(record, {'kind': meta['kind'], 'plan_sha256': digest(plan), 'facts': facts,
                               'url': meta['url'], 'source_sha256': meta['sha256'], 'captured_at': clock(captured),
                               'first_seen_at': clock(observed)})


def latest(records, field):
    if not records:
        return None
    newest = max(r['facts'][field] for r in records)
    same = [r for r in records if r['facts'][field] == newest]
    if len({digest(r['facts']) for r in same}) != 1:
        return None
    return same[0]


def market_paths(rows, kickoff, wave):
    groups = defaultdict(dict)
    for record in rows:
        for row in record['facts']['rows']:
            key = row['bookmaker'], row['market'], row['line']
            quotes = groups[key]
            stamp = aware(row['quoted_at'])
            quotes.setdefault(stamp, []).append((row['decimal_odds'], aware(record['first_seen_at'])))
    output = []
    for (book, market, line), snapshots in sorted(groups.items(), key=lambda p: str(p[0])):
        previous, waves = None, {}
        for hrs in (h for h in HOURS if h >= wave):
            deadline = kickoff - timedelta(hours=hrs)
            candidates = {s: [prices for prices, observed in quotes if observed <= deadline]
                          for s, quotes in snapshots.items() if deadline - timedelta(hours=1) <= s <= deadline}
            candidates = {s: prices for s, prices in candidates.items() if prices}
            entry = None
            if candidates:
                best = max(candidates)
                vals = candidates[best]
                if len({digest(x) for x in vals}) == 1:
                    prices = vals[0]
                    movement = {k: prices[k] - previous[k] for k in prices} if previous else None
                    entry = {'quoted_at': clock(best), 'decimal_odds': prices, 'price_change': movement}
            waves[str(hrs)] = entry
            previous = entry['decimal_odds'] if entry else None
        output.append({'bookmaker': book, 'market': market, 'line': line, 'waves': waves})
    return output


def recent_xg(plan, records):
    """Select the latest observation per registered prior; never pool vendors or shorten a six-match window."""
    histories = {}
    for team in (plan['home_id'], plan['away_id']):
        rows = sorted((r for r in plan['history'] if team in (r['home_id'], r['away_id'])),
                      key=lambda r: (r['game_date'], r['match_id']), reverse=True)[:6]
        for row in rows:
            prior(plan, row['match_id'])
        histories[team] = {}
        for provider in ('fotmob', 'open_xg'):
            matches, xg_for, xg_against = [], [], []
            for game in rows:
                records_for_game = [r for r in records if r['kind'] == provider and r['facts']['match_id'] == game['match_id']]
                if not records_for_game:
                    continue
                last = max(r['captured_at'] for r in records_for_game)
                candidates = [r['facts'] for r in records_for_game if r['captured_at'] == last]
                if len({digest(f) for f in candidates}) != 1:
                    continue
                sides = candidates[0]['teams']
                opponent = game['away_id'] if game['home_id'] == team else game['home_id']
                if sides[team]['npxg'] is not None and sides[opponent]['npxg'] is not None:
                    matches.append(game['match_id'])
                    xg_for.append(sides[team]['npxg'])
                    xg_against.append(sides[opponent]['npxg'])
            histories[team][provider] = {'prior_ids': [r['match_id'] for r in rows], 'covered_ids': matches,
                                         'npxg_per_match': sum(xg_for) / 6 if len(matches) == 6 else None,
                                         'npxga_per_match': sum(xg_against) / 6 if len(matches) == 6 else None}
    return histories


def freeze(plan, wave, store, *, now=None):
    require(wave in HOURS, 'unknown observation wave')
    kickoff = aware(plan['kickoff_at'])
    deadline = kickoff - timedelta(hours=wave)
    folder = directory(plan, store)
    dest = folder / f'T-{wave}.json'
    with exclusive_lock(folder / '.lock'):
        now = now or datetime.now(BJT)
        if (folder / 'plan.json').exists():
            require(integrity(folder / 'plan.json')['payload'] == plan, 'target plan already registered differently')
        if dest.exists():
            return integrity(dest)
        require(deadline <= now < kickoff, 'wave has not closed or fixture has started')
        append(folder / 'plan.json', plan)
        records, receipts = [], []
        for file in sorted((folder / 'observations').glob('*.json')):
            item = integrity(file)
            value = item['payload']
            require(value['plan_sha256'] == digest(plan), 'mixed research target')
            if aware(value['first_seen_at']) <= deadline:
                evidence_bytes(folder / 'raw', value['source_sha256'], value['source_sha256'])
                records.append(value)
                receipts.append(item['sha256'])
        missing = []
        shots = [{'provider': r['kind'], 'source_sha256': r['source_sha256'], **r['facts']}
                 for r in records if r['kind'] in ('fotmob', 'open_xg')]
        if not shots:
            missing.append('NO_PRIOR_SHOT_OBSERVATION')
        if any(v['xg'] is None or v['npxg'] is None for s in shots for v in s['teams'].values()):
            missing.append('INCOMPLETE_SHOT_XG_OR_PENALTY')
        missing.append('NO_VERIFIED_NATIVE_EVENT_STREAM')
        strength, lineups = {}, {}
        rating = latest([r for r in records if r['kind'] == 'ratings'], 'built_at')
        for team in (plan['home_id'], plan['away_id']):
            xi = latest([r for r in records if r['kind'] == 'official_xi' and r['facts']['team_id'] == team],
                        'published_at')
            players = xi['facts']['starters'] if xi else []
            lineups[team] = players or None
            scores = rating['facts']['ratings'][team] if rating else {}
            known = [scores[p] for p in players if p in scores]
            strength[team] = {'rated': len(known), 'missing_players': [p for p in players if p not in scores],
                              'mean': sum(known) / 11 if len(known) == 11 else None}
            if not players:
                missing.append('NO_CONFIRMED_XI_' + team)
            if len(known) < 11:
                missing.append('INCOMPLETE_PRIOR_RATINGS_' + team)
        h, a = (strength[plan[s + '_id']]['mean'] for s in ('home', 'away'))
        source_markets = [r for r in records if r['kind'] == 'market']
        markets = market_paths(source_markets, kickoff, wave)
        if not any(m['waves'][str(wave)] for m in markets):
            missing.append('NO_FRESH_SAME_BOOK_MARKET_AT_WAVE')
        for item in source_markets:
            missing.extend(item['facts']['missing'])
        return append(dest, {'schema': SCHEMA, 'match_id': plan['match_id'], 'plan_sha256': digest(plan),
                             'wave_hours': wave, 'as_of': clock(deadline), 'assembled_at': clock(now), 'receipts': receipts,
                             'shot_observations': shots, 'recent_six': recent_xg(plan, records),
                             'official_xi': lineups, 'xi_strength': strength,
                             'xi_strength_home_minus_away': h - a if h is not None and a is not None else None,
                             'market_paths': markets, 'missing': sorted(set(missing)),
                             'prediction_values_modified': False, 'is_prediction_issue': False})


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    subs = parser.add_subparsers(dest='action', required=True)
    for action in ('ingest', 'freeze'):
        sub = subs.add_parser(action)
        sub.add_argument('--plan', type=Path, required=True)
        sub.add_argument('--store', type=Path, required=True)
        if action == 'ingest':
            sub.add_argument('--capture', type=Path, required=True)
            sub.add_argument('--evidence-root', type=Path, required=True)
        else:
            sub.add_argument('--hours', type=int, choices=HOURS, required=True)
    args = parser.parse_args(argv)
    plan = read(args.plan)
    if args.action == 'ingest':
        record = ingest(plan, read(args.capture), args.evidence_root, args.store)
    else:
        record = freeze(plan, args.hours, args.store)
    print(json.dumps({'sha256': record['sha256'], 'match_id': plan['match_id'], 'action': args.action},
                     ensure_ascii=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
