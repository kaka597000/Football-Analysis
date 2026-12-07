"""Reconstruct a competition Elo from capture-backed ESPN regulation results.

``fixture['elo_history']`` accepts retained capture receipts with ``url``,
``sha256``, ``captured_at`` and the original response text as ``payload``. The
archive adapter ``load_espn_result_history`` provides the same reconstruction
from the collector's archived request journal and raw bytes, indexed for reuse.
"""

from bisect import bisect_left
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
import gzip
import hashlib
import json
from math import isclose
from pathlib import Path
import re
from types import MappingProxyType
from urllib.parse import parse_qs, urlsplit
import zlib
from zoneinfo import ZoneInfo

try:
    from runtime.quote_contract import (
        aware, digest, has_proxy_time_metadata, public_url, resolve_fixture_team_identities, retained_capture_time,
    )
except ModuleNotFoundError:
    from quote_contract import (
        aware, digest, has_proxy_time_metadata, public_url, resolve_fixture_team_identities, retained_capture_time,
    )


VERSION = 'WCPP-SHADOW-ELO-1'
INITIAL_RATING = 1500.0
K_FACTOR = 20.0
RATING_SCALE = 400.0
_FT = 'STATUS_FULL_TIME'
_AET = 'STATUS_FINAL_AET'
_PEN = 'STATUS_FINAL_PEN'
_REGULATION_DURATION = timedelta(minutes=90)
_MAX_CAPTURE_BYTES = 12_000_000
_MAX_TIME = datetime.max.replace(tzinfo=timezone.utc)
_BAD_CAPTURE = (
    AttributeError, EOFError, KeyError, OSError, OverflowError, RecursionError, TypeError, ValueError, zlib.error,
)
_PROVIDER_ID = re.compile(r'[1-9][0-9]{0,19}')
_SHA = re.compile(r'[0-9a-f]{64}')
_COMPETITION = r'[a-z0-9]+(?:[._-][a-z0-9]+)*'
_ESPN_ROUTE = re.compile(rf'/apis/site/v2/sports/soccer/({_COMPETITION})/(scoreboard|summary)')
_ESPN_DATE = re.compile(r'([0-9]{8})(?:-([0-9]{8}))?')
_ESPN_TIMEZONE = ZoneInfo('America/New_York')


@dataclass(frozen=True)
class _Endpoint:
    competition: str
    kind: str
    event_id: str | None = None
    dates: tuple[date, date] | None = None

    def includes(self, kickoff):
        if self.dates is None:
            return True
        first, last = self.dates
        days = kickoff.date(), kickoff.astimezone(_ESPN_TIMEZONE).date()
        return any(first <= day <= last for day in days)


@dataclass(frozen=True, order=True)
class _Receipt:
    captured_at: datetime
    url: str
    sha256: str
    requested_at: str = ''

    def evidence(self):
        data = {'url': self.url, 'sha256': self.sha256, 'captured_at': self.captured_at.isoformat()}
        if self.requested_at:
            data['request_started_at'] = self.requested_at
        return data


@dataclass(frozen=True)
class _Match:
    match_id: str
    kickoff: datetime
    home: str
    away: str
    home_goals: int
    away_goals: int


@dataclass(frozen=True)
class _Observation:
    match: _Match
    receipt: _Receipt

    def evidence(self):
        return {
            'match_id': self.match.match_id, 'kickoff_at': self.match.kickoff.isoformat(),
            'home_id': self.match.home, 'away_id': self.match.away,
            'home_goals': self.match.home_goals, 'away_goals': self.match.away_goals,
            'capture_receipt': self.receipt.evidence(),
        }


@dataclass(frozen=True)
class _ResultHistory:
    by_competition: MappingProxyType
    root: Path | None = None

    def _before(self, competition, cutoff):
        observations = self.by_competition.get(competition, ())
        end = bisect_left(observations, cutoff, key=lambda row: row.receipt.captured_at)
        return observations[:end]

    def prior(self, competition, match_id, cutoff):
        chosen = {}
        conflicts = set()
        for observation in self._before(competition, cutoff):
            event_id = observation.match.match_id
            if event_id == match_id:
                continue
            first = chosen.setdefault(event_id, observation)
            if first.match != observation.match:
                conflicts.add(event_id)
        return [chosen[event_id] for event_id in sorted(chosen) if event_id not in conflicts]

    def receipts_before(self, fixture):
        """Return portable ESPN capture receipts for this fixture's cutoff.

        Use the returned list as ``elo_history`` on a copy of the fixture. The
        first capture of each distinct result variant is preserved, including
        conflicting finals. Every native event in a selected response remains
        visible on replay. Digest checks are repeated on the original bytes.
        """
        if self.root is None:
            raise ValueError('materialization requires a retained collector archive')
        try:
            _, competition, _, cutoff = _fixture_context(fixture)
        except _BAD_CAPTURE:
            return []
        first = {}
        for row in self._before(competition, cutoff):
            first.setdefault(row.match, row.receipt)
        return [dict(receipt.evidence(), payload=_archive_bytes(self.root, receipt.sha256).decode('utf-8'))
                for receipt in sorted(set(first.values()))]


def _utc(value):
    return aware(value).astimezone(timezone.utc)


def _provider_id(value):
    if type(value) is int:
        value = str(value)
    if isinstance(value, str) and _PROVIDER_ID.fullmatch(value):
        return f'espn:{value}'
    raise ValueError('explicit ESPN ID required')


def _match_id(value):
    if isinstance(value, str) and value.startswith('espn:'):
        return _provider_id(value[5:])
    raise ValueError('namespaced ESPN event ID required')


def _endpoint(url):
    public_url(url)
    parsed = urlsplit(url)
    route = _ESPN_ROUTE.fullmatch(parsed.path)
    if parsed.netloc != 'site.api.espn.com' or route is None:
        raise ValueError('official ESPN result endpoint required')
    competition, kind = route.groups()
    query = parse_qs(parsed.query, keep_blank_values=True)
    if kind == 'summary':
        event_id, = query.get('event', [])
        return _Endpoint(competition, kind, event_id=_provider_id(event_id))
    if 'dates' not in query:
        return _Endpoint(competition, kind)
    value, = query['dates']
    span = _ESPN_DATE.fullmatch(value)
    if span is None:
        raise ValueError('explicit scoreboard calendar range required')
    first, last = (date.fromisoformat(part or span[1]) for part in span.groups())
    if first > last:
        raise ValueError('invalid scoreboard calendar range')
    return _Endpoint(competition, kind, dates=(first, last))


def _receipt(data):
    url, sha256 = data['url'], data['sha256']
    if not isinstance(url, str) or not isinstance(sha256, str) or not _SHA.fullmatch(sha256):
        raise ValueError('retained source URL and SHA-256 required')
    if has_proxy_time_metadata(data):
        raise ValueError('authentic capture time required')
    captured_at = _utc(data['captured_at'])
    retained_capture_time(data, cutoff=_MAX_TIME, expected=captured_at)
    starts = {_utc(data[key]) for key in ('requested_at', 'request_started_at') if data.get(key) is not None}
    if len(starts) > 1:
        raise ValueError('conflicting result request times')
    return _Receipt(captured_at, url, sha256, starts.pop().isoformat() if starts else '')


def _checked_bytes(raw, sha256):
    if len(raw) > _MAX_CAPTURE_BYTES or hashlib.sha256(raw).hexdigest() != sha256:
        raise ValueError('result response bytes differ from the capture receipt')
    return raw


def _archive_bytes(root, sha256):
    with gzip.open(root / 'raw' / f'{sha256}.json.gz', 'rb') as handle:
        return _checked_bytes(handle.read(_MAX_CAPTURE_BYTES + 1), sha256)


def _unique_json_object(items):
    result = dict(items)
    if len(result) != len(items):
        raise ValueError('ambiguous repeated key in retained result response')
    return result


def _inline_bytes(data, receipt):
    raw = data.get('payload')
    if isinstance(raw, str):
        raw = raw.encode('utf-8')
    if not isinstance(raw, bytes):
        raise ValueError('retained original result response text required')
    return _checked_bytes(raw, receipt.sha256)


def _native_events(raw, endpoint):
    response = json.loads(raw.decode('utf-8'), object_pairs_hook=_unique_json_object)
    if endpoint.kind == 'summary':
        header = response['header']
        if header['league']['slug'] != endpoint.competition or _provider_id(header['id']) != endpoint.event_id:
            raise ValueError('summary identity differs from its request')
        return [header], response.get('format')
    leagues, events = response['leagues'], response['events']
    if not isinstance(leagues, list) or len(leagues) != 1 or leagues[0]['slug'] != endpoint.competition:
        raise ValueError('scoreboard competition differs from its request')
    if not isinstance(events, list):
        raise ValueError('scoreboard event list required')
    return events, None


def _sides(competition):
    teams = competition['competitors']
    if not isinstance(teams, list) or len(teams) != 2:
        raise ValueError('exact pair of competitors required')
    sides = {side['homeAway']: side for side in teams}
    home, away = sides['home'], sides['away']
    ids = [_provider_id(side['team']['id']) for side in (home, away)]
    for team_id, side in zip(ids, (home, away)):
        if 'id' in side and _provider_id(side['id']) != team_id:
            raise ValueError('competitor and team IDs disagree')
    if ids[0] == ids[1]:
        raise ValueError('distinct teams required')
    return ids, (home, away)


def _event_competition(event):
    match_id = _provider_id(event['id'])
    competition, = event['competitions']
    if _provider_id(competition['id']) != match_id:
        raise ValueError('event and fixture identities differ')
    kickoff = _utc(competition['date'])
    if (('date' in event and _utc(event['date']) != kickoff)
            or ('startDate' in competition and _utc(competition['startDate']) != kickoff)
            or event.get('timeValid') is False or competition.get('timeValid') is False):
        raise ValueError('unverified kickoff')
    return match_id, kickoff, competition


def _score(value):
    if isinstance(value, str) and re.fullmatch(r'[0-9]{1,2}', value):
        value = int(value)
    if type(value) not in (int, float) or not 0 <= value <= 99 or value != int(value):
        raise ValueError('invalid native football score')
    return int(value)


def _period_score(competitor, status):
    final = _score(competitor['score'])
    lines = competitor.get('linescores')
    shootout = competitor.get('shootoutScore')
    if status == _FT and shootout is None and (lines is None or lines == []):
        return final
    if not isinstance(lines, list) or len(lines) not in {_FT: (2,), _AET: (4,), _PEN: (3, 5)}[status]:
        raise ValueError('no verifiable regulation period scores')
    has_shootout = status == _PEN
    if has_shootout != (shootout is not None):
        raise ValueError('finish status disagrees with the shootout score')
    periods = list(range(1, len(lines) + 1))
    if has_shootout:
        periods[-1] = 5
    scores = []
    for period, line in zip(periods, lines):
        if 'period' in line and line['period'] != period:
            raise ValueError('ambiguous period order')
        score = _score(line.get('value', line.get('displayValue')))
        if 'displayValue' in line and _score(line['displayValue']) != score:
            raise ValueError('conflicting period scores')
        scores.append(score)
    if has_shootout and scores.pop() != _score(shootout):
        raise ValueError('last period differs from the shootout score')
    if sum(scores) != final:
        raise ValueError('periods disagree with the non-shootout final score')
    return sum(scores[:2])


def _finish(status):
    detail = status['type']
    name = detail['name']
    if name not in (_FT, _AET, _PEN) or detail.get('state') != 'post' or detail.get('completed') is not True:
        raise ValueError('native regulation or extra-time final status required')
    if 'period' in status and status['period'] != {_FT: 2, _AET: 4, _PEN: 5}[name]:
        raise ValueError('finish period disagrees with the status')
    return name


def _native_match(event, summary_format):
    match_id, kickoff, competition = _event_competition(event)
    status = _finish(competition['status'])
    if 'status' in event and _finish(event['status']) != status:
        raise ValueError('event and competition finish statuses disagree')
    regulation = (summary_format if summary_format is not None else competition['format'])['regulation']
    if regulation['periods'] != 2 or regulation.get('clock', 2700) != 2700:
        raise ValueError('native two-half regulation format required')
    (home, away), competitors = _sides(competition)
    home_goals, away_goals = (_period_score(team, status) for team in competitors)
    if status == _PEN:
        scores = tuple((_score(team['score']), _score(team['shootoutScore'])) for team in competitors)
        if scores[0][0] != scores[1][0] or scores[0][1] == scores[1][1]:
            raise ValueError('scores inconsistent with a decided shootout')
    return _Match(match_id, kickoff, home, away, home_goals, away_goals)


def _native_results(raw, endpoint):
    events, summary_format = _native_events(raw, endpoint)
    results = []
    for event in events:
        try:
            match = _native_match(event, summary_format)
            if endpoint.includes(match.kickoff):
                results.append(match)
        except _BAD_CAPTURE:
            continue
    return tuple(results)


def _observed_results(matches, receipt):
    for match in matches:
        if receipt.captured_at - match.kickoff >= _REGULATION_DURATION:
            yield _Observation(match, receipt)


def _index(observations, root=None):
    return _ResultHistory(MappingProxyType({
        competition: tuple(sorted(set(rows), key=lambda row: (row.receipt, row.match.match_id)))
        for competition, rows in observations.items()
    }), root)


def load_espn_result_history(data_root):
    """Verify archived ESPN captures and index them for repeated fixture calls.

    ``requests.jsonl`` binds each raw response hash, public endpoint and actual
    capture clock. The digest covers the uncompressed ``raw/<sha256>.json.gz``
    response. Normalized result ledgers and later capture times are not used to
    infer a historical first-known timestamp.
    """
    root = Path(data_root).resolve()
    parsed = {}
    observations = defaultdict(list)
    with (root / 'requests.jsonl').open('rb') as journal:
        for line in journal:
            try:
                entry = json.loads(line, object_pairs_hook=_unique_json_object)
                if entry.get('status') != 'OK':
                    continue
                raw = entry['raw']
                receipt = _receipt({
                    'url': entry['source_url'], 'sha256': raw['sha256'], 'captured_at': entry['captured_at'],
                    'request_started_at': entry['started_at'],
                })
                if (raw['source_url'] != receipt.url or _utc(raw['captured_at']) != receipt.captured_at
                        or raw['path'] != f'raw/{receipt.sha256}.json.gz'):
                    continue
                endpoint = _endpoint(receipt.url)
                key = endpoint, receipt.sha256
                if key not in parsed:
                    parsed[key] = ()
                    parsed[key] = _native_results(_archive_bytes(root, receipt.sha256), endpoint)
                observations[endpoint.competition].extend(_observed_results(parsed[key], receipt))
            except _BAD_CAPTURE:
                continue
    return _index(observations, root)


def _inline_history(captures):
    observations = defaultdict(list)
    for capture in captures:
        try:
            receipt = _receipt(capture)
            endpoint = _endpoint(receipt.url)
            matches = _native_results(_inline_bytes(capture, receipt), endpoint)
            observations[endpoint.competition].extend(_observed_results(matches, receipt))
        except _BAD_CAPTURE:
            continue
    return _index(observations)


def _fixture_context(fixture):
    match_id = _match_id(fixture['match_id'])
    competition = fixture['competition']
    if not isinstance(competition, str) or not re.fullmatch(_COMPETITION, competition):
        raise ValueError('provider competition code required')
    kickoff, cutoff = _utc(fixture['kickoff_at']), _utc(fixture['cutoff_at'])
    if cutoff >= kickoff or fixture.get('score_basis') not in (None, 'regulation_90'):
        raise ValueError('pre-kickoff regulation fixture cutoff required')
    return match_id, competition, kickoff, cutoff


def _target_teams(fixture, match_id, competition, kickoff, cutoff):
    board, receipt = None, None
    proof = fixture.get('identity_evidence')
    if proof is not None:
        receipt = _receipt(proof)
        endpoint = _endpoint(receipt.url)
        if endpoint.competition != competition or receipt.captured_at >= cutoff:
            raise ValueError('fixture identity receipt is out of scope or late')
        events, _ = _native_events(_inline_bytes(proof, receipt), endpoint)
        event, = (event for event in events if isinstance(event, dict) and str(event.get('id')) == match_id[5:])
        _, event_kickoff, native_competition = _event_competition(event)
        if event_kickoff != kickoff or not endpoint.includes(kickoff):
            raise ValueError('fixture kickoff differs from the retained identity')
        _sides(native_competition)
        # Site summaries omit the top-level date used by the shared resolver.
        board = {'events': [dict(event, date=event_kickoff.isoformat())]}
    teams = resolve_fixture_team_identities(fixture, identity_board=board)
    if any(team['identity_conflict'] or team['board_id_conflict'] for team in teams.values()):
        raise ValueError('conflicting directional fixture identities')
    home, away = (_provider_id(teams[side]['id']) for side in ('home', 'away'))
    if home == away:
        raise ValueError('distinct fixture teams required')
    return home, away, receipt


def _timeline(rows):
    # Compute expectations together at each kickoff. Apply a delta only when the
    # completed result is captured. If an availability and kickoff tie, kickoff
    # goes first, so its expectation uses strictly earlier information.
    timeline = []
    for index, row in enumerate(rows):
        timeline.append((row.match.kickoff, False, index))
        timeline.append((row.receipt.captured_at, True, index))
    return sorted(timeline)


def _rating_history(rows, home, away):
    # Trace each team's rating dependencies back from cutoff. A used result
    # depends on both teams' ratings just before that historical kickoff.
    teams = {home, away}
    used = set()
    for _, captured, index in reversed(_timeline(rows)):
        match = rows[index].match
        if captured and (match.home in teams or match.away in teams):
            used.add(index)
        elif not captured and index in used:
            teams.update((match.home, match.away))
    return [rows[index] for index in sorted(used)]


def _ratings(rows):
    ratings = defaultdict(lambda: INITIAL_RATING)
    pending = {}
    for _, captured, index in _timeline(rows):
        match = rows[index].match
        h, a = match.home, match.away
        if not captured:
            gap = (ratings[h] - ratings[a]) / RATING_SCALE
            inverse_odds = 10 ** -abs(gap)
            expected = (1 if gap >= 0 else inverse_odds) / (1 + inverse_odds)
            actual = 0.5 if match.home_goals == match.away_goals else float(match.home_goals > match.away_goals)
            pending[index] = K_FACTOR * (actual - expected)
        else:
            delta = pending.pop(index)
            ratings[h] += delta
            ratings[a] -= delta
    return ratings


def _observed_source(rows, competition, home, away, identity_receipt):
    consumed = _rating_history(rows, home, away)
    matches = Counter(team for row in consumed for team in (row.match.home, row.match.away))
    if not matches[home] or not matches[away]:
        return None, None, None
    as_of = max(row.receipt.captured_at for row in consumed)
    evidence = {
        'algorithm': VERSION, 'initial_rating': INITIAL_RATING, 'k_factor': K_FACTOR, 'scale': RATING_SCALE,
        'competition': competition, 'score_basis': 'regulation_90', 'home_id': home, 'away_id': away,
        'home_matches': matches[home], 'away_matches': matches[away],
        'results': [row.evidence() for row in sorted(consumed, key=lambda row: (row.match.kickoff, row.match.match_id))],
    }
    if identity_receipt is not None:
        evidence['fixture_identity'] = identity_receipt.evidence()
        as_of = max(as_of, identity_receipt.captured_at)
    return consumed, as_of, evidence


def _unavailable(reason):
    return {'status': 'UNAVAILABLE', 'reason': reason, 'as_of': None, 'evidence': None}


def prematch_elo(fixture):
    """Return optional Elo ratings as known strictly before the fixture cutoff.

    Ratings are isolated by the provider's competition slug. Fixture identities
    come from directional ESPN team IDs or an earlier retained identity response.
    Finished matches enter at their verified capture time, an upper bound on
    when the result was public. Each target team must have a direct observed
    result. League and playoff matches under the same competition slug share
    ratings. Matches with extra periods need reconcilable 90-minute half scores.
    """
    try:
        match_id, competition, kickoff, cutoff = _fixture_context(fixture)
    except _BAD_CAPTURE:
        return _unavailable('INVALID_ELO_FIXTURE')
    history = fixture.get('elo_history')
    if not isinstance(history, (list, _ResultHistory)):
        return _unavailable('MISSING_ELO_HISTORY')
    try:
        home, away, identity_receipt = _target_teams(fixture, match_id, competition, kickoff, cutoff)
    except _BAD_CAPTURE:
        return _unavailable('MISSING_ELO_TEAM_IDENTITY')
    if isinstance(history, list):
        history = _inline_history(history)
    rows = history.prior(competition, match_id, cutoff)
    consumed, as_of, evidence = _observed_source(rows, competition, home, away, identity_receipt)
    if not consumed:
        return _unavailable('INSUFFICIENT_ELO_HISTORY')
    ratings = _ratings(consumed)
    return {'status': 'AVAILABLE', 'reason': None, 'home_rating': ratings[home], 'away_rating': ratings[away],
            'as_of': as_of.isoformat(), 'evidence': evidence}


def validate_frozen_elo_evidence(fixture, evidence):
    """Check the recorded inputs and ratings using only the receipts inside this freeze."""
    try:
        if not isinstance(fixture.get('elo_history'), list):
            return False
        verified = prematch_elo(fixture)
        if (verified['status'] != 'AVAILABLE' or _utc(evidence['as_of']) != _utc(verified['as_of'])
                or digest(evidence['source']) != digest(verified['evidence'])):
            return False
        return all(type(evidence[key]) in (int, float)
                   and isclose(evidence[key], verified[key], rel_tol=0, abs_tol=1e-10)
                   for key in ('home_rating', 'away_rating'))
    except _BAD_CAPTURE:
        return False
