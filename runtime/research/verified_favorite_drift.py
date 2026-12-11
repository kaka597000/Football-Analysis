"""Compare authenticated 1X2 history against the effective pre-match quote."""
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
import stat

try:
    from runtime.quote_contract import (
        API_FOOTBALL_HOST, CAPTURE_CLOCK_FIELDS, _api_football_quote_rows, _infer_quote_rows,
        _odds_api_quote_rows, _retained_quote_response, aware, canonical_bookmaker, has_proxy_time_metadata,
        normalize_host, quote_time_authenticity, retained_capture_time,
    )
    from runtime.sharp_consensus_kernel import (
        MAXIMUM_QUOTE_AGE, SIDES, collect_valid_market_snapshots, power_devig, resolve_valid_1x2_book_quotes,
    )
except ModuleNotFoundError:
    from quote_contract import (
        API_FOOTBALL_HOST, CAPTURE_CLOCK_FIELDS, _api_football_quote_rows, _infer_quote_rows,
        _odds_api_quote_rows, _retained_quote_response, aware, canonical_bookmaker, has_proxy_time_metadata,
        normalize_host, quote_time_authenticity, retained_capture_time,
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
    # Reuse the core shape, scope, URL, and clock checks. Bind the original raw
    # identity evidence later, at each endpoint's own availability cutoff.
    projected = [dict(row, source_evidence=None, evidence=None) for row in rows]
    originals = {id(candidate): row for candidate, row in zip(projected, rows)}
    fixture = dict(fixture, quote_source_evidence={})
    try:
        eligible = collect_valid_market_snapshots(dict(fixture, market_snapshots=projected), max_age=LOOKBACK)
    except (AttributeError, KeyError, OverflowError, TypeError, ValueError):
        eligible = {}
        for row in projected:
            try:
                validated = collect_valid_market_snapshots(dict(fixture, market_snapshots=[row]), max_age=LOOKBACK)
            except (AttributeError, KeyError, OverflowError, TypeError, ValueError):
                continue
            for book, markets in validated.items():
                eligible.setdefault(book, {'1x2': []})['1x2'].extend(markets['1x2'])
    return {book: {'1x2': [originals[id(row)] for row in markets['1x2']]}
            for book, markets in eligible.items()}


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
    host = normalize_host(row['source_url'])
    if host == 'api.infersports.dev':
        provider_rows = _infer_quote_rows
    elif host == API_FOOTBALL_HOST:
        provider_rows = _api_football_quote_rows
    elif host == 'api.the-odds-api.com':
        provider_rows = _odds_api_quote_rows
    else:
        return False
    bookmaker = _bookmaker(row['bookmaker'])
    versions = {
        (aware(stamp), tuple(prices[side] for side in SIDES))
        for raw, book, market, line, prices, stamp in provider_rows(response, row['provider_match_id'])
        if market == '1x2' and line is None and isinstance(book, str) and _bookmaker(book) == bookmaker
        and not has_proxy_time_metadata(raw)
    }
    return versions == {(capture.quoted_at, capture.prices)}


def _bound_clock(receipt, sha, url, cutoff, *, expected=None):
    if (not isinstance(receipt, dict) or receipt.get('sha256') != sha or receipt.get('url') != url
            or has_proxy_time_metadata(receipt)):
        raise ValueError('capture receipt does not identify the retained response')
    return retained_capture_time(receipt, cutoff=cutoff, expected=expected)


def _has_capture_clock(proof):
    return isinstance(proof, dict) and any(key in proof for key in (*CAPTURE_CLOCK_FIELDS, 'capture_receipt'))


def _cached_capture_time(proof, sha, url):
    # A byte-addressed cache may carry a receipt for a different fetch. First check
    # its own chronology before deciding whether it can attest this observation.
    if _has_capture_clock(proof):
        return _bound_clock({'sha256': sha, **proof}, sha, url, datetime.max.replace(tzinfo=timezone.utc))
    return None


def _verify_clock_donor_bytes(donor, sha):
    if not _has_capture_clock(donor):
        return
    # A receipt can attest a separate retained response. If it supplies its own
    # bytes, each declared representation must match the same source checksum.
    for response in (donor, donor.get('capture_receipt')):
        if isinstance(response, dict):
            for field in ('payload', 'file'):
                if field in response:
                    _retained_quote_response({field: response[field]}, sha)


def _entry_bytes(entry):
    if not isinstance(entry, dict):
        return None
    payload = entry.get('payload')
    file_path = entry.get('file')
    payload_bytes = None
    if 'payload' in entry:
        if not isinstance(payload, str):
            return None
        payload_bytes = payload.encode('utf-8')
    file_bytes = None
    if 'file' in entry:
        if not isinstance(file_path, str):
            return None
        try:
            path = Path(file_path)
            if not stat.S_ISREG(path.stat().st_mode):
                return None
            file_bytes = path.read_bytes()
        except (OSError, ValueError):
            return None
    if payload_bytes is not None and file_bytes is not None and payload_bytes != file_bytes:
        return None
    return payload_bytes if payload_bytes is not None else file_bytes


def _merge_retained_evidence(fixture, *, include_history=False):
    quote_retained = fixture.get('quote_source_evidence')
    quote_retained = quote_retained if isinstance(quote_retained, dict) else {}
    if not include_history:
        return quote_retained, frozenset()
    source = fixture.get('source_evidence')
    history_retained = source.get('alert_history_evidence') if isinstance(source, dict) else None
    if not isinstance(history_retained, dict) or not history_retained:
        return quote_retained, frozenset()

    merged = dict(quote_retained)
    conflicted = set()
    for sha, hist_entry in history_retained.items():
        if sha not in quote_retained:
            merged[sha] = hist_entry
            continue
        quote_entry = quote_retained[sha]
        if (not isinstance(quote_entry, dict) or not isinstance(hist_entry, dict)
                or quote_entry.get('sha256', sha) != sha or hist_entry.get('sha256', sha) != sha):
            conflicted.add(sha)
            merged.pop(sha, None)
            continue
        q_url, h_url = quote_entry.get('url'), hist_entry.get('url')
        if (('url' in quote_entry and not isinstance(q_url, str))
                or ('url' in hist_entry and not isinstance(h_url, str))
                or ('url' in quote_entry and 'url' in hist_entry and q_url != h_url)):
            conflicted.add(sha)
            merged.pop(sha, None)
            continue
        q_bytes, h_bytes = _entry_bytes(quote_entry), _entry_bytes(hist_entry)
        if q_bytes is None or h_bytes is None or q_bytes != h_bytes:
            conflicted.add(sha)
            merged.pop(sha, None)
            continue
        try:
            if _has_capture_clock(hist_entry):
                check_url = h_url if 'url' in hist_entry else q_url
                if isinstance(check_url, str):
                    _cached_capture_time(hist_entry, sha, check_url)
                _verify_clock_donor_bytes(hist_entry, sha)
        except (TypeError, ValueError):
            conflicted.add(sha)
            merged.pop(sha, None)
            continue
        if _has_capture_clock(quote_entry):
            merged[sha] = dict(quote_entry, url=h_url) if ('url' not in quote_entry and 'url' in hist_entry) else quote_entry
        else:
            merged[sha] = dict(hist_entry, url=q_url) if ('url' not in hist_entry and 'url' in quote_entry) else hist_entry
    return merged, frozenset(conflicted)


def _timed_quote_proof(row, retained, capture, cutoff, *, conflicted=frozenset()):
    sha, url = capture.source_sha256, row['source_url']
    if sha in conflicted:
        raise ValueError('conflicting retained quote response')
    attached = [row[key] for key in ('source_evidence', 'evidence') if row.get(key) is not None]
    cached = retained.get(sha)
    proof = attached[0] if attached else cached
    if not isinstance(proof, dict):
        raise ValueError('missing retained quote response')
    retained_capture_time(row, cutoff=cutoff, expected=capture.query_time)
    receipt = row.get('capture_receipt')
    if receipt is not None:
        _bound_clock(receipt, sha, url, cutoff, expected=capture.query_time)
    for original in attached:
        if not isinstance(original, dict) or original.get('sha256', sha) != sha or original.get('url', url) != url:
            raise ValueError('inline evidence disagrees with the quote source')
        if _has_capture_clock(original):
            _bound_clock({'sha256': sha, **original}, sha, url, cutoff, expected=capture.query_time)
            receipt = original

    # The cache is indexed by response bytes. A valid later fetch of identical bytes is
    # separate evidence, while a contradiction within this capture must still veto it.
    cached_at = _cached_capture_time(cached, sha, url)
    if cached_at is not None:
        if cached_at == capture.query_time:
            receipt = receipt or cached
        elif receipt is None:
            raise ValueError('cached response was fetched at a different time')
    if receipt is None or proof.get('sha256', sha) != sha or proof.get('url', url) != url:
        raise ValueError('quote response lacks a matching independent capture receipt')
    for donor in (*attached, cached, row.get('capture_receipt')):
        _verify_clock_donor_bytes(donor, sha)
    if receipt is proof:
        return proof
    # Use this fetch's clocks with the retained bytes. Preserve other response metadata
    # for the normal source/proxy checks and never infer a receipt from normalized odds.
    scoped = {key: value for key, value in proof.items() if key not in (*CAPTURE_CLOCK_FIELDS, 'capture_receipt')}
    return {**scoped, **{key: receipt[key] for key in ('url', 'sha256', *CAPTURE_CLOCK_FIELDS, 'capture_receipt')
                         if key in receipt}}


def _timed_identity_context(fixture, row, retained, cutoff, *, conflicted=frozenset()):
    # The byte cache may contain the same scoreboard or provider response from multiple
    # captures. A bound per-capture receipt identifies the clock for this particular row.
    scoped = dict(fixture)
    item = dict(row)
    usable = {}
    for sha, entry in retained.items():
        try:
            retained_capture_time(entry, cutoff=cutoff)
        except (TypeError, ValueError):
            continue
        usable[sha] = entry
    scoped['quote_source_evidence'] = usable
    for key, receipt_key in (('identity_evidence', 'identity_receipt'),
                             ('provider_event_evidence', 'provider_event_receipt'),
                             ('event_evidence', None)):
        if key in scoped:
            try:
                retained_capture_time(scoped[key], cutoff=cutoff)
            except (TypeError, ValueError):
                del scoped[key]
        if receipt_key is not None and receipt_key in row:
            receipt = row[receipt_key]
            sha = receipt['sha256']
            if sha in conflicted:
                raise ValueError('conflicting retained auxiliary response')
            raw = row[key] if key in row else retained[sha]
            if not isinstance(raw, dict):
                raise ValueError('missing retained auxiliary response')
            url = raw['url'] if key in row else receipt['url']
            stamp = _bound_clock(receipt, sha, url, cutoff)
            _verify_clock_donor_bytes(receipt, sha)
            if raw.get('sha256', sha) != sha or raw.get('url', url) != url:
                raise ValueError('auxiliary capture receipt checksum differs from retained source')
            if key in row:
                retained_capture_time(raw, cutoff=cutoff, expected=stamp)
            else:
                _cached_capture_time(raw, sha, url)
            # Verify the retained response independently, before either source can mask the other's bytes.
            if _has_capture_clock(raw):
                _verify_clock_donor_bytes(raw, sha)
            else:
                _retained_quote_response(raw, sha)
            raw_key = 'payload' if 'payload' in raw else 'file'
            item[key] = {**receipt, raw_key: raw[raw_key]}
            usable[sha] = item[key]
        elif key in row:
            retained_capture_time(row[key], cutoff=cutoff)
            _retained_quote_response(row[key], row[key]['sha256'])
    return scoped, item


def _verified_availability(fixture, row, capture, cutoff, *, include_history_evidence=False):
    try:
        # Retained channel history may carry the original snapshot's availability clock.
        available_at = capture.query_time
        origin_cutoff = cutoff
        if any(key in row for key in ('origin_cutoff_at', 'origin_created_at', 'origin_market_max_age_seconds',
                                      'origin_snapshot_sha256', 'origin_channel_created_at')):
            origin_cutoff = aware(row['origin_cutoff_at'])
            created = aware(row['origin_created_at'])
            available_at = aware(row.get('origin_channel_created_at', row['origin_created_at']))
            age = row.get('origin_market_max_age_seconds', MAXIMUM_QUOTE_AGE.total_seconds())
            if 'origin_snapshot_sha256' in row:
                sha = row['origin_snapshot_sha256']
                if not isinstance(sha, str) or len(sha) != 64 or any(c not in '0123456789abcdef' for c in sha):
                    return None
            if (not capture.query_time <= origin_cutoff <= created <= available_at <= cutoff
                    or type(age) not in (int, float) or not 0 <= age <= MAXIMUM_QUOTE_AGE.total_seconds()
                    or origin_cutoff - capture.quoted_at > timedelta(seconds=age)):
                return None
        fixture = dict(fixture, cutoff_at=origin_cutoff.isoformat())
        retained, conflicted = _merge_retained_evidence(fixture, include_history=include_history_evidence)
        proof = _timed_quote_proof(row, retained, capture, origin_cutoff, conflicted=conflicted)
        context, item = _timed_identity_context(fixture, row, retained, origin_cutoff, conflicted=conflicted)
        item['source_evidence'] = proof
        if (quote_time_authenticity(context, item, require_quote_evidence=True)['authentic']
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
    anchors_by_series = {}
    anchor_hosts = defaultdict(set)
    for (bookmaker, host, event), candidates in sorted(series.items()):
        if len(quote_times[bookmaker, event]) < 2:
            continue
        anchors = set()
        for row, capture, is_anchor in candidates:
            if is_anchor and _verified_availability(quote_context, row, capture, cutoff) is not None:
                anchors.add(capture)
                anchor_hosts[bookmaker, event, capture].add(host)
        if anchors:
            anchors_by_series[bookmaker, host, event] = anchors

    favorite_index = SIDES.index(favorite_side)
    change, evidence = None, None
    for (bookmaker, host, event), anchors in anchors_by_series.items():
        anchors = [capture for capture in anchors if len(anchor_hosts[bookmaker, event, capture]) == 1]
        if not anchors:
            continue
        last = max(anchors)
        # A later archive or identity capture cannot qualify (or invalidate) an earlier
        # comparison. Check all evidence that was knowable at the selected endpoint.
        comparable = {last}
        for row, capture, _ in series[bookmaker, host, event]:
            if (capture not in comparable and capture.query_time <= last.query_time
                    and _verified_availability(quote_context, row, capture, last.query_time,
                                               include_history_evidence=id(row) not in live_ids) is not None):
                comparable.add(capture)
        if not _history_is_consistent(comparable):
            continue
        earlier = [capture for capture in comparable
                   if capture.quoted_at < last.quoted_at and capture.query_time < last.query_time]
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
