"""Offline unit tests for PR-E read-only F_top1_rerank shadow arm."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
import unittest

import numpy as np

from runtime import prediction_service
from runtime.research.candidate_arms import (
    ARM_IDS, BASELINE_ARM, TOP1_RERANK_ARM, TOP3_EXPANSION_ARM, build_candidate_arms,
)
from runtime.research.test_candidate_arm_review import _fixture as _live_certified_fixture
from runtime.research.top1_rerank import (
    APPROVED_RERANK_PARAM_PROFILES,
    CORRECT_SCORE_MAX_DISPERSION,
    MIN_BOOKMAKER_COUNT,
    MIN_RERANK_LOG_MARGIN,
    SIGNAL_TILT_CAP,
    _bookmaker_family,
    rerank_top1_candidates,
)
from runtime.sharp_consensus_kernel import SHAPE


def _synthetic_matrix():
    """Return a clean C1 matrix whose top3 are ['1-0', '2-1', '1-1'] with 1-0 narrowly ahead of 2-1."""
    matrix = np.full(SHAPE, 1e-4, dtype=float)
    matrix[1, 0] = 0.145  # primary s0: BTTS=No, goals=1
    matrix[2, 1] = 0.132  # alt s1: BTTS=Yes, goals=3 (log ratio vs s0 ~ -0.094)
    matrix[1, 1] = 0.120  # alt s2: BTTS=Yes, goals=2
    matrix[2, 0] = 0.095  # BTTS=No, goals=2
    matrix[0, 0] = 0.090  # BTTS=No, goals=0
    matrix[0, 1] = 0.085  # BTTS=No, goals=1
    matrix[3, 0] = 0.060  # BTTS=No, goals=3
    matrix[0, 2] = 0.045  # BTTS=No, goals=2
    matrix[2, 2] = 0.040  # BTTS=Yes, goals=4
    matrix /= matrix.sum()
    return matrix


def _odds_capture(fixture, event_payload, *, markets='btts,alternate_totals', captured_at=None):
    raw = json.dumps(event_payload, sort_keys=True)
    sha = hashlib.sha256(raw.encode('utf-8')).hexdigest()
    eid = event_payload['id']
    sport = event_payload['sport_key']
    cap_time = captured_at or fixture['total_quote']['query_time']
    return {
        'url': f'https://api.the-odds-api.com/v4/sports/{sport}/events/{eid}/odds?markets={markets}&oddsFormat=decimal',
        'sha256': sha,
        'payload': raw,
        'provider_match_id': eid,
        'requested_at': cap_time,
        'captured_at': cap_time,
        'http_status': 200,
        'status': 'OK',
    }


class Top1RerankUnitTests(unittest.TestCase):
    def test_btts_and_alternate_totals_promote_alternative_preserving_top3_set_and_order(self):
        matrix = _synthetic_matrix()
        top3 = ['1-0', '2-1', '1-1']
        # Strong high-scoring + BTTS=Yes dual-book market vs low-scoring C1 matrix:
        # Each signal contributes at most 0.25 in either direction.
        score_features = {
            'btts': {
                'status': 'AVAILABLE',
                'reason': None,
                'source_provider': 'the-odds-api',
                'p_yes': 0.72,
                'p_no': 0.28,
                'qualified_book_count': 2,
                'sharp_book_count': 2,
                'lag_minutes': {'min': 2.0, 'median': 2.5, 'max': 3.0},
                'quotes': [
                    {'bookmaker': 'pinnacle', 'p_yes': 0.71, 'p_no': 0.29, 'source_sha256': 'a' * 64},
                    {'bookmaker': 'betfair_ex_uk', 'p_yes': 0.73, 'p_no': 0.27, 'source_sha256': 'a' * 64},
                ],
            },
            'alternate_totals': {
                'status': 'AVAILABLE',
                'reason': None,
                'source_provider': 'the-odds-api',
                'qualified_book_count': 2,
                'sharp_book_count': 2,
                'monotonicity_ok': True,
                'bilateral_line_count': 2,
                'lag_minutes': {'min': 2.0, 'median': 2.5, 'max': 3.0},
                'lines': [
                    {'line': 1.5, 'p_over': 0.88, 'p_under': 0.12, 'book_count': 2, 'books': ['betfair_ex_uk', 'pinnacle']},
                    {'line': 2.5, 'p_over': 0.68, 'p_under': 0.32, 'book_count': 2, 'books': ['betfair_ex_uk', 'pinnacle']},
                ],
                'quotes': [
                    {'bookmaker': 'pinnacle', 'line': 1.5, 'p_over': 0.87, 'p_under': 0.13, 'source_sha256': 'a' * 64},
                    {'bookmaker': 'betfair_ex_uk', 'line': 1.5, 'p_over': 0.89, 'p_under': 0.11, 'source_sha256': 'a' * 64},
                    {'bookmaker': 'pinnacle', 'line': 2.5, 'p_over': 0.67, 'p_under': 0.33, 'source_sha256': 'a' * 64},
                    {'bookmaker': 'betfair_ex_uk', 'line': 2.5, 'p_over': 0.69, 'p_under': 0.31, 'source_sha256': 'a' * 64},
                ],
            },
            'correct_score': {'status': 'UNAVAILABLE', 'reason': 'NOT_REQUESTED', 'book_count': 0},
        }
        res = rerank_top1_candidates(matrix, top3, score_features)
        self.assertTrue(res['eligible'])
        self.assertTrue(res['rerank_applied'])
        self.assertTrue(res['changed_primary'])
        self.assertEqual(res['primary'], '2-1')
        self.assertEqual(res['top3'], ['2-1', '1-0', '1-1'])
        self.assertEqual(set(res['top3']), set(top3))
        self.assertEqual(res['signals_used'], ['alternate_totals', 'btts'])
        self.assertEqual(res['skipped_signals'], {'correct_score': 'NOT_REQUESTED'})
        self.assertGreaterEqual(res['best_alternative_margin'], MIN_RERANK_LOG_MARGIN)
        # Every candidate score audit entry has bounded tilts within [-0.25, +0.25]
        self.assertEqual([c['score'] for c in res['candidate_scores']], top3)
        for entry in res['candidate_scores']:
            for tilt in entry['signal_tilts'].values():
                self.assertGreaterEqual(tilt, -SIGNAL_TILT_CAP - 1e-9)
                self.assertLessEqual(tilt, SIGNAL_TILT_CAP + 1e-9)

    def test_mild_signal_promotes_under_new_defaults_but_not_legacy_profile(self):
        matrix = _synthetic_matrix()
        top3 = ['1-0', '2-1', '1-1']
        # Three percentage points of BTTS support narrowly overcome the C1 gap.
        h, a = np.indices(matrix.shape)
        c1_yes = float(np.sum(matrix[(h >= 1) & (a >= 1)]))
        mild_yes = min(0.95, c1_yes + 0.03)
        score_features = {
            'btts': {
                'status': 'AVAILABLE',
                'reason': None,
                'source_provider': 'the-odds-api',
                'p_yes': mild_yes,
                'p_no': 1.0 - mild_yes,
                'qualified_book_count': 2,
                'sharp_book_count': 2,
                'quotes': [
                    {'bookmaker': 'pinnacle', 'p_yes': mild_yes, 'p_no': 1.0 - mild_yes},
                    {'bookmaker': 'betfair_ex_uk', 'p_yes': mild_yes, 'p_no': 1.0 - mild_yes},
                ],
            },
            'alternate_totals': {'status': 'UNAVAILABLE', 'reason': 'NOT_REQUESTED'},
            'correct_score': {'status': 'UNAVAILABLE', 'reason': 'NOT_REQUESTED'},
        }
        self.assertEqual(APPROVED_RERANK_PARAM_PROFILES, {(0.50, 0.05, 0.25), (1.00, 0.00, 0.25)})
        current = rerank_top1_candidates(matrix, top3, score_features)
        self.assertEqual(current, rerank_top1_candidates(
            matrix, top3, score_features, signal_weight=1.00, min_rerank_log_margin=0.00, signal_tilt_cap=0.25,
        ))
        self.assertTrue(current['rerank_applied'])
        self.assertEqual(current['top3'], ['2-1', '1-0', '1-1'])
        self.assertGreater(current['best_alternative_margin'], 0.0)
        self.assertLess(current['best_alternative_margin'], 0.05)

        legacy = rerank_top1_candidates(
            matrix, top3, score_features, signal_weight=0.50, min_rerank_log_margin=0.05, signal_tilt_cap=0.25,
        )
        self.assertTrue(legacy['eligible'])
        self.assertFalse(legacy['rerank_applied'])
        self.assertFalse(legacy['changed_primary'])
        self.assertEqual(legacy['primary'], '1-0')
        self.assertEqual(legacy['top3'], ['1-0', '2-1', '1-1'])
        self.assertLess(legacy['best_alternative_margin'], 0.05)
        self.assertFalse(rerank_top1_candidates(matrix, top3, score_features, min_rerank_log_margin=0.05)['rerank_applied'])
        capped = rerank_top1_candidates(matrix, top3, score_features, signal_tilt_cap=0.01)
        self.assertEqual(capped['candidate_scores'][1]['signal_tilts']['btts'], 0.01)
        self.assertFalse(capped['rerank_applied'])

    def test_single_bookmaker_stale_over_60m_and_monotonicity_violation_fallback(self):
        matrix = _synthetic_matrix()
        top3 = ['1-0', '2-1', '1-1']

        # 1) Single bookmaker only -> INSUFFICIENT_BOOKMAKERS fallback
        one_book = {
            'btts': {
                'status': 'AVAILABLE', 'reason': None, 'p_yes': 0.72, 'p_no': 0.28,
                'qualified_book_count': 1,
                'quotes': [{'bookmaker': 'pinnacle', 'p_yes': 0.72, 'p_no': 0.28}],
            },
            'alternate_totals': {
                'status': 'AVAILABLE', 'reason': None, 'qualified_book_count': 1, 'monotonicity_ok': True,
                'lines': [{'line': 2.5, 'p_over': 0.70, 'p_under': 0.30, 'book_count': 1}],
            },
            'correct_score': {'status': 'UNAVAILABLE', 'reason': 'NOT_REQUESTED', 'book_count': 0},
        }
        res_one = rerank_top1_candidates(matrix, top3, one_book)
        self.assertFalse(res_one['eligible'])
        self.assertEqual(res_one['reason'], 'INSUFFICIENT_BOOKMAKERS')
        self.assertEqual(res_one['signals_used'], [])

        # 2) All stale > 60m -> STALE_OVER_60M fallback
        stale = {
            'btts': {'status': 'UNAVAILABLE', 'reason': 'STALE_OVER_60M', 'qualified_book_count': 0},
            'alternate_totals': {'status': 'UNAVAILABLE', 'reason': 'STALE_OVER_60M', 'qualified_book_count': 0},
            'correct_score': {'status': 'UNAVAILABLE', 'reason': 'STALE_OVER_60M', 'book_count': 0},
        }
        res_stale = rerank_top1_candidates(matrix, top3, stale)
        self.assertFalse(res_stale['eligible'])
        self.assertEqual(res_stale['reason'], 'STALE_OVER_60M')

        # 3) Monotonicity violation on alternate_totals -> MONOTONICITY_VIOLATION fallback
        mono_bad = {
            'btts': {'status': 'UNAVAILABLE', 'reason': 'NOT_REQUESTED', 'qualified_book_count': 0},
            'alternate_totals': {
                'status': 'AVAILABLE', 'reason': None, 'qualified_book_count': 2, 'monotonicity_ok': False,
                'lines': [{'line': 2.5, 'p_over': 0.60, 'p_under': 0.40, 'book_count': 2}],
            },
            'correct_score': {'status': 'UNAVAILABLE', 'reason': 'NOT_REQUESTED', 'book_count': 0},
        }
        res_mono = rerank_top1_candidates(matrix, top3, mono_bad)
        self.assertFalse(res_mono['eligible'])
        self.assertEqual(res_mono['reason'], 'MONOTONICITY_VIOLATION')

    def test_correct_score_relative_median_promotes_and_high_dispersion_skips(self):
        matrix = _synthetic_matrix()
        # Narrow gap: P(2-1) = 0.96 * P(1-0) -> base_log diff = -0.0408.
        matrix[2, 1] = matrix[1, 0] * 0.96
        matrix /= matrix.sum()
        top3 = ['1-0', '2-1', '1-1']

        # 1) Dual agreeing sharp books favor 2:1 heavily over 1:0 (odd(1:0)=9.0 vs odd(2:1)=6.0 -> log ratio +0.405)
        agreeing_cs = {
            'btts': {'status': 'UNAVAILABLE', 'reason': 'NOT_REQUESTED'},
            'alternate_totals': {'status': 'UNAVAILABLE', 'reason': 'NOT_REQUESTED'},
            'correct_score': {
                'status': 'AVAILABLE',
                'reason': None,
                'source_provider': 'api-football',
                'book_count': 2,
                'sharp_book_count': 2,
                'shared_cell_count': 3,
                'median_inverse_odds_sum': 1.12,
                'book_cell_odds': {
                    'pinnacle': {'quoted_at': '2026-12-20T18:50:00+00:00', 'cells': {'1:0': 9.0, '2:1': 6.0, '1:1': 8.5}},
                    'bet365': {'quoted_at': '2026-12-20T18:50:00+00:00', 'cells': {'1:0': 8.8, '2:1': 6.1, '1:1': 8.4}},
                },
            },
        }
        res_ok = rerank_top1_candidates(matrix, top3, agreeing_cs)
        self.assertTrue(res_ok['eligible'])
        self.assertEqual(res_ok['signals_used'], ['correct_score'])
        self.assertTrue(res_ok['rerank_applied'])
        self.assertTrue(res_ok['changed_primary'])
        self.assertEqual(res_ok['primary'], '2-1')
        self.assertEqual(res_ok['top3'], ['2-1', '1-0', '1-1'])

        # 2) High bookmaker dispersion (> CORRECT_SCORE_MAX_DISPERSION) skips correct_score for that candidate
        divergent_cs = deepcopy(agreeing_cs)
        divergent_cs['correct_score']['book_cell_odds'] = {
            # Pinnacle strongly favors 2:1 over 1:0 (log(10/5) = +0.693);
            # Bet365 strongly favors 1:0 over 2:1 (log(5/10) = -0.693); spread = 1.386 >> 0.35!
            'pinnacle': {'quoted_at': '2026-12-20T18:50:00+00:00', 'cells': {'1:0': 10.0, '2:1': 5.0}},
            'bet365': {'quoted_at': '2026-12-20T18:50:00+00:00', 'cells': {'1:0': 5.0, '2:1': 10.0}},
        }
        res_div = rerank_top1_candidates(matrix, top3, divergent_cs)
        self.assertFalse(res_div['eligible'])
        self.assertEqual(res_div['reason'], 'HIGH_BOOKMAKER_DISPERSION')
        self.assertEqual(res_div['skipped_signals']['correct_score'], 'HIGH_BOOKMAKER_DISPERSION')
        cs_detail = res_div['evidence']['signal_details']['correct_score']['per_candidate']['2-1']
        self.assertEqual(cs_detail['reason'], 'HIGH_BOOKMAKER_DISPERSION')
        self.assertGreater(cs_detail['dispersion'], CORRECT_SCORE_MAX_DISPERSION)

    def test_end_to_end_prediction_service_active_output_unchanged_when_f_top1_rerank_changes_primary(self):
        # Use certified live fixture, then inject strong orthogonal dual-book btts + alternate_totals
        # that trigger F_top1_rerank promotion without altering any active Sharp output or arms A-E.
        base = _live_certified_fixture(
            'espn:950001', line=2.5,
            h2h={'home': 1.92, 'draw': 3.55, 'away': 4.15},
        )
        out_base = prediction_service.run(base)
        self.assertEqual(out_base['status'], 'AVAILABLE')
        base_top3 = out_base['decoupled_top3']
        s0 = base_top3[0]
        h0, a0 = map(int, s0.split('-'))
        s0_btts = (h0 >= 1 and a0 >= 1)
        # Push market strongly opposite to s0's BTTS & total goals direction so an alternative promotes!
        yes_odd, no_odd = (3.40, 1.32) if s0_btts else (1.30, 3.60)
        over_odd, under_odd = (3.30, 1.34) if (h0 + a0) >= 2 else (1.32, 3.45)

        ev_id = base['market_snapshots'][0]['provider_match_id']
        q_time = base['market_snapshots'][0]['quoted_at']
        extra_ev = {
            'id': ev_id,
            'sport_key': 'soccer_epl',
            'home_team': base['home'],
            'away_team': base['away'],
            'commence_time': base['kickoff_at'],
            'bookmakers': [
                {
                    'key': 'pinnacle',
                    'markets': [
                        {'key': 'btts', 'last_update': q_time, 'outcomes': [
                            {'name': 'Yes', 'price': yes_odd}, {'name': 'No', 'price': no_odd},
                        ]},
                        {'key': 'alternate_totals', 'last_update': q_time, 'outcomes': [
                            {'name': 'Over', 'point': 1.5, 'price': over_odd},
                            {'name': 'Under', 'point': 1.5, 'price': under_odd},
                            {'name': 'Over', 'point': 2.5, 'price': over_odd},
                            {'name': 'Under', 'point': 2.5, 'price': under_odd},
                        ]},
                    ],
                },
                {
                    'key': 'betfair_ex_uk',
                    'markets': [
                        {'key': 'btts', 'last_update': q_time, 'outcomes': [
                            {'name': 'Yes', 'price': yes_odd + 0.02}, {'name': 'No', 'price': no_odd + 0.02},
                        ]},
                        {'key': 'alternate_totals', 'last_update': q_time, 'outcomes': [
                            {'name': 'Over', 'point': 1.5, 'price': over_odd + 0.02},
                            {'name': 'Under', 'point': 1.5, 'price': under_odd + 0.02},
                            {'name': 'Over', 'point': 2.5, 'price': over_odd + 0.02},
                            {'name': 'Under', 'point': 2.5, 'price': under_odd + 0.02},
                        ]},
                    ],
                },
            ],
        }
        enriched = deepcopy(base)
        enriched['candidate_market_captures'] = [_odds_capture(base, extra_ev)]
        out_enriched = prediction_service.run(enriched)

        # Active model fields MUST be 100% invariant
        for field in (
            'status', 'primary', 'primary_probability', 'top3', 'decoupled_top3',
            'wdl', 'wdl_probabilities', 'full_win_total', 'matrix_hash',
            'consensus_matrix_sha256', 'kernel_matrix_sha256', 'match_alerts',
        ):
            self.assertEqual(out_enriched[field], out_base[field], field)

        # All existing arms A-E keep identical picks, statuses, and probabilities
        pick_fields = (
            'status', 'reason', 'primary', 'top3', 'wdl', 'total_direction',
            'matrix_sha256', 'direction_matrix_sha256', 'wdl_probabilities', 'total_settlements', 'line',
        )
        for arm_id in ARM_IDS:
            if arm_id in ('C_TT', 'C_AH'):
                for k in pick_fields:
                    self.assertEqual(
                        out_enriched['candidate_arms']['arms'][arm_id][k],
                        out_base['candidate_arms']['arms'][arm_id][k],
                        (arm_id, k),
                    )
            elif arm_id not in (TOP1_RERANK_ARM, TOP3_EXPANSION_ARM):
                self.assertEqual(
                    out_enriched['candidate_arms']['arms'][arm_id],
                    out_base['candidate_arms']['arms'][arm_id],
                    arm_id,
                )

        # F_top1_rerank is AVAILABLE, preserves top3 set & directions, and promotes an alternative
        f_arm = out_enriched['candidate_arms']['arms'][TOP1_RERANK_ARM]
        a_arm = out_enriched['candidate_arms']['arms'][BASELINE_ARM]
        self.assertEqual(f_arm['status'], 'AVAILABLE')
        self.assertEqual((f_arm['signal_weight'], f_arm['min_rerank_log_margin'], f_arm['signal_tilt_cap']),
                         (1.00, 0.00, 0.25))
        self.assertEqual(out_enriched['candidate_arms']['arms'][TOP3_EXPANSION_ARM]['signal_weight'], 0.50)
        self.assertEqual(f_arm['matrix_basis'], 'C1')
        self.assertEqual(f_arm['matrix_sha256'], a_arm['matrix_sha256'])
        self.assertEqual(f_arm['direction_matrix_sha256'], a_arm['direction_matrix_sha256'])
        self.assertEqual(set(f_arm['top3']), set(a_arm['top3']))
        self.assertEqual(f_arm['primary'], f_arm['top3'][0])
        self.assertEqual(f_arm['wdl'], a_arm['wdl'])
        self.assertEqual(f_arm['total_direction'], a_arm['total_direction'])
        self.assertEqual(f_arm['wdl_probabilities'], a_arm['wdl_probabilities'])
        self.assertEqual(f_arm['total_settlements'], a_arm['total_settlements'])
        self.assertTrue(f_arm['rerank_applied'])
        self.assertTrue(f_arm['changed_primary'])
        self.assertNotEqual(f_arm['primary'], a_arm['primary'])
        self.assertEqual(f_arm['signals_used'], ['alternate_totals', 'btts'])

        # Base fixture without score markets falls back cleanly
        f_base = out_base['candidate_arms']['arms'][TOP1_RERANK_ARM]
        self.assertEqual(f_base['status'], 'FALLBACK')
        self.assertEqual(f_base['fallback_arm'], BASELINE_ARM)
        self.assertEqual(f_base['reason'], 'NO_ELIGIBLE_SCORE_MARKET_SIGNALS')

    def test_single_family_multi_channel_rejected_and_dual_independent_families_accepted(self):
        # 1) Verify _bookmaker_family collapses sharp & regional channels to one family
        for bk in ('betfair', 'betfair_ex_uk', 'betfair_ex_eu', 'betfair_sb_uk', 'Betfair Exchange'):
            self.assertEqual(_bookmaker_family(bk), 'betfair', bk)
        self.assertEqual(_bookmaker_family('unibet_uk'), 'unibet')
        self.assertEqual(_bookmaker_family('unibet_eu'), 'unibet')
        self.assertEqual(_bookmaker_family('williamhill_us'), 'williamhill')
        self.assertEqual(_bookmaker_family('pinnacle'), 'pinnacle')

        # 2) End-to-end: betfair_ex_uk + betfair_ex_eu ONLY (same Betfair family) MUST FALLBACK
        base = _live_certified_fixture(
            'espn:950002', line=2.5,
            h2h={'home': 1.92, 'draw': 3.55, 'away': 4.15},
        )
        out_base = prediction_service.run(base)
        s0 = out_base['decoupled_top3'][0]
        h0, a0 = map(int, s0.split('-'))
        s0_btts = (h0 >= 1 and a0 >= 1)
        yes_odd, no_odd = (3.40, 1.32) if s0_btts else (1.30, 3.60)
        over_odd, under_odd = (3.30, 1.34) if (h0 + a0) >= 2 else (1.32, 3.45)

        ev_id = base['market_snapshots'][0]['provider_match_id']
        q_time = base['market_snapshots'][0]['quoted_at']

        def _make_two_book_fixture(book_a, book_b):
            ev = {
                'id': ev_id, 'sport_key': 'soccer_epl',
                'home_team': base['home'], 'away_team': base['away'],
                'commence_time': base['kickoff_at'],
                'bookmakers': [
                    {
                        'key': book_a,
                        'markets': [
                            {'key': 'btts', 'last_update': q_time, 'outcomes': [
                                {'name': 'Yes', 'price': yes_odd}, {'name': 'No', 'price': no_odd},
                            ]},
                            {'key': 'alternate_totals', 'last_update': q_time, 'outcomes': [
                                {'name': 'Over', 'point': 1.5, 'price': over_odd},
                                {'name': 'Under', 'point': 1.5, 'price': under_odd},
                                {'name': 'Over', 'point': 2.5, 'price': over_odd},
                                {'name': 'Under', 'point': 2.5, 'price': under_odd},
                            ]},
                        ],
                    },
                    {
                        'key': book_b,
                        'markets': [
                            {'key': 'btts', 'last_update': q_time, 'outcomes': [
                                {'name': 'Yes', 'price': yes_odd + 0.02}, {'name': 'No', 'price': no_odd + 0.02},
                            ]},
                            {'key': 'alternate_totals', 'last_update': q_time, 'outcomes': [
                                {'name': 'Over', 'point': 1.5, 'price': over_odd + 0.02},
                                {'name': 'Under', 'point': 1.5, 'price': under_odd + 0.02},
                                {'name': 'Over', 'point': 2.5, 'price': over_odd + 0.02},
                                {'name': 'Under', 'point': 2.5, 'price': under_odd + 0.02},
                            ]},
                        ],
                    },
                ],
            }
            fx = deepcopy(base)
            fx['candidate_market_captures'] = [_odds_capture(base, ev)]
            return fx

        # Same-family channels (betfair_ex_uk + betfair_ex_eu, or unibet_uk + unibet_eu) MUST FALLBACK
        for bk_a, bk_b in (('betfair_ex_uk', 'betfair_ex_eu'), ('unibet_uk', 'unibet_eu')):
            with self.subTest(same_family=(bk_a, bk_b)):
                out_same = prediction_service.run(_make_two_book_fixture(bk_a, bk_b))
                f_same = out_same['candidate_arms']['arms'][TOP1_RERANK_ARM]
                self.assertEqual(f_same['status'], 'FALLBACK')
                self.assertEqual(f_same['reason'], 'INSUFFICIENT_BOOKMAKERS')
                self.assertEqual(f_same['fallback_arm'], BASELINE_ARM)
                self.assertEqual(f_same['primary'], out_base['primary'])

        # Dual independent families (pinnacle + betfair_ex_uk) MUST pass and apply rerank
        out_dual = prediction_service.run(_make_two_book_fixture('pinnacle', 'betfair_ex_uk'))
        f_dual = out_dual['candidate_arms']['arms'][TOP1_RERANK_ARM]
        self.assertEqual(f_dual['status'], 'AVAILABLE')
        self.assertEqual(f_dual['signals_used'], ['alternate_totals', 'btts'])
        self.assertTrue(f_dual['rerank_applied'])
        self.assertNotEqual(f_dual['primary'], out_base['primary'])

        # 3) correct_score single-family (betfair_ex_uk + betfair_ex_eu) rejected;
        #    multi-channel Betfair + Pinnacle collapses Betfair to 1 family before dispersion/median.
        matrix = _synthetic_matrix()
        matrix[2, 1] = matrix[1, 0] * 0.96
        matrix /= matrix.sum()
        top3 = ['1-0', '2-1', '1-1']
        cs_single_fam = {
            'btts': {'status': 'UNAVAILABLE', 'reason': 'NOT_REQUESTED'},
            'alternate_totals': {'status': 'UNAVAILABLE', 'reason': 'NOT_REQUESTED'},
            'correct_score': {
                'status': 'AVAILABLE', 'reason': None, 'book_count': 2,
                'book_cell_odds': {
                    'betfair_ex_uk': {'quoted_at': '2026-12-20T18:50:00+00:00', 'cells': {'1:0': 9.0, '2:1': 6.0}},
                    'betfair_ex_eu': {'quoted_at': '2026-12-20T18:50:00+00:00', 'cells': {'1:0': 9.1, '2:1': 6.1}},
                },
            },
        }
        res_cs_single = rerank_top1_candidates(matrix, top3, cs_single_fam)
        self.assertFalse(res_cs_single['eligible'])
        self.assertEqual(res_cs_single['reason'], 'INSUFFICIENT_BOOKMAKERS')

        cs_multi_bf_plus_pin = deepcopy(cs_single_fam)
        cs_multi_bf_plus_pin['correct_score']['book_count'] = 3
        cs_multi_bf_plus_pin['correct_score']['book_cell_odds']['pinnacle'] = {
            'quoted_at': '2026-12-20T18:50:00+00:00', 'cells': {'1:0': 8.9, '2:1': 6.0},
        }
        res_cs_dual = rerank_top1_candidates(matrix, top3, cs_multi_bf_plus_pin)
        self.assertTrue(res_cs_dual['eligible'])
        self.assertEqual(res_cs_dual['signals_used'], ['correct_score'])
        cs_cand = res_cs_dual['evidence']['signal_details']['correct_score']['per_candidate']['2-1']
        self.assertEqual(cs_cand['bookmaker_family_count'], 2)
        self.assertEqual(cs_cand['bookmaker_families'], ['betfair', 'pinnacle'])

    def test_alternate_totals_per_line_family_gating_excludes_single_family_lines(self):
        matrix = _synthetic_matrix()
        top3 = ['1-0', '2-1', '1-1']

        # Line 1.5 has ONLY betfair_ex_uk + betfair_ex_eu (same family 'betfair') with extreme opposite odds (p_over=0.05)
        # Line 2.5 has pinnacle + betfair_ex_uk (2 independent families) with strong high-scoring odds (p_over=0.72)
        mixed_alt = {
            'btts': {'status': 'UNAVAILABLE', 'reason': 'NOT_REQUESTED'},
            'correct_score': {'status': 'UNAVAILABLE', 'reason': 'NOT_REQUESTED'},
            'alternate_totals': {
                'status': 'AVAILABLE',
                'reason': None,
                'source_provider': 'the-odds-api',
                'qualified_book_count': 3,
                'sharp_book_count': 2,
                'monotonicity_ok': True,
                'bilateral_line_count': 2,
                'lines': [
                    {'line': 1.5, 'p_over': 0.05, 'p_under': 0.95, 'book_count': 2,
                     'books': ['betfair_ex_eu', 'betfair_ex_uk']},
                    {'line': 2.5, 'p_over': 0.72, 'p_under': 0.28, 'book_count': 2,
                     'books': ['betfair_ex_uk', 'pinnacle']},
                ],
                'quotes': [
                    {'bookmaker': 'betfair_ex_uk', 'line': 1.5, 'p_over': 0.05, 'p_under': 0.95},
                    {'bookmaker': 'betfair_ex_eu', 'line': 1.5, 'p_over': 0.05, 'p_under': 0.95},
                    {'bookmaker': 'pinnacle', 'line': 2.5, 'p_over': 0.71, 'p_under': 0.29},
                    {'bookmaker': 'betfair_ex_uk', 'line': 2.5, 'p_over': 0.73, 'p_under': 0.27},
                ],
            },
        }
        # Control with ONLY line 2.5 (pinnacle + betfair_ex_uk)
        only_25_alt = deepcopy(mixed_alt)
        only_25_alt['alternate_totals']['lines'] = [only_25_alt['alternate_totals']['lines'][1]]
        only_25_alt['alternate_totals']['quotes'] = only_25_alt['alternate_totals']['quotes'][2:]

        res_mixed = rerank_top1_candidates(matrix, top3, mixed_alt)
        res_only_25 = rerank_top1_candidates(matrix, top3, only_25_alt)

        self.assertTrue(res_mixed['eligible'])
        self.assertEqual(res_mixed['signals_used'], ['alternate_totals'])
        alt_detail = res_mixed['evidence']['signal_details']['alternate_totals']
        self.assertEqual(alt_detail['dual_book_lines'], [2.5])
        self.assertEqual(alt_detail['skipped_single_family_lines'], [1.5])
        # Output scores & picks MUST be identical to computing on line 2.5 alone (line 1.5 completely excluded!)
        self.assertEqual(res_mixed['candidate_scores'], res_only_25['candidate_scores'])
        self.assertEqual(res_mixed['primary'], res_only_25['primary'])
        self.assertEqual(res_mixed['top3'], res_only_25['top3'])

    def test_end_to_end_oddspapi_archive_to_prepare_to_f_top1_rerank_without_mutating_baseline(self):
        import tempfile
        from pathlib import Path
        from unittest.mock import MagicMock
        from runtime.automation import oddspapi_correct_score_snapshot as op
        from runtime.automation.test_oddspapi_correct_score_snapshot import _FakeHTTPResponse
        from runtime.research.candidate_archive_inputs import LEAGUE_RUNS, prepare_candidate_fixture
        from runtime.research.score_market_features import score_market_features

        # Build a certified live fixture whose baseline top3 has a narrow gap between s0 and s1
        base = _live_certified_fixture(
            'espn:940888', line=2.5,
            h2h={'home': 2.05, 'draw': 3.45, 'away': 3.85},
        )
        out_base = prediction_service.run(base)
        self.assertEqual(out_base['status'], 'AVAILABLE')
        s0, s1, s2 = out_base['top3']
        # Confirm baseline without OddsPapi does NOT use correct_score
        f_base = out_base['candidate_arms']['arms'][TOP1_RERANK_ARM]
        self.assertEqual(f_base['status'], 'FALLBACK')
        self.assertNotIn('correct_score', f_base.get('signals_used') or [])

        # Map s0, s1, s2 to Market 10336 outcomeIds
        score_to_oid = {v: k for k, v in op.MARKET_10336_OUTCOME_MAP.items()}
        oid_s0 = score_to_oid[s0.replace('-', ':')]
        oid_s1 = score_to_oid[s1.replace('-', ':')]
        oid_s2 = score_to_oid[s2.replace('-', ':')]

        # Choose genuine changedAt strictly before captured_at and within 60m of base['cutoff_at']
        cutoff_dt = datetime.fromisoformat(base['cutoff_at'].replace('Z', '+00:00'))
        captured_iso = (cutoff_dt - timedelta(minutes=2)).astimezone(timezone.utc).isoformat()
        changed_iso = (cutoff_dt - timedelta(minutes=8)).astimezone(timezone.utc).isoformat()
        # Construct OddsPapi Market 10336 where BOTH betfair-ex (Back/Lay mid) and pinnacle strongly favor s1 over s0
        raw_oddspapi = {
            'fixtureId': 'id100000940888',
            'sportId': 10,
            'tournamentId': 17,
            'participant1Name': base['home'],
            'participant2Name': base['away'],
            'startTime': base['kickoff_at'],
            'statusId': 0,
            'statusName': 'Pre-Game',
            'hasOdds': True,
            'bookmakerOdds': {
                'betfair-ex': {
                    'bookmakerIsActive': True,
                    'markets': {
                        '10336': {
                            'marketActive': True,
                            'outcomes': {
                                oid_s0: {'players': {'0': {
                                    'active': True, 'changedAt': changed_iso,
                                    'exchangeMeta': {
                                        'availableToBack': [{'price': 11.5, 'size': 200.0}],
                                        'availableToLay': [{'price': 12.0, 'size': 150.0}],
                                        'tradedVolume': 4100.0,
                                    },
                                }}},
                                oid_s1: {'players': {'0': {
                                    'active': True, 'changedAt': changed_iso,
                                    'exchangeMeta': {
                                        'availableToBack': [{'price': 5.4, 'size': 310.0}],
                                        'availableToLay': [{'price': 5.6, 'size': 280.0}],
                                        'tradedVolume': 8900.0,
                                    },
                                }}},
                                oid_s2: {'players': {'0': {
                                    'active': True, 'changedAt': changed_iso,
                                    'exchangeMeta': {
                                        'availableToBack': [{'price': 9.8, 'size': 140.0}],
                                        'availableToLay': [{'price': 10.2, 'size': 120.0}],
                                        'tradedVolume': 2600.0,
                                    },
                                }}},
                            },
                        },
                    },
                },
                'pinnacle': {
                    'bookmakerIsActive': True,
                    'markets': {
                        '10336': {
                            'marketActive': True,
                            'outcomes': {
                                oid_s0: {'players': {'0': {'active': True, 'price': 11.6, 'changedAt': changed_iso}}},
                                oid_s1: {'players': {'0': {'active': True, 'price': 5.5, 'changedAt': changed_iso}}},
                                oid_s2: {'players': {'0': {'active': True, 'price': 9.9, 'changedAt': changed_iso}}},
                            },
                        },
                    },
                },
            },
        }

        with tempfile.TemporaryDirectory() as tmp:
            data_root = Path(tmp) / 'data-repo'
            run_dir = data_root / LEAGUE_RUNS / '20261220-eng.1-oddspapi-cs-live'
            opener = MagicMock()
            opener.open.side_effect = lambda req, timeout=20: _FakeHTTPResponse(
                raw_oddspapi, status=200, url=req.full_url,
                headers={'Content-Encoding': 'gzip'}, compress_gzip=True,
            )
            # 1) Collect via oddspapi_correct_score_snapshot.collect()
            col_res = op.collect(
                run_dir,
                competition='eng.1',
                fixture_ids=['id100000940888'],
                match_ids=[base['match_id']],
                request_interval_seconds=0,
                api_key='TEST_ODDSPAPI_E2E_KEY_123456',
                opener=opener,
            )
            self.assertEqual(col_res['status'], 'VALIDATED')
            # Align captured_at/fetched_at/created_at strictly <= base['cutoff_at'] for deterministic cutoff window
            meta_path = run_dir / 'source-metadata.json'
            meta = json.loads(meta_path.read_text(encoding='utf-8'))
            meta['odds'][0]['requested_at'] = captured_iso
            meta['odds'][0]['captured_at'] = captured_iso
            meta['odds'][0]['fetched_at'] = captured_iso
            meta_path.write_text(json.dumps(meta, indent=2), encoding='utf-8')
            chan_path = run_dir / 'market-channel.json'
            chan = json.loads(chan_path.read_text(encoding='utf-8'))
            chan['created_at'] = captured_iso
            chan_path.write_text(json.dumps(chan, indent=2), encoding='utf-8')

            # 2) Auto-mount via prepare_candidate_fixture()
            prepared = prepare_candidate_fixture(base, data_root)
            self.assertIn('score_market_captures', prepared)
            self.assertEqual(len(prepared['score_market_captures']), 1)

            # 3) Verify score_market_features() extracts OddsPapi correct_score cleanly
            sf = score_market_features(prepared)
            self.assertEqual(sf['correct_score']['status'], 'AVAILABLE')
            self.assertEqual(sf['correct_score']['source_provider'], 'oddspapi')
            self.assertEqual(sf['correct_score']['sharp_families'], ['betfair', 'pinnacle'])

            # 4) Run full prediction_service.run() -> F_top1_rerank uses signals_used=['correct_score']
            out_enriched = prediction_service.run(prepared)
            f_arm = out_enriched['candidate_arms']['arms'][TOP1_RERANK_ARM]
            self.assertEqual(f_arm['status'], 'AVAILABLE')
            self.assertEqual(f_arm['signals_used'], ['correct_score'])
            self.assertEqual(f_arm['evidence']['markets']['correct_score']['source_provider'], 'oddspapi')
            self.assertTrue(f_arm['evidence']['markets']['correct_score'].get('source_sha256s'))
            self.assertTrue(f_arm['evidence']['markets']['correct_score'].get('raw_response_sha256s'))
            self.assertEqual(set(f_arm['top3']), set(out_base['top3']))
            self.assertEqual(f_arm['primary'], f_arm['top3'][0])

            # 5) Active WCPP-SHARP-KERNEL-1 and A_baseline MUST remain 100% unchanged!
            for key in (
                'status', 'primary', 'primary_probability', 'top3', 'wdl', 'wdl_probabilities',
                'full_win_total', 'matrix_hash', 'consensus_matrix_sha256', 'kernel_matrix_sha256',
                'match_alerts',
            ):
                self.assertEqual(out_enriched[key], out_base[key], key)
            self.assertEqual(
                out_enriched['candidate_arms']['arms'][BASELINE_ARM],
                out_base['candidate_arms']['arms'][BASELINE_ARM],
            )


if __name__ == '__main__':
    unittest.main()
