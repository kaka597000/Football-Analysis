"""Tests for the pre-match shadow Top3 arms and their shared score contract."""
import copy
from datetime import datetime
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import numpy as np

from runtime import prediction_service, sharp_consensus_kernel
from runtime.research import analysis_freeze
from runtime.research.alert_aware_top3 import ARM_NAMES, VERSION, build_shadow_top3_arms, valid_top3
from runtime.research.test_freeze_archive_review import _ft
from runtime.research.test_match_alerts import _retain_drift_capture, _snapshot
from runtime.sharp_consensus_kernel import SIDES, VERSION as KERNEL_VERSION, probabilities


HOME_FAVORITE = np.array([
    [.02, .09, .08, 0],
    [.20, .16, .07, 0],
    [.14, .12, .02, 0],
    [.05, .03, .02, 0],
])
HOME_D1 = ['1-0', '2-0', '2-1']


def _prediction(d1):
    return {'version': KERNEL_VERSION, 'status': 'AVAILABLE', 'primary': d1[0], 'decoupled_top3': list(d1),
            'top3': [d1[0], '3-0', '3-1']}


def _upset(favorite, level, scores):
    return {'status': 'AVAILABLE' if favorite else 'NO_CLEAR_FAVORITE',
            'favorite_side': favorite, 'level': level, 'top_upset_scores': scores}


def _wdl(matrix):
    return dict(zip(SIDES, map(float, probabilities(matrix))))


def _review_fixture(match_id, home, away):
    fixture = dict(match_id=match_id, competition='eng.1', stage='regular', home=home, away=away,
                   cutoff_at='2026-11-30T12:45:00Z', kickoff_at='2026-11-30T14:00:00Z',
                   score_basis='regulation_90')
    snapshots = [
        dict(_snapshot(book, market, odds, line=line, quoted_at='2026-11-30T12:30:00Z',
                       query_time='2026-11-30T12:35:00Z'), match_id=match_id, provider_match_id=f'event-{match_id}')
        for book, market, odds, line in (
            ('Pinnacle', '1x2', {'home': 1.72, 'draw': 4.10, 'away': 4.60}, None),
            ('Pinnacle', 'totals', {'over': 1.85, 'under': 2.02}, 3.25),
            ('DraftKings', '1x2', {'home': 1.48, 'draw': 4.50, 'away': 6.80}, None),
        )
    ]
    _retain_drift_capture(fixture, *snapshots)
    fixture['market_snapshots'] = snapshots
    fixture['total_quote'] = dict(snapshots[1], market='asian_total', verified=True, over_odds=1.85, under_odds=2.02)
    return fixture


class AlertAwareTop3Tests(unittest.TestCase):
    def assert_arms(self, arms, d1, hedge, diversified):
        self.assertEqual(arms, {
            'version': VERSION,
            'status': 'AVAILABLE',
            'baseline_d1': d1,
            'upset_hedge_top3': [*d1[:2], hedge],
            'diversified_top3': [*d1[:2], diversified],
        })
        self.assertTrue(all(valid_top3(arms[name], primary=d1[0]) for name in ARM_NAMES))

    def assert_unavailable(self, arms, reason):
        self.assertEqual(arms, {'version': VERSION, 'status': 'UNAVAILABLE', 'reason': reason,
                                **{arm: [] for arm in ARM_NAMES}})

    def test_home_watch_hedge_and_diversification_use_different_candidate_pools(self):
        # The best non-home cell is a draw, while the second WDL outcome is away.
        prediction = _prediction(HOME_D1)
        alert = _upset('home', 'watch', ['0-2', '1-1', '0-1', '1-0'])
        arms = build_shadow_top3_arms(prediction, HOME_FAVORITE, _wdl(HOME_FAVORITE), alert)
        self.assert_arms(arms, HOME_D1, '1-1', '0-1')

    def test_away_high_hedge_and_diversification_choose_home_or_draw(self):
        matrix = HOME_FAVORITE.T
        d1 = ['0-1', '0-2', '1-2']
        alert = _upset('away', 'high', ['1-1', '1-0', '2-0'])
        arms = build_shadow_top3_arms(_prediction(d1), matrix, _wdl(matrix), alert)
        self.assert_arms(arms, d1, '1-1', '1-0')

    def test_hedge_uses_third_alert_score_when_first_two_are_d1_picks(self):
        matrix = np.array([
            [.19, .05, .04, 0],
            [.12, .21, 0, 0],
            [.10, .11, .01, 0],
            [.09, .05, .03, 0],
        ])
        d1 = ['1-1', '0-0', '2-1']
        alert = _upset('home', 'watch', ['1-1', '0-0', '0-1'])
        arms = build_shadow_top3_arms(_prediction(d1), matrix, _wdl(matrix), alert)
        self.assert_arms(arms, d1, '0-1', '2-1')

        # Diversification requires that all three D1 scores favor the clear favorite.
        draws = ['1-1', '0-0', '2-2']
        arms = build_shadow_top3_arms(_prediction(draws), matrix, _wdl(matrix), alert)
        self.assert_arms(arms, draws, '0-1', '2-2')

    def test_stable_ties_use_wdl_order_then_home_and_away_goals(self):
        matrix = np.array([
            [.10, .10, .06, 0],
            [.20, .10, .04, 0],
            [.14, .12, 0, 0],
            [.09, .03, .02, 0],
        ])
        alert = _upset('home', 'watch', ['1-1', '0-1', '0-0'])
        wdl = {'away': .20, 'draw': .20, 'home': .60}
        arms = build_shadow_top3_arms(_prediction(HOME_D1), matrix, wdl, alert)
        self.assert_arms(arms, HOME_D1, '0-0', '0-0')

    def test_untriggered_hedge_does_not_prevent_diversification(self):
        alert = _upset('home', 'none', ['1-1', '0-1', '0-2'])
        arms = build_shadow_top3_arms(_prediction(HOME_D1), HOME_FAVORITE, _wdl(HOME_FAVORITE), alert)
        self.assert_arms(arms, HOME_D1, '2-1', '0-1')

    def test_draw_and_no_clear_favorite_keep_both_arms_at_d1(self):
        for probs in (
            {'home': .30, 'draw': .50, 'away': .20},
            {'home': .40, 'draw': .20, 'away': .40},
        ):
            with self.subTest(wdl=probs):
                alert = _upset(None, 'none', [])
                arms = build_shadow_top3_arms(_prediction(HOME_D1), HOME_FAVORITE, probs, alert)
                self.assert_arms(arms, HOME_D1, '2-1', '2-1')

    def test_no_distinct_or_positive_candidate_keeps_the_third_score(self):
        matrix = np.array([[0, 0, 0], [.40, 0, 0], [.35, .25, 0]])
        alert = _upset('home', 'high', ['0-0', '0-0', '1-0', '9-9', 'bad'])
        arms = build_shadow_top3_arms(_prediction(HOME_D1), matrix, _wdl(matrix), alert)
        self.assert_arms(arms, HOME_D1, '2-1', '2-1')

        d1 = ['1-0', '1-1', '2-0']
        alert = _upset('home', 'watch', ['1-1', '1-1', '1-0'])
        arms = build_shadow_top3_arms(_prediction(d1), HOME_FAVORITE, _wdl(HOME_FAVORITE), alert)
        self.assert_arms(arms, d1, '2-0', '2-0')

    def test_hedge_can_retain_the_existing_valid_third_score(self):
        d1 = ['1-0', '2-0', '1-1']
        alert = _upset('home', 'watch', ['1-1', '0-1', '0-2'])
        arms = build_shadow_top3_arms(_prediction(d1), HOME_FAVORITE, _wdl(HOME_FAVORITE), alert)
        self.assert_arms(arms, d1, '1-1', '1-1')

    def test_missing_d1_never_falls_back_to_a_display_or_consensus_list(self):
        prediction = _prediction(HOME_D1)
        prediction['top3'] = prediction.pop('decoupled_top3')
        prediction['consensus_top3'] = list(HOME_D1)
        prediction['displayed_output'] = {'top3': list(HOME_D1)}
        arms = build_shadow_top3_arms(prediction, HOME_FAVORITE, _wdl(HOME_FAVORITE), {})
        self.assert_unavailable(arms, 'MISSING_DECOUPLED_TOP3')

    def test_malformed_d1_rejects_bad_primary_membership_order_and_scores(self):
        for d1 in ([], ['1-0', '2-0'], ['1-0', '2-0', '2-1', '3-0'],
                   ['1-0', '2-0', '2-0'], ['2-0', '2-1', '3-0'], ['2-0', '1-0', '2-1'],
                   ['1-0', '02-0', '2-1'], ['1-0', '2-0', '２-１'], ['1-0', ['2', '0'], '2-1']):
            with self.subTest(d1=d1):
                prediction = dict(_prediction(HOME_D1), decoupled_top3=d1)
                arms = build_shadow_top3_arms(prediction, HOME_FAVORITE, _wdl(HOME_FAVORITE), {})
                self.assertFalse(valid_top3(d1, primary=prediction['primary']))
                self.assert_unavailable(arms, 'INVALID_DECOUPLED_TOP3')

    def test_d1_must_fit_both_matrix_dimensions(self):
        matrix = np.array([[.05, .10], [.30, .10], [.25, .20]])
        wdl = _wdl(matrix)
        alert = _upset('home', 'none', [])

        prediction = dict(_prediction(HOME_D1), matrix=matrix.tolist())
        arms = build_shadow_top3_arms(prediction, matrix, wdl, alert)
        self.assert_arms(arms, HOME_D1, '2-1', '1-1')
        self.assertTrue(valid_top3(HOME_D1, primary='1-0', matrix_shape=(3, 2)))
        self.assertFalse(valid_top3(HOME_D1, primary='1-0', matrix_shape=(2, 3)))

        for d1 in (['99-1', '2-0', '2-1'], ['1-0', '3-0', '2-1'], ['1-0', '2-0', '2-2']):
            with self.subTest(d1=d1):
                prediction = dict(_prediction(d1), matrix=matrix.tolist())
                arms = build_shadow_top3_arms(prediction, matrix, wdl, alert)
                self.assertTrue(valid_top3(d1, primary=d1[0]))
                self.assert_unavailable(arms, 'INVALID_DECOUPLED_TOP3')

    def test_requires_explicit_available_prediction_status(self):
        prediction = _prediction(HOME_D1)
        prediction.pop('status')
        wdl = _wdl(HOME_FAVORITE)
        arms = build_shadow_top3_arms(prediction, HOME_FAVORITE, wdl, {})
        self.assert_unavailable(arms, 'PREDICTION_UNAVAILABLE')
        for status in (
            'UNAVAILABLE', 'available', ' AVAILABLE ', None, ['AVAILABLE'], np.array(['AVAILABLE'] * 2),
        ):
            with self.subTest(status=status):
                source = dict(prediction, status=status)
                arms = build_shadow_top3_arms(source, HOME_FAVORITE, wdl, {})
                self.assert_unavailable(arms, 'PREDICTION_UNAVAILABLE')

    def test_rejects_an_explicit_incompatible_model_version(self):
        prediction = dict(_prediction(HOME_D1), model_version=KERNEL_VERSION)
        wdl = _wdl(HOME_FAVORITE)
        arms = build_shadow_top3_arms(prediction, HOME_FAVORITE, wdl, {})
        self.assert_arms(arms, HOME_D1, '2-1', '2-1')

        for key in ('version', 'model_version'):
            for invalid_version in ('WCPP-SHARP-KERNEL-0', None, {'version': KERNEL_VERSION}):
                with self.subTest(key=key, version=invalid_version):
                    source = dict(prediction, **{key: invalid_version})
                    arms = build_shadow_top3_arms(source, HOME_FAVORITE, wdl, {})
                    self.assert_unavailable(arms, 'UNSUPPORTED_MODEL_VERSION')

    def test_abstention_missing_matrix_and_invalid_probabilities_are_unavailable(self):
        alert = _upset('home', 'high', ['1-1'])
        prediction = _prediction(HOME_D1)
        wdl = _wdl(HOME_FAVORITE)
        for source, matrix, probs, reason in (
            (None, HOME_FAVORITE, wdl, 'INVALID_PREDICTION'),
            (dict(prediction, status='ABSTAIN'), HOME_FAVORITE, wdl, 'MODEL_ABSTAIN'),
            (prediction, None, wdl, 'MISSING_SCORE_MATRIX'),
            (prediction, [], wdl, 'INVALID_SCORE_MATRIX'),
            (prediction, [[.9, .2], [.1]], wdl, 'INVALID_SCORE_MATRIX'),
            (prediction, [[float('nan')]], wdl, 'INVALID_SCORE_MATRIX'),
            (prediction, [[-.1, 1.1]], wdl, 'INVALID_SCORE_MATRIX'),
            (prediction, [[.9]], wdl, 'INVALID_SCORE_MATRIX'),
            (prediction, [[1e308, 1e308]], wdl, 'INVALID_SCORE_MATRIX'),
            (prediction, HOME_FAVORITE, {'home': .9}, 'INVALID_WDL_PROBABILITIES'),
        ):
            with self.subTest(reason=reason):
                arms = build_shadow_top3_arms(source, matrix, probs, alert)
                self.assert_unavailable(arms, reason)

    def test_malformed_alert_metadata_cannot_select_a_hedge(self):
        prediction = _prediction(HOME_D1)
        wdl = _wdl(HOME_FAVORITE)
        for key in ('status', 'favorite_side', 'level'):
            with self.subTest(key=key):
                alert = _upset('home', 'watch', ['1-1', '0-1'])
                alert[key] = np.array(['watch', 'high'])
                arms = build_shadow_top3_arms(prediction, HOME_FAVORITE, wdl, alert)
                self.assert_arms(arms, HOME_D1, '2-1', '0-1' if key == 'level' else '2-1')

    def test_build_is_deterministic_and_independent_of_mutable_prediction_data(self):
        matrix = HOME_FAVORITE.copy()
        matrix.setflags(write=False)
        wdl = _wdl(matrix)
        prediction = dict(_prediction(HOME_D1), matrix=matrix.tolist(), wdl_probabilities=wdl,
                          wdl='home', full_win_total={'line': 2.5, 'strict_full_win_direction': 'under'})
        alert = _upset('home', 'high', ['1-1', '0-1', '0-2'])
        original_prediction = copy.deepcopy(prediction)
        original_alert = copy.deepcopy(alert)

        first = build_shadow_top3_arms(prediction, matrix, wdl, alert)
        second = build_shadow_top3_arms(prediction, matrix, wdl, alert)

        self.assertEqual(first, second)
        first['baseline_d1'][0] = '9-9'
        self.assertEqual(first['upset_hedge_top3'][0], HOME_D1[0])
        self.assertEqual(first['diversified_top3'][0], HOME_D1[0])
        self.assertEqual(second['baseline_d1'], HOME_D1)
        self.assertEqual(prediction, original_prediction)
        self.assertEqual(alert, original_alert)
        np.testing.assert_array_equal(matrix, HOME_FAVORITE)

    def test_prediction_freeze_and_public_batch_review_settle_the_generated_arms(self):
        fixtures = [_review_fixture('espn:777101', 'Arsenal', 'Brentford'),
                    _review_fixture('espn:777102', 'Liverpool', 'Fulham')]
        with (tempfile.TemporaryDirectory() as tmp,
              patch.object(sharp_consensus_kernel, 'datetime', wraps=datetime) as prediction_clock,
              patch.object(analysis_freeze, 'datetime', wraps=datetime) as freeze_clock):
            prediction_clock.now.return_value = datetime.fromisoformat('2026-11-30T12:45:30+00:00')
            freeze_clock.now.return_value = datetime.fromisoformat('2026-11-30T20:46:00+08:00')
            root = Path(tmp)
            freeze_root = root / 'freezes'
            frozen_hashes = set()
            for fixture in fixtures:
                prediction = prediction_service.run(fixture)
                self.assertTrue(prediction['formal_kpi_eligible'])
                arms = prediction['match_alerts']['shadow_top3_arms']
                self.assertEqual(arms['baseline_d1'], prediction['decoupled_top3'])
                self.assertEqual(arms['baseline_d1'], prediction['top3'])
                self.assertEqual(arms['baseline_d1'][0], prediction['primary'])

                receipt = analysis_freeze.save(prediction, fixture, stage='prematch',
                                               track=analysis_freeze.DEFAULT_TRACK, root=freeze_root)
                record = analysis_freeze.verify(json.loads(Path(receipt['path']).read_bytes()))
                self.assertEqual(record['payload']['match_alerts']['shadow_top3_arms'], arms)
                self.assertEqual(record['record_sha256'], receipt['sha256'])
                frozen_hashes.add(record['record_sha256'])

                tampered = copy.deepcopy(record)
                tampered['payload']['match_alerts']['shadow_top3_arms']['upset_hedge_top3'][2] = '3-3'
                with self.assertRaisesRegex(ValueError, 'freeze checksum mismatch'):
                    analysis_freeze.verify(tampered)

            # Supply the two full-time results independently of the predictions.
            results = [_ft(fixture['match_id'], *score, home=fixture['home'], away=fixture['away'])
                       for fixture, score in zip(fixtures, ((2, 2), (2, 0)))]
            results_path, report_path = root / 'results.json', root / 'report.json'
            results_path.write_text(json.dumps(results), encoding='utf-8')
            command = Path(prediction_service.__file__).with_name('single_model_review.py')
            completed = subprocess.run([sys.executable, command, '--mode', 'batch', '--freeze-root', freeze_root,
                                        '--results', results_path, '--out', report_path],
                                       capture_output=True, text=True)
            self.assertEqual(completed.returncode, 0, completed.stderr)
            report = json.loads(report_path.read_bytes())

        diagnostics = report['market_diagnostics']['shadow_top3_arms']
        self.assertEqual({row['record_sha256'] for row in diagnostics['matches']}, frozen_hashes)
        model_kpis = report['formal_kpis']['model']['overall']
        self.assertEqual((model_kpis['top3_hits'], model_kpis['top3_evaluated_count']), (1, 2))
        formal = diagnostics['cohorts']['full_batch']['formal']
        for name, changes in (('upset_hedge_top3', (2, 1, 1)), ('diversified_top3', (0, 0, 0))):
            stats = formal[name]
            self.assertEqual((stats['paired_count'], stats['batch_count'], stats['batch_coverage']), (2, 2, 1.0))
            self.assertEqual((stats['baseline_hits'], stats['arm_hits'], stats['net_hits']), (1, 1, 0))
            self.assertEqual((stats['changed_count'], stats['gained_count'], stats['lost_count']), changes)


if __name__ == '__main__':
    unittest.main()
