"""Unit and regression tests for read-only score selectivity, error taxonomy, and arm change-rate audit."""
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
import io
import json
import math
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import numpy as np

RUNTIME_DIR = Path(__file__).resolve().parents[1]
RESEARCH_DIR = Path(__file__).resolve().parent
ROOT_DIR = RUNTIME_DIR.parent
for _p in (str(ROOT_DIR), str(RUNTIME_DIR), str(RESEARCH_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from runtime import predict_active, prediction_service
from runtime.research import analysis_freeze, candidate_arm_review, freeze_archive_review, match_alerts
from runtime.research.candidate_arms import DRAW_AWARE_ARM, TOP1_RERANK_ARM, TOP3_EXPANSION_ARM
from runtime.research.score_selectivity import (
    HIGH_ENTROPY_SKIP_MIN_ENTROPY,
    HIGH_ENTROPY_SKIP_MIN_TOTAL_GOALS_STD,
    SELECTIVE_MAX_ENTROPY,
    SELECTIVE_MAX_TOTAL_GOALS_STD,
    SELECTIVE_MIN_TOP3_CUMULATIVE_PROB,
    SELECTIVE_SUBTIER_A,
    SELECTIVE_SUBTIER_S,
    SELECTIVE_TIER_HIGH_ENTROPY_SKIP,
    SELECTIVE_TIER_POOL,
    SELECTIVE_TIER_STANDARD,
    SELECTIVE_TIER_UNAVAILABLE,
    classify_score_error,
    compute_matrix_selectivity_metrics,
    evaluate_score_selectivity,
    resolve_score_selectivity,
    summarize_score_errors,
)
from runtime.research.test_freeze_archive_review import _ft, _make_fixture, _make_payload
from runtime.sharp_consensus_kernel import predict as kernel_predict


def _matrix_from_cells(cell_probs, size=21):
    mat = np.zeros((size, size), dtype=float)
    for (h, a), p in cell_probs.items():
        mat[h, a] = p
    return mat


def _poisson_matrix(lh, la, size=21):
    def _p(lam, k):
        return math.exp(-lam) * (lam ** k) / math.factorial(k)

    mat = np.zeros((size, size), dtype=float)
    for h in range(size):
        ph = _p(lh, h)
        for a in range(size):
            mat[h, a] = ph * _p(la, a)
    return mat / mat.sum()


class ScoreSelectivityMetricsTests(unittest.TestCase):
    def test_exact_entropy_top3_std_clean_sheet_and_regimes(self):
        # 4 non-zero cells: (1,0)=0.40, (0,0)=0.30, (1,1)=0.20, (2,1)=0.10
        cells = {(1, 0): 0.40, (0, 0): 0.30, (1, 1): 0.20, (2, 1): 0.10}
        mat = _matrix_from_cells(cells)
        metrics = compute_matrix_selectivity_metrics(mat, top3=['1-0', '0-0', '1-1'])

        expected_entropy = -(0.4 * math.log(0.4) + 0.3 * math.log(0.3) + 0.2 * math.log(0.2) + 0.1 * math.log(0.1))
        expected_goals = 0.4 * 1 + 0.3 * 0 + 0.2 * 2 + 0.1 * 3  # 1.1
        expected_var = (
            0.4 * (1 - 1.1) ** 2
            + 0.3 * (0 - 1.1) ** 2
            + 0.2 * (2 - 1.1) ** 2
            + 0.1 * (3 - 1.1) ** 2
        )
        expected_std = math.sqrt(expected_var)

        self.assertAlmostEqual(metrics['matrix_shannon_entropy'], expected_entropy, places=12)
        self.assertAlmostEqual(metrics['top3_cumulative_prob'], 0.90, places=12)
        self.assertAlmostEqual(metrics['expected_goals'], expected_goals, places=12)
        self.assertAlmostEqual(metrics['total_goals_std'], expected_std, places=12)
        self.assertAlmostEqual(metrics['clean_sheet_any_prob'], 0.70, places=12)
        self.assertAlmostEqual(metrics['btts_yes_prob'], 0.30, places=12)
        self.assertAlmostEqual(metrics['clean_sheet_any_prob'] + metrics['btts_yes_prob'], 1.0, places=12)
        self.assertEqual(metrics['score_regime'], 'low_total')

        # Clean-sheet-favored regime (expected_goals > 2.45 and clean_sheet_any_prob >= 0.55)
        cs_mat = _matrix_from_cells({(3, 0): 0.40, (2, 0): 0.25, (2, 1): 0.35})
        cs_metrics = compute_matrix_selectivity_metrics(cs_mat, top3=['3-0', '2-1', '2-0'])
        self.assertGreater(cs_metrics['expected_goals'], 2.45)
        self.assertAlmostEqual(cs_metrics['clean_sheet_any_prob'], 0.65, places=12)
        self.assertEqual(cs_metrics['score_regime'], 'clean_sheet_favored')

        # BTTS-balanced regime (expected_goals > 2.45 and clean_sheet_any_prob < 0.55)
        btts_mat = _matrix_from_cells({(2, 1): 0.35, (1, 2): 0.30, (2, 2): 0.20, (1, 0): 0.15})
        btts_metrics = compute_matrix_selectivity_metrics(btts_mat, top3=['2-1', '1-2', '2-2'])
        self.assertGreater(btts_metrics['expected_goals'], 2.45)
        self.assertAlmostEqual(btts_metrics['clean_sheet_any_prob'], 0.15, places=12)
        self.assertAlmostEqual(btts_metrics['btts_yes_prob'], 0.85, places=12)
        self.assertEqual(btts_metrics['score_regime'], 'btts_balanced')

    def test_selective_score_tier_boundaries_and_reasons(self):
        low_mat = _poisson_matrix(1.05, 0.85)  # concentrated low-total matrix
        low_metrics = compute_matrix_selectivity_metrics(low_mat)
        self.assertLessEqual(low_metrics['matrix_shannon_entropy'], SELECTIVE_MAX_ENTROPY)
        self.assertGreaterEqual(low_metrics['top3_cumulative_prob'], SELECTIVE_MIN_TOP3_CUMULATIVE_PROB)
        self.assertLessEqual(low_metrics['total_goals_std'], SELECTIVE_MAX_TOTAL_GOALS_STD)

        base_pred = {
            'status': 'AVAILABLE',
            'competition': 'eng.1',
            'market_quality_tier': 'tier1_sharp_consensus',
            'matrix': low_mat.tolist(),
            'primary': '1-0',
            'top3': ['1-0', '1-1', '0-0'],
        }
        hs_none = {'status': 'AVAILABLE', 'level': 'none'}
        hs_high = {'status': 'AVAILABLE', 'level': 'high'}

        # 1) Eligible for SELECTIVE_SCORE_POOL
        pool = evaluate_score_selectivity(base_pred, high_scoring_alert=hs_none)
        self.assertEqual(pool['status'], 'AVAILABLE')
        self.assertEqual(pool['selective_score_tier'], SELECTIVE_TIER_POOL)
        self.assertFalse(pool['prediction_modified'])
        self.assertIn('low_entropy', pool['reasons'])
        self.assertIn('high_top3_mass', pool['reasons'])

        # 2) Tier-2 league -> STANDARD (non_tier1_market)
        t2 = evaluate_score_selectivity(
            dict(base_pred, market_quality_tier='tier2_standard'),
            high_scoring_alert=hs_none,
        )
        self.assertEqual(t2['selective_score_tier'], SELECTIVE_TIER_STANDARD)
        self.assertIn('non_tier1_market', t2['reasons'])

        # 3) Major domestic cup with tier1 -> STANDARD (domestic_cup_excluded), not pool
        cup_t1 = evaluate_score_selectivity(
            dict(base_pred, competition='ita.coppa_italia'),
            high_scoring_alert=hs_none,
        )
        self.assertEqual(cup_t1['selective_score_tier'], SELECTIVE_TIER_STANDARD)
        self.assertIn('domestic_cup_excluded', cup_t1['reasons'])

        # 4) Major domestic cup with tier2 -> HIGH_ENTROPY_SKIP (low_liquidity_cup)
        cup_t2 = evaluate_score_selectivity(
            dict(base_pred, competition='esp.copa_del_rey', market_quality_tier='tier2_standard'),
            high_scoring_alert=hs_none,
        )
        self.assertEqual(cup_t2['selective_score_tier'], SELECTIVE_TIER_HIGH_ENTROPY_SKIP)
        self.assertIn('low_liquidity_cup', cup_t2['reasons'])

        # 5) Always-low-liquidity cup even with tier1 -> HIGH_ENTROPY_SKIP
        minor_cup = evaluate_score_selectivity(
            dict(base_pred, competition='ned.cup'),
            high_scoring_alert=hs_none,
        )
        self.assertEqual(minor_cup['selective_score_tier'], SELECTIVE_TIER_HIGH_ENTROPY_SKIP)
        self.assertIn('low_liquidity_cup', minor_cup['reasons'])

        # 6) high_scoring_alert == 'high' -> HIGH_ENTROPY_SKIP
        hs_skip = evaluate_score_selectivity(base_pred, high_scoring_alert=hs_high)
        self.assertEqual(hs_skip['selective_score_tier'], SELECTIVE_TIER_HIGH_ENTROPY_SKIP)
        self.assertIn('high_scoring_alert', hs_skip['reasons'])

        # 7) Moderate dispersion (between selective cutoff and skip cutoff) -> STANDARD
        mid_mat = _poisson_matrix(1.65, 1.30)
        mid_m = compute_matrix_selectivity_metrics(mid_mat)
        self.assertGreater(mid_m['matrix_shannon_entropy'], SELECTIVE_MAX_ENTROPY)
        self.assertLessEqual(mid_m['matrix_shannon_entropy'], HIGH_ENTROPY_SKIP_MIN_ENTROPY)
        self.assertLessEqual(mid_m['total_goals_std'], HIGH_ENTROPY_SKIP_MIN_TOTAL_GOALS_STD)
        mid = evaluate_score_selectivity(
            dict(base_pred, matrix=mid_mat.tolist(), top3=['1-1', '2-1', '1-0']),
            high_scoring_alert=hs_none,
        )
        self.assertEqual(mid['selective_score_tier'], SELECTIVE_TIER_STANDARD)
        self.assertIn('entropy_above_cutoff', mid['reasons'])

        # 8) High entropy / high total_goals_std (> 3.25 / > 1.85) -> HIGH_ENTROPY_SKIP
        wide_mat = _poisson_matrix(2.3, 1.9)
        wide_m = compute_matrix_selectivity_metrics(wide_mat)
        self.assertGreater(wide_m['matrix_shannon_entropy'], HIGH_ENTROPY_SKIP_MIN_ENTROPY)
        self.assertGreater(wide_m['total_goals_std'], HIGH_ENTROPY_SKIP_MIN_TOTAL_GOALS_STD)
        wide = evaluate_score_selectivity(
            dict(base_pred, matrix=wide_mat.tolist(), top3=['2-2', '2-1', '3-2']),
            high_scoring_alert=hs_none,
        )
        self.assertEqual(wide['selective_score_tier'], SELECTIVE_TIER_HIGH_ENTROPY_SKIP)
        self.assertIn('entropy_above_skip_cutoff', wide['reasons'])
        self.assertIn('total_goals_std_above_skip_cutoff', wide['reasons'])

        # 9) Low top3 cumulative mass with low entropy and low std -> STANDARD (top3_mass_below_cutoff)
        # 15 equal cells with h + a <= 4: entropy=ln(15)=2.708 <= 2.95, top3=3/15=0.20 < 0.30, std <= 1.25 <= 1.65
        coords_15 = [(h, a) for h in range(5) for a in range(5) if h + a <= 4]
        flat_15 = _matrix_from_cells({c: 1.0 / len(coords_15) for c in coords_15})
        m15 = compute_matrix_selectivity_metrics(flat_15, top3=['0-0', '0-1', '1-0'])
        self.assertLessEqual(m15['matrix_shannon_entropy'], SELECTIVE_MAX_ENTROPY)
        self.assertLess(m15['top3_cumulative_prob'], SELECTIVE_MIN_TOP3_CUMULATIVE_PROB)
        self.assertLessEqual(m15['total_goals_std'], SELECTIVE_MAX_TOTAL_GOALS_STD)
        low_mass = evaluate_score_selectivity(
            dict(base_pred, matrix=flat_15.tolist(), top3=['0-0', '0-1', '1-0']),
            high_scoring_alert=hs_none,
        )
        self.assertEqual(low_mass['selective_score_tier'], SELECTIVE_TIER_STANDARD)
        self.assertEqual(low_mass['reasons'], ['top3_mass_below_cutoff'])

        # 10) ABSTAIN and invalid/bool matrix -> UNAVAILABLE
        abstain = evaluate_score_selectivity({'status': 'ABSTAIN', 'matrix': None})
        self.assertEqual(abstain['status'], 'UNAVAILABLE')
        self.assertEqual(abstain['selective_score_tier'], SELECTIVE_TIER_UNAVAILABLE)
        bad_bool = evaluate_score_selectivity(dict(base_pred, matrix=[[True, False], [False, False]]))
        self.assertEqual(bad_bool['status'], 'UNAVAILABLE')


class SelectiveSubtierTests(unittest.TestCase):
    def setUp(self):
        self.prediction = {
            'market_quality_tier': 'tier1_sharp_consensus',
            'matrix': _matrix_from_cells({(1, 0): .5, (1, 1): .3, (0, 0): .2}).tolist(),
            'primary': '1-0',
        }

    def test_pool_subtier_precedence_and_reasons(self):
        directional = 'non_1_1_directional_primary'
        preferred = 'low_variance_preferred_league'
        for league, primary, expected, reasons in (
            (' GER.1 ', '1-0', SELECTIVE_SUBTIER_A, ['high_variance_league_ger1']),
            ('ger.1', '1-1', SELECTIVE_SUBTIER_A, ['high_variance_league_ger1']),
            ('esp.1', '1-1', SELECTIVE_SUBTIER_S, [preferred]),
            (' ITA.1 ', '1-1', SELECTIVE_SUBTIER_S, [preferred]),
            ('ita.1', '2-1', SELECTIVE_SUBTIER_S, [directional, preferred]),
            ('eng.1', '1-0', SELECTIVE_SUBTIER_S, [directional]),
            ('eng.1', '1-1', SELECTIVE_SUBTIER_A, ['draw_heavy_1_1_primary']),
            ('eng.1', ' 1 : 1 ', SELECTIVE_SUBTIER_A, ['draw_heavy_1_1_primary']),
        ):
            with self.subTest(league=league, primary=primary):
                pred = dict(self.prediction, primary=primary, competition=league)
                before = deepcopy(pred)
                result = evaluate_score_selectivity(pred)
                self.assertEqual(result['selective_score_tier'], SELECTIVE_TIER_POOL)
                self.assertEqual(result['selective_score_subtier'], expected)
                self.assertEqual(result['subtier_reasons'], reasons)
                self.assertEqual(pred, before)

    def test_primary_falls_back_to_supplied_matrix_maximum_not_top3_order(self):
        pred = dict(self.prediction, top3=['1-0', '1-1', '0-0'])
        del pred['primary']
        matrix = _matrix_from_cells({(1, 1): .6, (1, 0): .4})
        observation = evaluate_score_selectivity(pred, matrix=matrix)
        self.assertEqual(observation['selective_score_subtier'], SELECTIVE_SUBTIER_A)
        self.assertEqual(observation['subtier_reasons'], ['draw_heavy_1_1_primary'])
        self.assertEqual(evaluate_score_selectivity(pred)['selective_score_subtier'], SELECTIVE_SUBTIER_S)

    def test_non_pool_and_legacy_non_pool_have_no_subtier(self):
        for tier, changes in (
            (SELECTIVE_TIER_STANDARD, {'market_quality_tier': 'tier2_standard'}),
            (SELECTIVE_TIER_HIGH_ENTROPY_SKIP, {'matrix': _poisson_matrix(2.3, 1.9)}),
            (SELECTIVE_TIER_UNAVAILABLE, {'status': 'ABSTAIN'}),
        ):
            with self.subTest(tier=tier):
                frozen = evaluate_score_selectivity(dict(self.prediction, competition='esp.1', **changes))
                self.assertEqual(frozen['selective_score_tier'], tier)
                legacy = dict(frozen)
                self.assertIsNone(legacy.pop('selective_score_subtier'))
                self.assertEqual(legacy.pop('subtier_reasons'), [])
                payload = dict(self.prediction, match_alerts={'score_selectivity': legacy})
                self.assertEqual(resolve_score_selectivity(payload), frozen)

    def test_legacy_pool_backfills_only_missing_fields_in_memory(self):
        frozen = evaluate_score_selectivity(self.prediction)
        legacy = dict(frozen)
        del legacy['selective_score_subtier'], legacy['subtier_reasons']
        # No market tier to recompute eligibility from. The frozen parent must prevail.
        payload = {'primary': '1-1', 'match_alerts': {'score_selectivity': legacy}}
        before = deepcopy(payload)
        resolved = resolve_score_selectivity(payload, fixture={'competition': ' esp.1 '})
        self.assertEqual(resolved, dict(legacy, selective_score_subtier=SELECTIVE_SUBTIER_S,
                                        subtier_reasons=['low_variance_preferred_league']))
        self.assertEqual(payload, before)
        del payload['primary']
        missing = resolve_score_selectivity(payload)
        self.assertEqual(missing['selective_score_subtier'], SELECTIVE_SUBTIER_A)
        self.assertEqual(missing['subtier_reasons'], ['primary_unavailable'])
        payload['model'] = {'matrix': self.prediction['matrix']}
        self.assertEqual(resolve_score_selectivity(payload), frozen)
        payload['match_alerts']['score_selectivity'] = frozen
        self.assertEqual(resolve_score_selectivity(payload, fixture={'competition': 'ger.1'}), frozen)


class ScoreErrorTaxonomyTests(unittest.TestCase):
    def test_all_error_categories_and_extreme_tail_flag(self):
        mat = _poisson_matrix(1.3, 1.0)
        # Top3: 1-0 (tot 1, CS), 1-1 (tot 2, BTTS), 2-1 (tot 3, BTTS)
        payload = {
            'status': 'AVAILABLE',
            'primary': '1-0',
            'top3': ['1-0', '1-1', '2-1'],
            'matrix': mat.tolist(),
        }

        hit1 = classify_score_error(payload, '1-0')
        self.assertEqual(hit1['error_category'], 'HIT_TOP1')
        self.assertFalse(hit1['is_extreme_tail'])

        rank = classify_score_error(payload, '1-1')
        self.assertEqual(rank['error_category'], 'RANKING_ERROR')
        self.assertFalse(rank['is_extreme_tail'])

        under = classify_score_error(payload, '3-1')  # tot 4 > max top3 tot 3
        self.assertEqual(under['error_category'], 'TOTAL_UNDERESTIMATED')

        over = classify_score_error(payload, '0-0')  # tot 0 < min top3 tot 1
        self.assertEqual(over['error_category'], 'TOTAL_OVERESTIMATED')

        # tot 2 is in [1, 3]; same-total top3 has only 1-1 (BTTS), actual 2-0 is clean sheet -> CLEAN_SHEET_MISS
        cs_miss_1 = classify_score_error(payload, '2-0')
        self.assertEqual(cs_miss_1['error_category'], 'CLEAN_SHEET_MISS')

        # Reverse clean-sheet miss: all-CS top3 ['1-0', '2-0', '0-0'], actual '1-1' (BTTS) -> CLEAN_SHEET_MISS
        cs_payload = dict(payload, primary='1-0', top3=['1-0', '2-0', '0-0'])
        cs_miss_2 = classify_score_error(cs_payload, '1-1')
        self.assertEqual(cs_miss_2['error_category'], 'CLEAN_SHEET_MISS')

        # SPLIT_MISS: tot 3 in [1, 3], same-total top3 has 2-1 (BTTS), actual 1-2 (BTTS) -> SPLIT_MISS
        split_btts = classify_score_error(payload, '1-2')
        self.assertEqual(split_btts['error_category'], 'SPLIT_MISS')

        # SPLIT_MISS on clean sheet: same-total top3 has 2-0 (CS), actual 0-2 (CS) -> SPLIT_MISS
        split_cs = classify_score_error(cs_payload, '0-2')
        self.assertEqual(split_cs['error_category'], 'SPLIT_MISS')

        # EXTREME_TAIL orthogonal boolean flag: >=6 goals or matrix cell prob < 0.01
        tail_6 = classify_score_error(payload, '4-2')
        self.assertEqual(tail_6['error_category'], 'TOTAL_UNDERESTIMATED')
        self.assertTrue(tail_6['is_extreme_tail'])

        tail_low_prob = classify_score_error(payload, '0-4')  # tot=4 < 6, matrix prob < 0.01 -> is_extreme_tail
        self.assertLess(tail_low_prob['actual_cell_prob'], 0.01)
        self.assertEqual(tail_low_prob['error_category'], 'TOTAL_UNDERESTIMATED')
        self.assertTrue(tail_low_prob['is_extreme_tail'])

        # UNAVAILABLE cases
        self.assertEqual(classify_score_error({'status': 'ABSTAIN'}, '1-0')['error_category'], 'UNAVAILABLE')
        self.assertEqual(classify_score_error(payload, None)['error_category'], 'UNAVAILABLE')
        self.assertEqual(classify_score_error(payload, 'invalid')['error_category'], 'UNAVAILABLE')

        # Summary aggregation shares sum cleanly to 1.0 over evaluated matches
        rows = [
            {'score_error_category': hit1['error_category'], 'score_error_is_extreme_tail': hit1['is_extreme_tail']},
            {'score_error_category': rank['error_category'], 'score_error_is_extreme_tail': rank['is_extreme_tail']},
            {'score_error_category': tail_6['error_category'], 'score_error_is_extreme_tail': tail_6['is_extreme_tail']},
            {'score_error_category': 'UNAVAILABLE', 'score_error_is_extreme_tail': None},
        ]
        summary = summarize_score_errors(rows)
        self.assertEqual(summary['total_count'], 4)
        self.assertEqual(summary['evaluated_count'], 3)
        self.assertEqual(summary['unavailable_count'], 1)
        self.assertEqual(summary['extreme_tail_count'], 1)
        self.assertAlmostEqual(summary['extreme_tail_rate'], 1 / 3)
        self.assertAlmostEqual(summary['categories']['HIT_TOP1']['rate'], 1 / 3)
        self.assertAlmostEqual(summary['categories']['UNAVAILABLE']['rate'], 1 / 4)


class MatchAlertsAndLegacyReviewIntegrationTests(unittest.TestCase):
    def test_match_alerts_mounts_score_selectivity_without_mutating_prediction(self):
        from runtime.research.test_candidate_arm_review import _fixture as _certified_fixture

        fx = _certified_fixture('espn:990101')
        pred = kernel_predict(fx)
        self.assertEqual(pred['status'], 'AVAILABLE')
        pred_before = deepcopy(pred)
        alerts = match_alerts.analyze(pred, fixture=fx)
        self.assertEqual(pred, pred_before)
        ss = alerts['score_selectivity']
        self.assertEqual(ss['status'], 'AVAILABLE')
        self.assertFalse(ss['prediction_modified'])
        self.assertIn(ss['selective_score_tier'], {SELECTIVE_TIER_POOL, SELECTIVE_TIER_STANDARD, SELECTIVE_TIER_HIGH_ENTROPY_SKIP})
        self.assertGreater(ss['matrix_shannon_entropy'], 0.0)
        self.assertGreater(ss['top3_cumulative_prob'], 0.0)

        abstain_alerts = match_alerts.analyze({'status': 'ABSTAIN', 'matrix': None}, fixture=fx)
        self.assertEqual(abstain_alerts['score_selectivity']['status'], 'UNAVAILABLE')
        self.assertEqual(abstain_alerts['score_selectivity']['selective_score_tier'], SELECTIVE_TIER_UNAVAILABLE)

    def test_legacy_freeze_without_score_selectivity_recomputes_in_review_and_renders_tables(self):
        low_mat = _poisson_matrix(1.05, 0.85)
        wide_mat = _poisson_matrix(2.35, 1.90)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'freezes'
            # Legacy freeze 1 (no match_alerts.score_selectivity) -> should recompute as SELECTIVE_SCORE_POOL
            fx1 = _make_fixture('espn:990201', 'eng.1', 'Arsenal', 'Brentford')
            p1 = _make_payload(comp='eng.1', primary='1-0', top3=('1-0', '1-1', '0-0'), wdl='home', tier='tier1_sharp_consensus')
            p1['matrix'] = low_mat.tolist()
            p1['match_alerts'] = {
                'status': 'AVAILABLE',
                'high_scoring_alert': {'status': 'AVAILABLE', 'level': 'none', 'triggered_signals': []},
                'upset_alert': {'status': 'AVAILABLE', 'level': 'none', 'triggered_signals': []},
            }
            # Explicitly confirm legacy record has no frozen score_selectivity
            self.assertNotIn('score_selectivity', p1['match_alerts'])
            analysis_freeze.save(p1, fx1, root=root, stage='prematch', track='sharp-consensus-kernel')

            # Legacy freeze 2 (high entropy + HS high) -> should recompute as HIGH_ENTROPY_SKIP
            fx2 = _make_fixture('espn:990202', 'eng.1', 'Liverpool', 'Newcastle')
            p2 = _make_payload(comp='eng.1', primary='2-1', top3=('2-1', '2-2', '3-1'), wdl='home', tier='tier1_sharp_consensus')
            p2['matrix'] = wide_mat.tolist()
            p2['match_alerts'] = {
                'status': 'AVAILABLE',
                'high_scoring_alert': {'status': 'AVAILABLE', 'level': 'high', 'triggered_signals': ['HIGH_TOTAL']},
                'upset_alert': {'status': 'AVAILABLE', 'level': 'none', 'triggered_signals': []},
            }
            analysis_freeze.save(p2, fx2, root=root, stage='prematch', track='sharp-consensus-kernel')

            results = {
                'espn:990201': _ft('espn:990201', 1, 1, competition='eng.1', home='Arsenal', away='Brentford'),   # RANKING_ERROR
                'espn:990202': _ft('espn:990202', 4, 2, competition='eng.1', home='Liverpool', away='Newcastle'),  # TOTAL_UNDERESTIMATED + extreme tail
            }
            report = freeze_archive_review.evaluate_freezes(root, results)

            # Verify recomputed selective_score_tier bucket
            buckets = report['buckets']['selective_score_tier']
            self.assertIn(SELECTIVE_TIER_POOL, buckets)
            self.assertIn(SELECTIVE_TIER_HIGH_ENTROPY_SKIP, buckets)
            self.assertEqual(buckets[SELECTIVE_TIER_POOL]['eligible_settled_count'], 1)
            self.assertEqual(buckets[SELECTIVE_TIER_POOL]['top3_hits'], 1)
            self.assertEqual(buckets[SELECTIVE_TIER_HIGH_ENTROPY_SKIP]['eligible_settled_count'], 1)

            # Verify score_error_taxonomy JSON
            tax = report['score_error_taxonomy']
            self.assertEqual(tax['full_batch']['evaluated_count'], 2)
            self.assertEqual(tax['full_batch']['categories']['RANKING_ERROR']['count'], 1)
            self.assertEqual(tax['full_batch']['categories']['TOTAL_UNDERESTIMATED']['count'], 1)
            self.assertEqual(tax['full_batch']['extreme_tail_count'], 1)
            self.assertEqual(tax['selective_score_pool']['evaluated_count'], 1)
            self.assertEqual(tax['selective_score_pool']['categories']['RANKING_ERROR']['count'], 1)

            # Verify Markdown renders both new tables
            md = freeze_archive_review.render_markdown(report)
            self.assertIn('比分精选池分桶 (`selective_score_tier`)', md)
            self.assertIn('赛后比分错误归因统计 (`score_error_taxonomy`)', md)
            self.assertIn('`SELECTIVE_SCORE_POOL`', md)
            self.assertIn('`RANKING_ERROR`', md)
            self.assertIn('`TOTAL_UNDERESTIMATED`', md)

            # Verify resolve_score_selectivity never mutates legacy payload
            before_p1 = deepcopy(p1)
            resolved = resolve_score_selectivity(p1, fixture=fx1)
            self.assertEqual(resolved['selective_score_tier'], SELECTIVE_TIER_POOL)
            self.assertEqual(p1, before_p1)

    def test_review_partitions_only_pool_rows_without_changing_freezes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            results = {}
            for i, league in enumerate(('eng.1', 'ger.1', 'esp.1')):
                mid = f'espn:99021{i}'
                fixture = _make_fixture(mid, league, 'Home', 'Away')
                payload = _make_payload(comp=league, primary='1-0', top3=('1-0', '1-1', '0-0'))
                payload['matrix'] = _poisson_matrix(1.05, 0.85).tolist()
                if i == 2:
                    payload['market_quality_tier'] = 'tier2_standard'
                frozen = evaluate_score_selectivity(payload)
                if i == 1:
                    del frozen['selective_score_subtier'], frozen['subtier_reasons']
                payload['match_alerts']['score_selectivity'] = frozen
                analysis_freeze.save(payload, fixture, root=root, stage='prematch', track='sharp-consensus-kernel')
                results[mid] = _ft(mid, 1, i, competition=league, home='Home', away='Away')

            before = {path: path.read_bytes() for path in root.rglob('*.json')}
            report = freeze_archive_review.evaluate_freezes(root, results)
            self.assertEqual(len(before), 3)
            self.assertEqual(before, {path: path.read_bytes() for path in root.rglob('*.json')})
            pool = report['buckets']['selective_score_tier'][SELECTIVE_TIER_POOL]
            groups = report['buckets']['selective_score_subtier']
            self.assertEqual(set(groups), {'TIER_S_CORE_POOL', 'TIER_A_STANDARD_POOL'})
            self.assertEqual(pool['total_batch_count'], 2)
            self.assertEqual(groups[SELECTIVE_SUBTIER_S]['top1_hits'], 1)
            self.assertEqual(groups[SELECTIVE_SUBTIER_A]['top1_hits'], 0)
            for key in ('total_batch_count', 'eligible_settled_count', 'top1_hits', 'top3_hits', 'wdl_hits'):
                self.assertEqual(sum(group[key] for group in groups.values()), pool[key])
            md = freeze_archive_review.render_markdown(report)
            for key in groups:
                self.assertIn(f'`{key}`', md)

    def test_top3_selection_reads_frozen_model_matrix_for_extreme_tail_when_model_output_omits_matrix(self):
        from datetime import datetime, timezone
        from runtime import single_model_review

        mat = _poisson_matrix(1.3, 1.0)
        # Actual score 0-4 has total goals = 4 (< 6) but matrix cell probability < 0.01
        self.assertLess(float(mat[0, 4]), 0.01)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'freezes'
            fx = _make_fixture('espn:990205', 'eng.1', 'Arsenal', 'Chelsea')
            full_model = _make_payload(
                comp='eng.1', primary='1-0', top3=('1-0', '1-1', '2-1'),
                wdl='home', tier='tier1_sharp_consensus',
            )
            full_model['matrix'] = mat.tolist()
            # Wrap under model so _frozen_model(payload) resolves to payload['model']
            wrapped_payload = dict(full_model)
            wrapped_payload['model'] = deepcopy(full_model)
            wrapped_payload.pop('matrix')
            model_receipt = analysis_freeze.save(
                wrapped_payload, fx, root=root, stage='prematch', track='sharp-consensus-kernel',
            )
            batch_fixture = {
                'match_id': 'slate:2026-12-16-top3',
                'cutoff_at': datetime.now(timezone.utc).isoformat(),
                'kickoff_at': fx['kickoff_at'],
            }
            top3_payload = {
                'top3': [{
                    'rank': 1,
                    'match_id': 'espn:990205',
                    'primary': '1-0',
                    'top3': ['1-0', '1-1', '2-1'],
                    'wdl': 'home',
                    'total_line': full_model['full_win_total']['line'],
                    'total_direction': full_model['full_win_total']['strict_full_win_direction'],
                    'single_model_reference': model_receipt,
                }],
            }
            analysis_freeze.save(
                top3_payload, batch_fixture, root=root, stage='prematch', track='top3-selection',
            )

            eval_records, _ = single_model_review.resolve_top3_eval_records(root)
            self.assertEqual(len(eval_records), 1)
            self.assertNotIn('matrix', eval_records[0]['payload'])
            self.assertNotIn('matrix', eval_records[0]['payload']['model_output'])
            self.assertIn('matrix', eval_records[0]['payload']['model'])

            results = {
                'espn:990205': _ft('espn:990205', 0, 4, competition='eng.1', home='Arsenal', away='Chelsea'),
            }
            report = single_model_review.review_top3_selections(root, results)
            row = report['matches'][0]
            self.assertTrue(row['settled'])
            self.assertEqual(row['score_error_category'], 'TOTAL_UNDERESTIMATED')
            self.assertTrue(row['score_error_is_extreme_tail'])
            self.assertIsNotNone(row['score_error_detail']['actual_cell_prob'])
            self.assertLess(row['score_error_detail']['actual_cell_prob'], 0.01)
            self.assertEqual(report['score_error_taxonomy']['full_batch']['extreme_tail_count'], 1)


class CandidateArmChangeRateAndCliStderrTests(unittest.TestCase):
    def test_candidate_arm_review_tracks_top1_top3_set_and_wdl_change_rates(self):
        # Construct synthetic _review_match outputs to verify _arm_summary, _paired_metric, and Markdown cleanly.
        base_picks = {'primary': '1-0', 'top3': ['1-0', '1-1', '2-0'], 'wdl': 'home', 'total_direction': 'under',
                      'line': 2.5, 'matrix_sha256': 'a' * 64}
        f_picks_changed = {'primary': '1-1', 'top3': ['1-1', '1-0', '2-0'], 'wdl': 'home', 'total_direction': 'under',
                           'line': 2.5, 'matrix_sha256': 'a' * 64}  # Top1 changed, Top3 set unchanged!
        g_picks_changed = {'primary': '1-0', 'top3': ['1-0', '0-0', '2-1'], 'wdl': 'home', 'total_direction': 'under',
                           'line': 2.5, 'matrix_sha256': 'b' * 64}  # Top1 unchanged, Top3 set changed!
        e_picks_changed = {'primary': '1-0', 'top3': ['1-0', '1-1', '2-0'], 'wdl': 'draw', 'total_direction': 'under',
                           'line': 2.5, 'matrix_sha256': 'a' * 64}  # WDL changed, Top1 & Top3 unchanged!

        result_1 = {'state': 'SETTLED', 'actual_score': '1-1', 'actual_wdl': 'draw', 'actual_total_goals': 2}
        result_2 = {'state': 'SETTLED', 'actual_score': '1-0', 'actual_wdl': 'home', 'actual_total_goals': 1}

        def _make_match(mid, res, f_p, g_p, e_p):
            arms = {}
            for name in candidate_arm_review.ARM_IDS:
                picks = base_picks
                if name == TOP1_RERANK_ARM:
                    picks = f_p
                elif name == TOP3_EXPANSION_ARM:
                    picks = g_p
                elif name == DRAW_AWARE_ARM:
                    picks = e_p
                arms[name] = {
                    'status': 'AVAILABLE',
                    'reason': None,
                    'picks': picks,
                    'metrics': candidate_arm_review._settle_metrics(
                        base_picks, picks, res, freeze_archive_review.settle_asian_total,
                    ),
                }
            return {
                'match_id': mid,
                'qualified_model': True,
                'forward_pairable': True,
                'high_scoring_alert_level': 'none',
                'status': 'AVAILABLE',
                'model_status': 'AVAILABLE',
                'result': res,
                'arms': arms,
            }

        matches = [
            _make_match('espn:1', result_1, f_picks_changed, g_picks_changed, e_picks_changed),
            _make_match('espn:2', result_2, base_picks, base_picks, base_picks),
        ]
        cohort = candidate_arm_review._cohort_summary(matches, 2, freeze_archive_review._safe_rate)
        arms = cohort['arms']

        # F_top1_rerank: 1/2 Top1 changed (50%), 0/2 Top3 set changed (0%), 1 gained on Top1!
        f_arm = arms[TOP1_RERANK_ARM]
        self.assertEqual(f_arm['changed_top1_count'], 1)
        self.assertAlmostEqual(f_arm['changed_top1_rate'], 0.5)
        self.assertEqual(f_arm['changed_top3_set_count'], 0)
        self.assertAlmostEqual(f_arm['changed_top3_set_rate'], 0.0)
        self.assertEqual(f_arm['metrics']['top1']['changed_count'], 1)
        self.assertAlmostEqual(f_arm['metrics']['top1']['changed_rate'], 0.5)
        self.assertEqual(f_arm['metrics']['top1']['gained_count'], 1)
        self.assertEqual(f_arm['metrics']['top1']['lost_count'], 0)
        self.assertEqual(f_arm['metrics']['top1']['net_gain'], 1)
        self.assertEqual(f_arm['metrics']['top3']['changed_count'], 0)

        # G_top3_matrix_expansion: 0/2 Top1 changed, 1/2 Top3 set changed (50%), 1 lost on Top3 (dropped 1-1)!
        g_arm = arms[TOP3_EXPANSION_ARM]
        self.assertEqual(g_arm['changed_top1_count'], 0)
        self.assertEqual(g_arm['changed_top3_set_count'], 1)
        self.assertAlmostEqual(g_arm['changed_top3_set_rate'], 0.5)
        self.assertEqual(g_arm['metrics']['top1']['changed_count'], 0)
        self.assertEqual(g_arm['metrics']['top3']['changed_count'], 1)
        self.assertAlmostEqual(g_arm['metrics']['top3']['changed_rate'], 0.5)
        self.assertEqual(g_arm['metrics']['top3']['lost_count'], 1)
        self.assertEqual(g_arm['metrics']['top3']['net_gain'], -1)

        # E_draw_aware_wdl: 1/2 WDL changed (50%), 1 gained on WDL!
        e_arm = arms[DRAW_AWARE_ARM]
        self.assertEqual(e_arm['changed_wdl_count'], 1)
        self.assertAlmostEqual(e_arm['changed_wdl_rate'], 0.5)
        self.assertEqual(e_arm['metrics']['wdl']['changed_count'], 1)
        self.assertAlmostEqual(e_arm['metrics']['wdl']['changed_rate'], 0.5)
        self.assertEqual(e_arm['metrics']['wdl']['gained_count'], 1)
        self.assertEqual(e_arm['metrics']['wdl']['net_gain'], 1)

        # Markdown rendering contains both the arm-level change-rate audit table and per-metric change column
        section = {
            'batch_count': 2,
            'cohorts': {
                'full_batch': cohort,
                'low_mid': cohort,
                'high': candidate_arm_review._cohort_summary([], 2, freeze_archive_review._safe_rate),
                'unknown': candidate_arm_review._cohort_summary([], 2, freeze_archive_review._safe_rate),
            },
        }
        md = '\n'.join(candidate_arm_review.candidate_arms_markdown(section, freeze_archive_review._fmt_pct))
        self.assertIn('有效覆盖率（分组 / 全批）', md)
        self.assertIn('Top1 改单', md)
        self.assertIn('Top3 集合改单', md)
        self.assertIn('改单（场次 / 率）', md)
        self.assertIn('1/2（50.0%）', md)

    def test_predict_active_stderr_appends_score_selectivity_line_and_keeps_stdout_clean(self):
        output = {
            'match_id': 'espn:990301',
            'market_quality_tier': 'tier1_sharp_consensus',
            'candidate_arms': {'arms': {}},
            'match_alerts': {
                'status': 'AVAILABLE',
                'score_selectivity': {
                    'status': 'AVAILABLE',
                    'selective_score_tier': SELECTIVE_TIER_POOL,
                    'matrix_shannon_entropy': 2.81234,
                    'top3_cumulative_prob': 0.34567,
                    'total_goals_std': 1.54321,
                    'score_regime': 'low_total',
                    'reasons': ['tier1_sharp_consensus', 'low_entropy', 'high_top3_mass', 'low_total_goals_std'],
                },
            },
        }
        before = deepcopy(output)
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / 'fixture.json'
            out = Path(tmp) / 'pred.json'
            src.write_text('{}', encoding='utf-8')
            argv = ['predict_active.py', str(src), '--out', str(out)]
            with (patch.object(sys, 'argv', argv),
                  patch.object(predict_active, 'run', return_value=output),
                  patch.object(predict_active, 'publish'),
                  redirect_stdout(io.StringIO()) as stdout,
                  redirect_stderr(io.StringIO()) as stderr):
                predict_active.main()

        self.assertEqual(output, before)
        self.assertEqual(stdout.getvalue(), f'{out}\n')
        err = stderr.getvalue()
        self.assertIn(
            '[score selectivity] tier=SELECTIVE_SCORE_POOL entropy=2.8123 top3_cum_prob=0.3457 '
            'total_goals_std=1.5432 regime=low_total '
            'reasons=tier1_sharp_consensus,low_entropy,high_top3_mass,low_total_goals_std',
            err,
        )
        # Ensure stderr line does not introduce an extra ' status=' line matching shadow-arm status parser
        sel_lines = [line for line in err.splitlines() if line.startswith('[score selectivity]')]
        self.assertEqual(len(sel_lines), 1)
        self.assertNotIn(' status=', sel_lines[0])


if __name__ == '__main__':
    unittest.main()
