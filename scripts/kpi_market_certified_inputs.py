"""Rebuild the 80 + 6 previously reviewed fixtures from retained source evidence."""

import argparse
from collections import Counter, defaultdict
from datetime import timedelta, timezone
import gzip
from hashlib import sha256
from io import BytesIO
import json
from math import isfinite
from pathlib import Path
import re
import sys
import tarfile
import unicodedata
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'runtime'))
from publication import deliver
from research.analysis_freeze import verify
from v2_test.data_contract import aware, digest, public_url


OPTIMIZATION = 'workspace-updates/20261123-kpi-optimization'
BRAZIL = 'workspace-updates/20261115-remaining-nations-brazil'
RETAINED_BRAZIL = 'retained/brazil_retained_inputs.tar.gz'
SUPPLEMENTAL_ARCHIVE = 'source-responses.tar.gz'
PANELS = {'timestamp-certified.jsonl': 80, 'extension-timestamp-certified.jsonl': 6}
REVIEW_FILES = {
    'review_2026_11_22_prior': 'review/all-review-20261122-1255/verified-results.json',
    'review_2026_11_23_latest': 'review/review-20261123-nov22-nonmls/verified-results.json',
}
SPORT_KEYS = {
    'aus.1': 'soccer_australia_aleague',
    'bra.1': 'soccer_brazil_campeonato',
    'eng.1': 'soccer_epl',
    'esp.1': 'soccer_spain_la_liga',
    'fra.1': 'soccer_france_ligue_one',
    'ger.1': 'soccer_germany_bundesliga',
    'ita.1': 'soccer_italy_serie_a',
    'jpn.1': 'soccer_japan_j_league',
    'kor.1': 'soccer_korea_kleague1',
    'ned.1': 'soccer_netherlands_eredivisie',
    'nor.1': 'soccer_norway_eliteserien',
    'swe.1': 'soccer_sweden_allsvenskan',
}
BIG_FIVE = {'eng.1', 'esp.1', 'fra.1', 'ger.1', 'ita.1'}
SIDES = ('home', 'away')
MARKETS = {'h2h': '1x2', 'totals': 'totals'}
MAX_QUOTE_AGE = timedelta(hours=1)
BEIJING = ZoneInfo('Asia/Shanghai')
ESPN_HOSTS = {'site.api.espn.com', 'site.web.api.espn.com'}

# Source spellings reviewed against the canonical team ID, ordered fixture sides,
# competition, and scheduled time in the archived event.
ODDS_TEAM_ALIASES = {
    'espn:7632': 'Atletico Mineiro',
    'espn:90': 'Deportivo La Coruña',
    'espn:3307': 'SC Paderborn',
    'espn:21380': 'HamKam',
    'espn:3039': 'Fredrikstad FK',
    'espn:175': 'RC Lens',
    'espn:3735': 'SC Telstar',
    'espn:2565': 'FC Zwolle',
    'espn:152': 'FC Twente Enschede',
    'espn:2339': 'Djurgardens IF',
    'espn:2950': 'FSV Mainz 05',
    'espn:87': 'Real Racing Club de Santander',
    'espn:127': 'Hamburger SV',
    'espn:97': 'CA Osasuna',
    'espn:3458': 'Atletico Paranaense',
    'espn:105': 'Atalanta BC',
    'espn:6079': 'Bragantino-SP',
    'espn:122': '1. FC Köln',
    'espn:3236': 'Le Havre',
    'espn:93': 'Athletic Bilbao',
    'fotmob:133900': 'Daejeon Citizen',
    'fotmob:133896': 'Ulsan Hyundai FC',
}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def checksum(raw):
    return sha256(raw).hexdigest()


def read_hashed(path, expected):
    raw = path.read_bytes()
    require(checksum(raw) == expected, f'checksum mismatch for {path.name}')
    return raw


def tar_members(raw, prefixes=None):
    entries = {}
    with tarfile.open(fileobj=BytesIO(raw), mode='r|*') as archive:
        for member in archive:
            if prefixes and not member.name.startswith(prefixes):
                continue
            require(member.isfile() and member.name not in entries, 'unexpected archive member')
            entries[member.name] = archive.extractfile(member).read()
    return entries


def supplemental_results(path):
    """Accept the original result directory or its portable, checksummed archive."""
    if path is None or not (path / 'manifest.json').is_file():
        return path
    manifest = json.loads((path / 'manifest.json').read_bytes())
    require(manifest['schema'] == 'WCPP-KPI-SUPPLEMENTAL-RESULTS-1'
            and manifest['archive'] == SUPPLEMENTAL_ARCHIVE, 'supplemental result archive schema')
    raw = read_hashed(path / SUPPLEMENTAL_ARCHIVE, manifest['archive_sha256'])
    require(len(raw) == manifest['archive_bytes'], 'supplemental result archive size')
    files = tar_members(raw)
    index = {entry['file']: entry for entry in manifest['responses']}
    require(set(files) == set(index)
            and len(index) == len(manifest['responses'])
            and all(len(body) == index[name]['bytes'] and checksum(body) == index[name]['sha256']
                    for name, body in files.items()), 'supplemental result member inventory or checksum')
    return files


def archive_jsonl(files, manifest, name):
    entry = manifest['normalized'][name]
    compressed = files[f'normalized/{name}.gz']
    raw = gzip.decompress(compressed)
    lines = raw.splitlines()
    require(checksum(compressed) == entry['gzip_sha256'] and checksum(raw) == entry['sha256']
            and len(lines) == entry['line_count'], f'normalization checksum or count mismatch for {name}')
    return [json.loads(line) for line in lines]


def named_club(name):
    name = unicodedata.normalize('NFKD', name.casefold().replace('ø', 'o').replace('&', ' and '))
    name = ''.join(char for char in name if not unicodedata.combining(char))
    clubs = re.findall(r'\w+', name)
    if clubs and clubs[0] == 'fc':
        clubs.pop(0)
    if clubs and clubs[-1] == 'fc':
        clubs.pop()
    return ' '.join(clubs)


def frozen_fixture(row, freeze, expected_hash):
    fixture = verify(freeze)['fixture']
    scope = {key: freeze[key] for key in ('match_id', 'stage', 'track')}
    require(freeze['record_sha256'] == expected_hash and freeze['previous_sha256'] is None
            and freeze['freeze_id'] == f'{digest(scope)[:16]}-v000001'
            and freeze['match_id'] == row['match_id']
            and freeze['evaluation_slot'] == 'FIRST_PREMATCH'
            and freeze['stage'] == 'prematch' and freeze['revision'] == 1, 'first freeze identity')
    for key in ('match_id', 'cohort', 'stage', *SIDES):
        require(row[key] == fixture[key], f'first freeze {key} mismatch')
    require(fixture['identity_verified'] is True and fixture['home'] != fixture['away']
            and fixture['score_basis'] == row['score_basis'] == 'regulation_90', 'fixture and scoring scope')
    cutoff, scheduled, actual = (aware(value) for value in (
        row['cutoff_at'], row['kickoff_at'], row.get('actual_kickoff_at', row['kickoff_at']),
    ))
    require(cutoff == aware(fixture['cutoff_at']) and scheduled == aware(fixture['kickoff_at'])
            and cutoff <= aware(freeze['recorded_at']) < scheduled <= actual
            and actual + timedelta(minutes=90) <= aware(row['observed_at'])
            and row['game_date'] == scheduled.astimezone(timezone.utc).date().isoformat(), 'fixture chronology')
    return fixture


def prices_valid(prices):
    return all(type(price) in (int, float) and isfinite(price) and price > 1 for price in prices)


def raw_market_books(event, *, line, query, cutoff):
    """Use only market-row clocks and one unambiguous quote per feed book and market."""
    names = {
        'h2h': {event['home_team']: 'home', 'Draw': 'draw', event['away_team']: 'away'},
        'totals': {'Over': 'over', 'Under': 'under'},
    }
    require(len(names['h2h']) == 3 and query <= cutoff < aware(event['commence_time']), 'raw event clock or sides')
    groups = defaultdict(dict)
    rejected = Counter()
    for book in event['bookmakers']:
        book_key = book['key']
        # The API names its EU exchange feed Betfair. Give it the exchange name
        # used by the existing sharp-weight definition.
        book_name = 'betfair exchange' if book_key == 'betfair_ex_eu' else book['title'].strip().casefold()
        require(book_name and book_key, 'book identity')
        for row in book['markets']:
            market = row['key']
            if market not in MARKETS:
                continue
            outcomes = row['outcomes']
            if market == 'totals':
                points = [outcome.get('point') for outcome in outcomes]
                if any(type(point) not in (int, float) or point != line for point in points):
                    rejected['different_total_line'] += 1
                    continue
            if (len(outcomes) != len(names[market])
                    or {outcome.get('name') for outcome in outcomes} != set(names[market])
                    or not prices_valid(outcome.get('price') for outcome in outcomes)):
                rejected['incomplete_or_invalid_market'] += 1
                continue
            quote = {
                'book_key': book_key,
                'quoted_at': row.get('last_update'),
                'prices': {names[market][outcome['name']]: outcome['price'] for outcome in outcomes},
            }
            # Include all same-book candidate rows in the conflict check.
            groups[book_name, market][digest(quote)] = quote

    accepted = {market: {} for market in MARKETS}
    for (book, market), quotes in groups.items():
        if len(quotes) != 1:
            rejected['conflicting_book_market'] += 1
            continue
        quote, = quotes.values()
        try:
            quoted = aware(quote['quoted_at'])
        except ValueError:
            rejected['missing_or_invalid_market_clock'] += 1
            continue
        if quoted > query or cutoff - quoted > MAX_QUOTE_AGE:
            rejected['late_or_stale_market_clock'] += 1
            continue
        accepted[market][book] = quote
    return accepted, rejected


def verify_primary_market(row, fixture, event, market_url, captures):
    market = row['market']
    total = fixture['total_quote']
    book = total['bookmaker'].strip().casefold()
    line = total['line']
    query, cutoff = aware(total['query_time']), aware(row['cutoff_at'])
    require(total['verified'] is True and total['match_id'] == row['match_id']
            and total['provider'] == 'the-odds-api' and total['market'] == 'standard_total'
            and total['source_url'] == market_url and book == market['bookmaker'].casefold()
            and type(line) in (int, float) and isfinite(line) and 0 <= line <= 20
            and (line * 4) % 1 == 0 and market['total']['line'] == line, 'frozen actual-line quote')
    require(aware(event['commence_time']) == aware(row['kickoff_at'])
            and event['sport_key'] == SPORT_KEYS[row['cohort']], 'raw odds event league and scheduled time')
    primary = {}
    for raw_kind, normalized in MARKETS.items():
        raw = captures[raw_kind][book]
        prices = market['h2h'] if raw_kind == 'h2h' else {'over': total['over_odds'], 'under': total['under_odds']}
        declared_time = market['h2h_quoted_at'] if raw_kind == 'h2h' else market['total_quoted_at']
        require(raw['prices'] == prices and aware(raw['quoted_at']) == aware(declared_time),
                f'raw and normalized primary {raw_kind} mismatch')
        matching_rows = [snapshot for snapshot in fixture['market_snapshots']
                         if snapshot['market'] == normalized and snapshot['bookmaker'].casefold() == book
                         and snapshot['source_sha256'] == total['source_sha256']
                         and aware(snapshot['query_time']) == query]
        require(bool(matching_rows), f'frozen primary {raw_kind} missing')
        for snapshot in matching_rows:
            require(snapshot['match_id'] == row['match_id']
                    and snapshot.get('provider_match_id', event['id']) == event['id']
                    and snapshot['source_url'] == market_url
                    and snapshot.get('period', 'regulation_90') == 'regulation_90'
                    and snapshot['line'] == (line if raw_kind == 'totals' else None)
                    and snapshot['decimal_odds'] == prices
                    and aware(snapshot['quoted_at']) == aware(raw['quoted_at'])
                    and timedelta(0) <= cutoff - aware(snapshot['quoted_at']) <= MAX_QUOTE_AGE,
                    f'frozen primary {raw_kind} mismatch')
        primary[raw_kind] = matching_rows[0]
    require(market['total'] == dict(captures['totals'][book]['prices'], line=line)
            and aware(total['quoted_at']) == aware(market['quoted_at']) == aware(market['total_quoted_at']),
            'primary total clock, price or line')
    return book, primary


def reviewed_result(row, document):
    entries = document if isinstance(document, list) else document.values()
    candidates = [entry for entry in entries if isinstance(entry, dict) and entry.get('match_id') == row['match_id']]
    require(len(candidates) == 1, 'unique archived score receipt required')
    result = candidates[0]
    for key in ('cohort', 'stage', *SIDES, 'score_basis', 'home_goals', 'away_goals'):
        require(result[key] == row[key], f'archived score receipt {key} mismatch')
    require(result['status'] in ('completed', 'FT')
            and result.get('event_status', 'FT') == 'FT'
            and aware(result['kickoff_at']) == aware(row['kickoff_at'])
            and aware(result.get('observed_provider_kickoff_at', result['kickoff_at']))
                == aware(row.get('actual_kickoff_at', row['kickoff_at']))
            and aware(result['observed_at']) == aware(row['observed_at'])
            and result['source_url'] == row['result_source_url'], 'archived result receipt chronology and source')
    return result


def qualified_result_ref(ref, actual):
    public_url(ref['url'])
    observed = ref.get('observed_at') or ref['retrieved_at']
    require(aware(observed) >= actual + timedelta(minutes=90), 'result source observed before full time')
    return {'url': ref['url'], 'sha256': ref['sha256'], 'observed_at': observed}


def espn_result(row, body, url):
    match_id = row['match_id'].removeprefix('espn:')
    header = body['header']
    events = header['competitions']
    actual = aware(row.get('actual_kickoff_at', row['kickoff_at']))
    require(row['match_id'].startswith('espn:') and str(header['id']) == match_id and len(events) == 1
            and header['league']['slug'] == row['cohort']
            and parse_qs(urlsplit(url).query).get('event') == [match_id],
            'ESPN event and league identity')
    event, = events
    state = event['status']
    require(str(event['id']) == match_id and aware(event['date']) == actual
            and state['type']['completed'] is True and state['type']['name'] == 'STATUS_FULL_TIME'
            and state.get('period', 2) == 2 and body['format']['regulation']['periods'] == 2,
            'ESPN kickoff or regulation status')
    teams = {entry['homeAway']: entry for entry in event['competitors']}
    require(len(event['competitors']) == 2 and set(teams) == set(SIDES), 'ESPN ordered sides')
    names = {}
    for side, competitor in teams.items():
        team = competitor['team']
        goals = row[side + '_goals']
        halves = competitor['linescores']
        require(row[side] == f"espn:{team['id']}" and len(halves) == 2
                and sum(int(half['displayValue']) for half in halves) == goals
                and str(competitor['score']) == str(goals), 'ESPN team or two-half score')
        names[side] = {value for key, value in team.items()
                       if key in ('name', 'displayName', 'shortDisplayName', 'location') and value}
    return names


def fotmob_result(row, body, url):
    general, header = body['general'], body['header']
    status = header['status']
    actual = aware(row.get('actual_kickoff_at', row['kickoff_at']))
    match_id = str(general['matchId'])
    require(parse_qs(urlsplit(url).query).get('matchId') == [match_id]
            and aware(general['matchTimeUTCDate']) == aware(status['utcTime']) == actual
            and general['finished'] is True and status['finished'] is True
            and not status.get('cancelled') and not status.get('awarded')
            and status['reason']['short'] == 'FT'
            and not status['halfs'].get('firstExtraHalfStarted') and not status.get('whoLostOnPenalties'),
            'FotMob kickoff or regulation status')
    teams = header['teams']
    require(len(teams) == 2, 'FotMob ordered sides')
    for side, team in zip(SIDES, teams):
        entity = str(general[side + 'Team']['id'])
        require(str(team['id']) == entity and type(team['score']) is int
                and team['score'] == row[side + '_goals'], 'FotMob team or score')
        if row['match_id'].startswith('fotmob:'):
            require(row['match_id'] == f'fotmob:{match_id}' and row[side] == f'fotmob:{entity}'
                    and row['cohort'] == 'kor.1' and general['parentLeagueId'] == 9080,
                    'primary FotMob event and league identity')
    return {side: {team['name']} for side, team in zip(SIDES, teams)}


def kleague_result(row, body, ref):
    fields = dict(part.split('=') for part in ref['request_note'].removeprefix('POST ').split('&'))
    data = body['data']
    require(body['resultCode'] == '200' and data['gameStatus'] == 'FE'
            and row['cohort'] == 'kor.1' and not data['EfirstHalf'] and not data['EsecondHalf']
            and tuple(data[side + 'Goal'] for side in SIDES) == tuple(row[side + '_goals'] for side in SIDES),
            'official K League regulation result')
    for period, name in enumerate(('firstHalf', 'secondHalf'), 1):
        require(bool(data[name]) and all(
            event['leagueId'] == int(fields['meetSeq']) == 1
            and event['gameId'] == int(fields['gameId']) and event['halfType'] == period
            and event['year'] == int(fields['year']) == aware(row['kickoff_at']).year
            for event in data[name]), 'official K League season, league or event')


def score_refs(row, files, manifest, retained, ref):
    mid = row['match_id']
    if ref is not None:
        raw_file = ref['raw_result_path'].split('!', 1)[1]
        raw = retained[raw_file]
        require(ref['raw_result_sha256'] == row['result_source_sha256']
                and ref['result_url'] == row['result_source_url']
                and aware(ref['observed_at']) == aware(row['observed_at']), 'retained Brazil result reference')
        source = {'url': ref['result_url'], 'sha256': ref['raw_result_sha256'], 'observed_at': ref['observed_at']}
        return [(source, f'{RETAINED_BRAZIL}!{raw_file}', raw)], None
    paths = manifest['wcpp_result_proofs'][mid]
    if row.get('result_proof_sha256'):
        proof, = paths
        require(checksum(files[proof]) == row['result_proof_sha256'], 'supplemental score receipt checksum')
        result = reviewed_result(row, json.loads(files[proof]))
        return [(entry, None, None) for entry in result['score_sources']], proof
    proof = REVIEW_FILES[row['partition']]
    result = reviewed_result(row, json.loads(files[proof]))
    source = result['sources']
    refs = source.values() if isinstance(source, dict) else source
    output = []
    for entry in refs:
        raw_file = f"raw/result/{entry['sha256']}.json"
        require(raw_file in paths, 'raw result reference missing from archive index')
        output.append((entry, raw_file, files[raw_file]))
    return output, proof


def regulation_evidence(row, refs, receipt, extra_results):
    actual = aware(row.get('actual_kickoff_at', row['kickoff_at']))
    records, names = [], {side: set() for side in SIDES}
    for ref, member, raw in refs:
        evidence = qualified_result_ref(ref, actual)
        if raw is None and extra_results is not None:
            member = f"extra-results:{ref['file']}"
            if isinstance(extra_results, dict):
                raw = extra_results[ref['file']]
            else:
                folder = extra_results.resolve()
                path = (folder / ref['file']).resolve()
                require(path.is_relative_to(folder), 'supplemental result source path')
                raw = path.read_bytes()
        if raw is not None:
            require(checksum(raw) == evidence['sha256'], 'raw result checksum mismatch')
        evidence.update({'raw_verified': False, 'file': member})
        source = urlsplit(ref['url'])
        if raw is not None and source.hostname in ESPN_HOSTS | {'www.fotmob.com'}:
            parser = espn_result if source.hostname in ESPN_HOSTS else fotmob_result
            for side, team_names in parser(row, json.loads(raw), ref['url']).items():
                names[side].update(team_names)
            evidence['raw_verified'] = True
        elif raw is not None and source.hostname == 'www.kleague.com' and source.path.endswith('/matchInfo.do'):
            kleague_result(row, json.loads(raw), ref)
            evidence['raw_verified'] = True
        elif raw is None and source.hostname in ESPN_HOSTS and receipt is not None:
            checked = ref['validation']
            match_id = row['match_id'].removeprefix('espn:')
            sides = {team['homeAway']: team for team in checked['teams']}
            require(checked['header_event_id'] == checked['competition_event_id'] == match_id
                    and checked['league_slug_returned'] == row['cohort']
                    and checked['status'] == 'FT' and checked['score_is_ft_regular_time'] is True
                    and checked['regulation']['periods'] == 2 and aware(checked['date_utc']) == actual,
                    'supplemental ESPN validation receipt')
            for side, team in sides.items():
                require(f"espn:{team['id']}" == row[side] and int(team['score']) == row[side + '_goals'],
                        'supplemental ESPN result team or score')
                names[side].add(team['name'])
        records.append(evidence)
    require(all(names.values()), 'no verified result identity or score receipt')
    return records, names


def paired_books(captures, kind):
    return {book: quote['prices'] for book, quote in captures[kind].items()}


def fixture_input(row, files, manifest, retained, old_refs, old_market, extra_results):
    match_id = row['match_id']
    require(row['timestamp_certified'] is True and row['historical_proxy'] is False
            and all(type(row[side + '_goals']) is int and 0 <= row[side + '_goals'] < 25 for side in SIDES),
            'normalized timestamp and regulation result')
    ref = old_refs.get(match_id) if 'freeze_reference' not in row else None
    if ref is not None:
        freeze_name = ref['freeze_path'].split('!', 1)[1]
        freeze_bytes = retained[freeze_name]
        freeze_member = f'{RETAINED_BRAZIL}!{freeze_name}'
        require(checksum(freeze_bytes) == ref['freeze_file_sha256']
                and ref['freeze_id'] == row['freeze_id']
                and ref['freeze_record_sha256'] == row['freeze_record_sha256'], 'retained Brazil freeze reference')
        freeze_hash = ref['freeze_record_sha256']
    else:
        freeze_member = manifest['wcpp_frozen_records'][match_id]
        freeze_bytes = files[freeze_member]
        freeze_hash = row['freeze_reference']['sha256']
        require(freeze_member == f"issued/{row['freeze_reference']['freeze_id']}.json", 'freeze member identity')
    freeze = json.loads(freeze_bytes)
    fixture = frozen_fixture(row, freeze, freeze_hash)
    quote, market = fixture['total_quote'], row['market']
    provider_id = (ref or market)['provider_match_id']
    market_hash = quote['source_sha256']
    if ref is not None:
        source = json.loads(old_market[ref['market_raw_path'].split('!', 1)[1].replace('odds.json', 'source-metadata.json')])
        old_archive, raw_member = ref['market_raw_path'].split('!', 1)
        response = old_market[raw_member]
        market_member = f'{old_archive}!{raw_member}'
        require(ref['market_raw_sha256'] == source['odds']['sha256'] == market_hash
                and aware(quote['query_time']) == aware(ref['captured_at']) == aware(source['odds']['captured_at'])
                and source['odds']['http_status'] == 200, 'retained Brazil odds reference')
        market_url = source['odds']['url']
    else:
        require(market['market_source_sha256'] == market_hash
                and aware(market['query_time']) == aware(quote['query_time']), 'normalized market source reference')
        proof = manifest['wcpp_pregame_proofs'][market_hash]
        market_member = proof['archive_path']
        response = files[market_member]
        market_url = proof['source_url']
        require(market_url == market['market_source_url'], 'raw market source URL mismatch')
    public_url(market_url)
    require(urlsplit(market_url).hostname == 'api.the-odds-api.com'
            and urlsplit(market_url).path.rstrip('/') == f"/v4/sports/{SPORT_KEYS[row['cohort']]}/odds"
            and checksum(response) == market_hash, 'raw market source or checksum')
    events = [event for event in json.loads(response) if event['id'] == provider_id]
    require(len(events) == 1, 'unique provider event required')
    event, = events
    query, cutoff = aware(quote['query_time']), aware(fixture['cutoff_at'])
    line = quote['line']
    captures, rejected = raw_market_books(event, line=line, query=query, cutoff=cutoff)
    book, primary = verify_primary_market(row, fixture, event, market_url, captures)

    refs, receipt = score_refs(row, files, manifest, retained, ref)
    results, result_names = regulation_evidence(row, refs, receipt, extra_results)
    actual = aware(row.get('actual_kickoff_at', row['kickoff_at']))
    names = {}
    for side in SIDES:
        label = fixture.get(side + '_name') or event[side + '_team']
        variants = result_names[side] | {label if fixture.get(side + '_name') else ''}
        if fixture[side] in ODDS_TEAM_ALIASES:
            variants.add(ODDS_TEAM_ALIASES[fixture[side]])
        require(named_club(event[side + '_team']) in {named_club(name) for name in variants},
                f'odds and result {side} team identity')
        names[side + '_name'] = label
    wdl_books, total_books = (paired_books(captures, kind) for kind in MARKETS)
    evidence_type = ('AS_OF_RAW_MARKET_RAW_REGULATION_RESULT'
                     if any(source['raw_verified'] for source in results)
                     else 'AS_OF_RAW_MARKET_ARCHIVED_REGULATION_RECEIPT')
    return {
        **{key: row[key] for key in ('match_id', 'cohort', 'game_date', 'stage', *SIDES,
                                     'home_goals', 'away_goals', 'score_basis', 'partition',
                                     'kickoff_at', 'cutoff_at', 'observed_at')},
        **names,
        'game_date_bjt': actual.astimezone(BEIJING).date().isoformat(),
        'season': str(fixture['season']) if fixture.get('season') is not None else None,
        'actual_kickoff_at': actual.isoformat(),
        'kickoff_changed': actual != aware(row['kickoff_at']),
        'provider_match_id': provider_id,
        'line': line,
        'quarter_line': int(line * 4) % 2 == 1,
        'bookmaker': book,
        'wdl_prices': wdl_books[book],
        'total_prices': total_books[book],
        'books_wdl': wdl_books,
        'books_total': total_books,
        'books_aligned': sorted(wdl_books.keys() & total_books.keys()),
        'frozen_books_wdl': {book: primary['h2h']['decimal_odds']},
        'frozen_books_total': {book: primary['totals']['decimal_odds']},
        'frozen_provider_match_id': all('provider_match_id' in snapshot for snapshot in primary.values()),
        'evidence_type': evidence_type,
        'historical_replay_only': True,
        'market_evidence': {
            'source_url': market_url, 'source_sha256': market_hash, 'file': market_member,
            'query_time': quote['query_time'], 'book_quotes': captures, 'rejected': dict(rejected),
            'home_team': event['home_team'], 'away_team': event['away_team'],
            'query_time_source': 'retained HTTP metadata' if ref is not None else 'first freeze',
        },
        'result_evidence': {
            'sources': results,
            'review_receipt': receipt,
            'review_receipt_sha256': checksum(files[receipt]) if receipt is not None else None,
            'observation_basis': ref['observation_basis'] if ref is not None else 'archived review source capture',
        },
        'freeze_evidence': {
            'freeze_id': freeze['freeze_id'], 'track': freeze['track'], 'file': freeze_member,
            'record_sha256': freeze_hash, 'recorded_at': freeze['recorded_at'],
        },
    }


def audit_overlap(rows, proxies):
    panel_dates = {row['game_date'] for row in rows}
    panel_league_dates = {(row['cohort'], row['game_date']) for row in rows}
    panel_fixtures = {(row['cohort'], row['game_date'], named_club(row['home_name']), named_club(row['away_name']))
                      for row in rows}
    panel_ids = {row['match_id'] for row in rows}
    groups = defaultdict(list)
    for row in proxies:
        groups[row['partition']].append(row)
    result = {}
    for partition, group in sorted(groups.items()):
        dates = {row['game_date'] for row in group}
        shared = [row for row in group if (row['cohort'], row['game_date']) in panel_league_dates]
        result[partition] = {
            'n': len(group),
            'first_date': min(dates),
            'last_date': max(dates),
            'shared_dates': sorted(dates & panel_dates),
            'shared_match_ids': sorted({row['match_id'] for row in group} & panel_ids),
            'same_league_date_rows': len(shared),
            'same_normalized_ordered_fixture_rows': sum(
                (row['cohort'], row['game_date'], named_club(row['home']), named_club(row['away'])) in panel_fixtures
                for row in shared),
        }
    return result


def rebuild(data_root, extra_results=None):
    extra_results = supplemental_results(extra_results)
    optimization = data_root / OPTIMIZATION
    assets = json.loads((optimization / 'source-assets-readback.json').read_bytes())
    files = tar_members(read_hashed(optimization / 'source-assets.tar.gz', assets['archive_sha256']), (
        'ASSET-MANIFEST.json', 'normalized/', 'issued/', 'raw/open-pregame/', 'raw/result/', 'review/', 'retained/',
    ))
    manifest = json.loads(files.pop('ASSET-MANIFEST.json'))
    require(manifest['schema'] == 'WCPP-KPI-PORTABLE-1'
            and all(checksum(raw) == manifest['files'][name] for name, raw in files.items()),
            'source asset manifest checksum')
    retained = tar_members(files[RETAINED_BRAZIL])
    old_refs = {entry['match_id']: entry for entry in json.loads(files['retained/actual_current_sources.json'])['rows']}
    brazil = data_root / BRAZIL
    archive = json.loads((brazil / 'manifest.json').read_bytes())
    old_market = tar_members(read_hashed(brazil / archive['archive'], archive['archive_sha256']), (
        'recovered-workspace-20261102/WCPP/reports/remaining-nations-brazil-20261115-0240/validated-market-brazil/',
    ))
    rows = []
    for name, expected_count in PANELS.items():
        panel = archive_jsonl(files, manifest, name)
        require(len(panel) == expected_count, f'archived population count for {name}')
        for row in panel:
            try:
                rows.append(fixture_input(row, files, manifest, retained, old_refs, old_market, extra_results))
            except (KeyError, ValueError, TypeError) as problem:
                raise ValueError(f"{row['match_id']}: {problem}") from problem
    rows.sort(key=lambda row: (aware(row['kickoff_at']), row['match_id']))
    require(len(rows) == len({r['match_id'] for r in rows}) == len({r['provider_match_id'] for r in rows})
            == len({(r['cohort'], r['game_date'], r['home'], r['away']) for r in rows}),
            'duplicate canonical, market or date-and-side fixture')
    audit = {
        'population': len(rows),
        'fit_or_selection_during_capture': False,
        'previously_evaluated_population': len(rows),
        'previous_evaluation': f'{OPTIMIZATION}/robustness.json',
        'extends_previously_evaluated_population': 0,
        'formal_prospective_population': 0,
        'input_archive_sha256': assets['archive_sha256'],
        'additional_brazil_archive_sha256': archive['archive_sha256'],
        'by_cohort': dict(Counter(r['cohort'] for r in rows)),
        'big_five': sum(row['cohort'] in BIG_FIVE for row in rows),
        'quarter_lines': sum(row['quarter_line'] for row in rows),
        'by_game_date_utc': dict(Counter(r['game_date'] for r in rows)),
        'by_game_date_bjt': dict(Counter(r['game_date_bjt'] for r in rows)),
        'by_partition': dict(Counter(r['partition'] for r in rows)),
        'by_evidence_type': dict(Counter(r['evidence_type'] for r in rows)),
        'duplicate_fixture_identities': 0,
        'multiple_wdl_books': sum(len(r['books_wdl']) > 1 for r in rows),
        'multiple_same_line_total_books': sum(len(r['books_total']) > 1 for r in rows),
        'multiple_same_capture_book_pairs': sum(len(r['books_aligned']) > 1 for r in rows),
        'kickoff_changed_matches': [r['match_id'] for r in rows if r['kickoff_changed']],
        'modern_five_league_overlap': audit_overlap(rows, archive_jsonl(files, manifest, 'closing-proxy.jsonl')),
        'additional_leagues_overlap': audit_overlap(rows, archive_jsonl(files, manifest, 'extension-closing-proxy.jsonl')),
    }
    return rows, audit


def main():
    command = argparse.ArgumentParser(description=__doc__)
    command.add_argument('--data', type=Path, required=True)
    command.add_argument('--out', type=Path, required=True)
    command.add_argument('--audit-out', type=Path)
    command.add_argument('--extra-results', type=Path,
                         help='optional archived supplemental-results or preserved scope-review results directory')
    args = command.parse_args()
    rows, audit = rebuild(args.data, args.extra_results)
    encoded = ''.join(json.dumps(row, sort_keys=True, ensure_ascii=False, allow_nan=False) + '\n' for row in rows)
    audit['output_sha256'] = checksum(encoded.encode())
    require(args.audit_out is None or args.out.resolve() != args.audit_out.resolve(), 'distinct output and audit paths')
    args.out.parent.mkdir(parents=True, exist_ok=True)
    deliver(args.out, encoded.encode())
    if args.audit_out is not None:
        args.audit_out.parent.mkdir(parents=True, exist_ok=True)
        deliver(args.audit_out, (json.dumps(audit, sort_keys=True, indent=2, ensure_ascii=False) + '\n').encode())
    print(json.dumps(audit, sort_keys=True, indent=2, ensure_ascii=False))


if __name__ == '__main__':
    main()
