"""Compare authenticated 1X2 history against the effective pre-match quote."""
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

try:
    from runtime.quote_contract import (
        _infer_quote_rows, _odds_api_quote_rows, _retained_quote_response,
        aware, canonical_bookmaker, has_proxy_time_metadata, normalize_host, quote_time_authenticity,
    )
    from runtime.sharp_consensus_kernel import (
        MAXIMUM_QUOTE_AGE, SIDES, collect_valid_market_snapshots, power_devig, resolve_valid_1x2_book_quotes,
    )
except ModuleNotFoundError:
    from quote_contract import (
        _infer_quote_rows, _odds_api_quote_rows, _retained_quote_response,
        aware, canonical_bookmaker, has_proxy_time_metadata, normalize_host, quote_time_authenticity,
    )
    from sharp_consensus_kernel import (
        MAXIMUM_QUOTE_AGE, SIDES, collect_valid_market_snapshots, power_devig, resolve_valid_1x2_book_quotes,
    )


LOOKBACK = timedelta(hours=24)
BEIJING = timezone(timedelta(hours=8))


@dataclass(frozen=True, order=True)
class _Capture:
    quoted_at: datetime
    query_time: datetime
    source_sha256: str
    prices: tuple


def _bookmaker(value):
    return canonical_bookmaker(value).strip().casefold()


def _capture(row):
    odds = row['decimal_odds']
    if not isinstance(odds, dict) or set(odds) != set(SIDES):
        raise ValueError('complete 1X2 prices required')
    return _Capture(
        aware(row['quoted_at']), aware(row['query_time']), row['source_sha256'],
        tuple(odds[side] for side in SIDES),
    )


def _snapshot_rows(rows):
    if not isinstance(rows, list):
        return []
    return [row for row in rows if isinstance(row, dict) and row.get('market') == '1x2'
            and all(isinstance(row.get(key), str) for key in ('bookmaker', 'provider_match_id', 'source_sha256'))]


def _collect_history(fixture, rows):
    try:
        return collect_valid_market_snapshots(dict(fixture, market_snapshots=rows), max_age=LOOKBACK)
    except (AttributeError, KeyError, OverflowError, TypeError, ValueError):
        # A malformed retained response must not discard independent source rows.
        eligible = defaultdict(list)
        for row in rows:
            try:
                validated = collect_valid_market_snapshots(dict(fixture, market_snapshots=[row]), max_age=LOOKBACK)
            except (AttributeError, KeyError, OverflowError, TypeError, ValueError):
                continue
            for book, markets in validated.items():
                eligible[book].extend(markets['1x2'])
        return {book: {'1x2': entries} for book, entries in eligible.items()}


def _effective_captures(prediction, fixture):
    quotes = prediction.get('effective_h2h_quotes')
    if not isinstance(quotes, dict):
        rows = sorted(fixture['market_snapshots'], key=lambda row: (row['source_sha256'], row['provider_match_id']))
        quotes = resolve_valid_1x2_book_quotes(dict(fixture, market_snapshots=rows), max_age=MAXIMUM_QUOTE_AGE)
    effective = defaultdict(set)
    for book, row in quotes.items():
        if not isinstance(book, str) or not isinstance(row, dict):
            continue
        try:
            effective[_bookmaker(book), row['provider_match_id']].add(_capture(row))
        except (KeyError, TypeError, ValueError):
            continue
    return effective


def _source_quote_is_unambiguous(row, capture, proof):
    response = _retained_quote_response(proof, capture.source_sha256)
    provider_rows = (
        _infer_quote_rows if normalize_host(row['source_url']) == 'api.infersports.dev' else _odds_api_quote_rows
    )
    bookmaker = _bookmaker(row['bookmaker'])
    versions = {
        (aware(stamp), tuple(prices[side] for side in SIDES))
        for raw, book, market, line, prices, stamp in provider_rows(response, row['provider_match_id'])
        if market == '1x2' and line is None and isinstance(book, str) and _bookmaker(book) == bookmaker
        and not has_proxy_time_metadata(raw)
    }
    return versions == {(capture.quoted_at, capture.prices)}


def _verified_availability(fixture, row, capture, cutoff):
    try:
        # Retained channel history may carry the original snapshot's availability clock.
        available_at = capture.query_time
        if any(key in row for key in ('origin_cutoff_at', 'origin_created_at', 'origin_market_max_age_seconds')):
            origin_cutoff = aware(row['origin_cutoff_at'])
            available_at = aware(row['origin_created_at'])
            age = row.get('origin_market_max_age_seconds', MAXIMUM_QUOTE_AGE.total_seconds())
            if (not capture.query_time <= origin_cutoff <= available_at <= cutoff
                    or type(age) not in (int, float) or not 0 <= age <= MAXIMUM_QUOTE_AGE.total_seconds()
                    or origin_cutoff - capture.quoted_at > timedelta(seconds=age)):
                return None
            fixture = dict(fixture, cutoff_at=row['origin_cutoff_at'])
        retained = fixture.get('quote_source_evidence')
        proof = row.get('source_evidence', row.get('evidence'))
        if proof is None and isinstance(retained, dict):
            proof = retained.get(capture.source_sha256)
        if isinstance(proof, dict) and 'captured_at' in proof and aware(proof['captured_at']) != capture.query_time:
            return None
        if (quote_time_authenticity(fixture, row, require_quote_evidence=True)['authentic']
                and _source_quote_is_unambiguous(row, capture, proof)):
            return available_at
    except (AttributeError, KeyError, OSError, OverflowError, TypeError, ValueError):
        return None
    return None


def _history_is_consistent(captures):
    prices_at_quote = {}
    versions_at_capture = {}
    versions_by_source = {}
    for capture in captures:
        version = (capture.quoted_at, capture.prices)
        if (prices_at_quote.setdefault(capture.quoted_at, capture.prices) != capture.prices
                or versions_at_capture.setdefault(capture.query_time, version) != version
                or versions_by_source.setdefault(capture.source_sha256, version) != version):
            return False
    return True


def _same_prediction_context(prediction, fixture, cutoff):
    if 'match_id' in prediction and prediction['match_id'] != fixture.get('match_id'):
        return False
    origin = prediction.get('input')
    if not isinstance(origin, dict):
        return True
    try:
        return (
            origin.get('match_id', fixture.get('match_id')) == fixture.get('match_id')
            and ('cutoff_at' not in origin or aware(origin['cutoff_at']) == cutoff)
            and ('kickoff_at' not in origin or aware(origin['kickoff_at']) == aware(fixture['kickoff_at']))
        )
    except (KeyError, TypeError, ValueError):
        return False


def evaluate(prediction, fixture, favorite_side):
    """Return the largest de-vigged drop (or smallest rise) and its source evidence."""
    if not isinstance(fixture, dict):
        return None, None
    try:
        cutoff = aware(fixture['cutoff_at'])
    except (KeyError, TypeError, ValueError):
        return None, None
    if not _same_prediction_context(prediction, fixture, cutoff):
        return None, None

    live = _snapshot_rows(fixture.get('market_snapshots'))
    if not live:
        return None, None
    source = fixture.get('source_evidence')
    history = _snapshot_rows(source.get('alert_history_1x2')) if isinstance(source, dict) else []
    rows = live + history
    counts = Counter((_bookmaker(row['bookmaker']), row['provider_match_id']) for row in rows)
    possible_history = [row for row in rows if counts[_bookmaker(row['bookmaker']), row['provider_match_id']] > 1]
    if not possible_history:
        return None, None
    eligible = _collect_history(fixture, possible_history)
    effective = _effective_captures(prediction, dict(fixture, market_snapshots=live))
    live_ids = {id(row) for row in live}

    series = defaultdict(list)
    quote_times = defaultdict(set)
    for book, markets in eligible.items():
        bookmaker = _bookmaker(book)
        for row in markets['1x2']:
            capture = _capture(row)
            event = row['provider_match_id']
            host = normalize_host(row['source_url'])
            is_anchor = (
                id(row) in live_ids and cutoff - capture.quoted_at <= MAXIMUM_QUOTE_AGE
                and capture in effective.get((bookmaker, event), ())
            )
            series[bookmaker, host, event].append((row, capture, is_anchor))
            quote_times[bookmaker, event].add(capture.quoted_at)

    # Authenticate quotes individually so unrelated market evidence cannot change a series.
    quote_context = dict(fixture, market_snapshots=[], total_quote=None)
    verified = {}
    anchor_hosts = defaultdict(set)
    for (bookmaker, host, event), candidates in sorted(series.items()):
        if len(quote_times[bookmaker, event]) < 2 or not any(is_anchor for _, _, is_anchor in candidates):
            continue
        captures = {}
        anchors = set()
        for row, capture, is_anchor in candidates:
            available_at = _verified_availability(quote_context, row, capture, cutoff)
            if available_at is None:
                continue
            captures[capture] = min(captures.get(capture, available_at), available_at)
            if is_anchor:
                anchors.add(capture)
                anchor_hosts[bookmaker, event, capture].add(host)
        verified[bookmaker, host, event] = captures, anchors

    favorite_index = SIDES.index(favorite_side)
    change, evidence = None, None
    for (bookmaker, host, event), (captures, anchors) in verified.items():
        anchors = [capture for capture in anchors if len(anchor_hosts[bookmaker, event, capture]) == 1]
        if not anchors or not _history_is_consistent(captures):
            continue
        last = max(anchors)
        earlier = [capture for capture, available_at in captures.items()
                   if capture.quoted_at < last.quoted_at and capture.query_time < last.query_time
                   and available_at <= last.query_time]
        if not earlier:
            continue
        first = min(earlier)
        first_prob = power_devig(dict(zip(SIDES, first.prices)), SIDES)[favorite_index]
        last_prob = power_devig(dict(zip(SIDES, last.prices)), SIDES)[favorite_index]
        drift = float(last_prob - first_prob)
        if change is None or drift < change:
            change = drift
            evidence = {
                'bookmaker': bookmaker,
                'provider_host': host,
                'provider_match_id': event,
                'first_quoted_at': first.quoted_at.astimezone(BEIJING).isoformat(),
                'first_query_time': first.query_time.astimezone(BEIJING).isoformat(),
                'first_source_sha256': first.source_sha256,
                'last_quoted_at': last.quoted_at.astimezone(BEIJING).isoformat(),
                'last_query_time': last.query_time.astimezone(BEIJING).isoformat(),
                'last_source_sha256': last.source_sha256,
                'cutoff_at': cutoff.astimezone(BEIJING).isoformat(),
            }
    return change, evidence
