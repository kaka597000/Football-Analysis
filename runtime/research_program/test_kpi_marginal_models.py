"""研发期边际校准的对抗、时间隔离与数值契约。"""

from copy import deepcopy
from datetime import date, timedelta
import json
from pathlib import Path
import sys
import unittest

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from research_program import kpi_marginal_models as mod
from research_program.three_arm_model import score_picks


def fixture(key, day, line=2.5, goals=(2, 0)):
    return {'match_id': str(key), 'game_date': day.isoformat(), 'cohort': 'eng.1', 'line': line,
            'bookmaker': 'Pinnacle', 'wdl_prices': {'home': 1.78, 'draw': 3.65, 'away': 4.8},
            'total_prices': {'over': 1.84, 'under': 2.07}, 'home_goals': goals[0], 'away_goals': goals[1]}


def block(start, n):
    rows, contexts = [], []
    for i in range(n):
        signal = [-1., 0., 1.][i % 3]
        goals = [(0, 2), (1, 1), (3, 1)][i % 3]
        row = fixture(i, start + timedelta(days=i // 2), goals=goals)
        rows.append(row)
        contexts.append({'match_id': row['match_id'], 'game_date': row['game_date'],
                         'has_history': True, 'has_ah': True, 'ah_line': -.5 + .25 * signal,
                         'ah_probs': {'home': .52, 'away': .48},
                         'wdl_steam': .03 * signal, 'total_steam': .02 * signal,
                         'attack_diff': signal, 'xg_luck_diff': signal / 2.,
                         'shot_efficiency_diff': signal / 10., 'attack_volatility': .2})
    return rows, contexts


class MarginalAdjustmentTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.train, cls.ctx = block(date(2023, 9, 1), 48)
        cls.select, cls.sctx = block(date(2024, 9, 2), 30)
        cls.art = mod.fit_marginals(cls.train, cls.ctx)

    def test_single_book_has_ordered_normalized_margins(self):
        record = mod.forecast_marginal(self.select[0], self.sctx[0], self.art)
        self.assertEqual(record['ah_probs'], [.52, .48])
        self.assertEqual(len(record['total_probs']), 21)
        self.assertAlmostEqual(sum(record['wdl_probs']), 1.)
        self.assertAlmostEqual(sum(record['total_probs']), 1.)
        self.assertAlmostEqual(np.dot(record['total_probs'], np.arange(21)),
                               record['expected_home_goals'] + record['expected_away_goals'])

    def test_quarter_lines_market_alignment_and_strict_settlement(self):
        for line in (.25, 1., 2.25, 2.5, 2.75, 3.25, 4.5, 8.5, 19.75):
            with self.subTest(line=line):
                row = dict(self.select[0], line=line)
                value = mod.forecast_marginal(row, {}, self.art)
                self.assertEqual(value['total_quote_status'], 'aligned')
                p = np.array(value['total_probs'])
                low = np.floor(2 * line) / 2
                high = np.ceil(2 * line) / 2
                s = (np.sign(np.arange(21) - low) + np.sign(np.arange(21) - high)) / 2
                share = np.dot(p, np.maximum(s, 0)) / np.dot(p, np.abs(s))
                self.assertAlmostEqual(share, value['calibrated_over_stake_share'], places=10)
                matrix = np.zeros((21, 21))
                matrix[0] = p
                self.assertEqual(value['total_direction'], score_picks(matrix, line=line)['total']['direction'])

    def test_high_mean_and_unsupported_lines_have_exact_poisson_distribution(self):
        art = deepcopy(self.art)
        art['choices']['shape'] = 'conditional_broad'
        art['shape_anchors']['conditional_broad'] = 1.25
        for row in [dict(self.select[0], line=3.5), dict(self.select[0], line=2.25),
                    dict(self.select[0], total_prices={'over': 1.2, 'under': 5.7})]:
            conditional = mod.forecast_marginal(row, self.sctx[0], art)
            poisson = deepcopy(art)
            poisson['choices']['shape'] = 'poisson'
            benchmark = mod.forecast_marginal(row, self.sctx[0], poisson)
            self.assertEqual(conditional['total_probs'], benchmark['total_probs'])
            self.assertEqual(conditional['conditional_nu'], 1.)

    def test_history_gate_is_bit_identical_on_malicious_values(self):
        first = dict(self.sctx[0], has_history=False)
        poisoned = dict(first, attack_diff=999., attack_volatility=-999., xg_luck_diff=1e30, shot_efficiency_diff=999.)
        self.assertEqual(mod.forecast_marginal(self.select[0], first, self.art),
                         mod.forecast_marginal(self.select[0], poisoned, self.art))
        only_history = deepcopy(self.art)
        only_history['choices'].update(wdl={'group': 'history', 'weight': 1.},
                                       ou={'group': 'history', 'weight': 1.}, shape='poisson')
        self.assertEqual(mod.forecast_marginal(self.select[0], first, only_history),
                         mod.forecast_marginal(self.select[0], first, mod.neutral_marginals()))

    def test_unseen_line_suppresses_fitted_over_residual(self):
        row = dict(self.select[0], line=3.25)
        value = mod.forecast_marginal(row, self.sctx[0], self.art)
        pure = mod.forecast_marginal(row, self.sctx[0], mod.neutral_marginals())
        self.assertEqual(value['total_probs'], pure['total_probs'])

    def test_declared_missing_measurements_cannot_override_masks(self):
        fields = ('ah_line', 'ah_probs', 'wdl_steam', 'total_steam', 'xg_luck_diff', 'attack_diff',
                  'shot_efficiency_diff', 'attack_volatility', 'ah_line_move', 'ah_steam')
        masked = dict(self.sctx[0], masks={key: False for key in fields})
        absent = {**self.sctx[0], **{key: None for key in fields}}
        self.assertEqual(mod.forecast_marginal(self.select[0], masked, self.art),
                         mod.forecast_marginal(self.select[0], absent, self.art))

    def test_primary_book_extreme_prices_and_incompatible_draw_are_disclosed(self):
        row = dict(self.select[0], wdl_prices={'home': 99999., 'draw': 1.001, 'away': 9999.},
                   total_prices={'over': 1.01, 'under': 150.})
        value = mod.forecast_marginal(row, {}, mod.neutral_marginals())
        self.assertTrue(value['draw_feasibility_adjusted'])
        self.assertTrue(np.isfinite(value['total_probs']).all())
        self.assertLessEqual(value['wdl_probs'][1], sum(value['total_probs'][::2]))
        for no_two_sides in (0., 20., 35.):
            value = mod.forecast_marginal(dict(row, line=no_two_sides), {}, mod.neutral_marginals())
            self.assertEqual(value['total_quote_status'], 'no_two_sided_stake_on_supported_totals')
            self.assertTrue(np.isfinite(value['expected_home_goals']))

    def test_ah_missing_and_invalid_pair_never_fabricate_a_constraint(self):
        for c in [dict(has_ah=False, ah_line=-1., ah_probs=[.1, .9]),
                  dict(has_ah=True, ah_line=-1.1, ah_probs=[.1, .9]),
                  dict(has_ah=True, ah_line=-1., ah_probs=[.2, .9])]:
            self.assertIsNone(mod.forecast_marginal(self.select[0], c, self.art)['ah_probs'])

    def test_no_result_field_changes_any_prediction(self):
        rows = deepcopy(self.select)
        altered = [dict(r, home_goals=81, away_goals=62, last_result=999,
                        xg_understat={'home': 88., 'away': 99.}) for r in rows]
        self.assertEqual(mod.forecast_marginals(rows, self.sctx, self.art),
                         mod.forecast_marginals(altered, self.sctx, self.art))
        for r in altered:
            r.pop('home_goals')
            r.pop('away_goals')
        self.assertEqual(mod.forecast_marginals(rows, self.sctx, self.art),
                         mod.forecast_marginals(altered, self.sctx, self.art))

    def test_date_partition_identity_and_late_measurements(self):
        with self.assertRaises(ValueError):
            mod.fit_marginals(self.select, self.sctx)
        with self.assertRaises(ValueError):
            mod.select_marginals(self.art, self.train, self.ctx)
        with self.assertRaises(ValueError):
            mod.forecast_marginal(self.train[-1], self.ctx[-1], self.art)
        with self.assertRaises(ValueError):
            mod.forecast_marginal(self.select[0], self.sctx[-1], self.art)
        with self.assertRaises(ValueError):
            mod.forecast_marginal(self.select[0], dict(self.sctx[0], history_through=self.select[0]['game_date']), self.art)
        with self.assertRaises(ValueError):
            mod.forecast_marginal(dict(self.select[0], quoted_at='2024-09-02T16:01:00+02:00',
                                       cutoff_at='2024-09-02T14:00:00+00:00'), self.sctx[0], self.art)
        with self.assertRaises(ValueError):
            mod.forecast_marginal(dict(self.select[0], books_total={'Pinnacle': {'over': 1.77, 'under': 2.10}}),
                                  self.sctx[0], self.art)

    def test_json_order_and_select_gates(self):
        art2 = mod.fit_marginals(self.train[::-1], self.ctx[::-1])
        self.assertEqual(json.dumps(self.art, sort_keys=True), json.dumps(art2, sort_keys=True))
        locked, audit = mod.select_marginals(self.art, self.select, self.sctx)
        self.assertEqual(locked, json.loads(json.dumps(locked, allow_nan=False)))
        for head in ('wdl', 'ou'):
            self.assertTrue(mod._eligible(audit['selected'], audit['baseline'], head))
        self.assertIn(locked['choices']['shape'], ['poisson', *mod.BANDS])
        self.assertEqual(self.art['choice_origin'], 'fixed_development_recipe')
        self.assertEqual(len(audit['ou_ablations']), 12)

    def test_seasonal_cross_fit_eliminates_current_and_future_season_labels(self):
        a, ac = block(date(2020, 9, 1), 18)
        b, bc = block(date(2021, 8, 1), 18)
        b = [dict(row, match_id='next-' + row['match_id']) for row in b]
        bc = [dict(context, match_id=row['match_id']) for row, context in zip(b, bc)]
        before = mod.rolling_fit_forecasts(a + b, ac + bc)
        perturb = [dict(row, home_goals=6, away_goals=0) for row in b]
        self.assertEqual(before, mod.rolling_fit_forecasts(a + perturb, ac + bc))
        self.assertEqual(before[:len(a)], mod.forecast_marginals(a, ac, mod.neutral_marginals()))


if __name__ == '__main__':
    unittest.main()
