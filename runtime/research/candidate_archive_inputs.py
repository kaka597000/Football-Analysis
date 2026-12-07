"""Read retained market runs and attach admissible research evidence to a fixture copy."""
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import re
from urllib.parse import urlsplit

try:
    from runtime.automation.market_identity import scheduled_competition
    from runtime.automation.market_snapshot import SCOPES, scheduled_targets, team_identity
    from runtime.research.candidate_market_features import (
        ODDS_HOST, native_odds_request, require_eligible_source_status, source_receipt_matches,
    )
    from runtime.quote_contract import (
        aware, digest, has_proxy_time_metadata, public_url, resolve_fixture_team_identities,
        retained_capture_time, safe_content,
    )
except ModuleNotFoundError:
    from automation.market_identity import scheduled_competition
    from automation.market_snapshot import SCOPES, scheduled_targets, team_identity
    from research.candidate_market_features import (
        ODDS_HOST, native_odds_request, require_eligible_source_status, source_receipt_matches,
    )
    from quote_contract import (
        aware, digest, has_proxy_time_metadata, public_url, resolve_fixture_team_identities,
        retained_capture_time, safe_content,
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

    @property
    def signature(self):
        return (self.source, self.url, self.requested_at, self.captured_at, self.status,
                _capture_key(self.capture) if self.capture else None)

    @property
    def available_at(self):
        captured = _time(self.captured_at)
        identity = (self.capture or {}).get('identity_evidence', {})
        return max(captured, _time(identity.get('captured_at')) or captured) if captured else None


@dataclass
class NativeMarketIndex:
    targets: dict = field(default_factory=lambda: defaultdict(dict))
    attempts: dict = field(default_factory=lambda: defaultdict(dict))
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


def _league_result(run, index, channel, odds, identity):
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
    for event, sides in eligible:
        match_id = 'espn:' + event['id']
        target = {'match_id': match_id, 'competition': competition, 'cohort': competition,
                  'stage': SCOPES[competition][2], 'score_basis': 'regulation_90', 'kickoff_at': event['date']}
        for side in ('home', 'away'):
            target[side + '_id'] = 'espn:' + sides[side]['id']
            target[side + '_name'] = sides[side]['displayName']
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
                                         markets, status, observed, capture))


def _league_run(run, index):
    channel = _read_json(run / 'market-channel.json')
    if not isinstance(channel, dict):
        raise ValueError('market channel must be an object')
    provider = 'infersports' if channel.get('provider') == 'infersports' else 'the-odds-api'
    status = channel.get('status')
    channel_status = status if status in ('VALIDATED', 'NO_VALID_QUOTES', 'COLLECTION_FAILED', 'MISSING_CREDENTIAL',
                                          'NO_FUTURE_FIXTURES', 'PARTIAL', 'DISABLED') else 'OTHER'
    index.runs[f'{provider}:{channel_status}'] += 1
    failure = channel.get('failure')
    if isinstance(failure, dict):
        category = failure.get('category')
        http_status = failure.get('http_status')
        if not isinstance(category, str) or not re.fullmatch(r'[A-Z_]+', category):
            category = 'OTHER'
        index.failures[provider, category, http_status if type(http_status) == int else 0] += 1
    if provider != 'the-odds-api' or status in ('COLLECTION_FAILED', 'MISSING_CREDENTIAL'):
        return
    meta = _read_json(run / 'source-metadata.json')
    if not isinstance(meta, dict) or not isinstance(meta.get('odds'), dict) or not isinstance(meta.get('identity'), dict):
        raise ValueError('missing league source metadata')
    _league_result(run, index, channel, meta['odds'], meta['identity'])


def load_native_market_index(data_root=None, *, market_paths=()):
    """Index event/league run roots, run directories, or their primary JSON files."""
    index = NativeMarketIndex()
    roots = [Path(path) for path in market_paths]
    if data_root is not None:
        root = Path(data_root)
        roots.extend(path for path in (root / TEAM_RUNS, root / LEAGUE_RUNS) if path.is_dir())
    manifests = set()
    for path in roots:
        if path.is_file() and path.name in ('requests.json', 'market-channel.json'):
            manifests.add(path.resolve())
        elif path.is_dir():
            found = set()
            for name in ('requests.json', 'market-channel.json'):
                found.update(p.resolve() for pattern in (name, '*/' + name, 'runs/*/' + name)
                             for p in path.glob(pattern) if p.is_file())
            if not found:
                index.problems.append({'path': str(path), 'reason': 'NO_NATIVE_RUN_MANIFESTS'})
            manifests.update(found)
        else:
            index.problems.append({'path': str(path), 'reason': 'NATIVE_ARCHIVE_MISSING_OR_UNRECOGNIZED'})
    for path in sorted(manifests):
        try:
            loader = _team_run if path.name == 'requests.json' else _league_run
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


def fixture_attempts(fixture, index):
    """Yield attempts linked to the same match, competition, kickoff and directions."""
    match_id = fixture.get('match_id')
    if not isinstance(match_id, str):
        return
    for attempt in index.attempts.get(match_id, {}).values():
        target = index.targets.get(attempt.source, {}).get(match_id)
        if target and (attempt.source, match_id) not in index.target_conflicts and _linked_target(fixture, target):
            yield attempt, target


def _capture_key(capture):
    # The SHA already binds the raw payload. Keep distinct claims about the same bytes.
    metadata = {key: value for key, value in capture.items() if key != 'payload'}
    identity = metadata.get('identity_evidence')
    if isinstance(identity, dict):
        metadata['identity_evidence'] = {key: value for key, value in identity.items() if key != 'payload'}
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
    for attempt, _ in fixture_attempts(fixture, native_index):
        if sources is not None and attempt.source not in sources:
            continue
        known = attempt.available_at
        if attempt.capture and known and known <= cutoff:
            native.append((known, attempt.capture))
    prior = fixture.get('candidate_market_captures')
    if prior is not None and not isinstance(prior, list):
        return result
    captures = list(prior or [])
    for known, capture in sorted(native, key=lambda row: (row[0], _capture_key(row[1]))):
        # An attached copy with the same bytes and nominal clock can have invalid timing metadata.
        if capture in captures:
            continue
        portable = dict(capture)
        if 'identity_evidence' in portable:
            portable['identity_evidence'] = dict(portable['identity_evidence'])
        captures.append(portable)
    if captures:
        result['candidate_market_captures'] = captures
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
