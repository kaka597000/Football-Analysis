"""Structural, settlement, time-isolation and reserve-selection tests for C2b+."""

import json
import unittest

import numpy as np
from scipy.stats import poisson

from runtime.research_program import kpi_score_kernel_v2 as kernel


def fixture(home=1.65, away=1.20, line=2.5):
    joint = poisson.pmf(kernel.HOME, home) * poisson.pmf(kernel.AWAY, away)
    joint /= joint.sum()
    return {'wdl_probs': [sum(joint[kernel.WIN]), sum(joint[kernel.DRAW]), sum(joint[kernel.MARGIN < 0])],
            'total_probs': np.bincount(kernel.TOTAL, joint).tolist(), 'expected_home_goals': home,
            'expected_away_goals': away, 'line': line}, joint


def target_probabilities(matrix):
    h, a = np.indices(matrix.shape)
    by_total = np.bincount((h + a).ravel(), weights=matrix.ravel())
    return np.array([matrix[h > a].sum(), np.trace(matrix), matrix[h < a].sum()]), by_total


def price_share(mass, handicap):
    legs = [handicap] if float(2 * handicap).is_integer() else [handicap - .25, handicap + .25]
    # Independent stake settlement on each leg, including pushes.
    wins = sum(np.dot(mass, kernel.MARGIN > -leg) for leg in legs)
    losses = sum(np.dot(mass, kernel.MARGIN < -leg) for leg in legs)
    return wins / (wins + losses)


class JointScoreKernelTests(unittest.TestCase):
    def test_discrete_marginals_normalization_and_display(self):
        m, _ = fixture()
        m['total_probs'][6] += .14
        wdl = [.55, .26, .19]
        m['wdl_probs'] = wdl
        pred = kernel.forecast(m, {'cohort': 'eng.1'}, kernel.neutral_kernel())
        matrix = pred['score_matrix']
        actual_wdl, totals = target_probabilities(matrix)
        self.assertEqual((21, 21), matrix.shape)
        self.assertAlmostEqual(1., matrix.sum(), places=12)
        self.assertGreaterEqual(matrix.min(), 0.)
        np.testing.assert_allclose(actual_wdl, wdl, rtol=0, atol=5e-11)
        np.testing.assert_allclose(totals[:21], np.array(m['total_probs']) / sum(m['total_probs']), atol=5e-12)
        self.assertEqual(0., totals[21:].sum())
        self.assertEqual('home', pred['wdl'])
        self.assertEqual(pred['primary'], pred['top3'][0])
        self.assertEqual(3, len(set(pred['top3'])))
        self.assertEqual(pred['top3'], [f'{i // 21}-{i % 21}' for i in np.argsort(-matrix.ravel(), kind='stable')[:3]])

    def test_power_fair_handicap_identifies_goal_margin_within_same_wdl_total(self):
        m, base = fixture()
        shifted = base.copy()
        # 3-0 and 2-1 have identical result sign and total, different AH settlement.
        shifted[(kernel.HOME == 3) & (kernel.AWAY == 0)] += .022
        shifted[(kernel.HOME == 2) & (kernel.AWAY == 1)] -= .022
        for line in (-.75, -1., -1.25, -1.5, -1.75):
            with self.subTest(line=line):
                q = price_share(shifted, line)
                pred = kernel.forecast(dict(m, ah_line=line, ah_probs=[q, 1 - q]), {}, kernel.neutral_kernel())
                posterior = pred['score_matrix'][kernel.HOME, kernel.AWAY]
                self.assertEqual('hard', pred['projection']['ah_mode'])
                self.assertAlmostEqual(q, price_share(posterior, line), places=9)
                self.assertGreater(posterior[(kernel.HOME == 3) & (kernel.AWAY == 0)].item(),
                                   base[(kernel.HOME == 3) & (kernel.AWAY == 0)].item())
                wdl, totals = target_probabilities(pred['score_matrix'])
                np.testing.assert_allclose(wdl, m['wdl_probs'], atol=1e-10)
                np.testing.assert_allclose(totals[:21], m['total_probs'], atol=1e-12)

    def test_single_book_redundant_missing_and_inconsistent_handicaps(self):
        m, _ = fixture()
        neutral = kernel.neutral_kernel()
        plain = kernel.forecast(m, {}, neutral)
        self.assertEqual('not_supplied', plain['projection']['ah_mode'])
        for line in (-.5, -.25, 0., .25, .5):
            out = kernel.forecast(dict(m, ah_line=line, ah_probs=[.98, .02]), {}, neutral)
            self.assertEqual('redundant_with_wdl', out['projection']['ah_mode'])
            np.testing.assert_array_equal(plain['score_matrix'], out['score_matrix'])
        skew = kernel.forecast(dict(m, ah_line=-3.25, ah_probs=[.9999, .0001]), {}, neutral)
        self.assertEqual('soft', skew['projection']['ah_mode'])
        wdl, totals = target_probabilities(skew['score_matrix'])
        np.testing.assert_allclose(wdl, m['wdl_probs'], atol=1e-10)
        np.testing.assert_allclose(totals[:21], m['total_probs'], atol=1e-12)

    def test_formally_incompatible_total_draw_targets_disclose_reconciliation(self):
        m, _ = fixture()
        m.update(wdl_probs=[.2, .79, .01], total_probs=[.10, .85, .05] + [0.] * 18)
        out = kernel.forecast(m, {}, kernel.neutral_kernel())
        wdl, totals = target_probabilities(out['score_matrix'])
        self.assertAlmostEqual(.15, wdl[1])
        self.assertAlmostEqual(.64, out['projection']['wdl_feasibility_displacement'])
        np.testing.assert_allclose(totals[:21], m['total_probs'], atol=1e-12)
        for requested in ([0., 1., 0.], [1., 0., 0.], [0., 0., 1.]):
            certain = kernel.forecast(dict(m, wdl_probs=requested, total_probs=[1.] + [0.] * 20),
                                      {}, kernel.neutral_kernel())
            self.assertEqual(1., certain['score_matrix'][0, 0])

    def test_quarter_direction_optimizes_full_win_not_net_return(self):
        m, _ = fixture()
        m.update(total_probs=[0., .37, .53, .10] + [0.] * 17, wdl_probs=[.4, .2, .4])
        # At 1.75, two is half an over win. Only the .10 mass of three fully wins over.
        result = kernel.forecast(dict(m, line=1.75), {}, kernel.neutral_kernel())
        self.assertEqual('under', result['strict_full_win_direction'])
        self.assertAlmostEqual(.10, result['full_win_over'])
        self.assertAlmostEqual(.37, result['full_win_under'])
        for line in (0., 1., 2.25, 4.5, 19.75):
            o = kernel.forecast(dict(m, line=line), {}, kernel.neutral_kernel())
            self.assertEqual(line, o['line'])
            self.assertEqual(o['total_direction'], o['strict_full_win_direction'])

    def test_no_history_and_unknown_future_fields_are_bitwise_inert(self):
        m, _ = fixture()
        model = kernel.neutral_kernel()
        model['coefficients'] = np.linspace(-.25, .25, len(kernel.TERMS)).tolist()
        raw = dict(cohort='eng.1', has_history=0, xg_luck_diff=.2, attack_volatility=.3, game_date='2023-02-10')
        altered = dict(raw, xg_luck_diff=1e5, attack_volatility=-1e5, home_goals=999, after_kickoff_xg=300.)
        first = kernel.forecast(m, raw, model)
        second = kernel.forecast(dict(m, away_goals=500), altered, model)
        np.testing.assert_array_equal(first['score_matrix'], second['score_matrix'])
        real = dict(raw, has_history=1, history_through='2023-02-09')
        self.assertGreater(abs(kernel.forecast(m, real, model)['score_matrix'] - first['score_matrix']).max(), 1e-8)
        with self.assertRaisesRegex(ValueError, 'strictly before'):
            kernel.forecast(m, dict(real, history_through='2023-02-10'), model)

    def test_implicit_projected_likelihood_gradient_with_split_line(self):
        m, p = fixture()
        q = price_share(p, -1.25) + .009
        m.update(ah_line=-1.25, ah_probs=[q, 1 - q])
        parts = list(kernel._fit_parts([m] * 3, [dict(cohort='eng.1', has_history=1, attack_volatility=.8)] * 3,
                                       [(1, 0), (2, 1), (0, 2)]))
        theta = np.linspace(-.06, .09, len(kernel.TERMS))
        _, analytic = kernel._loss_gradient(parts[0], theta)
        for index in (0, 4, 6, 7, 9):
            offset = np.zeros(len(kernel.TERMS))
            offset[index] = 1e-5
            positive = kernel._loss_gradient(parts[0], theta + offset)[0]
            negative = kernel._loss_gradient(parts[0], theta - offset)[0]
            self.assertAlmostEqual(analytic[index], (positive - negative) / 2e-5, delta=2e-6)

    def test_fit_and_json_round_trip_are_deterministic(self):
        m, _ = fixture()
        y = [(0, 0), (1, 1), (2, 1), (3, 0), (0, 2)] * 4
        c = [{'cohort': 'fra.1'}] * len(y)
        model = kernel.fit_kernel([m] * len(y), c, y)
        self.assertEqual(model, kernel.fit_kernel([m] * len(y), c, y))
        self.assertEqual(len(y), model['fit_matches'])
        self.assertTrue(any(abs(x) > 1e-5 for x in model['coefficients']))
        restored = json.loads(json.dumps(model, allow_nan=False))
        np.testing.assert_array_equal(kernel.forecast(m, c[0], model)['score_matrix'],
                                      kernel.forecast(m, c[0], restored)['score_matrix'])
        with self.assertRaisesRegex(ValueError, 'coefficients'):
            kernel.forecast(m, {}, dict(model, coefficients=[np.nan] * len(kernel.TERMS)))

    def test_dated_fit_selection_and_identifier_fences(self):
        m, _ = fixture()
        earlier = dict(cohort='eng.1', game_date='2024-01-10', match_id='first')
        later = dict(cohort='eng.1', game_date='2024-11-10', match_id='later')
        art = kernel.fit_kernel([dict(m, match_id='first')], [earlier], [(1, 0)])
        with self.assertRaisesRegex(ValueError, 'fitting requires'):
            kernel.fit_kernel([m], [later], [(1, 0)])
        with self.assertRaisesRegex(ValueError, 'selection requires'):
            kernel.select_strategy([m], [earlier], [(1, 0)], art)
        with self.assertRaisesRegex(ValueError, 'follow the kernel fit'):
            kernel.forecast(m, earlier, art)
        with self.assertRaisesRegex(ValueError, 'identities differ'):
            kernel.forecast(dict(m, match_id='wrong'), later, art)
        locked = kernel.select_strategy([m], [later], [(1, 0)], art)
        self.assertEqual(earlier['game_date'], locked['fit_through'])
        self.assertEqual(later['game_date'], locked['selection']['through'])

    def test_select_demands_strict_net_gain_and_fixed_primary(self):
        mu, share = 3.4708174654962503, .5703340177859266
        m, _ = fixture(mu * share, mu * (1 - share))
        m['wdl_probs'] = [.486134808370748, .194738391582866, .319126800046387]
        model = kernel.neutral_kernel()
        scores = [(3, 1)] * 5 + [(1, 1)] * 3
        selected = kernel.select_strategy([m] * 8, [{}] * 8, scores, model)
        self.assertEqual('C', selected['strategy']['name'])
        results = selected['selection']['strategies']
        self.assertEqual({0}, {s['top1_hits'] for s in results})
        self.assertEqual(3, results[0]['top3_hits'])
        self.assertEqual(8, max(s['top3_hits'] for s in results))
        for s in results:
            self.assertEqual(s['net_against_map'], s['top3_hits'] - results[0]['top3_hits'])
        self.assertEqual('A', kernel.select_strategy([m], [{}], [(10, 15)], model)['strategy']['name'])
        self.assertEqual(kernel.forecast(m, {}, model)['primary'], kernel.forecast(m, {}, selected)['primary'])

    def test_batch_alignment_and_out_of_support_training_denominator(self):
        m, _ = fixture()
        locked = kernel.fit_kernel([m, m], [{}, {}], [(1, 0), (22, 1)])
        self.assertEqual(2, locked['fit_matches'])
        self.assertEqual(1, locked['fit_zero_support_targets'])
        self.assertEqual([], kernel.forecast_many([], [], locked))
        with self.assertRaises(ValueError):
            kernel.forecast_many([m], [], locked)
        with self.assertRaises(ValueError):
            kernel.forecast(dict(m, wdl_probs=[np.inf, 0., 0.]), {}, locked)


if __name__ == '__main__':
    unittest.main()
