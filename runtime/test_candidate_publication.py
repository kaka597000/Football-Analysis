"""Exercise PR-C through the same prediction, publication and review paths as the daily job."""
from contextlib import redirect_stdout
from copy import deepcopy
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
from runtime.research.candidate_arms import ARM_IDS
from runtime.research.test_freeze_archive_review import _ft
from runtime.test_dual_review_ledgers import Yesterday


MODEL_FIELDS = (
    'status', 'primary', 'primary_probability', 'top3', 'decoupled_top3', 'consensus_top3',
    'kernel_top3', 'wdl', 'wdl_probabilities', 'full_win_total', 'matrix', 'matrix_hash',
    'consensus_matrix_sha256', 'kernel_matrix_sha256', 'formal_kpi_eligible',
    'team_goal_analysis', 'score_distribution_audit', 'market_movement', 'match_alerts',
)


def fixture_with_capture():
    fixture = test_single_model_review._make_live_fixture(
        '900001', 'eng.1', 'Synthetic Home', 'Synthetic Away', line=2.75,
        books=[('Pinnacle', {'home': 1.75, 'draw': 3.8, 'away': 4.8}, {'over': 1.92, 'under': 1.96})],
    )
    primary_quote = fixture['total_quote']
    original = fixture['quote_source_evidence'][primary_quote['source_sha256']]['payload']
    event, = json.loads(original)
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


class CandidatePublicationTests(unittest.TestCase):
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
                self.assertEqual(set(arms['arms']), set(ARM_IDS))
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
            with patch.object(sys, 'argv', argv), redirect_stdout(io.StringIO()):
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
            with patch.object(sys, 'argv', ['predict_active.py', '--out', str(out), '--resume-publication']), redirect_stdout(io.StringIO()):
                predict_active.main()
            self.assertEqual(analysis_freeze.load_verified(freezes), [record])

    def test_both_public_reviews_pair_native_forecasts_and_exclude_the_missing_feature(self):
        with patch.object(test_single_model_review, 'datetime', Yesterday):
            fixture, capture = fixture_with_capture()
        fixture['candidate_market_captures'] = [capture]
        source = {'commit': 'a' * 40, 'status': 'GIT_IDENTIFIED', 'worktree_dirty': False}
        with patch.object(prediction_service, 'source_identity', return_value=source):
            prediction = prediction_service.run(fixture)
        home, away = map(int, prediction['primary'].split('-'))
        root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            freeze_root = work / 'freezes'
            with patch.object(analysis_freeze, 'datetime', Yesterday):
                publication.publish(prediction, fixture, out=work / 'first.json', freeze_root=freeze_root)
            results = work / 'results.json'
            results.write_text(json.dumps([_ft(fixture['match_id'], home, away)]), encoding='utf-8')
            for entry in ((root / 'scripts/archive_and_review.py', 'review'), (root / 'runtime/single_model_review.py',)):
                with self.subTest(entry=entry):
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
                        native = name != 'C_Elo'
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
