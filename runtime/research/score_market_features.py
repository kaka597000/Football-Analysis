"""Read-only score-related market evidence parser (BTTS, alternate totals, OddsPapi & API-Football).

Strictly pure-Python stdlib (no numpy/scipy) and strictly read-only:
- Does NOT alter WCPP-SHARP-KERNEL-1 primary / top3 / wdl / full_win_total outputs.
- Enforces the 60-minute genuine upstream quote freshness hard contract
  (``quoted_at < captured_at <= cutoff < kickoff`` and ``cutoff - quoted_at <= max_age``).
- Never substitutes ``captured_at`` / ``fetched_at`` / ``query_time`` for genuine provider
  ``last_update`` / ``update`` / ``changedAt``.
- Rejects one-sided lines/cells explicitly as ``ONE_SIDED_ONLY``.
- Supports OddsPapi v4 Market 10336 (Correct Score Full Time) with Betfair Exchange
  Back/Lay mid-probability pricing and Pinnacle active odds, plus API-Football fallback.
"""
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
from pathlib import Path
import re
import stat
import statistics
import sys
from urllib.parse import parse_qsl, urlsplit

if __package__ in (None, ''):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

try:
    from runtime.automation.oddspapi_correct_score_snapshot import (
        COMPETITION_TO_ODDSPAPI_TOURNAMENT_ID,
        CORRECT_SCORE_MARKET_ID as ODDSPAPI_CORRECT_SCORE_MARKET_ID,
        MARKET_10336_OUTCOME_MAP,
        ODDSPAPI_HOST,
        ODDSPAPI_SOCCER_SPORT_ID,
        ODDSPAPI_TOURNAMENT_ID_TO_COMPETITION,
    )
    from runtime.quote_contract import (
        API_FOOTBALL_HOST,
        CAPTURE_CLOCK_FIELDS,
        COMPETITION_TO_API_FOOTBALL_LEAGUE_ID,
        COMPETITION_TO_ODDS_SPORT_KEY,
        KICKOFF_TIME_TOLERANCE,
        _api_football_event_id,
        _api_football_has_errors,
        _find_api_football_odds_entries,
        _resolve_espn_board_sides,
        aware,
        canonical_bookmaker,
        cross_competition_alias_sides_conflict,
        has_proxy_time_metadata,
        normalize_host,
        public_url,
        resolve_fixture_team_identities,
        resolve_reviewed_team_alias,
        retained_capture_time,
        safe_content,
        verify_raw_event_binding,
    )
    from runtime.research.candidate_market_contract import (
        ODDS_HOST,
        native_odds_request,
        require_eligible_source_status,
        source_receipt_matches,
    )
except ModuleNotFoundError:
    from automation.oddspapi_correct_score_snapshot import (
        COMPETITION_TO_ODDSPAPI_TOURNAMENT_ID,
        CORRECT_SCORE_MARKET_ID as ODDSPAPI_CORRECT_SCORE_MARKET_ID,
        MARKET_10336_OUTCOME_MAP,
        ODDSPAPI_HOST,
        ODDSPAPI_SOCCER_SPORT_ID,
        ODDSPAPI_TOURNAMENT_ID_TO_COMPETITION,
    )
    from quote_contract import (
        API_FOOTBALL_HOST,
        CAPTURE_CLOCK_FIELDS,
        COMPETITION_TO_API_FOOTBALL_LEAGUE_ID,
        COMPETITION_TO_ODDS_SPORT_KEY,
        KICKOFF_TIME_TOLERANCE,
        _api_football_event_id,
        _api_football_has_errors,
        _find_api_football_odds_entries,
        _resolve_espn_board_sides,
        aware,
        canonical_bookmaker,
        cross_competition_alias_sides_conflict,
        has_proxy_time_metadata,
        normalize_host,
        public_url,
        resolve_fixture_team_identities,
        resolve_reviewed_team_alias,
        retained_capture_time,
        safe_content,
        verify_raw_event_binding,
    )
    from research.candidate_market_contract import (
        ODDS_HOST,
        native_odds_request,
        require_eligible_source_status,
        source_receipt_matches,
    )


MAXIMUM_QUOTE_AGE = timedelta(hours=1)
MAX_RAW_BYTES = 8 * 1024 * 1024
SCORE_MARKET_KEYS = ('btts', 'alternate_totals', 'correct_score')
REASON_CODES = frozenset({
    'STALE_OVER_60M',
    'NOT_REQUESTED',
    'MARKET_NOT_OPEN',
    'ONE_SIDED_ONLY',
    'IDENTITY_CONFLICT',
    'MISSING_RECEIPT',
})
MONOTONICITY_TOLERANCE = 1e-6

_SHA256 = re.compile(r'[a-f0-9]{64}')
_SCORE_CELL_RE = re.compile(r'^\s*(\d+)\s*[:\-]\s*(\d+)\s*$')
_OVER_UNDER_RE = re.compile(r'^\s*(over|under)\s+([0-9]+(?:\.[0-9]+)?)\s*$', re.IGNORECASE)
_EXACT_GOALS_RE = re.compile(r'^\s*(?:(\d+)\+?|more\s+(\d+)|(\d+)\s+or\s+more)\s*$', re.IGNORECASE)
_ODDSPAPI_FIXTURE_ID_RE = re.compile(r'[A-Za-z0-9_-]+')
_ODDSPAPI_PREGAME_NAMES = frozenset({'pre-game', 'pregame', 'scheduled', 'not started', 'ns', 'upcoming'})
_ODDSPAPI_EXCHANGE_SLUGS = frozenset({'betfair-ex', 'orbitx', 'matchbook', 'smarkets', 'fair999-ex', 'piwi247-ex', 'sharpxch'})
_REGIONAL_CHANNEL_SUFFIX_RE = re.compile(
    r'(?:(?:[_\-\s]+)(?:ex|sb|exchange|sportsbook))?'
    r'(?:[_\-\s]+)(?:uk|eu|us2?|au|ie|fr|de|es|it|se|nl)$',
    re.IGNORECASE,
)
_INVALID_INPUT = (AttributeError, KeyError, OSError, OverflowError, RecursionError, TypeError, ValueError)
_LATEST = datetime.max.replace(tzinfo=timezone.utc)


def sharp_bookmaker_family(bookmaker):
    """Map canonical bookmaker key/name to its sharp family or None."""
    if not isinstance(bookmaker, str):
        return None
    norm = canonical_bookmaker(bookmaker).strip().casefold()
    if norm == 'pinnacle' or norm.startswith('pinnacle+'):
        return 'pinnacle'
    if norm == 'bet365':
        return 'bet365'
    if norm == 'betfair' or norm.startswith('betfair'):
        return 'betfair'
    return None


def bookmaker_family(bookmaker):
    """Collapse multi-region/multi-channel bookmaker keys to one independent bookmaker family."""
    if not isinstance(bookmaker, str) or not bookmaker.strip():
        return None
    sharp = sharp_bookmaker_family(bookmaker)
    if sharp is not None:
        return sharp
    norm = canonical_bookmaker(bookmaker).strip().casefold()
    if not norm:
        norm = bookmaker.strip().casefold()
    stripped = _REGIONAL_CHANNEL_SUFFIX_RE.sub('', norm).strip(' _-')
    return stripped or norm


def power_devig_2way(odd_a, odd_b):
    """Pure-Python 2-way power-method devig (q_a^k + q_b^k = 1) with no numpy/scipy."""
    if (isinstance(odd_a, bool) or isinstance(odd_b, bool)
            or not isinstance(odd_a, (int, float)) or not isinstance(odd_b, (int, float))
            or not math.isfinite(odd_a) or not math.isfinite(odd_b)
            or odd_a <= 1.0 or odd_b <= 1.0):
        raise ValueError('valid bilateral decimal odds > 1.0 required')
    q_a = 1.0 / float(odd_a)
    q_b = 1.0 / float(odd_b)
    overround = q_a + q_b
    if abs(overround - 1.0) <= 1e-12:
        return q_a / overround, q_b / overround, overround
    if overround > 1.0:
        lo, hi = 1.0, 2.0
        while (q_a ** hi) + (q_b ** hi) > 1.0 and hi < 1e6:
            hi *= 2.0
    else:
        lo, hi = 0.0, 1.0
    for _ in range(80):
        mid = 0.5 * (lo + hi)
        val = (q_a ** mid) + (q_b ** mid)
        if val > 1.0:
            lo = mid
        else:
            hi = mid
    k = 0.5 * (lo + hi)
    p_a = q_a ** k
    p_b = q_b ** k
    total = p_a + p_b
    return p_a / total, p_b / total, overround


def _lag_summary(lags):
    if not lags:
        return None
    ordered = sorted(lags)
    return {
        'min': round(ordered[0], 3),
        'median': round(float(statistics.median(ordered)), 3),
        'max': round(ordered[-1], 3),
    }


def _parse_decimal_odd(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        num = float(value)
    elif isinstance(value, str):
        try:
            num = float(value.strip())
        except ValueError:
            return None
    else:
        return None
    return num if math.isfinite(num) and num > 1.0 else None


def _parse_nonneg_float(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        num = float(value)
    elif isinstance(value, str):
        try:
            num = float(value.strip())
        except ValueError:
            return None
    else:
        return None
    return num if math.isfinite(num) and num >= 0.0 else None


def _raw_object(items):
    result = dict(items)
    if len(items) != len(result):
        raise ValueError('ambiguous native JSON fields')
    return result


def _invalid_json_constant(_):
    raise ValueError('native response requires standard JSON numbers')


def _read_verified_raw(proof, sha, loaded, *, max_bytes=MAX_RAW_BYTES):
    response = None
    for field in ('payload', 'file'):
        if field not in proof:
            continue
        value = proof[field]
        if field == 'payload' and isinstance(value, (str, bytes)):
            identity = (sha, field, value)
            if identity in loaded:
                response = loaded[identity]
                continue
            raw = value.encode('utf-8') if isinstance(value, str) else value
        elif field == 'file' and isinstance(value, (str, Path)):
            identity = (sha, field, str(value))
            if identity in loaded:
                response = loaded[identity]
                continue
            path = Path(value)
            try:
                st = path.stat()
            except OSError as exc:
                raise ValueError('retained raw file missing') from exc
            if not stat.S_ISREG(st.st_mode):
                raise ValueError('retained raw file must be a regular file')
            with path.open('rb') as stream:
                raw = stream.read(max_bytes + 1)
        else:
            raise ValueError('raw response bytes or file required')
        if len(raw) > max_bytes or hashlib.sha256(raw).hexdigest() != sha:
            raise ValueError('native response checksum or size mismatch')
        response = json.loads(raw.decode('utf-8'), object_pairs_hook=_raw_object, parse_constant=_invalid_json_constant)
        safe_content(response, allow_business_key=True)
        loaded[identity] = response
    return response


def _board_response(proof, sha, url, loaded):
    response = None
    for item in (proof, proof.get('capture_receipt')):
        if item is None:
            continue
        if not source_receipt_matches(item, sha, url):
            raise ValueError('scoreboard receipt disagrees with retained source')
        require_eligible_source_status(item)
        parsed = _read_verified_raw(item, sha, loaded)
        if response is None:
            response = parsed
    return response


def _identity_board(fixture, item, retained, cutoff, loaded):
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


def _check_odds_claims(item, fixture, event_id, sport):
    claims = {
        'match_id': fixture['match_id'],
        'provider_match_id': event_id,
        'event_id': event_id,
        'sport_key': sport,
        'period': 'regulation_90',
        'score_basis': 'regulation_90',
    }
    if any(key in item and item[key] != value for key, value in claims.items()):
        raise ValueError('source identity or period conflict')
    require_eligible_source_status(item)


def _iter_odds_api_sources(fixture, retained):
    for key in ('candidate_market_captures', 'score_market_captures'):
        captures = fixture.get(key)
        if isinstance(captures, list):
            for capture in captures:
                if isinstance(capture, dict):
                    url = capture.get('source_url', capture.get('url'))
                    if normalize_host(url) == ODDS_HOST or (url is None and capture.get('provider') in (None, 'the-odds-api')):
                        yield capture, False
    snapshots = fixture.get('market_snapshots')
    rows = [*snapshots] if isinstance(snapshots, list) else []
    rows.append(fixture.get('total_quote'))
    for row in rows:
        if isinstance(row, dict) and normalize_host(row.get('source_url')) == ODDS_HOST:
            yield row, True
    for sha, proof in retained.items():
        if not isinstance(proof, dict):
            continue
        url = proof.get('url', proof.get('source_url'))
        if normalize_host(url) == ODDS_HOST and (proof.get('provider_match_id') or '/events/' in str(url or '')):
            yield (dict(proof, sha256=sha) if proof.get('sha256', sha) == sha else None), False


def _verify_odds_api_capture(fixture, item, reference, retained, sport, cutoff, loaded, verified_cache):
    """Return ``(ok_tuple | None, failure_reason | None, hinted_markets)``."""
    if not isinstance(item, dict):
        return None, 'MISSING_RECEIPT', set()
    url = item.get('source_url', item.get('url'))
    hinted_markets = {
        str(m).strip().casefold()
        for m in (item.get('markets') or ())
        if isinstance(m, str) and m.strip()
    } if isinstance(item.get('markets'), (list, tuple)) else set()
    try:
        endpoint, markets = native_odds_request(url)
        if markets is not None:
            hinted_markets |= set(markets)
    except _INVALID_INPUT:
        return None, 'MISSING_RECEIPT', hinted_markets
    if endpoint['sport'] != sport:
        return None, 'IDENTITY_CONFLICT', hinted_markets

    endpoint_event = endpoint['event']
    event_id = item.get('provider_match_id', endpoint_event)
    sha = item.get('source_sha256', item.get('sha256'))
    known_id = fixture.get('provider_match_id') if fixture.get('provider') in (None, 'the-odds-api') else None
    if (not isinstance(event_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]+', event_id)
            or endpoint_event not in (None, event_id) or known_id not in (None, event_id)):
        return None, 'IDENTITY_CONFLICT', hinted_markets
    if not isinstance(sha, str) or not _SHA256.fullmatch(sha):
        return None, 'MISSING_RECEIPT', hinted_markets
    if not source_receipt_matches(item, sha, url):
        return None, 'MISSING_RECEIPT', hinted_markets

    try:
        captured_at = retained_capture_time(item, cutoff=cutoff).astimezone(timezone.utc)
        _reference_clocks(item, captured_at, cutoff)
    except _INVALID_INPUT:
        return None, 'MISSING_RECEIPT', hinted_markets

    try:
        _check_odds_claims(item, fixture, event_id, sport)
    except _INVALID_INPUT:
        return None, 'IDENTITY_CONFLICT', hinted_markets

    # Resolve raw payload and independent capture receipt
    attached = [item[k] for k in ('source_evidence', 'evidence', 'capture_receipt') if item.get(k) is not None]
    cached = retained.get(sha)
    donors = [(proof, True) for proof in attached] if reference else [(item, True)]
    if reference and cached is not None:
        donors.append((cached, False))
    timed_receipt = False
    response = None
    try:
        for proof, direct in donors:
            if not source_receipt_matches(proof, sha, url):
                raise ValueError('receipt does not identify the same source')
            original = proof.get('capture_receipt')
            if any(k in proof for k in (*CAPTURE_CLOCK_FIELDS, 'capture_receipt')):
                if original is None and (('url' not in proof and 'source_url' not in proof)
                        or direct and not any(k in proof for k in ('sha256', 'source_sha256', 'payload', 'file'))):
                    raise ValueError('capture clock has no bound source receipt')
                receipt = dict(proof, sha256=sha, url=url)
                stamp = retained_capture_time(receipt, cutoff=cutoff if direct else _LATEST)
                if direct and stamp != captured_at:
                    raise ValueError('capture receipt clocks disagree')
                timed_receipt |= stamp == captured_at
            for copy in (proof, original):
                if copy is not None:
                    if not source_receipt_matches(copy, sha, url):
                        raise ValueError('retained receipt source claims disagree')
                    _check_odds_claims(copy, fixture, event_id, sport)
                    if copy is not item:
                        _reference_clocks(copy, captured_at, cutoff)
                    parsed = _read_verified_raw(copy, sha, loaded)
                    if parsed is not None:
                        response = parsed
        if not timed_receipt or response is None:
            raise ValueError('missing independent capture receipt or retained response')
    except _INVALID_INPUT:
        return None, 'MISSING_RECEIPT', hinted_markets

    if (endpoint_event is None and not isinstance(response, list)
            or endpoint_event is not None and not isinstance(response, dict)):
        return None, 'MISSING_RECEIPT', hinted_markets

    cap_key = (captured_at, url, sha, event_id)
    if cap_key in verified_cache:
        return (cap_key, *verified_cache[cap_key]), None, hinted_markets

    board = _identity_board(fixture, item, retained, cutoff, loaded)
    binding = verify_raw_event_binding(fixture, {'provider_match_id': event_id}, response, ODDS_HOST, identity_board=board)
    if binding['status'] != 'CONFIRMED':
        return None, 'IDENTITY_CONFLICT', hinted_markets
    event = binding['raw_event']
    try:
        _check_odds_claims(event, fixture, event_id, sport)
        if (any(not isinstance(event.get(k), str) or not event[k].strip() for k in ('home_team', 'away_team'))
                or event['home_team'].strip().casefold() == event['away_team'].strip().casefold()
                or has_proxy_time_metadata({k: v for k, v in event.items() if k != 'bookmakers'})
                or not cutoff < aware(event['commence_time'])
                or not isinstance(event.get('bookmakers'), list)):
            raise ValueError('invalid pre-match event payload')
    except _INVALID_INPUT:
        return None, 'IDENTITY_CONFLICT', hinted_markets

    req_markets = set(markets) if markets is not None else {'h2h'}
    verified_cache[cap_key] = (event, req_markets)
    return (cap_key, event, req_markets), None, req_markets


def _parse_odds_api_btts_and_alt_totals(captures, cutoff, max_age):
    """Extract verified bilateral BTTS and alternate_totals quotes from Odds API captures."""
    btts_requested = False
    alt_requested = False

    btts_fresh_rows = []
    btts_stale_rows = []
    btts_one_sided_count = 0
    btts_missing_clock_count = 0

    alt_fresh_rows = []
    alt_stale_rows = []
    alt_rejected_lines = []
    alt_missing_clock_count = 0

    for (captured_at, url, sha, event_id), (event, req_markets) in captures.items():
        if 'btts' in req_markets:
            btts_requested = True
        if 'alternate_totals' in req_markets:
            alt_requested = True
        for book in event.get('bookmakers') or ():
            if not isinstance(book, dict):
                continue
            raw_bk_key = book.get('key')
            if not isinstance(raw_bk_key, str) or not raw_bk_key.strip():
                continue
            bookmaker = raw_bk_key.strip().casefold()
            book_meta = {k: v for k, v in book.items() if k != 'markets'}
            if has_proxy_time_metadata(book_meta):
                if 'btts' in req_markets:
                    btts_missing_clock_count += 1
                if 'alternate_totals' in req_markets:
                    alt_missing_clock_count += 1
                continue
            if 'last_update' in book:
                try:
                    if aware(book['last_update']) >= captured_at:
                        continue
                except _INVALID_INPUT:
                    continue
            try:
                require_eligible_source_status(book)
            except _INVALID_INPUT:
                continue

            for market in book.get('markets') or ():
                if not isinstance(market, dict):
                    continue
                mkey = market.get('key')
                if mkey not in ('btts', 'alternate_totals'):
                    continue
                if mkey not in req_markets:
                    continue
                try:
                    require_eligible_source_status(market)
                except _INVALID_INPUT:
                    continue
                if has_proxy_time_metadata(market):
                    if mkey == 'btts':
                        btts_missing_clock_count += 1
                    else:
                        alt_missing_clock_count += 1
                    continue
                # Strict genuine last_update clock — NEVER substitute captured_at!
                raw_lu = market.get('last_update')
                try:
                    if not isinstance(raw_lu, str) or not raw_lu.strip():
                        raise ValueError('missing market last_update')
                    quoted_at = aware(raw_lu).astimezone(timezone.utc)
                    if quoted_at >= captured_at:
                        raise ValueError('quote clock must precede capture')
                    if 'quoted_at' in market and aware(market['quoted_at']) != quoted_at:
                        raise ValueError('conflicting market quoted_at')
                    for clk in ('captured_at', 'query_time'):
                        if clk in market and aware(market[clk]) != captured_at:
                            raise ValueError('market capture clock mismatch')
                except _INVALID_INPUT:
                    if mkey == 'btts':
                        btts_missing_clock_count += 1
                    else:
                        alt_missing_clock_count += 1
                    continue

                outcomes = market.get('outcomes')
                if not isinstance(outcomes, list) or not outcomes:
                    continue
                lag_minutes = (cutoff - quoted_at).total_seconds() / 60.0
                is_stale = max_age is not None and (cutoff - quoted_at) > max_age

                if mkey == 'btts':
                    sides = defaultdict(set)
                    bad_outcome = False
                    for outcome in outcomes:
                        if not isinstance(outcome, dict):
                            bad_outcome = True
                            break
                        try:
                            require_eligible_source_status(outcome)
                            for clk in ('last_update', 'quoted_at'):
                                if clk in outcome and aware(outcome[clk]) != quoted_at:
                                    raise ValueError('mixed outcome clock')
                            for clk in ('captured_at', 'query_time'):
                                if clk in outcome and aware(outcome[clk]) != captured_at:
                                    raise ValueError('outcome capture clock mismatch')
                        except _INVALID_INPUT:
                            bad_outcome = True
                            break
                        name = str(outcome.get('name', '')).strip().casefold()
                        price = _parse_decimal_odd(outcome.get('price'))
                        if name not in ('yes', 'no') or price is None:
                            bad_outcome = True
                            break
                        sides[name].add(price)
                    if bad_outcome or not sides:
                        continue
                    if set(sides.keys()) != {'yes', 'no'}:
                        btts_one_sided_count += 1
                        continue
                    if len(sides['yes']) != 1 or len(sides['no']) != 1:
                        continue
                    yes_odd = next(iter(sides['yes']))
                    no_odd = next(iter(sides['no']))
                    p_yes, p_no, overround = power_devig_2way(yes_odd, no_odd)
                    row = {
                        'bookmaker': bookmaker,
                        'sharp_family': sharp_bookmaker_family(bookmaker),
                        'provider': 'the-odds-api',
                        'decimal_odds': {'yes': yes_odd, 'no': no_odd},
                        'p_yes': round(p_yes, 6),
                        'p_no': round(p_no, 6),
                        'overround': round(overround, 6),
                        'quote_time_basis': 'provider_last_update',
                        'quoted_at': quoted_at.isoformat(),
                        'captured_at': captured_at.isoformat(),
                        'lag_minutes': round(lag_minutes, 3),
                        'provider_match_id': event_id,
                        'source_sha256': sha,
                        'source_url': url,
                    }
                    if is_stale:
                        btts_stale_rows.append(row)
                    else:
                        btts_fresh_rows.append(row)

                elif mkey == 'alternate_totals':
                    by_line = defaultdict(lambda: defaultdict(set))
                    for outcome in outcomes:
                        if not isinstance(outcome, dict):
                            continue
                        try:
                            require_eligible_source_status(outcome)
                            for clk in ('last_update', 'quoted_at'):
                                if clk in outcome and aware(outcome[clk]) != quoted_at:
                                    raise ValueError('mixed outcome clock')
                            for clk in ('captured_at', 'query_time'):
                                if clk in outcome and aware(outcome[clk]) != captured_at:
                                    raise ValueError('outcome capture clock mismatch')
                        except _INVALID_INPUT:
                            continue
                        name = str(outcome.get('name', '')).strip().casefold()
                        point = outcome.get('point')
                        price = _parse_decimal_odd(outcome.get('price'))
                        if (name not in ('over', 'under')
                                or isinstance(point, bool)
                                or not isinstance(point, (int, float))
                                or not math.isfinite(point)
                                or point <= 0
                                or not (4 * float(point)).is_integer()
                                or price is None):
                            continue
                        by_line[float(point)][name].add(price)
                    for line_val in sorted(by_line):
                        sides = by_line[line_val]
                        if set(sides.keys()) != {'over', 'under'}:
                            alt_rejected_lines.append({
                                'bookmaker': bookmaker,
                                'line': line_val,
                                'present_sides': sorted(sides.keys()),
                                'reason': 'ONE_SIDED_ONLY',
                                'quoted_at': quoted_at.isoformat(),
                                'stale': is_stale,
                            })
                            continue
                        if len(sides['over']) != 1 or len(sides['under']) != 1:
                            continue
                        over_odd = next(iter(sides['over']))
                        under_odd = next(iter(sides['under']))
                        p_over, p_under, overround = power_devig_2way(over_odd, under_odd)
                        row = {
                            'bookmaker': bookmaker,
                            'sharp_family': sharp_bookmaker_family(bookmaker),
                            'provider': 'the-odds-api',
                            'line': line_val,
                            'decimal_odds': {'over': over_odd, 'under': under_odd},
                            'p_over': round(p_over, 6),
                            'p_under': round(p_under, 6),
                            'overround': round(overround, 6),
                            'quote_time_basis': 'provider_last_update',
                            'quoted_at': quoted_at.isoformat(),
                            'captured_at': captured_at.isoformat(),
                            'lag_minutes': round(lag_minutes, 3),
                            'provider_match_id': event_id,
                            'source_sha256': sha,
                            'source_url': url,
                        }
                        if is_stale:
                            alt_stale_rows.append(row)
                        else:
                            alt_fresh_rows.append(row)

    # Deduplicate latest valid fresh row per (bookmaker) for BTTS and (bookmaker, line) for alternate_totals
    # Rank strictly by genuine upstream quote datetime, then capture datetime, then sha256 (order-independent).
    btts_by_book = {}
    for row in sorted(
        btts_fresh_rows,
        key=lambda r: (aware(r['quoted_at']).astimezone(timezone.utc), aware(r['captured_at']).astimezone(timezone.utc), r['source_sha256']),
    ):
        btts_by_book[row['bookmaker']] = row
    alt_by_book_line = {}
    for row in sorted(
        alt_fresh_rows,
        key=lambda r: (aware(r['quoted_at']).astimezone(timezone.utc), aware(r['captured_at']).astimezone(timezone.utc), r['source_sha256']),
    ):
        alt_by_book_line[(row['bookmaker'], row['line'])] = row
    alt_rejected_sorted = sorted(
        alt_rejected_lines,
        key=lambda r: (r['bookmaker'], r['line'], aware(r['quoted_at']).astimezone(timezone.utc), tuple(r['present_sides'])),
    )

    return {
        'btts': {
            'requested': btts_requested,
            'quotes': [btts_by_book[k] for k in sorted(btts_by_book)],
            'stale_count': len(btts_stale_rows),
            'one_sided_only_count': btts_one_sided_count,
            'missing_clock_count': btts_missing_clock_count,
        },
        'alternate_totals': {
            'requested': alt_requested,
            'quotes': [alt_by_book_line[k] for k in sorted(alt_by_book_line)],
            'stale_count': len(alt_stale_rows),
            'rejected_lines': alt_rejected_sorted,
            'one_sided_only_count': len(alt_rejected_sorted),
            'missing_clock_count': alt_missing_clock_count,
        },
    }


def _iter_api_football_sources(fixture, retained):
    """Yield all candidate API-Football receipts; deduplication happens strictly post-verification."""
    for key in ('score_market_captures', 'candidate_market_captures'):
        captures = fixture.get(key)
        if isinstance(captures, list):
            for item in captures:
                if isinstance(item, dict):
                    url = item.get('source_url', item.get('url'))
                    if normalize_host(url) == API_FOOTBALL_HOST or item.get('provider') == 'api-football':
                        yield item
    for sha, proof in retained.items():
        if not isinstance(proof, dict):
            continue
        url = proof.get('url', proof.get('source_url'))
        if normalize_host(url) == API_FOOTBALL_HOST and '/odds' in urlsplit(str(url or '')).path:
            yield dict(proof, sha256=sha)


def _fixtures_response_contains_event(data, target_fid):
    if target_fid is None:
        return False
    for entry in data.get('response') or ():
        if (isinstance(entry, dict) and isinstance(entry.get('fixture'), dict)
                and _api_football_event_id(entry['fixture'].get('id')) == target_fid):
            return True
    return False


def _api_football_events_responses(fixture, item, retained, cutoff, loaded, *, target_fid=None):
    """Collect all eligible /fixtures responses, prioritizing those containing target_fid."""
    candidates = []
    for container in (item, fixture):
        for key in ('provider_event_evidence', 'event_evidence'):
            proof = container.get(key)
            if isinstance(proof, dict):
                candidates.append(proof)
    for sha, proof in retained.items():
        if isinstance(proof, dict):
            url = proof.get('url', proof.get('source_url'))
            if normalize_host(url) == API_FOOTBALL_HOST and '/fixtures' in urlsplit(str(url or '')).path:
                candidates.append(dict(proof, sha256=sha))
    matching_target = []
    other_valid = []
    seen_shas = set()
    for proof in candidates:
        try:
            url = proof.get('url', proof.get('source_url'))
            sha = proof.get('sha256', proof.get('source_sha256'))
            if not isinstance(url, str) or not isinstance(sha, str) or not _SHA256.fullmatch(sha):
                continue
            if sha in seen_shas:
                continue
            public_url(url)
            parsed_url = urlsplit(url)
            if normalize_host(url) != API_FOOTBALL_HOST or parsed_url.path.rstrip('/') != '/fixtures':
                continue
            if not source_receipt_matches(proof, sha, url):
                continue
            require_eligible_source_status(proof)
            retained_capture_time(dict(proof, sha256=sha, url=url), cutoff=cutoff)
            data = _read_verified_raw(proof, sha, loaded)
            if isinstance(data, dict) and isinstance(data.get('response'), list) and not _api_football_has_errors(data):
                seen_shas.add(sha)
                if _fixtures_response_contains_event(data, target_fid):
                    matching_target.append(data)
                else:
                    other_valid.append(data)
        except _INVALID_INPUT:
            continue
    return matching_target if matching_target else other_valid


def _verify_api_football_capture(fixture, item, retained, cutoff, loaded):
    """Return ``(ok_tuple | None, failure_reason | None)``."""
    if not isinstance(item, dict):
        return None, 'MISSING_RECEIPT'
    url = item.get('source_url', item.get('url'))
    sha = item.get('source_sha256', item.get('sha256'))
    if not isinstance(url, str) or not isinstance(sha, str) or not _SHA256.fullmatch(sha):
        return None, 'MISSING_RECEIPT'
    try:
        public_url(url)
        parsed_url = urlsplit(url)
        if normalize_host(url) != API_FOOTBALL_HOST or parsed_url.path.rstrip('/') != '/odds':
            return None, 'MISSING_RECEIPT'
        if not source_receipt_matches(item, sha, url):
            return None, 'MISSING_RECEIPT'
        require_eligible_source_status(item)
        captured_at = retained_capture_time(dict(item, sha256=sha, url=url), cutoff=cutoff).astimezone(timezone.utc)
        _reference_clocks(item, captured_at, cutoff)
        query = dict(parse_qsl(parsed_url.query, keep_blank_values=True))
        url_fid = _api_football_event_id(query.get('fixture'))
        item_fid = _api_football_event_id(item.get('provider_match_id'))
        fid = item_fid or url_fid
        if fid is None or (url_fid is not None and item_fid is not None and url_fid != item_fid):
            return None, 'IDENTITY_CONFLICT'
        if item.get('match_id') not in (None, fixture['match_id']):
            return None, 'IDENTITY_CONFLICT'
        response = _read_verified_raw(item, sha, loaded)
        if not isinstance(response, dict) or _api_football_has_errors(response) or not isinstance(response.get('response'), list):
            return None, 'MISSING_RECEIPT'
    except _INVALID_INPUT:
        return None, 'MISSING_RECEIPT'

    events_payloads = _api_football_events_responses(fixture, item, retained, cutoff, loaded, target_fid=fid)
    if not events_payloads:
        return None, 'MISSING_RECEIPT'
    board = _identity_board(fixture, item, retained, cutoff, loaded)

    # Empty response [] means valid /odds query where provider had no open markets yet.
    if len(response['response']) == 0:
        synthetic = {'get': 'odds', 'errors': [], 'response': [{'fixture': {'id': int(fid)}, 'bookmakers': []}]}
        binding = verify_raw_event_binding(
            fixture, {'provider_match_id': fid}, synthetic, API_FOOTBALL_HOST,
            extra_events=events_payloads, identity_board=board,
        )
        if binding['status'] != 'CONFIRMED':
            return None, 'IDENTITY_CONFLICT'
        return (captured_at, url, sha, fid, None), None

    binding = verify_raw_event_binding(
        fixture, {'provider_match_id': fid}, response, API_FOOTBALL_HOST,
        extra_events=events_payloads, identity_board=board,
    )
    if binding['status'] != 'CONFIRMED':
        return None, 'IDENTITY_CONFLICT'
    entries = _find_api_football_odds_entries(response, fid)
    if len(entries) != 1:
        return None, 'IDENTITY_CONFLICT'
    return (captured_at, url, sha, fid, entries[0]), None


def _parse_api_football_markets(af_captures, cutoff, max_age):
    """Extract secondary read-only correct_score, btts, exact_goals, team_totals from API-Football."""
    requested = bool(af_captures)
    missing_clock_count = 0

    # Store (rank_tuple, raw_lag, payload) keyed per bookmaker / (bookmaker, side, line)
    # where rank_tuple = (quoted_at_utc, captured_at_utc, sha) guarantees order-independent selection of latest quote.
    cs_best = {}       # bookmaker -> (rank, lag_minutes, payload)
    cs_stale_count = 0

    btts_best = {}     # bookmaker -> (rank, row)
    btts_stale_count = 0
    btts_one_sided_count = 0

    eg_best = {}       # bookmaker -> (rank, lag_minutes, payload)
    eg_stale_count = 0

    tt_best = {}       # (bookmaker, side, line) -> (rank, row)
    tt_stale_count = 0
    tt_one_sided_count = 0

    for captured_at, url, sha, fid, entry in af_captures:
        if entry is None:
            continue
        if has_proxy_time_metadata({k: v for k, v in entry.items() if k != 'bookmakers'}):
            missing_clock_count += 1
            continue
        raw_update = entry.get('update')
        try:
            if not isinstance(raw_update, str) or not raw_update.strip():
                raise ValueError('missing API-Football entry.update')
            quoted_at = aware(raw_update).astimezone(timezone.utc)
            if quoted_at >= captured_at:
                raise ValueError('API-Football update clock must precede capture')
        except _INVALID_INPUT:
            missing_clock_count += 1
            continue

        rank = (quoted_at, captured_at, sha)
        lag_minutes = (cutoff - quoted_at).total_seconds() / 60.0
        is_stale = max_age is not None and (cutoff - quoted_at) > max_age

        for book in entry.get('bookmakers') or ():
            if not isinstance(book, dict):
                continue
            if has_proxy_time_metadata(book):
                missing_clock_count += 1
                continue
            raw_name = book.get('name')
            if not isinstance(raw_name, str) or not raw_name.strip():
                continue
            bookmaker = canonical_bookmaker(raw_name).strip().casefold()
            for bet in book.get('bets') or ():
                if not isinstance(bet, dict):
                    continue
                if has_proxy_time_metadata(bet):
                    missing_clock_count += 1
                    continue
                bid = bet.get('id')
                bname = str(bet.get('name') or '').strip().casefold()
                values = bet.get('values')
                if not isinstance(values, list) or not values:
                    continue

                # 1. Correct Score (bet id 10 / 'Exact Score') — structural metadata ONLY, NO full-grid normalization
                if bid == 10 or bname == 'exact score':
                    cells = defaultdict(set)
                    for item in values:
                        if not isinstance(item, dict):
                            continue
                        val = str(item.get('value') or '').strip()
                        odd = _parse_decimal_odd(item.get('odd'))
                        m = _SCORE_CELL_RE.fullmatch(val)
                        if m and odd is not None:
                            score_key = f'{int(m.group(1))}:{int(m.group(2))}'
                            cells[score_key].add(odd)
                    clean_cells = {k: next(iter(v)) for k, v in cells.items() if len(v) == 1}
                    if clean_cells:
                        if is_stale:
                            cs_stale_count += 1
                        elif bookmaker not in cs_best or rank > cs_best[bookmaker][0]:
                            cs_best[bookmaker] = (rank, lag_minutes, {
                                'cells': clean_cells,
                                'quoted_at': quoted_at.isoformat(),
                                'captured_at': captured_at.isoformat(),
                                'lag_minutes': round(lag_minutes, 3),
                                'source_sha256': sha,
                                'source_url': url,
                            })

                # 2. Both Teams Score (bet id 8 / 'Both Teams Score')
                elif bid == 8 or bname == 'both teams score':
                    sides = defaultdict(set)
                    for item in values:
                        if not isinstance(item, dict):
                            continue
                        val = str(item.get('value') or '').strip().casefold()
                        odd = _parse_decimal_odd(item.get('odd'))
                        if val in ('yes', 'no') and odd is not None:
                            sides[val].add(odd)
                    if not sides:
                        continue
                    if set(sides.keys()) != {'yes', 'no'}:
                        btts_one_sided_count += 1
                        continue
                    if len(sides['yes']) != 1 or len(sides['no']) != 1:
                        continue
                    if is_stale:
                        btts_stale_count += 1
                    elif bookmaker not in btts_best or rank > btts_best[bookmaker][0]:
                        y_odd = next(iter(sides['yes']))
                        n_odd = next(iter(sides['no']))
                        p_yes, p_no, overround = power_devig_2way(y_odd, n_odd)
                        btts_best[bookmaker] = (rank, {
                            'bookmaker': bookmaker,
                            'sharp_family': sharp_bookmaker_family(bookmaker),
                            'provider': 'api-football',
                            'decimal_odds': {'yes': y_odd, 'no': n_odd},
                            'p_yes': round(p_yes, 6),
                            'p_no': round(p_no, 6),
                            'overround': round(overround, 6),
                            'quote_time_basis': 'provider_last_update',
                            'quoted_at': quoted_at.isoformat(),
                            'captured_at': captured_at.isoformat(),
                            'lag_minutes': round(lag_minutes, 3),
                            'provider_match_id': fid,
                            'source_sha256': sha,
                            'source_url': url,
                        })

                # 3. Exact Goals Number (bet id 38 / 'Exact Goals Number')
                elif bid == 38 or bname == 'exact goals number':
                    labels = defaultdict(set)
                    for item in values:
                        if not isinstance(item, dict):
                            continue
                        val = str(item.get('value') or '').strip()
                        odd = _parse_decimal_odd(item.get('odd'))
                        if odd is not None and _EXACT_GOALS_RE.fullmatch(val):
                            labels[val.casefold()].add(odd)
                    clean_labels = {k: next(iter(v)) for k, v in labels.items() if len(v) == 1}
                    if clean_labels:
                        if is_stale:
                            eg_stale_count += 1
                        elif bookmaker not in eg_best or rank > eg_best[bookmaker][0]:
                            eg_best[bookmaker] = (rank, lag_minutes, {
                                'labels': clean_labels,
                                'lag_minutes': round(lag_minutes, 3),
                                'quoted_at': quoted_at.isoformat(),
                                'captured_at': captured_at.isoformat(),
                                'source_sha256': sha,
                            })

                # 4. Team Totals (bet id 16 'Total - Home', bet id 17 'Total - Away')
                elif bid in (16, 17) or bname in ('total - home', 'total - away'):
                    side_name = 'home' if (bid == 16 or bname == 'total - home') else 'away'
                    by_line = defaultdict(lambda: defaultdict(set))
                    for item in values:
                        if not isinstance(item, dict):
                            continue
                        val = str(item.get('value') or '').strip()
                        odd = _parse_decimal_odd(item.get('odd'))
                        m = _OVER_UNDER_RE.fullmatch(val)
                        if not m or odd is None:
                            continue
                        direction = m.group(1).casefold()
                        line_val = float(m.group(2))
                        if line_val > 0 and (4 * line_val).is_integer():
                            by_line[line_val][direction].add(odd)
                    for line_val in sorted(by_line):
                        sides = by_line[line_val]
                        if set(sides.keys()) != {'over', 'under'}:
                            tt_one_sided_count += 1
                            continue
                        if len(sides['over']) != 1 or len(sides['under']) != 1:
                            continue
                        if is_stale:
                            tt_stale_count += 1
                        else:
                            tt_key = (bookmaker, side_name, line_val)
                            if tt_key not in tt_best or rank > tt_best[tt_key][0]:
                                o_odd = next(iter(sides['over']))
                                u_odd = next(iter(sides['under']))
                                p_over, p_under, overround = power_devig_2way(o_odd, u_odd)
                                tt_best[tt_key] = (rank, {
                                    'bookmaker': bookmaker,
                                    'sharp_family': sharp_bookmaker_family(bookmaker),
                                    'provider': 'api-football',
                                    'team': side_name,
                                    'line': line_val,
                                    'decimal_odds': {'over': o_odd, 'under': u_odd},
                                    'p_over': round(p_over, 6),
                                    'p_under': round(p_under, 6),
                                    'overround': round(overround, 6),
                                    'quoted_at': quoted_at.isoformat(),
                                    'captured_at': captured_at.isoformat(),
                                    'lag_minutes': round(lag_minutes, 3),
                                    'source_sha256': sha,
                                    'source_url': url,
                                })

    cs_fresh = {k: cs_best[k][2] for k in sorted(cs_best)}
    cs_fresh_lags = [cs_best[k][1] for k in sorted(cs_best)]
    eg_fresh = {k: eg_best[k][2] for k in sorted(eg_best)}
    eg_fresh_lags = [eg_best[k][1] for k in sorted(eg_best)]

    return {
        'requested': requested,
        'missing_clock_count': missing_clock_count,
        'correct_score': {
            'books': cs_fresh,
            'lags': cs_fresh_lags,
            'stale_count': cs_stale_count,
        },
        'btts': {
            'quotes': [btts_best[k][1] for k in sorted(btts_best)],
            'stale_count': btts_stale_count,
            'one_sided_only_count': btts_one_sided_count,
        },
        'exact_goals': {
            'books': eg_fresh,
            'lags': eg_fresh_lags,
            'stale_count': eg_stale_count,
        },
        'team_totals': {
            'quotes': [tt_best[k][1] for k in sorted(tt_best)],
            'stale_count': tt_stale_count,
            'one_sided_only_count': tt_one_sided_count,
        },
    }


def _iter_oddspapi_sources(fixture, retained):
    """Yield all candidate OddsPapi v4 receipts; deduplication happens strictly post-verification."""
    for key in ('score_market_captures', 'candidate_market_captures'):
        captures = fixture.get(key)
        if isinstance(captures, list):
            for item in captures:
                if isinstance(item, dict):
                    url = item.get('source_url', item.get('url'))
                    if normalize_host(url) == ODDSPAPI_HOST or item.get('provider') == 'oddspapi':
                        yield item
    for sha, proof in retained.items():
        if not isinstance(proof, dict):
            continue
        url = proof.get('url', proof.get('source_url'))
        if normalize_host(url) == ODDSPAPI_HOST and urlsplit(str(url or '')).path.rstrip('/') == '/v4/odds':
            yield dict(proof, sha256=sha)


def _oddspapi_capture_time(item, sha, url, cutoff):
    """Read and validate capture/fetch receipt clock strictly at or before cutoff."""
    if has_proxy_time_metadata(item):
        raise ValueError('proxy time metadata on oddspapi receipt')
    probe = dict(item, sha256=sha, url=url)
    has_cap = any(k in item for k in ('captured_at', 'query_time'))
    if not has_cap:
        raw_fetched = item.get('fetched_at')
        if not isinstance(raw_fetched, str) or not raw_fetched.strip():
            raise ValueError('missing oddspapi capture clock')
        probe['captured_at'] = raw_fetched
    captured = retained_capture_time(probe, cutoff=cutoff).astimezone(timezone.utc)
    if has_cap and item.get('fetched_at') is not None:
        if aware(item['fetched_at']).astimezone(timezone.utc) != captured:
            raise ValueError('oddspapi fetched_at disagrees with captured_at')
    return captured


def _oddspapi_fixture_meta_from_evidence(fixture, item, retained, cutoff, loaded, *, target_fid):
    """Find verified /v4/fixtures metadata entries matching target_fid, if retained."""
    candidates = []
    for container in (item, fixture):
        for key in ('provider_event_evidence', 'event_evidence'):
            proof = container.get(key)
            if isinstance(proof, dict):
                candidates.append(proof)
    for sha, proof in retained.items():
        if isinstance(proof, dict):
            url = proof.get('url', proof.get('source_url'))
            if normalize_host(url) == ODDSPAPI_HOST and urlsplit(str(url or '')).path.rstrip('/') == '/v4/fixtures':
                candidates.append(dict(proof, sha256=sha))
    matched = []
    seen_shas = set()
    for proof in candidates:
        try:
            url = proof.get('url', proof.get('source_url'))
            sha = proof.get('sha256', proof.get('source_sha256'))
            if not isinstance(url, str) or not isinstance(sha, str) or not _SHA256.fullmatch(sha):
                continue
            if sha in seen_shas:
                continue
            public_url(url)
            parsed = urlsplit(url)
            if normalize_host(url) != ODDSPAPI_HOST or parsed.port not in (None, 443) or parsed.path.rstrip('/') != '/v4/fixtures':
                continue
            if not source_receipt_matches(proof, sha, url):
                continue
            require_eligible_source_status(proof)
            _oddspapi_capture_time(proof, sha, url, cutoff)
            data = _read_verified_raw(proof, sha, loaded)
            rows = data if isinstance(data, list) else (data.get('fixtures') if isinstance(data, dict) and isinstance(data.get('fixtures'), list) else None)
            if rows is None:
                continue
            seen_shas.add(sha)
            for entry in rows:
                if isinstance(entry, dict) and str(entry.get('fixtureId', '')).strip() == target_fid:
                    matched.append(entry)
        except _INVALID_INPUT:
            continue
    return matched


def _oddspapi_match_team_side(target_side, raw_name, *, competition, cutoff):
    if not isinstance(raw_name, str) or not raw_name.strip() or not isinstance(target_side, dict):
        return False, None
    raw_norm = raw_name.strip().casefold()
    t_name = target_side.get('name')
    if isinstance(t_name, str) and t_name.strip() and not t_name.strip().casefold().startswith('espn:'):
        if t_name.strip().casefold() == raw_norm:
            return True, None
    for prov in ('oddspapi', None):
        rule = resolve_reviewed_team_alias(
            target_side,
            raw_name,
            competition=competition,
            provider=prov,
            cutoff=cutoff,
        )
        if rule is not None:
            return True, rule
    return False, None


def _verify_oddspapi_capture(fixture, item, retained, competition, cutoff, kickoff, loaded):
    """Return ``(ok_tuple | None, failure_reason | None)`` with strict binding & clock verification."""
    if not isinstance(item, dict):
        return None, 'MISSING_RECEIPT'
    url = item.get('source_url', item.get('url'))
    sha = item.get('source_sha256', item.get('sha256'))
    if not isinstance(url, str) or not isinstance(sha, str) or not _SHA256.fullmatch(sha):
        return None, 'MISSING_RECEIPT'
    try:
        public_url(url)
        parsed_url = urlsplit(url)
        if (normalize_host(url) != ODDSPAPI_HOST
                or parsed_url.port not in (None, 443)
                or parsed_url.path.rstrip('/') != '/v4/odds'):
            return None, 'MISSING_RECEIPT'
        if not source_receipt_matches(item, sha, url):
            return None, 'MISSING_RECEIPT'
        require_eligible_source_status(item)
        captured_at = _oddspapi_capture_time(item, sha, url, cutoff)
        _reference_clocks(item, captured_at, cutoff)
        query = dict(parse_qsl(parsed_url.query, keep_blank_values=True))
        url_fid = query.get('fixtureId')
        item_fid = item.get('provider_match_id')
        url_fid = url_fid.strip() if isinstance(url_fid, str) and url_fid.strip() else None
        item_fid = str(item_fid).strip() if isinstance(item_fid, str) and item_fid.strip() else None
        fid = item_fid or url_fid
        if (fid is None or not _ODDSPAPI_FIXTURE_ID_RE.fullmatch(fid)
                or (url_fid is not None and item_fid is not None and url_fid != item_fid)):
            return None, 'IDENTITY_CONFLICT'
        if item.get('match_id') not in (None, fixture['match_id']):
            return None, 'IDENTITY_CONFLICT'
        raw_response_sha = item.get('raw_response_sha256')
        if raw_response_sha is not None and (not isinstance(raw_response_sha, str) or not _SHA256.fullmatch(raw_response_sha)):
            return None, 'MISSING_RECEIPT'
        response = _read_verified_raw(item, sha, loaded)
        if not isinstance(response, dict) or response.get('error') or response.get('errors') or response.get('errorCode'):
            return None, 'MISSING_RECEIPT'
    except _INVALID_INPUT:
        return None, 'MISSING_RECEIPT'

    if has_proxy_time_metadata({k: v for k, v in response.items() if k != 'bookmakerOdds'}):
        return None, 'MISSING_RECEIPT'
    try:
        require_eligible_source_status({k: v for k, v in response.items() if k != 'bookmakerOdds'})
    except _INVALID_INPUT:
        return None, 'IDENTITY_CONFLICT'

    raw_fid = response.get('fixtureId')
    if not isinstance(raw_fid, str) or raw_fid.strip() != fid:
        return None, 'IDENTITY_CONFLICT'

    # Merge event identity metadata from /v4/odds and any verified /v4/fixtures evidence (reject conflicts)
    event_meta = {
        k: response.get(k)
        for k in ('sportId', 'tournamentId', 'participant1Name', 'participant2Name', 'startTime', 'statusId', 'statusName')
        if response.get(k) is not None
    }
    fx_entries = _oddspapi_fixture_meta_from_evidence(fixture, item, retained, cutoff, loaded, target_fid=fid)
    for fx_entry in fx_entries:
        for k in ('sportId', 'tournamentId', 'participant1Name', 'participant2Name', 'startTime', 'statusId', 'statusName'):
            val = fx_entry.get(k)
            if val is None:
                continue
            if k in event_meta:
                try:
                    if k == 'startTime':
                        if aware(event_meta[k]) != aware(val):
                            return None, 'IDENTITY_CONFLICT'
                    elif str(event_meta[k]).strip() != str(val).strip():
                        return None, 'IDENTITY_CONFLICT'
                except _INVALID_INPUT:
                    return None, 'IDENTITY_CONFLICT'
            else:
                event_meta[k] = val

    # 1. Pre-game, sport, and tournament/competition verification
    sid = event_meta.get('statusId')
    if sid is not None and (isinstance(sid, bool) or sid != 0):
        return None, 'IDENTITY_CONFLICT'
    sname = event_meta.get('statusName')
    if sname is not None and (not isinstance(sname, str) or sname.strip().casefold() not in _ODDSPAPI_PREGAME_NAMES):
        return None, 'IDENTITY_CONFLICT'
    sport_id = event_meta.get('sportId')
    if sport_id is not None and (isinstance(sport_id, bool) or sport_id != ODDSPAPI_SOCCER_SPORT_ID):
        return None, 'IDENTITY_CONFLICT'
    ev_tid = event_meta.get('tournamentId')
    if ev_tid is not None:
        if type(ev_tid) is not int or ev_tid <= 0:
            return None, 'IDENTITY_CONFLICT'
        expected_tid = COMPETITION_TO_ODDSPAPI_TOURNAMENT_ID.get(competition)
        if expected_tid is not None and ev_tid != expected_tid:
            return None, 'IDENTITY_CONFLICT'
        mapped_comp = ODDSPAPI_TOURNAMENT_ID_TO_COMPETITION.get(ev_tid)
        if mapped_comp is not None and mapped_comp != competition:
            return None, 'IDENTITY_CONFLICT'

    # 2. Strict kickoff verification (must be future prematch within tolerance)
    raw_start = event_meta.get('startTime')
    try:
        start_dt = aware(raw_start).astimezone(timezone.utc)
    except _INVALID_INPUT:
        return None, 'IDENTITY_CONFLICT'
    if not cutoff < start_dt or abs(start_dt - kickoff) > KICKOFF_TIME_TOLERANCE:
        return None, 'IDENTITY_CONFLICT'

    # 3. Directional home/away team identity (exact or trusted repository reviewed alias ONLY)
    raw_home = event_meta.get('participant1Name')
    raw_away = event_meta.get('participant2Name')
    if (not isinstance(raw_home, str) or not raw_home.strip()
            or not isinstance(raw_away, str) or not raw_away.strip()
            or raw_home.strip().casefold() == raw_away.strip().casefold()):
        return None, 'IDENTITY_CONFLICT'

    board = _identity_board(fixture, item, retained, cutoff, loaded)
    target_teams = resolve_fixture_team_identities(fixture, identity_board=board, provider='the-odds-api')
    if (target_teams['home'].get('board_id_conflict') or target_teams['away'].get('board_id_conflict')
            or any(team['identity_conflict'] for team in target_teams.values())):
        return None, 'IDENTITY_CONFLICT'
    if not ((target_teams['home'].get('name') or target_teams['home'].get('id'))
            and (target_teams['away'].get('name') or target_teams['away'].get('id'))):
        return None, 'IDENTITY_CONFLICT'

    h_ok, h_rule = _oddspapi_match_team_side(target_teams['home'], raw_home, competition=competition, cutoff=cutoff)
    a_ok, a_rule = _oddspapi_match_team_side(target_teams['away'], raw_away, competition=competition, cutoff=cutoff)
    if not (h_ok and a_ok) or cross_competition_alias_sides_conflict(h_rule, a_rule, raw_home, raw_away):
        return None, 'IDENTITY_CONFLICT'

    return (captured_at, url, sha, fid, response, raw_response_sha), None


def _oddspapi_player_zero_node(outcome_obj):
    if not isinstance(outcome_obj, dict):
        return None
    players = outcome_obj.get('players')
    if not isinstance(players, dict):
        return None
    raw_node = players.get('0')
    if isinstance(raw_node, dict):
        return raw_node
    if isinstance(raw_node, list) and len(raw_node) == 1 and isinstance(raw_node[0], dict):
        return raw_node[0]
    return None


def _parse_oddspapi_correct_score(oddspapi_captures, cutoff, max_age, *, outcome_map=None):
    """Extract verified OddsPapi Market 10336 (Correct Score Full Time) cell odds.

    Enforces strict per-outcome ``changedAt`` 60-minute freshness (never substitutes
    ``captured_at`` / ``fetched_at``), Back/Lay mid-probability pricing for exchanges
    (``betfair-ex``), and ``active=True`` + ``price > 1.0`` for sportsbooks (``pinnacle``).

    Multi-snapshot resolution is strictly chronological and order-independent: if a newer
    snapshot deactivates a bookmaker, deactivates Market 10336, sets an outcome ``active=False``,
    or turns an exchange cell one-sided/unavailable, earlier quotes for that bookmaker/cell
    are explicitly evicted so withdrawn prices can never leak back.
    """
    requested = bool(oddspapi_captures)
    resolved_map = MARKET_10336_OUTCOME_MAP if outcome_map is None else outcome_map

    earliest = datetime.min.replace(tzinfo=timezone.utc)
    unknown_outcome_ids = set()

    # Chronological per-bookmaker state (latest snapshot state supersedes withdrawn/inactive quotes)
    book_last_captured = {}
    book_cells = defaultdict(dict)        # bk_slug -> {score_key: (rank, lag_m, eff_odd, detail, q_dt, sha, url, raw_sha)}
    book_revoked = defaultdict(dict)      # bk_slug -> {score_key: rank} (for same-captured_at ties)
    book_one_sided = defaultdict(dict)    # bk_slug -> {score_key: (rank, one_sided_row)}
    book_stale = Counter()
    book_missing_clock = Counter()

    ordered_captures = sorted(oddspapi_captures, key=lambda row: (row[0], row[2], row[1]))

    def _evict_bookmaker(bk_slug, cap_dt, *, missing_clock_inc=0):
        book_cells[bk_slug].clear()
        book_revoked[bk_slug].clear()
        book_one_sided[bk_slug].clear()
        book_stale[bk_slug] = 0
        book_missing_clock[bk_slug] = missing_clock_inc
        book_last_captured[bk_slug] = cap_dt

    for cap_row in ordered_captures:
        captured_at, url, sha, fid, response = cap_row[:5]
        raw_sha = cap_row[5] if len(cap_row) > 5 else None
        bookmaker_odds = response.get('bookmakerOdds')
        if not isinstance(bookmaker_odds, dict):
            continue
        for raw_slug, book_obj in sorted(bookmaker_odds.items()):
            if not isinstance(raw_slug, str) or not raw_slug.strip() or not isinstance(book_obj, dict):
                continue
            bk_slug = raw_slug.strip().casefold()
            prev_cap = book_last_captured.get(bk_slug)
            is_strictly_newer = prev_cap is None or captured_at > prev_cap

            if book_obj.get('bookmakerIsActive') is False:
                _evict_bookmaker(bk_slug, captured_at)
                continue
            book_meta = {k: v for k, v in book_obj.items() if k != 'markets'}
            if has_proxy_time_metadata(book_meta):
                _evict_bookmaker(bk_slug, captured_at, missing_clock_inc=1)
                continue
            try:
                require_eligible_source_status(book_meta)
            except _INVALID_INPUT:
                _evict_bookmaker(bk_slug, captured_at)
                continue

            markets = book_obj.get('markets')
            if not isinstance(markets, dict):
                _evict_bookmaker(bk_slug, captured_at)
                continue
            market_obj = markets.get(ODDSPAPI_CORRECT_SCORE_MARKET_ID)
            if not isinstance(market_obj, dict) or market_obj.get('marketActive') is False:
                _evict_bookmaker(bk_slug, captured_at)
                continue
            market_meta = {k: v for k, v in market_obj.items() if k != 'outcomes'}
            if has_proxy_time_metadata(market_meta):
                _evict_bookmaker(bk_slug, captured_at, missing_clock_inc=1)
                continue
            try:
                require_eligible_source_status(market_meta)
            except _INVALID_INPUT:
                _evict_bookmaker(bk_slug, captured_at)
                continue

            outcomes = market_obj.get('outcomes')
            if not isinstance(outcomes, dict):
                _evict_bookmaker(bk_slug, captured_at)
                continue

            if is_strictly_newer:
                cur_cells = {}
                cur_revoked = {}
                cur_one_sided = {}
                cur_stale = 0
                cur_missing = 0
            else:
                cur_cells = book_cells[bk_slug]
                cur_revoked = book_revoked[bk_slug]
                cur_one_sided = book_one_sided[bk_slug]
                cur_stale = book_stale[bk_slug]
                cur_missing = book_missing_clock[bk_slug]

            def _record_revocation(score_key, rev_rank):
                prev_rev = cur_revoked.get(score_key)
                if prev_rev is None or rev_rank > prev_rev:
                    cur_revoked[score_key] = rev_rank
                existing = cur_cells.get(score_key)
                if existing is not None and rev_rank >= existing[0]:
                    cur_cells.pop(score_key, None)

            for raw_oid, outcome_obj in sorted(outcomes.items()):
                oid_str = str(raw_oid).strip()
                score_key = resolved_map.get(oid_str)
                if score_key is None:
                    unknown_outcome_ids.add(oid_str)
                    continue
                if not isinstance(outcome_obj, dict):
                    _record_revocation(score_key, (captured_at, captured_at, sha))
                    continue
                if has_proxy_time_metadata({k: v for k, v in outcome_obj.items() if k != 'players'}):
                    cur_missing += 1
                    _record_revocation(score_key, (captured_at, captured_at, sha))
                    continue
                player_node = _oddspapi_player_zero_node(outcome_obj)
                if player_node is None:
                    _record_revocation(score_key, (captured_at, captured_at, sha))
                    continue
                if has_proxy_time_metadata(player_node):
                    cur_missing += 1
                    _record_revocation(score_key, (captured_at, captured_at, sha))
                    continue
                try:
                    require_eligible_source_status(player_node)
                except _INVALID_INPUT:
                    _record_revocation(score_key, (captured_at, captured_at, sha))
                    continue

                ex_meta = player_node.get('exchangeMeta')
                is_exchange = (
                    bk_slug in _ODDSPAPI_EXCHANGE_SLUGS
                    or bk_slug.endswith('-ex')
                    or isinstance(ex_meta, dict)
                    or 'availableToBack' in player_node
                    or 'availableToLay' in player_node
                )

                # Explicit outcome deactivation supersedes older quotes without needing an active price
                is_deactivated = (
                    player_node.get('active') is False
                    if is_exchange
                    else player_node.get('active') is not True
                )
                raw_changed = player_node.get('changedAt')
                if is_deactivated:
                    rev_dt = earliest
                    if isinstance(raw_changed, str) and raw_changed.strip():
                        try:
                            parsed_rev = aware(raw_changed).astimezone(timezone.utc)
                            if parsed_rev < captured_at:
                                rev_dt = parsed_rev
                        except _INVALID_INPUT:
                            pass
                    _record_revocation(score_key, (rev_dt if not is_strictly_newer else captured_at, captured_at, sha))
                    cur_one_sided.pop(score_key, None)
                    continue

                # Strict genuine per-outcome changedAt timestamp — NEVER substitute captured_at/fetched_at!
                try:
                    if not isinstance(raw_changed, str) or not raw_changed.strip():
                        raise ValueError('missing outcome changedAt')
                    quoted_at = aware(raw_changed).astimezone(timezone.utc)
                    if quoted_at >= captured_at:
                        raise ValueError('outcome changedAt must precede capture')
                    if 'quoted_at' in player_node and aware(player_node['quoted_at']).astimezone(timezone.utc) != quoted_at:
                        raise ValueError('conflicting outcome quoted_at')
                    for clk in ('captured_at', 'query_time', 'fetched_at'):
                        if clk in player_node and aware(player_node[clk]).astimezone(timezone.utc) != captured_at:
                            raise ValueError('outcome capture clock mismatch')
                except _INVALID_INPUT:
                    cur_missing += 1
                    _record_revocation(score_key, (captured_at, captured_at, sha))
                    continue

                lag_minutes = (cutoff - quoted_at).total_seconds() / 60.0
                is_stale = max_age is not None and (cutoff - quoted_at) > max_age
                rank = (quoted_at, captured_at, sha)

                if is_exchange:
                    book_depth = ex_meta if isinstance(ex_meta, dict) else player_node
                    if has_proxy_time_metadata(book_depth):
                        cur_missing += 1
                        _record_revocation(score_key, rank)
                        continue
                    back_levels = book_depth.get('availableToBack')
                    lay_levels = book_depth.get('availableToLay')
                    back_price, back_size = None, None
                    lay_price, lay_size = None, None
                    if isinstance(back_levels, list) and back_levels and isinstance(back_levels[0], dict):
                        back_price = _parse_decimal_odd(back_levels[0].get('price'))
                        back_size = _parse_nonneg_float(back_levels[0].get('size'))
                    if isinstance(lay_levels, list) and lay_levels and isinstance(lay_levels[0], dict):
                        lay_price = _parse_decimal_odd(lay_levels[0].get('price'))
                        lay_size = _parse_nonneg_float(lay_levels[0].get('size'))
                    traded_volume = _parse_nonneg_float(
                        book_depth.get('tradedVolume', player_node.get('tradedVolume'))
                    )

                    if back_price is not None and lay_price is not None:
                        if back_price > lay_price:
                            _record_revocation(score_key, rank)
                            continue  # Crossed/corrupt exchange ladder
                        if is_stale:
                            cur_stale += 1
                            _record_revocation(score_key, rank)
                            continue
                        prev_rev = cur_revoked.get(score_key)
                        if prev_rev is not None and rank <= prev_rev:
                            continue
                        mid_prob = 0.5 * ((1.0 / back_price) + (1.0 / lay_price))
                        effective_odd = 1.0 / mid_prob
                        detail = {
                            'pricing_basis': 'exchange_mid_probability',
                            'effective_odd': round(effective_odd, 6),
                            'implied_prob': round(mid_prob, 6),
                            'back_price': back_price,
                            'back_size': back_size,
                            'lay_price': lay_price,
                            'lay_size': lay_size,
                            'traded_volume': traded_volume,
                            'quoted_at': quoted_at.isoformat(),
                            'captured_at': captured_at.isoformat(),
                            'lag_minutes': round(lag_minutes, 3),
                        }
                        if score_key not in cur_cells or rank > cur_cells[score_key][0]:
                            cur_cells[score_key] = (rank, lag_minutes, effective_odd, detail, quoted_at, sha, url, raw_sha)
                            cur_one_sided.pop(score_key, None)
                    elif back_price is not None or lay_price is not None:
                        _record_revocation(score_key, rank)
                        prev_os = cur_one_sided.get(score_key)
                        if prev_os is None or rank > prev_os[0]:
                            cur_one_sided[score_key] = (rank, {
                                'bookmaker': bk_slug,
                                'score': score_key,
                                'available_side': 'back_only' if back_price is not None else 'lay_only',
                                'back_price': back_price,
                                'back_size': back_size,
                                'lay_price': lay_price,
                                'lay_size': lay_size,
                                'traded_volume': traded_volume,
                                'quoted_at': quoted_at.isoformat(),
                                'stale': is_stale,
                                'reason': 'ONE_SIDED_ONLY',
                            })
                    else:
                        _record_revocation(score_key, rank)
                else:
                    price = _parse_decimal_odd(player_node.get('price'))
                    if price is None:
                        _record_revocation(score_key, rank)
                        continue
                    if is_stale:
                        cur_stale += 1
                        _record_revocation(score_key, rank)
                        continue
                    prev_rev = cur_revoked.get(score_key)
                    if prev_rev is not None and rank <= prev_rev:
                        continue
                    detail = {
                        'pricing_basis': 'sportsbook_decimal_odds',
                        'effective_odd': price,
                        'implied_prob': round(1.0 / price, 6),
                        'active': True,
                        'quoted_at': quoted_at.isoformat(),
                        'captured_at': captured_at.isoformat(),
                        'lag_minutes': round(lag_minutes, 3),
                    }
                    if score_key not in cur_cells or rank > cur_cells[score_key][0]:
                        cur_cells[score_key] = (rank, lag_minutes, price, detail, quoted_at, sha, url, raw_sha)

            book_cells[bk_slug] = cur_cells
            book_revoked[bk_slug] = cur_revoked
            book_one_sided[bk_slug] = cur_one_sided
            book_stale[bk_slug] = cur_stale
            book_missing_clock[bk_slug] = cur_missing
            book_last_captured[bk_slug] = captured_at

    books_map = {}
    all_lags = []
    for bk_slug in sorted(book_cells):
        cells_for_book = book_cells[bk_slug]
        if not cells_for_book:
            continue
        cells_dict = {}
        details_dict = {}
        bk_lags = []
        bk_quoted = []
        bk_shas = set()
        bk_raw_shas = set()
        bk_urls = set()
        for score_key in sorted(cells_for_book):
            _rank, lag_m, eff_odd, detail, q_dt, sha, url, raw_sha = cells_for_book[score_key]
            cells_dict[score_key] = round(eff_odd, 6)
            details_dict[score_key] = detail
            bk_lags.append(lag_m)
            bk_quoted.append(q_dt)
            bk_shas.add(sha)
            if isinstance(raw_sha, str):
                bk_raw_shas.add(raw_sha)
            bk_urls.add(url)
        shas_sorted = sorted(bk_shas)
        raw_shas_sorted = sorted(bk_raw_shas)
        urls_sorted = sorted(bk_urls)
        entry = {
            'cells': cells_dict,
            'cell_details': details_dict,
            'quoted_at': max(bk_quoted).isoformat(),
            'oldest_quoted_at': min(bk_quoted).isoformat(),
            'lag_minutes': _lag_summary(bk_lags),
            'source_sha256': shas_sorted[-1],
            'source_sha256s': shas_sorted,
            'source_url': urls_sorted[-1],
        }
        if raw_shas_sorted:
            entry['raw_response_sha256'] = raw_shas_sorted[-1]
            entry['raw_response_sha256s'] = raw_shas_sorted
        books_map[bk_slug] = entry
        all_lags.extend(bk_lags)

    one_sided_cells = [
        row
        for bk_slug in sorted(book_one_sided)
        for _rank, row in book_one_sided[bk_slug].values()
    ]
    one_sided_sorted = sorted(
        one_sided_cells,
        key=lambda r: (r['bookmaker'], r['score'], aware(r['quoted_at']).astimezone(timezone.utc), r['available_side']),
    )
    return {
        'requested': requested,
        'books': books_map,
        'lags': all_lags,
        'stale_count': sum(book_stale.values()),
        'missing_clock_count': sum(book_missing_clock.values()),
        'one_sided_only_count': len(one_sided_sorted),
        'one_sided_cells': one_sided_sorted,
        'unknown_outcome_count': len(unknown_outcome_ids),
        'unknown_outcome_ids': sorted(unknown_outcome_ids),
    }


def _summarize_btts(quotes, *, source_provider, reason, one_sided_count, evidence):
    if quotes:
        p_yes = float(statistics.median(q['p_yes'] for q in quotes))
        p_no = 1.0 - p_yes
        sharp_quotes = [q for q in quotes if q['sharp_family'] is not None]
        sharp_families = sorted({q['sharp_family'] for q in sharp_quotes})
        sharp_books = sorted({q['bookmaker'] for q in sharp_quotes})
        sharp_p_yes = float(statistics.median(q['p_yes'] for q in sharp_quotes)) if sharp_quotes else None
        sharp_p_no = (1.0 - sharp_p_yes) if sharp_p_yes is not None else None
        return {
            'status': 'AVAILABLE',
            'reason': None,
            'source_provider': source_provider,
            'p_yes': round(p_yes, 6),
            'p_no': round(p_no, 6),
            'sharp_p_yes': round(sharp_p_yes, 6) if sharp_p_yes is not None else None,
            'sharp_p_no': round(sharp_p_no, 6) if sharp_p_no is not None else None,
            'qualified_book_count': len(quotes),
            'sharp_book_count': len(sharp_families),
            'sharp_families': sharp_families,
            'sharp_books': sharp_books,
            'has_dual_sharp_books': len(sharp_families) >= 2,
            'one_sided_only_count': one_sided_count,
            'lag_minutes': _lag_summary([q['lag_minutes'] for q in quotes]),
            'quotes': quotes,
            'evidence': evidence,
        }
    return {
        'status': 'UNAVAILABLE',
        'reason': reason,
        'source_provider': source_provider,
        'p_yes': None,
        'p_no': None,
        'sharp_p_yes': None,
        'sharp_p_no': None,
        'qualified_book_count': 0,
        'sharp_book_count': 0,
        'sharp_families': [],
        'sharp_books': [],
        'has_dual_sharp_books': False,
        'one_sided_only_count': one_sided_count,
        'lag_minutes': None,
        'quotes': [],
        'evidence': evidence,
    }


def _summarize_alternate_totals(quotes, *, reason, rejected_lines, evidence):
    if not quotes:
        return {
            'status': 'UNAVAILABLE',
            'reason': reason,
            'source_provider': 'the-odds-api' if reason != 'NOT_REQUESTED' else None,
            'qualified_book_count': 0,
            'sharp_book_count': 0,
            'sharp_families': [],
            'sharp_books': [],
            'has_dual_sharp_books': False,
            'bilateral_line_count': 0,
            'one_sided_only_count': len(rejected_lines),
            'rejected_lines': rejected_lines,
            'monotonicity_ok': None,
            'monotonicity_violations': [],
            'pinnacle_core_lines': [],
            'pinnacle_line_details': {},
            'betfair_half_lines': [],
            'betfair_line_details': {},
            'lines': [],
            'lag_minutes': None,
            'quotes': [],
            'evidence': evidence,
        }

    books = sorted({q['bookmaker'] for q in quotes})
    sharp_quotes = [q for q in quotes if q['sharp_family'] is not None]
    sharp_families = sorted({q['sharp_family'] for q in sharp_quotes})
    sharp_books = sorted({q['bookmaker'] for q in sharp_quotes})

    # Per-book monotonicity check (p_over must be non-increasing as line increases)
    violations = []
    by_book = defaultdict(list)
    for q in quotes:
        by_book[q['bookmaker']].append(q)
    for bk, rows in sorted(by_book.items()):
        ordered = sorted(rows, key=lambda r: r['line'])
        for prev, curr in zip(ordered, ordered[1:]):
            if curr['p_over'] > prev['p_over'] + MONOTONICITY_TOLERANCE:
                violations.append({
                    'scope': 'bookmaker',
                    'bookmaker': bk,
                    'lower_line': prev['line'],
                    'lower_p_over': prev['p_over'],
                    'higher_line': curr['line'],
                    'higher_p_over': curr['p_over'],
                })

    # Consensus per-line aggregation
    by_line = defaultdict(list)
    for q in quotes:
        by_line[q['line']].append(q)
    lines = []
    for line_val in sorted(by_line):
        rows = by_line[line_val]
        p_over = float(statistics.median(r['p_over'] for r in rows))
        p_under = 1.0 - p_over
        line_sharp_families = sorted({r['sharp_family'] for r in rows if r['sharp_family'] is not None})
        lines.append({
            'line': line_val,
            'p_over': round(p_over, 6),
            'p_under': round(p_under, 6),
            'book_count': len(rows),
            'sharp_book_count': len(line_sharp_families),
            'books': sorted(r['bookmaker'] for r in rows),
        })
    for prev, curr in zip(lines, lines[1:]):
        if curr['p_over'] > prev['p_over'] + MONOTONICITY_TOLERANCE:
            violations.append({
                'scope': 'consensus',
                'lower_line': prev['line'],
                'lower_p_over': prev['p_over'],
                'higher_line': curr['line'],
                'higher_p_over': curr['p_over'],
            })

    # Pinnacle core lines
    pin_rows = sorted(by_book.get('pinnacle', ()), key=lambda r: r['line'])
    pinnacle_core_lines = [r['line'] for r in pin_rows]
    pinnacle_line_details = {
        str(r['line']): {
            'p_over': r['p_over'],
            'p_under': r['p_under'],
            'decimal_odds': r['decimal_odds'],
            'overround': r['overround'],
        }
        for r in pin_rows
    }

    # Betfair half-integer lines (prefer betfair_ex_uk, then betfair_ex_eu, then other betfair*)
    bf_priority = ('betfair_ex_uk', 'betfair_ex_eu', 'betfair_sb_uk', 'betfair_exchange', 'betfair')
    bf_by_line = {}
    for bk in bf_priority:
        for r in by_book.get(bk, ()):
            line_val = r['line']
            if (2 * line_val).is_integer() and not float(line_val).is_integer():
                bf_by_line.setdefault(line_val, r)
    for bk, rows in sorted(by_book.items()):
        if sharp_bookmaker_family(bk) == 'betfair':
            for r in rows:
                line_val = r['line']
                if (2 * line_val).is_integer() and not float(line_val).is_integer():
                    bf_by_line.setdefault(line_val, r)
    betfair_half_lines = sorted(bf_by_line)
    betfair_line_details = {
        str(line_val): {
            'bookmaker': bf_by_line[line_val]['bookmaker'],
            'p_over': bf_by_line[line_val]['p_over'],
            'p_under': bf_by_line[line_val]['p_under'],
            'decimal_odds': bf_by_line[line_val]['decimal_odds'],
            'overround': bf_by_line[line_val]['overround'],
        }
        for line_val in betfair_half_lines
    }

    return {
        'status': 'AVAILABLE',
        'reason': None,
        'source_provider': 'the-odds-api',
        'qualified_book_count': len(books),
        'sharp_book_count': len(sharp_families),
        'sharp_families': sharp_families,
        'sharp_books': sharp_books,
        'has_dual_sharp_books': len(sharp_families) >= 2,
        'bilateral_line_count': len(lines),
        'one_sided_only_count': len(rejected_lines),
        'rejected_lines': rejected_lines,
        'monotonicity_ok': len(violations) == 0,
        'monotonicity_violations': violations,
        'pinnacle_core_lines': pinnacle_core_lines,
        'pinnacle_line_details': pinnacle_line_details,
        'betfair_half_lines': betfair_half_lines,
        'betfair_line_details': betfair_line_details,
        'lines': lines,
        'lag_minutes': _lag_summary([q['lag_minutes'] for q in quotes]),
        'quotes': quotes,
        'evidence': evidence,
    }


def _summarize_correct_score(
    books_map,
    lags,
    *,
    source_provider='api-football',
    reason,
    evidence,
    one_sided_only_count=0,
    one_sided_cells=(),
    unknown_outcome_count=0,
):
    """Structural & relative-pricing metadata for correct_score — never mechanical full-grid normalization."""
    if not books_map:
        return {
            'status': 'UNAVAILABLE',
            'reason': reason,
            'source_provider': source_provider if reason != 'NOT_REQUESTED' else None,
            'book_count': 0,
            'books': [],
            'bookmaker_family_count': 0,
            'bookmaker_families': [],
            'sharp_book_count': 0,
            'sharp_families': [],
            'sharp_books': [],
            'has_dual_sharp_books': False,
            'per_book_quote_counts': {},
            'per_book_inverse_odds_sum': {},
            'median_inverse_odds_sum': None,
            'has_dual_book_shared_cell': False,
            'shared_cell_count': 0,
            'dispersion': None,
            'one_sided_only_count': one_sided_only_count,
            'one_sided_cells': list(one_sided_cells),
            'unknown_outcome_count': unknown_outcome_count,
            'book_cell_odds': {},
            'lag_minutes': None,
            'evidence': evidence,
        }

    books = sorted(books_map)
    all_families = sorted({bookmaker_family(bk) for bk in books if bookmaker_family(bk) is not None})
    sharp_families = sorted({sharp_bookmaker_family(bk) for bk in books if sharp_bookmaker_family(bk) is not None})
    sharp_books = sorted(bk for bk in books if sharp_bookmaker_family(bk) is not None)
    per_book_counts = {}
    per_book_inv_sum = {}
    cell_family_logs = defaultdict(lambda: defaultdict(list))
    for bk in books:
        cells = books_map[bk]['cells']
        fam = bookmaker_family(bk)
        per_book_counts[bk] = len(cells)
        per_book_inv_sum[bk] = round(sum(1.0 / odd for odd in cells.values()), 6)
        if fam is not None:
            for score_cell, odd in cells.items():
                cell_family_logs[score_cell][fam].append(math.log(float(odd)))
    shared_cells = sorted(cell for cell, fams in cell_family_logs.items() if len(fams) >= 2)
    log_ranges = []
    for cell in shared_cells:
        fam_meds = [float(statistics.median(vals)) for vals in cell_family_logs[cell].values()]
        log_ranges.append(max(fam_meds) - min(fam_meds))
    dispersion = (
        {
            'shared_cell_count': len(shared_cells),
            'median_log_odds_range': round(float(statistics.median(log_ranges)), 6),
            'max_log_odds_range': round(float(max(log_ranges)), 6),
        }
        if log_ranges else None
    )
    median_inv_sum = round(float(statistics.median(per_book_inv_sum.values())), 6)
    book_cell_odds = {}
    for bk in books:
        info = books_map[bk]
        sorted_cells = dict(sorted(info['cells'].items()))
        entry = {
            'quoted_at': info['quoted_at'],
            'sharp_family': sharp_bookmaker_family(bk),
            'bookmaker_family': bookmaker_family(bk),
            'cells': sorted_cells,
            'cell_implied_probs': {cell: round(1.0 / odd, 6) for cell, odd in sorted_cells.items()},
        }
        if 'cell_details' in info:
            entry['cell_details'] = dict(sorted(info['cell_details'].items()))
        if 'source_sha256' in info:
            entry['source_sha256'] = info['source_sha256']
        if 'source_sha256s' in info:
            entry['source_sha256s'] = list(info['source_sha256s'])
        if 'raw_response_sha256' in info:
            entry['raw_response_sha256'] = info['raw_response_sha256']
        if 'raw_response_sha256s' in info:
            entry['raw_response_sha256s'] = list(info['raw_response_sha256s'])
        book_cell_odds[bk] = entry
    return {
        'status': 'AVAILABLE',
        'reason': None,
        'source_provider': source_provider,
        'book_count': len(books),
        'books': books,
        'bookmaker_family_count': len(all_families),
        'bookmaker_families': all_families,
        'sharp_book_count': len(sharp_families),
        'sharp_families': sharp_families,
        'sharp_books': sharp_books,
        'has_dual_sharp_books': len(sharp_families) >= 2,
        'per_book_quote_counts': per_book_counts,
        'per_book_inverse_odds_sum': per_book_inv_sum,
        'median_inverse_odds_sum': median_inv_sum,
        'has_dual_book_shared_cell': len(shared_cells) > 0,
        'shared_cell_count': len(shared_cells),
        'dispersion': dispersion,
        'one_sided_only_count': one_sided_only_count,
        'one_sided_cells': list(one_sided_cells),
        'unknown_outcome_count': unknown_outcome_count,
        'book_cell_odds': book_cell_odds,
        'lag_minutes': _lag_summary(lags),
        'evidence': evidence,
    }


def _summarize_af_exact_goals(books_map, lags, *, reason):
    if not books_map:
        return {
            'status': 'UNAVAILABLE',
            'reason': reason,
            'source_provider': 'api-football' if reason != 'NOT_REQUESTED' else None,
            'book_count': 0,
            'per_book_quote_counts': {},
            'median_inverse_odds_sum': None,
            'lag_minutes': None,
        }
    per_book_counts = {bk: len(info['labels']) for bk, info in sorted(books_map.items())}
    inv_sums = [sum(1.0 / odd for odd in info['labels'].values()) for info in books_map.values()]
    return {
        'status': 'AVAILABLE',
        'reason': None,
        'source_provider': 'api-football',
        'book_count': len(books_map),
        'per_book_quote_counts': per_book_counts,
        'median_inverse_odds_sum': round(float(statistics.median(inv_sums)), 6),
        'lag_minutes': _lag_summary(lags),
    }


def _summarize_af_team_totals(quotes, *, reason, one_sided_count):
    if not quotes:
        return {
            'status': 'UNAVAILABLE',
            'reason': reason,
            'source_provider': 'api-football' if reason != 'NOT_REQUESTED' else None,
            'book_count': 0,
            'home_lines': [],
            'away_lines': [],
            'one_sided_only_count': one_sided_count,
            'lag_minutes': None,
            'quotes': [],
        }
    return {
        'status': 'AVAILABLE',
        'reason': None,
        'source_provider': 'api-football',
        'book_count': len({q['bookmaker'] for q in quotes}),
        'home_lines': sorted({q['line'] for q in quotes if q['team'] == 'home'}),
        'away_lines': sorted({q['line'] for q in quotes if q['team'] == 'away'}),
        'one_sided_only_count': one_sided_count,
        'lag_minutes': _lag_summary([q['lag_minutes'] for q in quotes]),
        'quotes': quotes,
    }


def _unavailable_bundle(reason, evidence):
    return {
        'btts': _summarize_btts([], source_provider=None, reason=reason, one_sided_count=0, evidence=evidence),
        'alternate_totals': _summarize_alternate_totals([], reason=reason, rejected_lines=[], evidence=evidence),
        'correct_score': _summarize_correct_score({}, [], source_provider=None, reason=reason, evidence=evidence),
        'api_football_secondary': {
            'btts': _summarize_btts([], source_provider=None, reason=reason, one_sided_count=0, evidence=evidence),
            'exact_goals': _summarize_af_exact_goals({}, [], reason=reason),
            'team_totals': _summarize_af_team_totals([], reason=reason, one_sided_count=0),
        },
        'evidence': evidence,
    }


def score_market_features(fixture, *, max_age=MAXIMUM_QUOTE_AGE, oddspapi_outcome_map=None):
    """Read-only extraction of BTTS, alternate_totals, OddsPapi Market 10336, and API-Football evidence."""
    empty_ev = {
        'verified_odds_api_captures': 0,
        'verified_api_football_captures': 0,
        'verified_oddspapi_captures': 0,
    }
    if not isinstance(fixture, dict):
        return _unavailable_bundle('IDENTITY_CONFLICT', empty_ev)
    try:
        if max_age is not None and (not isinstance(max_age, timedelta) or max_age < timedelta(0)):
            raise ValueError('invalid max_age')
        raw_cutoff = fixture.get('cutoff_at')
        if raw_cutoff is None:
            return _unavailable_bundle('MISSING_RECEIPT', empty_ev)
        cutoff = aware(raw_cutoff).astimezone(timezone.utc)
        kickoff = aware(fixture['kickoff_at']).astimezone(timezone.utc)
        competition = (fixture.get('competition') or fixture['cohort']).split(':', 1)[0].strip().casefold()
        cohort = (fixture.get('cohort') or competition).split(':', 1)[0].strip().casefold()
        if (competition != cohort or not cutoff < kickoff
                or not isinstance(fixture.get('match_id'), str) or not fixture['match_id'].strip()
                or any(fixture.get(k) not in (None, 'regulation_90') for k in ('score_basis', 'period'))):
            raise ValueError('invalid fixture context')
    except _INVALID_INPUT:
        return _unavailable_bundle('IDENTITY_CONFLICT', empty_ev)

    sport = COMPETITION_TO_ODDS_SPORT_KEY.get(competition)
    retained = fixture.get('quote_source_evidence')
    retained = retained if isinstance(retained, dict) else {}
    loaded = {}

    # 1. Verify The Odds API captures
    odds_captures = {}
    odds_failures = Counter()
    odds_failures_by_market = defaultdict(Counter)
    if sport is not None:
        for item, reference in _iter_odds_api_sources(fixture, retained):
            verified, fail_reason, hinted_markets = _verify_odds_api_capture(
                fixture, item, reference, retained, sport, cutoff, loaded, odds_captures,
            )
            if verified is not None:
                cap_key, event, req_markets = verified
                odds_captures[cap_key] = (event, req_markets)
            elif fail_reason is not None:
                odds_failures[fail_reason] += 1
                for mkey in hinted_markets:
                    odds_failures_by_market[mkey][fail_reason] += 1

    odds_event_conflict = len({cap_key[3] for cap_key in odds_captures}) > 1
    if odds_event_conflict:
        odds_failures['IDENTITY_CONFLICT'] += 1
        odds_captures = {}

    # 2. Verify API-Football captures (secondary read-only source); deduplicate strictly post-verification
    af_captures_by_key = {}
    af_failures = Counter()
    if competition in COMPETITION_TO_API_FOOTBALL_LEAGUE_ID:
        for item in _iter_api_football_sources(fixture, retained):
            verified, fail_reason = _verify_api_football_capture(fixture, item, retained, cutoff, loaded)
            if verified is not None:
                af_key = verified[:4]  # (captured_at, url, sha, fid)
                af_captures_by_key.setdefault(af_key, verified)
            elif fail_reason is not None:
                af_failures[fail_reason] += 1
    af_captures = list(af_captures_by_key.values())

    af_event_conflict = len({row[3] for row in af_captures}) > 1
    if af_event_conflict:
        af_failures['IDENTITY_CONFLICT'] += 1
        af_captures = []

    # 3. Verify OddsPapi v4 Market 10336 captures (primary low-vig Correct Score source)
    oddspapi_captures_by_key = {}
    oddspapi_failures = Counter()
    for item in _iter_oddspapi_sources(fixture, retained):
        verified, fail_reason = _verify_oddspapi_capture(
            fixture, item, retained, competition, cutoff, kickoff, loaded,
        )
        if verified is not None:
            op_key = verified[:4]  # (captured_at, url, sha, fid)
            oddspapi_captures_by_key.setdefault(op_key, verified)
        elif fail_reason is not None:
            oddspapi_failures[fail_reason] += 1
    oddspapi_captures = list(oddspapi_captures_by_key.values())

    oddspapi_event_conflict = len({row[3] for row in oddspapi_captures}) > 1
    if oddspapi_event_conflict:
        oddspapi_failures['IDENTITY_CONFLICT'] += 1
        oddspapi_captures = []

    odds_parsed = _parse_odds_api_btts_and_alt_totals(odds_captures, cutoff, max_age)
    af_parsed = _parse_api_football_markets(af_captures, cutoff, max_age)
    oddspapi_parsed = _parse_oddspapi_correct_score(
        oddspapi_captures, cutoff, max_age, outcome_map=oddspapi_outcome_map,
    )

    base_evidence = {
        'cutoff_at': cutoff.isoformat(),
        'max_quote_age_seconds': max_age.total_seconds() if max_age is not None else None,
        'verified_odds_api_captures': len(odds_captures),
        'verified_api_football_captures': len(af_captures),
        'verified_oddspapi_captures': len(oddspapi_captures),
        'odds_api_capture_failures': dict(odds_failures),
        'api_football_capture_failures': dict(af_failures),
        'oddspapi_capture_failures': dict(oddspapi_failures),
    }

    def _pick_odds_reason(mkey, parsed_section):
        if parsed_section['stale_count'] > 0:
            return 'STALE_OVER_60M'
        if parsed_section['one_sided_only_count'] > 0:
            return 'ONE_SIDED_ONLY'
        if parsed_section['missing_clock_count'] > 0:
            return 'MISSING_RECEIPT'
        if odds_event_conflict or odds_failures_by_market[mkey].get('IDENTITY_CONFLICT'):
            return 'IDENTITY_CONFLICT'
        if odds_failures_by_market[mkey].get('MISSING_RECEIPT'):
            return 'MISSING_RECEIPT'
        if parsed_section['requested']:
            return 'MARKET_NOT_OPEN'
        return 'NOT_REQUESTED'

    def _pick_af_reason(stale_count, *, one_sided_count=0):
        if stale_count > 0:
            return 'STALE_OVER_60M'
        if one_sided_count > 0:
            return 'ONE_SIDED_ONLY'
        if af_parsed['missing_clock_count'] > 0:
            return 'MISSING_RECEIPT'
        if af_event_conflict or af_failures.get('IDENTITY_CONFLICT'):
            return 'IDENTITY_CONFLICT'
        if af_failures.get('MISSING_RECEIPT'):
            return 'MISSING_RECEIPT'
        if af_parsed['requested']:
            return 'MARKET_NOT_OPEN'
        return 'NOT_REQUESTED'

    def _pick_oddspapi_reason():
        if oddspapi_parsed['stale_count'] > 0:
            return 'STALE_OVER_60M'
        if oddspapi_parsed['one_sided_only_count'] > 0:
            return 'ONE_SIDED_ONLY'
        if oddspapi_parsed['missing_clock_count'] > 0:
            return 'MISSING_RECEIPT'
        if oddspapi_event_conflict or oddspapi_failures.get('IDENTITY_CONFLICT'):
            return 'IDENTITY_CONFLICT'
        if oddspapi_failures.get('MISSING_RECEIPT'):
            return 'MISSING_RECEIPT'
        if oddspapi_parsed['requested']:
            return 'MARKET_NOT_OPEN'
        return 'NOT_REQUESTED'

    # Assemble alternate_totals (The Odds API)
    alt_data = odds_parsed['alternate_totals']
    alt_reason = None if alt_data['quotes'] else _pick_odds_reason('alternate_totals', alt_data)
    alternate_totals_out = _summarize_alternate_totals(
        alt_data['quotes'],
        reason=alt_reason,
        rejected_lines=alt_data['rejected_lines'],
        evidence=dict(base_evidence, market_requested=alt_data['requested']),
    )

    # Assemble Correct Score (OddsPapi Market 10336 primary, API-Football secondary fallback)
    cs_af_data = af_parsed['correct_score']
    cs_af_reason = None if cs_af_data['books'] else _pick_af_reason(cs_af_data['stale_count'])
    af_cs_out = _summarize_correct_score(
        cs_af_data['books'],
        cs_af_data['lags'],
        source_provider='api-football',
        reason=cs_af_reason,
        evidence=dict(base_evidence, market_requested=af_parsed['requested']),
    )
    if oddspapi_parsed['books']:
        correct_score_out = _summarize_correct_score(
            oddspapi_parsed['books'],
            oddspapi_parsed['lags'],
            source_provider='oddspapi',
            reason=None,
            evidence=dict(
                base_evidence,
                market_requested=True,
                secondary_provider_status=af_cs_out['status'],
                unknown_outcome_ids=oddspapi_parsed['unknown_outcome_ids'],
            ),
            one_sided_only_count=oddspapi_parsed['one_sided_only_count'],
            one_sided_cells=oddspapi_parsed['one_sided_cells'],
            unknown_outcome_count=oddspapi_parsed['unknown_outcome_count'],
        )
    elif cs_af_data['books']:
        correct_score_out = dict(
            af_cs_out,
            evidence=dict(
                af_cs_out['evidence'],
                primary_oddspapi_reason=_pick_oddspapi_reason(),
            ),
        )
    else:
        oddspapi_cs_reason = _pick_oddspapi_reason()
        if oddspapi_cs_reason != 'NOT_REQUESTED':
            chosen_cs_reason = oddspapi_cs_reason
            chosen_cs_provider = 'oddspapi'
        elif cs_af_reason != 'NOT_REQUESTED':
            chosen_cs_reason = cs_af_reason
            chosen_cs_provider = 'api-football'
        else:
            chosen_cs_reason = 'NOT_REQUESTED'
            chosen_cs_provider = None
        correct_score_out = _summarize_correct_score(
            {},
            [],
            source_provider=chosen_cs_provider,
            reason=chosen_cs_reason,
            evidence=dict(
                base_evidence,
                market_requested=oddspapi_parsed['requested'] or af_parsed['requested'],
                oddspapi_reason=oddspapi_cs_reason,
                api_football_reason=cs_af_reason,
                unknown_outcome_ids=oddspapi_parsed['unknown_outcome_ids'],
            ),
            one_sided_only_count=oddspapi_parsed['one_sided_only_count'],
            one_sided_cells=oddspapi_parsed['one_sided_cells'],
            unknown_outcome_count=oddspapi_parsed['unknown_outcome_count'],
        )

    af_btts_data = af_parsed['btts']
    af_btts_reason = None if af_btts_data['quotes'] else _pick_af_reason(
        af_btts_data['stale_count'], one_sided_count=af_btts_data['one_sided_only_count'],
    )
    af_btts_out = _summarize_btts(
        af_btts_data['quotes'],
        source_provider='api-football' if af_btts_reason != 'NOT_REQUESTED' else None,
        reason=af_btts_reason,
        one_sided_count=af_btts_data['one_sided_only_count'],
        evidence=dict(base_evidence, market_requested=af_parsed['requested']),
    )

    eg_data = af_parsed['exact_goals']
    eg_reason = None if eg_data['books'] else _pick_af_reason(eg_data['stale_count'])
    eg_out = _summarize_af_exact_goals(eg_data['books'], eg_data['lags'], reason=eg_reason)

    tt_data = af_parsed['team_totals']
    tt_reason = None if tt_data['quotes'] else _pick_af_reason(
        tt_data['stale_count'], one_sided_count=tt_data['one_sided_only_count'],
    )
    tt_out = _summarize_af_team_totals(
        tt_data['quotes'], reason=tt_reason, one_sided_count=tt_data['one_sided_only_count'],
    )

    # Assemble top-level BTTS (The Odds API primary, API-Football secondary compatible fallback)
    odds_btts = odds_parsed['btts']
    if odds_btts['quotes']:
        btts_out = _summarize_btts(
            odds_btts['quotes'],
            source_provider='the-odds-api',
            reason=None,
            one_sided_count=odds_btts['one_sided_only_count'],
            evidence=dict(base_evidence, market_requested=True, secondary_provider_status=af_btts_out['status']),
        )
    elif af_btts_data['quotes']:
        btts_out = dict(
            af_btts_out,
            evidence=dict(base_evidence, market_requested=True, primary_odds_api_reason=_pick_odds_reason('btts', odds_btts)),
        )
    else:
        odds_btts_reason = _pick_odds_reason('btts', odds_btts)
        if odds_btts_reason != 'NOT_REQUESTED':
            chosen_reason = odds_btts_reason
            chosen_provider = 'the-odds-api'
        elif af_btts_reason != 'NOT_REQUESTED':
            chosen_reason = af_btts_reason
            chosen_provider = 'api-football'
        else:
            chosen_reason = 'NOT_REQUESTED'
            chosen_provider = None
        btts_out = _summarize_btts(
            [],
            source_provider=chosen_provider,
            reason=chosen_reason,
            one_sided_count=odds_btts['one_sided_only_count'] + af_btts_data['one_sided_only_count'],
            evidence=dict(
                base_evidence,
                market_requested=odds_btts['requested'] or af_parsed['requested'],
                odds_api_reason=odds_btts_reason,
                api_football_reason=af_btts_reason,
            ),
        )

    return {
        'btts': btts_out,
        'alternate_totals': alternate_totals_out,
        'correct_score': correct_score_out,
        'api_football_secondary': {
            'btts': af_btts_out,
            'exact_goals': eg_out,
            'team_totals': tt_out,
        },
        'evidence': base_evidence,
    }
