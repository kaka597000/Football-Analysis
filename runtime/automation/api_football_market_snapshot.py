"""Bounded API-Football v3 pre-match odds collection with retained evidence.

This is a certified third market data channel (alongside The Odds API and
InferSports), not an active-model or staking change. Raw ``response[].update``
is the genuine upstream quote time (``provider_last_update``). Capture/fetch
timestamps never replace it, and the strict 1-hour freshness window is preserved.
"""
import argparse
from collections import Counter, defaultdict
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import stat
import time
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, build_opener

try:
    from runtime.automation.collection_status import classify_failure
    from runtime.automation.market_identity import scheduled_competition, team_match
    from runtime.automation.market_snapshot import (
        ADDITIONAL_ALIAS_REVIEWS,
        SCOPES as ODDS_API_SCOPES,
        _has_non_regular_marker,
        _phase_code,
        _phase_type,
        _resolve_event_stage,
        _season_text,
    )
    from runtime.data_sources.clients import NoRedirect
    from runtime.quote_contract import (
        API_FOOTBALL_HOST,
        COMPETITION_TO_API_FOOTBALL_LEAGUE_ID,
        KICKOFF_TIME_TOLERANCE,
        _api_football_entry_quote_rows,
        _api_football_event_id,
        _api_football_fixture_identity_key,
        _api_football_has_errors,
        _find_api_football_odds_entries,
        _normalize_api_football_round_stage,
        _stage_conflict,
        aware,
        canonical_bookmaker,
        capture_receipt_fields,
        digest,
        has_proxy_time_metadata,
        is_certified_quote_host,
        public_url,
        safe_content,
        snapshot,
        validate,
    )
except ModuleNotFoundError:
    from automation.collection_status import classify_failure
    from automation.market_identity import scheduled_competition, team_match
    from automation.market_snapshot import (
        ADDITIONAL_ALIAS_REVIEWS,
        SCOPES as ODDS_API_SCOPES,
        _has_non_regular_marker,
        _phase_code,
        _phase_type,
        _resolve_event_stage,
        _season_text,
    )
    from data_sources.clients import NoRedirect
    from quote_contract import (
        API_FOOTBALL_HOST,
        COMPETITION_TO_API_FOOTBALL_LEAGUE_ID,
        KICKOFF_TIME_TOLERANCE,
        _api_football_entry_quote_rows,
        _api_football_event_id,
        _api_football_fixture_identity_key,
        _api_football_has_errors,
        _find_api_football_odds_entries,
        _normalize_api_football_round_stage,
        _stage_conflict,
        aware,
        canonical_bookmaker,
        capture_receipt_fields,
        digest,
        has_proxy_time_metadata,
        is_certified_quote_host,
        public_url,
        safe_content,
        snapshot,
        validate,
    )

BASE = f'https://{API_FOOTBALL_HOST}'
ESPN_TEMPLATE = 'https://site.api.espn.com/apis/site/v2/sports/soccer/{competition}/scoreboard'
MAX_AGE_SECONDS = 3600
DEFAULT_REQUEST_INTERVAL_SECONDS = 10.0
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
SERVICE_STOP_HTTP_STATUSES = frozenset({401, 403, 429})
SHARP_BOOKMAKERS = frozenset({'pinnacle', 'betfair', 'betfair exchange', 'bet365'})

# Club competitions mapped to live-verified API-Football v3 league IDs.
SCOPES = {
    comp: lid
    for comp, lid in COMPETITION_TO_API_FOOTBALL_LEAGUE_ID.items()
    if comp != 'uefa.nations'
}


def _provider_alias_entries(competition):
    for review in ADDITIONAL_ALIAS_REVIEWS:
        if not isinstance(review, dict):
            continue
        providers = review.get('provider')
        if isinstance(providers, str):
            provider_set = {providers.strip().casefold()}
        elif isinstance(providers, (list, tuple)):
            provider_set = {str(p).strip().casefold() for p in providers}
        else:
            provider_set = set()
        if 'api-football' not in provider_set or review.get('cohort') != competition:
            continue
        reviewed_at = review.get('reviewed_at')
        for team in review.get('teams') or ():
            yield team, reviewed_at


def team_identity(team, provider_name, cutoff, competition):
    """Exact names plus strictly api-football-scoped reviewed aliases."""
    return team_match(team, provider_name, cutoff, _provider_alias_entries(competition))


def _resolve_club_stage(board, event, competition):
    if competition in ODDS_API_SCOPES:
        return _resolve_event_stage(board, event, competition)
    season = event.get('season') or {}
    if not isinstance(season, dict) or any(
        _has_non_regular_marker(season.get(k)) for k in ('name', 'abbreviation', 'slug', 'displayName')
    ):
        return None
    norm_slug = _season_text(season.get('slug'))
    ev_code, event_regular, veto = _phase_type(season.get('type'))
    if not norm_slug or veto:
        return None
    league_regular = False
    for league in board.get('leagues', []):
        if not isinstance(league, dict) or league.get('slug') != competition:
            continue
        lg_season = league.get('season') or {}
        if not isinstance(lg_season, dict):
            continue
        if any(_has_non_regular_marker(lg_season.get(k)) for k in ('name', 'abbreviation', 'slug', 'displayName')):
            return None
        lg_code, regular, lg_veto = _phase_type(lg_season.get('type'))
        if lg_veto or (ev_code is not None and lg_code is not None and ev_code != lg_code):
            return None
        if regular and ev_code is not None and ev_code == lg_code:
            league_regular = True
        for phase in lg_season.get('types') or ():
            code, p_regular, p_veto = _phase_type(phase)
            if ev_code is not None and (code == ev_code or (isinstance(phase, dict) and _phase_code(phase.get('id')) == ev_code)):
                if p_veto:
                    return None
                league_regular |= p_regular
    if not (event_regular or league_regular):
        return None
    return 'regular' if ('regular' in norm_slug or event_regular or league_regular) else None


def read_evidence(root, meta, *, cutoff, expected):
    """Verify local retained regular file, canonical source URL, checksum, and capture cutoff."""
    safe_content(meta)
    public_url(meta['url'])
    url = urlsplit(meta['url'])
    if url.scheme + '://' + url.netloc + url.path.rstrip('/') != expected.rstrip('/'):
        raise ValueError('unexpected evidence endpoint')
    relative = Path(meta['file'])
    path = (Path(root) / relative).resolve()
    if relative.is_absolute() or not path.is_relative_to(Path(root).resolve()):
        raise ValueError('evidence outside retained root')
    if not stat.S_ISREG(path.stat().st_mode):
        raise ValueError('evidence path must be a regular file')
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != meta['sha256']:
        raise ValueError('source evidence checksum mismatch')
    if aware(meta['captured_at']) > aware(cutoff):
        raise ValueError('source capture after cutoff')
    if meta.get('requested_at') and aware(meta['requested_at']) > aware(meta['captured_at']):
        raise ValueError('request after capture')
    parsed = json.loads(raw.decode('utf-8'))
    safe_content(parsed, allow_business_key=True)
    return parsed


def eligible_targets(board, *, competition, cutoff, now):
    if not any(isinstance(x, dict) and x.get('slug') == competition for x in board.get('leagues', [])):
        raise ValueError('independent ESPN scoreboard identity required')
    eligible, excluded = [], Counter()
    ids = Counter(str(e.get('id')) for e in board.get('events', []) if isinstance(e, dict))
    for event in board.get('events', []):
        if not isinstance(event, dict):
            excluded['unverified_target_identity_or_phase'] += 1
            continue
        try:
            eid = str(event['id'])
            status = (event.get('status') or {}).get('type') or {}
            if (ids[eid] != 1 or status.get('state') != 'pre'
                    or status.get('completed') is not False or aware(event['date']) <= now):
                raise ValueError('not unique future scheduled fixture')
            stage = _resolve_club_stage(board, event, competition)
            if not stage:
                raise ValueError('unverified competition stage')
            _, sides = scheduled_competition(event)
            target = {
                'match_id': 'espn:' + eid,
                'competition': competition,
                'cohort': competition,
                'stage': stage,
                'home_id': 'espn:' + sides['home']['id'],
                'away_id': 'espn:' + sides['away']['id'],
                'kickoff_at': event['date'],
                'cutoff_at': cutoff,
            }
            eligible.append((target, sides))
        except (AttributeError, KeyError, TypeError, ValueError):
            excluded['unverified_target_identity_or_phase'] += 1
    return eligible, excluded


def _read_fixture_pages(root, events_meta, cutoff):
    pages = [events_meta] if isinstance(events_meta, dict) else list(events_meta)
    fixtures, evidence = [], {}
    for meta in pages:
        parsed = read_evidence(root, meta, cutoff=cutoff, expected=BASE + '/fixtures')
        if _api_football_has_errors(parsed) or not isinstance(parsed.get('response'), list):
            raise ValueError('invalid API-Football fixtures response')
        for entry in parsed['response']:
            if not isinstance(entry, dict) or not isinstance(entry.get('fixture'), dict):
                continue
            fid = _api_football_event_id(entry['fixture'].get('id'))
            if fid is not None:
                fixtures.append((fid, entry))
                evidence[fid] = meta
    return fixtures, evidence


def matched_fixtures(fixtures, target, sides, *, league_id, cutoff):
    found = []
    id_counts = Counter(fid for fid, _ in fixtures)
    id_keys = defaultdict(set)
    for fid, entry in fixtures:
        id_keys[fid].add(_api_football_fixture_identity_key(entry))
    for fid, entry in fixtures:
        try:
            if id_counts[fid] != 1 and len(id_keys[fid]) > 1:
                continue
            lg = entry.get('league')
            fx = entry.get('fixture')
            tm = entry.get('teams')
            if not (isinstance(lg, dict) and isinstance(fx, dict) and isinstance(tm, dict)):
                continue
            if lg.get('id') != league_id or isinstance(lg.get('id'), bool):
                continue
            fx_status = fx.get('status') if isinstance(fx.get('status'), dict) else {}
            raw_short = fx_status.get('short')
            if not isinstance(raw_short, str) or raw_short.strip().upper() != 'NS':
                continue
            if abs(aware(fx['date']) - aware(target['kickoff_at'])) > KICKOFF_TIME_TOLERANCE:
                continue
            raw_stage, _ = _normalize_api_football_round_stage(lg.get('round'))
            if _stage_conflict(target['stage'], raw_stage):
                continue
            home_name = (tm.get('home') or {}).get('name')
            away_name = (tm.get('away') or {}).get('name')
            if not (isinstance(home_name, str) and isinstance(away_name, str)):
                continue
            h_match = team_identity(sides['home'], home_name, cutoff, target['competition'])
            a_match = team_identity(sides['away'], away_name, cutoff, target['competition'])
            if h_match is not None and a_match is not None:
                found.append((fid, entry))
        except (KeyError, TypeError, ValueError):
            continue
    # Deduplicate identical copies of the same fixture ID across pages.
    unique = {}
    for fid, entry in found:
        unique.setdefault(fid, entry)
    return list(unique.items())


def _select_main_total_line(lines):
    """Deterministically pick the most balanced complete Over/Under line per bookmaker."""
    return min(
        lines,
        key=lambda item: (abs(item[1]['over'] - item[1]['under']), abs(item[0] - 2.5), item[0]),
    )


def _validate_market_max_age_seconds(market_max_age_seconds):
    """Require a positive integer market_max_age_seconds within MAX_AGE_SECONDS (3600)."""
    if type(market_max_age_seconds) is not int or not 1 <= market_max_age_seconds <= MAX_AGE_SECONDS:
        raise ValueError(f'market_max_age_seconds must be an int in [1, {MAX_AGE_SECONDS}]')


def _has_unique_bound_odds_entry(parsed_odds, fid):
    """Return True iff /odds response has exactly one entry bound to fid (non-bool)."""
    target_fid = _api_football_event_id(fid)
    if target_fid is None or not isinstance(parsed_odds, dict):
        return False
    if parsed_odds.get('get') not in (None, 'odds'):
        return False
    entries = parsed_odds.get('response')
    if not isinstance(entries, list) or len(entries) != 1:
        return False
    entry = entries[0]
    if not isinstance(entry, dict) or not isinstance(entry.get('fixture'), dict):
        return False
    return _api_football_event_id(entry['fixture'].get('id')) == target_fid


def build(root, events_meta, odds_meta, identity_meta, *, competition, cutoff, now=None,
          market_max_age_seconds=MAX_AGE_SECONDS):
    """Build a verified WCPP-MARKET-CHANNEL-1 payload from retained API-Football files."""
    if competition not in SCOPES:
        raise ValueError(f'unsupported competition: {competition}')
    _validate_market_max_age_seconds(market_max_age_seconds)
    now = now or datetime.now(timezone.utc)
    if aware(cutoff) > now:
        raise ValueError('future cutoff')
    league_id = SCOPES[competition]
    expected_espn = ESPN_TEMPLATE.format(competition=competition)
    board = read_evidence(root, identity_meta, cutoff=cutoff, expected=expected_espn)
    fixtures, fixture_evidence = _read_fixture_pages(root, events_meta, cutoff)
    eligible, excluded = eligible_targets(board, competition=competition, cutoff=cutoff, now=now)

    odds_by_fixture = defaultdict(list)
    odds_list = [odds_meta] if isinstance(odds_meta, dict) else list(odds_meta)
    for meta in odds_list:
        response = read_evidence(root, meta, cutoff=cutoff, expected=BASE + '/odds')
        if _api_football_has_errors(response):
            excluded['provider_api_error_response'] += 1
            continue
        for entry in response.get('response') or ():
            if not isinstance(entry, dict) or not isinstance(entry.get('fixture'), dict):
                continue
            fid = _api_football_event_id(entry['fixture'].get('id'))
            if fid is not None:
                odds_by_fixture[fid].append((response, entry, meta))

    snapshots, mappings = [], []
    for target, sides in eligible:
        matches = matched_fixtures(fixtures, target, sides, league_id=league_id, cutoff=cutoff)
        if len(matches) != 1:
            excluded['missing_or_ambiguous_provider_identity'] += 1
            continue
        fid, fx_entry = matches[0]
        source_meta = fixture_evidence[fid]
        responses = odds_by_fixture.get(fid, [])
        if len(responses) != 1:
            excluded['missing_or_ambiguous_odds_response'] += 1
            continue
        raw_response, odds_entry, meta = responses[0]
        if len(_find_api_football_odds_entries(raw_response, fid)) != 1:
            excluded['missing_or_ambiguous_odds_response'] += 1
            continue
        o_lg = odds_entry.get('league')
        o_fx = odds_entry.get('fixture')
        if (isinstance(o_lg, dict) and o_lg.get('id') is not None and o_lg.get('id') != league_id):
            excluded['provider_league_mismatch'] += 1
            continue
        if isinstance(o_fx, dict) and o_fx.get('date') is not None:
            try:
                if aware(o_fx['date']) != aware(fx_entry['fixture']['date']):
                    excluded['provider_kickoff_mismatch'] += 1
                    continue
            except (TypeError, ValueError):
                excluded['provider_kickoff_mismatch'] += 1
                continue

        h2h_by_book = defaultdict(list)
        totals_by_book = defaultdict(list)
        for bet, book_name, market, line, prices, stamp in _api_football_entry_quote_rows(odds_entry):
            if has_proxy_time_metadata(bet):
                excluded['proxy_or_inferred_quote_time'] += 1
                continue
            bk_norm = canonical_bookmaker(book_name).strip().casefold()
            if market == '1x2':
                h2h_by_book[bk_norm].append((book_name, prices, stamp))
            elif market == 'totals':
                totals_by_book[bk_norm].append((line, prices, book_name, stamp))

        rows = []
        for bk_norm, items in sorted(h2h_by_book.items()):
            if len(items) != 1:
                excluded['conflicting_market_group'] += 1
                continue
            book_name, prices, stamp = items[0]
            value = {
                'bookmaker': bk_norm,
                'market': 'h2h',
                'odds': prices,
                'quoted_at': stamp,
            }
            if is_certified_quote_host(str(meta.get('url', ''))):
                value['quote_time_basis'] = 'provider_last_update'
            row = {
                'provider': 'api-football',
                'cohort': target['cohort'],
                'match_id': target['match_id'],
                'entity_id': target['home_id'],
                'field': 'market_quote',
                'period': 'regulation_90',
                'event_kickoff_at': target['kickoff_at'],
                'observed_at': meta['captured_at'],
                'provider_match_id': fid,
                'value': value,
                'identity_evidence': identity_meta,
                'provider_event_evidence': source_meta,
                'evidence': {
                    'file': meta['file'],
                    'sha256': meta['sha256'],
                    'url': meta['url'],
                    'query_time': meta['captured_at'],
                    'identity_verified': True,
                    'capture_receipt': capture_receipt_fields(meta),
                },
            }
            try:
                validate(row, root, now=now)
            except (ValueError, KeyError, TypeError):
                excluded['invalid_quote_or_timestamp'] += 1
                continue
            rows.append(row)

        for bk_norm, items in sorted(totals_by_book.items()):
            line, prices, book_name, stamp = _select_main_total_line(items)
            value = {
                'bookmaker': bk_norm,
                'market': 'totals',
                'line': line,
                'odds': prices,
                'quoted_at': stamp,
            }
            if is_certified_quote_host(str(meta.get('url', ''))):
                value['quote_time_basis'] = 'provider_last_update'
            row = {
                'provider': 'api-football',
                'cohort': target['cohort'],
                'match_id': target['match_id'],
                'entity_id': target['home_id'],
                'field': 'market_quote',
                'period': 'regulation_90',
                'event_kickoff_at': target['kickoff_at'],
                'observed_at': meta['captured_at'],
                'provider_match_id': fid,
                'value': value,
                'identity_evidence': identity_meta,
                'provider_event_evidence': source_meta,
                'evidence': {
                    'file': meta['file'],
                    'sha256': meta['sha256'],
                    'url': meta['url'],
                    'query_time': meta['captured_at'],
                    'identity_verified': True,
                },
            }
            try:
                validate(row, root, now=now)
            except (ValueError, KeyError, TypeError):
                excluded['invalid_quote_or_timestamp'] += 1
                continue
            rows.append(row)

        snap = snapshot(rows, target, root, provider='api-football',
                        market_max_age_seconds=market_max_age_seconds, now=now)
        snapshots.append(snap)
        mappings.append({
            'match_id': target['match_id'],
            'provider_match_id': fid,
            'provider_league': fx_entry.get('league'),
            'cohort': target['cohort'],
            'identity_evidence_sha256': identity_meta['sha256'],
            'provider_event_evidence_sha256': source_meta['sha256'],
        })

    count = sum(len(s['observations']) for s in snapshots)
    covered = sum(bool(s['observations']) for s in snapshots)
    sharp_present = sorted({
        str(row['value']['bookmaker']).strip().casefold()
        for s in snapshots
        for row in s['observations']
        if row.get('field') == 'market_quote'
        and str(row['value'].get('bookmaker', '')).strip().casefold() in SHARP_BOOKMAKERS
    })
    return {
        'schema': 'WCPP-MARKET-CHANNEL-1',
        'status': 'VALIDATED',
        'created_at': now.isoformat(),
        'provider': 'api-football',
        'competition': competition,
        'league_id': league_id,
        'market_model_ready': count > 0,
        'verified_quote_count': count,
        'eligible_fixture_count': len(eligible),
        'covered_fixture_count': covered,
        'coverage': covered / len(eligible) if eligible else None,
        'market_max_age_seconds': market_max_age_seconds,
        'sharp_books_present': sharp_present,
        'excluded': dict(excluded),
        'identity_mappings': mappings,
        'snapshots': snapshots,
        'quote_time_inferred_from_capture': False,
        'tls_verification_disabled': False,
        'active_model_changed': False,
    }


def fetch(url, path, *, credential=None):
    """Fixed HTTPS hosts, verified default TLS, no redirects, header-only credential."""
    public_url(url)
    parsed = urlsplit(url)
    is_af = parsed.netloc == API_FOOTBALL_HOST and parsed.path.rstrip('/') in ('/fixtures', '/odds')
    is_espn = parsed.netloc == 'site.api.espn.com' and parsed.path.startswith('/apis/site/v2/sports/soccer/')
    if not (is_af or (is_espn and not credential)):
        raise ValueError('unapproved collection endpoint')
    headers = {'Accept': 'application/json', 'User-Agent': 'Mozilla/5.0'}
    if credential:
        headers['x-apisports-key'] = credential
    requested = datetime.now(timezone.utc).isoformat()
    with build_opener(NoRedirect()).open(Request(url, headers=headers), timeout=20) as response:
        body = response.read(MAX_RESPONSE_BYTES + 1)
    if len(body) > MAX_RESPONSE_BYTES or (credential and credential.encode() in body):
        raise ValueError('unsafe or oversized response')
    safe_content(json.loads(body.decode('utf-8')), allow_business_key=True)
    captured = datetime.now(timezone.utc).isoformat()
    with Path(path).open('xb') as handle:
        handle.write(body)
    return {
        'file': Path(path).name,
        'sha256': hashlib.sha256(body).hexdigest(),
        'url': url,
        'requested_at': requested,
        'captured_at': captured,
    }


def write(path, value):
    with Path(path).open('x', encoding='utf-8') as handle:
        json.dump(value, handle, ensure_ascii=False, indent=2, allow_nan=False)


def collect(out, *, competition='eng.1', date=None, season=None, max_events=25,
            market_max_age_seconds=MAX_AGE_SECONDS,
            request_interval_seconds=DEFAULT_REQUEST_INTERVAL_SECONDS):
    """Collect ESPN scoreboard + API-Football fixtures & pre-match odds with circuit breaking."""
    if competition not in SCOPES:
        raise ValueError(f'unsupported competition: {competition}')
    if type(max_events) is not int or not 1 <= max_events <= 50:
        raise ValueError('bounded max_events required')
    _validate_market_max_age_seconds(market_max_age_seconds)
    if (isinstance(request_interval_seconds, bool)
            or not isinstance(request_interval_seconds, (int, float))
            or not math.isfinite(request_interval_seconds)
            or request_interval_seconds < 0):
        raise ValueError('non-negative request_interval_seconds required')
    day = date or datetime.now(timezone.utc).strftime('%Y%m%d')
    provider_day = datetime.strptime(day, '%Y%m%d').strftime('%Y-%m-%d')
    out = Path(out)
    out.mkdir(parents=True, exist_ok=False)

    credential = os.environ.get('WCPP_API_FOOTBALL_KEY') or os.environ.get('APIFOOTBALL')
    if not credential:
        result = {
            'schema': 'WCPP-MARKET-CHANNEL-1',
            'status': 'MISSING_CREDENTIAL',
            'provider': 'api-football',
            'competition': competition,
            'market_model_ready': False,
            'verified_quote_count': 0,
            'active_model_changed': False,
        }
        write(out / 'market-channel.json', result)
        return result

    league_id = SCOPES[competition]
    metadata = {}
    requests = 0
    try:
        espn_url = f"{ESPN_TEMPLATE.format(competition=competition)}?dates={day}&limit=1000"
        identity_meta = fetch(espn_url, out / 'identity.json')
        metadata['identity'] = identity_meta
        now = datetime.now(timezone.utc)
        board = read_evidence(out, identity_meta, cutoff=now.isoformat(),
                              expected=ESPN_TEMPLATE.format(competition=competition))
        eligible, _ = eligible_targets(board, competition=competition, cutoff=now.isoformat(), now=now)
        if not eligible:
            write(out / 'source-metadata.json', metadata)
            result = {
                'schema': 'WCPP-MARKET-CHANNEL-1',
                'status': 'NO_ELIGIBLE_FIXTURES',
                'created_at': now.isoformat(),
                'provider': 'api-football',
                'competition': competition,
                'league_id': league_id,
                'market_model_ready': False,
                'verified_quote_count': 0,
                'eligible_fixture_count': 0,
                'covered_fixture_count': 0,
                'requests': 0,
                'active_model_changed': False,
            }
            write(out / 'market-channel.json', result)
            return result

        params = {'date': provider_day}
        if season is not None:
            params['league'] = league_id
            params['season'] = int(season)
        events_url = f"{BASE}/fixtures?{urlencode(params)}"
        requests += 1
        events_meta = fetch(events_url, out / 'events.json', credential=credential)
        metadata['events'] = events_meta
        events_parsed = json.loads((out / 'events.json').read_text(encoding='utf-8'))
        if _api_football_has_errors(events_parsed):
            write(out / 'source-metadata.json', metadata)
            result = {
                'schema': 'WCPP-MARKET-CHANNEL-1',
                'status': 'STOPPED_UPSTREAM_LIMIT',
                'provider': 'api-football',
                'competition': competition,
                'stopped_reason': 'API_FOOTBALL_ERRORS_PAYLOAD',
                'requests': requests,
                'market_model_ready': False,
                'verified_quote_count': 0,
                'active_model_changed': False,
            }
            write(out / 'market-channel.json', result)
            return result

        fixtures, _ = _read_fixture_pages(out, events_meta, cutoff=datetime.now(timezone.utc).isoformat())
        odds_metas = []
        stopped_reason = None
        seen_fids = set()
        for target, sides in eligible:
            matches = matched_fixtures(fixtures, target, sides, league_id=league_id, cutoff=now.isoformat())
            if len(matches) != 1:
                continue
            fid = matches[0][0]
            if fid in seen_fids or len(seen_fids) >= max_events:
                continue
            seen_fids.add(fid)
            if request_interval_seconds > 0 and requests > 0:
                time.sleep(request_interval_seconds)
            odds_url = f"{BASE}/odds?{urlencode({'fixture': fid})}"
            requests += 1
            try:
                ometa = fetch(odds_url, out / f'odds-{fid}.json', credential=credential)
            except Exception as exc:
                failure = classify_failure(exc)
                if failure.get('http_status') in SERVICE_STOP_HTTP_STATUSES:
                    stopped_reason = f"API_FOOTBALL_HTTP_{failure['http_status']}"
                    break
                raise
            parsed_odds = json.loads((out / f'odds-{fid}.json').read_text(encoding='utf-8'))
            if _api_football_has_errors(parsed_odds):
                stopped_reason = 'API_FOOTBALL_ERRORS_PAYLOAD'
                break
            if (isinstance(parsed_odds, dict)
                    and parsed_odds.get('get') in (None, 'odds')
                    and isinstance(parsed_odds.get('response'), list)
                    and len(parsed_odds['response']) == 0):
                odds_metas.append(ometa)
                continue
            if not _has_unique_bound_odds_entry(parsed_odds, fid):
                stopped_reason = 'API_FOOTBALL_UNBOUND_ODDS_RESPONSE'
                break
            odds_metas.append(ometa)

        metadata['odds'] = odds_metas
        write(out / 'source-metadata.json', metadata)
        cutoff_now = datetime.now(timezone.utc)
        result = build(
            out, events_meta, odds_metas, identity_meta,
            competition=competition, cutoff=cutoff_now.isoformat(), now=cutoff_now,
            market_max_age_seconds=market_max_age_seconds,
        )
        result['requests'] = requests
        if stopped_reason:
            result['status'] = 'STOPPED_UPSTREAM_LIMIT'
            result['stopped_reason'] = stopped_reason
        write(out / 'market-channel.json', result)
        return result
    except Exception as exc:
        failure = classify_failure(exc)
        if metadata:
            write(out / 'source-metadata.json', metadata)
        http_status = failure.get('http_status')
        result = {
            'schema': 'WCPP-MARKET-CHANNEL-1',
            'status': 'STOPPED_UPSTREAM_LIMIT' if http_status in SERVICE_STOP_HTTP_STATUSES else 'COLLECTION_FAILED',
            'provider': 'api-football',
            'competition': competition,
            'requests': requests,
            'failure': failure,
            'market_model_ready': False,
            'verified_quote_count': 0,
            'active_model_changed': False,
        }
        if http_status in SERVICE_STOP_HTTP_STATUSES:
            result['stopped_reason'] = f'API_FOOTBALL_HTTP_{http_status}'
        write(out / 'market-channel.json', result)
        return result


def build_arg_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', required=True)
    parser.add_argument('--competition', choices=sorted(SCOPES), default='eng.1')
    parser.add_argument('--date', help='UTC scoreboard day in YYYYMMDD format')
    parser.add_argument('--season', type=int, default=None,
                        help='Optional API-Football season year (when omitted, queries /fixtures?date=YYYY-MM-DD)')
    parser.add_argument('--max-events', type=int, default=25)
    parser.add_argument('--market-max-age-seconds', type=int, default=MAX_AGE_SECONDS)
    parser.add_argument('--request-interval-seconds', type=float, default=DEFAULT_REQUEST_INTERVAL_SECONDS)
    return parser


if __name__ == '__main__':
    args = build_arg_parser().parse_args()
    out_result = collect(
        args.out,
        competition=args.competition,
        date=args.date,
        season=args.season,
        max_events=args.max_events,
        market_max_age_seconds=args.market_max_age_seconds,
        request_interval_seconds=args.request_interval_seconds,
    )
    print(json.dumps({k: v for k, v in out_result.items() if k not in {'snapshots', 'identity_mappings'}},
                     ensure_ascii=False))
