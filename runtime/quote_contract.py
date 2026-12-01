"""Standalone source-backed quote/evidence contract and pre-match quote audit.

Provides cutoff-safe timestamp parsing, canonical SHA-256 hashing, credential-free
HTTPS URL validation, snapshot validation, and pre-match total quote auditing
without any legacy model dependencies.
"""
import argparse
from collections import Counter
from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
from pathlib import Path
from urllib.parse import parse_qsl, urlparse

FIELDS = {
    'xg', 'xga', 'npxg', 'shots', 'shots_on_target',
    'player_minutes', 'player_availability', 'market_quote',
}
SENSITIVE = {
    'key', 'api_key', 'apikey', 'api-key', 'token', 'access_token',
    'password', 'authorization',
}
PROXY_QUOTE_TIME_MARKERS = (
    'proxy',
    'capture_time',
    'capture',
    'inferred',
    'omits_quoted_at',
    'omit',
    'replay',
    'unverified',
    'fallback',
    'synthetic',
    'estimated',
)
ESPN_PROXY_HOSTS = frozenset({
    'site.api.espn.com',
    'sports.core.api.espn.com',
})
ESPN_FORBIDDEN_DOMAINS = (
    'espn.com',
    'espncdn.com',
)
CERTIFIED_QUOTE_SOURCE_HOSTS = frozenset({
    'api.the-odds-api.com',
    'api.infersports.dev',
})
CERTIFIED_QUOTE_TIME_BASES = frozenset({
    'bookmaker_upstream',
    'provider_last_update',
    'provider_as_of',
    'verified_bookmaker_quoted_at',
    'upstream_bookmaker_timestamp',
})
BOOKMAKER_ALIASES = {
    'betfair_ex_eu': 'betfair exchange',
    'betfair_ex_uk': 'betfair exchange',
    'betfair_exchange': 'betfair exchange',
    'betfair_sb_uk': 'betfair',
}


def aware(value):
    if not isinstance(value, str):
        raise ValueError('explicit timestamp required')
    d = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if d.tzinfo is None:
        raise ValueError('timezone required')
    return d


def digest(value):
    return hashlib.sha256(
        json.dumps(
            value, ensure_ascii=False, sort_keys=True,
            separators=(',', ':'), allow_nan=False,
        ).encode('utf-8')
    ).hexdigest()


def public_url(value):
    u = urlparse(value)
    if (u.scheme != 'https' or not u.hostname or u.username or u.password
            or u.fragment or any(k.lower() in SENSITIVE for k, _ in parse_qsl(u.query))):
        raise ValueError('public credential-free HTTPS source required')


def number(value, *, integer=False):
    if (type(value) not in (int, float) or not math.isfinite(value) or value < 0
            or (integer and type(value) is not int)):
        raise ValueError('finite nonnegative football value required')


def safe_content(value, *, allow_business_key=False):
    if isinstance(value, dict):
        sensitive = SENSITIVE - {'key'} if allow_business_key else SENSITIVE
        if any(k.lower() in sensitive for k in value):
            raise ValueError('credential fields prohibited')
        for item in value.values():
            safe_content(item, allow_business_key=allow_business_key)
    elif isinstance(value, list):
        for item in value:
            safe_content(item, allow_business_key=allow_business_key)
    elif isinstance(value, str) and any(
        s in value.lower() for s in ('bearer ', 'api_key=', 'apikey=', 'access_token=')
    ):
        raise ValueError('credential-bearing text prohibited')


def normalize_host(value):
    """Normalize a URL or hostname (lowercase, strip whitespace and FQDN trailing dots)."""
    if not isinstance(value, str) or not value.strip():
        return ''
    raw = value.strip()
    try:
        parsed = urlparse(raw)
        host = parsed.hostname if parsed.scheme else raw.split('/', 1)[0].split(':', 1)[0]
    except ValueError:
        return ''
    return (host or '').strip().rstrip('.').casefold()


def is_espn_host(value):
    """Return True if value resolves to espn.com, espncdn.com, or any subdomain variant."""
    host = normalize_host(value)
    if not host:
        return False
    return any(host == dom or host.endswith('.' + dom) for dom in ESPN_FORBIDDEN_DOMAINS)


def is_certified_quote_host(value):
    """Positive allowlist check for certified upstream bookmaker quote source hosts."""
    host = normalize_host(value)
    if not host or is_espn_host(host):
        return False
    return host in CERTIFIED_QUOTE_SOURCE_HOSTS


def canonical_bookmaker(name):
    if isinstance(name, str):
        return BOOKMAKER_ALIASES.get(name.strip().casefold(), name)
    return name


def _scan_time_metadata(obj, reasons, *, skip_keys=()):
    """Recursively detect any proxy/inferred time flags or non-certified *time_basis* fields."""
    if isinstance(obj, dict):
        for key, val in obj.items():
            low_key = str(key).strip().casefold()
            if low_key in skip_keys:
                continue
            if any(tok in low_key for tok in ('time_basis', 'timestamp_basis', 'quote_time_source', 'price_time_source')):
                if not isinstance(val, str) or val.strip().casefold() not in CERTIFIED_QUOTE_TIME_BASES:
                    reasons.append('PROXY_OR_UNVERIFIED_QUOTE_TIME_BASIS')
            if ('inferred' in low_key or 'proxy' in low_key) and (
                val is True or (isinstance(val, str) and any(m in val.casefold() for m in PROXY_QUOTE_TIME_MARKERS))
            ):
                reasons.append('QUOTE_TIME_INFERRED_FROM_CAPTURE')
            if low_key == 'quote_time_verified' and val is False:
                reasons.append('PROXY_OR_UNVERIFIED_QUOTE_TIME_BASIS')
            if isinstance(val, (dict, list)):
                _scan_time_metadata(val, reasons, skip_keys=skip_keys)
    elif isinstance(obj, list):
        for item in obj:
            if isinstance(item, (dict, list)):
                _scan_time_metadata(item, reasons, skip_keys=skip_keys)


def has_proxy_time_metadata(obj):
    """Return True if obj contains any proxy/inferred/non-certified quote time metadata."""
    reasons = []
    _scan_time_metadata(obj, reasons, skip_keys=('quote_source_evidence', 'source_evidence', 'evidence'))
    return bool(reasons)


def _retained_quote_response(evidence, checksum):
    """Verify the original UTF-8 response bytes, or a canonical inline JSON object."""
    if not isinstance(evidence, dict):
        raise ValueError('missing retained quote source')
    if 'sha256' in evidence and evidence['sha256'] != checksum:
        raise ValueError('conflicting source checksums')
    if 'payload' in evidence:
        payload = evidence['payload']
        raw = (payload.encode('utf-8') if isinstance(payload, str) else json.dumps(
            payload, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False,
        ).encode('utf-8'))
    else:
        path = Path(evidence['file'])
        if not path.is_file():
            raise ValueError('quote evidence must be a retained file')
        raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != checksum:
        raise ValueError('raw quote source checksum mismatch')
    response = json.loads(raw)
    safe_content(response, allow_business_key=True)
    return response


def _infer_quote_rows(response, event_id):
    if not isinstance(response, dict):
        return
    if isinstance(response.get('data'), list):
        for entry in response['data']:
            if isinstance(entry, dict) and entry.get('event_id') == event_id:
                yield from _infer_quote_rows(entry.get('odds'), event_id)
    elif response.get('event_id') == event_id and response.get('stale') is False:
        for row in response.get('odds', []):
            if (isinstance(row, dict) and row.get('period') == 'full_time'
                    and row.get('format') == 'decimal' and row.get('status') == 'open'):
                market = row.get('market_type')
                yield (row, row.get('bookmaker'), '1x2' if market == 'h2h' else market,
                       row.get('line'), row.get('prices'), row.get('as_of'))


def _odds_api_quote_rows(response, event_id):
    events = response if isinstance(response, list) else [response]
    for event in events:
        if not isinstance(event, dict) or event.get('id') != event_id:
            continue
        for book in event.get('bookmakers', []):
            for row in book.get('markets', []):
                market = row.get('key')
                sides = {
                    'h2h': {event.get('home_team'): 'home', 'Draw': 'draw', event.get('away_team'): 'away'},
                    'totals': {'Over': 'over', 'Under': 'under'},
                    'spreads': {event.get('home_team'): 'home', event.get('away_team'): 'away'},
                }.get(market)
                outcomes = row.get('outcomes', [])
                if not sides or None in sides or len(outcomes) != len(sides) or {o.get('name') for o in outcomes} != set(sides):
                    continue
                prices = {sides[o['name']]: o.get('price') for o in outcomes}
                market = {'h2h': '1x2', 'spreads': 'asian_handicap'}.get(market, market)
                points = {o.get('point') for o in outcomes}
                line = next(iter(points)) if market == 'totals' and len(points) == 1 else None
                if market == 'asian_handicap':
                    by_side = {sides[o['name']]: o.get('point') for o in outcomes}
                    if type(by_side['home']) in (int, float) and by_side['away'] == -by_side['home']:
                        line = by_side['home']
                yield row, book.get('key'), market, line, prices, row.get('last_update')


def _source_confirms_quote(response, host, item, quoted):
    event_id = item.get('provider_match_id')
    book = canonical_bookmaker(item.get('bookmaker'))
    if not isinstance(event_id, str) or not event_id or not isinstance(book, str) or not book.strip():
        return False
    market = item.get('market')
    market = {'h2h': '1x2', 'asian_total': 'totals', 'standard_total': 'totals'}.get(market, market)
    prices = item.get('decimal_odds')
    if prices is None and market == 'totals':
        prices = {'over': item.get('over_odds'), 'under': item.get('under_odds')}
    source_rows = _infer_quote_rows if host == 'api.infersports.dev' else _odds_api_quote_rows
    for raw, source_book, source_market, line, source_prices, stamp in source_rows(response, event_id):
        name = canonical_bookmaker(source_book)
        if (not isinstance(name, str) or name.strip().casefold() != book.strip().casefold() or source_market != market
                or line != item.get('line') or prices != source_prices or has_proxy_time_metadata(raw)):
            continue
        try:
            if aware(stamp) == quoted:
                return True
        except (TypeError, ValueError):
            continue
    return False


def quote_time_authenticity(fixture, quote=None, *, require_quote_evidence=True):
    """Verify positive certified quote host allowlist and genuine upstream bookmaker quote_at."""
    reasons = []
    certified_hosts = set()
    if not isinstance(fixture, dict):
        return {'authentic': False, 'reasons': ['INVALID_FIXTURE_OBJECT'], 'certified_hosts': []}

    ignored = ('quote_source_evidence', 'source_evidence', 'evidence')
    _scan_time_metadata(fixture, reasons, skip_keys=ignored)
    if isinstance(fixture.get('source_url'), str) and is_espn_host(fixture['source_url']):
        reasons.append('ESPN_CAPTURE_TIME_PROXY_PROHIBITED')
    q = quote if isinstance(quote, dict) else (fixture.get('total_quote') if isinstance(fixture.get('total_quote'), dict) else None)
    if q is not None:
        _scan_time_metadata(q, reasons, skip_keys=ignored)

    quote_items = []
    if q is not None:
        quote_items.append(q)
    snaps = fixture.get('market_snapshots')
    if isinstance(snaps, list):
        for row in snaps:
            if isinstance(row, dict):
                quote_items.append(row)

    if not quote_items:
        if require_quote_evidence:
            reasons.append('MISSING_CERTIFIED_QUOTE_EVIDENCE')
    else:
        retained = fixture.get('quote_source_evidence')
        retained = retained if isinstance(retained, dict) else {}
        responses = {}
        for item in quote_items:
            if item.get('match_id') != fixture.get('match_id'):
                reasons.append('QUOTE_FIXTURE_ID_MISMATCH')
            url_val = item.get('source_url')
            host = None
            if not isinstance(url_val, str) or not url_val.strip():
                reasons.append('MISSING_QUOTE_SOURCE_URL')
            elif is_espn_host(url_val):
                reasons.append('ESPN_CAPTURE_TIME_PROXY_PROHIBITED')
            elif not is_certified_quote_host(url_val):
                reasons.append('UNCERTIFIED_QUOTE_SOURCE_HOST')
            else:
                try:
                    public_url(url_val)
                    host = normalize_host(url_val)
                    certified_hosts.add(host)
                except ValueError:
                    reasons.append('INVALID_CERTIFIED_QUOTE_SOURCE_URL')

            q_dt = None
            try:
                q_dt = aware(item.get('quoted_at'))
                c_dt = aware(item.get('query_time'))
                if q_dt > c_dt:
                    reasons.append('QUOTE_TIME_AFTER_CAPTURE_TIME')
                elif q_dt == c_dt:
                    reasons.append('QUOTE_TIME_EQUALS_CAPTURE_TIME')
                if c_dt > aware(fixture.get('cutoff_at')):
                    reasons.append('QUOTE_CAPTURE_AFTER_CUTOFF')
            except (TypeError, ValueError):
                reasons.append('MISSING_OR_INVALID_QUOTE_TIMESTAMP')

            item_basis = item.get('quote_time_basis')
            if not isinstance(item_basis, str) or not item_basis.strip():
                reasons.append('MISSING_POSITIVE_QUOTE_TIME_CREDENTIAL')
            elif item_basis.strip().casefold() not in CERTIFIED_QUOTE_TIME_BASES:
                reasons.append('PROXY_OR_UNVERIFIED_QUOTE_TIME_BASIS')

            if host is not None and q_dt is not None:
                proof = item.get('source_evidence', item.get('evidence'))
                checksum = item.get('source_sha256')
                if checksum is None and isinstance(proof, dict):
                    checksum = proof.get('sha256')
                if proof is None and isinstance(checksum, str):
                    proof = retained.get(checksum)
                if proof is None:
                    reasons.append('MISSING_RETAINED_QUOTE_SOURCE')
                    continue
                key = (checksum, id(proof))
                try:
                    _scan_time_metadata(proof, reasons, skip_keys=('payload',))
                    if 'url' in proof and proof['url'] != url_val:
                        raise ValueError('quote source URL disagrees with evidence')
                    if 'query_time' in proof and aware(proof['query_time']) != aware(item.get('query_time')):
                        raise ValueError('quote capture time disagrees with evidence')
                    if key not in responses:
                        responses[key] = _retained_quote_response(proof, checksum)
                    if not _source_confirms_quote(responses[key], host, item, q_dt):
                        reasons.append('QUOTE_TIME_NOT_IN_MATCHING_SOURCE_ROW')
                except (OSError, KeyError, TypeError, ValueError, AttributeError):
                    reasons.append('INVALID_RETAINED_QUOTE_SOURCE')

    dedup = list(dict.fromkeys(reasons))
    return {'authentic': not dedup, 'reasons': dedup, 'certified_hosts': sorted(certified_hosts)}


def quote_audit(fixture, max_age_seconds=3600):
    """Audit pre-match real two-sided total quote identity, line, prices, and freshness."""
    q = fixture.get('total_quote')
    reasons = []
    if not q:
        return {'eligible': False, 'reasons': ['NO_REAL_TOTAL_QUOTE']}
    try:
        line = q['line']
        if (q.get('verified') is not True or q.get('match_id') != fixture['match_id']
                or not q.get('bookmaker') or q.get('market') not in ('asian_total', 'standard_total')
                or type(line) not in (int, float) or not math.isfinite(line) or not 0 <= line <= 20
                or not float(line * 4).is_integer()
                or any(
                    type(q[k]) not in (int, float) or not math.isfinite(q[k]) or q[k] <= 1
                    for k in ('over_odds', 'under_odds')
                )):
            reasons.append('UNVERIFIED_IDENTITY_BOOK_LINE_OR_TWO_SIDED_PRICE')
        public_url(q['source_url'])
        if not aware(q['quoted_at']) <= aware(q['query_time']) <= aware(fixture['cutoff_at']):
            reasons.append('QUOTE_CAPTURE_CUTOFF_CONFLICT')
        if not 0 <= (aware(fixture['cutoff_at']) - aware(q['quoted_at'])).total_seconds() <= max_age_seconds:
            reasons.append('QUOTE_TOO_OLD_FOR_LOCKED_3600_SECOND_WINDOW')
    except (KeyError, TypeError, ValueError, AttributeError):
        reasons.append('MISSING_OR_INVALID_REAL_QUOTE_TIME')
    return {'eligible': not reasons, 'reasons': reasons, 'quote': q}


def validate(row, evidence_root, *, now=None):
    now = now or datetime.now(timezone.utc)
    safe_content(row)
    for k in ('provider', 'cohort', 'match_id', 'entity_id', 'field'):
        if not isinstance(row.get(k), str) or not row[k].strip():
            raise ValueError('explicit provider/competition/match/entity/field required')
    field = row['field']
    if field not in FIELDS or row.get('period') != 'regulation_90':
        raise ValueError('supported field and 90-minute scope required')
    observed = aware(row['observed_at'])
    event = aware(row['event_kickoff_at'])
    if observed > now:
        raise ValueError('future capture')
    for k in ('first_known_at', 'source_published_at'):
        if row.get(k) is not None and aware(row[k]) > observed:
            raise ValueError('source time later than capture')
    evidence = row['evidence']
    public_url(evidence['url'])
    if aware(evidence['query_time']) != observed:
        raise ValueError('observation/capture time mismatch')
    if evidence.get('identity_verified') is not True:
        raise ValueError('match and team identity must be reviewed')
    base = Path(evidence_root).resolve()
    relative = Path(evidence['file'])
    path = (base / relative).resolve()
    if relative.is_absolute() or not path.is_relative_to(base) or not path.is_file():
        raise ValueError('evidence must be a retained file inside evidence root')
    if hashlib.sha256(path.read_bytes()).hexdigest() != evidence['sha256']:
        raise ValueError('evidence checksum mismatch')
    value = row['value']
    if field in {'xg', 'xga', 'npxg', 'shots', 'shots_on_target', 'player_minutes'}:
        number(value, integer=field in {'shots', 'shots_on_target'})
        if row.get('event_status') != 'FT' or observed < event + timedelta(minutes=90):
            raise ValueError('completed historical performance required')
    if field in {'xg', 'xga', 'npxg'} and row.get('entity_side') not in {'home', 'away'}:
        raise ValueError('explicit home/away entity identity required')
    if field == 'xga':
        derived = row.get('derived_from', {})
        opposite = 'away' if row['entity_side'] == 'home' else 'home'
        if (derived.get('provider') != row['provider'] or derived.get('match_id') != row['match_id']
                or derived.get('field') != 'xg' or derived.get('side') != opposite):
            raise ValueError('xGA requires opposite-side xG from same provider and match')
    if field in {'player_minutes', 'player_availability'} and not row.get('player_id'):
        raise ValueError('player identity required')
    if field == 'player_availability':
        if value.get('status') not in {'reported_out', 'doubtful', 'available', 'unknown', 'confirmed_out'}:
            raise ValueError('explicit availability classification required')
        if value['status'] == 'confirmed_out' and evidence.get('source_tier') != 'L1':
            raise ValueError('confirmed absence requires reviewed official evidence')
    if field == 'market_quote':
        quoted = aware(value['quoted_at'])
        if quoted > observed or quoted >= event:
            raise ValueError('pre-match source quote time required')
        market = value.get('market')
        odds = value.get('odds') or {}
        if not value.get('bookmaker') or market not in {'h2h', 'totals', 'asian_handicap'}:
            raise ValueError('explicit bookmaker and market required')
        sides = (
            {'home', 'draw', 'away'} if market == 'h2h'
            else {'over', 'under'} if market == 'totals'
            else {'home', 'away'}
        )
        if set(odds) != sides:
            raise ValueError('complete same-market prices required')
        for v in odds.values():
            number(v)
            if v <= 1:
                raise ValueError('decimal odds must exceed one')
        if market != 'h2h':
            line = value.get('line')
            if type(line) not in (int, float) or not math.isfinite(line) or line * 4 != round(line * 4):
                raise ValueError('explicit quarter-goal market line required')
            if market == 'totals' and line < 0:
                raise ValueError('negative total line')
    return observed


def snapshot(rows, target, evidence_root, *, provider, last_n=3, lookback_days=90,
             market_max_age_seconds=60, availability_max_age_seconds=21600, now=None):
    now = now or datetime.now(timezone.utc)
    cutoff, kickoff = aware(target['cutoff_at']), aware(target['kickoff_at'])
    if not cutoff <= now < kickoff or not target.get('cohort') or not target.get('match_id'):
        raise ValueError('actual future fixture and current/past cutoff required')
    entities = {target['home_id'], target['away_id']}
    if len(entities) != 2 or any(not isinstance(x, str) or not x for x in entities):
        raise ValueError('two distinct explicit team identities required')
    ages = (market_max_age_seconds, availability_max_age_seconds)
    if (not isinstance(provider, str) or not provider.strip()
            or type(last_n) is not int or last_n < 1 or type(lookback_days) is not int
            or lookback_days < 1 or any(type(v) not in (int, float) or not math.isfinite(v) or v < 0 for v in ages)):
        raise ValueError('valid predeclared snapshot windows required')
    ids, latest, excluded = set(), {}, Counter()
    target_ids = {target['match_id'], *target.get('provider_match_ids', [])}
    for row in rows:
        observed = validate(row, evidence_root, now=now)
        rid = digest(row)
        if rid in ids:
            raise ValueError('duplicate observation; do not count duplicate feeds as evidence')
        ids.add(rid)
        if row['provider'] != provider or row['cohort'] != target['cohort']:
            excluded['provider_or_cohort_mismatch'] += 1
            continue
        if row['entity_id'] not in entities:
            excluded['other_entity'] += 1
            continue
        if observed > cutoff:
            excluded['captured_after_cutoff'] += 1
            continue
        event = aware(row['event_kickoff_at'])
        current = row['field'] in {'market_quote', 'player_availability'}
        if current:
            if row['match_id'] not in target_ids or event != kickoff:
                excluded['different_target_match'] += 1
                continue
            age = (cutoff - (aware(row['value']['quoted_at']) if row['field'] == 'market_quote' else observed)).total_seconds()
            limit = market_max_age_seconds if row['field'] == 'market_quote' else availability_max_age_seconds
            if age > limit:
                excluded['stale_current_evidence'] += 1
                continue
        elif row['match_id'] in target_ids or not kickoff - timedelta(days=lookback_days) <= event < cutoff:
            excluded['not_prior_history_in_window'] += 1
            continue
        market_key = tuple(row['value'].get(k) for k in ('bookmaker', 'market', 'line')) if row['field'] == 'market_quote' else ()
        key = (row['match_id'], row['entity_id'], row['field'], row.get('player_id'), row['period'], market_key)
        prior = latest.get(key)
        if prior and observed == aware(prior['observed_at']) and rid != digest(prior):
            raise ValueError('conflicting same-time observations; preserve for review')
        if prior is None or observed > aware(prior['observed_at']):
            latest[key] = row
    features = {}
    retained = []
    for entity in sorted(entities):
        fields = {}
        for field in sorted(FIELDS):
            group = [r for r in latest.values() if r['entity_id'] == entity and r['field'] == field]
            group.sort(key=lambda r: (aware(r['event_kickoff_at']), r['match_id']), reverse=True)
            if field not in {'market_quote', 'player_availability', 'player_minutes'}:
                group = group[:last_n]
            if not group:
                continue
            fields[field] = {'n': len(group), 'observation_sha256': [digest(r) for r in group]}
            if field not in {'market_quote', 'player_availability', 'player_minutes'}:
                fields[field]['mean'] = sum(r['value'] for r in group) / len(group)
                fields[field]['requested_n'] = last_n
            retained.extend(group)
        features[entity] = fields
    result = {
        'schema': 'WCPP-V2-FEATURE-SNAPSHOT-1', 'target': target,
        'provider': provider, 'created_at': now.isoformat(), 'features': features,
        'observations': retained, 'excluded': dict(excluded),
        'policy': {
            'last_n': last_n, 'lookback_days': lookback_days,
            'market_max_age_seconds': market_max_age_seconds,
            'availability_max_age_seconds': availability_max_age_seconds,
        },
        'claims': {
            'source_first_known_time_inferred': False,
            'historical_asof_certified': False,
            'new_model_trained': False,
            'active_model_changed': False,
        },
        'notice': 'Capture/hash/identity checks use supplied evidence. No publication time inferred; '
                  'freshly downloaded history is available only after capture. Small windows, missing '
                  'players and provider differences remain explicit. No prediction or learned impact.',
    }
    result['snapshot_sha256'] = digest(result)
    return result


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--observations', required=True)
    p.add_argument('--target', required=True)
    p.add_argument('--evidence-root', required=True)
    p.add_argument('--provider', required=True)
    p.add_argument('--out', required=True)
    a = p.parse_args()
    path = Path(a.out)
    if path.exists():
        raise FileExistsError(path)
    result = snapshot(
        json.loads(Path(a.observations).read_text(encoding='utf-8')),
        json.loads(Path(a.target).read_text(encoding='utf-8')),
        a.evidence_root,
        provider=a.provider,
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('x', encoding='utf-8') as f:
        json.dump(result, f, ensure_ascii=False, indent=2, allow_nan=False)
    print(json.dumps({
        'snapshot_sha256': result['snapshot_sha256'],
        'observations': len(result['observations']),
        'excluded': result['excluded'],
    }))


if __name__ == '__main__':
    main()
