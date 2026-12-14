"""Check the seven candidate arms through the normal in-memory Sharp entrypoint."""
from copy import deepcopy
import json
import math
import unittest
from unittest.mock import patch

import numpy as np

from runtime import prediction_service
from runtime.quote_contract import digest
from runtime.research import candidate_arms
from runtime.research.score_distribution_audit import parse_score
from runtime.sharp_consensus_kernel import predict, score_picks, top_three_scores
from test_sharp_consensus_kernel import _fixture


class CandidateArmsTests(unittest.TestCase):
    def setUp(self):
        self.fixture = _fixture(
            line=2.75, primary_h2h={'home': 1.60, 'draw': 4.00, 'away': 5.00},
            over_odds=1.83, under_odds=1.95, extra_books=[],
        )
        self.source = {'commit': 'a' * 40, 'worktree_dirty': False, 'status': 'GIT_IDENTIFIED'}
        self.team_total = {
            'status': 'AVAILABLE', 'quotes': [{'team': 'home', 'line': 1.25, 'over_share': 0.82}],
            'evidence': {'accepted': 1},
        }
        self.spread = {
            'status': 'AVAILABLE', 'quotes': [{'home_line': -0.75, 'home_share': 0.80}],
            'evidence': {'accepted': 1},
        }
        self.elo = {
            'status': 'AVAILABLE', 'home_rating': 1625.0, 'away_rating': 1480.0,
            'as_of': '2026-11-29T13:00:00Z', 'evidence': {'prior_results': 45},
        }

    def _run(self, *, fixture=None, market=None, elo=None):
        if fixture is None:
            fixture = self.fixture
        with (patch.object(prediction_service, 'source_identity', return_value=self.source),
              patch.object(candidate_arms, 'market_features', return_value=market),
              patch.object(candidate_arms, 'prematch_elo', return_value=elo)):
            return prediction_service.run(fixture)

    def _assert_fallback(self, arm, baseline, reason):
        self.assertEqual(arm['status'], 'FALLBACK')
        self.assertEqual(arm['reason'], reason)
        self.assertEqual(arm['fallback_arm'], candidate_arms.BASELINE_ARM)
        self.assertEqual({key: arm[key] for key in baseline if key not in ('status', 'reason')},
                         {key: value for key, value in baseline.items() if key not in ('status', 'reason')})

    def test_official_sharp_values_and_actual_c2b_unchanged(self):
        fixture_before = deepcopy(self.fixture)
        original = predict(self.fixture)
        output = self._run()
        envelope = output['candidate_arms']
        arms = envelope['arms']
        self.assertEqual(self.fixture, fixture_before)
        self.assertEqual({k: v for k, v in output['model'].items() if k != 'generated_at'},
                         {k: v for k, v in original.items() if k != 'generated_at'})
        self.assertEqual(tuple(arms), candidate_arms.ARM_IDS)
        self.assertEqual(envelope['version'], candidate_arms.VERSION)
        self.assertEqual(envelope['status'], 'AVAILABLE')
        self.assertEqual(envelope['source_commit'], output['execution_audit']['source_identity']['commit'])
        self.assertEqual(envelope['input_sha256'], digest(self.fixture))
        self.assertEqual(envelope['input_sha256'], output['execution_audit']['fixture_sha256'])
        self.assertEqual(envelope['matrix_hash'], original['matrix_hash'])
        self.assertEqual(envelope['matrix_hash'], digest(original['matrix']))
        self.assertTrue(envelope['forward_pairable'])
        self.assertEqual(json.loads(json.dumps(envelope, allow_nan=False)), envelope)

        baseline, kernel, concentrated, draw_aware = (arms[key] for key in (
            candidate_arms.BASELINE_ARM, 'B_c2b_primary', 'D_top3_concentrated', 'E_draw_aware_wdl',
        ))
        self.assertEqual(
            candidate_arms.ARM_IDS[-4:],
            (
                'D_top3_concentrated', 'E_draw_aware_wdl',
                candidate_arms.TOP1_RERANK_ARM, candidate_arms.TOP3_EXPANSION_ARM,
            ),
        )
        self.assertEqual(candidate_arms.DRAW_AWARE_MAX_SIDE_GAP, 0.12)
        self.assertEqual(candidate_arms.DRAW_AWARE_MIN_PROB, 0.26)
        self.assertEqual(baseline['primary'], original['primary'])
        self.assertEqual(baseline['top3'], original['decoupled_top3'])
        self.assertEqual(baseline['matrix_sha256'], original['consensus_matrix_sha256'])
        self.assertEqual(kernel['top3'], original['kernel_top3'])
        self.assertEqual(kernel['primary'], original['kernel_top3'][0])
        self.assertNotEqual(kernel['primary'], baseline['primary'])
        self.assertEqual(kernel['matrix_sha256'], original['kernel_matrix_sha256'])
        self.assertEqual(kernel['direction_matrix_sha256'], original['matrix_hash'])
        self.assertEqual(concentrated['top3'], original['consensus_top3'])
        self.assertEqual(concentrated, {**baseline, 'top3': original['consensus_top3']})
        self.assertEqual(draw_aware, {**baseline, 'draw_override_applied': False})
        matrix = np.array(original['matrix'])
        self.assertGreater(sum(matrix[parse_score(score)] for score in concentrated['top3']),
                           sum(matrix[parse_score(score)] for score in baseline['top3']))
        self.assertEqual(original['full_win_total']['legacy_net_direction'], 'over')
        self.assertEqual(original['full_win_total']['strict_full_win_direction'], 'under')
        self.assertEqual(original['full_win_total']['selected_direction'], 'over')
        self.assertEqual(original['full_win_total']['direction_objective'], 'legacy_net_balance')
        self.assertTrue(original['full_win_total']['quarter_line_asymmetry_flip'])
        for arm in (baseline, kernel, concentrated, draw_aware):
            self.assertEqual(arm['wdl'], original['wdl'])
            self.assertEqual(arm['line'], 2.75)
            self.assertEqual(arm['total_direction'], 'over')
            self.assertEqual(arm['total_settlements'], original['full_win_total']['settlements'])
        for arm in ('C_TT', 'C_AH', 'C_Elo'):
            self._assert_fallback(arms[arm], baseline, 'FEATURE_UNAVAILABLE')
        self._assert_fallback(arms[candidate_arms.TOP1_RERANK_ARM], baseline, 'NO_ELIGIBLE_SCORE_MARKET_SIGNALS')
        self._assert_fallback(arms[candidate_arms.TOP3_EXPANSION_ARM], baseline, 'NO_ELIGIBLE_SCORE_MARKET_SIGNALS')

    def test_three_feature_matrices_use_c1_and_exact_quarter_settlement(self):
        market = {'team_totals': self.team_total, 'spreads': self.spread}
        output = self._run(market=market, elo=self.elo)
        arms = output['candidate_arms']['arms']
        c1 = np.array(output['model']['matrix'])
        home, away = np.indices(c1.shape)
        # Team total over 1.25 half-loses on one goal. Home -0.75 half-wins
        # on a one-goal home win and fully wins on bigger margins.
        home_total_net = np.where(home == 0, -1.0, np.where(home == 1, -0.5, 1.0))
        home_spread_net = np.where(home <= away, -1.0, np.where(home == away + 1, 0.5, 1.0))

        def market_weight(net, quoted_share):
            c1_share = np.sum(c1 * np.maximum(net, 0.0)) / np.sum(c1 * np.abs(net))
            return np.clip(quoted_share - c1_share, -0.25, 0.25) * net

        expected_log_weights = {
            'C_TT': market_weight(home_total_net, 0.82),
            'C_AH': market_weight(home_spread_net, 0.80),
            'C_Elo': 0.12 * math.tanh((1625.0 - 1480.0) / 400.0) * np.sign(home - away),
        }
        for name, weights in expected_log_weights.items():
            with self.subTest(arm=name):
                arm = arms[name]
                expected = c1 * np.exp(weights)
                expected /= expected.sum()
                picks = score_picks(expected, line=2.75)
                self.assertEqual(arm['status'], 'AVAILABLE')
                self.assertNotEqual(arm['matrix_sha256'], output['matrix_hash'])
                self.assertEqual(arm['matrix_sha256'], digest(arm['matrix']))
                self.assertEqual(arm['direction_matrix_sha256'], arm['matrix_sha256'])
                frozen_matrix = candidate_arms.validate_candidate_feature_matrix(arm)
                np.testing.assert_allclose(frozen_matrix, expected, rtol=0, atol=1e-15)
                self.assertEqual(arm['primary'], picks['primary'])
                self.assertEqual(arm['top3'], top_three_scores(expected))
                self.assertEqual(len(set(arm['top3'])), 3)
                self.assertEqual(arm['top3'][0], arm['primary'])
                self.assertEqual(arm['wdl'], picks['wdl'])
                self.assertEqual(arm['total_direction'], picks['total']['direction'])
                totals = home + away
                over = arm['total_settlements']['over']
                under = arm['total_settlements']['under']
                self.assertAlmostEqual(over['win'], expected[totals >= 4].sum(), places=13)
                self.assertAlmostEqual(over['half_win'], expected[totals == 3].sum(), places=13)
                self.assertAlmostEqual(under['win'], expected[totals <= 2].sum(), places=13)
                self.assertAlmostEqual(under['half_loss'], expected[totals == 3].sum(), places=13)
                self.assertEqual(over['push'], 0.0)
                self.assertEqual(under['push'], 0.0)
        self.assertEqual(self._run(market=market, elo=self.elo)['candidate_arms'], output['candidate_arms'])

    def test_readback_rejects_tampered_feature_cells_and_keeps_neutral_matrix(self):
        neutral = dict(self.elo, away_rating=self.elo['home_rating'])
        output = self._run(elo=neutral)
        arm = output['candidate_arms']['arms']['C_Elo']
        self.assertEqual(arm['status'], 'AVAILABLE')
        self.assertEqual(arm['matrix'], output['matrix'])
        self.assertEqual(arm['matrix_sha256'], output['matrix_hash'])
        self.assertEqual(arm['top3'], output['consensus_top3'])
        candidate_arms.validate_candidate_feature_matrix(arm)

        tampered = deepcopy(arm)
        tampered['matrix'][0][0] += 0.001
        tampered['matrix'][1][0] -= 0.001
        with self.assertRaisesRegex(ValueError, 'CANDIDATE_FEATURE_MATRIX_HASH_MISMATCH'):
            candidate_arms.validate_candidate_feature_matrix(tampered)
        tampered['matrix_sha256'] = tampered['direction_matrix_sha256'] = digest(tampered['matrix'])
        with self.assertRaisesRegex(ValueError, 'CANDIDATE_FEATURE_PICKS_MISMATCH'):
            candidate_arms.validate_candidate_feature_matrix(tampered)

    def test_baseline_keeps_exact_frozen_probabilities_within_float_tolerance(self):
        output = self._run()
        envelope = output['candidate_arms']
        frozen = output['full_win_total']['settlements']['over']
        frozen['win'] += 1e-15
        frozen['loss'] -= 1e-15
        _, baseline = candidate_arms.validate_candidate_baseline(output, self.fixture, envelope)
        self.assertEqual(baseline['total_settlements']['over'], frozen)
        self.assertEqual(baseline['matrix_sha256'], envelope['matrix_hash'])

    def test_null_inputs_bad_feature_values_and_dropout_only_fall_back_where_needed(self):
        team_total = dict(self.team_total, quotes=[{'team': 'away', 'line': 1.25, 'over_share': float('nan')}])
        elo = dict(self.elo, as_of='2026-11-29T13:46:00Z')
        market = {'team_totals': team_total, 'spreads': self.spread}
        output = self._run(market=market, elo=elo)
        arms = output['candidate_arms']['arms']
        baseline = arms[candidate_arms.BASELINE_ARM]
        self._assert_fallback(arms['C_TT'], baseline, 'INVALID_FEATURE_EVIDENCE')
        self._assert_fallback(arms['C_Elo'], baseline, 'INVALID_OR_UNSUPPORTED_FEATURE')
        self.assertEqual(arms['C_AH']['status'], 'AVAILABLE')
        self.assertEqual(arms['B_c2b_primary']['status'], 'AVAILABLE')
        self.assertEqual(arms['D_top3_concentrated']['status'], 'AVAILABLE')
        self.assertEqual(arms['E_draw_aware_wdl']['status'], 'AVAILABLE')
        with (patch.object(candidate_arms, 'market_features', side_effect=RuntimeError),
              patch.object(candidate_arms, 'prematch_elo', return_value=self.elo)):
            retry_arms = candidate_arms.build_candidate_arms(output, self.fixture)['arms']
        self._assert_fallback(retry_arms['C_TT'], baseline, 'MARKET_FEATURE_READ_FAILED')
        self._assert_fallback(retry_arms['C_AH'], baseline, 'MARKET_FEATURE_READ_FAILED')
        self.assertEqual(retry_arms['C_Elo']['status'], 'AVAILABLE')

    def test_elo_requires_a_strictly_earlier_explicit_as_of(self):
        output = self._run()
        baseline = output['candidate_arms']['arms'][candidate_arms.BASELINE_ARM]
        for as_of in (None, self.fixture['cutoff_at'], '2026-11-29T13:00:00'):
            with (self.subTest(as_of=as_of),
                  patch.object(candidate_arms, 'prematch_elo', return_value=dict(self.elo, as_of=as_of))):
                arm = candidate_arms.build_candidate_arms(output, self.fixture)['arms']['C_Elo']
                self._assert_fallback(arm, baseline, 'INVALID_OR_UNSUPPORTED_FEATURE')

    def test_tied_c1_backups_are_stable_and_whole_line_preserves_pushes(self):
        fixture = _fixture(line=2.0)
        output = self._run(fixture=fixture)
        matrix = np.zeros((21, 21))
        matrix[0, 0] = 0.4
        matrix[0, 2] = matrix[1, 1] = matrix[2, 0] = 0.2
        raw_matrix = matrix.tolist()
        checksum = digest(raw_matrix)
        picks = score_picks(matrix, line=2.0)
        total = dict(output['full_win_total'], strict_full_win_direction=picks['total']['direction'],
                     legacy_net_direction=picks['total']['direction'],
                     selected_direction=picks['total']['direction'],
                     settlements=picks['total']['settlements'])
        values = {key: picks[key] for key in ('primary', 'primary_probability', 'wdl', 'wdl_probabilities')}
        values.update(matrix=raw_matrix, matrix_hash=checksum, consensus_matrix_sha256=checksum,
                      full_win_total=total, top3=['0-0', '2-0', '1-1'], decoupled_top3=['0-0', '2-0', '1-1'])
        output.update(values)
        output['model'].update(values)
        with patch.object(candidate_arms, 'prematch_elo', return_value=self.elo):
            envelope = candidate_arms.build_candidate_arms(output, fixture)
        concentrated = envelope['arms']['D_top3_concentrated']
        self.assertEqual(concentrated['top3'], ['0-0', '0-2', '1-1'])
        self.assertEqual(concentrated['total_direction'], 'under')
        for side in ('under', 'over'):
            self.assertAlmostEqual(concentrated['total_settlements'][side]['push'], 0.6)
            self.assertGreater(envelope['arms']['C_Elo']['total_settlements'][side]['push'], 0.0)

    def test_full_input_binds_candidate_evidence_with_legacy_core_unchanged(self):
        fixture = dict(self.fixture, candidate_market_captures=[{'sketch': 'market'}], elo_history=[])
        output = self._run(fixture=fixture)
        envelope = output['candidate_arms']
        self.assertEqual(envelope['status'], 'AVAILABLE')
        self.assertEqual(envelope['input_sha256'], digest(fixture))
        self.assertEqual(output['model']['input'], self.fixture)
        self.assertEqual(output['input'], self.fixture)
        _, readback_baseline = candidate_arms.validate_candidate_baseline(output, fixture, envelope)
        self.assertEqual(readback_baseline, envelope['arms'][candidate_arms.BASELINE_ARM])

        edited = dict(fixture, elo_history=[{'sketch': 'edited'}])
        stale = candidate_arms.build_candidate_arms(output, edited)
        self.assertEqual(stale['reason'], 'FIXTURE_INPUT_HASH_MISMATCH')
        with self.assertRaisesRegex(ValueError, 'FIXTURE_INPUT_HASH_MISMATCH'):
            candidate_arms.validate_candidate_baseline(output, edited, envelope)

    def test_draw_aware_wdl_boundaries_and_read_only_isolation(self):
        cases = (
            ('exact_boundary_home', 0.43, 0.26, 0.31, 'home', 'draw', True),
            ('exact_boundary_away', 0.31, 0.26, 0.43, 'away', 'draw', True),
            ('gap_above_threshold_home', 0.43005, 0.26, 0.30995, 'home', 'home', False),
            ('gap_above_threshold_away', 0.30995, 0.26, 0.43005, 'away', 'away', False),
            ('draw_below_threshold_home', 0.3801, 0.2599, 0.36, 'home', 'home', False),
            ('draw_below_threshold_away', 0.36, 0.2599, 0.3801, 'away', 'away', False),
        )
        base_fixture = _fixture(line=2.5)
        base_output = self._run(fixture=base_fixture)
        for label, p_home, p_draw, p_away, base_wdl, expected_wdl, expected_applied in cases:
            with self.subTest(case=label):
                output = deepcopy(base_output)
                matrix = np.zeros((21, 21))
                matrix[1, 0] = p_home
                matrix[1, 1] = p_draw
                matrix[0, 1] = p_away
                raw_matrix = matrix.tolist()
                checksum = digest(raw_matrix)
                picks = score_picks(matrix, line=2.5)
                self.assertEqual(picks['wdl'], base_wdl)
                top3 = top_three_scores(matrix)
                total = dict(output['full_win_total'], strict_full_win_direction=picks['total']['direction'],
                             legacy_net_direction=picks['total']['direction'],
                             selected_direction=picks['total']['direction'],
                             settlements=picks['total']['settlements'])
                values = {key: picks[key] for key in ('primary', 'primary_probability', 'wdl', 'wdl_probabilities')}
                values.update(matrix=raw_matrix, matrix_hash=checksum, consensus_matrix_sha256=checksum,
                              full_win_total=total, top3=top3, decoupled_top3=top3)
                output.update(values)
                output['model'].update(values)
                before_output = deepcopy(output)
                envelope = candidate_arms.build_candidate_arms(output, base_fixture)
                self.assertEqual(output, before_output)
                baseline = envelope['arms'][candidate_arms.BASELINE_ARM]
                arm = envelope['arms']['E_draw_aware_wdl']
                self.assertEqual(arm['status'], 'AVAILABLE')
                self.assertEqual(arm['wdl'], expected_wdl)
                self.assertIs(arm['draw_override_applied'], expected_applied)
                self.assertEqual(baseline['wdl'], base_wdl)
                self.assertEqual(output['wdl'], base_wdl)
                self.assertEqual(output['model']['wdl'], base_wdl)
                for field in ('primary', 'top3', 'line', 'total_direction', 'total_settlements',
                              'wdl_probabilities', 'matrix_sha256', 'direction_matrix_sha256', 'matrix_basis'):
                    self.assertEqual(arm[field], baseline[field], field)

        balanced = _fixture(
            line=2.5, primary_h2h={'home': 2.55, 'draw': 3.30, 'away': 2.85},
            over_odds=1.95, under_odds=1.91, extra_books=[],
        )
        direct = predict(balanced)
        run_output = self._run(fixture=balanced)
        self.assertEqual({k: v for k, v in run_output['model'].items() if k != 'generated_at'},
                         {k: v for k, v in direct.items() if k != 'generated_at'})
        draw_arm = run_output['candidate_arms']['arms']['E_draw_aware_wdl']
        self.assertEqual(run_output['wdl'], 'home')
        self.assertEqual(draw_arm['wdl'], 'draw')
        self.assertIs(draw_arm['draw_override_applied'], True)
        self.assertEqual(draw_arm['primary'], run_output['primary'])
        self.assertEqual(draw_arm['top3'], run_output['top3'])
        self.assertEqual(draw_arm['wdl_probabilities'], run_output['wdl_probabilities'])

    def test_abstaining_model_and_corrupted_bindings_never_gain_shadow_picks(self):
        fixture = dict(self.fixture, total_quote=None)
        abstained = self._run(fixture=fixture)['candidate_arms']
        self.assertEqual(abstained['status'], 'UNAVAILABLE')
        self.assertEqual(abstained['reason'], 'MODEL_ABSTAIN')
        self.assertIn('E_draw_aware_wdl', abstained['arms'])
        self.assertNotIn('draw_override_applied', abstained['arms']['E_draw_aware_wdl'])
        self.assertEqual(abstained['arms'][candidate_arms.TOP1_RERANK_ARM]['status'], 'UNAVAILABLE')
        self.assertNotIn('rerank_applied', abstained['arms'][candidate_arms.TOP1_RERANK_ARM])
        self.assertEqual(abstained['arms'][candidate_arms.TOP3_EXPANSION_ARM]['status'], 'UNAVAILABLE')
        self.assertNotIn('changed_alternates', abstained['arms'][candidate_arms.TOP3_EXPANSION_ARM])
        for arm in abstained['arms'].values():
            self.assertEqual(arm['status'], 'UNAVAILABLE')
            self.assertIsNone(arm['primary'])
            self.assertIsNone(arm['top3'])
            self.assertIsNone(arm['wdl'])
            self.assertIsNone(arm['total_direction'])
            self.assertIsNone(arm['matrix_sha256'])

        output = self._run()
        corrupt_kernel = dict(output, kernel_matrix_sha256='1' * 64)
        stable = candidate_arms.build_candidate_arms(corrupt_kernel, self.fixture)
        self.assertEqual(stable['arms']['B_c2b_primary']['status'], 'UNAVAILABLE')
        self.assertEqual(stable['arms'][candidate_arms.BASELINE_ARM]['status'], 'AVAILABLE')
        corrupt_matrix = dict(output, matrix_hash='2' * 64)
        invalid = candidate_arms.build_candidate_arms(corrupt_matrix, self.fixture)
        self.assertEqual(invalid['reason'], 'C1_MATRIX_HASH_MISMATCH')
        self.assertEqual({arm['status'] for arm in invalid['arms'].values()}, {'UNAVAILABLE'})

    def test_legacy_and_new_quarter_line_flip_objectives_validate_without_regression(self):
        market = {'team_totals': self.team_total, 'spreads': self.spread}
        output = self._run(market=market, elo=self.elo)
        self.assertTrue(output['full_win_total']['quarter_line_asymmetry_flip'])
        self.assertEqual(output['full_win_total']['selected_direction'], 'over')
        self.assertEqual(output['full_win_total']['direction_objective'], 'legacy_net_balance')
        self.assertEqual(output['full_win_total']['strict_full_win_direction'], 'under')
        self.assertEqual(output['candidate_arms']['arms'][candidate_arms.BASELINE_ARM]['total_direction'], 'over')
        _, new_baseline = candidate_arms.validate_candidate_baseline(output, self.fixture, output['candidate_arms'])
        self.assertEqual(new_baseline['total_direction'], 'over')
        candidate_arms.validate_candidate_feature_matrix(
            output['candidate_arms']['arms']['C_AH'], total_objective='legacy_net_balance',
        )

        # Legacy pre-rollback archive payload: omits selected_direction & direction_objective.
        legacy_output = deepcopy(output)
        for holder in (legacy_output, legacy_output['model']):
            holder['full_win_total'].pop('selected_direction', None)
            holder['full_win_total'].pop('direction_objective', None)
        self.assertEqual(candidate_arms.frozen_total_objective(legacy_output['full_win_total']), 'strict_full_win')
        with (patch.object(candidate_arms, 'market_features', return_value=market),
              patch.object(candidate_arms, 'prematch_elo', return_value=self.elo)):
            legacy_envelope = candidate_arms.build_candidate_arms(legacy_output, self.fixture)
        self.assertEqual(legacy_envelope['status'], 'AVAILABLE')
        self.assertEqual(legacy_envelope['arms'][candidate_arms.BASELINE_ARM]['total_direction'], 'under')
        _, legacy_baseline = candidate_arms.validate_candidate_baseline(legacy_output, self.fixture, legacy_envelope)
        self.assertEqual(legacy_baseline['total_direction'], 'under')
        for name in ('C_TT', 'C_AH', 'C_Elo'):
            legacy_arm = legacy_envelope['arms'][name]
            self.assertEqual(legacy_arm['status'], 'AVAILABLE')
            candidate_arms.validate_candidate_feature_matrix(legacy_arm, total_objective='strict_full_win')

        # Invalid direction_objective or mismatched selected_direction must fail closed.
        for bad_objective in ('invalid', None, 123):
            with self.subTest(bad_objective=bad_objective):
                bad_output = deepcopy(output)
                bad_output['full_win_total']['direction_objective'] = bad_objective
                bad_output['model']['full_win_total']['direction_objective'] = bad_objective
                with self.assertRaisesRegex(ValueError, 'INVALID_TOTAL_DIRECTION_OBJECTIVE'):
                    candidate_arms.validate_candidate_baseline(bad_output, self.fixture, output['candidate_arms'])

        mismatched = deepcopy(output)
        mismatched['full_win_total']['direction_objective'] = 'strict_full_win'
        mismatched['model']['full_win_total']['direction_objective'] = 'strict_full_win'
        with self.assertRaisesRegex(ValueError, 'C1_DIRECTION_MATRIX_MISMATCH'):
            candidate_arms.validate_candidate_baseline(mismatched, self.fixture, output['candidate_arms'])

    def test_dirty_or_missing_source_is_retained_as_unpairable(self):
        for source, reason in (
            (dict(self.source, worktree_dirty=True), 'SOURCE_WORKTREE_DIRTY'),
            ({'commit': None, 'worktree_dirty': None, 'status': 'GIT_UNAVAILABLE'}, 'SOURCE_COMMIT_UNAVAILABLE'),
            (dict(self.source, status='UNKNOWN'), 'SOURCE_IDENTITY_UNVERIFIED'),
        ):
            with self.subTest(source=source):
                self.source = source
                envelope = self._run()['candidate_arms']
                self.assertEqual(envelope['status'], 'AVAILABLE')
                self.assertFalse(envelope['forward_pairable'])
                self.assertEqual(envelope['forward_pairability_reason'], reason)
                self.assertEqual(envelope['source_worktree_dirty'], source['worktree_dirty'])


if __name__ == '__main__':
    unittest.main()
