"""Read-only per-event extra market collector for The Odds API (opt-in only).

Supports bounded single-event requests to ``/v4/sports/{sport}/events/{eventId}/odds``
for orthogonal score-related markets such as ``btts`` and ``alternate_totals``.
Defaults to an eco ``bookmakers`` whitelist (<=10 bookmakers = 1-region billing).
"""
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
from urllib.parse import parse_qsl, urlencode, urlsplit
from urllib.request import Request, build_opener

try:
    from runtime.automation.collection_status import classify_failure
    from runtime.data_sources.clients import NoRedirect
    from runtime.quote_contract import public_url as validate_public_url
    from runtime.research.candidate_market_contract import native_odds_request
except ModuleNotFoundError:
    from automation.collection_status import classify_failure
    from data_sources.clients import NoRedirect
    from quote_contract import public_url as validate_public_url
    from research.candidate_market_contract import native_odds_request


ECO_EXTRA_BOOKMAKERS = (
    'pinnacle',
    'betfair_ex_uk',
    'betfair_ex_eu',
    'betfair_sb_uk',
    'matchbook',
    'williamhill',
    'betway',
    'paddypower',
    'skybet',
    'coral',
)
MAX_ECO_BOOKMAKERS = 10
SUPPORTED_EXTRA_MARKETS = frozenset({
    'btts',
    'alternate_totals',
    'team_totals',
    'alternate_team_totals',
    'spreads',
    'alternate_spreads',
})
VALID_REGIONS = frozenset({'eu', 'uk', 'us', 'us2', 'au'})
SERVICE_STOP_HTTP_STATUSES = frozenset({401, 403, 429})
EVENT_ODDS_TEMPLATE = 'https://api.the-odds-api.com/v4/sports/{sport_key}/events/{event_id}/odds'
_EVENT_ID_RE = re.compile(r'[A-Za-z0-9_-]+')
_KEY_RE = re.compile(r'[a-z0-9_]+')
_SPORT_KEY_RE = re.compile(r'soccer_[a-z0-9_]+')
_CREDENTIAL_FIELDS = frozenset({
    'api_key', 'apikey', 'api-key', 'token', 'access_token',
    'password', 'authorization', 'secret', 'x-auth-token',
    'x-apisports-key', 'x-rapidapi-key', 'x-therundown-key',
})


def _split_csv_or_iterable(value, *, label):
    if isinstance(value, str):
        items = [part.strip().casefold() for part in value.split(',')]
    elif isinstance(value, (list, tuple, set, frozenset)):
        items = []
        for entry in value:
            if not isinstance(entry, str):
                raise ValueError(f'{label} entries must be strings')
            items.append(entry.strip().casefold())
    else:
        raise ValueError(f'{label} must be a string or iterable of strings')
    deduped = []
    seen = set()
    for item in items:
        if not item:
            continue
        if item not in seen:
            seen.add(item)
            deduped.append(item)
    return tuple(deduped)


def normalize_extra_markets(markets):
    """Validate and deduplicate requested per-event extra markets."""
    if markets is None:
        return ()
    parsed = _split_csv_or_iterable(markets, label='extra_markets')
    if not parsed:
        raise ValueError('extra_markets must not be empty when enabled')
    unsupported = [m for m in parsed if m not in SUPPORTED_EXTRA_MARKETS]
    if unsupported:
        raise ValueError(f'unsupported extra_markets: {unsupported}')
    return parsed


def normalize_extra_bookmakers(bookmakers):
    """Validate an eco bookmakers whitelist (strictly 1..MAX_ECO_BOOKMAKERS)."""
    if bookmakers is None:
        return None
    parsed = _split_csv_or_iterable(bookmakers, label='extra_bookmakers')
    if not parsed:
        raise ValueError('extra_bookmakers must not be empty')
    if len(parsed) > MAX_ECO_BOOKMAKERS:
        raise ValueError(f'eco extra_bookmakers supports at most {MAX_ECO_BOOKMAKERS} bookmakers (got {len(parsed)})')
    invalid = [b for b in parsed if not _KEY_RE.fullmatch(b)]
    if invalid:
        raise ValueError(f'invalid extra_bookmakers keys: {invalid}')
    return parsed


def normalize_extra_regions(regions):
    """Validate optional explicit Odds API region list."""
    if regions is None:
        return None
    parsed = _split_csv_or_iterable(regions, label='extra_regions')
    if not parsed:
        raise ValueError('extra_regions must not be empty')
    invalid = [r for r in parsed if r not in VALID_REGIONS]
    if invalid:
        raise ValueError(f'invalid extra_regions: {invalid}')
    return parsed


def build_extra_query(markets, *, bookmakers=None, regions=None):
    """Build deterministic public query params (default eco <=10 bookmakers, no apiKey)."""
    resolved_markets = normalize_extra_markets(markets)
    if not resolved_markets:
        raise ValueError('at least one extra market is required')
    resolved_regions = normalize_extra_regions(regions)
    resolved_books = normalize_extra_bookmakers(bookmakers)
    if resolved_books is None and resolved_regions is None:
        resolved_books = ECO_EXTRA_BOOKMAKERS
    params = {}
    if resolved_regions is not None:
        params['regions'] = ','.join(resolved_regions)
    if resolved_books is not None:
        params['bookmakers'] = ','.join(resolved_books)
    params['markets'] = ','.join(resolved_markets)
    params['oddsFormat'] = 'decimal'
    return params, resolved_markets, resolved_books, resolved_regions


def build_extra_event_url(sport_key, event_id, markets, *, bookmakers=None, regions=None):
    """Construct and validate the public (credential-free) single-event odds URL."""
    if not isinstance(sport_key, str) or not _SPORT_KEY_RE.fullmatch(sport_key):
        raise ValueError('invalid soccer sport_key')
    if not isinstance(event_id, str) or not _EVENT_ID_RE.fullmatch(event_id):
        raise ValueError('invalid provider event_id')
    params, resolved_markets, resolved_books, resolved_regions = build_extra_query(
        markets, bookmakers=bookmakers, regions=regions,
    )
    base = EVENT_ODDS_TEMPLATE.format(sport_key=sport_key, event_id=event_id)
    public = f"{base}?{urlencode(params)}"
    validate_public_url(public)
    native_odds_request(public)
    return public, resolved_markets, resolved_books, resolved_regions


def _validate_response_credentials(value, secrets):
    if isinstance(value, dict):
        for name, item in value.items():
            if isinstance(name, str) and name.lower() in _CREDENTIAL_FIELDS:
                raise ValueError('credential fields prohibited')
            _validate_response_credentials(name, secrets)
            _validate_response_credentials(item, secrets)
    elif isinstance(value, list):
        for item in value:
            _validate_response_credentials(item, secrets)
    elif isinstance(value, str) and any(secret and secret in value for secret in secrets):
        raise ValueError('credential echoed by provider')


def _parse_int_header(headers, name):
    if headers is None:
        return None
    raw = None
    if hasattr(headers, 'get'):
        raw = headers.get(name)
        if raw is None:
            for k, v in (headers.items() if hasattr(headers, 'items') else ()):
                if isinstance(k, str) and k.casefold() == name.casefold():
                    raw = v
                    break
    if raw is None:
        return None
    try:
        value = int(str(raw).strip())
        return value if value >= 0 else None
    except (TypeError, ValueError):
        return None


def fetch_extra_event_odds(sport_key, event_id, path, *, api_key, markets,
                           match_id=None, bookmakers=None, regions=None):
    """Fetch and atomically persist one single-event extra-market odds JSON with receipt."""
    if not isinstance(api_key, str) or not api_key.strip():
        raise ValueError('api_key required')
    public, resolved_markets, resolved_books, resolved_regions = build_extra_event_url(
        sport_key, event_id, markets, bookmakers=bookmakers, regions=regions,
    )
    request_url = f"{public}&{urlencode({'apiKey': api_key})}"
    parsed_pub, parsed_req = urlsplit(public), urlsplit(request_url)
    if parsed_req._replace(query='') != parsed_pub._replace(query=''):
        raise ValueError('unapproved extra event endpoint')
    req_query = parse_qsl(parsed_req.query, keep_blank_values=True)
    pub_query = parse_qsl(parsed_pub.query, keep_blank_values=True)
    if [item for item in req_query if item[0] != 'apiKey'] != pub_query:
        raise ValueError('unexpected extra event query parameters')

    requested = datetime.now(timezone.utc).isoformat()
    with build_opener(NoRedirect()).open(Request(request_url, headers={'Accept': 'application/json'}), timeout=15) as resp:
        http_status = getattr(resp, 'status', None)
        if http_status is None and hasattr(resp, 'getcode'):
            http_status = resp.getcode()
        http_status = int(http_status if http_status is not None else 200)
        headers = getattr(resp, 'headers', None)
        x_last = _parse_int_header(headers, 'x-requests-last')
        x_used = _parse_int_header(headers, 'x-requests-used')
        x_remaining = _parse_int_header(headers, 'x-requests-remaining')
        body = resp.read(20_000_001)
    if len(body) > 20_000_000:
        raise ValueError('response too large')
    if http_status != 200:
        raise ValueError(f'unexpected HTTP status {http_status}')
    data = json.loads(body)
    _validate_response_credentials(data, [api_key])
    if api_key.encode('utf-8') in body:
        raise ValueError('credential echoed by provider')
    if not isinstance(data, dict) or data.get('id') != event_id or data.get('sport_key') != sport_key:
        raise ValueError('unexpected single-event extra market payload shape or binding')
    captured = datetime.now(timezone.utc).isoformat()
    target_path = Path(path)
    with target_path.open('xb') as handle:
        handle.write(body)
    receipt = {
        'file': target_path.name,
        'sha256': hashlib.sha256(body).hexdigest(),
        'url': public,
        'provider_match_id': event_id,
        'sport_key': sport_key,
        'markets': list(resolved_markets),
        'bookmakers': list(resolved_books) if resolved_books is not None else None,
        'regions': list(resolved_regions) if resolved_regions is not None else None,
        'requested_at': requested,
        'captured_at': captured,
        'http_status': http_status,
        'status': 'OK',
        'x_requests_last': x_last,
        'x_requests_used': x_used,
        'x_requests_remaining': x_remaining,
    }
    if isinstance(match_id, str) and match_id.strip():
        receipt['match_id'] = match_id.strip()
    return receipt


def collect_extra_markets(out, *, sport_key, identity_mappings, api_key, markets,
                          bookmakers=None, regions=None, fetcher=None):
    """Collect per-event extra markets for matched scheduled events with 401/403/429 stop."""
    _, resolved_markets, resolved_books, resolved_regions = build_extra_query(
        markets, bookmakers=bookmakers, regions=regions,
    )
    out = Path(out)
    fetch_fn = fetcher or fetch_extra_event_odds

    targets = []
    seen_event_ids = set()
    for mapping in identity_mappings or ():
        if not isinstance(mapping, dict):
            continue
        event_id = mapping.get('provider_match_id')
        match_id = mapping.get('match_id')
        if (not isinstance(event_id, str) or not _EVENT_ID_RE.fullmatch(event_id)
                or event_id in seen_event_ids):
            continue
        seen_event_ids.add(event_id)
        targets.append((match_id if isinstance(match_id, str) else None, event_id))

    receipts = []
    failures = []
    attempted = 0
    collected_count = 0
    stopped_reason = None
    skipped_after_stop = 0
    total_last = 0
    observed_last = False
    last_remaining = None

    for idx, (match_id, event_id) in enumerate(targets):
        attempted += 1
        target_file = out / f'extra-{event_id}.json'
        public_event_url, _, _, _ = build_extra_event_url(
            sport_key, event_id, resolved_markets, bookmakers=resolved_books, regions=resolved_regions,
        )
        attempted_at = datetime.now(timezone.utc).isoformat()
        try:
            receipt = fetch_fn(
                sport_key,
                event_id,
                target_file,
                api_key=api_key,
                markets=resolved_markets,
                match_id=match_id,
                bookmakers=resolved_books,
                regions=resolved_regions,
            )
            receipts.append(receipt)
            collected_count += 1
            if isinstance(receipt.get('x_requests_last'), int):
                total_last += receipt['x_requests_last']
                observed_last = True
            if isinstance(receipt.get('x_requests_remaining'), int):
                last_remaining = receipt['x_requests_remaining']
        except Exception as exc:
            failure = classify_failure(exc)
            http_status = failure.get('http_status')
            failed_receipt = {
                'status': 'FAILED',
                'url': public_event_url,
                'provider_match_id': event_id,
                'sport_key': sport_key,
                'markets': list(resolved_markets),
                'bookmakers': list(resolved_books) if resolved_books is not None else None,
                'regions': list(resolved_regions) if resolved_regions is not None else None,
                'requested_at': attempted_at,
                'http_status': http_status,
                'failure': failure,
            }
            if isinstance(match_id, str) and match_id.strip():
                failed_receipt['match_id'] = match_id.strip()
            receipts.append(failed_receipt)
            entry = {
                'match_id': match_id,
                'provider_match_id': event_id,
                'failure': failure,
            }
            failures.append(entry)
            if http_status in SERVICE_STOP_HTTP_STATUSES:
                stopped_reason = f'ODDS_API_HTTP_{http_status}'
                skipped_after_stop = len(targets) - (idx + 1)
                break

    if stopped_reason:
        status = 'STOPPED_UPSTREAM_LIMIT'
    elif not targets:
        status = 'NO_MATCHED_EVENTS'
    elif collected_count and not failures:
        status = 'COLLECTED'
    elif collected_count:
        status = 'PARTIAL'
    else:
        status = 'COLLECTION_FAILED'

    summary = {
        'status': status,
        'markets': list(resolved_markets),
        'bookmakers': list(resolved_books) if resolved_books is not None else None,
        'regions': list(resolved_regions) if resolved_regions is not None else None,
        'attempted_events': attempted,
        'collected_events': collected_count,
        'failed_events': len(failures),
        'skipped_after_service_stop': skipped_after_stop,
        'stopped_reason': stopped_reason,
        'total_requests_last': total_last if observed_last else None,
        'last_requests_remaining': last_remaining,
        'failures': failures,
    }
    return receipts, summary
