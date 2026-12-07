"""Shared eligibility checks for native candidate market receipts."""
from collections import defaultdict
import re
from urllib.parse import parse_qsl, urlsplit

try:
    from runtime.quote_contract import SENSITIVE, has_proxy_time_metadata, normalize_host, public_url
except ModuleNotFoundError:
    from quote_contract import SENSITIVE, has_proxy_time_metadata, normalize_host, public_url


ODDS_HOST = 'api.the-odds-api.com'
_ENDPOINT = re.compile(r'/v4/sports/(?P<sport>soccer_[a-z0-9_]+)/(?:events/(?P<event>[A-Za-z0-9_-]+)/)?odds/?')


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


def require_eligible_source_status(item):
    """Apply the same status contract to a response, its receipt and its quoted markets."""
    if (any(item.get(flag) not in (None, False) for flag in ('in_play', 'live', 'stale', 'suspended'))
            or item.get('status') not in (None, 'OK', 'open') or item.get('http_status', 200) != 200
            or item.get('tls_verification_disabled')):
        raise ValueError('capture or market status is ineligible')


def source_receipt_matches(proof, sha, url):
    """Check declared source aliases and the clock basis without replacing any claim."""
    return (isinstance(proof, dict) and not has_proxy_time_metadata(proof)
            and all(proof.get(key, sha) == sha for key in ('sha256', 'source_sha256'))
            and all(proof.get(key, url) == url for key in ('url', 'source_url')))
