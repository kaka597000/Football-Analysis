"""Offline unit tests for PR-F read-only G_top3_matrix_expansion shadow arm."""
from contextlib import redirect_stdout
from copy import deepcopy
from datetime import datetime, timedelta
import hashlib
import io
import json
import sys
import tempfile
from pathlib import Path
import unittest
from unittest.mock import patch

import numpy as np

from runtime import predict_active, prediction_service
from runtime.quote_contract import digest
from runtime.research import analysis_freeze
from runtime.research.candidate_arms import (
    ARM_IDS,
    BASELINE_ARM,
    TOP1_RERANK_ARM,
    TOP3_EXPANSION_ARM,
    build_candidate_arms,
)
from runtime.research.test_candidate_arm_review import _fixture as _live_certified_fixture
from runtime.research.top3_matrix_expansion import (
    MATRIX_BASIS,
    MIN_BOOKMAKER_COUNT,
    PROJECTION_TOLERANCE,
    SIGNAL_TILT_CAP,
    SIGNAL_WEIGHT,
    build_top3_expansion_arm,
    expand_top3_matrix,
)
from runtime.sharp_consensus_kernel import (
    SHAPE,
    probabilities,
    score_picks,
    sharp_consensus_matrices,
    top_three_scores,
)


def _baseline_from_matrix(matrix, *, line=2.5, total_objective='legacy_net_balance', top3=None):
    picks = score_picks(matrix, line=line, total_objective=total_objective)
    resolved_top3 = list(top3) if top3 is not None else top_three_scores(matrix)
    sha = digest(matrix.tolist())
    return {
        'status': 'AVAILABLE',
        'reason': None,
        'line': float(line),
        'primary': picks['primary'],
        'top3': resolved_top3,
        'wdl': picks['wdl'],
        'total_direction': picks['total']['direction'],
        'matrix_sha256': sha,
        'matrix_basis': 'C1',
        'direction_matrix_sha256': sha,
        'wdl_probabilities': picks['wdl_probabilities'],
        'total_settlements': picks['total']['settlements'],
    }


def _top_k_scores(matrix, k):
    return [
        '%d-%d' % np.unravel_index(idx, matrix.shape)
        for idx in np.argsort(-matrix.ravel(), kind='stable')[:k]
    ]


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


def _dual_family_btts(p_yes, *, books=('pinnacle', 'betfair_ex_uk')):
    p_no = 1.0 - p_yes
    return {
        'status': 'AVAILABLE',
        'reason': None,
        'source_provider': 'the-odds-api',
        'p_yes': p_yes,
        'p_no': p_no,
        'qualified_book_count': len(books),
        'sharp_book_count': len(books),
        'lag_minutes': {'min': 2.0, 'median': 2.5, 'max': 3.0},
        'quotes': [
            {'bookmaker': bk, 'p_yes': p_yes, 'p_no': p_no, 'source_sha256': 'a' * 64}
            for bk in books
        ],
    }


def _dual_family_alt_totals(line_probs, *, books=('pinnacle', 'betfair_ex_uk'), monotonicity_ok=True):
    lines = []
    quotes = []
    for lv, p_over in line_probs:
        p_under = 1.0 - p_over
        lines.append({
            'line': lv,
            'p_over': p_over,
            'p_under': p_under,
            'book_count': len(books),
            'books': sorted(books),
        })
        for bk in books:
            quotes.append({
                'bookmaker': bk,
                'line': lv,
                'p_over': p_over,
                'p_under': p_under,
                'source_sha256': 'a' * 64,
            })
    return {
        'status': 'AVAILABLE',
        'reason': None,
        'source_provider': 'the-odds-api',
        'qualified_book_count': len(books),
        'sharp_book_count': len(books),
        'monotonicity_ok': monotonicity_ok,
        'bilateral_line_count': len(lines),
        'lag_minutes': {'min': 2.0, 'median': 2.5, 'max': 3.0},
        'lines': lines,
        'quotes': quotes,
    }


def _assert_constraints_preserved(test_case, res, baseline):
    test_case.assertEqual(res['primary'], baseline['primary'])
    test_case.assertEqual(res['top3'][0], baseline['primary'])
    test_case.assertEqual(len(res['top3']), 3)
    test_case.assertEqual(len(set(res['top3'])), 3)
    test_case.assertEqual(res['wdl'], baseline['wdl'])
    test_case.assertEqual(res['total_direction'], baseline['total_direction'])
    for side in ('home', 'draw', 'away'):
        test_case.assertLessEqual(
            abs(res['wdl_probabilities'][side] - baseline['wdl_probabilities'][side]),
            PROJECTION_TOLERANCE,
            side,
        )
    for market_side in ('over', 'under'):
        for key in ('win', 'half_win', 'push', 'half_loss', 'loss'):
            test_case.assertLessEqual(
                abs(res['total_settlements'][market_side][key] - baseline['total_settlements'][market_side][key]),
                PROJECTION_TOLERANCE,
                (market_side, key),
            )
    proj_meta = res['projection_meta']
    test_case.assertLessEqual(proj_meta['max_wdl_error'], PROJECTION_TOLERANCE)
    test_case.assertLessEqual(proj_meta['max_settlement_error'], PROJECTION_TOLERANCE)
    test_case.assertLessEqual(proj_meta['max_over_share_error'], PROJECTION_TOLERANCE)


class Top3MatrixExpansionUnitTests(unittest.TestCase):
    def test_strong_low_scoring_and_clean_sheet_pulls_0_0_from_outside_top6_preserving_constraints(self):
        # Construct a 21x21 matrix where 0-0 is ranked #7 (outside Top6), with tight alternates.
        matrix = np.full(SHAPE, 1e-4, dtype=float)
        matrix[1, 1] = 0.125  # #1 primary (Draw, g=2, BTTS=Yes)
        matrix[2, 1] = 0.088  # #2 (Home, g=3, BTTS=Yes)
        matrix[1, 0] = 0.085  # #3 (Home, g=1, BTTS=No)
        matrix[2, 0] = 0.083  # #4 (Home, g=2, BTTS=No)
        matrix[1, 2] = 0.081  # #5 (Away, g=3, BTTS=Yes)
        matrix[2, 2] = 0.079  # #6 (Draw, g=4, BTTS=Yes)
        matrix[0, 0] = 0.076  # #7 OUTSIDE Top6! (Draw, g=0, BTTS=No)
        matrix[0, 1] = 0.068  # #8 (Away, g=1, BTTS=No)
        matrix[3, 1] = 0.052  # #9 (Home, g=4, BTTS=Yes)
        matrix[3, 0] = 0.045  # #10 (Home, g=3, BTTS=No)
        matrix /= matrix.sum()

        top6_before = _top_k_scores(matrix, 6)
        self.assertNotIn('0-0', top6_before)
        baseline = _baseline_from_matrix(matrix, line=2.5)
        self.assertEqual(baseline['primary'], '1-1')
        self.assertNotIn('0-0', baseline['top3'])

        # Strong Under 0.5 / Under 1.5 + strong BTTS=No pushes Draw/loss mass onto 0-0!
        sf = {
            'alternate_totals': _dual_family_alt_totals([(0.5, 0.70), (1.5, 0.45), (2.5, 0.46)]),
            'btts': _dual_family_btts(0.24),
        }
        res = expand_top3_matrix(matrix, baseline, sf)
        self.assertTrue(res['eligible'])
        self.assertEqual(res['matrix_basis'], MATRIX_BASIS)
        self.assertNotEqual(res['matrix_sha256'], baseline['matrix_sha256'])
        self.assertEqual(res['signals_used'], ['alternate_totals', 'btts'])
        self.assertEqual(res['skipped_signals'], {})
        _assert_constraints_preserved(self, res, baseline)
        self.assertIn('0-0', res['top3'][1:])
        self.assertTrue(res['changed_alternates'])
        self.assertIn('0-0', res['added_scores'])
        self.assertGreater(res['total_goals_before_after']['after']['0'], res['total_goals_before_after']['before']['0'])

    def test_strong_high_scoring_signal_pulls_3_1_and_4_0_from_outside_top6_preserving_constraints(self):
        # Case A: Strong Over 3.5 / Over 4.5 + BTTS=Yes pulls 3-1 from #7 (outside Top6) into top3[1:].
        mat_31 = np.full(SHAPE, 1e-4, dtype=float)
        mat_31[2, 1] = 0.130  # #1 primary (Home, g=3, BTTS=Yes)
        mat_31[1, 0] = 0.092  # #2 (Home, g=1, BTTS=No)
        mat_31[2, 0] = 0.090  # #3 (Home, g=2, BTTS=No)
        mat_31[1, 1] = 0.088  # #4 (Draw, g=2, BTTS=Yes)
        mat_31[3, 0] = 0.085  # #5 (Home, g=3, BTTS=No)
        mat_31[0, 1] = 0.082  # #6 (Away, g=1, BTTS=No)
        mat_31[3, 1] = 0.079  # #7 OUTSIDE Top6! (Home, g=4, BTTS=Yes)
        mat_31[2, 2] = 0.068  # #8 (Draw, g=4, BTTS=Yes)
        mat_31[4, 0] = 0.045  # #9 (Home, g=4, BTTS=No)
        mat_31[1, 2] = 0.042  # #10 (Away, g=3, BTTS=Yes)
        mat_31 /= mat_31.sum()

        self.assertNotIn('3-1', _top_k_scores(mat_31, 6))
        base_31 = _baseline_from_matrix(mat_31, line=2.5)
        sf_31 = {
            'alternate_totals': _dual_family_alt_totals([(2.5, 0.64), (3.5, 0.56), (4.5, 0.36)]),
            'btts': _dual_family_btts(0.80),
        }
        res_31 = expand_top3_matrix(mat_31, base_31, sf_31)
        self.assertTrue(res_31['eligible'])
        _assert_constraints_preserved(self, res_31, base_31)
        self.assertIn('3-1', res_31['top3'][1:])
        self.assertTrue(res_31['changed_alternates'])
        self.assertIn('3-1', res_31['added_scores'])
        self.assertGreater(
            res_31['total_goals_before_after']['after']['4'],
            res_31['total_goals_before_after']['before']['4'],
        )

        # Case B: Strong Over 3.5 / Over 4.5 + BTTS=No pulls 4-0 from #7 (outside Top6) into top3[1:].
        mat_40 = np.full(SHAPE, 1e-4, dtype=float)
        mat_40[2, 0] = 0.132  # #1 primary (Home, g=2, BTTS=No)
        mat_40[2, 1] = 0.092  # #2 (Home, g=3, BTTS=Yes)
        mat_40[1, 1] = 0.089  # #3 (Draw, g=2, BTTS=Yes)
        mat_40[3, 1] = 0.086  # #4 (Home, g=4, BTTS=Yes)
        mat_40[1, 0] = 0.084  # #5 (Home, g=1, BTTS=No)
        mat_40[2, 2] = 0.082  # #6 (Draw, g=4, BTTS=Yes)
        mat_40[4, 0] = 0.079  # #7 OUTSIDE Top6! (Home, g=4, BTTS=No)
        mat_40[3, 0] = 0.068  # #8 (Home, g=3, BTTS=No)
        mat_40[0, 1] = 0.055  # #9 (Away, g=1, BTTS=No)
        mat_40[1, 2] = 0.045  # #10 (Away, g=3, BTTS=Yes)
        mat_40 /= mat_40.sum()

        self.assertNotIn('4-0', _top_k_scores(mat_40, 6))
        base_40 = _baseline_from_matrix(mat_40, line=2.5)
        sf_40 = {
            'alternate_totals': _dual_family_alt_totals([(2.5, 0.66), (3.5, 0.58), (4.5, 0.40)]),
            'btts': _dual_family_btts(0.22),
        }
        res_40 = expand_top3_matrix(mat_40, base_40, sf_40)
        self.assertTrue(res_40['eligible'])
        _assert_constraints_preserved(self, res_40, base_40)
        self.assertIn('4-0', res_40['top3'][1:])
        self.assertTrue(res_40['changed_alternates'])
        self.assertIn('4-0', res_40['added_scores'])

    def test_exact_constraint_preservation_across_half_integer_whole_and_quarter_lines(self):
        sf = {
            'alternate_totals': _dual_family_alt_totals([(1.5, 0.80), (2.5, 0.62), (3.5, 0.42)]),
            'btts': _dual_family_btts(0.68),
        }
        for line in (2.0, 2.25, 2.5, 2.75, 3.25):
            for objective in ('legacy_net_balance', 'strict_full_win'):
                with self.subTest(line=line, objective=objective):
                    sharp = sharp_consensus_matrices(
                        {'pinnacle': {'home': 1.72, 'draw': 4.10, 'away': 4.60}},
                        {'pinnacle': {'over': 1.85, 'under': 2.02}},
                        line,
                    )
                    c1 = sharp['consensus_matrix']
                    baseline = _baseline_from_matrix(c1, line=line, total_objective=objective, top3=sharp['decoupled_top3'])
                    res = expand_top3_matrix(c1, baseline, sf, total_objective=objective)
                    self.assertTrue(res['eligible'])
                    _assert_constraints_preserved(self, res, baseline)
                    # Deterministic replay equality
                    res2 = expand_top3_matrix(c1, baseline, sf, total_objective=objective)
                    self.assertEqual(res, res2)

    def test_single_family_multi_channel_rejected_and_mixed_lines_filter_to_dual_family(self):
        sharp = sharp_consensus_matrices(
            {'pinnacle': {'home': 1.85, 'draw': 3.60, 'away': 4.30}},
            {'pinnacle': {'over': 1.90, 'under': 1.96}},
            2.5,
        )
        c1 = sharp['consensus_matrix']
        baseline = _baseline_from_matrix(c1, line=2.5, top3=sharp['decoupled_top3'])

        # 1) betfair_ex_uk + betfair_ex_eu collapse to 1 family ('betfair') -> INSUFFICIENT_BOOKMAKERS
        same_family_sf = {
            'btts': _dual_family_btts(0.75, books=('betfair_ex_uk', 'betfair_ex_eu')),
            'alternate_totals': _dual_family_alt_totals(
                [(1.5, 0.86), (2.5, 0.68)],
                books=('betfair_ex_uk', 'betfair_ex_eu'),
            ),
        }
        res_same = expand_top3_matrix(c1, baseline, same_family_sf)
        self.assertFalse(res_same['eligible'])
        self.assertEqual(res_same['reason'], 'INSUFFICIENT_BOOKMAKERS')
        self.assertEqual(res_same['signals_used'], [])
        self.assertEqual(res_same['skipped_signals']['btts'], 'INSUFFICIENT_BOOKMAKERS')
        self.assertEqual(res_same['skipped_signals']['alternate_totals'], 'INSUFFICIENT_BOOKMAKERS')

        arm_same = build_top3_expansion_arm(
            baseline, c1, same_family_sf,
            fallback_fn=lambda b, r, ev: {**deepcopy(b), 'status': 'FALLBACK', 'reason': r, 'fallback_arm': BASELINE_ARM, 'evidence': ev},
        )
        self.assertEqual(arm_same['status'], 'FALLBACK')
        self.assertEqual(arm_same['reason'], 'INSUFFICIENT_BOOKMAKERS')
        self.assertEqual(arm_same['top3'], baseline['top3'])

        # 2) Mixed lines: 1.5 has only betfair_ex_uk + betfair_ex_eu (1 family -> skipped),
        #    2.5 has pinnacle + betfair_ex_uk (2 families -> accepted).
        mixed_sf = {
            'btts': {'status': 'UNAVAILABLE', 'reason': 'NOT_REQUESTED'},
            'alternate_totals': {
                'status': 'AVAILABLE',
                'reason': None,
                'source_provider': 'the-odds-api',
                'qualified_book_count': 3,
                'sharp_book_count': 2,
                'monotonicity_ok': True,
                'bilateral_line_count': 2,
                'lines': [
                    {'line': 1.5, 'p_over': 0.90, 'p_under': 0.10, 'book_count': 2, 'books': ['betfair_ex_eu', 'betfair_ex_uk']},
                    {'line': 2.5, 'p_over': 0.66, 'p_under': 0.34, 'book_count': 2, 'books': ['betfair_ex_uk', 'pinnacle']},
                ],
                'quotes': [
                    {'bookmaker': 'betfair_ex_uk', 'line': 1.5, 'p_over': 0.90, 'p_under': 0.10},
                    {'bookmaker': 'betfair_ex_eu', 'line': 1.5, 'p_over': 0.90, 'p_under': 0.10},
                    {'bookmaker': 'pinnacle', 'line': 2.5, 'p_over': 0.65, 'p_under': 0.35},
                    {'bookmaker': 'betfair_ex_uk', 'line': 2.5, 'p_over': 0.67, 'p_under': 0.33},
                ],
            },
        }
        res_mixed = expand_top3_matrix(c1, baseline, mixed_sf)
        self.assertTrue(res_mixed['eligible'])
        self.assertEqual(res_mixed['signals_used'], ['alternate_totals'])
        alt_detail = res_mixed['evidence']['signal_details']['alternate_totals']
        self.assertEqual(alt_detail['dual_book_lines'], [2.5])
        self.assertEqual(alt_detail['skipped_single_family_lines'], [1.5])
        _assert_constraints_preserved(self, res_mixed, baseline)

        # 3) Two market families overall (betfair on 1.5, pinnacle on 2.5), ZERO lines with >= 2 families -> fallback
        disjoint_sf = {
            'btts': {'status': 'UNAVAILABLE', 'reason': 'NOT_REQUESTED'},
            'alternate_totals': {
                'status': 'AVAILABLE',
                'reason': None,
                'qualified_book_count': 3,
                'monotonicity_ok': True,
                'lines': [
                    {'line': 1.5, 'p_over': 0.85, 'p_under': 0.15, 'book_count': 2, 'books': ['betfair_ex_eu', 'betfair_ex_uk']},
                    {'line': 2.5, 'p_over': 0.62, 'p_under': 0.38, 'book_count': 1, 'books': ['pinnacle']},
                ],
                'quotes': [
                    {'bookmaker': 'betfair_ex_uk', 'line': 1.5, 'p_over': 0.85, 'p_under': 0.15},
                    {'bookmaker': 'betfair_ex_eu', 'line': 1.5, 'p_over': 0.85, 'p_under': 0.15},
                    {'bookmaker': 'pinnacle', 'line': 2.5, 'p_over': 0.62, 'p_under': 0.38},
                ],
            },
        }
        res_disjoint = expand_top3_matrix(c1, baseline, disjoint_sf)
        self.assertFalse(res_disjoint['eligible'])
        self.assertEqual(res_disjoint['reason'], 'INSUFFICIENT_BOOKMAKERS')

    def test_stale_over_60m_monotonicity_violation_and_projection_failure_fallback(self):
        sharp = sharp_consensus_matrices(
            {'pinnacle': {'home': 1.85, 'draw': 3.60, 'away': 4.30}},
            {'pinnacle': {'over': 1.90, 'under': 1.96}},
            2.5,
        )
        c1 = sharp['consensus_matrix']
        baseline = _baseline_from_matrix(c1, line=2.5, top3=sharp['decoupled_top3'])

        # 1) Stale > 60m
        stale_sf = {
            'btts': {'status': 'UNAVAILABLE', 'reason': 'STALE_OVER_60M', 'qualified_book_count': 0},
            'alternate_totals': {'status': 'UNAVAILABLE', 'reason': 'STALE_OVER_60M', 'qualified_book_count': 0},
        }
        res_stale = expand_top3_matrix(c1, baseline, stale_sf)
        self.assertFalse(res_stale['eligible'])
        self.assertEqual(res_stale['reason'], 'STALE_OVER_60M')

        # 2) monotonicity_ok = False
        mono_bad_sf = {
            'btts': {'status': 'UNAVAILABLE', 'reason': 'NOT_REQUESTED'},
            'alternate_totals': _dual_family_alt_totals([(1.5, 0.60), (2.5, 0.72)], monotonicity_ok=False),
        }
        res_mono = expand_top3_matrix(c1, baseline, mono_bad_sf)
        self.assertFalse(res_mono['eligible'])
        self.assertEqual(res_mono['reason'], 'MONOTONICITY_VIOLATION')

        # 3) Fail-closed projection failure (infeasible baseline WDL support on a matrix with zero away wins)
        zero_away = c1.copy()
        h, a = np.indices(zero_away.shape)
        zero_away[h < a] = 0.0
        zero_away /= zero_away.sum()
        infeasible_baseline = deepcopy(baseline)  # demands positive away WDL mass where matrix has 0
        valid_sf = {'btts': _dual_family_btts(0.70), 'alternate_totals': {'status': 'UNAVAILABLE', 'reason': 'NOT_REQUESTED'}}
        fallback_arm = build_top3_expansion_arm(
            infeasible_baseline, zero_away, valid_sf,
            fallback_fn=lambda b, r, ev: {**deepcopy(b), 'status': 'FALLBACK', 'reason': r, 'fallback_arm': BASELINE_ARM, 'evidence': ev},
        )
        self.assertEqual(fallback_arm['status'], 'FALLBACK')
        self.assertEqual(fallback_arm['reason'], 'PROJECTION_MISSING_WDL_SUPPORT')
        self.assertEqual(fallback_arm['top3'], infeasible_baseline['top3'])

    def test_optional_dual_family_team_totals_admitted_and_single_family_ignored(self):
        sharp = sharp_consensus_matrices(
            {'pinnacle': {'home': 1.85, 'draw': 3.60, 'away': 4.30}},
            {'pinnacle': {'over': 1.90, 'under': 1.96}},
            2.5,
        )
        c1 = sharp['consensus_matrix']
        baseline = _baseline_from_matrix(c1, line=2.5, top3=sharp['decoupled_top3'])
        empty_sf = {
            'btts': {'status': 'UNAVAILABLE', 'reason': 'NOT_REQUESTED'},
            'alternate_totals': {'status': 'UNAVAILABLE', 'reason': 'NOT_REQUESTED'},
        }

        # Single-family multi-channel team_totals -> ignored -> fallback
        single_fam_tt = {
            'status': 'AVAILABLE',
            'quotes': [
                {'team': 'home', 'line': 1.5, 'over_share': 0.72, 'bookmaker': 'betfair_ex_uk'},
                {'team': 'home', 'line': 1.5, 'over_share': 0.70, 'bookmaker': 'betfair_ex_eu'},
            ],
        }
        res_single = expand_top3_matrix(c1, baseline, empty_sf, team_totals=single_fam_tt)
        self.assertFalse(res_single['eligible'])
        self.assertEqual(res_single['signals_used'], [])

        # Dual independent family team_totals -> admitted cleanly with zero constraint drift
        dual_fam_tt = {
            'status': 'AVAILABLE',
            'quotes': [
                {'team': 'home', 'line': 1.5, 'over_share': 0.72, 'bookmaker': 'pinnacle', 'source_sha256': 'b' * 64},
                {'team': 'home', 'line': 1.5, 'over_share': 0.70, 'bookmaker': 'betfair_ex_uk', 'source_sha256': 'b' * 64},
            ],
        }
        res_dual = expand_top3_matrix(c1, baseline, empty_sf, team_totals=dual_fam_tt)
        self.assertTrue(res_dual['eligible'])
        self.assertEqual(res_dual['signals_used'], ['team_totals'])
        self.assertEqual(res_dual['evidence']['signal_details']['team_totals']['bookmaker_families'], ['betfair', 'pinnacle'])
        _assert_constraints_preserved(self, res_dual, baseline)

    def test_end_to_end_predict_active_and_prediction_service_zero_regression_and_orthogonality(self):
        # Certified live fixture -> inject dual-family btts + alternate_totals that change G_top3_matrix_expansion alternates
        base = _live_certified_fixture(
            'espn:960001', line=2.5,
            h2h={'home': 2.25, 'draw': 3.45, 'away': 3.30},
        )
        source = {'commit': 'b' * 40, 'status': 'GIT_IDENTIFIED', 'worktree_dirty': False}
        with patch.object(prediction_service, 'source_identity', return_value=source):
            out_base = prediction_service.run(base)
        self.assertEqual(out_base['status'], 'AVAILABLE')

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
                            {'name': 'Yes', 'price': 3.85}, {'name': 'No', 'price': 1.28},
                        ]},
                        {'key': 'alternate_totals', 'last_update': q_time, 'outcomes': [
                            {'name': 'Over', 'point': 0.5, 'price': 1.38},
                            {'name': 'Under', 'point': 0.5, 'price': 3.45},
                            {'name': 'Over', 'point': 1.5, 'price': 1.92},
                            {'name': 'Under', 'point': 1.5, 'price': 1.96},
                            {'name': 'Over', 'point': 2.5, 'price': 2.15},
                            {'name': 'Under', 'point': 2.5, 'price': 1.75},
                        ]},
                    ],
                },
                {
                    'key': 'betfair_ex_uk',
                    'markets': [
                        {'key': 'btts', 'last_update': q_time, 'outcomes': [
                            {'name': 'Yes', 'price': 3.90}, {'name': 'No', 'price': 1.27},
                        ]},
                        {'key': 'alternate_totals', 'last_update': q_time, 'outcomes': [
                            {'name': 'Over', 'point': 0.5, 'price': 1.37},
                            {'name': 'Under', 'point': 0.5, 'price': 3.50},
                            {'name': 'Over', 'point': 1.5, 'price': 1.94},
                            {'name': 'Under', 'point': 1.5, 'price': 1.94},
                            {'name': 'Over', 'point': 2.5, 'price': 2.17},
                            {'name': 'Under', 'point': 2.5, 'price': 1.74},
                        ]},
                    ],
                },
            ],
        }
        enriched = deepcopy(base)
        enriched['candidate_market_captures'] = [_odds_capture(enriched, extra_ev)]
        with patch.object(prediction_service, 'source_identity', return_value=source):
            out_enriched = prediction_service.run(enriched)

        # Active Sharp prediction MUST be 100% unchanged!
        active_fields = (
            'status', 'primary', 'primary_probability', 'top3', 'decoupled_top3',
            'consensus_top3', 'kernel_top3', 'wdl', 'wdl_probabilities', 'full_win_total',
            'matrix', 'matrix_hash', 'consensus_matrix_sha256', 'kernel_matrix_sha256',
            'match_alerts',
        )
        for field in active_fields:
            self.assertEqual(out_enriched[field], out_base[field], field)

        # Arms A through E remain 100% invariant (C_TT/C_AH keep identical picks/status)
        pick_fields = (
            'status', 'reason', 'primary', 'top3', 'wdl', 'total_direction',
            'matrix_sha256', 'direction_matrix_sha256', 'wdl_probabilities', 'total_settlements', 'line',
        )
        for arm_name in ARM_IDS:
            if arm_name in ('C_TT', 'C_AH'):
                for k in pick_fields:
                    self.assertEqual(
                        out_enriched['candidate_arms']['arms'][arm_name][k],
                        out_base['candidate_arms']['arms'][arm_name][k],
                        (arm_name, k),
                    )
            elif arm_name not in (TOP1_RERANK_ARM, TOP3_EXPANSION_ARM):
                self.assertEqual(
                    out_enriched['candidate_arms']['arms'][arm_name],
                    out_base['candidate_arms']['arms'][arm_name],
                    arm_name,
                )

        # G_top3_matrix_expansion is AVAILABLE, preserves primary, expands alternates (0-0 enters!)
        g_arm = out_enriched['candidate_arms']['arms'][TOP3_EXPANSION_ARM]
        f_arm = out_enriched['candidate_arms']['arms'][TOP1_RERANK_ARM]
        base_arm = out_enriched['candidate_arms']['arms'][BASELINE_ARM]
        self.assertEqual(g_arm['status'], 'AVAILABLE')
        self.assertEqual(g_arm['signals_used'], ['alternate_totals', 'btts'])
        self.assertEqual(g_arm['matrix_basis'], MATRIX_BASIS)
        self.assertEqual(g_arm['primary'], base_arm['primary'])
        self.assertEqual(g_arm['top3'][0], base_arm['primary'])
        self.assertTrue(g_arm['changed_alternates'])
        self.assertIn('0-0', g_arm['top3'][1:])
        self.assertEqual(g_arm['wdl'], base_arm['wdl'])
        self.assertEqual(g_arm['total_direction'], base_arm['total_direction'])
        self.assertEqual(g_arm['direction_matrix_sha256'], g_arm['matrix_sha256'])
        self.assertNotEqual(g_arm['matrix_sha256'], base_arm['matrix_sha256'])
        # Orthogonality with F_top1_rerank: F keeps baseline's exact Top3 set while G keeps baseline's primary
        self.assertEqual(f_arm['status'], 'AVAILABLE')
        self.assertEqual(set(f_arm['top3']), set(base_arm['top3']))

        # Verify predict_active CLI freezes identically with zero active output change
        cutoff_dt = datetime.fromisoformat(enriched['cutoff_at'])

        class FrozenNow(datetime):
            @classmethod
            def now(cls, tz=None):
                return (cutoff_dt + timedelta(minutes=1)).astimezone(tz)

        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            src_base, out_b, frz_b = work / 'base.json', work / 'out_b.json', work / 'frz_b'
            src_enr, out_e, frz_e = work / 'enr.json', work / 'out_e.json', work / 'frz_e'
            src_base.write_text(json.dumps(base), encoding='utf-8')
            src_enr.write_text(json.dumps(enriched), encoding='utf-8')
            for src, out_p, frz_p in ((src_base, out_b, frz_b), (src_enr, out_e, frz_e)):
                argv = ['predict_active.py', str(src), '--out', str(out_p), '--freeze-root', str(frz_p)]
                with (patch.object(sys, 'argv', argv),
                      patch.object(analysis_freeze, 'datetime', FrozenNow),
                      patch.object(prediction_service, 'source_identity', return_value=source),
                      redirect_stdout(io.StringIO())):
                    predict_active.main()
            rec_b, = analysis_freeze.load_verified(frz_b)
            rec_e, = analysis_freeze.load_verified(frz_e)
            for field in active_fields:
                self.assertEqual(rec_e['payload'][field], rec_b['payload'][field], field)
            self.assertEqual(
                rec_e['payload']['candidate_arms']['arms'][TOP3_EXPANSION_ARM]['status'],
                'AVAILABLE',
            )
            self.assertEqual(
                rec_b['payload']['candidate_arms']['arms'][TOP3_EXPANSION_ARM]['status'],
                'FALLBACK',
            )


if __name__ == '__main__':
    unittest.main()
