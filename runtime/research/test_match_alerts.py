"""Unit tests for read-only high-scoring/blowout and upset alerts (WCPP-MATCH-ALERTS-1)."""
import copy
import hashlib
import json
from pathlib import Path
import sys
import unittest

import numpy as np
from scipy.stats import poisson

RUNTIME_DIR = Path(__file__).resolve().parents[1]
if str(RUNTIME_DIR) not in sys.path:
    sys.path.insert(0, str(RUNTIME_DIR))

from prediction_service import run as run_prediction
from research.market_movement import analyze as analyze_movement
from research.match_alerts import VERSION, analyze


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
        self.assertEqual(len(up['top_upset_scores']), 2)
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
            'cutoff_at': '2026-11-30T12:45:00Z',
            'kickoff_at': '2026-11-30T14:00:00Z',
            'market_snapshots': [
                _snapshot('Pinnacle', '1x2', {'home': 6.00, 'draw': 4.30, 'away': 1.55}, quoted_at='2026-11-30T12:00:00Z'),
                _snapshot('Pinnacle', '1x2', {'home': 5.00, 'draw': 4.00, 'away': 1.70}, quoted_at='2026-11-30T12:30:00Z'),
            ],
        }
        movement = analyze_movement(fixture)
        out = analyze(pred, fixture=fixture, market_movement=movement)
        up = out['upset_alert']
        self.assertEqual(up['favorite_side'], 'away')
        self.assertIn('FAVORITE_DRIFT_MOVEMENT', up['triggered_signals'])
        self.assertLessEqual(up['signals_detail']['favorite_drift_change'], -0.03)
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


if __name__ == '__main__':
    unittest.main()
