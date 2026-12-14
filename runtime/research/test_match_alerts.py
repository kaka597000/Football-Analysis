"""Regression tests for the read-only high-scoring and upset alerts."""
import copy
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import numpy as np
from scipy.stats import poisson

RUNTIME_DIR = Path(__file__).resolve().parents[1]
if str(RUNTIME_DIR) not in sys.path:
    sys.path.insert(0, str(RUNTIME_DIR))

from prediction_service import run as run_prediction
from quote_contract import COMPETITION_TO_ODDS_SPORT_KEY, quote_time_authenticity
from research.analysis_freeze import verify as verify_freeze
from research.market_movement import analyze as analyze_movement
from research.match_alerts import (
    UCL_TIER1_THRESHOLDS,
    UCL_V2_UPSET_EFFECTIVE_AT,
    VERSION,
    analyze,
    classify_upset_signals,
    upset_thresholds,
)


def _poisson_matrix(lh, la, size=10):
    grid = np.arange(size)
    m = np.outer(poisson.pmf(grid, lh), poisson.pmf(grid, la))
    m = m / m.sum()
    return m.tolist()


def _base_prediction(lh, la, *, line=2.5, direction='over', status='AVAILABLE'):
    mat = _poisson_matrix(lh, la)
    return {
        'version': 'WCPP-SHARP-KERNEL-1',
        'status': status,
        'primary': '2-1',
        'top3': ['2-1', '1-1', '2-0'],
        'wdl': 'home',
        'full_win_total': {
            'line': line,
            'strict_full_win_direction': direction,
        },
        'matrix': mat,
    }


def _snapshot(
    bookmaker,
    market,
    odds,
    *,
    line=None,
    quoted_at='2026-11-30T12:20:00Z',
    query_time='2026-11-30T12:30:00Z',
    sha=None,
):
    sha = sha or hashlib.sha256(b'verified-alert-test').hexdigest()
    return {
        'match_id': 'espn:777001',
        'provider_match_id': 'evt-777001',
        'bookmaker': bookmaker,
        'market': market,
        'period': 'regulation_90',
        'line': line,
        'decimal_odds': odds,
        'quoted_at': quoted_at,
        'query_time': query_time,
        'source_url': 'https://api.the-odds-api.com/v4/sports/soccer_epl/odds',
        'source_sha256': sha,
    }


def _retain_drift_capture(fixture, *snapshots, inline=False):
    """Build the provider's retained capture format for the synthetic fixture."""
    first = snapshots[0]
    if 'api.infersports.dev' in first['source_url']:
        response = {
            'event_id': first['provider_match_id'],
            'stale': False,
            'sport': 'football',
            'league': {'id': 'lg_BEJAVP29', 'name': 'UEFANLA'},
            'home_team': {'name': fixture['home']},
            'away_team': {'name': fixture['away']},
            'scheduled_at': fixture['kickoff_at'],
            'odds': [
                {'bookmaker': row['bookmaker'], 'market_type': 'h2h', 'line': None,
                 'prices': row['decimal_odds'], 'as_of': row['quoted_at'],
                 'period': 'full_time', 'format': 'decimal', 'status': 'open'}
                for row in snapshots
            ],
        }
        basis = 'provider_as_of'
    else:
        books = {}
        for row in snapshots:
            h2h = row['market'] == '1x2'
            sides = {'home': fixture['home'], 'draw': 'Draw', 'away': fixture['away']} if h2h else {
                'over': 'Over', 'under': 'Under',
            }
            outcomes = [{'name': sides[side], 'price': price} for side, price in row['decimal_odds'].items()]
            if not h2h:
                for outcome in outcomes:
                    outcome['point'] = row['line']
            books.setdefault(row['bookmaker'], []).append({
                'key': 'h2h' if h2h else 'totals', 'last_update': row['quoted_at'], 'outcomes': outcomes,
            })
        response = [{
            'id': first['provider_match_id'],
            'sport_key': COMPETITION_TO_ODDS_SPORT_KEY[fixture['competition']],
            'home_team': fixture['home'],
            'away_team': fixture['away'],
            'commence_time': fixture['kickoff_at'],
            'bookmakers': [{'key': book, 'markets': markets} for book, markets in books.items()],
        }]
        basis = 'provider_last_update'
    payload = json.dumps(response)
    checksum = hashlib.sha256(payload.encode()).hexdigest()
    proof = {'payload': payload, 'query_time': first['query_time'], 'url': first['source_url']}
    for row in snapshots:
        row.update(source_sha256=checksum, quote_time_basis=basis)
        if inline:
            row['source_evidence'] = dict(proof, sha256=checksum)
    if not inline:
        fixture.setdefault('quote_source_evidence', {})[checksum] = proof
    return checksum


class UpsetCalibrationTests(unittest.TestCase):
    def test_relaxed_thresholds_require_an_identified_big_five_regular_fixture(self):
        for code in ('eng.1', 'ger.1', 'ita.1', 'fra.1', 'esp.1'):
            for stage in ('regular', 'regular-season', 'regular_season', 'Regular Season'):
                fixture = dict(competition=code, cohort=code, stage=stage)
                self.assertEqual(upset_thresholds(fixture).profile, 'big5_regular_v2')
        for fixture in (
            dict(competition='eng.1'), dict(cohort='ned.1', stage='regular'),
            dict(cohort='eng.1', stage='regular', phase='knockout'),
            dict(cohort='eng.1', competition='fra.1', stage='regular'),
            dict(cohort='ita.1', stage='playoffs'),
            dict(cohort='ita.1', stage='regular', score_basis='after_extra_time'),
        ):
            with self.subTest(fixture=fixture):
                self.assertEqual(upset_thresholds(fixture).profile, 'legacy_v1')

    def test_locked_watch_high_and_fragile_boundaries(self):
        thresholds = upset_thresholds(dict(competition='ger.1', stage='regular'))
        divergence, movement, fragile = ('SHARP_SOFT_DIVERGENCE', 'FAVORITE_DRIFT_MOVEMENT', 'LOW_TOTAL_FRAGILE_FAVORITE')
        cases = (
            (0.60, 3.00, -0.011999, -0.019999, 'none', []),
            (0.60, 3.00, -0.012, None, 'watch', [divergence]),
            (0.60, None, -0.025, None, 'high', [divergence]),
            (0.60, 3.00, None, -0.02, 'watch', [movement]),
            (0.60, 3.00, None, -0.04, 'high', [movement]),
            (0.60, 3.00, -0.012, -0.02, 'high', [divergence, movement]),
            (0.52, 2.65, None, None, 'watch', [fragile]),
            (0.66, 2.65, None, None, 'watch', [fragile]),
            (0.519999, 2.65, None, None, 'none', []),
            (0.660001, 2.65, None, None, 'none', []),
            (0.60, 2.650001, None, None, 'none', []),
            (0.60, 2.64, -0.013, None, 'high', [divergence, fragile]),
            (0.60, 2.64, None, -0.025, 'high', [movement, fragile]),
        )
        for favorite, total, gap, drift, level, signals in cases:
            with self.subTest(favorite=favorite, total=total, divergence=gap, drift=drift):
                self.assertEqual(classify_upset_signals(
                    thresholds, favorite_probability=favorite, total_mean=total, divergence=gap, drift=drift,
                ), (level, signals))

    def test_real_serie_a_prices_and_frozen_favorite_grade_cross_book_divergence(self):
        # Actual effective quotes from Bologna–Roma, freeze 4b7e29a2f860f763-v000001,
        # data dc8b608. Each case isolates a two-book subset; the full cohort is audited separately.
        prediction = _base_prediction(0.98, 1.73)
        prediction['wdl_probabilities'] = dict(home=.2057103790641081, draw=.25626951884826843, away=.5380201020876236)
        sharp = {'home': 4.61, 'draw': 3.65, 'away': 1.85}
        for book, prices, gap, level in (
            ('tipico_de', {'home': 4.6, 'draw': 3.7, 'away': 1.75}, -.022103253572212767, 'watch'),
            ('betfred_uk', {'home': 4.6, 'draw': 3.75, 'away': 1.73}, -.02781270385093959, 'high'),
        ):
            with self.subTest(book=book):
                prediction['effective_h2h_quotes'] = {'pinnacle': {'decimal_odds': sharp}, book: {'decimal_odds': prices}}
                original = copy.deepcopy(prediction)
                alert = analyze(prediction, fixture={'competition': 'ita.1', 'stage': 'regular_season'})['upset_alert']
                self.assertEqual((alert['favorite_side'], alert['threshold_profile'], alert['level']),
                                 ('away', 'big5_regular_v2', level))
                self.assertEqual(alert['triggered_signals'], ['SHARP_SOFT_DIVERGENCE'])
                self.assertAlmostEqual(alert['signals_detail']['sharp_soft_divergence'], gap, places=12)
                self.assertEqual(analyze(prediction, fixture={'cohort': 'ita.coppa_italia',
                                                             'stage': 'knockout'})['upset_alert']['level'], 'none')
                self.assertEqual(prediction, original)

    def test_ucl_tier1_thresholds_forward_gate_and_fail_closed_fallbacks(self):
        tier1 = {'market_quality_tier': 'tier1_sharp_consensus'}
        effective_dt = datetime.fromisoformat(UCL_V2_UPSET_EFFECTIVE_AT)
        at_effective = effective_dt.isoformat()
        after_effective = (effective_dt + timedelta(hours=3)).isoformat()
        before_effective = (effective_dt - timedelta(seconds=1)).isoformat()

        for stage in ('league_phase', 'knockout'):
            for cutoff in (at_effective, after_effective):
                fixture = {
                    'competition': 'uefa.champions',
                    'cohort': 'uefa.champions',
                    'stage': stage,
                    'score_basis': 'regulation_90',
                    'cutoff_at': cutoff,
                }
                with self.subTest(stage=stage, cutoff=cutoff):
                    resolved = upset_thresholds(fixture, tier1)
                    self.assertEqual(resolved, UCL_TIER1_THRESHOLDS)
                    self.assertEqual(resolved.profile, 'ucl_tier1_v2')

        fallback_cases = [
            ('before_effective', {'competition': 'uefa.champions', 'stage': 'league_phase', 'cutoff_at': before_effective}, tier1),
            ('missing_cutoff', {'competition': 'uefa.champions', 'stage': 'league_phase'}, tier1),
            ('blank_cutoff', {'competition': 'uefa.champions', 'stage': 'league_phase', 'cutoff_at': '   '}, tier1),
            ('naive_cutoff', {'competition': 'uefa.champions', 'stage': 'league_phase', 'cutoff_at': '2026-12-10T01:00:00'}, tier1),
            ('invalid_cutoff', {'competition': 'uefa.champions', 'stage': 'league_phase', 'cutoff_at': 'not-a-date'}, tier1),
            ('prediction_none', {'competition': 'uefa.champions', 'stage': 'league_phase', 'cutoff_at': after_effective}, None),
            ('tier2_market', {'competition': 'uefa.champions', 'stage': 'league_phase', 'cutoff_at': after_effective}, {'market_quality_tier': 'tier2_sharp_partial'}),
            ('missing_tier', {'competition': 'uefa.champions', 'stage': 'league_phase', 'cutoff_at': after_effective}, {}),
            ('after_extra_time', {'competition': 'uefa.champions', 'stage': 'knockout', 'score_basis': 'after_extra_time', 'cutoff_at': after_effective}, tier1),
            ('other_uefa_comp', {'competition': 'uefa.europa', 'stage': 'league_phase', 'cutoff_at': after_effective}, tier1),
            ('conflicting_cohort', {'competition': 'uefa.champions', 'cohort': 'eng.1', 'stage': 'league_phase', 'cutoff_at': after_effective}, tier1),
        ]
        for label, fixture, pred in fallback_cases:
            with self.subTest(case=label):
                self.assertEqual(upset_thresholds(fixture, pred).profile, 'legacy_v1')

    def test_ucl_tier1_analyze_triggers_watch_on_roma_like_divergence_only_after_effective_at(self):
        effective_dt = datetime.fromisoformat(UCL_V2_UPSET_EFFECTIVE_AT)
        # Sharp home ~ 0.635 vs soft home ~ 0.648 => divergence ~ -0.013 (between -0.012 and -0.025 -> watch in v2, none in legacy_v1)
        prediction = _base_prediction(1.95, 0.90)
        prediction['market_quality_tier'] = 'tier1_sharp_consensus'
        prediction['wdl_probabilities'] = {'home': 0.635, 'draw': 0.200, 'away': 0.165}
        prediction['effective_h2h_quotes'] = {
            'pinnacle': {'decimal_odds': {'home': 1.54, 'draw': 4.60, 'away': 5.80}},
            'draftkings': {'decimal_odds': {'home': 1.49, 'draw': 4.75, 'away': 6.10}},
        }
        original = copy.deepcopy(prediction)

        forward_fixture = {
            'competition': 'uefa.champions',
            'stage': 'league_phase',
            'score_basis': 'regulation_90',
            'cutoff_at': (effective_dt + timedelta(minutes=10)).isoformat(),
        }
        forward_alert = analyze(prediction, fixture=forward_fixture)['upset_alert']
        self.assertEqual(forward_alert['threshold_profile'], 'ucl_tier1_v2')
        self.assertEqual(forward_alert['level'], 'watch')
        self.assertEqual(forward_alert['triggered_signals'], ['SHARP_SOFT_DIVERGENCE'])
        self.assertLessEqual(forward_alert['signals_detail']['sharp_soft_divergence'], -0.012)
        self.assertGreater(forward_alert['signals_detail']['sharp_soft_divergence'], -0.025)

        historical_fixture = dict(forward_fixture, cutoff_at=(effective_dt - timedelta(minutes=10)).isoformat())
        historical_alert = analyze(prediction, fixture=historical_fixture)['upset_alert']
        self.assertEqual(historical_alert['threshold_profile'], 'legacy_v1')
        self.assertEqual(historical_alert['level'], 'none')
        self.assertEqual(historical_alert['triggered_signals'], [])

        tier2_pred = copy.deepcopy(prediction)
        tier2_pred['market_quality_tier'] = 'tier2'
        tier2_alert = analyze(tier2_pred, fixture=forward_fixture)['upset_alert']
        self.assertEqual(tier2_alert['threshold_profile'], 'legacy_v1')
        self.assertEqual(tier2_alert['level'], 'none')

        self.assertEqual(prediction, original)


class MatchAlertsTests(unittest.TestCase):
    def test_high_scoring_4plus_alert_and_top_high_scores(self):
        # Moderate high-scoring matrix (E[T] ~ 3.25 -> p_total_ge_4 ~ 0.41, p_total_ge_5 ~ 0.23 => watch)
        pred_watch = _base_prediction(1.80, 1.45, line=2.5, direction='over')
        out_watch = analyze(pred_watch, fixture={})
        self.assertEqual(out_watch['version'], VERSION)
        self.assertEqual(out_watch['status'], 'AVAILABLE')
        self.assertFalse(out_watch['prediction_modified'])
        hs = out_watch['high_scoring_alert']
        self.assertGreaterEqual(hs['p_total_ge_4'], 0.40)
        self.assertLess(hs['p_total_ge_4'], 0.48)
        self.assertLess(hs['p_total_ge_5'], 0.25)
        self.assertIn('HIGH_TOTAL_MASS', hs['triggered_signals'])
        self.assertEqual(hs['level'], 'watch')
        self.assertEqual(len(hs['top_high_scores']), 2)
        for score in hs['top_high_scores']:
            h, a = map(int, score.split('-'))
            self.assertGreaterEqual(h + a, 4)

        # Strong p_total_ge_5 >= 0.25 alone escalates HIGH_TOTAL_MASS to 'high'
        pred_p5 = _base_prediction(1.90, 1.50, line=2.5, direction='over')
        out_p5 = analyze(pred_p5, fixture={})
        self.assertGreaterEqual(out_p5['high_scoring_alert']['p_total_ge_5'], 0.25)
        self.assertEqual(out_p5['high_scoring_alert']['level'], 'high')

        # Strong high-scoring matrix (E[T] ~ 3.9 -> p_total_ge_4 > 0.54) + line>=3.0 over + shortening over odds
        pred_high = _base_prediction(2.2, 1.7, line=3.25, direction='over')
        fixture = {
            'match_id': 'espn:777001',
            'cutoff_at': '2026-11-30T12:45:00Z',
            'kickoff_at': '2026-11-30T14:00:00Z',
            'market_snapshots': [
                _snapshot('Pinnacle', 'totals', {'over': 2.05, 'under': 1.85}, line=3.25, quoted_at='2026-11-30T12:00:00Z'),
                _snapshot('Pinnacle', 'totals', {'over': 1.80, 'under': 2.12}, line=3.25, quoted_at='2026-11-30T12:30:00Z'),
            ],
        }
        movement = analyze_movement(fixture)
        out_high = analyze(pred_high, fixture=fixture, market_movement=movement)
        hs_high = out_high['high_scoring_alert']
        self.assertEqual(hs_high['level'], 'high')
        self.assertIn('HIGH_TOTAL_MASS', hs_high['triggered_signals'])
        self.assertIn('HIGH_LINE_OVER_FAVORED', hs_high['triggered_signals'])
        self.assertIn('OVER_ODDS_SHORTENING', hs_high['triggered_signals'])
        self.assertGreaterEqual(hs_high['signals_detail']['over_implied_prob_shift'], 0.03)

    def test_correlated_total_goal_signals_stay_watch_unless_strong_or_cross_dimension(self):
        # Moderate high total (0.40 <= p_total_ge_4 < 0.48, p_total_ge_5 < 0.25) AND line=3.0 over:
        # Both HIGH_TOTAL_MASS and HIGH_LINE_OVER_FAVORED share total_goal_dimension -> must stay 'watch'.
        pred_same_dim = _base_prediction(1.80, 1.45, line=3.0, direction='over')
        out_same_dim = analyze(pred_same_dim, fixture={})
        hs = out_same_dim['high_scoring_alert']
        self.assertIn('HIGH_TOTAL_MASS', hs['triggered_signals'])
        self.assertIn('HIGH_LINE_OVER_FAVORED', hs['triggered_signals'])
        self.assertEqual(hs['triggered_dimensions'], ['total_goal_dimension'])
        self.assertFalse(hs['signals_detail']['strong_total_mass'])
        self.assertEqual(hs['level'], 'watch')

        # Adding an independent second dimension (OVER_ODDS_SHORTENING) upgrades to 'high'.
        fixture_move = {
            'match_id': 'espn:777001',
            'cutoff_at': '2026-11-30T12:45:00Z',
            'kickoff_at': '2026-11-30T14:00:00Z',
            'market_snapshots': [
                _snapshot('Pinnacle', 'totals', {'over': 2.05, 'under': 1.85}, line=3.0, quoted_at='2026-11-30T12:00:00Z'),
                _snapshot('Pinnacle', 'totals', {'over': 1.80, 'under': 2.12}, line=3.0, quoted_at='2026-11-30T12:30:00Z'),
            ],
        }
        movement = analyze_movement(fixture_move)
        out_cross = analyze(pred_same_dim, fixture=fixture_move, market_movement=movement)
        hs_cross = out_cross['high_scoring_alert']
        self.assertEqual(hs_cross['triggered_dimensions'], ['total_goal_dimension', 'odds_movement_dimension'])
        self.assertEqual(hs_cross['level'], 'high')

        # Cross-dimension resonance between non-strong total_goal_dimension and blowout_dimension -> 'high'.
        pred_blowout = _base_prediction(2.75, 0.50, line=2.5, direction='over')
        out_blowout = analyze(pred_blowout, fixture={})
        hs_b = out_blowout['high_scoring_alert']
        self.assertGreaterEqual(hs_b['p_total_ge_4'], 0.40)
        self.assertLess(hs_b['p_total_ge_4'], 0.48)
        self.assertLess(hs_b['p_total_ge_5'], 0.25)
        self.assertIn('HIGH_TOTAL_MASS', hs_b['triggered_signals'])
        self.assertIn('BLOWOUT_RISK', hs_b['triggered_signals'])
        self.assertEqual(hs_b['triggered_dimensions'], ['total_goal_dimension', 'blowout_dimension'])
        self.assertEqual(hs_b['level'], 'high')

    def test_high_line_over_favored_uses_selected_direction_with_legacy_fallback(self):
        # Moderate goal distribution (p_total_ge_4 < 0.40, no blowout) so only HIGH_LINE_OVER_FAVORED decides watch vs none.
        new_flip_under = _base_prediction(1.50, 1.30, line=3.25, direction='over')
        new_flip_under['full_win_total'] = {
            'line': 3.25,
            'selected_direction': 'under',
            'direction_objective': 'legacy_net_balance',
            'strict_full_win_direction': 'over',
            'legacy_net_direction': 'under',
            'quarter_line_asymmetry_flip': True,
        }
        hs_new_under = analyze(new_flip_under, fixture={})['high_scoring_alert']
        self.assertLess(hs_new_under['p_total_ge_4'], 0.40)
        self.assertNotIn('HIGH_LINE_OVER_FAVORED', hs_new_under['triggered_signals'])
        self.assertEqual(hs_new_under['level'], 'none')
        self.assertEqual(hs_new_under['signals_detail']['selected_direction'], 'under')
        self.assertEqual(hs_new_under['signals_detail']['strict_full_win_direction'], 'over')

        new_flip_over = copy.deepcopy(new_flip_under)
        new_flip_over['full_win_total'].update(
            selected_direction='over',
            strict_full_win_direction='under',
            legacy_net_direction='over',
        )
        hs_new_over = analyze(new_flip_over, fixture={})['high_scoring_alert']
        self.assertIn('HIGH_LINE_OVER_FAVORED', hs_new_over['triggered_signals'])
        self.assertEqual(hs_new_over['level'], 'watch')
        self.assertEqual(hs_new_over['signals_detail']['selected_direction'], 'over')
        self.assertEqual(hs_new_over['signals_detail']['strict_full_win_direction'], 'under')

        # Legacy freeze without selected_direction preserves exact historical fallback to strict_full_win_direction.
        legacy_over = _base_prediction(1.50, 1.30, line=3.25, direction='over')
        hs_legacy = analyze(legacy_over, fixture={})['high_scoring_alert']
        self.assertIn('HIGH_LINE_OVER_FAVORED', hs_legacy['triggered_signals'])
        self.assertEqual(hs_legacy['level'], 'watch')
        self.assertEqual(hs_legacy['signals_detail']['selected_direction'], 'over')
        self.assertEqual(hs_legacy['signals_detail']['strict_full_win_direction'], 'over')

    def test_selection_focus_tiers_boundaries_combinations_and_read_only_isolation(self):
        # Fixtures to cleanly drive upset_alert levels (none / watch / high) via sharp-soft divergence.
        def div_fixture(soft_h2h):
            return {
                'match_id': 'espn:777001',
                'competition': 'eng.1',
                'stage': 'regular',
                'cutoff_at': '2026-11-30T12:45:00Z',
                'kickoff_at': '2026-11-30T14:00:00Z',
                'market_snapshots': [
                    _snapshot('Pinnacle', '1x2', {'home': 1.72, 'draw': 3.90, 'away': 5.00}),
                    _snapshot('Betfair Exchange', '1x2', {'home': 1.74, 'draw': 3.95, 'away': 5.10}),
                    _snapshot('DraftKings', '1x2', soft_h2h),
                ],
            }

        fx_up_none = {}
        fx_up_watch = div_fixture({'home': 1.66, 'draw': 4.00, 'away': 5.20})   # ~-1.8% divergence -> big5 watch
        fx_up_high = div_fixture({'home': 1.48, 'draw': 4.30, 'away': 6.00})    # ~-9.2% divergence -> big5 high

        # Moderate (HS=none), moderate high-line (HS=watch), and strong total (HS=high) base predictions.
        pred_hs_none = _base_prediction(1.35, 1.15, line=2.5, direction='under')
        pred_hs_watch = _base_prediction(1.80, 1.45, line=3.0, direction='over')
        pred_hs_high = _base_prediction(2.20, 1.70, line=3.5, direction='over')

        cases = (
            # (label, base_pred, wdl, wdl_probs, fixture, exp_up, exp_hs, exp_wdl_focus, exp_score_focus, exp_dims)
            ('strong_core_boundary_065_hs_none', pred_hs_none, 'home',
             {'home': 0.65, 'draw': 0.20, 'away': 0.15}, fx_up_none,
             'none', 'none', 'strong_core', 'core_top3', ['wdl', 'top3']),
            ('strong_core_up_watch_hs_watch', pred_hs_watch, 'home',
             {'home': 0.68, 'draw': 0.18, 'away': 0.14}, fx_up_watch,
             'watch', 'watch', 'strong_core', 'core_top3', ['wdl', 'top3']),
            ('strong_core_hs_high', pred_hs_high, 'home',
             {'home': 0.70, 'draw': 0.18, 'away': 0.12}, fx_up_none,
             'none', 'high', 'strong_core', 'caution_high_scoring', ['wdl']),
            ('core_lower_boundary_055_hs_none', pred_hs_none, 'home',
             {'home': 0.55, 'draw': 0.25, 'away': 0.20}, fx_up_none,
             'none', 'none', 'core', 'core_top3', ['wdl', 'top3']),
            ('core_upper_boundary_below_065_hs_high', pred_hs_high, 'home',
             {'home': 0.649999, 'draw': 0.200001, 'away': 0.15}, fx_up_none,
             'none', 'high', 'core', 'caution_high_scoring', ['wdl']),
            ('caution_upset_from_strong_core_hs_none', pred_hs_none, 'home',
             {'home': 0.70, 'draw': 0.18, 'away': 0.12}, fx_up_high,
             'high', 'none', 'caution_upset', 'core_top3', ['top3']),
            ('caution_upset_at_055_hs_high_falls_back_to_total', pred_hs_high, 'home',
             {'home': 0.55, 'draw': 0.25, 'away': 0.20}, fx_up_high,
             'high', 'high', 'caution_upset', 'caution_high_scoring', ['total']),
            ('skip_tossup_below_055_hs_none', pred_hs_none, 'home',
             {'home': 0.549999, 'draw': 0.250001, 'away': 0.20}, fx_up_none,
             'none', 'none', 'skip_tossup', 'core_top3', ['top3', 'total']),
            ('skip_tossup_hs_high', pred_hs_high, 'away',
             {'home': 0.30, 'draw': 0.22, 'away': 0.48}, fx_up_none,
             'none', 'high', 'skip_tossup', 'caution_high_scoring', ['total']),
        )

        for label, base, wdl, probs, fx, exp_up, exp_hs, exp_wf, exp_ef, exp_dims in cases:
            with self.subTest(case=label):
                pred = copy.deepcopy(base)
                pred['wdl'] = wdl
                pred['wdl_probabilities'] = dict(probs)
                before_pred = copy.deepcopy(pred)
                out = analyze(pred, fixture=fx)
                self.assertEqual(pred, before_pred)
                self.assertFalse(out['prediction_modified'])
                self.assertEqual(out['upset_alert']['level'], exp_up)
                self.assertEqual(out['high_scoring_alert']['level'], exp_hs)
                sf = out['selection_focus']
                self.assertEqual(sf['status'], 'AVAILABLE')
                self.assertEqual(sf['wdl_focus'], exp_wf)
                self.assertEqual(sf['exact_score_focus'], exp_ef)
                self.assertEqual(sf['recommended_dimensions'], exp_dims)
                self.assertEqual(sf['predicted_wdl'], wdl)
                self.assertAlmostEqual(sf['predicted_wdl_probability'], probs[wdl], places=12)

        # Unavailable / ABSTAIN prediction returns UNAVAILABLE selection_focus with empty recommended_dimensions.
        abstained = analyze({'status': 'ABSTAIN', 'matrix': None, 'primary': None}, fixture={})
        self.assertEqual(
            abstained['selection_focus'],
            {'status': 'UNAVAILABLE', 'reason': 'MODEL_ABSTAIN', 'recommended_dimensions': []},
        )

    def test_blowout_risk_and_top_blowout_scores(self):
        # Heavy home favorite (lh=2.8, la=0.5 -> fav win > 0.80, p_margin_ge_3 > 0.35)
        pred = _base_prediction(2.8, 0.5, line=3.5, direction='under')
        out = analyze(pred, fixture={})
        hs = out['high_scoring_alert']
        self.assertIn('BLOWOUT_RISK', hs['triggered_signals'])
        self.assertGreaterEqual(hs['p_margin_ge_3'], 0.25)
        self.assertEqual(len(hs['top_blowout_scores']), 2)
        for score in hs['top_blowout_scores']:
            h, a = map(int, score.split('-'))
            self.assertGreaterEqual(abs(h - a), 3)
        self.assertIn(hs['level'], ('watch', 'high'))

    def test_sharp_soft_divergence_triggers_upset_alert(self):
        pred = _base_prediction(1.9, 1.0, line=2.5, direction='over')
        # Soft book prices home at 1.48 (~65%), sharp books price home at 1.72 (~56%) -> diff ~ -0.09 (<= -0.05 -> high)
        fixture_high = {
            'match_id': 'espn:777001',
            'cutoff_at': '2026-11-30T12:45:00Z',
            'kickoff_at': '2026-11-30T14:00:00Z',
            'market_snapshots': [
                _snapshot('Pinnacle', '1x2', {'home': 1.72, 'draw': 3.90, 'away': 5.00}),
                _snapshot('Betfair Exchange', '1x2', {'home': 1.74, 'draw': 3.95, 'away': 5.10}),
                _snapshot('DraftKings', '1x2', {'home': 1.48, 'draw': 4.50, 'away': 6.80}),
            ],
        }
        out = analyze(pred, fixture=fixture_high)
        up = out['upset_alert']
        self.assertEqual(up['status'], 'AVAILABLE')
        self.assertEqual(up['favorite_side'], 'home')
        self.assertIn('SHARP_SOFT_DIVERGENCE', up['triggered_signals'])
        self.assertEqual(up['level'], 'high')
        self.assertLessEqual(up['signals_detail']['sharp_soft_divergence'], -0.05)
        self.assertEqual(up['signals_detail']['divergence_basis'], 'cross_book_effective_1x2_quotes')
        self.assertEqual(up['signals_detail']['movement_basis'], 'same_book_same_market_time_series')
        self.assertEqual(up['signals_detail']['effective_sharp_books'], ['betfair exchange', 'pinnacle'])
        self.assertEqual(up['signals_detail']['effective_soft_books'], ['draftkings'])
        ranked = sorted(((-prob, h, a) for h, row in enumerate(pred['matrix'])
                         for a, prob in enumerate(row) if h <= a and prob > 0))
        self.assertEqual(up['top_upset_scores'], [f'{h}-{a}' for _, h, a in ranked[:3]])
        for score in up['top_upset_scores']:
            h, a = map(int, score.split('-'))
            self.assertLessEqual(h, a)

        # Missing soft books -> sharp_soft_divergence stays None (never invented)
        fixture_sharp_only = {
            'match_id': 'espn:777001',
            'cutoff_at': '2026-11-30T12:45:00Z',
            'kickoff_at': '2026-11-30T14:00:00Z',
            'market_snapshots': [
                _snapshot('Pinnacle', '1x2', {'home': 1.72, 'draw': 3.90, 'away': 5.00}),
            ],
        }
        out_missing = analyze(pred, fixture=fixture_sharp_only)
        self.assertIsNone(out_missing['upset_alert']['signals_detail']['soft_favorite_prob'])
        self.assertIsNone(out_missing['upset_alert']['signals_detail']['sharp_soft_divergence'])
        self.assertNotIn('SHARP_SOFT_DIVERGENCE', out_missing['upset_alert']['triggered_signals'])

    def test_favorite_drift_movement_triggers_upset_alert(self):
        # Away favorite drifting outward before kickoff (1.55 -> 1.70 -> ~4.5% drop => watch)
        pred = _base_prediction(0.95, 1.85, line=2.5, direction='over')
        fixture = {
            'match_id': 'espn:777001',
            'competition': 'eng.1',
            'home': 'Arsenal',
            'away': 'Brentford',
            'cutoff_at': '2026-11-30T12:45:00Z',
            'kickoff_at': '2026-11-30T14:00:00Z',
            'market_snapshots': [
                _snapshot('Pinnacle', '1x2', {'home': 6.00, 'draw': 4.30, 'away': 1.55},
                          quoted_at='2026-11-30T02:00:00Z', query_time='2026-11-30T02:05:00Z'),
                _snapshot('Pinnacle', '1x2', {'home': 5.00, 'draw': 4.00, 'away': 1.70},
                          quoted_at='2026-11-30T12:00:00Z', query_time='2026-11-30T12:05:00Z'),
            ],
        }
        for row in fixture['market_snapshots']:
            _retain_drift_capture(fixture, row)
        movement = analyze_movement(fixture)
        out = analyze(pred, fixture=fixture, market_movement=movement)
        up = out['upset_alert']
        self.assertEqual(up['favorite_side'], 'away')
        self.assertIn('FAVORITE_DRIFT_MOVEMENT', up['triggered_signals'])
        self.assertLessEqual(up['signals_detail']['favorite_drift_change'], -0.03)
        evidence = up['signals_detail']['favorite_drift_evidence']
        self.assertEqual(evidence['bookmaker'], 'pinnacle')
        self.assertEqual(evidence['provider_host'], 'api.the-odds-api.com')
        self.assertEqual(evidence['first_quoted_at'], '2026-11-30T10:00:00+08:00')
        self.assertEqual(evidence['last_quoted_at'], '2026-11-30T20:00:00+08:00')
        self.assertIn(up['level'], ('watch', 'high'))
        for score in up['top_upset_scores']:
            h, a = map(int, score.split('-'))
            self.assertGreaterEqual(h, a)

    def test_low_total_fragile_favorite_and_no_clear_favorite(self):
        # Low-scoring fragile favorite: lh=1.50, la=0.70 -> total_mean=2.20 <= 2.35, fav_win ~ 0.583, upset ~ 0.417 >= 0.38
        pred_fragile = _base_prediction(1.50, 0.70, line=2.5, direction='under')
        out_fragile = analyze(pred_fragile, fixture={})
        up = out_fragile['upset_alert']
        self.assertEqual(up['status'], 'AVAILABLE')
        self.assertIn('LOW_TOTAL_FRAGILE_FAVORITE', up['triggered_signals'])
        self.assertEqual(up['level'], 'watch')
        self.assertLessEqual(up['signals_detail']['total_mean'], 2.35)
        self.assertGreaterEqual(up['upset_probability'], 0.38)

        # Balanced match (favorite < 0.50) -> NO_CLEAR_FAVORITE / level='none'
        pred_even = _base_prediction(1.30, 1.20, line=2.5, direction='under')
        out_even = analyze(pred_even, fixture={})
        self.assertEqual(out_even['upset_alert']['status'], 'NO_CLEAR_FAVORITE')
        self.assertEqual(out_even['upset_alert']['level'], 'none')
        self.assertIsNone(out_even['upset_alert']['favorite_side'])
        self.assertEqual(out_even['upset_alert']['triggered_signals'], [])

    def test_unavailable_on_abstain_or_missing_matrix_and_read_only_in_pipeline(self):
        for bad in (
            {'status': 'ABSTAIN', 'matrix': None, 'primary': None},
            {'status': 'AVAILABLE', 'matrix': None, 'primary': '1-0'},
            {'status': 'AVAILABLE', 'matrix': [[0.2, 0.2], [0.2, 0.2]], 'primary': '1-0'},
        ):
            before = copy.deepcopy(bad)
            res = analyze(bad, fixture={})
            self.assertEqual(res['status'], 'UNAVAILABLE')
            self.assertFalse(res['prediction_modified'])
            self.assertEqual(res['high_scoring_alert']['status'], 'UNAVAILABLE')
            self.assertEqual(res['upset_alert']['status'], 'UNAVAILABLE')
            self.assertEqual(bad, before)

        # End-to-end integration via prediction_service.run() must attach match_alerts without altering kernel output
        sha = hashlib.sha256(b'verified-pipeline-alerts').hexdigest()
        fixture = {
            'match_id': 'espn:777001',
            'cohort': 'eng.1',
            'stage': 'regular',
            'score_basis': 'regulation_90',
            'cutoff_at': '2026-11-30T12:45:00Z',
            'kickoff_at': '2026-11-30T14:00:00Z',
            'total_quote': {
                'verified': True,
                'match_id': 'espn:777001',
                'provider_match_id': 'evt-777001',
                'bookmaker': 'Pinnacle',
                'market': 'asian_total',
                'line': 3.25,
                'over_odds': 1.85,
                'under_odds': 2.02,
                'quoted_at': '2026-11-30T12:30:00Z',
                'query_time': '2026-11-30T12:35:00Z',
                'source_url': 'https://api.the-odds-api.com/v4/sports/soccer_epl/odds',
                'source_sha256': sha,
            },
            'market_snapshots': [
                _snapshot('Pinnacle', '1x2', {'home': 1.72, 'draw': 4.10, 'away': 4.60}, quoted_at='2026-11-30T12:30:00Z', query_time='2026-11-30T12:35:00Z', sha=sha),
                _snapshot('Pinnacle', 'totals', {'over': 1.85, 'under': 2.02}, line=3.25, quoted_at='2026-11-30T12:30:00Z', query_time='2026-11-30T12:35:00Z', sha=sha),
                _snapshot('DraftKings', '1x2', {'home': 1.48, 'draw': 4.50, 'away': 6.80}, quoted_at='2026-11-30T12:30:00Z', query_time='2026-11-30T12:35:00Z', sha=sha),
            ],
        }
        out = run_prediction(fixture)
        self.assertIn('match_alerts', out)
        self.assertEqual(out['match_alerts']['version'], VERSION)
        self.assertEqual(out['match_alerts']['status'], 'AVAILABLE')
        self.assertFalse(out['match_alerts']['prediction_modified'])
        self.assertEqual(out['primary'], out['model']['primary'])
        self.assertEqual(out['top3'], out['model']['top3'])
        self.assertEqual(out['matrix'], out['model']['matrix'])
        self.assertIn('SHARP_SOFT_DIVERGENCE', out['match_alerts']['upset_alert']['triggered_signals'])

    def test_rejected_invalid_stale_postmatch_unknown_mismatched_and_conflicting_quotes_cannot_alter_prediction_or_upset_alert(self):
        sha = hashlib.sha256(b'clean-base-capture').hexdigest()
        clean_fixture = {
            'match_id': 'espn:777001',
            'cohort': 'eng.1',
            'competition': 'eng.1',
            'stage': 'regular',
            'home': 'Arsenal',
            'away': 'Brentford',
            'score_basis': 'regulation_90',
            'cutoff_at': '2026-11-30T12:45:00Z',
            'kickoff_at': '2026-11-30T14:00:00Z',
            'total_quote': {
                'verified': True,
                'match_id': 'espn:777001',
                'provider_match_id': 'evt-777001',
                'bookmaker': 'Pinnacle',
                'market': 'asian_total',
                'line': 2.5,
                'over_odds': 1.92,
                'under_odds': 1.96,
                'quoted_at': '2026-11-30T12:30:00Z',
                'query_time': '2026-11-30T12:35:00Z',
                'source_url': 'https://api.the-odds-api.com/v4/sports/soccer_epl/odds',
                'source_sha256': sha,
            },
            'market_snapshots': [
                _snapshot('Pinnacle', '1x2', {'home': 1.72, 'draw': 4.00, 'away': 4.80}, quoted_at='2026-11-30T12:30:00Z', query_time='2026-11-30T12:35:00Z', sha=sha),
                _snapshot('Pinnacle', 'totals', {'over': 1.92, 'under': 1.96}, line=2.5, quoted_at='2026-11-30T12:30:00Z', query_time='2026-11-30T12:35:00Z', sha=sha),
            ],
        }
        baseline = run_prediction(clean_fixture)
        self.assertEqual(baseline['status'], 'AVAILABLE')
        self.assertEqual(baseline['match_alerts']['upset_alert']['level'], 'none')
        self.assertEqual(baseline['match_alerts']['upset_alert']['triggered_signals'], [])

        # Inject every class of invalid/rejected extreme soft-book quote (home=1.15 would trigger high divergence if admitted!)
        extreme = {'home': 1.15, 'draw': 8.50, 'away': 18.00}
        other_raw = json.dumps([{
            'id': 'evt-other-999',
            'sport_key': 'soccer_epl',
            'home_team': 'Chelsea',
            'away_team': 'Fulham',
            'commence_time': '2026-11-30T14:00:00Z',
            'bookmakers': [{'key': 'fanduel', 'markets': [
                {'key': 'h2h', 'last_update': '2026-11-30T12:30:00Z', 'outcomes': [
                    {'name': 'Chelsea', 'price': 1.15}, {'name': 'Draw', 'price': 8.50}, {'name': 'Fulham', 'price': 18.00},
                ]},
            ]}],
        }])
        other_sha = hashlib.sha256(other_raw.encode()).hexdigest()

        adversarial_cases = {
            'stale_over_1_day_soft_and_same_book': [
                _snapshot('DraftKings', '1x2', extreme, quoted_at='2026-11-28T10:00:00Z', query_time='2026-11-28T10:05:00Z', sha=sha),
                _snapshot('Pinnacle', '1x2', extreme, quoted_at='2026-11-28T10:00:00Z', query_time='2026-11-28T10:05:00Z', sha=sha),
            ],
            'post_match_quote': [
                _snapshot('DraftKings', '1x2', extreme, quoted_at='2026-11-30T16:30:00Z', query_time='2026-11-30T16:35:00Z', sha=sha),
            ],
            'unknown_or_insecure_source': [
                dict(_snapshot('DraftKings', '1x2', extreme, quoted_at='2026-11-30T12:30:00Z', query_time='2026-11-30T12:35:00Z', sha=sha), source_url='http://insecure.local/odds'),
                dict(_snapshot('WilliamHill', '1x2', extreme, quoted_at='2026-11-30T12:30:00Z', query_time='2026-11-30T12:35:00Z', sha=sha), source_sha256='not-a-sha'),
            ],
            'mismatched_match_id_and_raw_event': [
                dict(_snapshot('DraftKings', '1x2', extreme, quoted_at='2026-11-30T12:30:00Z', query_time='2026-11-30T12:35:00Z', sha=sha), match_id='espn:999999'),
                dict(_snapshot('FanDuel', '1x2', extreme, quoted_at='2026-11-30T12:30:00Z', query_time='2026-11-30T12:35:00Z', sha=other_sha), provider_match_id='evt-other-999'),
            ],
            'same_instant_conflicting_quotes': [
                _snapshot('DraftKings', '1x2', extreme, quoted_at='2026-11-30T12:30:00Z', query_time='2026-11-30T12:35:00Z', sha=sha),
                _snapshot('DraftKings', '1x2', {'home': 1.72, 'draw': 4.00, 'away': 4.80}, quoted_at='2026-11-30T12:30:00Z', query_time='2026-11-30T12:36:00Z', sha=sha),
            ],
        }

        for label, extra_snaps in adversarial_cases.items():
            with self.subTest(case=label):
                fx = copy.deepcopy(clean_fixture)
                fx['market_snapshots'].extend(extra_snaps)
                if label == 'mismatched_match_id_and_raw_event':
                    fx['quote_source_evidence'] = {other_sha: {'payload': other_raw}}
                out = run_prediction(fx)
                self.assertEqual(out['primary'], baseline['primary'])
                self.assertEqual(out['top3'], baseline['top3'])
                self.assertEqual(out['matrix_hash'], baseline['matrix_hash'])
                self.assertEqual(out['pooled_h2h_books'], ['pinnacle'])
                up = out['match_alerts']['upset_alert']
                self.assertEqual(up['level'], 'none')
                self.assertEqual(up['triggered_signals'], [])
                self.assertIsNone(up['signals_detail']['sharp_soft_divergence'])
                self.assertEqual(up['signals_detail']['effective_soft_books'], [])

        # Confirm a legitimate valid soft book divergence STILL triggers cleanly!
        valid_fx = copy.deepcopy(clean_fixture)
        valid_fx['market_snapshots'].append(
            _snapshot('DraftKings', '1x2', {'home': 1.48, 'draw': 4.50, 'away': 6.80},
                      quoted_at='2026-11-30T12:30:00Z', query_time='2026-11-30T12:35:00Z', sha=sha)
        )
        valid_out = run_prediction(valid_fx)
        self.assertIn('SHARP_SOFT_DIVERGENCE', valid_out['match_alerts']['upset_alert']['triggered_signals'])
        self.assertEqual(valid_out['match_alerts']['upset_alert']['signals_detail']['effective_soft_books'], ['draftkings'])

    def test_old_snapshots_outside_lookback_window_do_not_mask_valid_recent_movement(self):
        sha = hashlib.sha256(b'recent-movement-window-test').hexdigest()
        recent_fixture = {
            'match_id': 'espn:777002',
            'cohort': 'eng.1',
            'competition': 'eng.1',
            'stage': 'regular',
            'home': 'Arsenal',
            'away': 'Brentford',
            'score_basis': 'regulation_90',
            'cutoff_at': '2026-11-30T12:45:00Z',
            'kickoff_at': '2026-11-30T14:00:00Z',
            'total_quote': {
                'verified': True,
                'match_id': 'espn:777002',
                'provider_match_id': 'evt-777002',
                'bookmaker': 'Pinnacle',
                'market': 'asian_total',
                'line': 3.0,
                'over_odds': 1.80,
                'under_odds': 2.12,
                'quoted_at': '2026-11-30T12:30:00Z',
                'query_time': '2026-11-30T12:35:00Z',
                'source_url': 'https://api.the-odds-api.com/v4/sports/soccer_epl/odds',
                'source_sha256': sha,
            },
            'market_snapshots': [
                # Cutoff - 45m -> Cutoff - 15m: valid over shortening AND valid home favorite drift
                _snapshot('Pinnacle', 'totals', {'over': 2.05, 'under': 1.85}, line=3.0,
                          quoted_at='2026-11-30T12:00:00Z', query_time='2026-11-30T12:05:00Z', sha=sha),
                _snapshot('Pinnacle', 'totals', {'over': 1.80, 'under': 2.12}, line=3.0,
                          quoted_at='2026-11-30T12:30:00Z', query_time='2026-11-30T12:35:00Z', sha=sha),
                _snapshot('Pinnacle', '1x2', {'home': 1.55, 'draw': 4.30, 'away': 6.00},
                          quoted_at='2026-11-30T12:00:00Z', query_time='2026-11-30T12:05:00Z', sha=sha),
                _snapshot('Pinnacle', '1x2', {'home': 1.72, 'draw': 3.95, 'away': 4.90},
                          quoted_at='2026-11-30T12:30:00Z', query_time='2026-11-30T12:35:00Z', sha=sha),
            ],
        }
        for snap in recent_fixture['market_snapshots']:
            snap['match_id'] = 'espn:777002'
            snap['provider_match_id'] = 'evt-777002'
        early_total, late_total, early_win, late_win = recent_fixture['market_snapshots']
        _retain_drift_capture(recent_fixture, early_total, early_win)
        current_sha = _retain_drift_capture(recent_fixture, late_total, late_win)
        recent_fixture['total_quote'].update(source_sha256=current_sha, quote_time_basis='provider_last_update')

        base_out = run_prediction(recent_fixture)
        self.assertIn('OVER_ODDS_SHORTENING', base_out['match_alerts']['high_scoring_alert']['triggered_signals'])
        self.assertIn('FAVORITE_DRIFT_MOVEMENT', base_out['match_alerts']['upset_alert']['triggered_signals'])

        # Append 2-day-old snapshots for the exact same bookmaker/market/line ->
        # Core prediction AND both movement alerts MUST stay identical!
        with_old = copy.deepcopy(recent_fixture)
        old_tot = _snapshot('Pinnacle', 'totals', {'over': 1.95, 'under': 1.95}, line=3.0,
                            quoted_at='2026-11-28T12:00:00Z', query_time='2026-11-28T12:05:00Z', sha=sha)
        old_h2h = _snapshot('Pinnacle', '1x2', {'home': 1.65, 'draw': 4.05, 'away': 5.20},
                            quoted_at='2026-11-28T12:00:00Z', query_time='2026-11-28T12:05:00Z', sha=sha)
        for snap in (old_tot, old_h2h):
            snap['match_id'] = 'espn:777002'
            snap['provider_match_id'] = 'evt-777002'
        _retain_drift_capture(with_old, old_tot, old_h2h)
        with_old['market_snapshots'].extend([old_tot, old_h2h])

        old_out = run_prediction(with_old)
        self.assertEqual(old_out['primary'], base_out['primary'])
        self.assertEqual(old_out['top3'], base_out['top3'])
        self.assertEqual(old_out['matrix_hash'], base_out['matrix_hash'])
        self.assertIn('OVER_ODDS_SHORTENING', old_out['match_alerts']['high_scoring_alert']['triggered_signals'])
        self.assertIn('FAVORITE_DRIFT_MOVEMENT', old_out['match_alerts']['upset_alert']['triggered_signals'])
        self.assertAlmostEqual(
            old_out['match_alerts']['high_scoring_alert']['signals_detail']['over_implied_prob_shift'],
            base_out['match_alerts']['high_scoring_alert']['signals_detail']['over_implied_prob_shift'],
            places=6,
        )
        self.assertAlmostEqual(
            old_out['match_alerts']['upset_alert']['signals_detail']['favorite_drift_change'],
            base_out['match_alerts']['upset_alert']['signals_detail']['favorite_drift_change'],
            places=6,
        )

        # Even if a caller passes an unbounded analyze_movement(with_old, max_lookback=None),
        # match_alerts.analyze() still recovers the in-window signals!
        unbounded_mov = analyze_movement(with_old, max_lookback=None)
        direct_alerts = analyze(old_out['model'], fixture=with_old, market_movement=unbounded_mov)
        self.assertIn('OVER_ODDS_SHORTENING', direct_alerts['high_scoring_alert']['triggered_signals'])
        self.assertIn('FAVORITE_DRIFT_MOVEMENT', direct_alerts['upset_alert']['triggered_signals'])


class VerifiedFavoriteDriftTests(unittest.TestCase):
    def setUp(self):
        self.prediction = _base_prediction(1.9, 1.0)
        self.fixture = {
            'match_id': 'espn:777001',
            'cohort': 'eng.1',
            'competition': 'eng.1',
            'stage': 'regular',
            'home': 'Arsenal',
            'away': 'Brentford',
            'score_basis': 'regulation_90',
            'cutoff_at': '2026-11-30T12:45:00Z',
            'kickoff_at': '2026-11-30T14:00:00Z',
            'source_evidence': {'alert_history_1x2': []},
        }
        self.live = _snapshot('Pinnacle', '1x2', {'home': 1.72, 'draw': 4.00, 'away': 4.80},
                              quoted_at='2026-11-30T12:00:00Z', query_time='2026-11-30T12:05:00Z')
        total = dict(self.live, market='totals', line=3.0, decimal_odds={'over': 1.82, 'under': 2.06})
        _retain_drift_capture(self.fixture, self.live, total)
        self.fixture['market_snapshots'] = [self.live, total]
        self.fixture['total_quote'] = dict(total, verified=True, market='asian_total',
                                           over_odds=1.82, under_odds=2.06)

    def history(self, **overrides):
        row = _snapshot('Pinnacle', '1x2', {'home': 1.45, 'draw': 4.80, 'away': 7.00},
                        quoted_at='2026-11-30T02:00:00Z', query_time='2026-11-30T02:05:00Z')
        row.update(overrides)
        _retain_drift_capture(self.fixture, row, inline=True)
        return row

    def assertNoDrift(self, *, prediction=None, movement=None):
        alert = analyze(prediction or self.prediction, self.fixture, movement)['upset_alert']
        self.assertNotIn('FAVORITE_DRIFT_MOVEMENT', alert['triggered_signals'])
        self.assertIsNone(alert['signals_detail']['favorite_drift_change'])
        self.assertIsNone(alert['signals_detail']['favorite_drift_evidence'])

    def test_alert_history_pairs_with_actual_core_quote_without_entering_live_calculations(self):
        baseline = run_prediction(self.fixture)
        self.assertEqual(baseline['status'], 'AVAILABLE')
        self.assertTrue(baseline['formal_kpi_eligible'])
        earlier = self.history(
            decimal_odds={'home': 1.65, 'draw': 4.20, 'away': 5.00},
            origin_cutoff_at='2026-11-30T02:06:00Z', origin_created_at='2026-11-30T02:07:00Z',
            origin_market_max_age_seconds=3600,
        )
        # This different book is recent enough to enter the live model if read from the wrong field.
        other_book = self.history(bookmaker='DraftKings', quoted_at='2026-11-30T11:54:00Z',
                                  query_time='2026-11-30T11:55:00Z')
        self.fixture['source_evidence']['alert_history_1x2'] = [other_book, earlier]
        source_before = copy.deepcopy(self.fixture)
        run = run_prediction(self.fixture)
        self.assertEqual(self.fixture, source_before)
        for field in ('primary', 'top3', 'wdl', 'wdl_probabilities', 'full_win_total', 'matrix_hash',
                      'formal_kpi_eligible', 'market_movement', 'book_provenance', 'pooled_h2h_books'):
            self.assertEqual(run[field], baseline[field], field)
        self.assertEqual(json.dumps(run['match_alerts']['high_scoring_alert']),
                         json.dumps(baseline['match_alerts']['high_scoring_alert']))
        alert = run['match_alerts']['upset_alert']
        self.assertIn('FAVORITE_DRIFT_MOVEMENT', alert['triggered_signals'])
        self.assertEqual(alert['level'], 'watch')
        self.assertGreater(alert['signals_detail']['favorite_drift_change'], -0.03)
        self.assertLessEqual(alert['signals_detail']['favorite_drift_change'], -0.02)
        self.assertEqual(alert['signals_detail']['favorite_drift_evidence'], {
            'bookmaker': 'pinnacle',
            'provider_host': 'api.the-odds-api.com',
            'provider_match_id': self.live['provider_match_id'],
            'first_quoted_at': '2026-11-30T10:00:00+08:00',
            'first_query_time': '2026-11-30T10:05:00+08:00',
            'first_source_sha256': earlier['source_sha256'],
            'last_quoted_at': '2026-11-30T20:00:00+08:00',
            'last_query_time': '2026-11-30T20:05:00+08:00',
            'last_source_sha256': self.live['source_sha256'],
            'cutoff_at': '2026-11-30T20:45:00+08:00',
        })

    def test_unverified_supplied_comparison_and_normalized_quote_cannot_supply_history(self):
        older = self.history()
        forged = {'comparisons': [{
            'bookmaker': older['bookmaker'], 'market': '1x2', 'line': None,
            'first_quoted_at': older['quoted_at'], 'last_quoted_at': self.live['quoted_at'],
            'first_decimal_odds': older['decimal_odds'], 'last_decimal_odds': self.live['decimal_odds'],
        }]}
        self.assertNoDrift(movement=forged)
        older.pop('source_evidence')
        self.fixture['market_snapshots'].append(older)
        self.assertNoDrift(movement=analyze_movement(self.fixture))

    def test_ineligible_historical_rows_cannot_pair_with_core(self):
        valid = self.history()
        for label, row in {
            'more_than_24_hours': self.history(quoted_at='2026-11-29T12:44:59Z', query_time='2026-11-29T12:50:00Z'),
            'captured_after_cutoff': self.history(query_time='2026-11-30T12:46:00Z'),
            'captured_after_live_anchor': self.history(query_time='2026-11-30T12:06:00Z'),
            'captured_before_quote': self.history(query_time='2026-11-30T01:59:00Z'),
            'capture_time_is_not_quote_time': self.history(query_time=valid['quoted_at']),
            'post_kickoff': self.history(quoted_at='2026-11-30T14:01:00Z', query_time='2026-11-30T14:02:00Z'),
            'origin_created_after_cutoff': self.history(
                origin_cutoff_at='2026-11-30T02:06:00Z', origin_created_at='2026-11-30T12:46:00Z',
            ),
            'origin_created_after_effective_capture': self.history(
                origin_cutoff_at='2026-11-30T02:06:00Z', origin_created_at='2026-11-30T12:05:01Z',
            ),
            'origin_clock_order_conflict': self.history(
                origin_cutoff_at='2026-11-30T02:08:00Z', origin_created_at='2026-11-30T02:07:00Z',
            ),
            'stale_at_original_cutoff': self.history(
                origin_cutoff_at='2026-11-30T03:00:01Z', origin_created_at='2026-11-30T03:05:00Z',
            ),
            'stale_under_original_policy': self.history(
                origin_cutoff_at='2026-11-30T02:06:00Z', origin_created_at='2026-11-30T02:07:00Z',
                origin_market_max_age_seconds=300,
            ),
            'identity_review_not_yet_available_at_original_cutoff': self.history(
                origin_cutoff_at='2026-11-30T02:06:00Z', origin_created_at='2026-11-30T02:07:00Z',
                identity_alias_review={'reviewed_at': '2026-11-30T02:15:00Z'},
            ),
            'other_fixture': dict(valid, match_id='espn:999999'),
            'other_book': self.history(bookmaker='DraftKings'),
            'other_market': dict(valid, market='asian_handicap'),
            'other_period': dict(valid, period='first_half'),
            'event_id_not_in_source': dict(valid, provider_match_id='evt-not-in-source'),
            'event_id_not_in_core': self.history(provider_match_id='evt-not-in-core'),
            'invalid_checksum': dict(valid, source_sha256='f' * 64),
            'uncertified_source': self.history(source_url='https://unreviewed.example/odds'),
            'credential_url': self.history(source_url=self.live['source_url'] + '?apikey=test-only'),
            'prices_disagree_with_source': dict(valid, decimal_odds={'home': 1.25, 'draw': 7.00, 'away': 12.00}),
            'quote_time_disagrees_with_source': dict(valid, quoted_at='2026-11-30T01:59:00Z'),
            'query_time_disagrees_with_source': dict(valid, query_time='2026-11-30T02:06:00Z'),
            'proxy_basis': dict(valid, quote_time_basis='capture_time_proxy'),
        }.items():
            with self.subTest(label=label):
                self.fixture['source_evidence']['alert_history_1x2'] = [row]
                self.assertNoDrift()

    def test_malformed_sidecar_rows_do_not_break_valid_alert_evidence(self):
        earlier = self.history()
        malformed_payload = json.dumps([{'id': earlier['provider_match_id'], 'bookmakers': [None]}])
        malformed_sha = hashlib.sha256(malformed_payload.encode()).hexdigest()
        rows = [
            None, [], dict(earlier, provider_match_id=[]), dict(earlier, source_sha256={}),
            dict(earlier, market=['1x2']),
            dict(earlier, decimal_odds={'home': 10 ** 1000, 'draw': 4.20, 'away': 5.00}),
            dict(earlier, source_sha256=malformed_sha, source_evidence={'payload': malformed_payload}),
            earlier,
        ]
        self.fixture['source_evidence']['alert_history_1x2'] = rows
        alert = analyze(self.prediction, self.fixture)['upset_alert']
        self.assertIn('FAVORITE_DRIFT_MOVEMENT', alert['triggered_signals'])
        self.assertEqual(alert['signals_detail']['favorite_drift_evidence']['first_source_sha256'],
                         earlier['source_sha256'])

    def test_earlier_snapshot_available_at_effective_capture_boundary(self):
        earlier = self.history(origin_cutoff_at='2026-11-30T02:06:00Z',
                               origin_created_at=self.live['query_time'])
        self.fixture['source_evidence']['alert_history_1x2'] = [earlier]
        alert = analyze(self.prediction, self.fixture)['upset_alert']
        self.assertIn('FAVORITE_DRIFT_MOVEMENT', alert['triggered_signals'])

    def test_payload_only_legacy_row_needs_an_independent_bound_capture_receipt(self):
        earlier = self.history()
        proof = earlier.pop('source_evidence')
        self.fixture['quote_source_evidence'][earlier['source_sha256']] = {'payload': proof['payload']}
        earlier['captured_at'] = earlier['query_time']
        earlier['request_started_at'] = earlier['quoted_at']
        self.fixture['market_snapshots'].append(earlier)
        self.assertNoDrift()

        receipt = dict(sha256=earlier['source_sha256'], url=earlier['source_url'],
                       captured_at=earlier['query_time'], requested_at=earlier['query_time'])
        for invalid in (None, {}, dict(receipt, sha256='a' * 64), dict(receipt, url='https://example.org/'),
                        dict(receipt, captured_at=None), dict(receipt, requested_at='not-a-clock'),
                        dict(receipt, request_started_at='2026-11-30T02:00:00'),
                        dict(receipt, query_time='2026-11-30T02:05:01Z'),
                        dict(receipt, request_started_at='2026-11-30T02:05:01Z')):
            with self.subTest(receipt=invalid):
                earlier['capture_receipt'] = invalid
                self.assertNoDrift()
        earlier['capture_receipt'] = receipt
        alert = analyze(self.prediction, self.fixture)['upset_alert']
        self.assertIn('FAVORITE_DRIFT_MOVEMENT', alert['triggered_signals'])
        self.assertEqual(alert['signals_detail']['favorite_drift_evidence']['first_source_sha256'], receipt['sha256'])

    def test_history_and_actual_market_anchor_keep_their_inclusive_age_limits(self):
        self.fixture['cutoff_at'] = '2026-11-30T13:00:00Z'
        edge = self.history(quoted_at='2026-11-29T13:00:00Z', query_time='2026-11-29T13:05:00Z')
        self.fixture['source_evidence']['alert_history_1x2'] = [edge]
        alert = analyze(self.prediction, self.fixture)['upset_alert']
        self.assertIn('FAVORITE_DRIFT_MOVEMENT', alert['triggered_signals'])
        expired = self.history(quoted_at='2026-11-29T12:59:59Z', query_time='2026-11-29T13:05:00Z')
        self.fixture['source_evidence']['alert_history_1x2'] = [expired]
        self.assertNoDrift()
        self.fixture['source_evidence']['alert_history_1x2'] = [self.history()]
        self.fixture['cutoff_at'] = '2026-11-30T13:00:01Z'
        self.assertNoDrift()

    def test_history_receipt_binds_the_original_url_and_sha(self):
        row = self.history()
        raw = row['source_evidence']
        for override in ({'url': None}, {'url': 'https://example.org/same-bytes'},
                         {'sha256': 'f' * 64}):
            with self.subTest(override=override):
                self.fixture['source_evidence']['alert_history_1x2'] = [dict(row, source_evidence={**raw, **override})]
                self.assertNoDrift()
        without_url = {key: value for key, value in raw.items() if key != 'url'}
        self.fixture['source_evidence']['alert_history_1x2'] = [dict(row, source_evidence=without_url)]
        self.assertNoDrift()

    def test_two_fetches_of_the_same_bytes_need_distinct_positive_receipts(self):
        row = self.history()
        original = row.pop('source_evidence')
        receipt = {key: original[key] for key in ('sha256', 'url', 'query_time')}
        self.fixture['quote_source_evidence'][receipt['sha256']] = dict(original, query_time='2026-11-30T12:06:00Z')
        for evidence in ({'source_evidence': original}, {'capture_receipt': receipt}):
            with self.subTest(source=list(evidence)):
                self.fixture['source_evidence']['alert_history_1x2'] = [dict(row, **evidence)]
                alert = analyze(self.prediction, self.fixture)['upset_alert']
                self.assertIn('FAVORITE_DRIFT_MOVEMENT', alert['triggered_signals'])
                self.assertEqual(alert['signals_detail']['favorite_drift_evidence']['first_source_sha256'],
                                 receipt['sha256'])
        self.fixture['source_evidence']['alert_history_1x2'] = [row]
        self.assertNoDrift()

    def test_deduplicated_alert_history_evidence_verifies_drift_and_rejects_tampering(self):
        legacy = self.history(
            origin_cutoff_at='2026-11-30T02:06:00Z', origin_created_at='2026-11-30T02:07:00Z',
            origin_market_max_age_seconds=3600,
        )
        # First confirm legacy inline row without alert_history_evidence passes identically.
        self.fixture['source_evidence'] = {'alert_history_1x2': [copy.deepcopy(legacy)]}
        legacy_alert = analyze(self.prediction, self.fixture)['upset_alert']
        self.assertIn('FAVORITE_DRIFT_MOVEMENT', legacy_alert['triggered_signals'])
        expected_drift = legacy_alert['signals_detail']['favorite_drift_change']
        expected_evidence = legacy_alert['signals_detail']['favorite_drift_evidence']

        # Build deduplicated row: receipts on row, raw payloads only in alert_history_evidence.
        raw_quote = legacy.pop('source_evidence')
        quote_sha = raw_quote['sha256']
        quote_receipt = {k: raw_quote[k] for k in ('sha256', 'url', 'query_time')}
        id_payload = json.dumps({
            'leagues': [{'slug': 'eng.1'}],
            'events': [{'id': '777001', 'date': self.fixture['kickoff_at'], 'competitions': [{'competitors': [
                {'homeAway': 'home', 'team': {'id': '1', 'displayName': 'Arsenal'}},
                {'homeAway': 'away', 'team': {'id': '2', 'displayName': 'Brentford'}},
            ]}]}],
        })
        id_sha = hashlib.sha256(id_payload.encode('utf-8')).hexdigest()
        id_url = 'https://site.api.espn.com/apis/site/v2/sports/soccer/eng.1/scoreboard'
        id_receipt = {'sha256': id_sha, 'url': id_url, 'captured_at': legacy['query_time']}
        dedup_row = dict(legacy, capture_receipt=quote_receipt, identity_receipt=id_receipt)
        pool = {
            quote_sha: {'sha256': quote_sha, 'url': raw_quote['url'], 'payload': raw_quote['payload']},
            id_sha: {'sha256': id_sha, 'url': id_url, 'payload': id_payload},
        }
        self.fixture['source_evidence'] = {'alert_history_1x2': [dedup_row], 'alert_history_evidence': pool}
        dedup_alert = analyze(self.prediction, self.fixture)['upset_alert']
        self.assertIn('FAVORITE_DRIFT_MOVEMENT', dedup_alert['triggered_signals'])
        self.assertEqual(dedup_alert['signals_detail']['favorite_drift_change'], expected_drift)
        self.assertEqual(dedup_alert['signals_detail']['favorite_drift_evidence'], expected_evidence)

        # Every tamper or missing-pool or cross-cache conflict case must fail closed.
        tamper_cases = (
            ('tampered_quote_payload', lambda f: f['source_evidence']['alert_history_evidence'][quote_sha].update(payload='[]')),
            ('tampered_quote_url', lambda f: f['source_evidence']['alert_history_evidence'][quote_sha].update(url='https://evil.example/odds')),
            ('tampered_quote_sha', lambda f: f['source_evidence']['alert_history_evidence'][quote_sha].update(sha256='0' * 64)),
            ('missing_quote_pool_entry', lambda f: f['source_evidence']['alert_history_evidence'].pop(quote_sha)),
            ('tampered_id_payload', lambda f: f['source_evidence']['alert_history_evidence'][id_sha].update(payload='{"events":[]}')),
            ('tampered_id_url', lambda f: f['source_evidence']['alert_history_evidence'][id_sha].update(url='https://evil.example/id')),
            ('missing_id_pool_entry', lambda f: f['source_evidence']['alert_history_evidence'].pop(id_sha)),
            ('tampered_capture_receipt_clock', lambda f: f['source_evidence']['alert_history_1x2'][0]['capture_receipt'].update(query_time='2026-11-30T02:05:01Z')),
            ('tampered_capture_receipt_sha', lambda f: f['source_evidence']['alert_history_1x2'][0]['capture_receipt'].update(sha256='1' * 64)),
            ('tampered_id_receipt_clock', lambda f: f['source_evidence']['alert_history_1x2'][0]['identity_receipt'].update(captured_at='2026-11-30T02:06:01Z')),
            ('tampered_id_receipt_sha', lambda f: f['source_evidence']['alert_history_1x2'][0]['identity_receipt'].update(sha256='2' * 64)),
            ('cross_cache_payload_conflict', lambda f: f['quote_source_evidence'].__setitem__(id_sha, {'sha256': id_sha, 'url': id_url, 'payload': '{"events":[]}', 'captured_at': '2026-11-30T12:05:00Z'})),
            ('cross_cache_url_conflict', lambda f: f['quote_source_evidence'].__setitem__(id_sha, {'sha256': id_sha, 'url': 'https://site.api.espn.com/other', 'payload': id_payload, 'captured_at': '2026-11-30T12:05:00Z'})),
            ('cross_cache_urlless_history_cannot_mask_quote_url', lambda f: (
                f['source_evidence']['alert_history_evidence'][id_sha].pop('url'),
                f['quote_source_evidence'].__setitem__(id_sha, {'sha256': id_sha, 'url': 'https://site.api.espn.com/other', 'payload': id_payload}),
            )),
        )
        base_fixture = copy.deepcopy(self.fixture)
        for label, mutate in tamper_cases:
            with self.subTest(case=label):
                self.fixture = copy.deepcopy(base_fixture)
                mutate(self.fixture)
                self.assertNoDrift()
        # Same sha in both caches with identical bytes/URL (e.g. live capture at later timestamp) succeeds cleanly.
        self.fixture = copy.deepcopy(base_fixture)
        self.fixture['quote_source_evidence'][id_sha] = {
            'sha256': id_sha, 'url': id_url, 'payload': id_payload, 'captured_at': '2026-11-30T12:05:00Z',
        }
        shared_alert = analyze(self.prediction, self.fixture)['upset_alert']
        self.assertIn('FAVORITE_DRIFT_MOVEMENT', shared_alert['triggered_signals'])
        self.assertEqual(shared_alert['signals_detail']['favorite_drift_change'], expected_drift)

        # Non-regular file paths (directory, FIFO, character device) in either pool must fail closed
        # before any read_bytes() call, while a matching regular file still succeeds.
        with tempfile.TemporaryDirectory() as temp:
            for label, mutate in (
                ('quote_pool_directory_file', lambda f: f['quote_source_evidence'].__setitem__(
                    id_sha, {'sha256': id_sha, 'url': id_url, 'file': temp, 'captured_at': '2026-11-30T12:05:00Z'},
                )),
                ('history_pool_directory_file', lambda f: (
                    f['quote_source_evidence'].__setitem__(
                        id_sha, {'sha256': id_sha, 'url': id_url, 'payload': id_payload, 'captured_at': '2026-11-30T12:05:00Z'},
                    ),
                    f['source_evidence']['alert_history_evidence'].__setitem__(
                        id_sha, {'sha256': id_sha, 'url': id_url, 'file': temp},
                    ),
                )),
            ):
                with self.subTest(case=label):
                    self.fixture = copy.deepcopy(base_fixture)
                    mutate(self.fixture)
                    self.assertNoDrift()

            for label, mode in (('fifo_device', stat.S_IFIFO | 0o600), ('char_device', stat.S_IFCHR | 0o666)):
                with self.subTest(case=label):
                    self.fixture = copy.deepcopy(base_fixture)
                    self.fixture['quote_source_evidence'][id_sha] = {
                        'sha256': id_sha, 'url': id_url, 'file': '/dev/zero', 'captured_at': '2026-11-30T12:05:00Z',
                    }
                    with patch.object(Path, 'stat', return_value=SimpleNamespace(st_mode=mode)), \
                            patch.object(Path, 'read_bytes', side_effect=AssertionError('must not read non-regular file')):
                        self.assertNoDrift()

            regular_file = Path(temp) / 'identity.json'
            regular_file.write_text(id_payload, encoding='utf-8')
            self.fixture = copy.deepcopy(base_fixture)
            self.fixture['quote_source_evidence'][id_sha] = {
                'sha256': id_sha, 'url': id_url, 'file': str(regular_file), 'captured_at': '2026-11-30T12:05:00Z',
            }
            file_backed = analyze(self.prediction, self.fixture)['upset_alert']
            self.assertIn('FAVORITE_DRIFT_MOVEMENT', file_backed['triggered_signals'])
            self.assertEqual(file_backed['signals_detail']['favorite_drift_change'], expected_drift)

    def test_clock_donor_must_authenticate_its_own_payload_or_file(self):
        earlier = self.history()
        original = earlier['source_evidence']
        primary = {key: value for key, value in original.items() if key != 'query_time'}
        receipt = {key: original[key] for key in ('sha256', 'url', 'query_time')}
        with tempfile.TemporaryDirectory() as temp:
            good = Path(temp) / 'quote.json'
            bad = Path(temp) / 'different.json'
            good.write_bytes(original['payload'].encode('utf-8'))
            bad.write_bytes(b'[]')
            cases = (
                ({}, True), ({'payload': original['payload']}, True), ({'file': str(good)}, True),
                ({'payload': '[]'}, False), ({'file': str(bad)}, False),
                ({'payload': original['payload'], 'file': str(bad)}, False),
                ({'payload': '[]', 'file': str(good)}, False),
                ({'file': str(Path(temp) / 'missing.json')}, False),
            )
            for carrier in ('evidence', 'cache', 'capture_receipt', 'nested_receipt'):
                for raw, valid in cases:
                    with self.subTest(carrier=carrier, representation=list(raw), valid=valid):
                        row = dict(earlier, source_evidence=primary)
                        cache = self.fixture['quote_source_evidence']
                        donor = dict(receipt, **raw)
                        if carrier == 'cache':
                            cache[receipt['sha256']] = donor
                        elif carrier == 'nested_receipt':
                            row['source_evidence'] = dict(primary, capture_receipt=donor)
                        else:
                            row[carrier] = donor
                        self.fixture['source_evidence']['alert_history_1x2'] = [row]
                        if valid:
                            alert = analyze(self.prediction, self.fixture)['upset_alert']
                            self.assertIn('FAVORITE_DRIFT_MOVEMENT', alert['triggered_signals'])
                            self.assertEqual(alert['signals_detail']['favorite_drift_evidence']['first_source_sha256'],
                                             receipt['sha256'])
                        else:
                            self.assertNoDrift()
                        cache.pop(receipt['sha256'], None)

    def test_good_receipt_does_not_rescue_another_timed_response_with_different_bytes(self):
        earlier = self.history()
        original = earlier['source_evidence']
        receipt = {key: original[key] for key in ('sha256', 'url', 'query_time')}
        for bad_field in ('source_evidence', 'evidence', 'capture_receipt', 'cache'):
            with self.subTest(bad_field=bad_field):
                row = dict(earlier, evidence=original, capture_receipt=receipt)
                bad = dict(original, payload='[]')
                if bad_field == 'cache':
                    self.fixture['quote_source_evidence'][receipt['sha256']] = bad
                else:
                    row[bad_field] = bad
                self.fixture['source_evidence']['alert_history_1x2'] = [row]
                self.assertNoDrift()
                self.fixture['quote_source_evidence'].pop(receipt['sha256'], None)

    def test_shared_identity_bytes_cannot_hide_a_contradictory_request_clock(self):
        row = self.history()
        payload = '{"events":[]}'
        sha = hashlib.sha256(payload.encode()).hexdigest()
        receipt = dict(url='https://site.api.espn.com/apis/site/v2/sports/soccer/eng.1/scoreboard',
                       sha256=sha, captured_at=row['query_time'])
        row['identity_receipt'] = receipt
        self.fixture['source_evidence']['alert_history_1x2'] = [row]
        cache = self.fixture['quote_source_evidence']
        cache[sha] = dict(receipt, payload=payload, captured_at='2026-11-30T12:06:00Z')
        alert = analyze(self.prediction, self.fixture)['upset_alert']
        self.assertIn('FAVORITE_DRIFT_MOVEMENT', alert['triggered_signals'])
        cache[sha] = dict(receipt, payload=payload, requested_at='2026-11-30T02:05:01Z')
        self.assertNoDrift()

    def test_valid_receipt_does_not_mask_a_conflicting_request_on_another_copy(self):
        earlier = self.history()
        proof = earlier['source_evidence']
        receipt = {key: proof[key] for key in ('sha256', 'url', 'query_time')}
        bad = dict(receipt, requested_at='2026-11-30T02:05:01Z')
        for field in ('source_evidence', 'evidence', 'capture_receipt', 'normalized', 'cached', 'nested'):
            with self.subTest(field=field):
                row = dict(earlier, capture_receipt=receipt)
                if field == 'normalized':
                    row['request_started_at'] = bad['requested_at']
                elif field == 'cached':
                    self.fixture['quote_source_evidence'][receipt['sha256']] = dict(proof, **bad)
                elif field == 'nested':
                    row['source_evidence'] = dict(proof, capture_receipt=bad)
                else:
                    row[field] = dict(proof, **bad) if field != 'capture_receipt' else bad
                self.fixture['source_evidence']['alert_history_1x2'] = [row]
                self.assertNoDrift()
                self.fixture['quote_source_evidence'].pop(receipt['sha256'], None)

    def test_only_evidence_available_at_the_actual_anchor_enters_the_series(self):
        first = self.history()
        self.fixture['source_evidence']['alert_history_1x2'] = [first]
        original = analyze(self.prediction, self.fixture)['upset_alert']
        self.assertIn('FAVORITE_DRIFT_MOVEMENT', original['triggered_signals'])
        # The later capture disagrees at the first quote's instant, after the actual endpoint.
        conflict = self.history(query_time='2026-11-30T12:05:01Z', decimal_odds=self.live['decimal_odds'])
        self.fixture['source_evidence']['alert_history_1x2'].append(conflict)
        self.assertEqual(analyze(self.prediction, self.fixture)['upset_alert'], original)
        # An otherwise valid quote cannot borrow identity or archive evidence arriving this late.
        for extra in (
            {'identity_evidence': {'captured_at': conflict['query_time']}},
            {'origin_cutoff_at': first['query_time'], 'origin_created_at': first['query_time'],
             'origin_channel_created_at': conflict['query_time']},
            {'origin_cutoff_at': first['query_time'], 'origin_created_at': first['query_time'],
             'origin_snapshot_sha256': 'not-a-snapshot-sha'},
        ):
            with self.subTest(extra=extra):
                self.fixture['source_evidence']['alert_history_1x2'] = [dict(first, **extra)]
                self.assertNoDrift()

    def test_invalid_history_preserves_an_independent_fragile_favorite_signal(self):
        prediction = _base_prediction(1.5, 0.9)
        prediction['wdl_probabilities'] = {'home': 0.60, 'draw': 0.22, 'away': 0.18}
        original = analyze(prediction, self.fixture)
        self.assertEqual(original['upset_alert']['triggered_signals'], ['LOW_TOTAL_FRAGILE_FAVORITE'])
        self.assertEqual(original['upset_alert']['level'], 'watch')
        earlier = self.history()
        earlier['source_evidence']['request_started_at'] = self.live['query_time']
        self.fixture['source_evidence']['alert_history_1x2'] = [earlier]
        self.assertEqual(analyze(prediction, self.fixture), original)

    def test_identity_response_after_both_origin_cutoffs_cannot_veto_drift(self):
        self.fixture.update(cohort='uefa.nations', competition='uefa.nations', home='England', away='Italy')
        url = 'https://api.infersports.dev/v1/events/evt-777001/odds'
        self.live.update(source_url=url, origin_cutoff_at='2026-11-30T12:06:00Z',
                         origin_created_at='2026-11-30T12:06:00Z')
        _retain_drift_capture(self.fixture, self.live)
        earlier = self.history(source_url=url, origin_cutoff_at='2026-11-30T02:06:00Z',
                               origin_created_at='2026-11-30T02:07:00Z')
        self.fixture['source_evidence']['alert_history_1x2'] = [earlier]
        prediction = dict(self.prediction, effective_h2h_quotes={'pinnacle': self.live})
        baseline = analyze(prediction, self.fixture)['upset_alert']
        self.assertIn('FAVORITE_DRIFT_MOVEMENT', baseline['triggered_signals'])

        later_event = json.dumps({
            'id': self.live['provider_match_id'],
            'sport': 'football',
            'league': {'id': 'lg_BEJAVP29', 'name': 'UEFANLA'},
            'home_team': {'name': 'France'},
            'away_team': {'name': self.fixture['away']},
            'scheduled_at': self.fixture['kickoff_at'],
        })
        self.fixture['quote_source_evidence'][hashlib.sha256(later_event.encode()).hexdigest()] = {
            'payload': later_event,
            'captured_at': '2026-11-30T12:10:00Z',
            'url': 'https://api.infersports.dev/v1/events',
        }
        self.assertEqual(analyze(prediction, self.fixture)['upset_alert'], baseline)

    def test_conflicting_alias_in_a_single_authenticated_response_is_rejected(self):
        self.live['bookmaker'] = 'Betfair Exchange'
        _retain_drift_capture(self.fixture, self.live)
        earlier = self.history(bookmaker='betfair_ex_uk')
        conflict = dict(earlier, bookmaker='betfair_ex_eu', decimal_odds=self.live['decimal_odds'])
        _retain_drift_capture(self.fixture, earlier, conflict, inline=True)
        self.assertTrue(quote_time_authenticity(dict(self.fixture, market_snapshots=[]), earlier)['authentic'])
        self.fixture['source_evidence']['alert_history_1x2'] = [earlier]
        self.assertNoDrift()

    def test_authentic_captures_from_different_provider_hosts_do_not_chain(self):
        self.fixture.update(cohort='uefa.nations', competition='uefa.nations', home='England', away='Italy')
        self.live['source_url'] = 'https://api.the-odds-api.com/v4/sports/soccer_uefa_nations_league/odds'
        _retain_drift_capture(self.fixture, self.live)
        prior = self.history(source_url='https://api.infersports.dev/v1/events/evt-777001/odds')
        context = dict(self.fixture, market_snapshots=[], total_quote=None)
        for quote in (self.live, prior):
            audit = quote_time_authenticity(context, quote)
            self.assertTrue(audit['authentic'], audit['reasons'])
        self.fixture['source_evidence']['alert_history_1x2'] = [prior]
        self.assertNoDrift()

    def test_endpoint_must_be_fresh_and_match_effective_core_capture(self):
        self.fixture['source_evidence']['alert_history_1x2'] = [self.history()]
        for patch in (
            {'source_sha256': 'f' * 64}, {'provider_match_id': 'evt-unrelated'},
            {'quoted_at': '2026-11-30T12:01:00Z'}, {'query_time': '2026-11-30T12:06:00Z'},
            {'decimal_odds': {'home': 1.70, 'draw': 4.00, 'away': 4.80}},
        ):
            with self.subTest(patch=patch):
                prediction = dict(self.prediction, effective_h2h_quotes={'pinnacle': dict(self.live, **patch)})
                self.assertNoDrift(prediction=prediction)
        prediction = dict(self.prediction, effective_h2h_quotes={'pinnacle': self.live})
        self.assertNoDrift(prediction=dict(prediction, input=dict(self.fixture, cutoff_at='2026-11-30T12:44:00Z')))
        self.fixture['cutoff_at'] = '2026-11-30T13:00:01Z'
        self.assertNoDrift(prediction=prediction)
        self.fixture['cutoff_at'] = '2026-11-30T12:45:00Z'
        self.fixture['market_snapshots'].remove(self.live)
        self.fixture['source_evidence']['alert_history_1x2'].append(self.live)
        self.assertNoDrift(prediction=prediction)

    def test_aliases_and_identical_captures_dedupe_but_conflicting_instants_reject(self):
        self.live['bookmaker'] = 'Betfair Exchange'
        _retain_drift_capture(self.fixture, self.live)
        earlier = self.history(bookmaker='betfair_ex_uk')
        duplicate = self.history(bookmaker=' BETFAIR EXCHANGE ', quoted_at='2026-11-30T10:00:00+08:00',
                                 query_time='2026-11-30T10:05:00+08:00')
        rows = [earlier, duplicate, copy.deepcopy(earlier)]
        results = []
        for order in (rows, list(reversed(rows))):
            self.fixture['source_evidence']['alert_history_1x2'] = order
            alert = analyze(self.prediction, self.fixture)['upset_alert']
            self.assertIn('FAVORITE_DRIFT_MOVEMENT', alert['triggered_signals'])
            self.assertEqual(alert['signals_detail']['favorite_drift_evidence']['bookmaker'], 'betfair exchange')
            results.append(alert)
        self.assertEqual(*results)

        for conflict in (
            self.history(bookmaker='betfair_ex_eu', quoted_at='2026-11-30T10:00:00+08:00',
                         query_time='2026-11-30T10:06:00+08:00', decimal_odds=self.live['decimal_odds']),
            self.history(bookmaker='betfair_ex_eu', quoted_at='2026-11-30T09:59:00+08:00',
                         query_time='2026-11-30T10:05:00+08:00'),
        ):
            for order in ([earlier, conflict], [conflict, earlier]):
                self.fixture['source_evidence']['alert_history_1x2'] = order
                self.assertNoDrift()


def _capture_clock_fixtures(now):
    live_capture = now - timedelta(minutes=4)
    early_capture = live_capture - timedelta(hours=10)
    fixture = dict(match_id='espn:777001', competition='eng.1', stage='regular',
                   home='Arsenal', away='Brentford', score_basis='regulation_90',
                   cutoff_at=(now - timedelta(minutes=1)).isoformat(),
                   kickoff_at=(now + timedelta(hours=1)).isoformat(),
                   source_evidence={'alert_history_1x2': []})
    live = _snapshot('Pinnacle', '1x2', {'home': 1.72, 'draw': 4.00, 'away': 4.80},
                     quoted_at=(live_capture - timedelta(seconds=5)).isoformat(),
                     query_time=live_capture.isoformat())
    totals = dict(live, market='totals', line=3.75, decimal_odds={'over': 1.82, 'under': 2.06})
    live_sha = _retain_drift_capture(fixture, live, totals)
    fixture['quote_source_evidence'][live_sha]['captured_at'] = live['query_time']
    fixture['market_snapshots'] = [live, totals]
    fixture['total_quote'] = dict(totals, market='asian_total', verified=True, over_odds=1.82, under_odds=2.06)

    history = _snapshot('Pinnacle', '1x2', {'home': 1.32, 'draw': 5.80, 'away': 9.50},
                        quoted_at=(early_capture - timedelta(seconds=5)).isoformat(),
                        query_time=early_capture.isoformat())
    history.update(origin_cutoff_at=(early_capture + timedelta(seconds=2)).isoformat(),
                   origin_created_at=(early_capture + timedelta(seconds=3)).isoformat(),
                   origin_market_max_age_seconds=3600)
    _retain_drift_capture(fixture, history, inline=True)
    history['source_evidence']['captured_at'] = history['query_time']
    fixtures = {'no_history': fixture}
    late_request = (live_capture + timedelta(minutes=1)).isoformat()
    for name, clocks in (
        ('valid_history', {}),
        ('captured_at_conflict', {'captured_at': (early_capture + timedelta(seconds=1)).isoformat()}),
        ('request_started_at_conflict', {'request_started_at': late_request}),
        ('requested_at_conflict', {'requested_at': late_request}),
    ):
        case = copy.deepcopy(fixture)
        row = copy.deepcopy(history)
        row['source_evidence'].update(clocks)
        case['source_evidence']['alert_history_1x2'] = [row]
        fixtures[name] = case
    return fixtures


class PublicCaptureClockTests(unittest.TestCase):
    def test_history_clock_conflicts_cannot_change_the_first_prematch_hedge(self):
        start = datetime.now(timezone.utc)
        fixtures = _capture_clock_fixtures(start)
        predictions = {}
        with tempfile.TemporaryDirectory() as tmp:
            for name, fixture in fixtures.items():
                with self.subTest(case=name):
                    case = Path(tmp) / name
                    case.mkdir()
                    fixture_path = case / 'fixture.json'
                    output_path = case / 'prediction.json'
                    freeze_root = case / 'freezes'
                    fixture_path.write_text(json.dumps(fixture), encoding='utf-8')
                    completed = subprocess.run(
                        [sys.executable, RUNTIME_DIR / 'predict_active.py', fixture_path, '--out', output_path,
                         '--freeze-root', freeze_root], capture_output=True, text=True, cwd=RUNTIME_DIR.parent,
                    )
                    self.assertEqual(completed.returncode, 0, completed.stderr)
                    output = json.loads(output_path.read_bytes())
                    receipt = output.pop('freeze_receipt')
                    record = verify_freeze(json.loads(Path(receipt['path']).read_bytes()))
                    self.assertEqual(record['record_sha256'], receipt['sha256'])
                    self.assertEqual((record['revision'], record['evaluation_slot']), (1, 'FIRST_PREMATCH'))
                    self.assertEqual(record['fixture'], fixture)
                    self.assertEqual(record['payload'], output)
                    self.assertTrue(output['formal_kpi_eligible'])
                    generated = datetime.fromisoformat(output['generated_at'])
                    recorded = datetime.fromisoformat(record['recorded_at'])
                    self.assertLessEqual(start, generated)
                    self.assertLessEqual(generated, recorded)
                    self.assertLessEqual(recorded, datetime.now(timezone.utc))
                    predictions[name] = output

        self.assertEqual(predictions.keys(), fixtures.keys())
        baseline = predictions['no_history']
        core_fields = ('primary', 'primary_probability', 'top3', 'decoupled_top3', 'consensus_top3', 'kernel_top3',
                       'wdl', 'wdl_probabilities', 'full_win_total', 'matrix', 'matrix_hash', 'market_movement',
                       'pooled_h2h_books', 'book_provenance', 'consensus_matrix_sha256', 'kernel_matrix_sha256')
        d1 = baseline['decoupled_top3']
        self.assertEqual(d1, ['1-1', '2-2', '2-1'])
        baseline_alerts = baseline['match_alerts']
        self.assertEqual(baseline_alerts['upset_alert']['level'], 'none')
        for name, output in predictions.items():
            with self.subTest(case=name):
                for field in core_fields:
                    self.assertEqual(output[field], baseline[field], field)
                self.assertEqual(output['model']['effective_h2h_quotes'], baseline['model']['effective_h2h_quotes'])
                alerts = output['match_alerts']
                self.assertEqual(json.dumps(alerts['high_scoring_alert']),
                                 json.dumps(baseline_alerts['high_scoring_alert']))
                upset = alerts['upset_alert']
                arms = alerts['shadow_top3_arms']
                self.assertEqual(arms['baseline_d1'], d1)
                if name == 'valid_history':
                    self.assertEqual(upset['level'], 'high')
                    self.assertEqual(upset['triggered_signals'], ['FAVORITE_DRIFT_MOVEMENT'])
                    self.assertLess(upset['signals_detail']['favorite_drift_change'], -.04)
                    self.assertEqual(arms['upset_hedge_top3'], [*d1[:2], '1-2'])
                else:
                    self.assertEqual(upset, baseline_alerts['upset_alert'])
                    self.assertEqual(arms['upset_hedge_top3'], d1)


if __name__ == '__main__':
    unittest.main()
