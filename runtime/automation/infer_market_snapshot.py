"""Bounded InferSports multi-league odds collection; evidence preparation, not model promotion.

Supports independently matched UEFA Nations League league-phase fixtures as well as
live-verified club competitions in ``INFER_LEAGUE_MAP``. Raw row ``as_of`` is the
quote time. Response/capture timestamps never replace it. The one-hour window matches
the existing forward quote audit and is retained in every snapshot; callers can still
require a stricter window downstream.
"""
import argparse
from collections import Counter, defaultdict
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import time
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

try:
    from runtime.automation.api_football_market_snapshot import _resolve_club_stage
    from runtime.automation.collection_status import classify_failure
    from runtime.automation.market_identity import scheduled_competition, team_match
    from runtime.automation.market_snapshot import (
        ADDITIONAL_ALIAS_REVIEWS,
        _is_regular_season_event,
    )
    from runtime.quote_contract import (
        INFER_LEAGUE_MAP,
        KICKOFF_TIME_TOLERANCE,
        aware,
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
    from automation.api_football_market_snapshot import _resolve_club_stage
    from automation.collection_status import classify_failure
    from automation.market_identity import scheduled_competition, team_match
    from automation.market_snapshot import (
        ADDITIONAL_ALIAS_REVIEWS,
        _is_regular_season_event,
    )
    from quote_contract import (
        INFER_LEAGUE_MAP,
        KICKOFF_TIME_TOLERANCE,
        aware,
        capture_receipt_fields,
        digest,
        has_proxy_time_metadata,
        is_certified_quote_host,
        public_url,
        safe_content,
        snapshot,
        validate,
    )

BASE = 'https://api.infersports.dev'
ESPN_TEMPLATE = 'https://site.api.espn.com/apis/site/v2/sports/soccer/{competition}/scoreboard'
ESPN = ESPN_TEMPLATE.format(competition='uefa.nations')
MAX_AGE_SECONDS = 3600
MAX_RESPONSE_BYTES = 4 * 1024 * 1024
# These IDs/names were observed together, not inferred from a league-name search.
LEAGUES = {'lg_BEJAVP29': ('UEFANLA', 'A'), 'lg_4GXKQVPJ': ('UEFANLB', 'B'),
           'lg_FDN4KCTA': ('UEFANLC', 'C')}
CLUB_SCOPES = {
    comp: (lid, lname)
    for lid, (comp, lname, _grade) in INFER_LEAGUE_MAP.items()
    if comp != 'uefa.nations'
}
SCOPES = {'uefa.nations': None, **CLUB_SCOPES}
SHARP_BOOKMAKERS = frozenset({'pinnacle', 'betfair', 'betfair exchange', 'bet365'})
BOOKMAKERS = frozenset({'crown', 'hkjc', 'm8bet', 'macau', 'nova88', 'sbobet'}) | SHARP_BOOKMAKERS
SUPPORTED_MARKETS = {'totals': 'totals', 'h2h': 'h2h', '1x2': 'h2h'}
ALIAS_REVIEW = {'version': 'infer-nations-turkey-20261112-1',
                'reviewed_at': '2026-11-12T13:43:21.438909+00:00',
                'espn_id': '465', 'espn_name': 'Türkiye', 'provider_name': 'Turkey'}
ALIAS_REVIEWS = (ALIAS_REVIEW, *json.loads((Path(__file__).resolve().parents[2]
    / 'configs' / 'infer-nations-alias-reviews.json').read_text(encoding='utf-8')))


def _validate_market_max_age_seconds(market_max_age_seconds):
    if type(market_max_age_seconds) is not int or not 1 <= market_max_age_seconds <= MAX_AGE_SECONDS:
        raise ValueError(f'market_max_age_seconds must be an int in [1, {MAX_AGE_SECONDS}]')


def _club_alias_rules(competition):
    """Yield (rule_dict_with_meta, reviewed_at) strictly scoped to infersports + competition."""
    for review in ADDITIONAL_ALIAS_REVIEWS:
        if not isinstance(review, dict):
            continue
        raw_prov = review.get('provider')
        if isinstance(raw_prov, str):
            provs = {raw_prov.strip().casefold()}
        elif isinstance(raw_prov, (list, tuple, set, frozenset)):
            provs = {str(p).strip().casefold() for p in raw_prov if isinstance(p, str) and p.strip()}
        else:
            provs = set()
        if 'infersports' not in provs or review.get('cohort') != competition:
            continue
        reviewed_at = review.get('reviewed_at')
        version = review.get('version')
        for team in review.get('teams') or ():
            if not isinstance(team, dict):
                continue
            enriched = dict(team, version=version, reviewed_at=reviewed_at, cohort=competition)
            yield enriched, reviewed_at


def _alias_entries(competition):
    if competition == 'uefa.nations':
        return ((r, r['reviewed_at']) for r in ALIAS_REVIEWS)
    return _club_alias_rules(competition)


def team_identity(team, name, cutoff, competition='uefa.nations'):
    """Exact names, plus reviewed aliases bound to the ESPN ID and competition."""
    return team_match(team, name, cutoff, _alias_entries(competition)) is not None


def read_evidence(root, meta, *, cutoff, expected):
    """Verify local raw bytes, safe canonical source and actual capture cutoff."""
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
    return json.loads(raw)


def eligible_targets(board, *, cutoff, now, fixtures=None, competition='uefa.nations'):
    if competition not in SCOPES:
        raise ValueError(f'unsupported competition: {competition}')
    if not any(isinstance(x, dict) and x.get('slug') == competition for x in board.get('leagues', [])):
        raise ValueError(f'{competition} independent identity required')
    selected = None
    if fixtures is not None:
        selected = {f['match_id']: f for f in fixtures}
        if len(selected) != len(fixtures):
            raise ValueError('duplicate requested fixture')
    eligible, excluded = [], Counter()
    ids = Counter(str(e.get('id')) for e in board.get('events', []) if isinstance(e, dict))
    for event in board.get('events', []):
        if not isinstance(event, dict):
            excluded['unverified_target_identity_or_phase'] += 1
            continue
        mid = 'espn:' + str(event.get('id', ''))
        if selected is not None and mid not in selected:
            continue
        try:
            status = event.get('status', {}).get('type', {})
            if (ids[str(event['id'])] != 1 or status.get('state') != 'pre'
                    or status.get('completed') is not False or aware(event['date']) <= now):
                raise ValueError('not unique future scheduled fixture')
            if competition == 'uefa.nations':
                if not _is_regular_season_event(board, event, 'uefa.nations'):
                    raise ValueError('unverified phase')
                comp_obj, sides = scheduled_competition(event)
                group = re.fullmatch(r'Group ([ABC][1-4]|D[12])', comp_obj.get('group', {}).get('name', ''))
                if not group:
                    raise ValueError('unverified grade')
                grade = group[1][0]
                target = {'match_id': mid, 'competition': 'uefa.nations',
                          'cohort': f'uefa.nations:{grade}:league-phase', 'stage': 'league-phase',
                          'home_id': 'espn:' + sides['home']['id'],
                          'away_id': 'espn:' + sides['away']['id'],
                          'kickoff_at': event['date'], 'cutoff_at': cutoff}
            else:
                stage = _resolve_club_stage(board, event, competition)
                if not stage:
                    raise ValueError('unverified phase')
                _, sides = scheduled_competition(event)
                grade = None
                target = {'match_id': mid, 'competition': competition,
                          'cohort': competition, 'stage': stage,
                          'home_id': 'espn:' + sides['home']['id'],
                          'away_id': 'espn:' + sides['away']['id'],
                          'kickoff_at': event['date'], 'cutoff_at': cutoff}
            if selected is not None:
                f = selected[mid]
                for field in ('competition', 'cohort', 'stage'):
                    if f.get(field) != target[field]:
                        raise ValueError('requested fixture identity mismatch')
                for side in ('home', 'away'):
                    if f.get(side + '_id', f.get(side)) != target[side + '_id']:
                        raise ValueError('requested team identity mismatch')
                if aware(f['kickoff_at']) != aware(target['kickoff_at']):
                    raise ValueError('requested kickoff mismatch')
            eligible.append((target, sides, grade))
        except (AttributeError, KeyError, TypeError, ValueError):
            excluded['unverified_target_identity_or_phase'] += 1
    if selected is not None:
        excluded['requested_fixture_absent_from_identity'] += len(set(selected) - {
            'espn:' + str(e.get('id', '')) for e in board.get('events', []) if isinstance(e, dict)})
    return eligible, excluded


def matched_events(events, target, sides, grade, cutoff, competition='uefa.nations'):
    found = []
    ids = Counter(e.get('id') for e in events if isinstance(e, dict))
    for event in events:
        if not isinstance(event, dict):
            continue
        try:
            league = event['league']
            if ids[event['id']] != 1 or event.get('sport') != 'football' or event.get('status') != 'scheduled':
                continue
            if competition == 'uefa.nations':
                if (LEAGUES.get(league['id']) != (league['name'], grade)
                        or aware(event['scheduled_at']) != aware(target['kickoff_at'])):
                    continue
            else:
                if ((league.get('id'), league.get('name')) != CLUB_SCOPES[competition]
                        or abs(aware(event['scheduled_at']) - aware(target['kickoff_at'])) > KICKOFF_TIME_TOLERANCE):
                    continue
            if all(team_identity(sides[s], event[s + '_team']['name'], cutoff, competition) for s in ('home', 'away')):
                found.append(event)
        except (KeyError, TypeError, ValueError):
            continue
    return found


def _select_main_total_row(rows, *, now, market_max_age_seconds):
    """Deterministically pick the single most balanced main totals line per bookmaker."""
    fresh = [
        r for r in rows
        if 0 <= (now - aware(r['value']['quoted_at'])).total_seconds() <= market_max_age_seconds
    ]
    pool = fresh or rows
    return min(
        pool,
        key=lambda r: (
            abs(float(r['value']['odds']['over']) - float(r['value']['odds']['under'])),
            abs(float(r['value']['line']) - 2.5),
            float(r['value']['line']),
        ),
    )


def read_event_pages(root, metadata, cutoff):
    """Keep each event attached to its original page, rather than inventing a raw merge."""
    pages = [metadata] if isinstance(metadata, dict) else metadata
    events, evidence, last = [], {}, {}
    for meta in pages:
        last = read_evidence(root, meta, cutoff=cutoff, expected=BASE + '/v1/events')
        if not isinstance(last.get('data'), list):
            raise ValueError('events list required')
        events.extend(last['data'])
        evidence.update({event['id']: meta for event in last['data']})
    return events, evidence, bool(last.get('page', {}).get('next_cursor'))


def build(root, events_meta, odds_meta, identity_meta, *, cutoff, now=None, fixtures=None,
          identity_review_at=None, competition='uefa.nations',
          market_max_age_seconds=MAX_AGE_SECONDS):
    """Build from retained pages. Later identity reviews explicitly mark an offline replay.

    Live collection always uses the prediction cutoff for alias availability.
    ``identity_review_at`` only enables labelled retrospective transport diagnostics;
    it does not change raw capture/quote times or create a prematch prediction.
    """
    if competition not in SCOPES:
        raise ValueError(f'unsupported competition: {competition}')
    _validate_market_max_age_seconds(market_max_age_seconds)
    now = now or datetime.now(timezone.utc)
    if aware(cutoff) > now:
        raise ValueError('future cutoff')
    alias_cutoff = identity_review_at or cutoff
    replay = aware(alias_cutoff) > aware(cutoff)
    expected_espn = ESPN_TEMPLATE.format(competition=competition)
    events, event_evidence, truncated = read_event_pages(root, events_meta, cutoff)
    board = read_evidence(root, identity_meta, cutoff=cutoff, expected=expected_espn)
    eligible, excluded = eligible_targets(board, cutoff=cutoff, now=now, fixtures=fixtures,
                                          competition=competition)
    odds_by_event = defaultdict(list)
    for meta in [odds_meta] if isinstance(odds_meta, dict) else odds_meta:
        route = re.fullmatch(r'/v1/events/(evt_[A-Za-z0-9]+)/odds', urlsplit(meta['url']).path)
        if not route:
            raise ValueError('unverified odds endpoint')
        response = read_evidence(root, meta, cutoff=cutoff, expected=BASE + route[0])
        if response.get('event_id') != route[1]:
            raise ValueError('odds response identity mismatch')
        odds_by_event[route[1]].append((response, meta))
    snapshots, mappings = [], []
    alias_pool = list(_alias_entries(competition))
    for target, sides, grade in eligible:
        matches = matched_events(events, target, sides, grade, alias_cutoff, competition=competition)
        if len(matches) != 1:
            excluded['missing_or_ambiguous_provider_identity'] += 1
            continue
        source = matches[0]
        source_meta = event_evidence[source['id']]
        aliases = [dict(rule, sha256=digest(rule)) for rule, rev_at in alias_pool
                   if aware(rev_at) <= aware(alias_cutoff)
                   and any(source[s + '_team']['name'] == rule['provider_name']
                          and sides[s]['id'] == rule['espn_id']
                          and sides[s]['displayName'] == rule['espn_name'] for s in ('home', 'away'))]
        responses = odds_by_event.get(source['id'], [])
        if len(responses) != 1:
            excluded['missing_or_ambiguous_odds_response'] += 1
            continue
        response, meta = responses[0]
        if response.get('stale') is not False:
            excluded['provider_response_stale_or_unknown'] += 1
            continue
        rows = []
        for quote in response.get('odds', []):
            market = SUPPORTED_MARKETS.get(quote.get('market_type'))
            if (market is None or quote.get('period') != 'full_time'
                    or quote.get('format') != 'decimal' or quote.get('status') != 'open'):
                excluded['unsupported_market_period_or_status'] += 1
                continue
            raw_book = quote.get('bookmaker')
            book_key = raw_book.strip().casefold() if isinstance(raw_book, str) else None
            if book_key not in BOOKMAKERS:
                excluded['unreviewed_or_aggregate_bookmaker'] += 1
                continue
            if has_proxy_time_metadata(quote):
                excluded['proxy_or_inferred_quote_time'] += 1
                continue
            value = {'bookmaker': raw_book, 'market': market,
                     'odds': quote.get('prices'), 'quoted_at': quote.get('as_of')}
            if is_certified_quote_host(str(meta.get('url', ''))):
                value['quote_time_basis'] = 'provider_as_of'
            if market == 'totals':
                value['line'] = quote.get('line')
            row = {'provider': 'infersports', 'cohort': target['cohort'],
                   'match_id': target['match_id'], 'entity_id': target['home_id'],
                   'field': 'market_quote', 'period': 'regulation_90',
                   'event_kickoff_at': target['kickoff_at'], 'observed_at': meta['captured_at'],
                   'provider_match_id': source['id'], 'value': value,
                   'identity_evidence': identity_meta, 'provider_event_evidence': source_meta,
                   'evidence': {'file': meta['file'], 'sha256': meta['sha256'], 'url': meta['url'],
                                'query_time': meta['captured_at'], 'identity_verified': True}}
            if market == 'h2h':
                row['evidence']['capture_receipt'] = capture_receipt_fields(meta)
            if aliases:
                row['identity_alias_reviews'] = aliases
            try:
                validate(row, root, now=now)
                if market == 'totals':
                    line = value['line']
                    for side in ('over', 'under'):
                        if side + '_line' in quote and quote[side + '_line'] != line:
                            raise ValueError('different side lines')
                    components = quote.get('handicap_components')
                    if components is not None and (line * 2 == round(line * 2) or components != [line - .25, line + .25]):
                        raise ValueError('different split-line components')
            except (ValueError, KeyError, TypeError):
                excluded['invalid_quote_or_timestamp'] += 1
                continue
            rows.append(row)
        groups = defaultdict(dict)
        for row in rows:
            value = row['value']
            group = groups[(value['bookmaker'], value['market'], value.get('line'))]
            signature = digest(value)
            if signature in group:
                excluded['duplicate_quote'] += 1
            group[signature] = row
        rows = []
        for group in groups.values():
            if len(group) != 1:
                excluded['conflicting_market_group'] += 1
            else:
                rows.extend(group.values())
        if competition != 'uefa.nations':
            non_total_rows = [r for r in rows if r['value']['market'] != 'totals']
            totals_by_book = defaultdict(list)
            for r in rows:
                if r['value']['market'] == 'totals':
                    totals_by_book[r['value']['bookmaker'].strip().casefold()].append(r)
            selected_totals = [
                _select_main_total_row(book_rows, now=now, market_max_age_seconds=market_max_age_seconds)
                for _, book_rows in sorted(totals_by_book.items())
            ]
            rows = non_total_rows + selected_totals
        snap = snapshot(rows, target, root, provider='infersports',
                        market_max_age_seconds=market_max_age_seconds, now=now)
        if replay:
            # The diagnostic label must travel with a snapshot copied out of its channel.
            snap['claims']['retrospective_identity_replay'] = True
            snap['snapshot_sha256'] = digest({k: v for k, v in snap.items() if k != 'snapshot_sha256'})
        snapshots.append(snap)
        mappings.append({'match_id': target['match_id'], 'provider_match_id': source['id'],
                         'provider_league': source['league'], 'cohort': target['cohort'],
                         'identity_evidence_sha256': identity_meta['sha256'],
                         'provider_event_evidence_sha256': source_meta['sha256'],
                         'identity_alias_reviews': aliases})
    count = sum(len(s['observations']) for s in snapshots)
    covered = sum(bool(s['observations']) for s in snapshots)
    sharp_present = sorted({
        str(row['value']['bookmaker']).strip().casefold()
        for s in snapshots
        for row in s['observations']
        if row.get('field') == 'market_quote'
        and str(row['value'].get('bookmaker', '')).strip().casefold() in SHARP_BOOKMAKERS
    })
    default_scope = (
        'ESPN Nations League A/B/C/D league-phase future fixtures'
        if competition == 'uefa.nations'
        else f'ESPN {competition} future fixtures'
    )
    return {'schema': 'WCPP-MARKET-CHANNEL-1', 'created_at': now.isoformat(),
            'provider': 'infersports', 'competition': competition, 'market_model_ready': count > 0,
            'verified_quote_count': count, 'eligible_fixture_count': len(eligible),
            'covered_fixture_count': covered,
            'requested_fixture_count': len(fixtures) if fixtures is not None else len(eligible),
            'coverage': covered / len(fixtures if fixtures is not None else eligible) if (fixtures or eligible) else None,
            'coverage_scope': 'explicit requested fixtures' if fixtures is not None else default_scope,
            'provider_events_page_truncated': truncated,
            'provider_events_pages': 1 if isinstance(events_meta, dict) else len(events_meta),
            'retrospective_identity_replay': replay, 'identity_review_at': alias_cutoff,
            'source_odds_events': len(odds_by_event), 'market_max_age_seconds': market_max_age_seconds,
            'sharp_books_present': sharp_present,
            'excluded': dict(excluded), 'identity_mappings': mappings, 'snapshots': snapshots,
            'quote_time_inferred_from_capture': False, 'tls_verification_disabled': False,
            'active_model_changed': False}


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def fetch(url, path, *, credential=None):
    """Fixed HTTPS hosts, verified default TLS, no credential-bearing redirects."""
    public_url(url)
    parsed = urlsplit(url)
    allowed_infer = (parsed.netloc == 'api.infersports.dev' and (
        parsed.path == '/v1/events' or re.fullmatch(r'/v1/events/evt_[A-Za-z0-9]+/odds', parsed.path)))
    allowed_espn = (
        not credential
        and parsed.netloc == 'site.api.espn.com'
        and parsed.path.startswith('/apis/site/v2/sports/soccer/')
        and parsed.path.rstrip('/').endswith('/scoreboard')
    )
    if not (allowed_infer or allowed_espn):
        raise ValueError('unapproved collection endpoint')
    headers = {'Accept': 'application/json'}
    if credential:
        headers['Authorization'] = 'Bearer ' + credential
    requested = datetime.now(timezone.utc).isoformat()
    with build_opener(NoRedirect()).open(Request(url, headers=headers), timeout=15) as response:
        body = response.read(MAX_RESPONSE_BYTES + 1)
    if len(body) > MAX_RESPONSE_BYTES or (credential and credential.encode() in body):
        raise ValueError('unsafe or oversized response')
    safe_content(json.loads(body), allow_business_key=True)
    captured = datetime.now(timezone.utc).isoformat()
    with Path(path).open('xb') as handle:
        handle.write(body)
    return {'file': Path(path).name, 'sha256': hashlib.sha256(body).hexdigest(),
            'url': url, 'requested_at': requested, 'captured_at': captured}


def write(path, value):
    with Path(path).open('x', encoding='utf-8') as handle:
        json.dump(value, handle, ensure_ascii=False, indent=2, allow_nan=False)


def collect(out, fixtures=None, *, competition='uefa.nations', date=None, limit=100,
            max_pages=None, max_events=None, max_seconds=None,
            market_max_age_seconds=MAX_AGE_SECONDS):
    """A bounded, UTC-day schedule search and exact-target odds requests.

    No retries, subscriptions, secret installation or registry changes.
    Explicit fixtures restrict the scope; otherwise the live ESPN schedule
    determines the population. Stop paging once all eligible targets are matched.
    """
    if competition not in SCOPES:
        raise ValueError(f'unsupported competition: {competition}')
    _validate_market_max_age_seconds(market_max_age_seconds)
    if max_pages is None:
        max_pages = 3 if competition == 'uefa.nations' else 10
    if max_events is None:
        max_events = 8 if competition == 'uefa.nations' else 20
    if max_seconds is None:
        max_seconds = 45 if competition == 'uefa.nations' else 90
    if type(limit) is not int or not 1 <= limit <= 100 or type(max_events) is not int or not 1 <= max_events <= 25:
        raise ValueError('bounded limits required')
    if (type(max_pages) is not int or not 1 <= max_pages <= 15
            or type(max_seconds) is not int or not 15 <= max_seconds <= 120):
        raise ValueError('bounded page/time budget required')
    if fixtures is not None and (not isinstance(fixtures, list) or not fixtures):
        raise ValueError('explicit fixture list required')
    days = ({aware(f['kickoff_at']).astimezone(timezone.utc).strftime('%Y%m%d') for f in fixtures}
            if fixtures is not None else {date or datetime.now(timezone.utc).strftime('%Y%m%d')})
    if len(days) != 1:
        raise ValueError('single UTC date per collection required')
    day = next(iter(days))
    provider_day = datetime.strptime(day, '%Y%m%d').strftime('%Y-%m-%d')
    espn_url = ESPN_TEMPLATE.format(competition=competition)
    started = time.monotonic()
    out = Path(out)
    out.mkdir(parents=True, exist_ok=False)
    credential = os.environ.get('WCPP_INFERSPORTS_KEY') or os.environ.get('infer_yapan_zhishu')
    metadata, failures, requests = {}, [], 0
    result = {'provider': 'infersports', 'competition': competition, 'market_model_ready': False,
              'verified_quote_count': 0, 'status': 'MISSING_CREDENTIAL', 'requests': 0,
              'active_model_changed': False}
    if credential:
        try:
            requests += 1
            identity = fetch(espn_url + '?' + urlencode({'dates': day, 'limit': 1000}), out / 'identity.json')
            metadata['identity'] = identity
            now = datetime.now(timezone.utc)
            board = read_evidence(out, identity, cutoff=now.isoformat(), expected=espn_url)
            targets, _ = eligible_targets(board, cutoff=now.isoformat(), now=now, fixtures=fixtures,
                                          competition=competition)
            metadata.update(events=[], odds=[])
            requested_ids = []
            cursor, seen_cursors, timed_out = None, set(), False
            for page in range(max_pages) if targets else ():
                if time.monotonic() - started > max_seconds - 15:
                    timed_out = True
                    break
                params = {'sport': 'football', 'status': 'scheduled', 'date': provider_day,
                          'timezone': 'UTC', 'limit': limit}
                if cursor:
                    params['cursor'] = cursor
                requests += 1
                meta = fetch(BASE + '/v1/events?' + urlencode(params),
                             out / ('events.json' if page == 0 else f'events-{page+1}.json'),
                             credential=credential)
                metadata['events'].append(meta)
                now = datetime.now(timezone.utc)
                events, _, _ = read_event_pages(out, metadata['events'], now.isoformat())
                requested_ids = []
                for target, sides, grade in targets:
                    matches = matched_events(events, target, sides, grade, now.isoformat(),
                                             competition=competition)
                    if len(matches) == 1 and matches[0]['id'] not in requested_ids:
                        requested_ids.append(matches[0]['id'])
                response = read_evidence(out, meta, cutoff=now.isoformat(), expected=BASE + '/v1/events')
                cursor = response.get('page', {}).get('next_cursor')
                if len(requested_ids) == len(targets) or not cursor:
                    break
                if cursor in seen_cursors:
                    raise ValueError('provider repeated pagination cursor')
                seen_cursors.add(cursor)
            for event_id in requested_ids[:max_events]:
                if time.monotonic() - started > max_seconds - 15:
                    timed_out = True
                    break
                try:
                    requests += 1
                    meta = fetch(BASE + '/v1/events/' + event_id + '/odds?' + urlencode({'markets': '1x2,totals', 'format': 'decimal'}),
                                 out / (event_id + '-odds.json'), credential=credential)
                    parsed_odds = json.loads((out / meta['file']).read_bytes())
                    if not isinstance(parsed_odds, dict) or parsed_odds.get('event_id') != event_id:
                        failures.append({
                            'failure_kind': 'unbound_odds_response',
                            'provider_match_id': event_id,
                            'file': meta['file'],
                            'sha256': meta['sha256'],
                            'url': meta['url'],
                        })
                        break
                    metadata['odds'].append(meta)
                except Exception as exc:
                    failure = classify_failure(exc)
                    failures.append(dict(failure, provider_match_id=event_id))
                    if failure.get('http_status') in {401, 403, 429}:
                        break
            now = datetime.now(timezone.utc)
            result = build(out, metadata['events'], metadata['odds'], identity, cutoff=now.isoformat(),
                           now=now, fixtures=fixtures, competition=competition,
                           market_max_age_seconds=market_max_age_seconds)
            result['request_budget_truncated'] = len(requested_ids) > max_events
            result['time_budget_exhausted'] = timed_out
            complete = result['covered_fixture_count'] == result['requested_fixture_count']
            result['status'] = ('VALIDATED' if complete and not failures else 'PARTIAL_VALIDATED') if result['market_model_ready'] else (
                'COLLECTION_FAILED' if failures else 'NO_FUTURE_FIXTURES' if not targets else 'NO_VALID_QUOTES')
        except Exception as exc:
            failures.append(classify_failure(exc))
            result['status'] = 'COLLECTION_FAILED'
    result.update(requests=requests, failures=failures)
    write(out / 'source-metadata.json', metadata)
    write(out / 'market-channel.json', result)
    return result


def build_arg_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', required=True)
    parser.add_argument('--competition', choices=sorted(SCOPES), default='uefa.nations')
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument('--fixtures', help='Explicit fixture JSON list; identities are independently rechecked')
    scope.add_argument('--date', help='UTC scoreboard day YYYYMMDD; default current UTC day')
    parser.add_argument('--limit', type=int, default=100)
    parser.add_argument('--max-pages', type=int, default=None)
    parser.add_argument('--max-events', type=int, default=None)
    parser.add_argument('--max-seconds', type=int, default=None)
    parser.add_argument('--market-max-age-seconds', type=int, default=MAX_AGE_SECONDS)
    return parser


if __name__ == '__main__':
    args = build_arg_parser().parse_args()
    result = collect(
        args.out,
        json.loads(Path(args.fixtures).read_text()) if args.fixtures else None,
        competition=args.competition,
        date=args.date,
        limit=args.limit,
        max_pages=args.max_pages,
        max_events=args.max_events,
        max_seconds=args.max_seconds,
        market_max_age_seconds=args.market_max_age_seconds,
    )
    print(json.dumps({k: v for k, v in result.items() if k not in {'snapshots', 'identity_mappings'}},
                     ensure_ascii=False))
