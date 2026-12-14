"""Unit tests for standalone WCPP-SHARP-KERNEL-1, open scope, and quality tiering."""
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

import numpy as np

from prediction_service import run as run_prediction
from sharp_consensus_kernel import (
    DEFAULT_TOTAL_OBJECTIVE,
    VERSION,
    assess_market_quality,
    pool_book_probabilities,
    power_devig,
    predict,
    probabilities,
    resolve_total_direction,
    score_picks,
    sharp_consensus_matrices,
)


def _fixture(
    *,
    cohort='eng.1',
    competition=None,
    score_basis='regulation_90',
    line=2.75,
    primary_book='Bet365',
    primary_h2h=None,
    over_odds=1.95,
    under_odds=1.91,
    extra_books=None,
):
    sha = hashlib.sha256(b'verified-prematch-market-capture').hexdigest()
    primary_h2h = primary_h2h or {'home': 1.62, 'draw': 4.00, 'away': 5.25}
    snapshots = [
        {
            'match_id': 'espn:900001',
            'provider_match_id': 'evt-900001',
            'bookmaker': primary_book,
            'market': '1x2',
            'period': 'regulation_90',
            'line': None,
            'decimal_odds': primary_h2h,
            'quoted_at': '2026-11-29T13:20:00Z',
            'query_time': '2026-11-29T13:30:00Z',
            'source_url': 'https://api.the-odds-api.com/v4/sports/soccer_epl/odds',
            'source_sha256': sha,
        },
        {
            'match_id': 'espn:900001',
            'provider_match_id': 'evt-900001',
            'bookmaker': primary_book,
            'market': 'totals',
            'period': 'regulation_90',
            'line': line,
            'decimal_odds': {'over': over_odds, 'under': under_odds},
            'quoted_at': '2026-11-29T13:20:00Z',
            'query_time': '2026-11-29T13:30:00Z',
            'source_url': 'https://api.the-odds-api.com/v4/sports/soccer_epl/odds',
            'source_sha256': sha,
        },
    ]
    if extra_books is None:
        extra_books = [
            (
                'Pinnacle',
                {'home': 1.66, 'draw': 4.15, 'away': 5.40},
                {'over': 1.98, 'under': 1.92},
                '2026-11-29T13:25:00Z',
            )
        ]
    for bk, h2h_odds, tot_odds, quoted_at in extra_books:
        snapshots.extend([
            {
                'match_id': 'espn:900001',
                'provider_match_id': 'evt-900001',
                'bookmaker': bk,
                'market': '1x2',
                'period': 'regulation_90',
                'line': None,
                'decimal_odds': h2h_odds,
                'quoted_at': quoted_at,
                'query_time': '2026-11-29T13:30:00Z',
                'source_url': 'https://api.the-odds-api.com/v4/sports/soccer_epl/odds',
                'source_sha256': sha,
            },
            {
                'match_id': 'espn:900001',
                'provider_match_id': 'evt-900001',
                'bookmaker': bk,
                'market': 'totals',
                'period': 'regulation_90',
                'line': line,
                'decimal_odds': tot_odds,
                'quoted_at': quoted_at,
                'query_time': '2026-11-29T13:30:00Z',
                'source_url': 'https://api.the-odds-api.com/v4/sports/soccer_epl/odds',
                'source_sha256': sha,
            },
        ])
    fixture = {
        'match_id': 'espn:900001',
        'cohort': cohort,
        'stage': 'regular',
        'score_basis': score_basis,
        'cutoff_at': '2026-11-29T13:45:00Z',
        'kickoff_at': '2026-11-29T15:00:00Z',
        'total_quote': {
            'verified': True,
            'match_id': 'espn:900001',
            'provider_match_id': 'evt-900001',
            'bookmaker': primary_book,
            'market': 'asian_total',
            'line': line,
            'over_odds': over_odds,
            'under_odds': under_odds,
            'quoted_at': '2026-11-29T13:20:00Z',
            'query_time': '2026-11-29T13:30:00Z',
            'source_url': 'https://api.the-odds-api.com/v4/sports/soccer_epl/odds',
            'source_sha256': sha,
        },
        'market_snapshots': snapshots,
    }
    if competition is not None:
        fixture['competition'] = competition
    return fixture


class SharpConsensusKernelTests(unittest.TestCase):
    def test_power_devig_removes_favorite_longshot_bias(self):
        prices = {'home': 1.45, 'draw': 4.60, 'away': 7.50}
        inv = np.array([1 / prices['home'], 1 / prices['draw'], 1 / prices['away']])
        prop = inv / inv.sum()
        pwr = power_devig(prices, ('home', 'draw', 'away'))
        self.assertAlmostEqual(float(pwr.sum()), 1.0, places=12)
        self.assertGreater(pwr[0], prop[0])
        self.assertLess(pwr[2], prop[2])

    def test_projected_kernel_preserves_exact_wdl_and_decoupled_top3(self):
        h2h = {
            'Pinnacle': {'home': 1.85, 'draw': 3.75, 'away': 4.35},
            'Bet365': {'home': 1.80, 'draw': 3.60, 'away': 4.33},
        }
        tot = {
            'Pinnacle': {'over': 1.93, 'under': 1.97},
            'Bet365': {'over': 1.90, 'under': 1.95},
        }
        target_wdl = pool_book_probabilities(h2h, ('home', 'draw', 'away'))
        res = sharp_consensus_matrices(h2h, tot, 2.5)
        for key in ('consensus_matrix', 'kernel_matrix'):
            mat = res[key]
            self.assertAlmostEqual(float(mat.sum()), 1.0, places=10)
            np.testing.assert_allclose(probabilities(mat), target_wdl, atol=1e-7)
        self.assertEqual(len(res['decoupled_top3']), 3)
        self.assertEqual(len(set(res['decoupled_top3'])), 3)
        self.assertEqual(res['decoupled_top3'][0], res['primary'])
        self.assertGreater(res['kernel_matrix'][2, 1], res['consensus_matrix'][2, 1])

    def test_quarter_line_detects_asymmetry_between_net_and_full_win(self):
        cases = (
            # .75 quarter line: 3 goals is over half-win -> legacy='over', strict='under'
            ('q275', 2.75, {'home': 1.62, 'draw': 4.00, 'away': 5.25}, 1.86, 2.04, 'over', 'under'),
            # .25 quarter line: 3 goals is under half-win -> legacy='under', strict='over'
            ('q325', 3.25, {'home': 1.55, 'draw': 4.30, 'away': 6.40}, 2.04, 1.86, 'under', 'over'),
        )
        for label, line, h2h, over_odds, under_odds, exp_legacy, exp_strict in cases:
            with self.subTest(case=label, line=line):
                fx = _fixture(line=line, primary_h2h=h2h, over_odds=over_odds, under_odds=under_odds, extra_books=[])
                out = predict(fx)
                self.assertEqual(out['status'], 'AVAILABLE')
                self.assertEqual(out['version'], VERSION)
                fwt = out['full_win_total']
                self.assertEqual(fwt['line'], line)
                self.assertEqual(fwt['legacy_net_direction'], exp_legacy)
                self.assertEqual(fwt['strict_full_win_direction'], exp_strict)
                self.assertEqual(fwt['selected_direction'], fwt['legacy_net_direction'])
                self.assertNotEqual(fwt['selected_direction'], fwt['strict_full_win_direction'])
                self.assertEqual(fwt['direction_objective'], DEFAULT_TOTAL_OBJECTIVE)
                self.assertTrue(fwt['quarter_line_asymmetry_flip'])
                self.assertEqual(resolve_total_direction(fwt), exp_legacy)
                legacy_fwt = {
                    k: v for k, v in fwt.items()
                    if k not in ('selected_direction', 'direction_objective')
                }
                self.assertEqual(resolve_total_direction(legacy_fwt), exp_strict)

    def test_score_picks_total_objective_supports_legacy_strict_ties_and_rejects_invalid(self):
        # Quarter-line 2.75 asymmetry matrix: P(<=2)=0.42, P(3)=0.20, P(>=4)=0.38.
        # Over net = 0.38 + 0.10 - 0.42 = +0.06 > Under net = -0.06 (legacy -> over).
        # Over strict = 0.38 < Under strict = 0.42 (strict -> under).
        asym = np.zeros((21, 21))
        asym[1, 0] = 0.42
        asym[2, 1] = 0.20
        asym[3, 1] = 0.38
        default_picks = score_picks(asym, line=2.75)
        legacy_picks = score_picks(asym, line=2.75, total_objective='legacy_net_balance')
        strict_picks = score_picks(asym, line=2.75, total_objective='strict_full_win')
        self.assertEqual(default_picks['total']['direction'], 'over')
        self.assertEqual(legacy_picks['total']['direction'], 'over')
        self.assertEqual(strict_picks['total']['direction'], 'under')

        # Quarter-line 3.25 asymmetry matrix: P(<=2)=0.35, P(3)=0.24, P(>=4)=0.41.
        # Wait: on 3.25, 3 goals is under half-win (+0.5) / over half-loss (-0.5).
        # Under net = 0.35 + 0.12 - 0.41 = +0.06 > Over net = -0.06 (legacy -> under),
        # while Over strict = 0.41 > Under strict = 0.35 (strict -> over).
        asym325 = np.zeros((21, 21))
        asym325[1, 1] = 0.35
        asym325[2, 1] = 0.24
        asym325[3, 1] = 0.41
        self.assertEqual(score_picks(asym325, line=3.25)['total']['direction'], 'under')
        self.assertEqual(score_picks(asym325, line=3.25, total_objective='strict_full_win')['total']['direction'], 'over')

        # Net tie within 1e-12 breaks by strict win/nonpush: P(<=2)=0.40, P(3)=0.20, P(>=4)=0.30 -> wait sum=1:
        # P(<=2)=0.45, P(3)=0.20, P(>=4)=0.35 -> net_over = 0.35+0.10-0.45 = 0.0, net_under = 0.45-0.10-0.35 = 0.0;
        # strict_under = 0.45 > strict_over = 0.35 -> tie-break picks 'under'.
        net_tie = np.zeros((21, 21))
        net_tie[1, 0] = 0.45
        net_tie[2, 1] = 0.20
        net_tie[3, 1] = 0.35
        self.assertEqual(score_picks(net_tie, line=2.75, total_objective='legacy_net_balance')['total']['direction'], 'under')
        self.assertEqual(score_picks(net_tie, line=2.75, total_objective='strict_full_win')['total']['direction'], 'under')

        # Exact symmetry tie on both net and strict -> defaults to 'over'.
        exact_tie = np.zeros((21, 21))
        exact_tie[1, 1] = 0.50
        exact_tie[2, 1] = 0.50
        self.assertEqual(score_picks(exact_tie, line=2.5, total_objective='legacy_net_balance')['total']['direction'], 'over')
        self.assertEqual(score_picks(exact_tie, line=2.5, total_objective='strict_full_win')['total']['direction'], 'over')

        for bad in ('invalid', '', None, 123, True):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    score_picks(exact_tie, line=2.5, total_objective=bad)
                with self.assertRaises(ValueError):
                    score_picks(exact_tie, line=None, total_objective=bad)

    def test_pools_sharp_books_and_ignores_stale_secondary_book(self):
        fx = _fixture(line=2.5, over_odds=1.91, under_odds=1.95)
        stale = dict(
            fx['market_snapshots'][0],
            bookmaker='Betfair Exchange',
            quoted_at='2026-11-29T11:00:00Z',
        )
        fx['market_snapshots'].append(stale)
        out = predict(fx)
        self.assertEqual(out['status'], 'AVAILABLE')
        self.assertEqual(out['pooled_h2h_books'], ['bet365', 'pinnacle'])
        self.assertEqual(out['pooled_total_books'], ['bet365', 'pinnacle'])

    def test_primary_scope_competitions_tagged_correctly(self):
        # Big-Five competition inside 20-item primary scope
        big5 = predict(_fixture(cohort='eng.1'))
        self.assertEqual(big5['status'], 'AVAILABLE')
        self.assertTrue(big5['in_primary_scope'])
        self.assertEqual(big5['calibration_domain'], 'in_domain_big5')

        # Non-Big-Five competition inside 20-item primary scope (previously active_route_gap)
        europa = predict(_fixture(cohort='uefa.europa:league_phase', competition='uefa.europa'))
        self.assertEqual(europa['status'], 'AVAILABLE')
        self.assertTrue(europa['in_primary_scope'])
        self.assertEqual(europa['calibration_domain'], 'ood_transfer')

    def test_arbitrary_competition_outside_20_scope_predicts_with_ood_tags(self):
        for cohort in ('por.1', 'tur.1', 'eng.2', 'mex.1:apertura:regular'):
            with self.subTest(cohort=cohort):
                out = predict(_fixture(cohort=cohort))
                self.assertEqual(out['status'], 'AVAILABLE')
                self.assertFalse(out['in_primary_scope'])
                self.assertEqual(out['calibration_domain'], 'ood_transfer')
                self.assertEqual(len(out['top3']), 3)
                self.assertEqual(out['top3'][0], out['primary'])

    def test_non_regulation_90_fixture_is_abstained(self):
        out = predict(_fixture(cohort='por.1', score_basis='extra_time'))
        self.assertEqual(out['status'], 'ABSTAIN')
        self.assertIn('REGULATION_SCOPE_REQUIRED', out['reasons'])
        self.assertFalse(out['in_primary_scope'])
        self.assertEqual(out['calibration_domain'], 'ood_transfer')
        self.assertIsNone(out['market_quality_tier'])

    def test_tier1_sharp_consensus_requires_two_sharp_books_and_low_overround(self):
        # Primary Pinnacle (overround = 1/1.66 + 1/4.15 + 1/5.40 = 1.0286 <= 1.05) + Bet365
        fx = _fixture(
            cohort='ita.1',
            line=2.5,
            primary_book='Pinnacle',
            primary_h2h={'home': 1.66, 'draw': 4.15, 'away': 5.40},
            over_odds=1.94,
            under_odds=1.96,
            extra_books=[
                (
                    'Bet365',
                    {'home': 1.65, 'draw': 4.00, 'away': 5.25},
                    {'over': 1.91, 'under': 1.95},
                    '2026-11-29T13:25:00Z',
                )
            ],
        )
        out = predict(fx)
        self.assertEqual(out['status'], 'AVAILABLE')
        self.assertEqual(out['market_quality_tier'], 'tier1_sharp_consensus')
        self.assertEqual(out['sharp_book_count'], 2)
        self.assertLessEqual(out['h2h_overround'], 1.05)

    def test_tier2_standard_for_single_book_high_overround_or_non_sharp_books(self):
        # Case 1: Single sharp book (low overround, sharp_book_count=1)
        single = predict(_fixture(
            primary_book='Pinnacle',
            primary_h2h={'home': 1.66, 'draw': 4.15, 'away': 5.40},
            extra_books=[],
        ))
        self.assertEqual(single['status'], 'AVAILABLE')
        self.assertEqual(single['market_quality_tier'], 'tier2_standard')
        self.assertEqual(single['sharp_book_count'], 1)
        self.assertLessEqual(single['h2h_overround'], 1.05)

        # Case 2: Two sharp books but primary 1X2 overround > 1.05 (1/1.62 + 1/4.00 + 1/5.25 = 1.0577)
        high_vig = predict(_fixture(
            primary_book='Bet365',
            primary_h2h={'home': 1.62, 'draw': 4.00, 'away': 5.25},
        ))
        self.assertEqual(high_vig['status'], 'AVAILABLE')
        self.assertEqual(high_vig['market_quality_tier'], 'tier2_standard')
        self.assertEqual(high_vig['sharp_book_count'], 2)
        self.assertGreater(high_vig['h2h_overround'], 1.05)

        # Case 3: Two non-sharp books with tight overround (sharp_book_count=0)
        non_sharp = predict(_fixture(
            primary_book='DraftKings',
            primary_h2h={'home': 1.95, 'draw': 3.60, 'away': 4.20},
            extra_books=[
                (
                    'FanDuel',
                    {'home': 1.94, 'draw': 3.65, 'away': 4.15},
                    {'over': 1.92, 'under': 1.92},
                    '2026-11-29T13:25:00Z',
                )
            ],
        ))
        self.assertEqual(non_sharp['status'], 'AVAILABLE')
        self.assertEqual(non_sharp['market_quality_tier'], 'tier2_standard')
        self.assertEqual(non_sharp['sharp_book_count'], 0)
        self.assertLessEqual(non_sharp['h2h_overround'], 1.05)

        # Case 4: Betfair & Betfair Exchange must not double-count as 2 distinct sharp books
        q = assess_market_quality(
            {
                'Betfair': {'home': 1.98, 'draw': 3.60, 'away': 4.20},
                'Betfair Exchange': {'home': 1.99, 'draw': 3.62, 'away': 4.22},
            },
            'Betfair',
        )
        self.assertEqual(q['sharp_book_count'], 1)
        self.assertEqual(q['market_quality_tier'], 'tier2_standard')

    def test_single_model_service_output_has_no_legacy_dual_model_keys(self):
        fx = _fixture(
            cohort='por.1',
            line=2.5,
            primary_book='Pinnacle',
            primary_h2h={'home': 1.66, 'draw': 4.15, 'away': 5.40},
            extra_books=[
                (
                    'Betfair Exchange',
                    {'home': 1.68, 'draw': 4.20, 'away': 5.50},
                    {'over': 1.96, 'under': 1.94},
                    '2026-11-29T13:25:00Z',
                )
            ],
        )
        out = run_prediction(fx)
        self.assertEqual(out['model_version'], VERSION)
        self.assertEqual(out['status'], 'AVAILABLE')
        self.assertFalse(out['in_primary_scope'])
        self.assertEqual(out['calibration_domain'], 'ood_transfer')
        self.assertEqual(out['market_quality_tier'], 'tier1_sharp_consensus')
        self.assertEqual(out['sharp_book_count'], 2)
        self.assertLessEqual(out['h2h_overround'], 1.05)
        self.assertIn('team_goal_analysis', out)
        self.assertIn('score_distribution_audit', out)
        self.assertIn('market_movement', out)
        self.assertEqual(out['execution_audit']['model_version'], VERSION)
        for removed in (
            'current_model', 'test_model', 'upset_classifier',
            'upset_candidate', 'market_baseline', 'selection_experiment',
        ):
            self.assertNotIn(removed, out)

    def test_c1_d1_per_match_invariants_and_reproducible_tie_breaking(self):
        from sharp_consensus_kernel import score_picks, total_settlement

        cases = [
            # Strong home favorite on quarter line 2.75 (asymmetry flip case)
            (
                'home_fav_q275',
                {'Pinnacle': {'home': 1.55, 'draw': 4.30, 'away': 6.40}, 'Bet365': {'home': 1.53, 'draw': 4.20, 'away': 6.20}},
                {'Pinnacle': {'over': 1.86, 'under': 2.04}, 'Bet365': {'over': 1.85, 'under': 2.02}},
                2.75,
            ),
            # Away favorite on integer line 3.0
            (
                'away_fav_int30',
                {'Pinnacle': {'home': 4.90, 'draw': 3.80, 'away': 1.72}, 'Betfair Exchange': {'home': 4.95, 'draw': 3.85, 'away': 1.74}},
                {'Pinnacle': {'over': 1.98, 'under': 1.90}},
                3.0,
            ),
            # Exact symmetric tie match (home == away odds -> ties like 1-0/0-1, 2-1/1-2) on half line 2.5
            (
                'symmetric_tie_h25',
                {'Pinnacle': {'home': 2.80, 'draw': 3.20, 'away': 2.80}},
                {'Pinnacle': {'over': 1.95, 'under': 1.95}},
                2.5,
            ),
            # Low-scoring symmetric match on quarter line 2.25
            (
                'low_total_q225',
                {'Pinnacle': {'home': 2.65, 'draw': 3.05, 'away': 2.95}, 'Bet365': {'home': 2.62, 'draw': 3.00, 'away': 2.90}},
                {'Pinnacle': {'over': 2.08, 'under': 1.82}},
                2.25,
            ),
            # High-scoring blowout on quarter line 3.25
            (
                'blowout_q325',
                {'Pinnacle': {'home': 1.25, 'draw': 6.50, 'away': 12.00}, 'Betfair Exchange': {'home': 1.26, 'draw': 6.60, 'away': 12.50}},
                {'Pinnacle': {'over': 1.88, 'under': 2.00}},
                3.25,
            ),
        ]

        for label, h2h, tot, line in cases:
            with self.subTest(case=label):
                res1 = sharp_consensus_matrices(h2h, tot, line)
                res2 = sharp_consensus_matrices(h2h, tot, line)
                c1_picks = score_picks(res1['consensus_matrix'], line=line)
                c1_strict = score_picks(res1['consensus_matrix'], line=line, total_objective='strict_full_win')

                # 1. C1 and D1 MUST be identical on primary score & probability
                self.assertEqual(res1['primary'], c1_picks['primary'])
                self.assertEqual(res1['primary_probability'], c1_picks['primary_probability'])

                # 2. C1 and D1 MUST be identical on WDL direction & probabilities
                self.assertEqual(res1['wdl'], c1_picks['wdl'])
                self.assertEqual(res1['wdl_probabilities'], c1_picks['wdl_probabilities'])

                # 3. C1 and D1 MUST be identical on Asian total line, selected/strict directions, and 5-way settlements
                self.assertEqual(res1['total']['line'], c1_picks['total']['line'])
                self.assertEqual(res1['total']['selected_direction'], c1_picks['total']['direction'])
                self.assertEqual(res1['total']['selected_direction'], res1['total']['legacy_net_direction'])
                self.assertEqual(res1['total']['direction_objective'], DEFAULT_TOTAL_OBJECTIVE)
                self.assertEqual(res1['total']['strict_full_win_direction'], c1_strict['total']['direction'])
                self.assertEqual(
                    res1['total']['quarter_line_asymmetry_flip'],
                    res1['total']['strict_full_win_direction'] != res1['total']['legacy_net_direction'],
                )
                for side in ('over', 'under'):
                    expected_settle = total_settlement(res1['consensus_matrix'], line, side)
                    self.assertEqual(res1['total']['settlements'][side], c1_picks['total']['settlements'][side])
                    self.assertEqual(res1['total']['settlements'][side], expected_settle)

                # 4. D1 only changes the two mutually distinct backups; ordered top3 starts with primary
                self.assertEqual(len(res1['decoupled_top3']), 3)
                self.assertEqual(len(set(res1['decoupled_top3'])), 3)
                self.assertEqual(res1['decoupled_top3'][0], res1['primary'])
                self.assertEqual(res1['consensus_top3'][0], res1['primary'])
                self.assertEqual(len(set(res1['consensus_top3'])), 3)

                # 5. Deterministic tie-breaking across repeated invocations
                self.assertEqual(res1['decoupled_top3'], res2['decoupled_top3'])
                self.assertEqual(res1['consensus_top3'], res2['consensus_top3'])
                self.assertEqual(res1['primary'], res2['primary'])


if __name__ == '__main__':
    unittest.main()
