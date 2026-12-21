"""Opt-in OddsPapi v4 (api.oddspapi.io/v4) low-vig Correct Score collector.

Strictly read-only and on-demand (adapted to the 250 req/month free tier):
- Reads API key ONLY from the ``ODDSPAPI_API_KEY`` environment variable.
- Never persists, logs, or embeds plaintext API keys; strips ``apiKey`` from all URLs.
- Uses ``NoRedirect`` and ``public_url`` validation with host strictly restricted to
  ``api.oddspapi.io``.
- Requests ``Accept-Encoding: gzip`` and safely decompresses gzipped responses.
- Immediately halts remaining requests on HTTP 401/403/429 and records an auditable
  ``status='FAILED'`` receipt.
- Queries ``/v4/fixtures`` ONLY by ``tournamentId`` + narrow UTC time window, and
  queries ``/v4/odds`` ONLY for explicitly targeted / matched fixtures, persisting
  Market ``10336`` (Correct Score Full Time) plus essential event metadata to
  ``oddspapi-cs-<fixture_id>.json`` alongside ``source-metadata.json``.
- Never alters WCPP-SHARP-KERNEL-1 primary predictions.
"""
import argparse
from collections import Counter
from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import ssl
import stat
import time
import unicodedata
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from urllib.request import Request, build_opener
import zlib

try:
    from runtime.automation.api_football_market_snapshot import eligible_targets as espn_eligible_targets
    from runtime.automation.collection_status import classify_failure
    from runtime.data_sources.clients import NoRedirect
    from runtime.quote_contract import (
        KICKOFF_TIME_TOLERANCE,
        SENSITIVE,
        aware,
        cross_competition_alias_sides_conflict,
        is_club_competition,
        normalize_host,
        public_url as validate_public_url,
        resolve_reviewed_team_alias,
        safe_content,
    )
except ModuleNotFoundError:
    from automation.api_football_market_snapshot import eligible_targets as espn_eligible_targets
    from automation.collection_status import classify_failure
    from data_sources.clients import NoRedirect
    from quote_contract import (
        KICKOFF_TIME_TOLERANCE,
        SENSITIVE,
        aware,
        cross_competition_alias_sides_conflict,
        is_club_competition,
        normalize_host,
        public_url as validate_public_url,
        resolve_reviewed_team_alias,
        safe_content,
    )


ODDSPAPI_HOST = 'api.oddspapi.io'
ODDSPAPI_BASE_URL = f'https://{ODDSPAPI_HOST}/v4'
ODDSPAPI_API_KEY_ENV = 'ODDSPAPI_API_KEY'
ODDSPAPI_SOCCER_SPORT_ID = 10
CORRECT_SCORE_MARKET_ID = '10336'
DEFAULT_BOOKMAKERS = ('betfair-ex', 'pinnacle')
SERVICE_STOP_HTTP_STATUSES = frozenset({401, 403, 429})
MAX_RESPONSE_BYTES = 20_000_000
MAX_DECOMPRESSED_BYTES = 20_000_000
DEFAULT_REQUEST_INTERVAL_SECONDS = 1.0
DEFAULT_WINDOW_PADDING_HOURS = 2
ESPN_TEMPLATE = 'https://site.api.espn.com/apis/site/v2/sports/soccer/{competition}/scoreboard'

# Live-verified soccer tournament IDs on OddsPapi v4 (/v4/tournaments?sportId=10).
COMPETITION_TO_ODDSPAPI_TOURNAMENT_ID = {
    'eng.1': 17,             # Premier League
    'esp.1': 8,              # LaLiga
    'ita.1': 23,             # Serie A
    'ger.1': 35,             # Bundesliga
    'fra.1': 34,             # Ligue 1
    'eng.2': 18,             # EFL Championship
    'ned.1': 37,             # Eredivisie
    'por.1': 238,            # Primeira Liga
    'aus.1': 136,            # A-League
    'jpn.1': 196,            # J1 League
    'kor.1': 410,            # K League 1
    'uefa.champions': 7,     # UEFA Champions League
    'uefa.europa': 679,      # UEFA Europa League
    'uefa.europa.conf': 34480,  # UEFA Conference League
}
ODDSPAPI_TOURNAMENT_ID_TO_COMPETITION = {
    tid: comp for comp, tid in COMPETITION_TO_ODDSPAPI_TOURNAMENT_ID.items()
}

# Static 8x8 Correct Score Full Time outcomeId -> "H:A" mapping for Market 10336 (0:0 .. 7:7).
# Verified against live OddsPapi /v4/markets?sportId=10 (home-fastest encoding:
# 10336=0:0, 10337=1:0, 10338=2:0, ..., 10344=0:1, 10345=1:1, 10346=2:1, ..., 10399=7:7).
# Avoids calling /v4/markets on every run. Unknown outcomeIds are strictly skipped (never guessed).
MARKET_10336_OUTCOME_MAP = {
    str(10336 + home + away * 8): f'{home}:{away}'
    for away in range(8)
    for home in range(8)
}

_FIXTURE_ID_RE = re.compile(r'[A-Za-z0-9_-]+')
_BOOKMAKER_RE = re.compile(r'[a-z0-9_-]+')
_SCORE_CELL_RE = re.compile(r'^\s*(\d+)\s*[:\-]\s*(\d+)\s*$')
_CREDENTIAL_FIELDS = frozenset({
    'api_key', 'apikey', 'api-key', 'x-api-key', 'token', 'access_token',
    'password', 'authorization', 'secret', 'x-auth-token',
    'x-apisports-key', 'x-rapidapi-key', 'x-therundown-key',
})
_PREGAME_STATUS_NAMES = frozenset({'pre-game', 'pregame', 'scheduled', 'not started', 'ns', 'upcoming'})
_EVENT_METADATA_FIELDS = (
    'fixtureId',
    'sportId',
    'tournamentId',
    'tournamentName',
    'tournamentSlug',
    'participant1Id',
    'participant1Name',
    'participant2Id',
    'participant2Name',
    'startTime',
    'statusId',
    'statusName',
    'hasOdds',
)


def _split_csv_or_iterable(value, *, label, lower=True):
    if isinstance(value, str):
        raw_items = [part.strip() for part in value.split(',')]
    elif isinstance(value, (list, tuple, set, frozenset)):
        raw_items = []
        for entry in value:
            if not isinstance(entry, str):
                raise ValueError(f'{label} entries must be strings')
            for part in entry.split(','):
                raw_items.append(part.strip())
    else:
        raise ValueError(f'{label} must be a string or iterable of strings')
    deduped = []
    seen = set()
    for item in raw_items:
        if not item:
            continue
        norm = item.casefold() if lower else item
        if norm not in seen:
            seen.add(norm)
            deduped.append(norm)
    return tuple(deduped)


def normalize_bookmakers(bookmakers=None):
    """Validate and deduplicate OddsPapi bookmaker slugs (default: betfair-ex, pinnacle)."""
    if bookmakers is None:
        return DEFAULT_BOOKMAKERS
    parsed = _split_csv_or_iterable(bookmakers, label='bookmakers', lower=True)
    if not parsed:
        raise ValueError('bookmakers must not be empty')
    invalid = [b for b in parsed if not _BOOKMAKER_RE.fullmatch(b)]
    if invalid:
        raise ValueError(f'invalid oddspapi bookmaker slugs: {invalid}')
    return parsed


def load_market_10336_outcome_map(cache_path=None):
    """Return static 8x8 Market 10336 outcome map or load from an optional local JSON cache.

    Supports either:
    - a direct JSON object ``{"10336": "0:0", ...}``, or
    - a cached ``/v4/markets`` JSON list containing a ``marketId == 10336`` entry.
    Unknown or non-score outcomes are ignored cleanly and never guessed.
    """
    if cache_path is None:
        return dict(MARKET_10336_OUTCOME_MAP)
    path = Path(cache_path)
    st = path.stat()
    if not stat.S_ISREG(st.st_mode):
        raise ValueError('markets cache path must be a regular file')
    raw = path.read_bytes()
    if len(raw) > MAX_RESPONSE_BYTES:
        raise ValueError('markets cache file too large')
    parsed = json.loads(raw.decode('utf-8'))
    safe_content(parsed, allow_business_key=True)

    mapping = {}
    if isinstance(parsed, dict):
        items = parsed.get('outcomes') if 'outcomes' in parsed else parsed
        if isinstance(items, dict):
            for oid, label in items.items():
                if not isinstance(label, str):
                    continue
                m = _SCORE_CELL_RE.fullmatch(label)
                if m:
                    mapping[str(oid).strip()] = f'{int(m.group(1))}:{int(m.group(2))}'
        elif isinstance(items, list):
            for entry in items:
                if not isinstance(entry, dict):
                    continue
                oid = entry.get('outcomeId')
                label = entry.get('outcomeName') or entry.get('name')
                if oid is None or not isinstance(label, str):
                    continue
                m = _SCORE_CELL_RE.fullmatch(label)
                if m:
                    mapping[str(oid).strip()] = f'{int(m.group(1))}:{int(m.group(2))}'
    elif isinstance(parsed, list):
        for market in parsed:
            if not isinstance(market, dict):
                continue
            mid = market.get('marketId')
            if isinstance(mid, bool) or str(mid) != CORRECT_SCORE_MARKET_ID:
                continue
            for entry in market.get('outcomes') or ():
                if not isinstance(entry, dict):
                    continue
                oid = entry.get('outcomeId')
                label = entry.get('outcomeName') or entry.get('name')
                if oid is None or not isinstance(label, str):
                    continue
                m = _SCORE_CELL_RE.fullmatch(label)
                if m:
                    mapping[str(oid).strip()] = f'{int(m.group(1))}:{int(m.group(2))}'
    else:
        raise ValueError('invalid markets cache JSON structure')

    if not mapping:
        raise ValueError('markets cache contains no valid Market 10336 score outcomes')
    return mapping


def sanitize_oddspapi_url(url):
    """Strip credential query parameters and enforce the api.oddspapi.io HTTPS allowlist."""
    if not isinstance(url, str) or not url.strip():
        raise ValueError('URL required')
    parsed = urlsplit(url.strip())
    if parsed.scheme != 'https' or normalize_host(url) != ODDSPAPI_HOST or parsed.port not in (None, 443):
        raise ValueError('host restricted to https://api.oddspapi.io')
    if parsed.username or parsed.password or parsed.fragment:
        raise ValueError('public credential-free HTTPS source required')
    clean_query = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=True)
        if k.casefold() not in _CREDENTIAL_FIELDS and k.casefold() not in SENSITIVE
    ]
    sanitized = urlunsplit((
        'https',
        ODDSPAPI_HOST,
        parsed.path,
        urlencode(clean_query),
        '',
    ))
    validate_public_url(sanitized)
    return sanitized


def _iso_utc(value, *, label):
    if isinstance(value, datetime):
        dt = value
        if dt.tzinfo is None:
            raise ValueError(f'{label} must be timezone-aware')
    else:
        dt = aware(value)
    return dt.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'), dt.astimezone(timezone.utc)


def build_fixtures_url(
    tournament_id,
    *,
    from_time,
    to_time,
    sport_id=ODDSPAPI_SOCCER_SPORT_ID,
    status_id=0,
    has_odds=True,
):
    """Build and validate a credential-free OddsPapi /v4/fixtures URL."""
    if type(tournament_id) is not int or tournament_id <= 0:
        raise ValueError('positive integer tournament_id required')
    if type(sport_id) is not int or sport_id <= 0:
        raise ValueError('positive integer sport_id required')
    from_iso, from_dt = _iso_utc(from_time, label='from_time')
    to_iso, to_dt = _iso_utc(to_time, label='to_time')
    if not from_dt < to_dt:
        raise ValueError('from_time must strictly precede to_time')
    params = {
        'sportId': sport_id,
        'tournamentId': tournament_id,
        'from': from_iso,
        'to': to_iso,
    }
    if status_id is not None:
        if type(status_id) is not int or status_id < 0:
            raise ValueError('non-negative integer status_id required')
        params['statusId'] = status_id
    if has_odds is not None:
        if not isinstance(has_odds, bool):
            raise ValueError('has_odds must be a bool')
        params['hasOdds'] = 'true' if has_odds else 'false'
    public = f'{ODDSPAPI_BASE_URL}/fixtures?{urlencode(params)}'
    validate_public_url(public)
    if normalize_host(public) != ODDSPAPI_HOST:
        raise ValueError('unapproved oddspapi host')
    return public


def build_odds_url(fixture_id, *, bookmakers=DEFAULT_BOOKMAKERS):
    """Build and validate a credential-free OddsPapi /v4/odds URL."""
    if not isinstance(fixture_id, str) or not _FIXTURE_ID_RE.fullmatch(fixture_id.strip()):
        raise ValueError('valid oddspapi fixture_id required')
    fid = fixture_id.strip()
    resolved_books = normalize_bookmakers(bookmakers)
    params = {
        'fixtureId': fid,
        'bookmakers': ','.join(resolved_books),
    }
    public = f'{ODDSPAPI_BASE_URL}/odds?{urlencode(params)}'
    validate_public_url(public)
    if normalize_host(public) != ODDSPAPI_HOST:
        raise ValueError('unapproved oddspapi host')
    return public, fid, resolved_books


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


def _header_value(headers, name):
    if headers is None:
        return None
    if hasattr(headers, 'get'):
        val = headers.get(name)
        if val is not None:
            return val
    if hasattr(headers, 'items'):
        for k, v in headers.items():
            if isinstance(k, str) and k.casefold() == name.casefold():
                return v
    return None


def _decode_response_body(raw, headers):
    """Automatically decompress gzipped responses with a strict upper bound."""
    encoding = str(_header_value(headers, 'Content-Encoding') or '')
    is_gzip = 'gzip' in encoding.casefold() or raw[:2] == b'\x1f\x8b'
    if not is_gzip:
        return raw
    decompressor = zlib.decompressobj(16 + zlib.MAX_WBITS)
    out = decompressor.decompress(raw, MAX_DECOMPRESSED_BYTES + 1)
    if len(out) > MAX_DECOMPRESSED_BYTES or decompressor.unconsumed_tail:
        raise ValueError('decompressed response too large')
    tail = decompressor.flush()
    if len(out) + len(tail) > MAX_DECOMPRESSED_BYTES:
        raise ValueError('decompressed response too large')
    return out + tail


class _CountedOpener:
    """Count every OddsPapi wire attempt, including retries and failed connections."""

    def __init__(self, opener):
        self.opener = opener if opener is not None else build_opener(NoRedirect())
        self.attempts = 0

    def open(self, request, *, timeout):
        self.attempts += 1
        return self.opener.open(request, timeout=timeout)


def _transient_disconnect(exc):
    if isinstance(exc, HTTPError):
        return False
    cause = exc.reason if isinstance(exc, URLError) else exc
    # RemoteDisconnected is a ConnectionResetError. Never retry a certificate error.
    return isinstance(cause, (ssl.SSLEOFError, ConnectionResetError)) or (
        isinstance(cause, ssl.SSLError) and not isinstance(cause, ssl.SSLCertVerificationError)
        and (getattr(cause, 'reason', None) == 'UNEXPECTED_EOF_WHILE_READING'
             or 'UNEXPECTED_EOF_WHILE_READING' in str(cause))
    )


def _read_get(req, public, *, timeout, opener, max_retries=1, backoff_seconds=0.25):
    """Retry only interrupted GET transport. Parsing and archive writes stay outside the loop."""
    if req.get_method() != 'GET' or type(max_retries) is not int or not 0 <= max_retries <= 2:
        raise ValueError('GET with at most two retries required')
    if type(backoff_seconds) not in (int, float) or not 0 <= backoff_seconds <= 2:
        raise ValueError('invalid GET retry backoff')
    client = opener if opener is not None else build_opener(NoRedirect())
    for attempt in range(max_retries + 1):
        requested_at = datetime.now(timezone.utc).isoformat()
        try:
            with client.open(req, timeout=timeout) as resp:
                resolved = resp.geturl() if hasattr(resp, 'geturl') else None
                if isinstance(resolved, str) and resolved.split('?', 1)[0] != public.split('?', 1)[0]:
                    raise ValueError('unexpected redirect on GET')
                status = getattr(resp, 'status', None)
                if status is None and hasattr(resp, 'getcode'):
                    status = resp.getcode()
                status = int(status if status is not None else 200)
                headers = getattr(resp, 'headers', None)
                if status != 200:
                    raise HTTPError(public, status, f'HTTP {status}', headers, None)
                return resp.read(MAX_RESPONSE_BYTES + 1), headers, requested_at
        except OSError as exc:
            if attempt == max_retries or not _transient_disconnect(exc):
                raise
            if backoff_seconds:
                time.sleep(backoff_seconds * (attempt + 1))


def _http_get_oddspapi_json(public_url_str, *, api_key, timeout=20, opener=None,
                            max_retries=1, backoff_seconds=0.25):
    """Execute a credential-safe, NoRedirect, gzip-aware GET against api.oddspapi.io."""
    if not isinstance(api_key, str) or not api_key.strip():
        raise ValueError('ODDSPAPI_API_KEY required')
    sanitized = sanitize_oddspapi_url(public_url_str)
    parsed_pub = urlsplit(sanitized)
    if parsed_pub.path.rstrip('/') not in ('/v4/fixtures', '/v4/odds'):
        raise ValueError('unsupported oddspapi endpoint path')
    sep = '&' if parsed_pub.query else '?'
    request_url = f"{sanitized}{sep}{urlencode({'apiKey': api_key})}"
    parsed_req = urlsplit(request_url)
    if parsed_req._replace(query='') != parsed_pub._replace(query=''):
        raise ValueError('unapproved oddspapi request endpoint')
    req_query = parse_qsl(parsed_req.query, keep_blank_values=True)
    pub_query = parse_qsl(parsed_pub.query, keep_blank_values=True)
    if [item for item in req_query if item[0] != 'apiKey'] != pub_query:
        raise ValueError('unexpected oddspapi query parameters')

    req = Request(
        request_url,
        headers={
            'Accept': 'application/json',
            'Accept-Encoding': 'gzip',
            'User-Agent': 'WCPP-research',
        },
    )
    raw, headers, requested_at = _read_get(
        req, sanitized, timeout=timeout, opener=opener, max_retries=max_retries, backoff_seconds=backoff_seconds,
    )
    if len(raw) > MAX_RESPONSE_BYTES:
        raise ValueError('response too large')
    body = _decode_response_body(raw, headers)
    if api_key.encode('utf-8') in body:
        raise ValueError('credential echoed by provider')
    data = json.loads(body.decode('utf-8'))
    _validate_response_credentials(data, [api_key])
    safe_content(data, allow_business_key=True)
    if isinstance(data, dict) and (data.get('error') or data.get('errors') or data.get('errorCode')):
        raise ValueError('oddspapi error payload')
    captured_at = datetime.now(timezone.utc).isoformat()
    return data, body, 200, requested_at, captured_at


def _fetch_espn_board(url, path, *, timeout=20, opener=None):
    """Fetch free public ESPN scoreboard JSON (0 OddsPapi credits)."""
    validate_public_url(url)
    parsed = urlsplit(url)
    if parsed.netloc != 'site.api.espn.com' or not parsed.path.startswith('/apis/site/v2/sports/soccer/'):
        raise ValueError('unapproved ESPN scoreboard endpoint')
    req = Request(url, headers={'Accept': 'application/json', 'Accept-Encoding': 'gzip', 'User-Agent': 'WCPP-research'})
    raw, headers, requested_at = _read_get(req, url, timeout=timeout, opener=opener)
    if len(raw) > MAX_RESPONSE_BYTES:
        raise ValueError('ESPN response too large')
    body = _decode_response_body(raw, headers)
    parsed_board = json.loads(body.decode('utf-8'))
    safe_content(parsed_board, allow_business_key=True)
    captured_at = datetime.now(timezone.utc).isoformat()
    target = Path(path)
    with target.open('xb') as handle:
        handle.write(body)
    return parsed_board, {
        'file': target.name,
        'sha256': hashlib.sha256(body).hexdigest(),
        'url': url,
        'requested_at': requested_at,
        'captured_at': captured_at,
        'fetched_at': captured_at,
        'http_status': 200,
        'status': 'OK',
    }


def prune_correct_score_payload(
    raw_payload,
    *,
    fixture_id,
    bookmakers=DEFAULT_BOOKMAKERS,
    fixture_meta=None,
    market_id=CORRECT_SCORE_MARKET_ID,
):
    """Keep only Market 10336 (Correct Score Full Time) and essential event metadata."""
    if not isinstance(raw_payload, dict):
        raise ValueError('oddspapi /v4/odds payload must be a JSON object')
    raw_fid = raw_payload.get('fixtureId')
    if raw_fid is None or str(raw_fid).strip() != str(fixture_id).strip():
        raise ValueError('oddspapi payload fixtureId mismatch')

    pruned = {}
    for key in _EVENT_METADATA_FIELDS:
        if key in raw_payload and raw_payload[key] is not None:
            pruned[key] = raw_payload[key]

    if isinstance(fixture_meta, dict):
        meta_fid = fixture_meta.get('fixtureId')
        if meta_fid is not None and str(meta_fid).strip() != str(fixture_id).strip():
            raise ValueError('oddspapi fixture_meta fixtureId conflict')
        for key in _EVENT_METADATA_FIELDS:
            if key not in fixture_meta or fixture_meta[key] is None:
                continue
            if key in pruned:
                if key == 'startTime':
                    if aware(pruned[key]) != aware(fixture_meta[key]):
                        raise ValueError('oddspapi fixture_meta startTime conflict')
                elif str(pruned[key]).strip() != str(fixture_meta[key]).strip():
                    raise ValueError(f'oddspapi fixture_meta {key} conflict')
            else:
                pruned[key] = fixture_meta[key]

    allowed_books = {b.casefold() for b in normalize_bookmakers(bookmakers)}
    raw_books = raw_payload.get('bookmakerOdds')
    if raw_books is not None and not isinstance(raw_books, dict):
        raise ValueError('oddspapi bookmakerOdds must be an object')
    kept_books = {}
    mid_str = str(market_id)
    for slug, bdata in sorted((raw_books or {}).items()):
        if not isinstance(slug, str) or slug.strip().casefold() not in allowed_books:
            continue
        if not isinstance(bdata, dict):
            continue
        raw_markets = bdata.get('markets')
        kept_markets = {}
        if isinstance(raw_markets, dict) and mid_str in raw_markets and isinstance(raw_markets[mid_str], dict):
            kept_markets[mid_str] = raw_markets[mid_str]
        book_entry = {
            k: v for k, v in bdata.items()
            if k != 'markets'
        }
        book_entry['markets'] = kept_markets
        kept_books[slug.strip().casefold()] = book_entry

    pruned['fixtureId'] = str(fixture_id).strip()
    pruned['bookmakerOdds'] = kept_books
    return pruned


def fetch_fixtures_window(
    tournament_id,
    out_path,
    *,
    api_key,
    from_time,
    to_time,
    sport_id=ODDSPAPI_SOCCER_SPORT_ID,
    status_id=0,
    has_odds=True,
    timeout=20,
    opener=None,
):
    """Fetch OddsPapi /v4/fixtures for one tournament and narrow UTC window."""
    public = build_fixtures_url(
        tournament_id,
        from_time=from_time,
        to_time=to_time,
        sport_id=sport_id,
        status_id=status_id,
        has_odds=has_odds,
    )
    data, body, http_status, requested_at, captured_at = _http_get_oddspapi_json(
        public, api_key=api_key, timeout=timeout, opener=opener,
    )
    if isinstance(data, list):
        fixtures = data
    elif isinstance(data, dict) and isinstance(data.get('fixtures'), list):
        fixtures = data['fixtures']
    else:
        raise ValueError('unexpected oddspapi /v4/fixtures payload shape')
    target = Path(out_path)
    with target.open('xb') as handle:
        handle.write(body)
    receipt = {
        'file': target.name,
        'sha256': hashlib.sha256(body).hexdigest(),
        'url': public,
        'provider': 'oddspapi',
        'sport_id': sport_id,
        'tournament_id': tournament_id,
        'requested_at': requested_at,
        'captured_at': captured_at,
        'fetched_at': captured_at,
        'http_status': http_status,
        'status': 'OK',
    }
    return fixtures, receipt


def fetch_correct_score_odds(
    fixture_id,
    out_path,
    *,
    api_key,
    bookmakers=DEFAULT_BOOKMAKERS,
    match_id=None,
    competition=None,
    tournament_id=None,
    fixture_meta=None,
    timeout=20,
    opener=None,
):
    """Fetch, prune to Market 10336, and atomically persist one fixture's Correct Score odds."""
    public, fid, resolved_books = build_odds_url(fixture_id, bookmakers=bookmakers)
    data, raw_body, http_status, requested_at, captured_at = _http_get_oddspapi_json(
        public, api_key=api_key, timeout=timeout, opener=opener,
    )
    raw_response_sha256 = hashlib.sha256(raw_body).hexdigest()
    raw_response_bytes = len(raw_body)
    pruned = prune_correct_score_payload(
        data,
        fixture_id=fid,
        bookmakers=resolved_books,
        fixture_meta=fixture_meta,
        market_id=CORRECT_SCORE_MARKET_ID,
    )
    persisted_bytes = json.dumps(pruned, ensure_ascii=False, sort_keys=True, allow_nan=False).encode('utf-8')
    if api_key.encode('utf-8') in persisted_bytes:
        raise ValueError('credential echoed in persisted payload')
    _validate_response_credentials(pruned, [api_key])
    target = Path(out_path)
    with target.open('xb') as handle:
        handle.write(persisted_bytes)
    derived_sha256 = hashlib.sha256(persisted_bytes).hexdigest()
    receipt = {
        'file': target.name,
        'sha256': derived_sha256,
        'raw_response_sha256': raw_response_sha256,
        'raw_response_bytes': raw_response_bytes,
        'derived_from_raw_response': True,
        'derivation': f'pruned_market_{CORRECT_SCORE_MARKET_ID}_subset',
        'url': public,
        'provider': 'oddspapi',
        'provider_match_id': fid,
        'market_id': CORRECT_SCORE_MARKET_ID,
        'markets': ['correct_score'],
        'bookmakers': list(resolved_books),
        'requested_at': requested_at,
        'captured_at': captured_at,
        'fetched_at': captured_at,
        'http_status': http_status,
        'status': 'OK',
    }
    if isinstance(match_id, str) and match_id.strip():
        receipt['match_id'] = match_id.strip()
    resolved_tid = tournament_id if type(tournament_id) is int else pruned.get('tournamentId')
    if type(resolved_tid) is int and resolved_tid > 0:
        receipt['tournament_id'] = resolved_tid
    resolved_comp = (
        competition.strip().casefold()
        if isinstance(competition, str) and competition.strip()
        else ODDSPAPI_TOURNAMENT_ID_TO_COMPETITION.get(resolved_tid)
    )
    if resolved_comp:
        receipt['competition'] = resolved_comp
    return receipt


_CLUB_AFFIXES = frozenset({'fc', 'afc', 'cf', 'cfc', 'sc', 'sad', 'calcio', 'bc', 'vv', 'hnk'})


def _club_name_tokens(name):
    """Compare whole tokens only. Never drop interior tokens or city/derby qualifiers."""
    if not isinstance(name, str) or name.strip().casefold().startswith('espn:'):
        return ()
    folded = unicodedata.normalize('NFD', name.casefold().replace('ø', 'o'))
    tokens = ''.join(c for c in folded if c != '.' and not unicodedata.combining(c)).split()
    start, end = 0, len(tokens)
    while start < end and tokens[start] in _CLUB_AFFIXES:
        start += 1
    while start < end and tokens[end - 1] in _CLUB_AFFIXES:
        end -= 1
    return tuple(tokens[start:end])


def _oddspapi_match_team_side(target_side, raw_name, *, competition, cutoff):
    """Shared by discovery and quote verification. Aliases are provider- and time-bound."""
    if not isinstance(target_side, dict) or not isinstance(raw_name, str) or not raw_name.strip():
        return False, None
    name = target_side.get('name') or target_side.get('displayName')
    if isinstance(name, str) and not name.strip().casefold().startswith('espn:'):
        if name.strip().casefold() == raw_name.strip().casefold():
            return True, None
        if is_club_competition(competition):
            tokens = _club_name_tokens(name)
            if tokens and tokens == _club_name_tokens(raw_name):
                return True, None
    rule = resolve_reviewed_team_alias(
        target_side, raw_name, competition=competition, provider='oddspapi', cutoff=cutoff,
    )
    return rule is not None, rule


def _oddspapi_team_matches(target_side, raw_name, *, competition, cutoff):
    matched, _ = _oddspapi_match_team_side(target_side, raw_name, competition=competition, cutoff=cutoff)
    return matched


def oddspapi_sides_match(home, away, raw_home, raw_away, *, competition, cutoff):
    """Require distinct teams on both sides of the directional binding."""
    home_tokens, away_tokens = _club_name_tokens(raw_home), _club_name_tokens(raw_away)
    if not home_tokens or not away_tokens or home_tokens == away_tokens:
        return False
    home_id, away_id = (str(side.get('id') or '').removeprefix('espn:') for side in (home, away))
    if home_id and home_id == away_id:
        return False
    h_name, a_name = (_club_name_tokens(side.get('name') or side.get('displayName')) for side in (home, away))
    if h_name and h_name == a_name:
        return False
    h_ok, h_rule = _oddspapi_match_team_side(home, raw_home, competition=competition, cutoff=cutoff)
    a_ok, a_rule = _oddspapi_match_team_side(away, raw_away, competition=competition, cutoff=cutoff)
    return h_ok and a_ok and not cross_competition_alias_sides_conflict(h_rule, a_rule, raw_home, raw_away)


def _is_oddspapi_pregame(entry):
    if not isinstance(entry, dict):
        return False
    sid = entry.get('statusId')
    if sid is not None:
        if isinstance(sid, bool) or sid != 0:
            return False
    sname = entry.get('statusName')
    if sname is not None:
        if not isinstance(sname, str) or sname.strip().casefold() not in _PREGAME_STATUS_NAMES:
            return False
    return True


def match_oddspapi_fixtures(oddspapi_fixtures, target, sides, *, tournament_id=None, cutoff):
    """Strictly match OddsPapi /v4/fixtures records to one ESPN prematch target."""
    found = {}
    competition = target['competition']
    kickoff_dt = aware(target['kickoff_at'])
    home_side = {'id': sides['home']['id'], 'name': sides['home']['displayName']}
    away_side = {'id': sides['away']['id'], 'name': sides['away']['displayName']}

    for entry in oddspapi_fixtures or ():
        if not isinstance(entry, dict):
            continue
        fid = entry.get('fixtureId')
        if not isinstance(fid, str) or not _FIXTURE_ID_RE.fullmatch(fid.strip()):
            continue
        fid = fid.strip()
        if not _is_oddspapi_pregame(entry):
            continue
        sport_id = entry.get('sportId')
        if sport_id is not None and (isinstance(sport_id, bool) or sport_id != ODDSPAPI_SOCCER_SPORT_ID):
            continue
        ev_tid = entry.get('tournamentId')
        if tournament_id is not None and ev_tid is not None:
            if isinstance(ev_tid, bool) or ev_tid != tournament_id:
                continue
        start_raw = entry.get('startTime')
        try:
            start_dt = aware(start_raw)
        except (TypeError, ValueError):
            continue
        if abs(start_dt - kickoff_dt) > KICKOFF_TIME_TOLERANCE:
            continue
        p1 = entry.get('participant1Name')
        p2 = entry.get('participant2Name')
        if oddspapi_sides_match(home_side, away_side, p1, p2, competition=competition, cutoff=cutoff):
            found.setdefault(fid, entry)
    return list(found.items())


def load_selective_match_ids(paths):
    """Collect match_ids whose frozen match_alerts.score_selectivity is SELECTIVE_SCORE_POOL."""
    selected = []
    seen = set()
    if isinstance(paths, (str, Path)):
        paths = [paths]
    for raw_path in paths or ():
        p = Path(raw_path)
        files = [p] if p.is_file() else sorted(p.rglob('*.json')) if p.is_dir() else []
        for fpath in files:
            try:
                data = json.loads(fpath.read_text(encoding='utf-8'))
            except (OSError, ValueError):
                continue
            if not isinstance(data, dict):
                continue
            payload = data.get('payload') if isinstance(data.get('payload'), dict) else data
            alerts = payload.get('match_alerts') if isinstance(payload.get('match_alerts'), dict) else {}
            sel = alerts.get('score_selectivity') if isinstance(alerts.get('score_selectivity'), dict) else {}
            if sel.get('selective_score_tier') != 'SELECTIVE_SCORE_POOL':
                continue
            mid = data.get('match_id') or (data.get('fixture') or {}).get('match_id') or payload.get('match_id')
            if isinstance(mid, str) and mid.strip() and mid.strip() not in seen:
                seen.add(mid.strip())
                selected.append(mid.strip())
    return tuple(selected)


def _write_json_new(path, value):
    with Path(path).open('x', encoding='utf-8') as handle:
        json.dump(value, handle, ensure_ascii=False, indent=2, allow_nan=False)


def _failed_receipt(*, url, requested_at, failure, bookmakers=None, provider_match_id=None,
                    match_id=None, competition=None, tournament_id=None, failed_stage=None,
                    target_match_ids=None):
    receipt = {
        'status': 'FAILED',
        'url': sanitize_oddspapi_url(url),
        'provider': 'oddspapi',
        'market_id': CORRECT_SCORE_MARKET_ID,
        'markets': ['correct_score'],
        'requested_at': requested_at,
        'http_status': failure.get('http_status'),
        'failure': failure,
    }
    if bookmakers is not None:
        receipt['bookmakers'] = list(bookmakers)
    if isinstance(provider_match_id, str) and provider_match_id.strip():
        receipt['provider_match_id'] = provider_match_id.strip()
    if isinstance(match_id, str) and match_id.strip():
        receipt['match_id'] = match_id.strip()
    if isinstance(competition, str) and competition.strip():
        receipt['competition'] = competition.strip().casefold()
    if type(tournament_id) is int and tournament_id > 0:
        receipt['tournament_id'] = tournament_id
    if isinstance(failed_stage, str) and failed_stage.strip():
        receipt['failed_stage'] = failed_stage.strip()
    if target_match_ids:
        receipt['target_match_ids'] = list(target_match_ids)
    return receipt


def _unmatched_receipt(*, url, requested_at, captured_at, target_info, reason,
                       bookmakers=None, http_status=200, candidate_fixture_ids=None):
    receipt = {
        'status': 'UNMATCHED',
        'reason': reason,
        'discovery_stage': 'fixtures_discovery',
        'url': sanitize_oddspapi_url(url),
        'provider': 'oddspapi',
        'market_id': CORRECT_SCORE_MARKET_ID,
        'markets': ['correct_score'],
        'requested_at': requested_at,
        'captured_at': captured_at,
        'fetched_at': captured_at,
        'http_status': http_status,
        'match_id': target_info['match_id'],
        'competition': target_info.get('competition'),
        'cohort': target_info.get('cohort'),
        'stage': target_info.get('stage'),
        'home_id': target_info.get('home_id'),
        'away_id': target_info.get('away_id'),
        'home_name': target_info.get('home_name'),
        'away_name': target_info.get('away_name'),
        'kickoff_at': target_info.get('kickoff_at'),
        'tournament_id': target_info.get('tournament_id'),
        'candidate_fixture_ids': list(candidate_fixture_ids or ()),
    }
    if bookmakers is not None:
        receipt['bookmakers'] = list(bookmakers)
    return receipt


def collect(
    out,
    *,
    competition=None,
    tournament_id=None,
    date=None,
    from_time=None,
    to_time=None,
    fixture_ids=None,
    match_ids=None,
    selective_from=None,
    allow_all_scheduled=False,
    bookmakers=DEFAULT_BOOKMAKERS,
    max_events=10,
    request_interval_seconds=DEFAULT_REQUEST_INTERVAL_SECONDS,
    api_key=None,
    opener=None,
    espn_fetcher=None,
):
    """On-demand OddsPapi v4 Market 10336 (Correct Score) collector with strict quota & security guards."""
    resolved_books = normalize_bookmakers(bookmakers)
    if type(max_events) is not int or not 1 <= max_events <= 50:
        raise ValueError('bounded max_events (1..50) required')
    if (isinstance(request_interval_seconds, bool)
            or not isinstance(request_interval_seconds, (int, float))
            or not math.isfinite(request_interval_seconds)
            or request_interval_seconds < 0):
        raise ValueError('non-negative request_interval_seconds required')

    comp_norm = competition.strip().casefold() if isinstance(competition, str) and competition.strip() else None
    resolved_tid = tournament_id
    if resolved_tid is None and comp_norm is not None:
        resolved_tid = COMPETITION_TO_ODDSPAPI_TOURNAMENT_ID.get(comp_norm)
    if resolved_tid is not None and (type(resolved_tid) is not int or resolved_tid <= 0):
        raise ValueError('positive integer tournament_id required')

    explicit_fids = _split_csv_or_iterable(fixture_ids, label='fixture_ids', lower=False) if fixture_ids else ()
    for fid in explicit_fids:
        if not _FIXTURE_ID_RE.fullmatch(fid):
            raise ValueError(f'invalid oddspapi fixture_id: {fid}')

    target_match_ids = list(_split_csv_or_iterable(match_ids, label='match_ids', lower=False)) if match_ids else []
    if selective_from:
        for mid in load_selective_match_ids(selective_from):
            if mid not in target_match_ids:
                target_match_ids.append(mid)

    if not explicit_fids and not target_match_ids and not allow_all_scheduled:
        raise ValueError(
            'on-demand target required: specify --fixture-id, --match-id, --selective-from, or --all-scheduled'
        )
    if not explicit_fids and (comp_norm is None or resolved_tid is None):
        raise ValueError('competition and tournament_id are required when matching via ESPN schedule')

    out_dir = Path(out)
    out_dir.mkdir(parents=True, exist_ok=False)

    credential = api_key if isinstance(api_key, str) and api_key.strip() else os.environ.get(ODDSPAPI_API_KEY_ENV)
    if not credential or not credential.strip():
        result = {
            'schema': 'WCPP-MARKET-CHANNEL-1',
            'status': 'MISSING_CREDENTIAL',
            'created_at': datetime.now(timezone.utc).isoformat(),
            'provider': 'oddspapi',
            'competition': comp_norm,
            'tournament_id': resolved_tid,
            'market_id': CORRECT_SCORE_MARKET_ID,
            'markets': ['correct_score'],
            'bookmakers': list(resolved_books),
            'attempted_events': 0,
            'collected_events': 0,
            'failed_events': 0,
            'skipped_after_service_stop': 0,
            'requests': 0,
            'snapshots': [],
            'market_model_ready': False,
            'verified_quote_count': 0,
            'quote_time_inferred_from_capture': False,
            'active_model_changed': False,
        }
        _write_json_new(out_dir / 'market-channel.json', result)
        return result
    credential = credential.strip()

    metadata = {
        'provider': 'oddspapi',
        'market_id': CORRECT_SCORE_MARKET_ID,
        'bookmakers': list(resolved_books),
        'odds': [],
        'unmatched_targets': [],
    }
    odds_opener = _CountedOpener(opener)
    stopped_reason = None
    skipped_after_stop = 0
    failures = []
    selected_targets = []
    selected_match_ids = []
    unmatched_targets = []
    odds_targets = []  # list of (match_id_or_None, fixture_id, fixture_meta_or_None)

    if explicit_fids:
        for idx, fid in enumerate(explicit_fids[:max_events]):
            mid = target_match_ids[idx] if idx < len(target_match_ids) and len(target_match_ids) == len(explicit_fids) else None
            odds_targets.append((mid, fid, None))
    else:
        # 1. Free ESPN scoreboard pre-scan (0 OddsPapi credits)
        day = date or datetime.now(timezone.utc).strftime('%Y%m%d')
        datetime.strptime(day, '%Y%m%d')
        espn_url = f"{ESPN_TEMPLATE.format(competition=comp_norm)}?dates={day}&limit=1000"
        try:
            if espn_fetcher is not None:
                board, identity_meta = espn_fetcher(espn_url, out_dir / 'identity.json')
            else:
                board, identity_meta = _fetch_espn_board(espn_url, out_dir / 'identity.json', opener=opener)
            metadata['identity'] = identity_meta
        except Exception as exc:
            failure = classify_failure(exc)
            _write_json_new(out_dir / 'source-metadata.json', metadata)
            result = {
                'schema': 'WCPP-MARKET-CHANNEL-1',
                'status': 'COLLECTION_FAILED',
                'created_at': datetime.now(timezone.utc).isoformat(),
                'provider': 'oddspapi',
                'competition': comp_norm,
                'tournament_id': resolved_tid,
                'market_id': CORRECT_SCORE_MARKET_ID,
                'markets': ['correct_score'],
                'bookmakers': list(resolved_books),
                'attempted_events': 0,
                'collected_events': 0,
                'failed_events': 1,
                'skipped_after_service_stop': 0,
                'requests': 0,
                'failure': failure,
                'snapshots': [],
                'market_model_ready': False,
                'verified_quote_count': 0,
                'quote_time_inferred_from_capture': False,
                'active_model_changed': False,
            }
            _write_json_new(out_dir / 'market-channel.json', result)
            return result

        now = datetime.now(timezone.utc)
        eligible, _ = espn_eligible_targets(board, competition=comp_norm, cutoff=now.isoformat(), now=now)
        if target_match_ids:
            wanted = set(target_match_ids)
            eligible = [(t, s) for t, s in eligible if t['match_id'] in wanted]
        if not eligible:
            _write_json_new(out_dir / 'source-metadata.json', metadata)
            result = {
                'schema': 'WCPP-MARKET-CHANNEL-1',
                'status': 'NO_ELIGIBLE_FIXTURES',
                'created_at': now.isoformat(),
                'provider': 'oddspapi',
                'competition': comp_norm,
                'tournament_id': resolved_tid,
                'market_id': CORRECT_SCORE_MARKET_ID,
                'markets': ['correct_score'],
                'bookmakers': list(resolved_books),
                'eligible_fixture_count': 0,
                'attempted_events': 0,
                'collected_events': 0,
                'failed_events': 0,
                'skipped_after_service_stop': 0,
                'requests': 0,
                'snapshots': [],
                'market_model_ready': False,
                'verified_quote_count': 0,
                'quote_time_inferred_from_capture': False,
                'active_model_changed': False,
            }
            _write_json_new(out_dir / 'market-channel.json', result)
            return result

        # 2. Narrow UTC window around target kickoffs for 1 bounded /v4/fixtures call
        selected_eligible = eligible[:max_events]
        selected_targets = [
            {
                'match_id': target['match_id'],
                'competition': target['competition'],
                'cohort': target['cohort'],
                'stage': target['stage'],
                'home_id': target['home_id'],
                'away_id': target['away_id'],
                'home_name': sides['home']['displayName'],
                'away_name': sides['away']['displayName'],
                'kickoff_at': target['kickoff_at'],
                'tournament_id': resolved_tid,
            }
            for target, sides in selected_eligible
        ]
        selected_match_ids = [t['match_id'] for t in selected_targets]
        metadata['targets'] = selected_targets
        kickoffs = [aware(t['kickoff_at']).astimezone(timezone.utc) for t, _ in selected_eligible]
        pad = timedelta(hours=DEFAULT_WINDOW_PADDING_HOURS)
        win_from = from_time if from_time is not None else (min(kickoffs) - pad)
        win_to = to_time if to_time is not None else (max(kickoffs) + pad)
        fx_public_url = build_fixtures_url(
            resolved_tid, from_time=win_from, to_time=win_to,
            sport_id=ODDSPAPI_SOCCER_SPORT_ID, status_id=0, has_odds=True,
        )
        fx_attempted_at = datetime.now(timezone.utc).isoformat()
        try:
            oddspapi_fixtures, fx_receipt = fetch_fixtures_window(
                resolved_tid,
                out_dir / 'fixtures.json',
                api_key=credential,
                from_time=win_from,
                to_time=win_to,
                opener=odds_opener,
            )
            fx_receipt['target_match_ids'] = list(selected_match_ids)
            metadata['fixtures'] = fx_receipt
        except Exception as exc:
            failure = classify_failure(exc)
            http_status = failure.get('http_status')
            metadata['fixtures'] = _failed_receipt(
                url=fx_public_url,
                requested_at=fx_attempted_at,
                failure=failure,
                bookmakers=resolved_books,
                competition=comp_norm,
                tournament_id=resolved_tid,
                failed_stage='fixtures_discovery',
                target_match_ids=selected_match_ids,
            )
            per_match_failures = []
            for target_info in selected_targets:
                metadata['odds'].append(_failed_receipt(
                    url=fx_public_url,
                    requested_at=fx_attempted_at,
                    failure=failure,
                    bookmakers=resolved_books,
                    match_id=target_info['match_id'],
                    competition=comp_norm,
                    tournament_id=resolved_tid,
                    failed_stage='fixtures_discovery',
                ))
                per_match_failures.append({
                    'match_id': target_info['match_id'],
                    'provider_match_id': None,
                    'failed_stage': 'fixtures_discovery',
                    'failure': failure,
                })
            _write_json_new(out_dir / 'source-metadata.json', metadata)
            is_stop = http_status in SERVICE_STOP_HTTP_STATUSES
            result = {
                'schema': 'WCPP-MARKET-CHANNEL-1',
                'status': 'STOPPED_UPSTREAM_LIMIT' if is_stop else 'COLLECTION_FAILED',
                'created_at': datetime.now(timezone.utc).isoformat(),
                'provider': 'oddspapi',
                'competition': comp_norm,
                'tournament_id': resolved_tid,
                'market_id': CORRECT_SCORE_MARKET_ID,
                'markets': ['correct_score'],
                'bookmakers': list(resolved_books),
                'eligible_fixture_count': len(selected_targets),
                'target_match_ids': selected_match_ids,
                'attempted_events': len(selected_targets),
                'collected_events': 0,
                'failed_events': len(selected_targets),
                'skipped_after_service_stop': len(selected_targets) if is_stop else 0,
                'stopped_reason': f'ODDSPAPI_HTTP_{http_status}' if is_stop else None,
                'requests': odds_opener.attempts,
                'failure': failure,
                'failures': per_match_failures,
                'snapshots': [],
                'market_model_ready': False,
                'verified_quote_count': 0,
                'quote_time_inferred_from_capture': False,
                'active_model_changed': False,
            }
            _write_json_new(out_dir / 'market-channel.json', result)
            return result

        seen_fids = set()
        for target_info, (target, sides) in zip(selected_targets, selected_eligible):
            matched = match_oddspapi_fixtures(
                oddspapi_fixtures, target, sides, tournament_id=resolved_tid, cutoff=now.isoformat(),
            )
            if len(matched) == 0:
                reason = 'EMPTY_UPSTREAM_FIXTURES' if not oddspapi_fixtures else 'NO_UPSTREAM_MATCH'
                record = _unmatched_receipt(
                    url=fx_receipt['url'],
                    requested_at=fx_receipt['requested_at'],
                    captured_at=fx_receipt['captured_at'],
                    target_info=target_info,
                    reason=reason,
                    bookmakers=resolved_books,
                    http_status=fx_receipt.get('http_status', 200),
                    candidate_fixture_ids=[],
                )
                unmatched_targets.append(record)
                metadata['unmatched_targets'].append(record)
                continue
            if len(matched) > 1:
                record = _unmatched_receipt(
                    url=fx_receipt['url'],
                    requested_at=fx_receipt['requested_at'],
                    captured_at=fx_receipt['captured_at'],
                    target_info=target_info,
                    reason='AMBIGUOUS_UPSTREAM_MATCH',
                    bookmakers=resolved_books,
                    http_status=fx_receipt.get('http_status', 200),
                    candidate_fixture_ids=[cand_fid for cand_fid, _ in matched],
                )
                unmatched_targets.append(record)
                metadata['unmatched_targets'].append(record)
                continue
            fid, fx_meta = matched[0]
            if fid in seen_fids:
                record = _unmatched_receipt(
                    url=fx_receipt['url'],
                    requested_at=fx_receipt['requested_at'],
                    captured_at=fx_receipt['captured_at'],
                    target_info=target_info,
                    reason='DUPLICATE_UPSTREAM_FIXTURE_ID',
                    bookmakers=resolved_books,
                    http_status=fx_receipt.get('http_status', 200),
                    candidate_fixture_ids=[fid],
                )
                unmatched_targets.append(record)
                metadata['unmatched_targets'].append(record)
                continue
            seen_fids.add(fid)
            odds_targets.append((target['match_id'], fid, fx_meta))

    # 3. Fetch /v4/odds ONLY for targeted fixtures, with immediate 401/403/429 circuit breaker
    collected_count = 0
    attempted_count = 0
    for idx, (match_id, fid, fx_meta) in enumerate(odds_targets):
        if request_interval_seconds > 0 and odds_opener.attempts > 0:
            time.sleep(request_interval_seconds)
        attempted_count += 1
        public_odds_url, _, _ = build_odds_url(fid, bookmakers=resolved_books)
        attempted_at = datetime.now(timezone.utc).isoformat()
        target_file = out_dir / f'oddspapi-cs-{fid}.json'
        try:
            receipt = fetch_correct_score_odds(
                fid,
                target_file,
                api_key=credential,
                bookmakers=resolved_books,
                match_id=match_id,
                competition=comp_norm,
                tournament_id=resolved_tid,
                fixture_meta=fx_meta,
                opener=odds_opener,
            )
            metadata['odds'].append(receipt)
            collected_count += 1
        except Exception as exc:
            failure = classify_failure(exc)
            http_status = failure.get('http_status')
            failed = _failed_receipt(
                url=public_odds_url,
                requested_at=attempted_at,
                failure=failure,
                bookmakers=resolved_books,
                provider_match_id=fid,
                match_id=match_id,
                competition=comp_norm,
                tournament_id=resolved_tid,
            )
            metadata['odds'].append(failed)
            failures.append({
                'match_id': match_id,
                'provider_match_id': fid,
                'failure': failure,
            })
            if http_status in SERVICE_STOP_HTTP_STATUSES:
                stopped_reason = f'ODDSPAPI_HTTP_{http_status}'
                skipped_after_stop = len(odds_targets) - (idx + 1)
                break

    _write_json_new(out_dir / 'source-metadata.json', metadata)
    if stopped_reason:
        status = 'STOPPED_UPSTREAM_LIMIT'
    elif not odds_targets:
        status = 'NO_VALID_QUOTES' if unmatched_targets else 'NO_ELIGIBLE_FIXTURES'
    elif collected_count and not failures and not unmatched_targets:
        status = 'VALIDATED'
    elif collected_count:
        status = 'PARTIAL'
    else:
        status = 'COLLECTION_FAILED'

    result = {
        'schema': 'WCPP-MARKET-CHANNEL-1',
        'status': status,
        'created_at': datetime.now(timezone.utc).isoformat(),
        'provider': 'oddspapi',
        'competition': comp_norm,
        'tournament_id': resolved_tid,
        'market_id': CORRECT_SCORE_MARKET_ID,
        'markets': ['correct_score'],
        'bookmakers': list(resolved_books),
        'attempted_events': attempted_count + len(unmatched_targets),
        'collected_events': collected_count,
        'failed_events': len(failures),
        'unmatched_events': len(unmatched_targets),
        'skipped_after_service_stop': skipped_after_stop,
        'stopped_reason': stopped_reason,
        'requests': odds_opener.attempts,
        'failures': failures,
        'unmatched_targets': [
            {
                'match_id': row['match_id'],
                'status': row['status'],
                'reason': row['reason'],
            }
            for row in unmatched_targets
        ],
        'snapshots': [],
        'market_model_ready': False,
        'verified_quote_count': 0,
        'quote_time_inferred_from_capture': False,
        'active_model_changed': False,
    }
    if selected_targets:
        result['eligible_fixture_count'] = len(selected_targets)
        result['target_match_ids'] = list(selected_match_ids)
    _write_json_new(out_dir / 'market-channel.json', result)
    return result


def build_arg_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', required=True, help='New output run directory under market/runs/')
    parser.add_argument('--competition', default=None, help='ESPN competition code (e.g. eng.1, esp.1, ger.1, ita.1, fra.1)')
    parser.add_argument('--tournament-id', type=int, default=None, help='Explicit OddsPapi tournamentId override')
    parser.add_argument('--date', default=None, help='UTC scoreboard day in YYYYMMDD format (for ESPN schedule matching)')
    parser.add_argument('--from', dest='from_time', default=None, help='Optional ISO-8601 UTC window start for /v4/fixtures')
    parser.add_argument('--to', dest='to_time', default=None, help='Optional ISO-8601 UTC window end for /v4/fixtures')
    parser.add_argument('--fixture-id', action='append', dest='fixture_ids', default=None,
                        help='Explicit OddsPapi fixtureId(s) to fetch directly without scanning full league')
    parser.add_argument('--match-id', action='append', dest='match_ids', default=None,
                        help='Target ESPN match_id(s) (e.g. espn:740999) for on-demand selective collection')
    parser.add_argument('--selective-from', action='append', dest='selective_from', default=None,
                        help='Freeze JSON file/dir to auto-filter match_ids in SELECTIVE_SCORE_POOL')
    parser.add_argument('--all-scheduled', action='store_true',
                        help='Opt-in: collect all matched pre-game fixtures for the date/competition')
    parser.add_argument('--bookmakers', default=','.join(DEFAULT_BOOKMAKERS),
                        help='Comma-separated OddsPapi bookmaker slugs (default: betfair-ex,pinnacle)')
    parser.add_argument('--max-events', type=int, default=10, help='Maximum fixtures to query per run (1..50)')
    parser.add_argument('--request-interval-seconds', type=float, default=DEFAULT_REQUEST_INTERVAL_SECONDS,
                        help='Minimum pause in seconds between consecutive OddsPapi requests')
    return parser


if __name__ == '__main__':
    args = build_arg_parser().parse_args()
    out_result = collect(
        args.out,
        competition=args.competition,
        tournament_id=args.tournament_id,
        date=args.date,
        from_time=args.from_time,
        to_time=args.to_time,
        fixture_ids=args.fixture_ids,
        match_ids=args.match_ids,
        selective_from=args.selective_from,
        allow_all_scheduled=args.all_scheduled,
        bookmakers=args.bookmakers,
        max_events=args.max_events,
        request_interval_seconds=args.request_interval_seconds,
    )
    print(json.dumps({k: v for k, v in out_result.items() if k != 'snapshots'}, ensure_ascii=False))
