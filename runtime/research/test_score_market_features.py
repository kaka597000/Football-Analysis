"""Offline unit tests for read-only score-market features (BTTS, alternate_totals, API-Football)."""
import copy
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from runtime import prediction_service
from runtime.research.candidate_archive_inputs import (
    LEAGUE_RUNS,
    load_native_market_index,
    supplement_fixture,
)
from runtime.research.candidate_arms import ARM_IDS
from runtime.research.candidate_context import core_fixture
from runtime.research.score_market_features import (
    REASON_CODES,
    power_devig_2way,
    score_market_features,
)
from runtime.research.test_candidate_arm_review import _fixture as _live_certified_fixture


KICKOFF = '2026-12-20T20:00:00Z'
CUTOFF = '2026-12-20T19:00:00Z'
CAPTURED = '2026-12-20T18:55:00Z'
REQUESTED = '2026-12-20T18:54:50Z'
FRESH_UPDATE = '2026-12-20T18:50:00Z'   # 10 min before cutoff (<= 60m)
STALE_UPDATE = '2026-12-20T17:55:00Z'   # 65 min before cutoff (> 60m)


def _write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(value, sort_keys=True).encode('utf-8')
    path.write_bytes(raw)
    return hashlib.sha256(raw).hexdigest()


def _base_fixture(match_id='espn:920001'):
    return {
        'match_id': match_id,
        'home_id': 'espn:359',
        'away_id': 'espn:363',
        'home': 'Arsenal',
        'away': 'Chelsea',
        'kickoff_at': KICKOFF,
        'cutoff_at': CUTOFF,
        'competition': 'eng.1',
        'cohort': 'eng.1',
        'stage': 'regular',
        'score_basis': 'regulation_90',
    }


def _odds_capture(event_payload, *, markets='btts,alternate_totals', captured=CAPTURED, requested=REQUESTED):
    raw = json.dumps(event_payload, sort_keys=True)
    sha = hashlib.sha256(raw.encode('utf-8')).hexdigest()
    eid = event_payload['id']
    sport = event_payload['sport_key']
    return {
        'url': f'https://api.the-odds-api.com/v4/sports/{sport}/events/{eid}/odds?markets={markets}&oddsFormat=decimal',
        'sha256': sha,
        'payload': raw,
        'provider_match_id': eid,
        'requested_at': requested,
        'captured_at': captured,
        'http_status': 200,
        'status': 'OK',
    }


def _af_run(root, *, update_time=FRESH_UPDATE, fixture_status='NS', include_exact_score=True):
    run = root / LEAGUE_RUNS / '20261220-eng.1-live-1855Z-apifootball'
    board = {
        'leagues': [{'slug': 'eng.1'}],
        'events': [{
            'id': '920001',
            'date': KICKOFF,
            'season': {'slug': 'regular-season', 'type': 1},
            'status': {'type': {'state': 'pre', 'completed': False}},
            'competitions': [{
                'competitors': [
                    {'homeAway': 'home', 'team': {'id': '359', 'displayName': 'Arsenal'}},
                    {'homeAway': 'away', 'team': {'id': '363', 'displayName': 'Chelsea'}},
                ],
            }],
        }],
    }
    events_payload = {
        'get': 'fixtures',
        'errors': [],
        'response': [{
            'fixture': {'id': 1557511, 'date': KICKOFF, 'status': {'short': fixture_status}},
            'league': {'id': 39, 'name': 'Premier League', 'season': 2026, 'round': 'Regular Season - 16'},
            'teams': {'home': {'name': 'Arsenal'}, 'away': {'name': 'Chelsea'}},
        }],
    }
    pin_bets = [
        {'id': 8, 'name': 'Both Teams Score', 'values': [{'value': 'Yes', 'odd': '1.84'}, {'value': 'No', 'odd': '2.04'}]},
        {'id': 16, 'name': 'Total - Home', 'values': [{'value': 'Over 1.5', 'odd': '1.78'}, {'value': 'Under 1.5', 'odd': '2.08'}]},
        {'id': 17, 'name': 'Total - Away', 'values': [{'value': 'Over 0.5', 'odd': '1.42'}, {'value': 'Under 0.5', 'odd': '2.95'}]},
    ]
    b365_bets = [
        {'id': 8, 'name': 'Both Teams Score', 'values': [{'value': 'Yes', 'odd': '1.80'}, {'value': 'No', 'odd': '2.00'}]},
        {'id': 38, 'name': 'Exact Goals Number', 'values': [
            {'value': '0', 'odd': '11.0'}, {'value': '1', 'odd': '4.75'}, {'value': '2', 'odd': '3.50'},
            {'value': '3', 'odd': '4.00'}, {'value': 'more 3', 'odd': '3.20'},
        ]},
    ]
    if include_exact_score:
        pin_bets.append({
            'id': 10, 'name': 'Exact Score',
            'values': [
                {'value': '1:0', 'odd': '7.20'},
                {'value': '2:1', 'odd': '8.40'},
                {'value': '1:1', 'odd': '6.80'},
            ],
        })
        b365_bets.append({
            'id': 10, 'name': 'Exact Score',
            'values': [
                {'value': '1:0', 'odd': '7.00'},
                {'value': '2:1', 'odd': '8.50'},
                {'value': '0:0', 'odd': '11.00'},
            ],
        })
    entry = {
        'fixture': {'id': 1557511, 'date': KICKOFF},
        'league': {'id': 39, 'name': 'Premier League', 'season': 2026},
        'bookmakers': [
            {'id': 4, 'name': 'Pinnacle', 'bets': pin_bets},
            {'id': 8, 'name': 'Bet365', 'bets': b365_bets},
        ],
    }
    if update_time is not None:
        entry['update'] = update_time
    odds_payload = {'get': 'odds', 'errors': [], 'response': [entry]}

    id_sha = _write_json(run / 'identity.json', board)
    ev_sha = _write_json(run / 'events.json', events_payload)
    od_sha = _write_json(run / 'odds-1557511.json', odds_payload)

    _write_json(run / 'source-metadata.json', {
        'identity': {
            'file': 'identity.json', 'sha256': id_sha,
            'url': 'https://site.api.espn.com/apis/site/v2/sports/soccer/eng.1/scoreboard?dates=20261220&limit=1000',
            'requested_at': REQUESTED, 'captured_at': CAPTURED,
        },
        'events': {
            'file': 'events.json', 'sha256': ev_sha,
            'url': 'https://v3.football.api-sports.io/fixtures?date=2026-12-20',
            'requested_at': REQUESTED, 'captured_at': CAPTURED,
        },
        'odds': [{
            'file': 'odds-1557511.json', 'sha256': od_sha,
            'url': 'https://v3.football.api-sports.io/odds?fixture=1557511',
            'requested_at': REQUESTED, 'captured_at': CAPTURED,
        }],
    })
    _write_json(run / 'market-channel.json', {
        'schema': 'WCPP-MARKET-CHANNEL-1',
        'status': 'VALIDATED',
        'created_at': '2026-12-20T18:56:00Z',
        'provider': 'api-football',
        'competition': 'eng.1',
        'league_id': 39,
        'eligible_fixture_count': 1,
        'market_model_ready': False,
        'verified_quote_count': 0,
        'quote_time_inferred_from_capture': False,
    })
    return run


class ScoreMarketFeaturesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_betfair_bilateral_half_lines_one_sided_rejection_and_pinnacle_9_lines_monotonicity(self):
        # Pinnacle 1.75 .. 3.75 (9 bilateral lines) + Betfair 0.5 .. 6.5 (7 bilateral) + 7.5/8.5 one-sided
        pinnacle_pairs = [
            (1.75, 1.32, 3.55),
            (2.00, 1.45, 2.85),
            (2.25, 1.66, 2.32),
            (2.50, 1.90, 2.00),
            (2.75, 2.15, 1.78),
            (3.00, 2.55, 1.56),
            (3.25, 2.95, 1.43),
            (3.50, 3.35, 1.34),
            (3.75, 4.10, 1.25),
        ]
        betfair_pairs = [
            (0.5, 1.07, 14.5),
            (1.5, 1.28, 4.40),
            (2.5, 1.92, 2.04),
            (3.5, 3.40, 1.38),
            (4.5, 6.80, 1.15),
            (5.5, 14.0, 1.06),
            (6.5, 30.0, 1.02),
        ]
        pin_outcomes = []
        for line, ov, un in pinnacle_pairs:
            pin_outcomes.append({'name': 'Over', 'point': line, 'price': ov})
            pin_outcomes.append({'name': 'Under', 'point': line, 'price': un})
        bf_outcomes = []
        for line, ov, un in betfair_pairs:
            bf_outcomes.append({'name': 'Over', 'point': line, 'price': ov})
            bf_outcomes.append({'name': 'Under', 'point': line, 'price': un})
        # Betfair 7.5 and 8.5 Over-only one-sided lines MUST be rejected as ONE_SIDED_ONLY
        bf_outcomes.append({'name': 'Over', 'point': 7.5, 'price': 65.0})
        bf_outcomes.append({'name': 'Over', 'point': 8.5, 'price': 130.0})

        event = {
            'id': 'ev_920001',
            'sport_key': 'soccer_epl',
            'home_team': 'Arsenal',
            'away_team': 'Chelsea',
            'commence_time': KICKOFF,
            'bookmakers': [
                {
                    'key': 'pinnacle',
                    'markets': [
                        {'key': 'btts', 'last_update': FRESH_UPDATE, 'outcomes': [
                            {'name': 'Yes', 'price': 1.85}, {'name': 'No', 'price': 2.02},
                        ]},
                        {'key': 'alternate_totals', 'last_update': FRESH_UPDATE, 'outcomes': pin_outcomes},
                    ],
                },
                {
                    'key': 'betfair_ex_uk',
                    'markets': [
                        {'key': 'btts', 'last_update': FRESH_UPDATE, 'outcomes': [
                            {'name': 'Yes', 'price': 1.88}, {'name': 'No', 'price': 2.06},
                        ]},
                        {'key': 'alternate_totals', 'last_update': FRESH_UPDATE, 'outcomes': bf_outcomes},
                    ],
                },
                {
                    # Second Betfair channel MUST deduplicate to 1 'betfair' sharp family
                    'key': 'betfair_sb_uk',
                    'markets': [
                        {'key': 'btts', 'last_update': FRESH_UPDATE, 'outcomes': [
                            {'name': 'Yes', 'price': 1.83}, {'name': 'No', 'price': 1.98},
                        ]},
                    ],
                },
            ],
        }
        fixture = dict(_base_fixture(), candidate_market_captures=[_odds_capture(event)])
        res = score_market_features(fixture)

        # BTTS assertions
        btts = res['btts']
        self.assertEqual(btts['status'], 'AVAILABLE')
        self.assertIsNone(btts['reason'])
        self.assertEqual(btts['source_provider'], 'the-odds-api')
        self.assertEqual(btts['qualified_book_count'], 3)
        self.assertEqual(btts['sharp_book_count'], 2)
        self.assertEqual(btts['sharp_families'], ['betfair', 'pinnacle'])
        self.assertTrue(btts['has_dual_sharp_books'])
        self.assertAlmostEqual(btts['p_yes'] + btts['p_no'], 1.0, places=6)
        expected_pin_yes, _, _ = power_devig_2way(1.85, 2.02)
        pin_btts = next(q for q in btts['quotes'] if q['bookmaker'] == 'pinnacle')
        self.assertAlmostEqual(pin_btts['p_yes'], expected_pin_yes, places=5)
        self.assertEqual(btts['lag_minutes']['median'], 10.0)

        # Alternate totals assertions
        alt = res['alternate_totals']
        self.assertEqual(alt['status'], 'AVAILABLE')
        self.assertIsNone(alt['reason'])
        self.assertTrue(alt['has_dual_sharp_books'])
        self.assertTrue(alt['monotonicity_ok'])
        self.assertEqual(alt['monotonicity_violations'], [])
        self.assertEqual(alt['pinnacle_core_lines'], [1.75, 2.0, 2.25, 2.5, 2.75, 3.0, 3.25, 3.5, 3.75])
        self.assertEqual(alt['betfair_half_lines'], [0.5, 1.5, 2.5, 3.5, 4.5, 5.5, 6.5])
        self.assertEqual(alt['one_sided_only_count'], 2)
        self.assertEqual(
            [(r['bookmaker'], r['line'], r['reason']) for r in alt['rejected_lines']],
            [('betfair_ex_uk', 7.5, 'ONE_SIDED_ONLY'), ('betfair_ex_uk', 8.5, 'ONE_SIDED_ONLY')],
        )
        all_lines = [row['line'] for row in alt['lines']]
        self.assertNotIn(7.5, all_lines)
        self.assertNotIn(8.5, all_lines)

        # Unrequested correct_score
        self.assertEqual(res['correct_score']['status'], 'UNAVAILABLE')
        self.assertEqual(res['correct_score']['reason'], 'NOT_REQUESTED')

    def test_monotonicity_violation_and_all_one_sided_rejection(self):
        # 1) Non-monotonic prices (3.5 Over higher probability than 2.5 Over) flagged
        inv_event = {
            'id': 'ev_inv',
            'sport_key': 'soccer_epl',
            'home_team': 'Arsenal',
            'away_team': 'Chelsea',
            'commence_time': KICKOFF,
            'bookmakers': [{
                'key': 'pinnacle',
                'markets': [{
                    'key': 'alternate_totals',
                    'last_update': FRESH_UPDATE,
                    'outcomes': [
                        {'name': 'Over', 'point': 2.5, 'price': 2.20},
                        {'name': 'Under', 'point': 2.5, 'price': 1.75},
                        {'name': 'Over', 'point': 3.5, 'price': 1.70},
                        {'name': 'Under', 'point': 3.5, 'price': 2.25},
                    ],
                }],
            }],
        }
        res_inv = score_market_features(dict(_base_fixture(), candidate_market_captures=[
            _odds_capture(inv_event, markets='alternate_totals'),
        ]))
        self.assertEqual(res_inv['alternate_totals']['status'], 'AVAILABLE')
        self.assertFalse(res_inv['alternate_totals']['monotonicity_ok'])
        self.assertGreaterEqual(len(res_inv['alternate_totals']['monotonicity_violations']), 1)

        # 2) All-one-sided alternate_totals & btts -> UNAVAILABLE with ONE_SIDED_ONLY
        one_sided_event = {
            'id': 'ev_os',
            'sport_key': 'soccer_epl',
            'home_team': 'Arsenal',
            'away_team': 'Chelsea',
            'commence_time': KICKOFF,
            'bookmakers': [{
                'key': 'betfair_ex_uk',
                'markets': [
                    {'key': 'btts', 'last_update': FRESH_UPDATE, 'outcomes': [{'name': 'Yes', 'price': 1.90}]},
                    {'key': 'alternate_totals', 'last_update': FRESH_UPDATE, 'outcomes': [
                        {'name': 'Over', 'point': 7.5, 'price': 60.0},
                        {'name': 'Over', 'point': 8.5, 'price': 120.0},
                    ]},
                ],
            }],
        }
        res_os = score_market_features(dict(_base_fixture(), candidate_market_captures=[_odds_capture(one_sided_event)]))
        self.assertEqual(res_os['btts']['status'], 'UNAVAILABLE')
        self.assertEqual(res_os['btts']['reason'], 'ONE_SIDED_ONLY')
        self.assertEqual(res_os['alternate_totals']['status'], 'UNAVAILABLE')
        self.assertEqual(res_os['alternate_totals']['reason'], 'ONE_SIDED_ONLY')
        self.assertEqual(res_os['alternate_totals']['one_sided_only_count'], 2)

    def test_60m_staleness_no_capture_substitution_and_unified_reason_codes(self):
        # 1) Stale > 60m -> STALE_OVER_60M
        stale_event = {
            'id': 'ev_stale',
            'sport_key': 'soccer_epl',
            'home_team': 'Arsenal',
            'away_team': 'Chelsea',
            'commence_time': KICKOFF,
            'bookmakers': [{
                'key': 'pinnacle',
                'markets': [
                    {'key': 'btts', 'last_update': STALE_UPDATE, 'outcomes': [
                        {'name': 'Yes', 'price': 1.85}, {'name': 'No', 'price': 2.02},
                    ]},
                    {'key': 'alternate_totals', 'last_update': STALE_UPDATE, 'outcomes': [
                        {'name': 'Over', 'point': 2.5, 'price': 1.90}, {'name': 'Under', 'point': 2.5, 'price': 2.00},
                    ]},
                ],
            }],
        }
        res_stale = score_market_features(dict(_base_fixture(), candidate_market_captures=[_odds_capture(stale_event)]))
        self.assertEqual(res_stale['btts']['status'], 'UNAVAILABLE')
        self.assertEqual(res_stale['btts']['reason'], 'STALE_OVER_60M')
        self.assertEqual(res_stale['alternate_totals']['status'], 'UNAVAILABLE')
        self.assertEqual(res_stale['alternate_totals']['reason'], 'STALE_OVER_60M')
        # Removing max_age recovers them
        res_unbounded = score_market_features(
            dict(_base_fixture(), candidate_market_captures=[_odds_capture(stale_event)]),
            max_age=None,
        )
        self.assertEqual(res_unbounded['btts']['status'], 'AVAILABLE')
        self.assertEqual(res_unbounded['alternate_totals']['status'], 'AVAILABLE')

        # 2) Missing last_update MUST NEVER substitute captured_at -> MISSING_RECEIPT
        for bad_lu in (None, CAPTURED):
            no_lu_event = copy.deepcopy(stale_event)
            for m in no_lu_event['bookmakers'][0]['markets']:
                if bad_lu is None:
                    m.pop('last_update')
                else:
                    m['last_update'] = bad_lu
            res_nolu = score_market_features(dict(_base_fixture(), candidate_market_captures=[_odds_capture(no_lu_event)]))
            self.assertEqual(res_nolu['btts']['status'], 'UNAVAILABLE')
            self.assertEqual(res_nolu['btts']['reason'], 'MISSING_RECEIPT')
            self.assertEqual(res_nolu['alternate_totals']['status'], 'UNAVAILABLE')
            self.assertEqual(res_nolu['alternate_totals']['reason'], 'MISSING_RECEIPT')

        # 3) Identity conflict (swapped teams) -> IDENTITY_CONFLICT
        swapped = copy.deepcopy(stale_event)
        swapped['home_team'], swapped['away_team'] = 'Chelsea', 'Arsenal'
        res_id = score_market_features(dict(_base_fixture(), candidate_market_captures=[_odds_capture(swapped)]))
        self.assertEqual(res_id['btts']['reason'], 'IDENTITY_CONFLICT')
        self.assertEqual(res_id['alternate_totals']['reason'], 'IDENTITY_CONFLICT')

        # 4) Requested but empty bookmakers -> MARKET_NOT_OPEN
        empty_ev = dict(stale_event, bookmakers=[])
        res_open = score_market_features(dict(_base_fixture(), candidate_market_captures=[_odds_capture(empty_ev)]))
        self.assertEqual(res_open['btts']['reason'], 'MARKET_NOT_OPEN')
        self.assertEqual(res_open['alternate_totals']['reason'], 'MARKET_NOT_OPEN')

        # 5) All emitted reasons belong to locked REASON_CODES vocabulary
        for bundle in (res_stale, res_id, res_open):
            for key in ('btts', 'alternate_totals', 'correct_score'):
                self.assertIn(bundle[key]['reason'], REASON_CODES)

    def test_api_football_archive_compatibility_fresh_and_stale_and_structural_only_correct_score(self):
        # 1) Fresh API-Football archive loads with 0 problems and parses correct_score / btts / exact_goals / team_totals
        fresh_root = self.root / 'af-fresh'
        _af_run(fresh_root, update_time=FRESH_UPDATE)
        idx = load_native_market_index(fresh_root)
        self.assertEqual(idx.problems, [])
        self.assertEqual(idx.runs['api-football:VALIDATED'], 1)

        mounted = supplement_fixture(_base_fixture(), idx)
        self.assertIn('score_market_captures', mounted)
        self.assertNotIn('candidate_market_captures', mounted)

        parsed = score_market_features(mounted)
        cs = parsed['correct_score']
        self.assertEqual(cs['status'], 'AVAILABLE')
        self.assertIsNone(cs['reason'])
        self.assertEqual(cs['source_provider'], 'api-football')
        self.assertEqual(cs['book_count'], 2)
        self.assertEqual(cs['per_book_quote_counts'], {'bet365': 3, 'pinnacle': 3})
        self.assertIsNotNone(cs['median_inverse_odds_sum'])
        self.assertTrue(cs['has_dual_book_shared_cell'])
        self.assertEqual(cs['shared_cell_count'], 2)  # 1:0 and 2:1 shared by Bet365 & Pinnacle
        self.assertTrue(cs['has_dual_sharp_books'])
        # Confirm NO mechanical full-grid normalization field
        self.assertNotIn('matrix', cs)
        self.assertNotIn('probabilities', cs)

        # Secondary btts, exact_goals, team_totals
        self.assertEqual(parsed['btts']['status'], 'AVAILABLE')
        self.assertEqual(parsed['btts']['source_provider'], 'api-football')
        self.assertEqual(parsed['api_football_secondary']['exact_goals']['status'], 'AVAILABLE')
        self.assertEqual(parsed['api_football_secondary']['team_totals']['status'], 'AVAILABLE')
        self.assertEqual(parsed['api_football_secondary']['team_totals']['home_lines'], [1.5])
        self.assertEqual(parsed['api_football_secondary']['team_totals']['away_lines'], [0.5])

        # 2) Stale > 60m API-Football archive -> STALE_OVER_60M
        stale_root = self.root / 'af-stale'
        _af_run(stale_root, update_time=STALE_UPDATE)
        stale_mounted = supplement_fixture(_base_fixture(), load_native_market_index(stale_root))
        stale_parsed = score_market_features(stale_mounted)
        self.assertEqual(stale_parsed['correct_score']['status'], 'UNAVAILABLE')
        self.assertEqual(stale_parsed['correct_score']['reason'], 'STALE_OVER_60M')
        self.assertEqual(stale_parsed['btts']['status'], 'UNAVAILABLE')
        self.assertEqual(stale_parsed['btts']['reason'], 'STALE_OVER_60M')
        self.assertEqual(stale_parsed['api_football_secondary']['exact_goals']['reason'], 'STALE_OVER_60M')
        self.assertEqual(stale_parsed['api_football_secondary']['team_totals']['reason'], 'STALE_OVER_60M')

        # 3) Missing update timestamp -> MISSING_RECEIPT (never substitutes captured_at)
        noup_root = self.root / 'af-noupdate'
        _af_run(noup_root, update_time=None)
        noup_parsed = score_market_features(supplement_fixture(_base_fixture(), load_native_market_index(noup_root)))
        self.assertEqual(noup_parsed['correct_score']['reason'], 'MISSING_RECEIPT')

        # 4) Non-NS postponed fixture -> not matched in archive (NOT_REQUESTED) and direct capture -> IDENTITY_CONFLICT
        pst_root = self.root / 'af-pst'
        _af_run(pst_root, update_time=FRESH_UPDATE, fixture_status='PST')
        pst_idx = load_native_market_index(pst_root)
        self.assertEqual(pst_idx.problems, [])
        pst_mounted = supplement_fixture(_base_fixture(), pst_idx)
        self.assertNotIn('score_market_captures', pst_mounted)

    def test_zero_regression_on_active_prediction_and_candidate_arms(self):
        base = _live_certified_fixture(
            'espn:930001', line=2.5,
            h2h={'home': 1.85, 'draw': 3.65, 'away': 4.40},
        )
        eid = base['market_snapshots'][0]['provider_match_id']
        q_time = base['market_snapshots'][0]['quoted_at']
        cap_time = base['total_quote']['query_time']
        extra_ev = {
            'id': eid,
            'sport_key': 'soccer_epl',
            'home_team': base['home'],
            'away_team': base['away'],
            'commence_time': base['kickoff_at'],
            'bookmakers': [{
                'key': 'pinnacle',
                'markets': [
                    {'key': 'btts', 'last_update': q_time, 'outcomes': [
                        {'name': 'Yes', 'price': 1.86}, {'name': 'No', 'price': 2.02},
                    ]},
                    {'key': 'alternate_totals', 'last_update': q_time, 'outcomes': [
                        {'name': 'Over', 'point': 2.5, 'price': 1.92},
                        {'name': 'Under', 'point': 2.5, 'price': 1.98},
                    ]},
                ],
            }],
        }
        enriched = copy.deepcopy(base)
        enriched['candidate_market_captures'] = [_odds_capture(extra_ev, captured=cap_time, requested=cap_time)]
        enriched['score_market_captures'] = [{'provider': 'api-football', 'url': 'https://v3.football.api-sports.io/odds?fixture=1', 'sha256': '0' * 64}]

        self.assertEqual(core_fixture(enriched), core_fixture(base))
        out_base = prediction_service.run(base)
        out_enriched = prediction_service.run(enriched)
        self.assertEqual(out_base['status'], 'AVAILABLE')

        for field in (
            'status', 'primary', 'primary_probability', 'top3', 'wdl', 'wdl_probabilities',
            'full_win_total', 'matrix_hash', 'consensus_matrix_sha256', 'kernel_matrix_sha256',
            'match_alerts',
        ):
            self.assertEqual(out_enriched[field], out_base[field], field)
        pick_fields = (
            'status', 'reason', 'primary', 'top3', 'wdl', 'total_direction',
            'matrix_sha256', 'direction_matrix_sha256', 'wdl_probabilities', 'total_settlements', 'line',
        )
        for arm in ARM_IDS:
            if arm in ('F_top1_rerank', 'G_top3_matrix_expansion'):
                # Single-book capture must stay FALLBACK on F_top1_rerank and G_top3_matrix_expansion
                self.assertEqual(out_enriched['candidate_arms']['arms'][arm]['status'], 'FALLBACK', arm)
                self.assertEqual(
                    out_enriched['candidate_arms']['arms'][arm]['primary'],
                    out_base['candidate_arms']['arms'][arm]['primary'],
                    arm,
                )
                self.assertEqual(
                    out_enriched['candidate_arms']['arms'][arm]['top3'],
                    out_base['candidate_arms']['arms'][arm]['top3'],
                    arm,
                )
            elif arm in ('C_TT', 'C_AH'):
                for k in pick_fields:
                    self.assertEqual(
                        out_enriched['candidate_arms']['arms'][arm][k],
                        out_base['candidate_arms']['arms'][arm][k],
                        (arm, k),
                    )
            else:
                self.assertEqual(
                    out_enriched['candidate_arms']['arms'][arm],
                    out_base['candidate_arms']['arms'][arm],
                    arm,
                )

    def test_score_market_features_and_archive_inputs_require_zero_numpy(self):
        script = """
import sys
from runtime.research.candidate_archive_inputs import load_native_market_index
from runtime.research.score_market_features import score_market_features

assert 'numpy' not in sys.modules
assert 'scipy' not in sys.modules
"""
        completed = subprocess.run(
            [sys.executable, '-E', '-S', '-B', '-c', script],
            cwd=Path(__file__).resolve().parents[2],
            text=True,
            capture_output=True,
            timeout=30,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)

    def test_multi_snapshot_selects_latest_by_upstream_update_order_independently(self):
        # 1) API-Football: two fresh snapshots with different upstream update times (40m lag vs 10m lag)
        events_payload = {
            'get': 'fixtures', 'errors': [],
            'response': [{
                'fixture': {'id': 1557511, 'date': KICKOFF, 'status': {'short': 'NS'}},
                'league': {'id': 39, 'name': 'Premier League', 'season': 2026, 'round': 'Regular Season - 16'},
                'teams': {'home': {'name': 'Arsenal'}, 'away': {'name': 'Chelsea'}},
            }],
        }
        ev_raw = json.dumps(events_payload, sort_keys=True)
        ev_proof = {
            'url': 'https://v3.football.api-sports.io/fixtures?date=2026-12-20',
            'sha256': hashlib.sha256(ev_raw.encode('utf-8')).hexdigest(),
            'payload': ev_raw,
            'requested_at': '2026-12-20T18:24:00Z',
            'captured_at': '2026-12-20T18:25:00Z',
        }

        def make_af_capture(update_iso, captured_iso, yes_odd, no_odd, cs_cells, eg_labels, tt_over, tt_under):
            odds_payload = {
                'get': 'odds', 'errors': [],
                'response': [{
                    'fixture': {'id': 1557511, 'date': KICKOFF},
                    'league': {'id': 39, 'name': 'Premier League', 'season': 2026},
                    'update': update_iso,
                    'bookmakers': [{
                        'id': 4, 'name': 'Pinnacle',
                        'bets': [
                            {'id': 8, 'name': 'Both Teams Score', 'values': [
                                {'value': 'Yes', 'odd': str(yes_odd)}, {'value': 'No', 'odd': str(no_odd)},
                            ]},
                            {'id': 10, 'name': 'Exact Score', 'values': [
                                {'value': score, 'odd': str(odd)} for score, odd in cs_cells
                            ]},
                            {'id': 38, 'name': 'Exact Goals Number', 'values': [
                                {'value': lbl, 'odd': str(odd)} for lbl, odd in eg_labels
                            ]},
                            {'id': 16, 'name': 'Total - Home', 'values': [
                                {'value': 'Over 1.5', 'odd': str(tt_over)},
                                {'value': 'Under 1.5', 'odd': str(tt_under)},
                            ]},
                        ],
                    }],
                }],
            }
            raw = json.dumps(odds_payload, sort_keys=True)
            return {
                'provider': 'api-football',
                'match_id': 'espn:920001',
                'provider_match_id': '1557511',
                'url': 'https://v3.football.api-sports.io/odds?fixture=1557511',
                'sha256': hashlib.sha256(raw.encode('utf-8')).hexdigest(),
                'payload': raw,
                'requested_at': captured_iso,
                'captured_at': captured_iso,
                'provider_event_evidence': ev_proof,
            }

        older_af = make_af_capture(
            '2026-12-20T18:20:00Z', '2026-12-20T18:25:00Z',
            2.10, 1.78,
            [('1:0', 7.5), ('1:1', 6.5)],
            [('0', 11.0), ('1', 5.0), ('more 1', 1.3)],
            2.05, 1.80,
        )
        newer_af = make_af_capture(
            '2026-12-20T18:50:00Z', '2026-12-20T18:55:00Z',
            1.80, 2.08,
            [('1:0', 7.2), ('1:1', 6.8), ('2:1', 8.4), ('2:0', 9.0)],
            [('0', 12.0), ('1', 4.8), ('2', 3.5), ('3', 4.1), ('more 3', 3.1)],
            1.75, 2.12,
        )
        res_old_first = score_market_features(dict(_base_fixture(), score_market_captures=[older_af, newer_af]))
        res_new_first = score_market_features(dict(_base_fixture(), score_market_captures=[newer_af, older_af]))
        self.assertEqual(res_old_first, res_new_first)

        # Must strictly pick the newer 18:50Z snapshot (10.0m lag) and ignore 40.0m lag of overwritten snapshot
        expected_p_yes, _, _ = power_devig_2way(1.80, 2.08)
        self.assertAlmostEqual(res_new_first['btts']['p_yes'], expected_p_yes, places=5)
        self.assertEqual(res_new_first['btts']['lag_minutes'], {'min': 10.0, 'median': 10.0, 'max': 10.0})
        self.assertEqual(res_new_first['correct_score']['per_book_quote_counts'], {'pinnacle': 4})
        self.assertEqual(res_new_first['correct_score']['lag_minutes'], {'min': 10.0, 'median': 10.0, 'max': 10.0})
        self.assertEqual(res_new_first['api_football_secondary']['exact_goals']['per_book_quote_counts'], {'pinnacle': 5})
        self.assertEqual(res_new_first['api_football_secondary']['exact_goals']['lag_minutes'], {'min': 10.0, 'median': 10.0, 'max': 10.0})
        expected_tt_over, _, _ = power_devig_2way(1.75, 2.12)
        self.assertAlmostEqual(res_new_first['api_football_secondary']['team_totals']['quotes'][0]['p_over'], expected_tt_over, places=5)
        self.assertEqual(res_new_first['api_football_secondary']['team_totals']['lag_minutes'], {'min': 10.0, 'median': 10.0, 'max': 10.0})

        # 2) The Odds API: two fresh snapshots with different last_update times -> order-independent latest selection
        def make_odds_event(lu_iso, yes_odd, no_odd, over_odd, under_odd):
            return {
                'id': 'ev_multi',
                'sport_key': 'soccer_epl',
                'home_team': 'Arsenal',
                'away_team': 'Chelsea',
                'commence_time': KICKOFF,
                'bookmakers': [{
                    'key': 'pinnacle',
                    'markets': [
                        {'key': 'btts', 'last_update': lu_iso, 'outcomes': [
                            {'name': 'Yes', 'price': yes_odd}, {'name': 'No', 'price': no_odd},
                        ]},
                        {'key': 'alternate_totals', 'last_update': lu_iso, 'outcomes': [
                            {'name': 'Over', 'point': 2.5, 'price': over_odd},
                            {'name': 'Under', 'point': 2.5, 'price': under_odd},
                        ]},
                    ],
                }],
            }

        older_odds = _odds_capture(
            make_odds_event('2026-12-20T18:25:00Z', 2.05, 1.82, 2.04, 1.84),
            captured='2026-12-20T18:30:00Z', requested='2026-12-20T18:29:50Z',
        )
        newer_odds = _odds_capture(
            make_odds_event('2026-12-20T18:52:00Z', 1.82, 2.06, 1.88, 2.02),
            captured='2026-12-20T18:55:00Z', requested='2026-12-20T18:54:50Z',
        )
        o_old_first = score_market_features(dict(_base_fixture(), candidate_market_captures=[older_odds, newer_odds]))
        o_new_first = score_market_features(dict(_base_fixture(), candidate_market_captures=[newer_odds, older_odds]))
        self.assertEqual(o_old_first, o_new_first)
        exp_o_yes, _, _ = power_devig_2way(1.82, 2.06)
        exp_o_over, _, _ = power_devig_2way(1.88, 2.02)
        self.assertAlmostEqual(o_new_first['btts']['p_yes'], exp_o_yes, places=5)
        self.assertEqual(o_new_first['btts']['lag_minutes'], {'min': 8.0, 'median': 8.0, 'max': 8.0})
        self.assertAlmostEqual(o_new_first['alternate_totals']['lines'][0]['p_over'], exp_o_over, places=5)
        self.assertEqual(o_new_first['alternate_totals']['lag_minutes'], {'min': 8.0, 'median': 8.0, 'max': 8.0})

    def test_api_football_selects_target_fixtures_response_regardless_of_order(self):
        unrelated_fixtures = {
            'get': 'fixtures', 'errors': [],
            'response': [{
                'fixture': {'id': 9999999, 'date': KICKOFF, 'status': {'short': 'NS'}},
                'league': {'id': 39, 'name': 'Premier League', 'season': 2026, 'round': 'Regular Season - 16'},
                'teams': {'home': {'name': 'Liverpool'}, 'away': {'name': 'Everton'}},
            }],
        }
        target_fixtures = {
            'get': 'fixtures', 'errors': [],
            'response': [{
                'fixture': {'id': 1557511, 'date': KICKOFF, 'status': {'short': 'NS'}},
                'league': {'id': 39, 'name': 'Premier League', 'season': 2026, 'round': 'Regular Season - 16'},
                'teams': {'home': {'name': 'Arsenal'}, 'away': {'name': 'Chelsea'}},
            }],
        }
        odds_payload = {
            'get': 'odds', 'errors': [],
            'response': [{
                'fixture': {'id': 1557511, 'date': KICKOFF},
                'league': {'id': 39, 'name': 'Premier League', 'season': 2026},
                'update': FRESH_UPDATE,
                'bookmakers': [{
                    'id': 4, 'name': 'Pinnacle',
                    'bets': [
                        {'id': 8, 'name': 'Both Teams Score', 'values': [
                            {'value': 'Yes', 'odd': '1.85'}, {'value': 'No', 'odd': '2.02'},
                        ]},
                        {'id': 10, 'name': 'Exact Score', 'values': [
                            {'value': '1:0', 'odd': '7.20'}, {'value': '2:1', 'odd': '8.40'},
                        ]},
                    ],
                }],
            }],
        }

        def make_proof(url, payload_obj):
            raw = json.dumps(payload_obj, sort_keys=True)
            sha = hashlib.sha256(raw.encode('utf-8')).hexdigest()
            return sha, {'url': url, 'sha256': sha, 'payload': raw, 'requested_at': REQUESTED, 'captured_at': CAPTURED}

        unrel_sha, unrel_proof = make_proof('https://v3.football.api-sports.io/fixtures?date=2026-12-19', unrelated_fixtures)
        target_sha, target_proof = make_proof('https://v3.football.api-sports.io/fixtures?date=2026-12-20', target_fixtures)
        odds_sha, odds_proof = make_proof('https://v3.football.api-sports.io/odds?fixture=1557511', odds_payload)
        odds_capture = dict(odds_proof, provider='api-football', match_id='espn:920001', provider_match_id='1557511')

        # Unrelated /fixtures BEFORE target /fixtures, and reverse order -> both MUST return AVAILABLE identically
        fx_unrel_first = dict(
            _base_fixture(),
            score_market_captures=[odds_capture],
            quote_source_evidence={unrel_sha: unrel_proof, target_sha: target_proof},
        )
        fx_target_first = dict(
            _base_fixture(),
            score_market_captures=[odds_capture],
            quote_source_evidence={target_sha: target_proof, unrel_sha: unrel_proof},
        )
        res_unrel_first = score_market_features(fx_unrel_first)
        res_target_first = score_market_features(fx_target_first)
        self.assertEqual(res_unrel_first['correct_score']['status'], 'AVAILABLE')
        self.assertEqual(res_unrel_first['btts']['status'], 'AVAILABLE')
        self.assertEqual(res_unrel_first, res_target_first)

    def test_bookmaker_proxy_time_metadata_rejected_for_api_football_and_odds_api(self):
        # 1) API-Football bookmaker carrying quote_time_inferred_from_capture=True MUST be rejected across all markets
        events_payload = {
            'get': 'fixtures', 'errors': [],
            'response': [{
                'fixture': {'id': 1557511, 'date': KICKOFF, 'status': {'short': 'NS'}},
                'league': {'id': 39, 'name': 'Premier League', 'season': 2026, 'round': 'Regular Season - 16'},
                'teams': {'home': {'name': 'Arsenal'}, 'away': {'name': 'Chelsea'}},
            }],
        }
        ev_raw = json.dumps(events_payload, sort_keys=True)
        ev_proof = {
            'url': 'https://v3.football.api-sports.io/fixtures?date=2026-12-20',
            'sha256': hashlib.sha256(ev_raw.encode('utf-8')).hexdigest(),
            'payload': ev_raw,
            'requested_at': REQUESTED,
            'captured_at': CAPTURED,
        }
        af_proxy_odds = {
            'get': 'odds', 'errors': [],
            'response': [{
                'fixture': {'id': 1557511, 'date': KICKOFF},
                'league': {'id': 39, 'name': 'Premier League', 'season': 2026},
                'update': FRESH_UPDATE,
                'bookmakers': [{
                    'id': 4, 'name': 'Pinnacle',
                    'quote_time_inferred_from_capture': True,
                    'bets': [
                        {'id': 8, 'name': 'Both Teams Score', 'values': [
                            {'value': 'Yes', 'odd': '1.85'}, {'value': 'No', 'odd': '2.02'},
                        ]},
                        {'id': 10, 'name': 'Exact Score', 'values': [
                            {'value': '1:0', 'odd': '7.20'}, {'value': '2:1', 'odd': '8.40'},
                        ]},
                        {'id': 16, 'name': 'Total - Home', 'values': [
                            {'value': 'Over 1.5', 'odd': '1.78'}, {'value': 'Under 1.5', 'odd': '2.08'},
                        ]},
                        {'id': 38, 'name': 'Exact Goals Number', 'values': [
                            {'value': '0', 'odd': '11.0'}, {'value': '1', 'odd': '4.75'},
                        ]},
                    ],
                }],
            }],
        }
        af_raw = json.dumps(af_proxy_odds, sort_keys=True)
        af_capture = {
            'provider': 'api-football',
            'match_id': 'espn:920001',
            'provider_match_id': '1557511',
            'url': 'https://v3.football.api-sports.io/odds?fixture=1557511',
            'sha256': hashlib.sha256(af_raw.encode('utf-8')).hexdigest(),
            'payload': af_raw,
            'requested_at': REQUESTED,
            'captured_at': CAPTURED,
            'provider_event_evidence': ev_proof,
        }
        res_af = score_market_features(dict(_base_fixture(), score_market_captures=[af_capture]))
        self.assertEqual(res_af['btts']['status'], 'UNAVAILABLE')
        self.assertEqual(res_af['btts']['reason'], 'MISSING_RECEIPT')
        self.assertEqual(res_af['correct_score']['status'], 'UNAVAILABLE')
        self.assertEqual(res_af['correct_score']['reason'], 'MISSING_RECEIPT')
        self.assertEqual(res_af['api_football_secondary']['team_totals']['status'], 'UNAVAILABLE')
        self.assertEqual(res_af['api_football_secondary']['team_totals']['reason'], 'MISSING_RECEIPT')
        self.assertEqual(res_af['api_football_secondary']['exact_goals']['status'], 'UNAVAILABLE')
        self.assertEqual(res_af['api_football_secondary']['exact_goals']['reason'], 'MISSING_RECEIPT')

        # 2) The Odds API bookmaker-level and market-level proxy markers MUST also be rejected
        for level in ('bookmaker', 'market'):
            with self.subTest(odds_api_proxy_level=level):
                book = {
                    'key': 'pinnacle',
                    'markets': [
                        {'key': 'btts', 'last_update': FRESH_UPDATE, 'outcomes': [
                            {'name': 'Yes', 'price': 1.85}, {'name': 'No', 'price': 2.02},
                        ]},
                        {'key': 'alternate_totals', 'last_update': FRESH_UPDATE, 'outcomes': [
                            {'name': 'Over', 'point': 2.5, 'price': 1.92},
                            {'name': 'Under', 'point': 2.5, 'price': 1.98},
                        ]},
                    ],
                }
                if level == 'bookmaker':
                    book['quote_time_inferred_from_capture'] = True
                else:
                    for m in book['markets']:
                        m['quote_time_inferred_from_capture'] = True
                ev = {
                    'id': 'ev_proxy_bk',
                    'sport_key': 'soccer_epl',
                    'home_team': 'Arsenal',
                    'away_team': 'Chelsea',
                    'commence_time': KICKOFF,
                    'bookmakers': [book],
                }
                res_odds = score_market_features(dict(_base_fixture(), candidate_market_captures=[_odds_capture(ev)]))
                self.assertEqual(res_odds['btts']['status'], 'UNAVAILABLE')
                self.assertEqual(res_odds['btts']['reason'], 'MISSING_RECEIPT')
                self.assertEqual(res_odds['alternate_totals']['status'], 'UNAVAILABLE')
                self.assertEqual(res_odds['alternate_totals']['reason'], 'MISSING_RECEIPT')

    def test_post_verification_dedup_prevents_incomplete_attachment_from_masking_valid_capture(self):
        # 1) API-Football: incomplete capture (no provider_event_evidence) with IDENTICAL (url, sha, captured_at)
        # placed BEFORE a complete archived capture MUST NOT mask the valid capture in either order.
        events_payload = {
            'get': 'fixtures', 'errors': [],
            'response': [{
                'fixture': {'id': 1557511, 'date': KICKOFF, 'status': {'short': 'NS'}},
                'league': {'id': 39, 'name': 'Premier League', 'season': 2026, 'round': 'Regular Season - 16'},
                'teams': {'home': {'name': 'Arsenal'}, 'away': {'name': 'Chelsea'}},
            }],
        }
        ev_raw = json.dumps(events_payload, sort_keys=True)
        ev_proof = {
            'url': 'https://v3.football.api-sports.io/fixtures?date=2026-12-20',
            'sha256': hashlib.sha256(ev_raw.encode('utf-8')).hexdigest(),
            'payload': ev_raw,
            'requested_at': REQUESTED,
            'captured_at': CAPTURED,
        }
        odds_payload = {
            'get': 'odds', 'errors': [],
            'response': [{
                'fixture': {'id': 1557511, 'date': KICKOFF},
                'league': {'id': 39, 'name': 'Premier League', 'season': 2026},
                'update': FRESH_UPDATE,
                'bookmakers': [{
                    'id': 4, 'name': 'Pinnacle',
                    'bets': [
                        {'id': 8, 'name': 'Both Teams Score', 'values': [
                            {'value': 'Yes', 'odd': '1.85'}, {'value': 'No', 'odd': '2.02'},
                        ]},
                        {'id': 10, 'name': 'Exact Score', 'values': [
                            {'value': '1:0', 'odd': '7.20'}, {'value': '2:1', 'odd': '8.40'},
                        ]},
                    ],
                }],
            }],
        }
        raw = json.dumps(odds_payload, sort_keys=True)
        sha = hashlib.sha256(raw.encode('utf-8')).hexdigest()
        incomplete = {
            'provider': 'api-football',
            'match_id': 'espn:920001',
            'provider_match_id': '1557511',
            'url': 'https://v3.football.api-sports.io/odds?fixture=1557511',
            'sha256': sha,
            'payload': raw,
            'requested_at': REQUESTED,
            'captured_at': CAPTURED,
            # Intentionally missing provider_event_evidence!
        }
        complete = dict(incomplete, provider_event_evidence=ev_proof)

        res_inc_first = score_market_features(dict(_base_fixture(), score_market_captures=[incomplete, complete]))
        res_cmp_first = score_market_features(dict(_base_fixture(), score_market_captures=[complete, incomplete]))
        self.assertEqual(res_inc_first['correct_score']['status'], 'AVAILABLE')
        self.assertEqual(res_inc_first['btts']['status'], 'AVAILABLE')
        self.assertEqual(res_cmp_first['correct_score']['status'], 'AVAILABLE')
        self.assertEqual(res_cmp_first['btts']['status'], 'AVAILABLE')
        self.assertEqual(res_inc_first['correct_score']['per_book_quote_counts'],
                         res_cmp_first['correct_score']['per_book_quote_counts'])
        self.assertEqual(res_inc_first['btts']['p_yes'], res_cmp_first['btts']['p_yes'])

        # 2) The Odds API: incomplete receipt (missing payload) before complete capture MUST NOT mask valid capture
        ev = {
            'id': 'ev_dedup',
            'sport_key': 'soccer_epl',
            'home_team': 'Arsenal',
            'away_team': 'Chelsea',
            'commence_time': KICKOFF,
            'bookmakers': [{
                'key': 'pinnacle',
                'markets': [{
                    'key': 'btts', 'last_update': FRESH_UPDATE,
                    'outcomes': [{'name': 'Yes', 'price': 1.85}, {'name': 'No', 'price': 2.02}],
                }],
            }],
        }
        odds_complete = _odds_capture(ev, markets='btts')
        odds_incomplete = {k: v for k, v in odds_complete.items() if k != 'payload'}
        o_inc_first = score_market_features(dict(_base_fixture(), candidate_market_captures=[odds_incomplete, odds_complete]))
        o_cmp_first = score_market_features(dict(_base_fixture(), candidate_market_captures=[odds_complete, odds_incomplete]))
        self.assertEqual(o_inc_first['btts']['status'], 'AVAILABLE')
        self.assertEqual(o_cmp_first['btts']['status'], 'AVAILABLE')
        self.assertEqual(o_inc_first['btts']['p_yes'], o_cmp_first['btts']['p_yes'])

    def test_oddspapi_betfair_mid_prob_pinnacle_freshness_proxy_and_identity_contracts(self):
        def make_oddspapi_capture(payload, *, captured=CAPTURED, requested=REQUESTED,
                                  fid='id1000001761301153', raw_response_sha256=None):
            raw = json.dumps(payload, sort_keys=True)
            sha = hashlib.sha256(raw.encode('utf-8')).hexdigest()
            cap = {
                'provider': 'oddspapi',
                'match_id': 'espn:920001',
                'provider_match_id': fid,
                'url': f'https://api.oddspapi.io/v4/odds?fixtureId={fid}&bookmakers=betfair-ex%2Cpinnacle',
                'sha256': sha,
                'payload': raw,
                'requested_at': requested,
                'captured_at': captured,
                'fetched_at': captured,
                'http_status': 200,
                'status': 'OK',
            }
            if raw_response_sha256 is not None:
                cap['raw_response_sha256'] = raw_response_sha256
            return cap

        # 1) Valid betfair-ex (Back/Lay mid prob) + pinnacle (active=True), plus one-sided, crossed, inactive, unknown ID, stale cell
        #    Live-verified home-fastest Market 10336 IDs: 10336=0:0, 10337=1:0, 10338=2:0, 10345=1:1, 10346=2:1
        payload = {
            'fixtureId': 'id1000001761301153',
            'sportId': 10,
            'tournamentId': 17,
            'participant1Name': 'Arsenal',
            'participant2Name': 'Chelsea',
            'startTime': KICKOFF,
            'statusId': 0,
            'statusName': 'Pre-Game',
            'bookmakerOdds': {
                'betfair-ex': {
                    'bookmakerIsActive': True,
                    'markets': {
                        '10336': {
                            'marketActive': True,
                            'outcomes': {
                                '10337': {  # 1:0 valid bilateral Back=7.4 / Lay=7.6
                                    'players': {'0': {
                                        'active': True,
                                        'changedAt': FRESH_UPDATE,
                                        'exchangeMeta': {
                                            'availableToBack': [{'price': 7.4, 'size': 220.0}],
                                            'availableToLay': [{'price': 7.6, 'size': 180.0}],
                                            'tradedVolume': 5100.0,
                                        },
                                    }},
                                },
                                '10346': {  # 2:1 valid bilateral Back=8.0 / Lay=8.4
                                    'players': {'0': {
                                        'active': True,
                                        'changedAt': FRESH_UPDATE,
                                        'exchangeMeta': {
                                            'availableToBack': [{'price': 8.0, 'size': 150.0}],
                                            'availableToLay': [{'price': 8.4, 'size': 110.0}],
                                            'tradedVolume': 2900.0,
                                        },
                                    }},
                                },
                                '10336': {  # 0:0 one-sided back-only -> marked ONE_SIDED_ONLY, NOT admitted to cells
                                    'players': {'0': {
                                        'active': True,
                                        'changedAt': FRESH_UPDATE,
                                        'exchangeMeta': {
                                            'availableToBack': [{'price': 12.0, 'size': 30.0}],
                                            'availableToLay': [],
                                            'tradedVolume': 80.0,
                                        },
                                    }},
                                },
                                '10345': {  # 1:1 crossed book (back 7.5 > lay 7.0) -> rejected
                                    'players': {'0': {
                                        'active': True,
                                        'changedAt': FRESH_UPDATE,
                                        'exchangeMeta': {
                                            'availableToBack': [{'price': 7.5, 'size': 50.0}],
                                            'availableToLay': [{'price': 7.0, 'size': 50.0}],
                                            'tradedVolume': 100.0,
                                        },
                                    }},
                                },
                                '10338': {  # 2:0 stale > 60m -> rejected
                                    'players': {'0': {
                                        'active': True,
                                        'changedAt': STALE_UPDATE,
                                        'exchangeMeta': {
                                            'availableToBack': [{'price': 9.0, 'size': 100.0}],
                                            'availableToLay': [{'price': 9.4, 'size': 100.0}],
                                            'tradedVolume': 500.0,
                                        },
                                    }},
                                },
                                '999999': {  # unknown outcomeId -> strictly skipped, never guessed
                                    'players': {'0': {
                                        'active': True,
                                        'changedAt': FRESH_UPDATE,
                                        'exchangeMeta': {
                                            'availableToBack': [{'price': 50.0, 'size': 10.0}],
                                            'availableToLay': [{'price': 60.0, 'size': 10.0}],
                                        },
                                    }},
                                },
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
                                '10337': {'players': {'0': {'active': True, 'price': 7.45, 'changedAt': FRESH_UPDATE}}},
                                '10346': {'players': {'0': {'active': True, 'price': 8.25, 'changedAt': FRESH_UPDATE}}},
                                '10345': {'players': {'0': {'active': False, 'price': 6.80, 'changedAt': FRESH_UPDATE}}},
                            },
                        },
                    },
                },
            },
        }
        raw_upstream_sha = 'b' * 64
        res = score_market_features(dict(
            _base_fixture(),
            score_market_captures=[make_oddspapi_capture(payload, raw_response_sha256=raw_upstream_sha)],
        ))
        cs = res['correct_score']
        self.assertEqual(cs['status'], 'AVAILABLE')
        self.assertIsNone(cs['reason'])
        self.assertEqual(cs['source_provider'], 'oddspapi')
        self.assertEqual(cs['books'], ['betfair-ex', 'pinnacle'])
        self.assertEqual(cs['book_count'], 2)
        self.assertEqual(cs['bookmaker_family_count'], 2)
        self.assertEqual(cs['bookmaker_families'], ['betfair', 'pinnacle'])
        self.assertEqual(cs['sharp_book_count'], 2)
        self.assertTrue(cs['has_dual_sharp_books'])
        self.assertTrue(cs['has_dual_book_shared_cell'])
        self.assertEqual(cs['shared_cell_count'], 2)
        self.assertIsNotNone(cs['dispersion'])
        self.assertEqual(cs['one_sided_only_count'], 1)
        self.assertEqual(cs['one_sided_cells'][0]['score'], '0:0')
        self.assertEqual(cs['one_sided_cells'][0]['available_side'], 'back_only')
        self.assertEqual(cs['unknown_outcome_count'], 1)
        self.assertNotIn('matrix', cs)
        self.assertNotIn('probabilities', cs)

        # Verify exact betfair-ex mid-probability math: (1/7.4 + 1/7.6)/2
        expected_mid_prob = 0.5 * ((1.0 / 7.4) + (1.0 / 7.6))
        expected_eff_odd = 1.0 / expected_mid_prob
        bf_info = cs['book_cell_odds']['betfair-ex']
        self.assertEqual(set(bf_info['cells'].keys()), {'1:0', '2:1'})
        self.assertAlmostEqual(bf_info['cells']['1:0'], expected_eff_odd, places=5)
        self.assertAlmostEqual(bf_info['cell_implied_probs']['1:0'], expected_mid_prob, places=5)
        bf_detail = bf_info['cell_details']['1:0']
        self.assertEqual(bf_detail['pricing_basis'], 'exchange_mid_probability')
        self.assertEqual(bf_detail['back_price'], 7.4)
        self.assertEqual(bf_detail['back_size'], 220.0)
        self.assertEqual(bf_detail['lay_price'], 7.6)
        self.assertEqual(bf_detail['lay_size'], 180.0)
        self.assertEqual(bf_detail['traded_volume'], 5100.0)

        # Verify pinnacle kept ONLY active=True cells and preserved raw_response_sha256 audit link
        pin_info = cs['book_cell_odds']['pinnacle']
        self.assertEqual(set(pin_info['cells'].keys()), {'1:0', '2:1'})
        self.assertEqual(pin_info['cells']['1:0'], 7.45)
        self.assertEqual(pin_info['raw_response_sha256'], raw_upstream_sha)
        self.assertEqual(bf_info['raw_response_sha256'], raw_upstream_sha)

        # 2) All outcomes stale > 60m -> STALE_OVER_60M
        stale_payload = copy.deepcopy(payload)
        for bk_obj in stale_payload['bookmakerOdds'].values():
            for out_obj in bk_obj['markets']['10336']['outcomes'].values():
                out_obj['players']['0']['changedAt'] = STALE_UPDATE
        res_stale = score_market_features(dict(_base_fixture(), score_market_captures=[make_oddspapi_capture(stale_payload)]))
        self.assertEqual(res_stale['correct_score']['status'], 'UNAVAILABLE')
        self.assertEqual(res_stale['correct_score']['reason'], 'STALE_OVER_60M')
        self.assertEqual(res_stale['correct_score']['source_provider'], 'oddspapi')

        # 3) Missing changedAt OR changedAt >= captured_at NEVER substitutes captured_at/fetched_at -> MISSING_RECEIPT
        for bad_ts in (None, CAPTURED):
            bad_clock_payload = copy.deepcopy(payload)
            for bk_obj in bad_clock_payload['bookmakerOdds'].values():
                for out_obj in bk_obj['markets']['10336']['outcomes'].values():
                    if bad_ts is None:
                        out_obj['players']['0'].pop('changedAt', None)
                    else:
                        out_obj['players']['0']['changedAt'] = bad_ts
            res_noclk = score_market_features(dict(_base_fixture(), score_market_captures=[make_oddspapi_capture(bad_clock_payload)]))
            self.assertEqual(res_noclk['correct_score']['status'], 'UNAVAILABLE')
            self.assertEqual(res_noclk['correct_score']['reason'], 'MISSING_RECEIPT')

        # 4) Proxy timestamp metadata at player / bookmaker / exchangeMeta level -> rejected (MISSING_RECEIPT)
        proxy_payload = copy.deepcopy(payload)
        proxy_payload['bookmakerOdds']['betfair-ex']['quote_time_inferred_from_capture'] = True
        proxy_payload['bookmakerOdds']['pinnacle']['markets']['10336']['outcomes']['10337']['players']['0']['quote_time_inferred_from_capture'] = True
        proxy_payload['bookmakerOdds']['pinnacle']['markets']['10336']['outcomes']['10346']['players']['0']['quote_time_inferred_from_capture'] = True
        res_proxy = score_market_features(dict(_base_fixture(), score_market_captures=[make_oddspapi_capture(proxy_payload)]))
        self.assertEqual(res_proxy['correct_score']['status'], 'UNAVAILABLE')
        self.assertEqual(res_proxy['correct_score']['reason'], 'MISSING_RECEIPT')

        # 5) Identity binding fail-closed: swapped teams, wrong tournamentId, late kickoff, in-play statusId=1
        for label, mutator in (
            ('swapped_teams', lambda p: p.update(participant1Name='Chelsea', participant2Name='Arsenal')),
            ('wrong_tournament', lambda p: p.update(tournamentId=8)),  # esp.1 instead of eng.1
            ('wrong_kickoff', lambda p: p.update(startTime='2026-12-20T21:30:00Z')),
            ('in_play', lambda p: p.update(statusId=1, statusName='In-Play')),
        ):
            with self.subTest(identity_case=label):
                bad_id = copy.deepcopy(payload)
                mutator(bad_id)
                res_bad = score_market_features(dict(_base_fixture(), score_market_captures=[make_oddspapi_capture(bad_id)]))
                self.assertEqual(res_bad['correct_score']['status'], 'UNAVAILABLE')
                self.assertEqual(res_bad['correct_score']['reason'], 'IDENTITY_CONFLICT')

        # 6) Multi-snapshot order independence: latest changedAt wins regardless of capture order
        older_payload = copy.deepcopy(payload)
        older_payload['bookmakerOdds']['pinnacle']['markets']['10336']['outcomes']['10337']['players']['0'].update(
            price=8.10, changedAt='2026-12-20T18:20:00Z',
        )
        older_cap = make_oddspapi_capture(older_payload, captured='2026-12-20T18:25:00Z', requested='2026-12-20T18:24:50Z')
        newer_cap = make_oddspapi_capture(payload, captured=CAPTURED, requested=REQUESTED)
        r_old_first = score_market_features(dict(_base_fixture(), score_market_captures=[older_cap, newer_cap]))
        r_new_first = score_market_features(dict(_base_fixture(), score_market_captures=[newer_cap, older_cap]))
        self.assertEqual(r_old_first, r_new_first)
        self.assertEqual(r_new_first['correct_score']['book_cell_odds']['pinnacle']['cells']['1:0'], 7.45)

        # 7) Multi-snapshot superseding: newer active=False / one-sided / bookmakerIsActive=False / marketActive=False
        #    MUST evict older snapshot quotes so withdrawn prices never leak back (order-independent).
        revoked_cell_payload = copy.deepcopy(payload)
        # Pinnacle deactivates 1:0 (10337), keeps 2:1 (10346); betfair-ex turns 1:0 one-sided back-only
        revoked_cell_payload['bookmakerOdds']['pinnacle']['markets']['10336']['outcomes']['10337']['players']['0'].update(
            active=False, changedAt='2026-12-20T18:52:00Z',
        )
        revoked_cell_payload['bookmakerOdds']['betfair-ex']['markets']['10336']['outcomes']['10337']['players']['0']['changedAt'] = '2026-12-20T18:52:00Z'
        revoked_cell_payload['bookmakerOdds']['betfair-ex']['markets']['10336']['outcomes']['10337']['players']['0']['exchangeMeta']['availableToLay'] = []
        revoked_cap = make_oddspapi_capture(
            revoked_cell_payload, captured='2026-12-20T18:57:00Z', requested='2026-12-20T18:56:50Z',
        )
        ev_old_first = score_market_features(dict(_base_fixture(), score_market_captures=[older_cap, revoked_cap]))
        ev_new_first = score_market_features(dict(_base_fixture(), score_market_captures=[revoked_cap, older_cap]))
        self.assertEqual(ev_old_first, ev_new_first)
        self.assertNotIn('1:0', ev_old_first['correct_score']['book_cell_odds']['pinnacle']['cells'])
        self.assertIn('2:1', ev_old_first['correct_score']['book_cell_odds']['pinnacle']['cells'])
        self.assertNotIn('1:0', ev_old_first['correct_score']['book_cell_odds']['betfair-ex']['cells'])
        self.assertIn('2:1', ev_old_first['correct_score']['book_cell_odds']['betfair-ex']['cells'])
        self.assertIn('1:0', {r['score'] for r in ev_old_first['correct_score']['one_sided_cells']})

        # Bookmaker or Market 10336 deactivated in newer snapshot -> evicts all earlier quotes for that bookmaker
        for disable_label, disable_fn in (
            ('bookmaker_inactive', lambda p: p['bookmakerOdds']['pinnacle'].update(bookmakerIsActive=False)),
            ('market_inactive', lambda p: p['bookmakerOdds']['pinnacle']['markets']['10336'].update(marketActive=False)),
        ):
            with self.subTest(disable_mode=disable_label):
                dis_payload = copy.deepcopy(payload)
                disable_fn(dis_payload)
                dis_cap = make_oddspapi_capture(
                    dis_payload, captured='2026-12-20T18:58:00Z', requested='2026-12-20T18:57:50Z',
                )
                d_res_a = score_market_features(dict(_base_fixture(), score_market_captures=[older_cap, dis_cap]))
                d_res_b = score_market_features(dict(_base_fixture(), score_market_captures=[dis_cap, older_cap]))
                self.assertEqual(d_res_a, d_res_b)
                self.assertNotIn('pinnacle', d_res_a['correct_score']['books'])
                self.assertEqual(d_res_a['correct_score']['books'], ['betfair-ex'])

        # 8) Live OddsPapi v4 pre-game statusName='Upcoming' with statusId=0 MUST be accepted
        upcoming_payload = copy.deepcopy(payload)
        upcoming_payload['statusId'] = 0
        upcoming_payload['statusName'] = 'Upcoming'
        res_upcoming = score_market_features(dict(
            _base_fixture(),
            score_market_captures=[make_oddspapi_capture(upcoming_payload)],
        ))
        self.assertEqual(res_upcoming['correct_score']['status'], 'AVAILABLE')
        self.assertEqual(res_upcoming['correct_score']['source_provider'], 'oddspapi')
        self.assertEqual(res_upcoming['correct_score']['books'], ['betfair-ex', 'pinnacle'])
        # statusId=1 even with statusName='Upcoming' still fails closed
        bad_upcoming = copy.deepcopy(upcoming_payload)
        bad_upcoming['statusId'] = 1
        res_bad_upcoming = score_market_features(dict(
            _base_fixture(),
            score_market_captures=[make_oddspapi_capture(bad_upcoming)],
        ))
        self.assertEqual(res_bad_upcoming['correct_score']['status'], 'UNAVAILABLE')
        self.assertEqual(res_bad_upcoming['correct_score']['reason'], 'IDENTITY_CONFLICT')

    def test_oddspapi_collector_and_parser_require_zero_numpy(self):
        script = """
import sys
from runtime.automation.oddspapi_correct_score_snapshot import MARKET_10336_OUTCOME_MAP
from runtime.research.candidate_archive_inputs import prepare_candidate_fixture
from runtime.research.score_market_features import score_market_features

assert len(MARKET_10336_OUTCOME_MAP) == 64
assert 'numpy' not in sys.modules
assert 'scipy' not in sys.modules
"""
        completed = subprocess.run(
            [sys.executable, '-E', '-S', '-B', '-c', script],
            cwd=Path(__file__).resolve().parents[2],
            text=True,
            capture_output=True,
            timeout=30,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)


if __name__ == '__main__':
    unittest.main()
