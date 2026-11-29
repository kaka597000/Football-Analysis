"""Preregister and issue the independent five-league market study prospectively."""

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import sys
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'runtime'), str(ROOT)]

from automation.infer_market_snapshot import BASE, read_evidence
from automation.market_identity import scheduled_competition
from research.analysis_freeze import aware, digest
from research_program import club_market_capture, kpi_coherent_capture, kpi_validation, market_baseline
from research_program import kpi_stage1_scorecard
from research_program.future_identity import fixture_identity
from research_program.future_validation import read, sha, write_new
from scripts import kpi_local_market_experiment as experiment
from storage_lock import exclusive_lock
from v2_test.data_contract import safe_content


ESPN_SCOREBOARD = 'https://site.api.espn.com/apis/site/v2/sports/soccer/{cohort}/scoreboard'
ATTEMPT_SCHEMA = 'WCPP-KPI-LOCAL-MARKET-ATTEMPT-1'
SCHEDULED = ('STATUS_SCHEDULED', 'pre', False)
SIDES = ('home', 'away')


def _now():
    return datetime.now(timezone.utc)


def _fixture(row, selection_through):
    if (not isinstance(row, dict) or row.get('cohort') not in club_market_capture.LEAGUES
            or row.get('stage') != 'regular' or row.get('score_basis') != 'regulation_90'
            or row.get('identity_verified') is not True or any(k in row for k in kpi_validation.LABELS)):
        raise ValueError('unlabeled, verified Big Five regulation-90 regular fixtures required')
    for field in ('match_id', *SIDES):
        if not isinstance(row.get(field), str) or not re.fullmatch(r'espn:[0-9]+', row[field]):
            raise ValueError(f'invalid ESPN fixture identity field {field}')
    if row['home'] == row['away'] or row.get('competition', row['cohort']) != row['cohort']:
        raise ValueError('conflicting fixture league or team identity')
    kickoff = aware(row['kickoff_at']).astimezone(timezone.utc)
    game_date = kickoff.date().isoformat()
    if game_date <= selection_through:
        raise ValueError('target must follow model selection')
    fields = (*kpi_validation.IDENTITY_FIELDS, 'score_basis', 'identity_verified', 'market_evidence',
              'market_snapshots', 'total_quote', 'market_unavailable_reasons', 'market_gap')
    fixture = {key: row[key] for key in fields if key in row}
    fixture.update(kickoff_at=kickoff.isoformat(), game_date=game_date)
    safe_content(fixture)
    return fixture


def _scheduled(status):
    name, state, completed = SCHEDULED
    return status.get('name') == name and status.get('state') == state and status.get('completed') is completed


def _espn_schedule(fixture, root, cutoff):
    cohort, match_id = fixture['cohort'], fixture['match_id']
    receipt = fixture['market_evidence']['espn']
    board = read_evidence(root, receipt, cutoff=cutoff, expected=ESPN_SCOREBOARD.format(cohort=cohort))
    league, = [league for league in board['leagues'] if league['slug'] == cohort]
    event, = [event for event in board['events'] if f"espn:{event['id']}" == match_id]
    competition, teams = scheduled_competition(event)
    kickoff = aware(fixture['kickoff_at'])
    competition_status = competition.get('status', {}).get('type')
    if (not _scheduled(event['status']['type'])
            or competition_status is not None and not _scheduled(competition_status)
            or not aware(receipt['captured_at']) < kickoff == aware(event['date'])):
        raise ValueError('ESPN status or kickoff is not an exact scheduled fixture match')
    season, league_season = event['season'], league['season']
    if (league.get('isTournament') is True or competition.get('timeValid') is not True
            or competition.get('altGameNote') not in (league.get('name'), league.get('abbreviation'))
            or competition.get('format', {}).get('regulation', {}).get('periods') != 2
            or (season['year'], season['type']) != (league_season['year'], league_season['type']['type'])
            or any(f"espn:{teams[side]['id']}" != fixture[side] for side in SIDES)):
        raise ValueError('ESPN regulation league, season or ordered teams do not match')
    return teams


def _infer_sources(fixture, root, cutoff, teams):
    evidence = fixture['market_evidence']
    event_id, event_receipt, odds_receipt = (evidence.get(k) for k in ('event_id', 'events', 'odds'))
    if event_receipt:
        page = read_evidence(root, event_receipt, cutoff=cutoff, expected=BASE + '/v1/events')
    if event_id is None and odds_receipt is None and not fixture.get('total_quote'):
        return
    if not isinstance(event_id, str) or not re.fullmatch(r'evt_[A-Za-z0-9]+', event_id) or not event_receipt:
        raise ValueError('verified InferSports event reference required')
    event, = [event for event in page['data'] if event.get('id') == event_id]
    league_id, league_name = club_market_capture.LEAGUES[fixture['cohort']]
    if (event['sport'] != 'football' or event['status'] != 'scheduled'
            or (event['league']['id'], event['league']['name']) != (league_id, league_name)
            or aware(event['scheduled_at']) != aware(fixture['kickoff_at'])):
        raise ValueError('InferSports status, league or kickoff conflict')
    source_ids = set()
    for side in SIDES:
        team = event[side + '_team']
        names = {teams[side].get(k) for k in ('displayName', 'shortDisplayName', 'name', 'location')}
        if not isinstance(team.get('id'), str) or not team['id'] or not team.get('name') or team['name'] not in names:
            raise ValueError('InferSports ordered team identity conflict')
        source_ids.add(team['id'])
    if len(source_ids) != 2:
        raise ValueError('InferSports teams must be distinct')
    quote = fixture.get('total_quote')
    if quote and (quote.get('provider_match_id') != event_id or odds_receipt is None):
        raise ValueError('total quote differs from the verified InferSports event')
    if odds_receipt:
        batch = urlsplit(odds_receipt['url']).path == '/v1/odds/batch'
        endpoint = '/v1/odds/batch' if batch else f'/v1/events/{event_id}/odds'
        raw = read_evidence(root, odds_receipt, cutoff=cutoff, expected=BASE + endpoint)
        if batch:
            entry, = [entry for entry in raw['data'] if entry.get('event_id') == event_id]
            raw = entry['odds']
        if raw['event_id'] != event_id or not isinstance(raw['odds'], list):
            raise ValueError('InferSports odds response event identity conflict')


def _receipt(record, path):
    return {'path': str(path), 'freeze_id': record['freeze_id'], 'recorded_at': record['recorded_at'],
            'sha256': record['record_sha256'], 'evaluation_slot': record['evaluation_slot']}


def _receipt_identity(receipt):
    return {key: value for key, value in receipt.items() if key != 'path'}


def _window(fixtures, artifact, protocol, locked, universe_path, selection_path):
    selection = read(selection_path)
    files = {'artifact_file_sha256': sha(artifact), 'next_window_schedule_sha256': sha(universe_path),
             'experiment_runner_sha256': sha(experiment.__file__), 'scorer_sha256': sha(kpi_stage1_scorecard.__file__)}
    model_keys = ('version', 'artifact_sha256', 'protocol_sha256', 'code_sha256', 'selection_through', 'weights')
    expected = {**files, **{key: locked[key] for key in model_keys}}
    if any(selection.get(key) != value for key, value in expected.items()):
        raise ValueError('selection lock differs from the artifact, code, protocol or window checksum')

    universe = read(universe_path)
    forward = read(protocol)['forward']
    start, end = (aware(forward[key]) for key in ('start_utc', 'end_exclusive_utc'))
    locked_fixtures = [_fixture(row, locked['selection_through']) for row in universe['fixtures']]
    locked_ids = {fixture['match_id']: fixture_identity(fixture) for fixture in locked_fixtures}
    supplied_ids = {fixture['match_id']: fixture_identity(fixture) for fixture in fixtures}
    if (not start < end or not locked_fixtures or universe['outcomes_opened'] is not False
            or aware(universe['kickoff_start_inclusive_utc']) != start
            or aware(universe['kickoff_end_exclusive_utc']) != end
            or not len(locked_ids) == len(locked_fixtures) == universe['fixture_count']
            or any(not start <= aware(fixture['kickoff_at']) < end for fixture in locked_fixtures)):
        raise ValueError('universe differs from the predeclared protocol window')
    if len(supplied_ids) != len(fixtures) or supplied_ids != locked_ids:
        raise ValueError('fixtures differ from the complete locked window')
    lock_time = aware(selection['recorded_at'])
    if lock_time > _now() or any(lock_time >= aware(fixture['kickoff_at']) for fixture in locked_fixtures):
        raise ValueError('selection lock must precede issuance and all kickoffs')
    return {'selection_lock_sha256': sha(selection_path), 'universe_sha256': files['next_window_schedule_sha256']}, lock_time


def _plan(out, freeze_root, fixtures, specs, evidence_root, window, lock_time):
    index = out / 'plan.json'
    if index.is_file():
        saved = read(index)
        relative = Path(saved['record_file'])
        path = (freeze_root / relative).resolve()
        if relative.is_absolute() or path.parent.parent != freeze_root or saved['window'] != window:
            raise ValueError('saved KPI plan differs from the requested freeze root or locked window')
        plan_record = read(path)
        receipt = _receipt(plan_record, path)
        if _receipt_identity(receipt) != saved['register']:
            raise ValueError('saved KPI plan receipt differs from its record')
    else:
        cutoff = _now().isoformat()
        for fixture in fixtures:
            _espn_schedule(fixture, evidence_root, cutoff)
        receipt = kpi_validation.register(fixtures, specs['candidate'], specs['B0'], freeze_root=freeze_root)
        path = Path(receipt['path'])
        plan_record = read(path)
        saved = {'register': _receipt_identity(receipt), 'record_file': path.relative_to(freeze_root).as_posix(),
                 'window': window}

    plan = kpi_validation._plan(plan_record)
    declared = {fixture['match_id']: fixture_identity(fixture) for fixture in fixtures}
    if (aware(plan_record['recorded_at']) < lock_time or len(declared) != len(fixtures)
            or declared != {mid: fixture_identity(fixture) for mid, fixture in plan['fixtures'].items()}
            or (plan['candidate'], plan['market_baseline']) != (specs['candidate'], specs['B0'])):
        raise ValueError('current fixtures or model identities differ from the registered plan')
    write_new(index, saved)
    return plan_record, receipt


def _selection(value, spec, generated_at, evidence_sha256):
    return {**spec, 'generated_at': generated_at, 'primary': value.get('primary'), 'top3': value.get('top3'),
            'wdl': value.get('wdl'), 'total_line': value.get('line'), 'total_side': value.get('total_direction'),
            'forecast_evidence_sha256': evidence_sha256}


def _attempt(out, binding, fixture, status, reasons, **details):
    payload = dict(binding, schema=ATTEMPT_SCHEMA, fixture=fixture, status=status, reasons=reasons, **details)
    stable_fixture = {k: v for k, v in fixture.items() if k != 'cutoff_at' or status == 'FORECAST_READY'}
    key = digest(dict(binding, fixture=stable_fixture, status=status, reasons=reasons))
    path = out / 'attempts' / fixture['match_id'].replace(':', '-') / (key + '.json')
    if path.is_file():
        prior = read(path)
        # A repeat of the same unavailable evidence retains its original attempt clock.
        expected = dict(payload, fixture=dict(fixture, cutoff_at=prior['fixture']['cutoff_at']))
        if prior != dict(expected, attempt_sha256=digest(expected)):
            raise ValueError('saved issuance attempt differs from its evidence')
    else:
        write_new(path, dict(payload, attempt_sha256=digest(payload)))
    return {'status': status, 'reasons': reasons, 'attempt': {'file': path.relative_to(out).as_posix(), 'sha256': sha(path)}}


def _read_first(out, freeze_root, plan, fixture):
    match_id = fixture['match_id']
    scope = {'match_id': match_id, 'stage': 'prematch', 'track': kpi_validation.FORECAST}
    path = freeze_root / digest(scope) / '000001.json'
    if not path.is_file():
        return None
    record = kpi_validation._first(read(path), kpi_validation.FORECAST)
    ref = record['fixture'].get('kpi_local_market_evidence')
    if (record['payload']['plan_sha256'] != plan['record_sha256']
            or fixture_identity(record['fixture']) != fixture_identity(fixture) or not ref):
        raise ValueError('another first KPI forecast already exists for this fixture')
    relative = Path(ref['file'])
    evidence_path = (out / relative).resolve()
    if (relative.is_absolute() or not evidence_path.is_relative_to(out) or not evidence_path.is_file()
            or sha(evidence_path) != ref['sha256']):
        raise ValueError('saved research forecast evidence is missing or its checksum differs')
    evidence = read(evidence_path)
    if (evidence['schema'] != ATTEMPT_SCHEMA or evidence['status'] != 'FORECAST_READY'
            or evidence['plan_sha256'] != plan['record_sha256']
            or dict(evidence['fixture'], kpi_local_market_evidence=ref) != record['fixture']
            or set(evidence['predictions']) != {'candidate', 'B0', 'sharp'}):
        raise ValueError('first forecast does not bind the three-track evidence')
    for role, name in (('candidate', 'candidate'), ('market_baseline', 'B0')):
        selected = _selection(evidence['predictions'][name], plan['payload'][role], evidence['generated_at'], ref['sha256'])
        if record['payload'][role] != selected:
            raise ValueError('first forecast differs from the bound official selections')
    return {'status': 'ISSUED', 'receipt': _receipt(record, path), 'attempt': ref}


def _market_gaps(fixture):
    gaps = fixture.get('market_unavailable_reasons', [])
    if not isinstance(gaps, list) or any(not isinstance(gap, str) for gap in gaps):
        raise ValueError('market_unavailable_reasons must be a list of strings')
    if isinstance(fixture.get('market_gap'), str):
        gaps = [*gaps, fixture['market_gap']]
    return gaps


def _issue_one(fixture, *, out, freeze_root, evidence_root, plan, binding, specs, locked):
    if existing := _read_first(out, freeze_root, plan, fixture):
        return existing
    cutoff = _now()
    kickoff = aware(fixture['kickoff_at'])
    fixture = dict(fixture, cutoff_at=cutoff.isoformat())
    if cutoff >= kickoff:
        return _attempt(out, binding, fixture, 'WINDOW_CLOSED', ['KICKOFF_REACHED'])
    try:
        teams = _espn_schedule(fixture, evidence_root, fixture['cutoff_at'])
    except (AttributeError, KeyError, OSError, TypeError, ValueError):
        return _attempt(out, binding, fixture, 'WAITING_FOR_SCHEDULE', ['ESPN_SCHEDULE_OR_STATUS_UNVERIFIED'])
    try:
        _infer_sources(fixture, evidence_root, fixture['cutoff_at'], teams)
    except (AttributeError, KeyError, OSError, TypeError, ValueError):
        return _attempt(out, binding, fixture, 'WAITING_FOR_MARKET', ['INFERSPORTS_EVIDENCE_OR_IDENTITY_UNVERIFIED'])
    market = kpi_coherent_capture.coherent_inputs(fixture, evidence_root=evidence_root)
    if market['status'] != 'AVAILABLE':
        reasons = list(dict.fromkeys([*market['reasons'], *_market_gaps(fixture)]))
        return _attempt(out, binding, fixture, 'WAITING_FOR_MARKET', reasons)
    espn_at = aware(fixture['market_evidence']['espn']['captured_at'])
    if cutoff - espn_at > market_baseline.MAXIMUM_QUOTE_AGE:
        return _attempt(out, binding, fixture, 'WAITING_FOR_SCHEDULE', ['ESPN_SCHEDULE_CAPTURE_TOO_OLD'])

    model_row = dict(market['model_row'], game_date=fixture['game_date'])
    forecasts = experiment.forecast_batch([model_row], locked, workers=1)[fixture['match_id']]
    b0 = forecasts['B0']
    forecasts['B0'] = dict(b0, historical_wdl=b0.get('wdl'), wdl=b0.get('issued_wdl'))
    if not any(forecasts[name].get('primary') for name in ('candidate', 'B0')):
        return _attempt(out, binding, fixture, 'WAITING_FOR_MARKET', ['NO_USABLE_OFFICIAL_FORECAST'])
    generated = _now()
    if generated >= kickoff:
        return _attempt(out, binding, fixture, 'WINDOW_CLOSED', ['KICKOFF_REACHED_DURING_FORECAST'])
    attempt = _attempt(out, binding, fixture, 'FORECAST_READY', [], generated_at=generated.isoformat(),
                       coherent_market=market, predictions=forecasts)
    reference = attempt['attempt']
    roles = [_selection(forecasts[name], specs[name], generated.isoformat(), reference['sha256'])
             for name in ('candidate', 'B0')]
    try:
        kpi_validation.capture(plan, dict(fixture, kpi_local_market_evidence=reference), *roles,
                               freeze_root=freeze_root)
    except ValueError:
        if _now() >= kickoff and not _read_first(out, freeze_root, plan, fixture):
            return _attempt(out, binding, fixture, 'WINDOW_CLOSED', ['KICKOFF_REACHED_DURING_FREEZE'])
        raise
    return _read_first(out, freeze_root, plan, fixture)


def issue(fixtures, *, artifact, protocol, evidence_root, out, freeze_root=None, universe=None, selection_lock=None):
    """Freeze the complete window and append each real attempt under the output directory."""
    if not isinstance(fixtures, list) or not fixtures:
        raise ValueError('fixtures must be a nonempty JSON list of the full window')
    artifact, protocol = Path(artifact), Path(protocol)
    out, evidence_root = Path(out).resolve(), Path(evidence_root).resolve()
    universe = Path(universe) if universe is not None else evidence_root / 'fixture-universe.json'
    selection_lock = Path(selection_lock) if selection_lock is not None else artifact.with_name('selection-lock.json')
    locked = experiment.load_locked(artifact, protocol)
    fixtures = [_fixture(row, locked['selection_through']) for row in fixtures]
    window, lock_time = _window(fixtures, artifact, protocol, locked, universe, selection_lock)
    specs = {
        'candidate': {k: locked[k] for k in ('version', 'artifact_sha256')},
        'B0': {'version': market_baseline.VERSION, 'artifact_sha256': digest({
            'formula': sha(market_baseline.__file__), 'method': market_baseline.METHOD})},
    }
    freeze_root = Path(freeze_root).resolve() if freeze_root is not None else out / 'freeze'
    out.mkdir(parents=True, exist_ok=True)
    with exclusive_lock(out / '.issuance.lock'):
        plan, receipt = _plan(out, freeze_root, fixtures, specs, evidence_root, window, lock_time)
        binding = {**window, 'plan_sha256': plan['record_sha256'], 'model_specs': specs,
                   'artifact_file_sha256': sha(artifact), 'protocol_sha256': locked['protocol_sha256'],
                   'locked_code_sha256': locked['code_sha256'],
                   'issuance_code_sha256': {Path(p).name: sha(p) for p in (
                       __file__, kpi_coherent_capture.__file__, kpi_validation.__file__)}}
        matches = {fixture['match_id']: _issue_one(fixture, out=out, freeze_root=freeze_root,
                   evidence_root=evidence_root, plan=plan, binding=binding, specs=specs, locked=locked)
                   for fixture in fixtures}
    return {'register': receipt, 'planned': len(fixtures),
            'issued': sum(match['status'] == 'ISSUED' for match in matches.values()), 'matches': matches}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--fixtures', type=Path, required=True, help='JSON list of all window fixtures')
    parser.add_argument('--artifact', type=Path, required=True)
    parser.add_argument('--protocol', type=Path, required=True)
    parser.add_argument('--evidence-root', type=Path, required=True, help='root of retained source responses')
    parser.add_argument('--out', type=Path, required=True, help='append-only window output directory')
    parser.add_argument('--freeze-root', type=Path, help='KPI ledger directory, defaults to OUT/freeze')
    parser.add_argument('--universe', type=Path, help='full window file, defaults to EVIDENCE_ROOT/fixture-universe.json')
    parser.add_argument('--selection-lock', type=Path, help='selection-lock.json defaults to the artifact directory')
    args = parser.parse_args()
    result = issue(read(args.fixtures), artifact=args.artifact, protocol=args.protocol,
                   evidence_root=args.evidence_root, out=args.out, freeze_root=args.freeze_root,
                   universe=args.universe, selection_lock=args.selection_lock)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
