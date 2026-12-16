"""Read retained market runs and attach admissible research evidence to a fixture copy."""
from collections import Counter, defaultdict
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import re
from urllib.parse import parse_qsl, urlsplit

try:
    from runtime.automation.api_football_market_snapshot import (
        SCOPES as AF_SCOPES,
        eligible_targets as af_eligible_targets,
        matched_fixtures as af_matched_fixtures,
    )
    from runtime.automation.market_identity import scheduled_competition
    from runtime.automation.market_snapshot import SCOPES, scheduled_targets, team_identity
    from runtime.automation.oddspapi_correct_score_snapshot import (
        COMPETITION_TO_ODDSPAPI_TOURNAMENT_ID,
        CORRECT_SCORE_MARKET_ID as ODDSPAPI_CS_MARKET_ID,
        ODDSPAPI_HOST,
        ODDSPAPI_SOCCER_SPORT_ID,
        ODDSPAPI_TOURNAMENT_ID_TO_COMPETITION,
        _is_oddspapi_pregame,
        _oddspapi_team_matches,
        match_oddspapi_fixtures,
    )
    from runtime.research.candidate_market_contract import (
        ODDS_HOST, native_odds_request, require_eligible_source_status, source_receipt_matches,
    )
    from runtime.quote_contract import (
        API_FOOTBALL_HOST, KICKOFF_TIME_TOLERANCE, _api_football_event_id, _api_football_has_errors,
        _resolve_espn_board_sides, aware, digest, has_proxy_time_metadata, normalize_host, public_url,
        resolve_fixture_team_identities, retained_capture_time, safe_content,
    )
except ModuleNotFoundError:
    from automation.api_football_market_snapshot import (
        SCOPES as AF_SCOPES,
        eligible_targets as af_eligible_targets,
        matched_fixtures as af_matched_fixtures,
    )
    from automation.market_identity import scheduled_competition
    from automation.market_snapshot import SCOPES, scheduled_targets, team_identity
    from automation.oddspapi_correct_score_snapshot import (
        COMPETITION_TO_ODDSPAPI_TOURNAMENT_ID,
        CORRECT_SCORE_MARKET_ID as ODDSPAPI_CS_MARKET_ID,
        ODDSPAPI_HOST,
        ODDSPAPI_SOCCER_SPORT_ID,
        ODDSPAPI_TOURNAMENT_ID_TO_COMPETITION,
        _is_oddspapi_pregame,
        _oddspapi_team_matches,
        match_oddspapi_fixtures,
    )
    from research.candidate_market_contract import (
        ODDS_HOST, native_odds_request, require_eligible_source_status, source_receipt_matches,
    )
    from quote_contract import (
        API_FOOTBALL_HOST, KICKOFF_TIME_TOLERANCE, _api_football_event_id, _api_football_has_errors,
        _resolve_espn_board_sides, aware, digest, has_proxy_time_metadata, normalize_host, public_url,
        resolve_fixture_team_identities, retained_capture_time, safe_content,
    )


TEAM_RUNS = Path('workspace-updates/20261118-market-signals/team-markets/runs')
LEAGUE_RUNS = Path('market/runs')
MAX_SOURCE_BYTES = 16 * 1024 * 1024
LATEST = datetime.max.replace(tzinfo=timezone.utc)


class ArchiveInputError(ValueError):
    pass


def _objects(value):
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def _time(value):
    try:
        return aware(value)
    except (TypeError, ValueError):
        return None


def fixture_cutoff(fixture, as_of=None):
    kickoff = _time(fixture.get('kickoff_at'))
    cutoff = _time(fixture.get('cutoff_at'))
    if as_of is not None:
        override = _time(as_of)
        if override is None:
            return None
        cutoff = min(cutoff, override) if cutoff is not None else override
    return cutoff if kickoff and cutoff and cutoff < kickoff else None


def _read_text(path):
    with path.open('rb') as stream:
        raw = stream.read(MAX_SOURCE_BYTES + 1)
    if len(raw) > MAX_SOURCE_BYTES:
        raise ArchiveInputError('NATIVE_SOURCE_SIZE_LIMIT')
    return raw.decode('utf-8')


def _read_json(path):
    return json.loads(_read_text(path))


def _safe_path(root, filename):
    if not isinstance(filename, str) or not filename or Path(filename).is_absolute():
        raise ValueError('relative archive file required')
    path = (root / filename).resolve()
    if not path.is_relative_to(root.resolve()):
        raise ValueError('archive file outside run')
    return path


def _verified_response(run, receipt, captured):
    url = receipt.get('url', receipt.get('source_url'))
    checksum = receipt.get('sha256', receipt.get('source_sha256'))
    original = receipt.get('capture_receipt')
    for evidence in (receipt, original):
        if evidence is None:
            continue
        if not source_receipt_matches(evidence, checksum, url):
            raise ArchiveInputError('INVALID_NATIVE_RECEIPT_BINDING')
        try:
            require_eligible_source_status(evidence)
        except ValueError as error:
            raise ArchiveInputError('INELIGIBLE_NATIVE_SOURCE_STATUS') from error
    filename = receipt.get('file', receipt.get('source_file'))
    raw = _read_text(_safe_path(run, filename))
    if hashlib.sha256(raw.encode('utf-8')).hexdigest() != checksum:
        raise ArchiveInputError('NATIVE_SOURCE_HASH_MISMATCH')
    payload = json.loads(raw)
    safe_content(payload, allow_business_key=True)
    proof = _portable_evidence(run, receipt, raw, loaded_file=filename)
    safe_content(proof, allow_business_key=True)
    proof.update(sha256=checksum, url=url, payload=raw)
    proof.setdefault('captured_at', captured.isoformat())
    return proof, payload


def _odds_url(value):
    try:
        endpoint, markets = native_odds_request(value)
    except (AttributeError, TypeError, ValueError):
        return None, ()
    return endpoint, tuple(sorted(markets if markets is not None else ('h2h',)))


def _market_keys(event):
    return tuple(sorted({market['key'] for book in _objects(event.get('bookmakers'))
                         for market in _objects(book.get('markets'))
                         if isinstance(market.get('key'), str) and _objects(market.get('outcomes'))}))


def _af_market_keys(entry):
    found = set()
    for book in _objects(entry.get('bookmakers')):
        for bet in _objects(book.get('bets')):
            if not _objects(bet.get('values')):
                continue
            bid = bet.get('id')
            bname = str(bet.get('name') or '').strip().casefold()
            if bid == 1 or bname == 'match winner':
                found.add('h2h')
            elif bid in (5, 50) or bname in ('goals over/under', 'goal line'):
                found.add('totals')
            elif bid == 8 or bname == 'both teams score':
                found.add('btts')
            elif bid == 10 or bname == 'exact score':
                found.add('correct_score')
            elif bid in (16, 17) or bname in ('total - home', 'total - away'):
                found.add('team_totals')
            elif bid == 38 or bname == 'exact goals number':
                found.add('exact_goals')
    return tuple(sorted(found))


@dataclass(frozen=True)
class MarketAttempt:
    source: str
    url: str
    requested_at: str | None
    captured_at: str | None
    markets: tuple
    status: str
    observed: tuple = ()
    capture: dict | None = None
    schedule_captured_at: datetime | None = None

    @property
    def signature(self):
        return (self.source, self.url, self.requested_at, self.captured_at, self.status, self.schedule_captured_at,
                _capture_key(self.capture) if self.capture else None)

    @property
    def available_at(self):
        captured = _time(self.captured_at)
        return max(captured, self.schedule_captured_at or captured) if captured else None


@dataclass
class NativeMarketIndex:
    targets: dict = field(default_factory=lambda: defaultdict(dict))
    attempts: dict = field(default_factory=lambda: defaultdict(dict))
    unkeyed_oddspapi_attempts: dict = field(default_factory=dict)
    target_conflicts: set = field(default_factory=set)
    registered_rows: Counter = field(default_factory=Counter)
    runs: Counter = field(default_factory=Counter)
    failures: Counter = field(default_factory=Counter)
    inventory: dict = field(default_factory=lambda: defaultdict(set))
    problems: list = field(default_factory=list)

    def register(self, source, fixture):
        match_id = fixture.get('match_id')
        kickoff = _time(fixture.get('kickoff_at'))
        if not isinstance(match_id, str) or not match_id or not kickoff:
            return False
        self.registered_rows[source] += 1
        target = dict(fixture, cutoff_at=(kickoff - timedelta(microseconds=1)).isoformat())
        old = self.targets[source].setdefault(match_id, target)
        required = ('competition', 'home_id', 'away_id')
        if (_time(old.get('kickoff_at')) != kickoff
                or any(old.get(key) and target.get(key) and old[key] != target[key] for key in required)):
            self.target_conflicts.add((source, match_id))
        return True

    def add(self, match_id, attempt):
        self.attempts[match_id][attempt.signature] = attempt

    def add_unkeyed_oddspapi(self, meta_target, attempt):
        self.unkeyed_oddspapi_attempts[attempt.signature] = (meta_target, attempt)


def _event_scope(event, endpoint, event_id):
    return (isinstance(event, dict) and event.get('id') == event_id
            and event.get('sport_key') == endpoint['sport'])


def _receipt_capture_time(receipt):
    """Read the original capture before the archive and fixture time bounds apply."""
    if has_proxy_time_metadata(receipt):
        return None
    try:
        return retained_capture_time(receipt, cutoff=LATEST)
    except (TypeError, ValueError, OverflowError):
        return None


def _portable_evidence(run, receipt, raw, *, loaded_file=None):
    """Replace local file references with verified bytes while keeping the receipt claims."""
    proof = dict(receipt)
    if proof.pop('payload', raw) != raw:
        raise ArchiveInputError('NATIVE_SOURCE_HASH_MISMATCH')
    for key in ('file', 'source_file'):
        if key not in proof:
            continue
        filename = proof.pop(key)
        if filename != loaded_file and _read_text(_safe_path(run, filename)) != raw:
            raise ArchiveInputError('NATIVE_SOURCE_HASH_MISMATCH')
    if 'capture_receipt' in proof:
        proof['capture_receipt'] = _portable_evidence(run, proof['capture_receipt'], raw, loaded_file=loaded_file)
    return proof


def _identity_proof(run, receipt, captured):
    url = receipt.get('url', receipt.get('source_url'))
    public_url(url)
    if urlsplit(url).netloc != 'site.api.espn.com':
        raise ValueError('official schedule source required')
    return _verified_response(run, receipt, captured)


def _team_discovery(run):
    """Resolve an optional native discovery receipt to its original ESPN board."""
    path = run / 'discovery-receipt.json'
    if not path.is_file():
        return None, {}
    try:
        discovery = _read_json(path)
        competition = discovery['competition']
    except (OSError, ValueError, TypeError, KeyError):
        return None, {}
    for receipt in _objects(discovery.get('requests')):
        try:
            url = urlsplit(receipt.get('source_url', ''))
            captured = _receipt_capture_time(receipt)
            if (url.netloc != 'site.api.espn.com'
                    or url.path != f'/apis/site/v2/sports/soccer/{competition}/scoreboard'
                    or captured is None):
                continue
            proof, board = _identity_proof(run, receipt, captured)
            if not any(league.get('slug') == competition for league in _objects(board.get('leagues'))):
                continue
            events = defaultdict(list)
            for event in _objects(board.get('events')):
                if isinstance(event.get('id'), str):
                    events['espn:' + event['id']].append(event)
            return proof, events
        except (OSError, ValueError, TypeError, AttributeError):
            continue
    return None, {}


def _identity_matches(target, events):
    try:
        event, = events
        _, sides = scheduled_competition(event)
        return (_time(event.get('date')) == _time(target.get('kickoff_at'))
                and all('espn:' + sides[side]['id'] == target.get(side + '_id') for side in ('home', 'away')))
    except (ValueError, TypeError, KeyError, AttributeError):
        return False


def _team_fixtures(run, index):
    targets = _read_json(run / 'targets.json')
    if not isinstance(targets, list):
        raise ValueError('fixture targets must be a list')
    registered = defaultdict(list)
    for row in targets:
        if not isinstance(row, dict):
            index.problems.append({'path': str(run), 'reason': 'INVALID_EVENT_TARGET'})
            continue
        target = dict(row, home_id=row.get('home_id', row.get('home')), away_id=row.get('away_id', row.get('away')))
        if index.register('event_odds', target):
            registered[target['match_id']].append(target)
        else:
            index.problems.append({'path': str(run), 'reason': 'INVALID_EVENT_TARGET'})
    return registered


def _team_run(run, index):
    registered = _team_fixtures(run, index)
    board_proof, board_events = _team_discovery(run)
    receipts = _read_json(run / 'requests.json')
    if not isinstance(receipts, list):
        raise ValueError('event requests must be a list')
    index.runs['event_odds:read'] += 1
    for row in receipts:
        if not isinstance(row, dict) or not isinstance(row.get('match_id'), str):
            index.problems.append({'path': str(run), 'reason': 'UNBOUND_EVENT_REQUEST'})
            continue
        match_id = row['match_id']
        url = row.get('source_url')
        endpoint, markets = _odds_url(url)
        event_id = row.get('provider_match_id')
        matching = [target for target in registered[match_id]
                    if target.get('provider_match_id') == event_id and target.get('identity_verified') is True]
        captured = _receipt_capture_time(row)
        capture, observed = None, ()
        if (len(matching) != 1 or not endpoint or not endpoint['event'] or endpoint['event'] != event_id
                or endpoint['sport'] != matching[0].get('sport_key')):
            status = 'INVALID_EVENT_REQUEST_BINDING'
        elif captured is None:
            status = 'INVALID_EVENT_REQUEST_CLOCK'
        else:
            try:
                proof, event = _verified_response(run, row, captured)
                if (not _event_scope(event, endpoint, event_id)
                        or _time(event.get('commence_time')) != _time(matching[0].get('kickoff_at'))
                        or any(event.get(side + '_team') != matching[0].get('provider_' + side, matching[0].get(side + '_name'))
                               for side in ('home', 'away'))):
                    raise ValueError('native event identity mismatch')
                capture = {'match_id': match_id, 'provider_match_id': event_id, **proof}
                if (board_proof and _time(board_proof['captured_at']) <= captured
                        and _identity_matches(matching[0], board_events.get(match_id, []))):
                    capture.setdefault('identity_evidence', board_proof)
                observed = _market_keys(event)
                status = 'VERIFIED'
                for key in observed:
                    index.inventory['event_odds', endpoint['sport'], key].add(event_id)
            except ArchiveInputError as error:
                status = str(error)
            except FileNotFoundError:
                status = 'MISSING_NATIVE_RESPONSE_FILE'
            except (OSError, ValueError, TypeError):
                status = 'INVALID_EVENT_RESPONSE'
        index.add(match_id, MarketAttempt('event_odds', url if endpoint else '', row.get('requested_at'),
                                         (capture or row).get('captured_at', row.get('query_time')),
                                         markets, status, observed, capture))


def _extra_league_odds(run, index, channel, extra_odds, board_proof, board_capture,
                       eligible_by_match, competition, sport_key):
    if not isinstance(extra_odds, list) or not extra_odds:
        return
    for target, _event, _sides in eligible_by_match.values():
        index.register('extra_event_odds', target)
    channel_status_view = {key: value for key, value in channel.items() if key != 'status'}
    for row in extra_odds:
        if not isinstance(row, dict):
            index.problems.append({'path': str(run), 'reason': 'INVALID_EXTRA_EVENT_RECEIPT'})
            continue
        match_id = row.get('match_id')
        url = row.get('url', row.get('source_url'))
        endpoint, markets = _odds_url(url)
        event_id = row.get('provider_match_id') or (endpoint['event'] if endpoint else None)
        captured = _receipt_capture_time(row)
        capture, observed = None, ()
        if not isinstance(match_id, str) or match_id not in eligible_by_match:
            index.problems.append({'path': str(run), 'reason': 'UNBOUND_EXTRA_EVENT_REQUEST'})
            continue
        _target, board_event, sides = eligible_by_match[match_id]
        if (not endpoint or not endpoint['event'] or endpoint['event'] != event_id
                or endpoint['sport'] != sport_key):
            status = 'INVALID_EVENT_REQUEST_BINDING'
        elif row.get('status') == 'FAILED':
            failure = row.get('failure') if isinstance(row.get('failure'), dict) else {}
            category = str(failure.get('category') or '').strip().upper()
            if category == 'TIMEOUT':
                status = 'EXTRA_MARKET_REQUEST_TIMEOUT'
            elif isinstance(row.get('http_status'), int) or isinstance(failure.get('http_status'), int):
                status = 'EXTRA_MARKET_HTTP_ERROR'
            else:
                status = 'EXTRA_MARKET_REQUEST_FAILED'
            if not markets and isinstance(row.get('markets'), list):
                markets = tuple(sorted(m.strip().casefold() for m in row['markets'] if isinstance(m, str) and m.strip()))
            index.add(match_id, MarketAttempt(
                'extra_event_odds',
                url,
                row.get('requested_at'),
                None,
                markets,
                status,
                (),
                None,
                schedule_captured_at=board_capture,
            ))
            continue
        elif (captured is None or captured < board_capture
              or channel.get('quote_time_inferred_from_capture')):
            status = 'INVALID_EVENT_REQUEST_CLOCK'
        else:
            try:
                require_eligible_source_status(channel_status_view)
                extra_proof, event = _verified_response(run, row, captured)
                if (not isinstance(event, dict) or not _event_scope(event, endpoint, event_id)
                        or _time(event.get('commence_time')) != _time(board_event['date'])
                        or any(team_identity(sides[side], event.get(side + '_team'), captured.isoformat(), competition) is None
                               for side in ('home', 'away'))):
                    raise ValueError('extra event identity mismatch')
                capture = {
                    'match_id': match_id,
                    'provider_match_id': event_id,
                    'identity_evidence': board_proof,
                    **extra_proof,
                }
                observed = _market_keys(event)
                status = 'VERIFIED'
                for key in observed:
                    index.inventory['extra_event_odds', sport_key, key].add(event_id)
            except ArchiveInputError as error:
                status = str(error)
            except FileNotFoundError:
                status = 'MISSING_NATIVE_RESPONSE_FILE'
            except (OSError, ValueError, TypeError):
                status = 'INVALID_EVENT_RESPONSE'
        index.add(match_id, MarketAttempt(
            'extra_event_odds',
            url if endpoint else '',
            row.get('requested_at'),
            (capture or row).get('captured_at', row.get('query_time')),
            markets,
            status,
            observed,
            capture,
            schedule_captured_at=board_capture,
        ))


def _league_result(run, index, channel, odds, identity, extra_odds=None):
    url = odds.get('url')
    endpoint, markets = _odds_url(url)
    captured = _receipt_capture_time(odds)
    board_capture = _receipt_capture_time(identity)
    if not endpoint or endpoint['event'] or board_capture is None:
        raise ValueError('league receipts have an invalid endpoint or clock')
    competition = next((key for key, scope in SCOPES.items() if scope[0] == endpoint['sport']), None)
    if not competition:
        raise ValueError('unmapped league channel')
    now = _time(channel.get('created_at'))
    if not now or board_capture > now:
        raise ValueError('channel predates its receipts')
    proof, board = _identity_proof(run, identity, board_capture)
    if (not isinstance(board, dict)
            or not any(lg.get('slug') == competition for lg in _objects(board.get('leagues')))):
        raise ValueError('retained schedule competition mismatch')
    eligible, _ = scheduled_targets(board, competition, now)
    if channel.get('eligible_fixture_count') != len(eligible):
        index.problems.append({'path': str(run), 'reason': 'LEAGUE_ELIGIBLE_COUNT_MISMATCH'})
    try:
        if captured is None or captured > now or channel.get('quote_time_inferred_from_capture'):
            raise ArchiveInputError('INVALID_LEAGUE_REQUEST_CLOCK')
        require_eligible_source_status({key: value for key, value in channel.items() if key != 'status'})
        odds_proof, events = _verified_response(run, odds, captured)
        if not isinstance(events, list):
            raise ValueError('league odds response must be a list')
        response_error = None
    except ArchiveInputError as error:
        events, response_error = [], str(error)
    except FileNotFoundError:
        events, response_error = [], 'MISSING_NATIVE_RESPONSE_FILE'
    except (OSError, ValueError, TypeError):
        events, response_error = [], 'INVALID_LEAGUE_RESPONSE'
    groups = defaultdict(list)
    for event in _objects(events):
        event_id = event.get('id')
        if not isinstance(event_id, str) or not _event_scope(event, endpoint, event_id):
            continue
        groups[event_id].append(event)
        for key in _market_keys(event):
            index.inventory['league_odds', endpoint['sport'], key].add(event_id)
    eligible_by_match = {}
    for event, sides in eligible:
        match_id = 'espn:' + event['id']
        target = {'match_id': match_id, 'competition': competition, 'cohort': competition,
                  'stage': SCOPES[competition][2], 'score_basis': 'regulation_90', 'kickoff_at': event['date']}
        for side in ('home', 'away'):
            target[side + '_id'] = 'espn:' + sides[side]['id']
            target[side + '_name'] = sides[side]['displayName']
        eligible_by_match[match_id] = (target, event, sides)
        index.register('league_odds', target)
        matched = [items[0] for items in groups.values() if len(items) == 1
                   and _time(items[0].get('commence_time')) == _time(event['date'])
                   and all(team_identity(sides[side], items[0].get(side + '_team'), now.isoformat(), competition) is not None
                           for side in ('home', 'away'))]
        if response_error:
            status, capture, observed = response_error, None, ()
        elif len(matched) != 1:
            status, capture, observed = 'NO_UNIQUE_PROVIDER_EVENT', None, ()
        else:
            status = 'VERIFIED'
            capture = {'match_id': match_id, 'provider_match_id': matched[0]['id'], 'identity_evidence': proof,
                       **odds_proof}
            observed = _market_keys(matched[0])
        index.add(match_id, MarketAttempt('league_odds', url, odds.get('requested_at'),
                                         (capture or odds).get('captured_at', odds.get('query_time')),
                                         markets, status, observed, capture, schedule_captured_at=board_capture))
    if extra_odds is not None:
        _extra_league_odds(run, index, channel, extra_odds, proof, board_capture,
                           eligible_by_match, competition, endpoint['sport'])


def _api_football_run(run, index, channel, meta):
    competition = channel.get('competition')
    if competition not in AF_SCOPES:
        raise ValueError('unmapped api-football competition')
    league_id = AF_SCOPES[competition]
    now = _time(channel.get('created_at'))
    identity = meta.get('identity')
    events_meta = meta.get('events')
    odds_meta = meta.get('odds')
    if (not now or not isinstance(identity, dict)
            or not isinstance(events_meta, (dict, list))
            or not isinstance(odds_meta, (dict, list))):
        raise ValueError('missing api-football source metadata')
    board_capture = _receipt_capture_time(identity)
    if board_capture is None or board_capture > now:
        raise ValueError('api-football identity receipt predates or lacks clock')
    board_proof, board = _identity_proof(run, identity, board_capture)
    if (not isinstance(board, dict)
            or not any(lg.get('slug') == competition for lg in _objects(board.get('leagues')))):
        raise ValueError('retained api-football schedule competition mismatch')
    eligible, _ = af_eligible_targets(board, competition=competition, cutoff=now.isoformat(), now=now)
    if channel.get('eligible_fixture_count') is not None and channel.get('eligible_fixture_count') != len(eligible):
        index.problems.append({'path': str(run), 'reason': 'LEAGUE_ELIGIBLE_COUNT_MISMATCH'})

    channel_status_view = {key: value for key, value in channel.items() if key != 'status'}
    events_pages = [events_meta] if isinstance(events_meta, dict) else list(events_meta)
    fixtures = []
    fixture_proof = {}
    events_url = ''
    for page in events_pages:
        if not isinstance(page, dict):
            raise ValueError('invalid api-football events receipt')
        url = page.get('url', page.get('source_url'))
        public_url(url)
        parsed_url = urlsplit(url)
        if normalize_host(url) != API_FOOTBALL_HOST or parsed_url.path.rstrip('/') != '/fixtures':
            raise ValueError('unexpected api-football fixtures endpoint')
        ev_cap = _receipt_capture_time(page)
        if ev_cap is None or ev_cap > now:
            raise ValueError('invalid api-football events capture clock')
        ev_proof, ev_data = _verified_response(run, page, ev_cap)
        if not isinstance(ev_data, dict) or _api_football_has_errors(ev_data) or not isinstance(ev_data.get('response'), list):
            raise ValueError('invalid api-football fixtures response')
        events_url = url
        for entry in ev_data['response']:
            if not isinstance(entry, dict) or not isinstance(entry.get('fixture'), dict):
                continue
            fid = _api_football_event_id(entry['fixture'].get('id'))
            if fid is not None:
                fixtures.append((fid, entry))
                fixture_proof[fid] = (ev_proof, ev_cap)

    odds_pages = [odds_meta] if isinstance(odds_meta, dict) else list(odds_meta)
    odds_by_fid = defaultdict(list)
    for page in odds_pages:
        if not isinstance(page, dict):
            continue
        url = page.get('url', page.get('source_url'))
        try:
            public_url(url)
            parsed_url = urlsplit(url)
            if normalize_host(url) != API_FOOTBALL_HOST or parsed_url.path.rstrip('/') != '/odds':
                raise ValueError('unexpected api-football odds endpoint')
            query = dict(parse_qsl(parsed_url.query, keep_blank_values=True))
            fid_hint = _api_football_event_id(query.get('fixture'))
            o_cap = _receipt_capture_time(page)
            if o_cap is None or o_cap > now or channel.get('quote_time_inferred_from_capture'):
                raise ArchiveInputError('INVALID_API_FOOTBALL_REQUEST_CLOCK')
            require_eligible_source_status(channel_status_view)
            o_proof, o_data = _verified_response(run, page, o_cap)
            if not isinstance(o_data, dict) or _api_football_has_errors(o_data) or not isinstance(o_data.get('response'), list):
                raise ValueError('invalid api-football odds response')
            entries = o_data['response']
            fids = set()
            for entry in entries:
                if isinstance(entry, dict) and isinstance(entry.get('fixture'), dict):
                    efid = _api_football_event_id(entry['fixture'].get('id'))
                    if efid is not None:
                        fids.add(efid)
                        for key in _af_market_keys(entry):
                            index.inventory['api_football_odds', f'api_football:{league_id}', key].add(efid)
            if len(fids) == 1:
                fid = next(iter(fids))
                if fid_hint is not None and fid_hint != fid:
                    raise ValueError('api-football odds fixture id mismatch')
                odds_by_fid[fid].append(('VERIFIED', page, o_proof, o_data, o_cap))
            elif len(entries) == 0 and fid_hint is not None:
                odds_by_fid[fid_hint].append(('VERIFIED', page, o_proof, o_data, o_cap))
            elif fid_hint is not None:
                odds_by_fid[fid_hint].append(('INVALID_API_FOOTBALL_RESPONSE', page, None, None, o_cap))
        except ArchiveInputError as error:
            query = dict(parse_qsl(urlsplit(str(url or '')).query, keep_blank_values=True))
            fid_hint = _api_football_event_id(query.get('fixture'))
            if fid_hint is not None:
                odds_by_fid[fid_hint].append((str(error), page, None, None, None))
        except FileNotFoundError:
            query = dict(parse_qsl(urlsplit(str(url or '')).query, keep_blank_values=True))
            fid_hint = _api_football_event_id(query.get('fixture'))
            if fid_hint is not None:
                odds_by_fid[fid_hint].append(('MISSING_NATIVE_RESPONSE_FILE', page, None, None, None))
        except (OSError, ValueError, TypeError):
            query = dict(parse_qsl(urlsplit(str(url or '')).query, keep_blank_values=True))
            fid_hint = _api_football_event_id(query.get('fixture'))
            if fid_hint is not None:
                odds_by_fid[fid_hint].append(('INVALID_API_FOOTBALL_RESPONSE', page, None, None, None))

    af_requested_markets = ('btts', 'correct_score', 'exact_goals', 'team_totals')
    for target, sides in eligible:
        match_id = target['match_id']
        reg_target = dict(
            target,
            score_basis='regulation_90',
            home_name=sides['home']['displayName'],
            away_name=sides['away']['displayName'],
        )
        index.register('api_football_odds', reg_target)
        matches = af_matched_fixtures(fixtures, target, sides, league_id=league_id, cutoff=now.isoformat())
        if len(matches) != 1:
            index.add(match_id, MarketAttempt(
                'api_football_odds', events_url, None, now.isoformat(),
                af_requested_markets, 'NO_UNIQUE_PROVIDER_EVENT', (), None,
                schedule_captured_at=board_capture,
            ))
            continue
        fid, _fx_entry = matches[0]
        ev_proof, ev_cap = fixture_proof[fid]
        odds_entries = odds_by_fid.get(fid, [])
        if not odds_entries:
            index.add(match_id, MarketAttempt(
                'api_football_odds', events_url, None, now.isoformat(),
                af_requested_markets, 'NO_ODDS_RESPONSE', (), None,
                schedule_captured_at=max(board_capture, ev_cap),
            ))
            continue
        for o_status, page, o_proof, o_data, o_cap in odds_entries:
            if o_status == 'VERIFIED' and o_proof is not None and o_data is not None:
                entries = o_data.get('response') or []
                observed = _af_market_keys(entries[0]) if len(entries) == 1 and isinstance(entries[0], dict) else ()
                capture = {
                    'provider': 'api-football',
                    'match_id': match_id,
                    'provider_match_id': str(fid),
                    'competition': competition,
                    'league_id': league_id,
                    'identity_evidence': board_proof,
                    'provider_event_evidence': ev_proof,
                    **o_proof,
                }
                index.add(match_id, MarketAttempt(
                    'api_football_odds',
                    page.get('url', ''),
                    page.get('requested_at'),
                    o_proof['captured_at'],
                    af_requested_markets,
                    'VERIFIED',
                    observed,
                    capture,
                    schedule_captured_at=max(board_capture, ev_cap),
                ))
            else:
                index.add(match_id, MarketAttempt(
                    'api_football_odds',
                    page.get('url', ''),
                    page.get('requested_at'),
                    page.get('captured_at'),
                    af_requested_markets,
                    o_status,
                    (),
                    None,
                    schedule_captured_at=max(board_capture, ev_cap),
                ))


def _oddspapi_receipt_capture_time(receipt):
    if not isinstance(receipt, dict) or has_proxy_time_metadata(receipt):
        return None
    has_cap = any(k in receipt for k in ('captured_at', 'query_time'))
    if has_cap:
        cap = _receipt_capture_time(receipt)
        if cap is None:
            return None
        if receipt.get('fetched_at') is not None:
            fetched = _time(receipt.get('fetched_at'))
            if fetched is None or fetched != cap:
                return None
        return cap
    raw_fetched = receipt.get('fetched_at')
    if not isinstance(raw_fetched, str) or not raw_fetched.strip():
        return None
    return _receipt_capture_time(dict(receipt, captured_at=raw_fetched))


def _oddspapi_observed_markets(payload):
    if not isinstance(payload, dict):
        return ()
    books = payload.get('bookmakerOdds')
    if not isinstance(books, dict):
        return ()
    for book_obj in books.values():
        if not isinstance(book_obj, dict) or book_obj.get('bookmakerIsActive') is False:
            continue
        markets = book_obj.get('markets')
        if not isinstance(markets, dict):
            continue
        cs = markets.get(ODDSPAPI_CS_MARKET_ID)
        if isinstance(cs, dict) and cs.get('marketActive') is not False:
            outcomes = cs.get('outcomes')
            if isinstance(outcomes, dict) and outcomes:
                return ('correct_score',)
    return ()


def _oddspapi_run(run, index, channel, meta):
    now = _time(channel.get('created_at')) if isinstance(channel, dict) else None
    channel_status_view = {key: value for key, value in (channel or {}).items() if key != 'status'}
    if isinstance(channel, dict) and channel.get('quote_time_inferred_from_capture'):
        raise ArchiveInputError('INVALID_ODDSPAPI_REQUEST_CLOCK')

    # Optional ESPN identity board (present when collected via ESPN schedule matching)
    board_proof, board_capture, eligible_by_match = None, None, {}
    competition = channel.get('competition') if isinstance(channel, dict) else None
    identity = meta.get('identity')
    if isinstance(identity, dict):
        board_capture = _oddspapi_receipt_capture_time(identity)
        if board_capture is None or (now is not None and board_capture > now):
            raise ValueError('oddspapi identity receipt predates or lacks clock')
        board_proof, board = _identity_proof(run, identity, board_capture)
        if isinstance(board, dict):
            if competition is None:
                leagues = _objects(board.get('leagues'))
                if len(leagues) == 1 and isinstance(leagues[0].get('slug'), str):
                    competition = leagues[0]['slug']
            if competition and any(lg.get('slug') == competition for lg in _objects(board.get('leagues'))):
                ref_time = now or board_capture
                eligible, _ = af_eligible_targets(board, competition=competition, cutoff=ref_time.isoformat(), now=ref_time)
                for target, sides in eligible:
                    reg = dict(
                        target,
                        score_basis='regulation_90',
                        home_name=sides['home']['displayName'],
                        away_name=sides['away']['displayName'],
                    )
                    eligible_by_match[target['match_id']] = (reg, sides)

    # Optional declared target identities retained in source-metadata.json['targets']
    declared_targets = {}
    for raw_target in _objects(meta.get('targets')):
        t_mid = raw_target.get('match_id')
        if not isinstance(t_mid, str) or not t_mid.strip():
            continue
        t_mid = t_mid.strip()
        if t_mid in eligible_by_match:
            declared_targets[t_mid] = eligible_by_match[t_mid][0]
        elif _time(raw_target.get('kickoff_at')) is not None:
            declared_targets[t_mid] = dict(raw_target, match_id=t_mid, score_basis='regulation_90')

    def _classify_oddspapi_fail_status(entry):
        failure = entry.get('failure') if isinstance(entry.get('failure'), dict) else {}
        category = str(failure.get('category') or '').strip().upper()
        if category == 'TIMEOUT':
            return 'ODDSPAPI_REQUEST_TIMEOUT'
        if isinstance(entry.get('http_status'), int) or isinstance(failure.get('http_status'), int):
            return 'ODDSPAPI_HTTP_ERROR'
        return 'ODDSPAPI_REQUEST_FAILED'

    # Optional /v4/fixtures evidence (present when collected via /v4/fixtures window)
    fx_proof, fx_capture, fx_url_verified, fx_by_fid = None, None, '', {}
    fixtures_meta = meta.get('fixtures')
    if isinstance(fixtures_meta, dict) and fixtures_meta.get('status') != 'FAILED':
        fx_url = fixtures_meta.get('url', fixtures_meta.get('source_url'))
        public_url(fx_url)
        parsed_fx = urlsplit(fx_url)
        if normalize_host(fx_url) != ODDSPAPI_HOST or parsed_fx.path.rstrip('/') != '/v4/fixtures':
            raise ValueError('unexpected oddspapi fixtures endpoint')
        fx_capture = _oddspapi_receipt_capture_time(fixtures_meta)
        if fx_capture is None or (now is not None and fx_capture > now):
            raise ValueError('invalid oddspapi fixtures capture clock')
        fx_proof, fx_data = _verified_response(run, fixtures_meta, fx_capture)
        fx_url_verified = fx_url
        fx_rows = fx_data if isinstance(fx_data, list) else (
            fx_data.get('fixtures') if isinstance(fx_data, dict) and isinstance(fx_data.get('fixtures'), list) else None
        )
        if fx_rows is None:
            raise ValueError('invalid oddspapi fixtures payload')
        for entry in fx_rows:
            if isinstance(entry, dict) and isinstance(entry.get('fixtureId'), str) and entry['fixtureId'].strip():
                fx_by_fid[entry['fixtureId'].strip()] = entry

    fx_sched_cap = max(
        (t for t in (board_capture, fx_capture) if t is not None),
        default=None,
    )

    odds_entries = meta.get('odds')
    if not isinstance(odds_entries, list):
        odds_entries = []

    recorded_match_ids = set()

    def _record_unmatched_target(row, *, fallback_url='', fallback_requested_at=None, fallback_capture=None):
        u_mid = row.get('match_id') if isinstance(row.get('match_id'), str) and row.get('match_id').strip() else None
        if not u_mid:
            index.problems.append({'path': str(run), 'reason': 'INVALID_ODDSPAPI_RECEIPT'})
            return
        u_mid = u_mid.strip()
        raw_u_url = row.get('url', row.get('source_url'))
        u_url = raw_u_url if isinstance(raw_u_url, str) and raw_u_url.strip() else fallback_url
        u_url_ok = False
        if isinstance(u_url, str) and u_url.strip():
            try:
                public_url(u_url)
                u_parsed = urlsplit(u_url)
                u_url_ok = (normalize_host(u_url) == ODDSPAPI_HOST and u_parsed.port in (None, 443))
            except (ValueError, TypeError):
                u_url_ok = False
        has_own_clock = any(k in row for k in ('captured_at', 'query_time', 'fetched_at'))
        u_cap = None
        if has_proxy_time_metadata(row):
            u_status = 'INVALID_ODDSPAPI_REQUEST_CLOCK'
        else:
            u_cap = _oddspapi_receipt_capture_time(row) if has_own_clock else fallback_capture
            if not u_url_ok:
                u_status = 'INVALID_ODDSPAPI_RESPONSE'
            elif u_cap is None or (now is not None and u_cap > now):
                u_status = 'INVALID_ODDSPAPI_REQUEST_CLOCK'
            else:
                reason = str(row.get('reason') or '').strip().upper()
                u_status = (
                    'NO_UNIQUE_PROVIDER_EVENT'
                    if reason in ('AMBIGUOUS_UPSTREAM_MATCH', 'DUPLICATE_UPSTREAM_FIXTURE_ID')
                    else 'NO_UPSTREAM_MATCH'
                )
        reg = (
            eligible_by_match[u_mid][0]
            if u_mid in eligible_by_match
            else (
                declared_targets.get(u_mid)
                if board_proof is None and u_mid in declared_targets
                else (
                    dict(row, match_id=u_mid, score_basis='regulation_90')
                    if board_proof is None and _time(row.get('kickoff_at')) is not None
                    else None
                )
            )
        )
        attempt = MarketAttempt(
            'oddspapi_correct_score',
            u_url if u_url_ok else '',
            row.get('requested_at') or fallback_requested_at,
            u_cap.isoformat() if u_cap is not None else None,
            ('correct_score',),
            u_status,
            (),
            None,
            schedule_captured_at=fx_sched_cap,
        )
        if reg is not None:
            index.register('oddspapi_correct_score', reg)
            index.add(u_mid, attempt)
            recorded_match_ids.add(u_mid)
        elif board_proof is None:
            index.add_unkeyed_oddspapi({
                'match_id': u_mid,
                'competition': row.get('competition') or competition,
                'tournament_id': row.get('tournament_id') if type(row.get('tournament_id')) is int else None,
                'unmatched_only': True,
            }, attempt)
            recorded_match_ids.add(u_mid)

    for row in odds_entries:
        if not isinstance(row, dict):
            index.problems.append({'path': str(run), 'reason': 'INVALID_ODDSPAPI_RECEIPT'})
            continue
        url = row.get('url', row.get('source_url'))
        match_id = row.get('match_id') if isinstance(row.get('match_id'), str) and row.get('match_id').strip() else None
        if row.get('status') in ('UNMATCHED', 'NO_UPSTREAM_MATCH'):
            _record_unmatched_target(
                row,
                fallback_url=fx_url_verified,
                fallback_requested_at=fixtures_meta.get('requested_at') if isinstance(fixtures_meta, dict) else None,
                fallback_capture=fx_capture,
            )
            continue
        if row.get('status') == 'FAILED':
            fail_status = _classify_oddspapi_fail_status(row)
            attempt = MarketAttempt(
                'oddspapi_correct_score',
                url if isinstance(url, str) else '',
                row.get('requested_at'),
                None,
                ('correct_score',),
                fail_status,
                (),
                None,
                schedule_captured_at=board_capture,
            )
            reg = (
                eligible_by_match[match_id][0]
                if match_id and match_id in eligible_by_match
                else (declared_targets.get(match_id) if match_id and board_proof is None else None)
            )
            if reg is not None:
                index.register('oddspapi_correct_score', reg)
                index.add(match_id, attempt)
                recorded_match_ids.add(match_id)
            elif board_proof is None and match_id:
                index.add_unkeyed_oddspapi({
                    'match_id': match_id,
                    'competition': row.get('competition') or competition,
                    'tournament_id': row.get('tournament_id') if type(row.get('tournament_id')) is int else None,
                    'failed_only': True,
                }, attempt)
                recorded_match_ids.add(match_id)
            continue

        o_cap = None
        try:
            public_url(url)
            parsed_url = urlsplit(url)
            if (normalize_host(url) != ODDSPAPI_HOST
                    or parsed_url.port not in (None, 443)
                    or parsed_url.path.rstrip('/') != '/v4/odds'):
                raise ValueError('unexpected oddspapi odds endpoint')
            query = dict(parse_qsl(parsed_url.query, keep_blank_values=True))
            url_fid = query.get('fixtureId')
            item_fid = row.get('provider_match_id')
            url_fid = url_fid.strip() if isinstance(url_fid, str) and url_fid.strip() else None
            item_fid = str(item_fid).strip() if isinstance(item_fid, str) and item_fid.strip() else None
            fid = item_fid or url_fid
            if fid is None or (url_fid is not None and item_fid is not None and url_fid != item_fid):
                raise ArchiveInputError('INVALID_EVENT_REQUEST_BINDING')
            o_cap = _oddspapi_receipt_capture_time(row)
            if o_cap is None or (now is not None and o_cap > now):
                raise ArchiveInputError('INVALID_ODDSPAPI_REQUEST_CLOCK')
            require_eligible_source_status(channel_status_view)
            o_proof, payload = _verified_response(run, row, o_cap)
            if (not isinstance(payload, dict)
                    or str(payload.get('fixtureId', '')).strip() != fid
                    or payload.get('error') or payload.get('errors') or payload.get('errorCode')):
                raise ValueError('invalid oddspapi odds response')
            fx_meta = fx_by_fid.get(fid)
            ev_meta = dict(fx_meta or {})
            for k in ('sportId', 'tournamentId', 'participant1Name', 'participant2Name', 'startTime', 'statusId', 'statusName'):
                val = payload.get(k)
                if val is None:
                    continue
                if k in ev_meta and ev_meta[k] is not None:
                    if k == 'startTime':
                        if _time(ev_meta[k]) != _time(val):
                            raise ValueError('oddspapi fixtures/odds startTime conflict')
                    elif str(ev_meta[k]).strip() != str(val).strip():
                        raise ValueError(f'oddspapi fixtures/odds {k} conflict')
                ev_meta[k] = val
            if not _is_oddspapi_pregame(ev_meta):
                raise ValueError('oddspapi fixture is not pre-game')
            sport_id = ev_meta.get('sportId')
            if sport_id is not None and (isinstance(sport_id, bool) or sport_id != ODDSPAPI_SOCCER_SPORT_ID):
                raise ValueError('oddspapi non-soccer sportId')
            start_dt = _time(ev_meta.get('startTime'))
            home_name = ev_meta.get('participant1Name')
            away_name = ev_meta.get('participant2Name')
            if (start_dt is None
                    or not isinstance(home_name, str) or not home_name.strip()
                    or not isinstance(away_name, str) or not away_name.strip()):
                raise ValueError('missing oddspapi event identity metadata')
            tid = ev_meta.get('tournamentId') if type(ev_meta.get('tournamentId')) is int else row.get('tournament_id')
            row_comp = (
                row.get('competition')
                or competition
                or (ODDSPAPI_TOURNAMENT_ID_TO_COMPETITION.get(tid) if type(tid) is int else None)
            )
            observed = _oddspapi_observed_markets(payload)
            if observed:
                index.inventory['oddspapi_correct_score', f'oddspapi:{tid or row_comp or "unknown"}', 'correct_score'].add(fid)

            # Attach portable capture receipt
            capture = {
                'provider': 'oddspapi',
                'provider_match_id': fid,
                'market_id': ODDSPAPI_CS_MARKET_ID,
                'markets': ['correct_score'],
                **o_proof,
            }
            if row_comp:
                capture['competition'] = row_comp
            if type(tid) is int and tid > 0:
                capture['tournament_id'] = tid
            if board_proof is not None:
                capture['identity_evidence'] = board_proof
            if fx_proof is not None and fid in fx_by_fid:
                capture['provider_event_evidence'] = fx_proof

            sched_cap = max(
                (t for t in (board_capture, fx_capture) if t is not None),
                default=None,
            )

            # Match against ESPN eligible targets if identity board was retained
            matched_reg = None
            if match_id and match_id in eligible_by_match:
                reg, sides = eligible_by_match[match_id]
                if match_oddspapi_fixtures([dict(ev_meta, fixtureId=fid)], reg, sides, tournament_id=tid, cutoff=o_cap.isoformat()):
                    matched_reg = reg
            elif eligible_by_match:
                hits = [
                    reg for reg, sides in eligible_by_match.values()
                    if match_oddspapi_fixtures([dict(ev_meta, fixtureId=fid)], reg, sides, tournament_id=tid, cutoff=o_cap.isoformat())
                ]
                if len(hits) == 1:
                    matched_reg = hits[0]
                    match_id = matched_reg['match_id']

            if matched_reg is not None:
                capture['match_id'] = matched_reg['match_id']
                index.register('oddspapi_correct_score', matched_reg)
                index.add(matched_reg['match_id'], MarketAttempt(
                    'oddspapi_correct_score',
                    url,
                    row.get('requested_at'),
                    o_proof['captured_at'],
                    ('correct_score',),
                    'VERIFIED',
                    observed,
                    capture,
                    schedule_captured_at=sched_cap,
                ))
                recorded_match_ids.add(matched_reg['match_id'])
            elif board_proof is not None:
                # Run included an ESPN identity board, yet OddsPapi event did not uniquely match it: fail closed.
                if match_id and match_id in eligible_by_match:
                    reg, _sides = eligible_by_match[match_id]
                    index.register('oddspapi_correct_score', reg)
                    index.add(match_id, MarketAttempt(
                        'oddspapi_correct_score',
                        url,
                        row.get('requested_at'),
                        o_proof['captured_at'],
                        ('correct_score',),
                        'INVALID_EVENT_REQUEST_BINDING',
                        (),
                        None,
                        schedule_captured_at=sched_cap,
                    ))
                    recorded_match_ids.add(match_id)
            else:
                meta_target = {
                    'match_id': match_id,
                    'competition': row_comp,
                    'tournament_id': tid if type(tid) is int else None,
                    'kickoff_at': start_dt.isoformat(),
                    'home_name': home_name.strip(),
                    'away_name': away_name.strip(),
                }
                if match_id:
                    capture['match_id'] = match_id
                    recorded_match_ids.add(match_id)
                index.add_unkeyed_oddspapi(meta_target, MarketAttempt(
                    'oddspapi_correct_score',
                    url,
                    row.get('requested_at'),
                    o_proof['captured_at'],
                    ('correct_score',),
                    'VERIFIED',
                    observed,
                    capture,
                    schedule_captured_at=sched_cap,
                ))
        except ArchiveInputError as error:
            if match_id and match_id in eligible_by_match:
                reg, _sides = eligible_by_match[match_id]
                index.register('oddspapi_correct_score', reg)
                index.add(match_id, MarketAttempt(
                    'oddspapi_correct_score',
                    url if isinstance(url, str) else '',
                    row.get('requested_at'),
                    o_cap.isoformat() if o_cap is not None else None,
                    ('correct_score',),
                    str(error),
                    (),
                    None,
                    schedule_captured_at=board_capture,
                ))
                recorded_match_ids.add(match_id)
        except FileNotFoundError:
            if match_id and match_id in eligible_by_match:
                reg, _sides = eligible_by_match[match_id]
                index.register('oddspapi_correct_score', reg)
                index.add(match_id, MarketAttempt(
                    'oddspapi_correct_score',
                    url if isinstance(url, str) else '',
                    row.get('requested_at'),
                    None,
                    ('correct_score',),
                    'MISSING_NATIVE_RESPONSE_FILE',
                    (),
                    None,
                    schedule_captured_at=board_capture,
                ))
                recorded_match_ids.add(match_id)
        except (OSError, ValueError, TypeError):
            if match_id and match_id in eligible_by_match:
                reg, _sides = eligible_by_match[match_id]
                index.register('oddspapi_correct_score', reg)
                index.add(match_id, MarketAttempt(
                    'oddspapi_correct_score',
                    url if isinstance(url, str) else '',
                    row.get('requested_at'),
                    None,
                    ('correct_score',),
                    'INVALID_ODDSPAPI_RESPONSE',
                    (),
                    None,
                    schedule_captured_at=board_capture,
                ))
                recorded_match_ids.add(match_id)

    # Register explicit per-match unmatched discovery records from source-metadata.json['unmatched_targets']
    for raw_unmatched in _objects(meta.get('unmatched_targets')):
        u_mid = raw_unmatched.get('match_id')
        if isinstance(u_mid, str) and u_mid.strip() in recorded_match_ids:
            continue
        _record_unmatched_target(
            raw_unmatched,
            fallback_url=fx_url_verified,
            fallback_requested_at=fixtures_meta.get('requested_at') if isinstance(fixtures_meta, dict) else None,
            fallback_capture=fx_capture,
        )

    # If /v4/fixtures failed before /v4/odds, register any targeted matches not already recorded in meta['odds'].
    if isinstance(fixtures_meta, dict) and fixtures_meta.get('status') == 'FAILED':
        fx_fail_status = _classify_oddspapi_fail_status(fixtures_meta)
        fx_url = fixtures_meta.get('url', fixtures_meta.get('source_url'))
        fx_url_str = fx_url if isinstance(fx_url, str) else ''
        fx_target_ids = []
        raw_tids = fixtures_meta.get('target_match_ids')
        if isinstance(raw_tids, list):
            for tid_val in raw_tids:
                if isinstance(tid_val, str) and tid_val.strip() and tid_val.strip() not in fx_target_ids:
                    fx_target_ids.append(tid_val.strip())
        for tid_val in declared_targets:
            if tid_val not in fx_target_ids:
                fx_target_ids.append(tid_val)
        for tid_val in fx_target_ids:
            if tid_val in recorded_match_ids:
                continue
            reg = (
                eligible_by_match[tid_val][0]
                if tid_val in eligible_by_match
                else (declared_targets.get(tid_val) if board_proof is None else None)
            )
            attempt = MarketAttempt(
                'oddspapi_correct_score',
                fx_url_str,
                fixtures_meta.get('requested_at'),
                None,
                ('correct_score',),
                fx_fail_status,
                (),
                None,
                schedule_captured_at=board_capture,
            )
            if reg is not None:
                index.register('oddspapi_correct_score', reg)
                index.add(tid_val, attempt)
                recorded_match_ids.add(tid_val)
            elif board_proof is None:
                index.add_unkeyed_oddspapi({
                    'match_id': tid_val,
                    'competition': fixtures_meta.get('competition') or competition,
                    'tournament_id': fixtures_meta.get('tournament_id') if type(fixtures_meta.get('tournament_id')) is int else None,
                    'failed_only': True,
                }, attempt)
                recorded_match_ids.add(tid_val)

    # Register remaining declared metadata['targets'] when /v4/fixtures succeeded (e.g. empty or no unique match)
    if fx_proof is not None:
        fx_target_ids = []
        for tid_val in declared_targets:
            if tid_val not in fx_target_ids:
                fx_target_ids.append(tid_val)
        raw_tids = fixtures_meta.get('target_match_ids') if isinstance(fixtures_meta, dict) else None
        if isinstance(raw_tids, list):
            for tid_val in raw_tids:
                if isinstance(tid_val, str) and tid_val.strip() and tid_val.strip() not in fx_target_ids:
                    fx_target_ids.append(tid_val.strip())
        fx_entries = list(fx_by_fid.values())
        fx_tid = fixtures_meta.get('tournament_id') if isinstance(fixtures_meta, dict) else None
        for tid_val in fx_target_ids:
            if tid_val in recorded_match_ids:
                continue
            reg = (
                eligible_by_match[tid_val][0]
                if tid_val in eligible_by_match
                else (declared_targets.get(tid_val) if board_proof is None else None)
            )
            if reg is None:
                continue
            index.register('oddspapi_correct_score', reg)
            # Determine whether this target had no unique match in the verified /v4/fixtures payload
            matched_count = None
            if tid_val in eligible_by_match:
                _, sides = eligible_by_match[tid_val]
                ref_cutoff = (fx_capture or now or board_capture).isoformat()
                t_tid = fx_tid if type(fx_tid) is int else reg.get('tournament_id')
                matched_count = len(match_oddspapi_fixtures(
                    fx_entries, reg, sides, tournament_id=t_tid, cutoff=ref_cutoff,
                ))
            if matched_count == 1:
                continue
            u_status = 'NO_UNIQUE_PROVIDER_EVENT' if matched_count and matched_count > 1 else 'NO_UPSTREAM_MATCH'
            index.add(tid_val, MarketAttempt(
                'oddspapi_correct_score',
                fx_url_verified,
                fixtures_meta.get('requested_at') if isinstance(fixtures_meta, dict) else None,
                fx_capture.isoformat() if fx_capture is not None else None,
                ('correct_score',),
                u_status,
                (),
                None,
                schedule_captured_at=fx_sched_cap,
            ))
            recorded_match_ids.add(tid_val)


def _standalone_oddspapi_run(run, index):
    meta = _read_json(run / 'source-metadata.json')
    if not isinstance(meta, dict):
        raise ValueError('missing oddspapi source metadata')
    index.runs['oddspapi:STANDALONE'] += 1
    _oddspapi_run(run, index, {'provider': 'oddspapi', 'status': 'VALIDATED'}, meta)


def _league_run(run, index):
    channel = _read_json(run / 'market-channel.json')
    if not isinstance(channel, dict):
        raise ValueError('market channel must be an object')
    raw_provider = channel.get('provider')
    if raw_provider == 'infersports':
        provider = 'infersports'
    elif raw_provider == 'api-football':
        provider = 'api-football'
    elif raw_provider == 'oddspapi':
        provider = 'oddspapi'
    else:
        provider = 'the-odds-api'
    status = channel.get('status')
    channel_status = status if status in (
        'VALIDATED', 'NO_VALID_QUOTES', 'COLLECTION_FAILED', 'MISSING_CREDENTIAL',
        'NO_FUTURE_FIXTURES', 'NO_ELIGIBLE_FIXTURES', 'STOPPED_UPSTREAM_LIMIT',
        'PARTIAL', 'DISABLED',
    ) else 'OTHER'
    index.runs[f'{provider}:{channel_status}'] += 1
    failure = channel.get('failure')
    if isinstance(failure, dict):
        category = failure.get('category')
        http_status = failure.get('http_status')
        if not isinstance(category, str) or not re.fullmatch(r'[A-Z_]+', category):
            category = 'OTHER'
        index.failures[provider, category, http_status if type(http_status) == int else 0] += 1
    if provider == 'oddspapi':
        if status == 'MISSING_CREDENTIAL':
            return
        meta_path = run / 'source-metadata.json'
        if not meta_path.is_file():
            if status in ('COLLECTION_FAILED', 'STOPPED_UPSTREAM_LIMIT', 'NO_ELIGIBLE_FIXTURES', 'NO_VALID_QUOTES'):
                return
            raise ValueError('missing oddspapi source metadata')
        meta = _read_json(meta_path)
        if not isinstance(meta, dict):
            raise ValueError('missing oddspapi source metadata')
        if (status == 'NO_ELIGIBLE_FIXTURES'
                and not _objects(meta.get('targets'))
                and not _objects(meta.get('unmatched_targets'))
                and not _objects(meta.get('odds'))):
            return
        _oddspapi_run(run, index, channel, meta)
        return
    if provider == 'api-football':
        if status in ('COLLECTION_FAILED', 'MISSING_CREDENTIAL', 'NO_ELIGIBLE_FIXTURES'):
            return
        meta = _read_json(run / 'source-metadata.json')
        if not isinstance(meta, dict):
            raise ValueError('missing api-football source metadata')
        _api_football_run(run, index, channel, meta)
        return
    if provider != 'the-odds-api' or status in ('COLLECTION_FAILED', 'MISSING_CREDENTIAL'):
        return
    meta = _read_json(run / 'source-metadata.json')
    if not isinstance(meta, dict) or not isinstance(meta.get('odds'), dict) or not isinstance(meta.get('identity'), dict):
        raise ValueError('missing league source metadata')
    _league_result(run, index, channel, meta['odds'], meta['identity'], extra_odds=meta.get('extra_odds'))


def _is_standalone_oddspapi_metadata(path):
    parent = path.parent
    if (parent / 'market-channel.json').is_file() or (parent / 'requests.json').is_file():
        return False
    if any(parent.glob('oddspapi-cs-*.json')):
        return True
    try:
        meta = _read_json(path)
        return isinstance(meta, dict) and meta.get('provider') == 'oddspapi'
    except (OSError, ValueError, TypeError):
        return False


def load_native_market_index(data_root=None, *, market_paths=()):
    """Index event/league run roots, run directories, or their primary JSON files."""
    index = NativeMarketIndex()
    roots = [Path(path) for path in market_paths]
    if data_root is not None:
        root = Path(data_root)
        roots.extend(path for path in (root / TEAM_RUNS, root / LEAGUE_RUNS) if path.is_dir())
    manifests = set()
    for path in roots:
        if path.is_file() and path.name in ('requests.json', 'market-channel.json', 'source-metadata.json'):
            manifests.add(path.resolve())
        elif path.is_dir():
            found = set()
            for name in ('requests.json', 'market-channel.json'):
                found.update(p.resolve() for pattern in (name, '*/' + name, 'runs/*/' + name)
                             for p in path.glob(pattern) if p.is_file())
            for pattern in ('source-metadata.json', '*/source-metadata.json', 'runs/*/source-metadata.json'):
                for p in path.glob(pattern):
                    if p.is_file() and _is_standalone_oddspapi_metadata(p):
                        found.add(p.resolve())
            if not found:
                index.problems.append({'path': str(path), 'reason': 'NO_NATIVE_RUN_MANIFESTS'})
            manifests.update(found)
        else:
            index.problems.append({'path': str(path), 'reason': 'NATIVE_ARCHIVE_MISSING_OR_UNRECOGNIZED'})
    for path in sorted(manifests):
        try:
            if path.name == 'requests.json':
                loader = _team_run
            elif path.name == 'source-metadata.json':
                loader = _standalone_oddspapi_run
            else:
                loader = _league_run
            loader(path.parent, index)
        except ArchiveInputError as error:
            index.problems.append({'path': str(path), 'reason': str(error)})
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            index.problems.append({'path': str(path), 'reason': 'INVALID_OR_MISSING_NATIVE_RUN_FILE'})
    return index


def _linked_target(fixture, target):
    if ((_time(fixture.get('kickoff_at')) != _time(target.get('kickoff_at')))
            or (fixture.get('competition') or fixture.get('cohort')) != target.get('competition')):
        return False
    teams = resolve_fixture_team_identities(fixture)
    for side, team in teams.items():
        expected_id = target.get(side + '_id')
        expected_name = target.get(side + '_name')
        if team['identity_conflict']:
            return False
        if expected_id and team['ids'].get('espn') and 'espn:' + team['ids']['espn'] != expected_id:
            return False
        if team['name'] and expected_name and not team['ids'].get('espn') and team['name'].casefold() != expected_name.casefold():
            return False
    return True


def _fixture_espn_board(fixture):
    """Find a retained verified ESPN scoreboard inside fixture evidence to resolve espn:<id> team names."""
    comp = (fixture.get('competition') or fixture.get('cohort') or '').split(':', 1)[0].strip().casefold()
    sources = []
    if isinstance(fixture.get('identity_evidence'), dict):
        sources.append((fixture['identity_evidence'].get('sha256'), fixture['identity_evidence']))
    retained = fixture.get('quote_source_evidence')
    if isinstance(retained, dict):
        sources.extend(retained.items())
    for sha, proof in sources:
        if not isinstance(proof, dict) or not isinstance(sha, str):
            continue
        url = proof.get('url', proof.get('source_url'))
        raw = proof.get('payload')
        if not isinstance(url, str) or not isinstance(raw, str):
            continue
        try:
            public_url(url)
            parsed_url = urlsplit(url)
            if (parsed_url.netloc != 'site.api.espn.com'
                    or (comp and parsed_url.path.rstrip('/') != f'/apis/site/v2/sports/soccer/{comp}/scoreboard')):
                continue
            if hashlib.sha256(raw.encode('utf-8')).hexdigest() != sha:
                continue
            board = json.loads(raw)
            if isinstance(board, dict) and _resolve_espn_board_sides(board, fixture):
                return board
        except (OSError, ValueError, TypeError, KeyError):
            continue
    return None


def _linked_unkeyed_oddspapi_target(fixture, target):
    """Strictly match a standalone / --fixture-id OddsPapi capture against one target fixture."""
    target_mid = target.get('match_id')
    if target_mid is not None and target_mid != fixture.get('match_id'):
        return False
    fx_comp = (fixture.get('competition') or fixture.get('cohort') or '').split(':', 1)[0].strip().casefold()
    tg_comp = target.get('competition')
    if tg_comp and fx_comp and tg_comp.strip().casefold() != fx_comp:
        return False
    tg_tid = target.get('tournament_id')
    if type(tg_tid) is int:
        expected_tid = COMPETITION_TO_ODDSPAPI_TOURNAMENT_ID.get(fx_comp)
        if expected_tid is not None and tg_tid != expected_tid:
            return False
        mapped_comp = ODDSPAPI_TOURNAMENT_ID_TO_COMPETITION.get(tg_tid)
        if mapped_comp is not None and fx_comp and mapped_comp != fx_comp:
            return False
    if target.get('failed_only') or target.get('unmatched_only'):
        return target_mid is not None and target_mid == fixture.get('match_id')
    fx_ko = _time(fixture.get('kickoff_at'))
    tg_ko = _time(target.get('kickoff_at'))
    if fx_ko is None or tg_ko is None or abs(fx_ko - tg_ko) > KICKOFF_TIME_TOLERANCE:
        return False
    board = _fixture_espn_board(fixture)
    teams = resolve_fixture_team_identities(fixture, identity_board=board)
    if any(team['identity_conflict'] for team in teams.values()):
        return False
    cutoff = fixture.get('cutoff_at')
    return (
        _oddspapi_team_matches(teams['home'], target.get('home_name'), competition=fx_comp, cutoff=cutoff)
        and _oddspapi_team_matches(teams['away'], target.get('away_name'), competition=fx_comp, cutoff=cutoff)
    )


def fixture_attempts(fixture, index):
    """Yield attempts linked to the same match, competition, kickoff and directions."""
    match_id = fixture.get('match_id')
    if not isinstance(match_id, str):
        return
    for attempt in index.attempts.get(match_id, {}).values():
        target = index.targets.get(attempt.source, {}).get(match_id)
        if target and (attempt.source, match_id) not in index.target_conflicts and _linked_target(fixture, target):
            yield attempt, target
    for meta_target, attempt in index.unkeyed_oddspapi_attempts.values():
        if _linked_unkeyed_oddspapi_target(fixture, meta_target):
            yield attempt, meta_target


def _capture_key(capture):
    # The SHA already binds the raw payload. Keep distinct claims about the same bytes.
    metadata = {key: value for key, value in capture.items() if key != 'payload'}
    for nested_key in ('identity_evidence', 'provider_event_evidence'):
        nested = metadata.get(nested_key)
        if isinstance(nested, dict):
            metadata[nested_key] = {key: value for key, value in nested.items() if key != 'payload'}
    return digest(metadata)


def supplement_fixture(fixture, native_index, *, as_of=None, sources=None):
    """Return a copy with original market receipts known by its cutoff.

    An explicit as_of limits archive attachment without changing fixture fields.
    Distinct receipt clocks survive even when the response bytes repeat.
    """
    result = dict(fixture)
    cutoff = fixture_cutoff(fixture, as_of)
    if cutoff is None:
        return result
    native = []
    secondary = []
    for attempt, _ in fixture_attempts(fixture, native_index):
        if sources is not None and attempt.source not in sources:
            continue
        known = attempt.available_at
        if attempt.capture and known and known <= cutoff:
            if attempt.source in ('api_football_odds', 'oddspapi_correct_score'):
                secondary.append((known, attempt.capture))
            else:
                native.append((known, attempt.capture))
    prior = fixture.get('candidate_market_captures')
    if prior is not None and not isinstance(prior, list):
        return result
    captures = list(prior or [])
    for known, capture in sorted(native, key=lambda row: (row[0], _capture_key(row[1]))):
        # An attached copy with the same bytes and nominal clock can have invalid timing metadata.
        if capture in captures:
            continue
        captures.append(deepcopy(capture))
    if captures:
        result['candidate_market_captures'] = captures
    prior_secondary = fixture.get('score_market_captures')
    if prior_secondary is None or isinstance(prior_secondary, list):
        sec_captures = list(prior_secondary or [])
        for known, capture in sorted(secondary, key=lambda row: (row[0], _capture_key(row[1]))):
            if capture in sec_captures:
                continue
            sec_captures.append(deepcopy(capture))
        if sec_captures:
            result['score_market_captures'] = sec_captures
    return result


def prepare_candidate_fixture(fixture, data_root):
    """Attach portable prematch market and result receipts for one prediction."""
    try:
        from runtime.research.candidate_elo import load_espn_result_history
    except ModuleNotFoundError:
        from research.candidate_elo import load_espn_result_history

    result = supplement_fixture(fixture, load_native_market_index(data_root))
    if 'elo_history' not in result and (Path(data_root) / 'requests.jsonl').is_file():
        receipts = load_espn_result_history(data_root).receipts_before(result)
        if receipts:
            result['elo_history'] = receipts
    return result
