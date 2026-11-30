"""Issue the locked possession research track for a complete future window."""

import argparse
from collections import Counter
from datetime import date, datetime, timedelta, timezone
import gzip
from hashlib import sha256
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'runtime'), str(ROOT)]

from research import analysis_freeze
from research_program import kpi_coherent_capture, kpi_sharp_replay, market_baseline
from research_program.future_identity import fixture_identity
from research_program.future_validation import read, sha, write_new
from scripts.issue_kpi_local_market import _espn_schedule, _fixture, _infer_sources, _market_gaps
from storage_lock import exclusive_lock


TRACK = 'kpi-possession-shadow'
SCHEMA = 'WCPP-KPI-POSSESSION-ISSUE-1'
SIDES = ('home', 'away')


def _now():
    return datetime.now(timezone.utc)


def _idlist(fixtures):
    identities = {fixture['match_id']: fixture_identity(fixture) for fixture in fixtures}
    if not identities or len(identities) != len(fixtures):
        raise ValueError('the declared population must have unique fixture identities')
    return identities


def _window(fixtures, universe_path, selection_lock, artifact_path, protocol_path):
    lock_bytes = selection_lock.read_bytes()
    locked = json.loads(lock_bytes)
    required = {'artifact_file_sha256': sha(artifact_path), 'protocol_sha256': sha(protocol_path)}
    universe_hash = sha(universe_path)
    if (any(locked.get(key) != value for key, value in required.items())
            or locked.get('universe_sha256', locked.get('next_window_schedule_sha256')) != universe_hash):
        raise ValueError('selection lock differs from the artifact, protocol or fixture universe')
    lock_time = analysis_freeze.aware(locked['recorded_at'])
    selected_through = locked.get('selection_through', lock_time.date().isoformat())
    universe = read(universe_path)
    planned = [_fixture(row, selected_through) for row in universe['fixtures']]
    prepared = [_fixture(row, selected_through) for row in fixtures]
    begin, end = (analysis_freeze.aware(universe[key]) for key in (
        'kickoff_start_inclusive_utc', 'kickoff_end_exclusive_utc'))
    count = Counter(row['cohort'] for row in planned)
    if (universe['outcomes_opened'] is not False or not begin < end or lock_time > _now()
            or len(planned) != universe['fixture_count']
            or count != Counter(universe['league_counts'])
            or not all(lock_time < target[3] and begin <= target[3] < end for target in _idlist(planned).values())
            or _idlist(planned) != _idlist(prepared)):
        raise ValueError('prepared fixtures differ from the complete locked prospective window')
    bound = {'schema': SCHEMA, 'universe_sha256': universe_hash, 'selection_lock_sha256': sha256(lock_bytes).hexdigest(),
             **required, 'fixture_count': len(planned), 'league_counts': universe['league_counts'],
             'window': [begin.isoformat(), end.isoformat()],
             'fixtures': [{k: row[k] for k in ('match_id', 'cohort', 'stage', 'kickoff_at', 'home', 'away')}
                          for row in planned]}
    return prepared, bound


def _history_rows(path, blocked_ids, cutoff):
    opener = gzip.open if path.suffix == '.gz' else open
    with opener(path, 'rt', encoding='utf-8') as stream:
        rows = [json.loads(line) for line in stream if line.strip()]
    ids = {row['match_id'] for row in rows}
    if not rows or ids & blocked_ids or len(ids) != len(rows):
        raise ValueError('completed history must be unique, source-timed and outside the target window')
    for row in rows:
        kickoff, observed = (analysis_freeze.aware(row[key]) for key in ('kickoff_at', 'observed_at'))
        goals = [row.get(side + '_goals') for side in SIDES]
        if (row.get('provider_status') != 'STATUS_FULL_TIME' or row.get('status') != 'completed'
                or row.get('score_basis') != 'regulation_90' or row.get('stage') != 'regular'
                or any(type(value) is not int or value < 0 for value in goals)
                or row.get('game_date') != kickoff.astimezone(timezone.utc).date().isoformat()
                or not kickoff + timedelta(minutes=90) <= observed <= cutoff):
            raise ValueError(f'completed regulation history or observation time conflicts for {row["match_id"]}')
    return rows


def _checked_market(fixture, evidence_root, teams):
    try:
        _infer_sources(fixture, evidence_root, fixture['cutoff_at'], teams)
    except (AttributeError, KeyError, OSError, TypeError, ValueError):
        return {'status': 'ABSTAIN', 'reasons': ['INFERSPORTS_EVIDENCE_OR_IDENTITY_UNVERIFIED']}
    market = kpi_coherent_capture.coherent_inputs(fixture, evidence_root=evidence_root)
    if market['status'] == 'AVAILABLE':
        market['clock_evidence'] = {'quote_clock_class': 'provider_row_as_of',
                                    'quote_clock_source': 'InferSports odds[].as_of',
                                    'bookmaker_native_quote_clock_observed': False}
    else:
        market['reasons'] = list(dict.fromkeys([*market['reasons'], *_market_gaps(fixture)]))
    return market


def _old_at(market, clock):
    return market['status'] == 'AVAILABLE' and any(
        clock - analysis_freeze.aware(row['quoted_at']) > market_baseline.MAXIMUM_QUOTE_AGE
        for book in market['book_provenance'].values() for row in book.values())


def _model_row(fixture, teams):
    return {**{key: fixture[key] for key in ('match_id', 'cohort', 'game_date')},
            'season': '2627', **{f'{side}_name': teams[side]['displayName'] for side in SIDES}}


def _predict(fixture, teams, market, predict):
    line, controls = None, {'B0': None, 'sharp': None}
    if market['status'] == 'AVAILABLE':
        line = market['line']
        controls = kpi_sharp_replay.baseline_forecasts(market['model_row'])
        b0 = controls['B0']
        controls['B0'] = dict(b0, historical_wdl=b0.get('wdl'), wdl=b0.get('issued_wdl'))
    row = dict(_model_row(fixture, teams), line=line)
    forecasts = predict(row, controls)
    for name in ('sum', 'pos', 'B0', 'sharp'):
        pick = forecasts.get(name)
        if pick and pick.get('total_direction') is not None and (line is None or pick.get('line') != line):
            raise ValueError(f'{name} predicted an unverified total line')
    return row, forecasts


def _attempt(out, plan_sha, fixture, reason):
    row = {'match_id': fixture['match_id'], 'cutoff_at': fixture['cutoff_at'],
           'kickoff_at': fixture['kickoff_at'], 'status': 'PENDING', 'reason': reason, 'plan_sha256': plan_sha}
    target = out / 'attempts' / (analysis_freeze.digest(row) + '.json')
    write_new(target, row)
    return {'status': 'PENDING', 'reason': reason, 'attempt_file': target.relative_to(out).as_posix()}


def _first(out, fixture, plan_sha):
    scope = {'match_id': fixture['match_id'], 'stage': 'prematch', 'track': TRACK}
    relative = Path('freeze') / analysis_freeze.digest(scope) / '000001.json'
    path = out / relative
    if not path.is_file():
        return None
    record = analysis_freeze.verify(read(path))
    if (any(record[key] != value for key, value in scope.items())
            or fixture_identity(record['fixture']) != fixture_identity(fixture)
            or record['payload']['plan_sha256'] != plan_sha or record['evaluation_slot'] != 'FIRST_PREMATCH'
            or not (analysis_freeze.aware(record['fixture']['cutoff_at'])
                    <= analysis_freeze.aware(record['recorded_at']) < analysis_freeze.aware(fixture['kickoff_at']))):
        raise ValueError('existing first issue conflicts with the locked study window')
    return {'status': 'FROZEN', 'record_file': relative.as_posix(),
            'freeze_id': record['freeze_id'], 'record_sha256': record['record_sha256'],
            'recorded_at': record['recorded_at'], 'market_status': record['payload']['market']['status'],
            'route': record['payload']['predictions']['route']}


def _issue_one(fixture, *, out, evidence_root, plan_sha, history_sha, predict=None, prepare=None):
    if existing := _first(out, fixture, plan_sha):
        return existing
    cutoff = _now()
    kickoff = analysis_freeze.aware(fixture['kickoff_at'])
    fixture = dict(fixture, cutoff_at=cutoff.isoformat())
    if cutoff >= kickoff:
        return _attempt(out, plan_sha, fixture, 'KICKOFF_REACHED')
    try:
        teams = _espn_schedule(fixture, evidence_root, fixture['cutoff_at'])
    except (AttributeError, KeyError, OSError, TypeError, ValueError):
        return _attempt(out, plan_sha, fixture, 'ESPN_SCHEDULE_OR_STATUS_UNVERIFIED')
    native_audit = None
    if prepare is not None:
        predict, native_audit = prepare(_model_row(fixture, teams))
        cutoff = _now()
        observed = native_audit.get('observed_at')
        if observed and analysis_freeze.aware(observed) > cutoff:
            raise ValueError('native observation exceeds issue cutoff')
        if cutoff >= kickoff:
            return _attempt(out, plan_sha, fixture, 'KICKOFF_REACHED_DURING_NATIVE_OBSERVATION')
        fixture['cutoff_at'] = cutoff.isoformat()
    if cutoff - analysis_freeze.aware(fixture['market_evidence']['espn']['captured_at']) > market_baseline.MAXIMUM_QUOTE_AGE:
        return _attempt(out, plan_sha, fixture, 'ESPN_SCHEDULE_CAPTURE_TOO_OLD')

    market = _checked_market(fixture, evidence_root, teams)
    row, forecasts = _predict(fixture, teams, market, predict)
    generated = _now()
    if _old_at(market, generated):
        fixture['cutoff_at'] = generated.isoformat()
        market = {'status': 'ABSTAIN', 'reasons': ['COHERENT_QUOTES_EXPIRED_DURING_FORECAST']}
        row, forecasts = _predict(fixture, teams, market, predict)
        generated = _now()
    if generated >= kickoff:
        return _attempt(out, plan_sha, fixture, 'KICKOFF_REACHED_DURING_FORECAST')

    payload = {'schema': SCHEMA, 'plan_sha256': plan_sha, 'history_sha256': history_sha,
               'generated_at': generated.isoformat(), 'model_input': row, 'market': market,
               'predictions': forecasts, 'issuance_code_sha256': sha(__file__),
               'formal_kpi_eligible': False, 'active_route': False}
    if native_audit is not None:
        payload['native_input'] = native_audit
    try:
        analysis_freeze.save(payload, fixture, stage='prematch', track=TRACK, root=out / 'freeze',
                             idempotency_key=plan_sha)
    except ValueError:
        if _now() >= kickoff:
            return _attempt(out, plan_sha, fixture, 'KICKOFF_REACHED_DURING_FREEZE')
        raise
    return _first(out, fixture, plan_sha)


def _native_predictor(rows, model, archive_path, selection_lock):
    from scripts.kpi_possession_experiment import History, forecast_one, normal, season_start
    from scripts.kpi_possession_native_input import NativeArchive

    base = History.from_completed(rows, {})
    archive = None
    loader_sha = sha(Path(__file__).with_name('kpi_possession_native_input.py'))

    def prepare(row):
        nonlocal archive
        target = normal(row)
        window = {r['match_id']: r for side in SIDES for r in base.before(target, side)}
        prior = list(window.values())
        events = {}
        audit = {'reason': 'NATIVE_ARCHIVE_NOT_SUPPLIED'}
        if archive_path is not None:
            try:
                if archive is None:
                    archive = NativeArchive(archive_path, selection_lock)
                year = season_start(target['season'], date.fromisoformat(target['game_date']))
                schedule = [r for r in rows if r['cohort'] == target['cohort'] and r['game_date'] < target['game_date']]
                events, audit = archive.for_window(prior, target['cohort'], year, schedule)
            except FileNotFoundError:
                audit = {'reason': 'NATIVE_ARCHIVE_FILES_NOT_CACHED'}
        audit['window_match_ids'] = list(window)
        audit['loader_sha256'] = loader_sha
        completed = History.from_completed(prior, events)
        return lambda r, controls: forecast_one(r, completed, model, controls), audit

    return prepare


def issue(fixtures, *, artifact, protocol, evidence_root, out, universe, selection_lock, history,
          statsbomb_cache=None):
    from scripts.kpi_possession_experiment import load_artifact

    artifact, protocol, out = Path(artifact), Path(protocol), Path(out).resolve()
    evidence_root, universe, selection_lock, history = map(Path, (evidence_root, universe, selection_lock, history))
    locked = load_artifact(artifact, protocol)
    prepared, plan = _window(fixtures, universe, selection_lock, artifact, protocol)
    rows = _history_rows(history, set(_idlist(prepared)), _now())
    lock_bytes = selection_lock.read_bytes()
    if sha256(lock_bytes).hexdigest() != plan['selection_lock_sha256']:
        raise ValueError('selection lock changed during issuance')
    prepare = _native_predictor(rows, locked['eras']['modern'], statsbomb_cache, json.loads(lock_bytes))

    history_sha = sha(history)
    out.mkdir(parents=True, exist_ok=True)
    with exclusive_lock(out / '.issuance.lock'):
        plan_path = out / 'plan.json'
        if plan_path.is_file():
            previous = read(plan_path)
            if {key: value for key, value in previous.items() if key != 'registered_at'} != plan:
                raise ValueError('existing prospective plan differs from the locked inputs')
        else:
            write_new(plan_path, dict(plan, registered_at=_now().isoformat()))
        plan_sha = sha(plan_path)
        matches = {row['match_id']: _issue_one(row, out=out, evidence_root=evidence_root, plan_sha=plan_sha,
                                              history_sha=history_sha, prepare=prepare) for row in prepared}
    return {'plan_sha256': plan_sha, 'planned': len(prepared),
            'frozen': sum(row['status'] == 'FROZEN' for row in matches.values()), 'matches': matches}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ('fixtures', 'artifact', 'protocol', 'evidence-root', 'out', 'universe', 'selection-lock', 'history'):
        parser.add_argument('--' + key, type=Path, required=True)
    parser.add_argument('--statsbomb-cache', type=Path, help='Verified offline StatsBomb snapshot directory')
    args = parser.parse_args()
    result = issue(read(args.fixtures), artifact=args.artifact, protocol=args.protocol,
                   evidence_root=args.evidence_root, out=args.out, universe=args.universe,
                   selection_lock=args.selection_lock, history=args.history, statsbomb_cache=args.statsbomb_cache)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
