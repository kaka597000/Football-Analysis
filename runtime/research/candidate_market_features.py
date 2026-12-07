"""Read as-of candidate market prices from retained The Odds API responses."""

from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
from pathlib import Path
import re
import sys
from urllib.parse import parse_qsl, urlsplit

if __package__ in (None, ''):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

try:
    from runtime.quote_contract import (
        CAPTURE_CLOCK_FIELDS, COMPETITION_TO_ODDS_SPORT_KEY, SENSITIVE,
        _resolve_espn_board_sides, aware, canonical_bookmaker, has_proxy_time_metadata,
        normalize_host, public_url, retained_capture_time, safe_content, verify_raw_event_binding,
    )
    from runtime.sharp_consensus_kernel import MAXIMUM_QUOTE_AGE
except ModuleNotFoundError:
    from quote_contract import (
        CAPTURE_CLOCK_FIELDS, COMPETITION_TO_ODDS_SPORT_KEY, SENSITIVE,
        _resolve_espn_board_sides, aware, canonical_bookmaker, has_proxy_time_metadata,
        normalize_host, public_url, retained_capture_time, safe_content, verify_raw_event_binding,
    )
    from sharp_consensus_kernel import MAXIMUM_QUOTE_AGE


ODDS_HOST = 'api.the-odds-api.com'
_ENDPOINT = re.compile(r'/v4/sports/(?P<sport>soccer_[a-z0-9_]+)/(?:events/(?P<event>[A-Za-z0-9_-]+)/)?odds/?')
_SHA256 = re.compile(r'[a-f0-9]{64}')
_TEAM_TOTAL_KEYS = {'team_totals', 'alternate_team_totals'}
_SPREAD_KEYS = {'spreads', 'alternate_spreads'}
_MARKET_KEYS = _TEAM_TOTAL_KEYS | _SPREAD_KEYS
_SECTIONS = ('team_totals', 'spreads', 'redundant_spreads')
_INVALID_INPUT = (AttributeError, KeyError, OSError, OverflowError, RecursionError, TypeError, ValueError)
_LATEST = datetime.max.replace(tzinfo=timezone.utc)


@dataclass(frozen=True, order=True)
class _Capture:
    captured_at: datetime
    source_url: str
    sha256: str
    event_id: str


@dataclass(frozen=True)
class _Prices:
    capture: _Capture
    bookmaker: str
    market_key: str
    quoted_at: datetime
    team: str
    line: float
    prices: tuple

    @property
    def section(self):
        if self.team:
            return 'team_totals'
        return 'spreads' if abs(self.line) > .5 else 'redundant_spreads'

    @property
    def valid_pair(self):
        if not all(len(side) == 1 for side in self.prices):
            return False
        implied = tuple(1 / next(iter(side)) for side in self.prices)
        return 0 < implied[0] / sum(implied) < 1

    @property
    def pair_key(self):
        return self.section, self.bookmaker, self.team, self.line


def _raw_object(items):
    result = dict(items)
    if len(items) != len(result):
        raise ValueError('ambiguous native JSON fields')
    return result


def _invalid_json_constant(_):
    raise ValueError('native response requires standard JSON numbers')


def _raw_response(proof, sha, loaded):
    response = None
    for field in ('payload', 'file'):
        if field not in proof:
            continue
        value = proof[field]
        if field == 'payload' and isinstance(value, (str, bytes)):
            identity = sha, field, value
            if identity in loaded:
                response = loaded[identity]
                continue
            raw = value.encode('utf-8') if isinstance(value, str) else value
        elif field == 'file' and isinstance(value, (str, Path)):
            identity = sha, field, value
            if identity in loaded:
                response = loaded[identity]
                continue
            path = Path(value)
            if not path.is_file():
                raise ValueError('retained raw file required')
            with path.open('rb') as stream:
                raw = stream.read(4_000_001)
        else:
            raise ValueError('raw response bytes or file required')
        if len(raw) > 4_000_000 or hashlib.sha256(raw).hexdigest() != sha:
            raise ValueError('native response checksum or size mismatch')
        response = json.loads(raw.decode('utf-8'), object_pairs_hook=_raw_object, parse_constant=_invalid_json_constant)
        safe_content(response, allow_business_key=True)
        loaded[identity] = response
    return response


def native_odds_request(url):
    """Read the endpoint and requested markets from a native decimal odds URL."""
    public_url(url)
    parsed = urlsplit(url)
    endpoint = _ENDPOINT.fullmatch(parsed.path)
    if normalize_host(url) != ODDS_HOST or parsed.port not in (None, 443) or not endpoint:
        raise ValueError('native soccer odds endpoint required')
    query = defaultdict(list)
    for key, value in parse_qsl(parsed.query, keep_blank_values=True):
        if key.casefold() in SENSITIVE:
            raise ValueError('credential in source URL')
        query[key.casefold()].append(value)
    if query.get('oddsformat', ['decimal']) != ['decimal'] or len(query.get('markets', ())) > 1:
        raise ValueError('ambiguous decimal odds request')
    markets = query.get('markets')
    return endpoint, set(filter(None, markets[0].split(','))) if markets else None


def _sources(fixture, retained):
    captures = fixture.get('candidate_market_captures', [])
    if isinstance(captures, list):
        for capture in captures:
            yield capture, False
    else:
        yield None, False
    snapshots = fixture.get('market_snapshots')
    rows = [*snapshots] if isinstance(snapshots, list) else []
    rows.append(fixture.get('total_quote'))
    for row in rows:
        if isinstance(row, dict) and normalize_host(row.get('source_url')) == ODDS_HOST:
            yield row, True
    for sha, proof in retained.items():
        # A retained per-event response can carry its own receipt without a normalized quote.
        if not isinstance(proof, dict):
            continue
        url = proof.get('url', proof.get('source_url'))
        if normalize_host(url) == ODDS_HOST and (proof.get('provider_match_id') or '/events/' in url):
            yield (dict(proof, sha256=sha) if proof.get('sha256', sha) == sha else None), False


def require_eligible_source_status(item):
    """Apply the same status contract to a response, its receipt and its quoted markets."""
    if (any(item.get(flag) not in (None, False) for flag in ('in_play', 'live', 'stale', 'suspended'))
            or item.get('status') not in (None, 'OK', 'open') or item.get('http_status', 200) != 200
            or item.get('tls_verification_disabled')):
        raise ValueError('capture or market status is ineligible')


def _check_source_claims(item, fixture, capture, sport):
    claims = {
        'match_id': fixture['match_id'], 'provider_match_id': capture.event_id,
        'event_id': capture.event_id, 'sport_key': sport,
        'period': 'regulation_90', 'score_basis': 'regulation_90',
    }
    if any(key in item and item[key] != value for key, value in claims.items()):
        raise ValueError('source identity or period conflict')
    require_eligible_source_status(item)


def source_receipt_matches(proof, sha, url):
    """Check declared source aliases and the clock basis without replacing any claim."""
    return (isinstance(proof, dict) and not has_proxy_time_metadata(proof)
            and all(proof.get(key, sha) == sha for key in ('sha256', 'source_sha256'))
            and all(proof.get(key, url) == url for key in ('url', 'source_url')))


def _capture_proof(fixture, item, reference, retained, capture, sport, cutoff, loaded):
    attached = [item[key] for key in ('source_evidence', 'evidence', 'capture_receipt') if item.get(key) is not None]
    cached = retained.get(capture.sha256)
    donors = [(proof, True) for proof in attached] if reference else [(item, True)]
    if reference and cached is not None:
        donors.append((cached, False))
    timed_receipt = False
    response = None
    for proof, direct in donors:
        if not source_receipt_matches(proof, capture.sha256, capture.source_url):
            raise ValueError('receipt does not identify the same source')
        original = proof.get('capture_receipt')
        if any(key in proof for key in (*CAPTURE_CLOCK_FIELDS, 'capture_receipt')):
            if original is None and (('url' not in proof and 'source_url' not in proof)
                    or direct and not any(key in proof for key in ('sha256', 'source_sha256', 'payload', 'file'))):
                raise ValueError('capture clock has no bound source receipt')
            # A byte cache may hold a separate fetch of identical bytes. Its own
            # clocks must be sound and its receipt cannot attest another fetch.
            receipt = dict(proof, sha256=capture.sha256, url=capture.source_url)
            stamp = retained_capture_time(receipt, cutoff=cutoff if direct else _LATEST)
            if direct and stamp != capture.captured_at:
                raise ValueError('capture receipt clocks disagree')
            timed_receipt |= stamp == capture.captured_at
        for copy in (proof, original):
            if copy is not None:
                if not source_receipt_matches(copy, capture.sha256, capture.source_url):
                    raise ValueError('retained receipt source claims disagree')
                _check_source_claims(copy, fixture, capture, sport)
                parsed = _raw_response(copy, capture.sha256, loaded)
                if parsed is not None:
                    response = parsed
    if not timed_receipt or response is None:
        raise ValueError('missing independent capture receipt or retained response')
    return response


def _board_response(proof, sha, url, loaded):
    response = None
    for item in (proof, proof.get('capture_receipt')):
        if item is None:
            continue
        if not source_receipt_matches(item, sha, url):
            raise ValueError('scoreboard receipt disagrees with retained source')
        require_eligible_source_status(item)
        parsed = _raw_response(item, sha, loaded)
        if response is None:
            response = parsed
    return response


def _identity_board(fixture, item, retained, cutoff):
    # Identity boards are auxiliary and must independently have been available as-of.
    sources = []
    for container in (item, fixture):
        for key in ('identity_evidence', 'provider_event_evidence', 'event_evidence'):
            proof = container.get(key)
            if isinstance(proof, dict) and not (container is item and key == 'identity_evidence'
                                                and item.get('identity_receipt') is not None):
                sources.append((proof.get('sha256'), proof, None))
    if isinstance(item.get('identity_receipt'), dict):
        receipt = item['identity_receipt']
        sha = receipt.get('sha256')
        if isinstance(sha, str):
            proof = item.get('identity_evidence', retained.get(sha))
            sources.append((sha, receipt, proof))
    sources.extend((sha, proof, None) for sha, proof in retained.items())
    loaded = {}
    competition = (fixture.get('competition') or fixture['cohort']).split(':', 1)[0].strip().casefold()
    for sha, receipt, cache in sources:
        try:
            url = receipt['url']
            if not isinstance(sha, str) or not _SHA256.fullmatch(sha):
                continue
            public_url(url)
            endpoint = urlsplit(url)
            if (endpoint.netloc != 'site.api.espn.com'
                    or endpoint.path.rstrip('/') != f'/apis/site/v2/sports/soccer/{competition}/scoreboard'):
                continue
            captured = retained_capture_time(dict(receipt, sha256=sha), cutoff=cutoff)
            parsed = _board_response(receipt, sha, url, loaded)
            if cache is not None:
                if any(key in cache for key in (*CAPTURE_CLOCK_FIELDS, 'capture_receipt')):
                    retained_capture_time(dict(cache, sha256=sha, url=url), cutoff=_LATEST,
                                          expected=captured if cache is item.get('identity_evidence') else None)
                parsed_cache = _board_response(cache, sha, url, loaded)
                parsed = parsed if parsed is not None else parsed_cache
            if _resolve_espn_board_sides(parsed, fixture):
                return parsed
        except _INVALID_INPUT:
            continue
    return None


def _reference_clocks(item, captured_at, cutoff):
    if 'quoted_at' in item and aware(item['quoted_at']) >= captured_at:
        raise ValueError('reference quote clock must precede capture')
    if any(key in item for key in ('origin_cutoff_at', 'origin_created_at', 'origin_channel_created_at')):
        origin_cutoff = aware(item['origin_cutoff_at'])
        origin_created = aware(item['origin_created_at'])
        origin_available = aware(item.get('origin_channel_created_at', item['origin_created_at']))
        if not captured_at <= origin_cutoff <= origin_created <= origin_available <= cutoff:
            raise ValueError('reference was unavailable at fixture cutoff')


def _verified_capture(fixture, item, reference, retained, sport, cutoff, loaded, captures):
    if not isinstance(item, dict):
        raise ValueError('native capture receipt required')
    url = item.get('source_url', item.get('url'))
    endpoint, markets = native_odds_request(url)
    if endpoint['sport'] != sport:
        raise ValueError('native odds competition is inconsistent')
    endpoint_event = endpoint['event']
    requested_markets = _MARKET_KEYS & markets if markets is not None else _MARKET_KEYS
    event_id = item.get('provider_match_id', endpoint_event)
    sha = item.get('source_sha256', item.get('sha256'))
    known_id = fixture.get('provider_match_id') if fixture.get('provider') in (None, 'the-odds-api') else None
    if (not isinstance(event_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]+', event_id)
            or endpoint_event not in (None, event_id) or known_id not in (None, event_id)
            or not isinstance(sha, str) or not _SHA256.fullmatch(sha)):
        raise ValueError('capture source identity is inconsistent')
    if not source_receipt_matches(item, sha, url):
        raise ValueError('capture source binding or clock basis is inconsistent')
    captured_at = retained_capture_time(item, cutoff=cutoff).astimezone(timezone.utc)
    capture = _Capture(captured_at, url, sha, event_id)
    _check_source_claims(item, fixture, capture, sport)
    _reference_clocks(item, captured_at, cutoff)
    response = _capture_proof(fixture, item, reference, retained, capture, sport, cutoff, loaded)
    if (endpoint_event is None and not isinstance(response, list)
            or endpoint_event is not None and not isinstance(response, dict)):
        raise ValueError('native response shape disagrees with endpoint')
    if capture in captures:
        return capture, *captures[capture]
    board = _identity_board(fixture, item, retained, cutoff)
    binding = verify_raw_event_binding(fixture, {'provider_match_id': event_id}, response, ODDS_HOST, identity_board=board)
    if binding['status'] != 'CONFIRMED':
        raise ValueError('native event failed strong fixture binding')
    event = binding['raw_event']
    _check_source_claims(event, fixture, capture, sport)
    if (any(not isinstance(event.get(key), str) or not event[key].strip() for key in ('home_team', 'away_team'))
            or event['home_team'].strip().casefold() == event['away_team'].strip().casefold()
            or has_proxy_time_metadata({key: value for key, value in event.items() if key != 'bookmakers'})
            or not cutoff < aware(event['commence_time']) or not isinstance(event.get('bookmakers'), list)):
        raise ValueError('native pre-match event or bookmaker list required')
    return capture, event, requested_markets


def _market_prices(fixture, event, capture, book, market):
    key = market['key']
    total = key in _TEAM_TOTAL_KEYS
    labels = ('over', 'under') if total else ('home', 'away')
    team_names = {event[f'{side}_team'].strip().casefold(): side for side in ('home', 'away')}
    sport = event['sport_key']
    _check_source_claims(market, fixture, capture, sport)
    quoted_at = aware(market['last_update']).astimezone(timezone.utc)
    if (quoted_at >= capture.captured_at or has_proxy_time_metadata(market)
            or ('quoted_at' in market and aware(market['quoted_at']) != quoted_at)):
        raise ValueError('quote time must be a genuine market clock before capture')
    if not isinstance(market.get('outcomes'), list):
        raise ValueError('native market outcomes required')
    groups = defaultdict(lambda: defaultdict(set))
    for outcome in market['outcomes']:
        _check_source_claims(outcome, fixture, capture, sport)
        if any(aware(outcome[clock]) != quoted_at for clock in ('last_update', 'quoted_at') if clock in outcome):
            raise ValueError('mixed outcome quote clock')
        if any(aware(outcome[clock]) != capture.captured_at for clock in ('captured_at', 'query_time') if clock in outcome):
            raise ValueError('mixed outcome capture clock')
        name = outcome['name'].strip().casefold()
        team = team_names[outcome['description'].strip().casefold()] if total else ''
        side = name if total else team_names[name]
        point, price = outcome['point'], outcome['price']
        if (side not in labels or type(point) not in (float, int) or not math.isfinite(point)
                or not (4 * float(point)).is_integer() or (total and point < 0)
                or type(price) not in (float, int) or not math.isfinite(price) or price <= 1):
            raise ValueError('invalid outcome side, line or decimal price')
        home_or_total_line = -point if side == 'away' else point
        groups[team, float(home_or_total_line or 0)][side].add(float(price))
    return [_Prices(capture, book, key, quoted_at, team, line,
                    tuple(frozenset(sides[label]) for label in labels))
            for (team, line), sides in groups.items()]


def _packets(fixture, capture, event, requested_markets, rejected):
    for book in event['bookmakers']:
        try:
            bookmaker = canonical_bookmaker(book['key']).strip().casefold()
            _check_source_claims(book, fixture, capture, event['sport_key'])
            book_metadata = {key: value for key, value in book.items() if key != 'markets'}
            if (not bookmaker or has_proxy_time_metadata(book_metadata) or not isinstance(book.get('markets'), list)
                    or ('last_update' in book and aware(book['last_update']) >= capture.captured_at)):
                raise ValueError('invalid bookmaker identity or clock')
        except _INVALID_INPUT:
            rejected['INVALID_BOOKMAKER'] += 1
            continue
        for market in book['markets']:
            try:
                if not isinstance(market, dict) or not isinstance(market.get('key'), str):
                    raise ValueError('invalid market block')
                if market['key'] in requested_markets:
                    yield _market_prices(fixture, event, capture, bookmaker, market)
            except _INVALID_INPUT:
                rejected['INVALID_MARKET_OR_OUTCOME'] += 1


def _conflicts(packets):
    by_quote_time = defaultdict(lambda: (set(), set()))
    by_capture_time = defaultdict(set)
    bad = set()
    for packet in packets:
        for row in packet:
            sides = by_quote_time[row.pair_key, row.quoted_at]
            for combined, observed in zip(sides, row.prices):
                combined.update(observed)
            versions = by_capture_time[row.pair_key, row.market_key, row.capture.captured_at]
            versions.add(row.quoted_at)
            if len(versions) > 1 or any(len(side) > 1 for side in sides):
                bad.add(row.pair_key)
    return bad


def _rank(row):
    return row.quoted_at, row.capture, row.market_key


def _eligible(packets, bad):
    by_team_book = defaultdict(list)
    spreads = []
    for packet in packets:
        complete = [row for row in packet if row.valid_pair and row.pair_key not in bad]
        if {row.team for row in complete} == {'home', 'away'}:
            by_team_book[complete[0].bookmaker].append(complete)
        elif complete and not complete[0].team:
            spreads.extend(complete)
    for packets in by_team_book.values():
        capture = max((row for packet in packets for row in packet), key=_rank).capture
        spreads.extend(row for packet in packets for row in packet if row.capture == capture)
    selected = {}
    for row in sorted(spreads, key=_rank):
        selected[row.pair_key] = row
    return [selected[key] for key in sorted(selected)]


def _quote(row):
    first, second = (next(iter(side)) for side in row.prices)
    implied = 1 / first, 1 / second
    share = implied[0] / sum(implied)
    fields = {'team': row.team, 'line': row.line, 'over_share': share} if row.team else {
        'home_line': row.line, 'home_share': share,
    }
    labels = ('over', 'under') if row.team else ('home', 'away')
    return dict(fields, bookmaker=row.bookmaker, market_key=row.market_key, period='regulation_90',
                decimal_odds=dict(zip(labels, (first, second))), quote_time_basis='provider_last_update',
                quoted_at=row.quoted_at.isoformat(), captured_at=row.capture.captured_at.isoformat(),
                provider_match_id=row.capture.event_id, source_sha256=row.capture.sha256,
                source_url=row.capture.source_url)


def _empty(reason, evidence):
    return {section: {'status': 'UNAVAILABLE', 'reason': reason, 'quotes': [], 'evidence': evidence}
            for section in _SECTIONS}


def market_features(fixture, *, max_age=MAXIMUM_QUOTE_AGE):
    """Extract complete native market pairs for the fixture's own pre-match cutoff.

    A standalone ``candidate_market_captures`` list accepts native source receipts
    with ``url``, ``sha256``, capture clocks and raw ``payload`` text or a ``file``.
    League response lists also require ``provider_match_id`` on the receipt.
    Normalized snapshot references use their bound receipt and retained raw bytes.
    The active pool's quote-age limit also applies to these features by default.
    Pass ``max_age=None`` to inventory historical as-of coverage across older prices.
    """
    rejected = Counter()
    try:
        cutoff = aware(fixture['cutoff_at']).astimezone(timezone.utc)
        competition = (fixture.get('competition') or fixture['cohort']).split(':', 1)[0].strip().casefold()
        cohort = (fixture.get('cohort') or competition).split(':', 1)[0].strip().casefold()
        sport = COMPETITION_TO_ODDS_SPORT_KEY[competition]
        if (competition != cohort or not cutoff < aware(fixture['kickoff_at'])
                or not isinstance(fixture['match_id'], str) or not fixture['match_id'].strip()
                or any(fixture.get(key) not in (None, 'regulation_90') for key in ('score_basis', 'period'))
                or (max_age is not None and (not isinstance(max_age, timedelta) or max_age < timedelta(0)))):
            raise ValueError('invalid candidate market fixture context')
    except _INVALID_INPUT:
        return _empty('INVALID_FIXTURE_OR_CUTOFF', {'verified_capture_count': 0, 'rejections': {}})
    retained = fixture.get('quote_source_evidence')
    retained = retained if isinstance(retained, dict) else {}
    loaded, captures = {}, {}
    for item, reference in _sources(fixture, retained):
        try:
            capture, event, markets = _verified_capture(fixture, item, reference, retained, sport, cutoff, loaded, captures)
            captures[capture] = (event, markets)
        except _INVALID_INPUT:
            rejected['INVALID_OR_UNAVAILABLE_CAPTURE'] += 1
    evidence = {'cutoff_at': cutoff.isoformat(), 'verified_capture_count': len(captures), 'rejections': {},
                'max_quote_age_seconds': max_age.total_seconds() if max_age is not None else None}
    if not captures:
        evidence['rejections'] = dict(rejected)
        return _empty('NO_VERIFIED_NATIVE_CAPTURE', evidence)
    if len({capture.event_id for capture in captures}) != 1:
        evidence['rejections'] = dict(rejected)
        return _empty('CONFLICTING_PROVIDER_EVENT_IDS', evidence)
    observed = [packet for capture, (event, markets) in captures.items()
                for packet in _packets(fixture, capture, event, markets, rejected)]
    current = [[row for row in packet if max_age is None or cutoff - row.quoted_at <= max_age] for packet in observed]
    conflicts = _conflicts(current)
    eligible = _eligible(current, conflicts)
    stale = Counter(row.section for packet in observed for row in packet
                    if max_age is not None and cutoff - row.quoted_at > max_age)
    stale_sections = ({row.section for row in _eligible(observed, _conflicts(observed))}
                      if stale.keys() - {row.section for row in eligible} else set())
    result = {}
    for section in _SECTIONS:
        quotes = [_quote(row) for row in eligible if row.section == section]
        conflicts_here = sum(key[0] == section for key in conflicts)
        section_rejections = Counter(rejected)
        if conflicts_here:
            section_rejections['CONFLICTING_SAME_TIME_QUOTES'] = conflicts_here
        if stale[section]:
            section_rejections['STALE_AT_CUTOFF'] = stale[section]
        reason = None if quotes else (
            'CONFLICTING_SAME_TIME_QUOTES' if conflicts_here else
            'STALE_AT_CUTOFF' if section in stale_sections else
            'NO_BILATERAL_TEAM_TOTALS' if section == 'team_totals' else 'NO_COMPLEMENTARY_SPREADS'
        )
        result[section] = {'status': 'AVAILABLE' if quotes else 'UNAVAILABLE', 'reason': reason, 'quotes': quotes,
                           'evidence': dict(evidence, rejections=dict(section_rejections))}
    return result
