"""Exercise PR-C through the same prediction, publication and review paths as the daily job."""
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from runtime import predict_active, prediction_engine, prediction_service, publication, test_single_model_review
from runtime.research import analysis_freeze, freeze_archive_review
from runtime.research.candidate_archive_inputs import LEAGUE_RUNS, TEAM_RUNS, prepare_candidate_fixture
from runtime.research.candidate_arms import ARM_IDS, RETIRED_SHADOW_ARMS
from runtime.research.candidate_context import core_fixture
from runtime.research.candidate_market_features import market_features
from runtime.research.test_candidate_feature_coverage import schedule_board
from runtime.research.test_freeze_archive_review import _ft
from runtime.test_dual_review_ledgers import Yesterday


MODEL_FIELDS = (
    'status', 'primary', 'primary_probability', 'top3', 'decoupled_top3', 'consensus_top3',
    'kernel_top3', 'wdl', 'wdl_probabilities', 'full_win_total', 'matrix', 'matrix_hash',
    'consensus_matrix_sha256', 'kernel_matrix_sha256', 'formal_kpi_eligible',
    'team_goal_analysis', 'score_distribution_audit', 'market_movement', 'match_alerts',
)


def fixture_with_capture(match_id='900001'):
    fixture = test_single_model_review._make_live_fixture(
        match_id, 'eng.1', 'Synthetic Home', 'Synthetic Away', line=2.75,
        books=[('Pinnacle', {'home': 1.75, 'draw': 3.8, 'away': 4.8}, {'over': 1.92, 'under': 1.96})],
    )
    primary_quote = fixture['total_quote']
    original = fixture['quote_source_evidence'][primary_quote['source_sha256']]['payload']
    event, = json.loads(original)
    event['id'] = event['id'].replace(':', '-')
    market_time = primary_quote['quoted_at']
    tt_outcomes = [
        {'name': side, 'description': name, 'point': 1.5, 'price': price}
        for name, over, under in [(fixture['home'], 1.5, 2.8), (fixture['away'], 3.1, 1.42)]
        for side, price in [('Over', over), ('Under', under)]
    ]
    event['bookmakers'] = [{'key': 'pinnacle', 'markets': [
        {'key': 'team_totals', 'last_update': market_time, 'outcomes': tt_outcomes},
        {'key': 'spreads', 'last_update': market_time, 'outcomes': [
            {'name': fixture['home'], 'point': -1.5, 'price': 2.3},
            {'name': fixture['away'], 'point': 1.5, 'price': 1.68},
        ]},
    ]}]
    raw = json.dumps(event)
    capture = {'sha256': hashlib.sha256(raw.encode()).hexdigest(), 'payload': raw,
               'url': f"https://api.the-odds-api.com/v4/sports/soccer_epl/events/{event['id']}/odds?markets=team_totals,spreads",
               'provider_match_id': event['id'], 'captured_at': primary_quote['query_time']}
    return fixture, capture


def clock_cases(capture):
    captured = datetime.fromisoformat(capture['captured_at'])
    requested = captured - timedelta(seconds=30)
    late = (captured + timedelta(seconds=1)).isoformat()
    beijing = timezone(timedelta(hours=8))
    control = dict(capture, query_time=captured.astimezone(beijing).isoformat(),
                   requested_at=requested.isoformat(), request_started_at=requested.astimezone(beijing).isoformat())
    yield 'valid', [control], {'C_TT', 'C_AH'}
    for field, value in (
        ('request_started_at', late),
        ('query_time', (captured - timedelta(seconds=1)).isoformat()),
        ('requested_at', late),
        ('capture_time_basis', 'legacy_query_time_proxy_REPLAY_ONLY'),
    ):
        yield field, [dict(control, **{field: value})], set()

    # The two request scopes use the same original odds bytes. Only one clock is bad.
    endpoint = capture['url'].split('?')[0]
    tt = dict(control, url=endpoint + '?markets=team_totals')
    ah = dict(control, url=endpoint + '?markets=spreads')
    yield 'mixed_bad_tt', [dict(tt, request_started_at=late), ah], {'C_AH'}
    yield 'mixed_bad_ah', [tt, dict(ah, request_started_at=late)], {'C_TT'}


def write_clock_case(root, fixture, captures, route):
    root.mkdir(parents=True)
    source = root / 'fixture.json'
    if route == 'direct':
        source.write_bytes(analysis_freeze.encoded(dict(fixture, candidate_market_captures=captures)))
        return [source]

    source.write_bytes(analysis_freeze.encoded(fixture))
    data = root / 'data'
    if route == 'league':
        write_league_case(data, fixture, captures)
        return [source, '--candidate-data-root', data]
    run = data / TEAM_RUNS / 'event-run'
    run.mkdir(parents=True)
    first = captures[0]
    (run / 'odds.json').write_bytes(first['payload'].encode('utf-8'))
    row = {key: fixture[key] for key in ('match_id', 'competition', 'kickoff_at', 'home', 'away')}
    row.update(provider_match_id=first['provider_match_id'], identity_verified=True,
               sport_key=json.loads(first['payload'])['sport_key'], home_name=row['home'], away_name=row['away'])
    (run / 'targets.json').write_bytes(analysis_freeze.encoded([row]))
    requests = []
    for capture in captures:
        metadata = {key: value for key, value in capture.items() if key not in ('payload', 'sha256', 'url')}
        requests.append(dict({'match_id': fixture['match_id'], 'status': 'OK', 'http_status': 200} | metadata,
                             source_url=capture['url'], source_sha256=capture['sha256'], source_file='odds.json'))
    (run / 'requests.json').write_bytes(analysis_freeze.encoded(requests))
    return [source, '--candidate-data-root', data]


def write_league_case(data, fixture, captures):
    identity = analysis_freeze.encoded(schedule_board([
        dict(fixture, home_id='espn:101', away_id='espn:102'),
    ]))
    for position, capture in enumerate(captures):
        run = data / LEAGUE_RUNS / f'league-{position}'
        run.mkdir(parents=True)
        odds = league_capture(capture)
        (run / 'odds.json').write_bytes(odds.pop('payload').encode('utf-8'))
        (run / 'identity.json').write_bytes(identity)
        odds['file'] = 'odds.json'
        board = {'file': 'identity.json', 'sha256': hashlib.sha256(identity).hexdigest(),
                 'url': 'https://site.api.espn.com/apis/site/v2/sports/soccer/eng.1/scoreboard',
                 'captured_at': capture['captured_at'], 'requested_at': capture['requested_at']}
        channel = {'status': 'VALIDATED', 'created_at': fixture['cutoff_at'], 'eligible_fixture_count': 1}
        (run / 'source-metadata.json').write_bytes(analysis_freeze.encoded({'odds': odds, 'identity': board}))
        (run / 'market-channel.json').write_bytes(analysis_freeze.encoded(channel))


def league_capture(capture):
    raw = f"[{capture['payload']}]"
    start, _, event = capture['url'].partition('/events/')
    league = dict(capture, payload=raw, sha256=hashlib.sha256(raw.encode()).hexdigest(),
                  url=start + '/' + event.partition('/')[2])
    if 'capture_receipt' in capture:
        league['capture_receipt'] = dict(capture['capture_receipt'], sha256=league['sha256'], url=league['url'])
    return league


def status_cases(capture):
    requested = datetime.fromisoformat(capture['captured_at']) - timedelta(seconds=30)
    control = dict(capture, requested_at=requested.isoformat(), stale=False, live=False)
    yield 'valid', [control], {'C_TT', 'C_AH'}
    for flag in ('stale', 'live'):
        yield flag, [dict(control, **{flag: True})], set()
    endpoint = capture['url'].split('?')[0]
    tt = dict(control, url=endpoint + '?markets=team_totals')
    ah = dict(control, url=endpoint + '?markets=spreads')
    yield 'mixed_stale_tt', [dict(tt, stale=True), ah], {'C_AH'}
    yield 'mixed_live_ah', [tt, dict(ah, live=True)], {'C_TT'}


def file_checksums(root):
    return {path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in root.rglob('*') if path.is_file()}


class CandidatePublicationTests(unittest.TestCase):
    def test_summary_reports_signals_and_change_flags_without_editing_prediction(self):
        output = {
            'match_id': 'espn:900001', 'market_quality_tier': 'tier1_sharp_consensus',
            'candidate_arms': {'arms': {
                'F_top1_rerank': {'status': 'AVAILABLE', 'signals_used': ['correct_score'],
                                  'changed_primary': True},
                'G_top3_matrix_expansion': {'status': 'AVAILABLE', 'signals_used': ['alternate_totals', 'btts'],
                                            'changed_alternates': False},
                'E_draw_aware_wdl': {'status': 'AVAILABLE', 'draw_override_applied': True},
                'C_TT': {'status': 'UNAVAILABLE', 'reason': 'BASELINE_UNAVAILABLE'},
                'C_Elo': {'status': 'FALLBACK', 'reason': 'MISSING_ELO_HISTORY'},
            }},
        }
        before = deepcopy(output)
        with tempfile.TemporaryDirectory() as directory:
            source, out = Path(directory) / 'fixture.json', Path(directory) / 'out.json'
            source.write_text('{}', encoding='utf-8')
            argv = ['predict_active.py', str(source), '--out', str(out)]
            with (patch.object(sys, 'argv', argv), patch.object(predict_active, 'run', return_value=output),
                  patch.object(predict_active, 'publish'), redirect_stdout(io.StringIO()) as stdout,
                  redirect_stderr(io.StringIO()) as stderr):
                predict_active.main()
        self.assertEqual(output, before)
        self.assertEqual(stdout.getvalue(), f'{out}\n')
        text = stderr.getvalue()
        self.assertIn('match_id=espn:900001 market_quality_tier=tier1_sharp_consensus', text)
        self.assertIn('F_top1_rerank status=AVAILABLE signals_used=correct_score changed_primary=True', text)
        self.assertIn('G_top3_matrix_expansion status=AVAILABLE signals_used=alternate_totals,btts changed_alternates=False', text)
        self.assertIn('E_draw_aware_wdl status=AVAILABLE draw_override_applied=True', text)
        self.assertIn('C_TT status=UNAVAILABLE reason=BASELINE_UNAVAILABLE', text)
        self.assertIn('C_Elo status=FALLBACK reason=MISSING_ELO_HISTORY', text)
        self.assertIn('D_top3_concentrated status=UNAVAILABLE reason=MISSING_ARM_RESULT', text)

    def test_prediction_cli_checks_archive_and_direct_capture_clocks_before_first_freeze(self):
        fixture, capture = fixture_with_capture()
        with tempfile.TemporaryDirectory() as directory:
            self._check_prediction_cases(Path(directory), fixture, tuple(clock_cases(capture)), ('direct', 'archive'))

    def test_prediction_cli_rejects_stale_and_live_receipts_on_each_route_before_first_freeze(self):
        fixture, capture = fixture_with_capture('espn:900001')
        with tempfile.TemporaryDirectory() as directory:
            self._check_prediction_cases(Path(directory), fixture, tuple(status_cases(capture)),
                                         ('direct', 'archive', 'league'))

    def test_late_nested_receipt_and_market_clocks_are_excluded_from_first_freeze_and_review(self):
        with patch.object(test_single_model_review, 'datetime', Yesterday):
            fixture, capture = fixture_with_capture('espn:740152')
        cutoff = datetime.fromisoformat(fixture['cutoff_at'])
        captured = (cutoff - timedelta(minutes=1)).isoformat()
        late = (cutoff + timedelta(minutes=1)).isoformat()
        capture.update(captured_at=captured, requested_at=captured)
        event = json.loads(capture['payload'])
        market = event['bookmakers'][0]['markets'][0]
        market['captured_at'] = captured
        receipt = {'captured_at': captured, 'url': capture['url'], 'quoted_at': market['last_update'],
                   'origin_cutoff_at': captured, 'origin_created_at': fixture['cutoff_at']}
        cases = (
            ('valid', {}, captured, {'C_Elo', 'F_top1_rerank', 'G_top3_matrix_expansion'}),
            ('nested_quote', {'quoted_at': late}, captured, {'C_Elo', 'C_TT', 'C_AH', 'F_top1_rerank', 'G_top3_matrix_expansion'}),
            ('nested_origin', {'origin_created_at': late, 'origin_channel_created_at': late},
             captured, {'C_Elo', 'C_TT', 'C_AH', 'F_top1_rerank', 'G_top3_matrix_expansion'}),
            ('market_capture', {}, late, {'C_Elo', 'C_TT', 'F_top1_rerank', 'G_top3_matrix_expansion'}),
        )
        base = prediction_service.run(fixture)
        source = {'commit': 'a' * 40, 'status': 'GIT_IDENTIFIED', 'worktree_dirty': False}
        with tempfile.TemporaryDirectory() as directory:
            for name, clocks, market_capture, fallbacks in cases:
                market['captured_at'] = market_capture
                raw = json.dumps(event)
                sha = hashlib.sha256(raw.encode()).hexdigest()
                proof = dict(capture, payload=raw, sha256=sha, capture_receipt=dict(receipt, sha256=sha, **clocks))
                for route in ('direct', 'archive', 'league', 'direct_league'):
                    with self.subTest(case=name, route=route):
                        work = Path(directory) / name / route
                        arguments = write_clock_case(work / 'input', fixture, [
                            league_capture(proof) if route == 'direct_league' else proof,
                        ], 'direct' if route == 'direct_league' else route)
                        checksums = file_checksums(work / 'input')
                        out, freeze_root = work / 'first.json', work / 'freezes'
                        argv = ['predict_active.py', *map(str, arguments), '--out', str(out),
                                '--freeze-root', str(freeze_root)]
                        with (patch.object(sys, 'argv', argv), patch.object(analysis_freeze, 'datetime', Yesterday),
                              patch.object(prediction_service, 'source_identity', return_value=source),
                              redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO())):
                            predict_active.main()
                        record, = analysis_freeze.load_verified(freeze_root)
                        self.assertEqual(record['evaluation_slot'], 'FIRST_PREMATCH')
                        self.assertEqual(file_checksums(work / 'input'), checksums)
                        prediction = record['payload']
                        self.assertEqual(json.loads(out.read_bytes())['freeze_receipt']['sha256'], record['record_sha256'])
                        for field in MODEL_FIELDS:
                            self.assertEqual(prediction[field], base[field], field)
                        arms = prediction['candidate_arms']['arms']
                        self.assertEqual({key for key, arm in arms.items() if arm['status'] == 'FALLBACK'}, fallbacks)
                        self._check_review_reports(work, fixture, prediction, fallbacks)

    def _check_prediction_cases(self, root, fixture, cases, routes):
        baseline = prediction_service.run(fixture)
        self.assertIs(baseline['formal_kpi_eligible'], True)
        entry = Path(predict_active.__file__).resolve()
        market_arms = {'C_TT', 'C_AH'}
        control_matrices = {}
        for route in routes:
            for case, captures, available in cases:
                with self.subTest(route=route, case=case):
                    work = root / route / case
                    inputs = work / 'input'
                    args = write_clock_case(inputs, fixture, captures, route)
                    checksums = file_checksums(inputs)
                    out, freezes = work / 'prediction.json', work / 'freezes'
                    completed = subprocess.run(
                        [sys.executable, '-B', entry, *args, '--out', out, '--freeze-root', freezes],
                        cwd=entry.parent.parent, capture_output=True, text=True, timeout=60,
                    )
                    self.assertEqual(completed.returncode, 0, completed.stderr)
                    self.assertEqual(completed.stdout, f'{out}\n')
                    diagnostics = completed.stderr
                    self.assertIn(f"candidate_data_root_provided={route != 'direct'}", diagnostics)
                    if route == 'direct':
                        self.assertIn('[WARN] --candidate-data-root not provided; archived score_market_captures '
                                      'and C_Elo history were not attached', diagnostics)
                    else:
                        self.assertNotIn('[WARN]', diagnostics)
                    self.assertEqual(file_checksums(inputs), checksums)
                    issued = json.loads(out.read_bytes())
                    receipt = issued.pop('freeze_receipt')
                    record, = analysis_freeze.load_verified(freezes)
                    self.assertEqual((record['evaluation_slot'], record['revision'], record['previous_sha256'],
                                      record['model_promotion']), ('FIRST_PREMATCH', 1, None, False))
                    self.assertEqual((receipt['freeze_id'], receipt['sha256']), (record['freeze_id'], record['record_sha256']))
                    self.assertEqual(record['payload'], issued)
                    self.assertEqual(core_fixture(record['fixture']), fixture)
                    self.assertEqual(issued['input'], fixture)
                    self.assertEqual(issued['model']['input'], fixture)
                    envelope = issued['candidate_arms']
                    fixture_hash = analysis_freeze.digest(record['fixture'])
                    self.assertEqual(envelope['input_sha256'], fixture_hash)
                    self.assertEqual(issued['execution_audit']['fixture_sha256'], fixture_hash)
                    self.assertEqual(envelope['matrix_hash'], baseline['matrix_hash'])
                    replayed_features = market_features(record['fixture'])
                    for name, market in (('C_TT', 'team_totals'), ('C_AH', 'spreads')):
                        self.assertEqual(replayed_features[market]['status'],
                                         'AVAILABLE' if name in available else 'UNAVAILABLE', market)
                    for field in MODEL_FIELDS:
                        self.assertEqual(issued[field], baseline[field], field)

                    arms = envelope['arms']
                    self.assertIn(f"market_quality_tier={issued['market_quality_tier']}", diagnostics)
                    active = [name for name in ARM_IDS if name not in RETIRED_SHADOW_ARMS]
                    self.assertEqual([line.split()[0] for line in diagnostics.splitlines() if ' status=' in line], active)
                    for name in active:
                        self.assertIn(f"{name} status={arms[name]['status']}", diagnostics)
                    self.assertIn(f"C_Elo status=FALLBACK reason={arms['C_Elo']['reason']}", diagnostics)
                    self.assertIn('reason=NO_ELIGIBLE_SCORE_MARKET_SIGNALS', diagnostics)
                    self.assertIn('btts:NOT_REQUESTED', diagnostics)
                    self.assertIn('draw_override_applied=', diagnostics)
                    for name in arms.keys() - market_arms:
                        self.assertEqual(arms[name], baseline['candidate_arms']['arms'][name], name)
                    self.assertEqual({name: arms[name]['status'] for name in market_arms},
                                     {name: 'AVAILABLE' if name in available else 'FALLBACK' for name in market_arms})
                    for name in market_arms:
                        arm = arms[name]
                        if name in available:
                            checksum = analysis_freeze.digest(arm['matrix'])
                            self.assertEqual(arm['matrix_sha256'], checksum)
                            self.assertNotEqual(checksum, baseline['matrix_hash'])
                            self.assertEqual(checksum, control_matrices.setdefault(name, checksum))
                        else:
                            self.assertEqual(arm['fallback_arm'], 'A_baseline')
                            self.assertEqual(arm['matrix_sha256'], arms['A_baseline']['matrix_sha256'])
                            self.assertNotIn('matrix', arm)

    def test_optional_evidence_only_changes_shadow_and_its_input_hash(self):
        fixture, capture = fixture_with_capture()
        direct = prediction_engine.predict_match(fixture)['prediction']
        baseline = prediction_service.run(fixture)
        self.assertIs(baseline['formal_kpi_eligible'], True)
        for field in ('primary', 'primary_probability', 'decoupled_top3', 'top3', 'wdl', 'wdl_probabilities',
                      'full_win_total', 'matrix', 'matrix_hash', 'consensus_matrix_sha256', 'kernel_matrix_sha256'):
            self.assertEqual(baseline[field], direct[field], field)
        for valid in (True, False):
            with self.subTest(valid=valid):
                receipt = capture if valid else dict(capture, price_time_basis='fetch_time')
                upgraded = dict(fixture, candidate_market_captures=[receipt], elo_history=[])
                before = deepcopy(upgraded)
                result = prediction_service.run(upgraded)
                self.assertEqual(upgraded, before)
                for key in MODEL_FIELDS:
                    self.assertEqual(result[key], baseline[key], key)
                self.assertEqual(result['input'], fixture)
                self.assertEqual(result['model']['input'], fixture)
                arms = result['candidate_arms']
                self.assertEqual(tuple(arms['arms']), ARM_IDS)
                self.assertEqual(set(arms['arms']), set(ARM_IDS))
                self.assertEqual(arms['arms']['E_draw_aware_wdl']['status'], 'AVAILABLE')
                self.assertIsInstance(arms['arms']['E_draw_aware_wdl']['draw_override_applied'], bool)
                self.assertEqual(arms['input_sha256'], analysis_freeze.digest(upgraded))
                self.assertNotEqual(arms['input_sha256'], baseline['candidate_arms']['input_sha256'])
                self.assertEqual(arms['matrix_hash'], baseline['matrix_hash'])
                for name in ('C_TT', 'C_AH'):
                    self.assertEqual(arms['arms'][name]['status'], 'AVAILABLE' if valid else 'FALLBACK', name)
                self.assertEqual(arms['arms']['C_Elo']['status'], 'FALLBACK')
                record = {'fixture': upgraded, 'payload': result}
                formal, reasons = freeze_archive_review._evaluate_formal_kpi_eligibility(record)
                self.assertTrue(formal, reasons)
                publication.validate_identity(result, upgraded)
                with self.assertRaisesRegex(ValueError, 'checksum'):
                    publication.validate_identity(result, dict(upgraded, candidate_market_captures=[]))

    def test_local_cli_freezes_the_input_arms_and_reuses_them_on_resume(self):
        fixture, capture = fixture_with_capture()
        fixture['candidate_market_captures'] = [capture]
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            source, out, freezes = work / 'fixture.json', work / 'prediction.json', work / 'freezes'
            source.write_text(json.dumps(fixture), encoding='utf-8')
            (work / 'requests.jsonl').touch()
            argv = ['predict_active.py', str(source), '--out', str(out), '--freeze-root', str(freezes),
                    '--candidate-data-root', str(work)]
            with patch.object(sys, 'argv', argv), redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as first:
                predict_active.main()
            issued = json.loads(out.read_bytes())
            record, = analysis_freeze.load_verified(freezes)
            frozen = record['payload']['candidate_arms']
            self.assertEqual(frozen, issued['candidate_arms'])
            self.assertEqual(record['evaluation_slot'], 'FIRST_PREMATCH')
            self.assertFalse(record['model_promotion'])
            self.assertEqual(frozen['input_sha256'], analysis_freeze.digest(record['fixture']))
            self.assertEqual(record['fixture']['candidate_market_captures'], [capture])
            self.assertEqual(frozen['arms']['A_baseline']['top3'], issued['decoupled_top3'])
            self.assertEqual(frozen['arms']['C_TT']['status'], 'AVAILABLE')
            checksums = file_checksums(freezes)
            original = out.read_bytes()
            resume = ['predict_active.py', '--out', str(out), '--resume-publication']
            with (patch.object(sys, 'argv', resume), patch.object(predict_active, 'run') as inference,
                  redirect_stdout(io.StringIO()) as stdout, redirect_stderr(io.StringIO()) as stderr):
                predict_active.main()
            inference.assert_not_called()
            self.assertEqual(stdout.getvalue(), f'{out}\n')
            self.assertEqual(stderr.getvalue(), first.getvalue().replace(
                'candidate_data_root_provided=True', 'candidate_data_root_provided=unknown'))
            self.assertEqual(file_checksums(freezes), checksums)
            self.assertEqual(out.read_bytes(), original)
            self.assertEqual(issued['freeze_receipt']['sha256'], record['record_sha256'])
            self.assertEqual(analysis_freeze.load_verified(freezes), [record])

    def test_both_public_reviews_pair_native_forecasts_and_exclude_the_missing_feature(self):
        with patch.object(test_single_model_review, 'datetime', Yesterday):
            fixture, capture = fixture_with_capture()
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            direct = dict(fixture, candidate_market_captures=[capture])
            self._check_review_pairs(work / 'direct', direct, {'C_Elo', 'F_top1_rerank', 'G_top3_matrix_expansion'})
            _, captures, _ = next(case for case in status_cases(capture) if case[0] == 'mixed_live_ah')
            _, _, data = write_clock_case(work / 'archive' / 'input', fixture, captures, 'archive')
            prepared = prepare_candidate_fixture(fixture, data)
            self._check_review_pairs(work / 'archive', prepared, {'C_AH', 'C_Elo', 'F_top1_rerank', 'G_top3_matrix_expansion'})

    def _check_review_pairs(self, work, fixture, fallbacks):
        source = {'commit': 'a' * 40, 'status': 'GIT_IDENTIFIED', 'worktree_dirty': False}
        with patch.object(prediction_service, 'source_identity', return_value=source):
            prediction = prediction_service.run(fixture)
        freeze_root = work / 'freezes'
        work.mkdir(parents=True, exist_ok=True)
        with patch.object(analysis_freeze, 'datetime', Yesterday):
            publication.publish(prediction, fixture, out=work / 'first.json', freeze_root=freeze_root)
        record, = analysis_freeze.load_verified(freeze_root)
        self.assertEqual(record['payload']['candidate_arms'], prediction['candidate_arms'])
        self._check_review_reports(work, fixture, prediction, fallbacks)

    def _check_review_reports(self, work, fixture, prediction, fallbacks):
        home, away = map(int, prediction['primary'].split('-'))
        root = Path(__file__).resolve().parents[1]
        freeze_root = work / 'freezes'
        results = work / 'results.json'
        results.write_text(json.dumps([_ft(fixture['match_id'], home, away)]), encoding='utf-8')
        for entry in ((root / 'scripts/archive_and_review.py', 'review'), (root / 'runtime/single_model_review.py',)):
            with self.subTest(fallbacks=fallbacks, entry=entry):
                completed = subprocess.run(
                    [sys.executable, *entry, '--mode', 'batch', '--freeze-root', freeze_root, '--results', results,
                     '--out', work / 'review.json'],
                    capture_output=True, text=True, timeout=60,
                )
                self.assertEqual(completed.returncode, 0, completed.stderr)
                report = json.loads((work / 'review.json').read_bytes())
                group = report['market_diagnostics']['candidate_arms']['cohorts']['full_batch']
                self.assertEqual((group['match_count'], group['forward_pairable_count']), (1, 1))
                for name, arm in group['arms'].items():
                    native = name not in fallbacks
                    self.assertEqual((arm['available_count'], arm['fallback_count']), (int(native), int(not native)), name)
                    for metric in arm['metrics'].values():
                        self.assertEqual(metric['paired_count'], int(native), name)
                    if native:
                        stats = arm['metrics']['top1']
                        expected = int(prediction['candidate_arms']['arms'][name]['primary'] == prediction['primary'])
                        self.assertEqual((stats['baseline_hits'], stats['candidate_hits'], stats['net_gain']),
                                         (1, expected, expected - 1), name)


if __name__ == '__main__':
    unittest.main()
