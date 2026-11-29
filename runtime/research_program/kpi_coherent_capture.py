"""Same-event, same-capture market inputs for the independent Big Five KPI trial."""

from collections import defaultdict
from copy import deepcopy
from datetime import timedelta
from urllib.parse import urlsplit

from v2_test.data_contract import aware, digest
from . import market_baseline as baseline
from .future_validation import quote_audit


def _abstain(reason):
    return {'status': 'ABSTAIN', 'reasons': [reason]}


def _raw_rows(fixture, root, quote):
    """Reparse a signed InferSports event or batch response using the existing normalizer."""
    from automation.infer_market_snapshot import BASE, read_evidence
    from .club_market_capture import fresh_rows

    receipt = fixture['market_evidence']['odds']
    if (receipt['url'] != quote['source_url'] or receipt['sha256'] != quote['source_sha256']
            or aware(receipt['captured_at']) != aware(quote['query_time'])):
        raise ValueError('receipt does not identify the locked capture')
    event = quote['provider_match_id']
    batch_url = BASE + '/v1/odds/batch'
    endpoint = urlsplit(receipt['url'])
    expected = (batch_url if endpoint.path == '/v1/odds/batch'
                else BASE + '/v1/events/' + event + '/odds')
    raw = read_evidence(root, receipt, cutoff=fixture['cutoff_at'], expected=expected)
    if expected == batch_url:
        entry, = [entry for entry in raw['data'] if entry.get('event_id') == event]
        raw = entry['odds']
    if raw['event_id'] != event:
        raise ValueError('wrong event in captured response')
    return fresh_rows(raw, receipt, fixture['match_id'], aware(fixture['cutoff_at']))


def coherent_inputs(fixture, *, evidence_root=None):
    """Return B0's locked quote plus coherent same-line prices, or explicit abstention.

    Normalized snapshots must carry explicit 90-minute scope. Every admitted book
    has both markets in the primary book's provider event and single raw capture.
    Each quote has its own provider clock. With evidence_root, the existing
    market_evidence.odds receipt is verified and prices must match its raw body.
    The caller issuing a prospective freeze must also check the actual wall clock,
    fixture status and independently bound teams. This function permits replay.
    """
    if not isinstance(fixture, dict) or fixture.get('score_basis') != 'regulation_90':
        return _abstain('EXPLICIT_REGULATION_90_REQUIRED')
    if any(key in fixture for key in ('home_goals', 'away_goals', 'actual', 'result')):
        return _abstain('UNLABELED_FIXTURE_REQUIRED')
    try:
        cutoff, kickoff = (aware(fixture[k]) for k in ('cutoff_at', 'kickoff_at'))
        if cutoff >= kickoff:
            return _abstain('CUTOFF_AT_OR_AFTER_KICKOFF')
        audit = quote_audit(fixture)
        if not audit['eligible']:
            return {'status': 'ABSTAIN', 'reasons': audit['reasons']}
        quote = audit['quote']
        event = quote['provider_match_id']
        if not isinstance(event, str) or not event.strip():
            return _abstain('PRIMARY_PROVIDER_EVENT_REQUIRED')
        primary = baseline._book(quote['bookmaker'])
        capture = aware(quote['query_time'])
        snapshots = fixture['market_snapshots']
        if not isinstance(snapshots, list):
            return _abstain('MARKET_SNAPSHOT_LIST_REQUIRED')
        # First require B0's own primary pairing; stricter scope and provenance
        # constraints below may disqualify an otherwise available legacy B0.
        _, reason = baseline._paired_capture(fixture, quote)
        if reason:
            return _abstain(reason)
    except (KeyError, TypeError, ValueError, AttributeError):
        return _abstain('INVALID_PRIMARY_IDENTITY_OR_CLOCK')

    names = {'1x2': {'home', 'draw', 'away'}, 'totals': {'over', 'under'}}
    grouped = defaultdict(lambda: defaultdict(dict))
    books = set()
    for row in snapshots:
        if not isinstance(row, dict) or row.get('market') not in ('1x2', 'totals'):
            continue
        book = baseline._book(row.get('bookmaker'))
        if not book:
            continue
        books.add(book)
        market = row['market']
        if (row.get('match_id') != fixture['match_id'] or row.get('provider_match_id') != event
                or row.get('period') != 'regulation_90' or row.get('source_sha256') != quote['source_sha256']
                or row.get('source_url') != quote['source_url']
                or row.get('line') != (quote['line'] if market == 'totals' else None)
                or not baseline._valid_prices(row.get('decimal_odds'), names[market])):
            continue
        try:
            quoted = aware(row['quoted_at'])
            if (aware(row['query_time']) != capture or quoted > capture
                    or not timedelta(0) <= cutoff - quoted <= baseline.MAXIMUM_QUOTE_AGE):
                continue
        except (KeyError, TypeError, ValueError, AttributeError):
            continue
        # Only market evidence fields enter the pairing (and any later freeze).
        normalized = {key: deepcopy(row[key]) for key in (
            'match_id', 'provider_match_id', 'market', 'period', 'decimal_odds',
            'quoted_at', 'query_time', 'source_url', 'source_sha256')}
        normalized.update(bookmaker=book, line=row.get('line'))
        grouped[book][market][digest(normalized)] = normalized

    if evidence_root is not None:
        try:
            raw = _raw_rows(fixture, evidence_root, quote)
        except (KeyError, TypeError, ValueError, OSError, AttributeError):
            return _abstain('INVALID_RAW_CAPTURE_EVIDENCE')
        checked = {digest(row) for row in raw}
    provenance, exclusions = {}, {}
    for book in sorted(books):
        both = grouped[book]
        if any(len(both[market]) != 1 for market in names):
            exclusions[book] = 'MISSING_OR_CONFLICTING_SAME_CAPTURE_MARKET'
            continue
        if evidence_root is not None and any(not checked.issuperset(both[market]) for market in names):
            exclusions[book] = 'PRICES_OR_TIMES_DO_NOT_MATCH_RAW_CAPTURE'
            continue
        provenance[book] = {market: next(iter(both[market].values())) for market in names}
    if primary not in provenance:
        return dict(_abstain(exclusions.get(primary, 'PRIMARY_PAIR_MISSING')), excluded_books=exclusions)
    h2h = {b: v['1x2']['decimal_odds'] for b, v in provenance.items()}
    totals = {b: v['totals']['decimal_odds'] for b, v in provenance.items()}
    model_row = {
        'match_id': fixture['match_id'], 'cohort': fixture.get('cohort'), 'line': quote['line'],
        'bookmaker': primary, 'wdl_prices': h2h[primary], 'total_prices': totals[primary],
        'books_wdl': h2h, 'books_total': totals,
    }
    return {
        'status': 'AVAILABLE', 'match_id': fixture['match_id'], 'primary_book': primary,
        'line': quote['line'], 'h2h_by_book': h2h, 'total_by_book': totals, 'model_row': model_row,
        'book_provenance': provenance, 'excluded_books': exclusions,
        'raw_capture_verified': evidence_root is not None,
    }
