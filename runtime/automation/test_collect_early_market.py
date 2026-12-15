"""Offline unit tests for the zero-waste early-market batch collector."""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock
from urllib.error import HTTPError

if __package__:
    from .collect_early_market import run_batch
else:
    from collect_early_market import run_batch


def _make_board(competition, kickoff_iso, *, event_id='9001'):
    return _make_board_events(competition, [(event_id, kickoff_iso)])


def _make_board_events(competition, event_specs):
    if competition in ('uefa.champions', 'uefa.europa', 'uefa.europa.conf'):
        league_season = {'year': 2026, 'type': {'id': '1', 'type': 14534, 'name': 'League Phase'}}
        event_season = {'year': 2026, 'type': 14534, 'slug': 'league-phase'}
    else:
        league_season = {'year': 2026, 'type': {'id': '1', 'type': 1, 'name': 'Regular Season'}}
        event_season = {'year': 2026, 'type': 1, 'slug': 'regular-season'}
    return {
        'leagues': [{'slug': competition, 'season': league_season}],
        'events': [
            {
                'id': str(eid),
                'date': kickoff_iso,
                'season': event_season,
                'status': {'type': {'state': 'pre', 'completed': False}},
                'competitions': [{
                    'competitors': [
                        {'homeAway': 'home', 'team': {'id': '10', 'displayName': 'Home FC'}},
                        {'homeAway': 'away', 'team': {'id': '20', 'displayName': 'Away FC'}},
                    ],
                }],
            }
            for eid, kickoff_iso in event_specs
        ],
    }


def _h2h_obs(home=2.1, draw=3.4, away=3.5):
    return {
        'field': 'market_quote',
        'value': {
            'bookmaker': 'pinnacle',
            'market': 'h2h',
            'odds': {'home': home, 'draw': draw, 'away': away},
        },
    }


def _write_validated_channel(run_dir, snapshots, *, created_at):
    Path(run_dir).mkdir(parents=True, exist_ok=False)
    channel = {
        'schema': 'WCPP-MARKET-CHANNEL-1',
        'status': 'VALIDATED',
        'created_at': created_at,
        'market_model_ready': True,
        'verified_quote_count': sum(len(s.get('observations') or ()) for s in snapshots),
        'covered_fixture_count': len(snapshots),
        'snapshots': snapshots,
    }
    (Path(run_dir) / 'market-channel.json').write_text(json.dumps(channel), encoding='utf-8')
    return channel


def _empty_board(competition):
    return {'leagues': [{'slug': competition}], 'events': []}


class CollectEarlyMarketTests(unittest.TestCase):
    now = datetime(2026, 12, 9, 0, 30, 0, tzinfo=timezone.utc)  # 08:30 BJT

    def test_zero_window_matches_makes_zero_odds_api_calls(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = Path(tmp) / 'market' / 'runs'
            # One fixture too soon (10h), one fixture too far (26h), one empty competition
            too_soon = (self.now + timedelta(hours=10)).isoformat().replace('+00:00', 'Z')
            too_far = (self.now + timedelta(hours=26)).isoformat().replace('+00:00', 'Z')

            def fake_board(comp, day):
                if comp == 'eng.1' and day == '20261209':
                    return _make_board('eng.1', too_soon, event_id='101')
                if comp == 'uefa.champions' and day == '20261210':
                    return _make_board('uefa.champions', too_far, event_id='102')
                return _empty_board(comp)

            collector = MagicMock()
            report = run_batch(
                runs_dir,
                competitions=['eng.1', 'uefa.champions'],
                min_hours=16,
                max_hours=22,
                now=self.now,
                board_fetcher=fake_board,
                collector=collector,
                environ={'WCPP_ODDS_API_KEY': 'SYNTHETIC_TEST_KEY'},
            )
            self.assertEqual(report['status'], 'COMPLETED')
            self.assertEqual(report['odds_api_calls'], 0)
            self.assertEqual(report['collected'], [])
            self.assertEqual(len(report['skipped_no_window_matches']), 4)
            collector.assert_not_called()
            self.assertFalse(runs_dir.exists())

    def test_window_hit_invokes_collector_only_for_matched_competition_and_day(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = Path(tmp) / 'market' / 'runs'
            # 19.5h ahead -> 2026-12-09T20:00:00Z (04:00 BJT next day), strictly inside [16h, 22h]
            in_window_kickoff = (self.now + timedelta(hours=19, minutes=30)).isoformat().replace('+00:00', 'Z')

            def fake_board(comp, day):
                if comp == 'uefa.champions' and day == '20261209':
                    return _make_board('uefa.champions', in_window_kickoff, event_id='401915367')
                return _empty_board(comp)

            captured_calls = []

            def fake_collect(out_dir, *, competition, date, market_max_age_seconds, regions):
                captured_calls.append((Path(out_dir), competition, date))
                return _write_validated_channel(
                    out_dir,
                    [{
                        'created_at': self.now.isoformat(),
                        'target': {'match_id': 'espn:401915367', 'cutoff_at': self.now.isoformat()},
                        'observations': [_h2h_obs()],
                    }],
                    created_at=self.now.isoformat(),
                )

            report = run_batch(
                runs_dir,
                competitions=['eng.1,uefa.champions'],
                min_hours=16,
                max_hours=22,
                now=self.now,
                board_fetcher=fake_board,
                collector=fake_collect,
                environ={'WCPP_ODDS_API_KEY': 'SYNTHETIC_TEST_KEY'},
            )
            self.assertEqual(report['status'], 'COMPLETED')
            self.assertEqual(report['odds_api_calls'], 1)
            self.assertEqual(len(captured_calls), 1)
            out_dir, comp, day = captured_calls[0]
            self.assertEqual((comp, day), ('uefa.champions', '20261209'))
            self.assertEqual(out_dir.name, '20261209-uefa.champions-early-0030Z')
            self.assertEqual(report['collected'][0]['status'], 'VALIDATED')
            self.assertEqual(report['collected'][0]['window_match_count'], 1)

            # Re-running immediately must skip idempotently with 0 Odds API calls
            second_collector = MagicMock()
            report2 = run_batch(
                runs_dir,
                competitions=['eng.1', 'uefa.champions'],
                min_hours=16,
                max_hours=22,
                now=self.now + timedelta(minutes=15),
                board_fetcher=fake_board,
                collector=second_collector,
                environ={'WCPP_ODDS_API_KEY': 'SYNTHETIC_TEST_KEY'},
            )
            self.assertEqual(report2['odds_api_calls'], 0)
            self.assertEqual(len(report2['skipped_already_validated']), 1)
            self.assertEqual(report2['skipped_already_validated'][0]['existing_dir'], '20261209-uefa.champions-early-0030Z')
            second_collector.assert_not_called()

    def test_non_validated_existing_dir_does_not_block_rerun_or_collide(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = Path(tmp) / 'market' / 'runs'
            failed_dir = runs_dir / '20261209-eng.1-early-0030Z'
            failed_dir.mkdir(parents=True)
            (failed_dir / 'market-channel.json').write_text(
                json.dumps({'status': 'COLLECTION_FAILED', 'market_model_ready': False}),
                encoding='utf-8',
            )
            in_window = (self.now + timedelta(hours=18)).isoformat().replace('+00:00', 'Z')

            def fake_board(comp, day):
                if comp == 'eng.1' and day == '20261209':
                    return _make_board('eng.1', in_window, event_id='201')
                return _empty_board(comp)

            called_dirs = []

            def fake_collect(out_dir, **kwargs):
                called_dirs.append(Path(out_dir).name)
                Path(out_dir).mkdir(parents=True, exist_ok=False)
                return {'status': 'VALIDATED', 'verified_quote_count': 10, 'covered_fixture_count': 1}

            report = run_batch(
                runs_dir,
                competitions=['eng.1'],
                min_hours=16,
                max_hours=22,
                now=self.now,
                board_fetcher=fake_board,
                collector=fake_collect,
                environ={'WCPP_ODDS_API_KEY': 'SYNTHETIC_TEST_KEY'},
            )
            self.assertEqual(report['odds_api_calls'], 1)
            self.assertEqual(called_dirs, ['20261209-eng.1-early-0030Z-2'])

    def test_missing_api_key_exits_safely_without_mutating_market_runs(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = Path(tmp) / 'market' / 'runs'
            in_window = (self.now + timedelta(hours=18)).isoformat().replace('+00:00', 'Z')

            def fake_board(comp, day):
                if comp == 'eng.1' and day == '20261209':
                    return _make_board('eng.1', in_window, event_id='301')
                return _empty_board(comp)

            collector = MagicMock()
            report = run_batch(
                runs_dir,
                competitions=['eng.1'],
                min_hours=16,
                max_hours=22,
                now=self.now,
                board_fetcher=fake_board,
                collector=collector,
                environ={},
            )
            self.assertEqual(report['status'], 'MISSING_CREDENTIAL')
            self.assertEqual(report['required_secret'], 'WCPP_ODDS_API_KEY')
            self.assertEqual(report['odds_api_calls'], 0)
            self.assertEqual(len(report['pending_targets']), 1)
            collector.assert_not_called()
            self.assertFalse(runs_dir.exists())

    def test_saturday_early_capture_does_not_skip_late_kickoff_uncovered_or_exceeding_max_hours(self):
        # Saturday 08:30 BJT = 2026-12-12T00:30:00Z; late kickoff is 20:00Z (04:00 BJT Sun, 19.5h ahead).
        # Friday 00:00 BJT Sat = 2026-12-11T16:00:00Z captured early kickoffs (28h before the 20:00Z late kickoff).
        sat_morning_utc = datetime(2026, 12, 12, 0, 30, 0, tzinfo=timezone.utc)
        fri_early_capture_iso = '2026-12-11T16:00:00+00:00'
        sat_early_kickoff = '2026-12-12T12:30:00Z'
        sat_late_kickoff = '2026-12-12T20:00:00Z'

        for label, prior_snaps in (
            (
                'late_match_id_missing_from_early_capture',
                [{
                    'created_at': fri_early_capture_iso,
                    'target': {'match_id': 'espn:5001', 'cutoff_at': fri_early_capture_iso},
                    'observations': [_h2h_obs()],
                }],
            ),
            (
                'late_match_id_present_but_older_than_max_hours',
                [
                    {
                        'created_at': fri_early_capture_iso,
                        'target': {'match_id': 'espn:5001', 'cutoff_at': fri_early_capture_iso},
                        'observations': [_h2h_obs()],
                    },
                    {
                        # 20:00Z - 16:00Z prev day = 28h > max_hours (22h)
                        'created_at': fri_early_capture_iso,
                        'target': {'match_id': 'espn:5002', 'cutoff_at': fri_early_capture_iso},
                        'observations': [_h2h_obs()],
                    },
                ],
            ),
            (
                'late_match_id_within_max_hours_but_zero_observations',
                [{
                    'created_at': '2026-12-12T00:00:00+00:00',
                    'target': {'match_id': 'espn:5002', 'cutoff_at': '2026-12-12T00:00:00+00:00'},
                    'observations': [],
                }],
            ),
        ):
            with self.subTest(case=label), tempfile.TemporaryDirectory() as tmp:
                runs_dir = Path(tmp) / 'market' / 'runs'
                _write_validated_channel(
                    runs_dir / '20261212-eng.1-early-1600Z',
                    prior_snaps,
                    created_at=fri_early_capture_iso,
                )

                def fake_board(comp, day):
                    if comp == 'eng.1' and day == '20261212':
                        return _make_board_events(
                            'eng.1',
                            [('5001', sat_early_kickoff), ('5002', sat_late_kickoff)],
                        )
                    return _empty_board(comp)

                called_dirs = []

                def fake_collect(out_dir, **kwargs):
                    called_dirs.append(Path(out_dir).name)
                    return _write_validated_channel(
                        out_dir,
                        [{
                            'created_at': sat_morning_utc.isoformat(),
                            'target': {'match_id': 'espn:5002', 'cutoff_at': sat_morning_utc.isoformat()},
                            'observations': [_h2h_obs()],
                        }],
                        created_at=sat_morning_utc.isoformat(),
                    )

                report = run_batch(
                    runs_dir,
                    competitions=['eng.1'],
                    min_hours=16,
                    max_hours=22,
                    now=sat_morning_utc,
                    board_fetcher=fake_board,
                    collector=fake_collect,
                    environ={'WCPP_ODDS_API_KEY': 'SYNTHETIC_TEST_KEY'},
                )
                self.assertEqual(report['odds_api_calls'], 1)
                self.assertEqual(report['skipped_already_validated'], [])
                self.assertEqual(called_dirs, ['20261212-eng.1-early-0030Z'])

    def test_all_window_targets_covered_within_max_hours_skips_idempotently(self):
        sat_morning_utc = datetime(2026, 12, 12, 0, 30, 0, tzinfo=timezone.utc)
        # Two late matches (18:00Z and 20:00Z) both inside [16h, 22h] window.
        # Captured at 2026-12-11T22:15:00Z -> leads are 19.75h and 21.75h (both <= 22h).
        fresh_cutoff = '2026-12-11T22:15:00+00:00'
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = Path(tmp) / 'market' / 'runs'
            _write_validated_channel(
                runs_dir / '20261212-eng.1-early-2215Z',
                [
                    {
                        'created_at': fresh_cutoff,
                        'target': {'match_id': 'espn:6001', 'cutoff_at': fresh_cutoff},
                        'observations': [_h2h_obs()],
                    },
                    {
                        'created_at': fresh_cutoff,
                        'target': {'match_id': 'espn:6002', 'cutoff_at': fresh_cutoff},
                        'observations': [_h2h_obs()],
                    },
                ],
                created_at=fresh_cutoff,
            )

            def fake_board(comp, day):
                if comp == 'eng.1' and day == '20261212':
                    return _make_board_events(
                        'eng.1',
                        [('6001', '2026-12-12T18:00:00Z'), ('6002', '2026-12-12T20:00:00Z')],
                    )
                return _empty_board(comp)

            collector = MagicMock()
            report = run_batch(
                runs_dir,
                competitions=['eng.1'],
                min_hours=16,
                max_hours=22,
                now=sat_morning_utc,
                board_fetcher=fake_board,
                collector=collector,
                environ={'WCPP_ODDS_API_KEY': 'SYNTHETIC_TEST_KEY'},
            )
            self.assertEqual(report['status'], 'COMPLETED')
            self.assertEqual(report['odds_api_calls'], 0)
            self.assertEqual(len(report['skipped_already_validated']), 1)
            skipped = report['skipped_already_validated'][0]
            self.assertEqual(skipped['covering_dirs'], ['20261212-eng.1-early-2215Z'])
            self.assertEqual(skipped['covered_match_ids'], ['espn:6001', 'espn:6002'])
            collector.assert_not_called()

    def test_odds_api_401_403_429_stops_remaining_competitions_in_batch(self):
        in_window = (self.now + timedelta(hours=18)).isoformat().replace('+00:00', 'Z')

        def fake_board(comp, day):
            if day == '20261209' and comp in ('eng.1', 'esp.1'):
                return _make_board(comp, in_window, event_id='7001' if comp == 'eng.1' else '7002')
            return _empty_board(comp)

        stop_cases = [
            ('returned_429', 429, False),
            ('returned_401', 401, False),
            ('returned_403', 403, False),
            ('raised_http_429', 429, True),
            ('raised_http_401', 401, True),
            ('raised_http_403', 403, True),
        ]
        for label, code, should_raise in stop_cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as tmp:
                runs_dir = Path(tmp) / 'market' / 'runs'
                called = []

                def fake_collect(out_dir, *, competition, date, **kwargs):
                    called.append((competition, date))
                    if should_raise:
                        raise HTTPError(
                            'https://api.the-odds-api.com/v4/sports/soccer_epl/odds/',
                            code, 'Limit', {}, None,
                        )
                    return {
                        'status': 'COLLECTION_FAILED',
                        'market_model_ready': False,
                        'verified_quote_count': 0,
                        'failure': {'category': 'RATE_LIMIT', 'http_status': code, 'retryable': False},
                    }

                report = run_batch(
                    runs_dir,
                    competitions=['eng.1', 'esp.1'],
                    min_hours=16,
                    max_hours=22,
                    now=self.now,
                    board_fetcher=fake_board,
                    collector=fake_collect,
                    environ={'WCPP_ODDS_API_KEY': 'SYNTHETIC_TEST_KEY'},
                )
                self.assertEqual(report['status'], 'STOPPED_UPSTREAM_LIMIT')
                self.assertEqual(report['stopped_reason'], f'ODDS_API_HTTP_{code}')
                self.assertEqual(report['odds_api_calls'], 1)
                self.assertEqual(called, [('eng.1', '20261209')])
                self.assertEqual(len(report['skipped_after_service_stop']), 1)
                self.assertEqual(report['skipped_after_service_stop'][0]['competition'], 'esp.1')

        # Non-stop transient error (e.g. HTTP 500) must NOT trip the 401/403/429 circuit breaker
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = Path(tmp) / 'market' / 'runs'
            called = []

            def fake_collect_500(out_dir, *, competition, date, **kwargs):
                called.append(competition)
                if competition == 'eng.1':
                    return {
                        'status': 'COLLECTION_FAILED',
                        'market_model_ready': False,
                        'verified_quote_count': 0,
                        'failure': {'category': 'HTTP_SERVER', 'http_status': 500, 'retryable': True},
                    }
                return _write_validated_channel(
                    out_dir,
                    [{
                        'created_at': self.now.isoformat(),
                        'target': {'match_id': 'espn:7002', 'cutoff_at': self.now.isoformat()},
                        'observations': [_h2h_obs()],
                    }],
                    created_at=self.now.isoformat(),
                )

            report = run_batch(
                runs_dir,
                competitions=['eng.1', 'esp.1'],
                min_hours=16,
                max_hours=22,
                now=self.now,
                board_fetcher=fake_board,
                collector=fake_collect_500,
                environ={'WCPP_ODDS_API_KEY': 'SYNTHETIC_TEST_KEY'},
            )
            self.assertEqual(report['status'], 'COMPLETED')
            self.assertIsNone(report['stopped_reason'])
            self.assertEqual(report['odds_api_calls'], 2)
            self.assertEqual(called, ['eng.1', 'esp.1'])
            self.assertEqual(report['skipped_after_service_stop'], [])

    def test_espn_prescan_401_403_429_stops_remaining_prescan_and_skips_odds_api(self):
        in_window = (self.now + timedelta(hours=18)).isoformat().replace('+00:00', 'Z')
        for code in (401, 403, 429):
            with self.subTest(http_status=code), tempfile.TemporaryDirectory() as tmp:
                runs_dir = Path(tmp) / 'market' / 'runs'
                prescan_calls = []

                def fake_board(comp, day):
                    prescan_calls.append((comp, day))
                    if comp == 'eng.1' and day == '20261209':
                        return _make_board('eng.1', in_window, event_id='8001')
                    if comp == 'eng.1' and day == '20261210':
                        raise HTTPError(
                            'https://site.api.espn.com/apis/site/v2/sports/soccer/eng.1/scoreboard',
                            code, 'Limit', {}, None,
                        )
                    return _empty_board(comp)

                collector = MagicMock()
                report = run_batch(
                    runs_dir,
                    competitions=['eng.1', 'esp.1', 'ger.1'],
                    min_hours=16,
                    max_hours=22,
                    now=self.now,
                    board_fetcher=fake_board,
                    collector=collector,
                    environ={'WCPP_ODDS_API_KEY': 'SYNTHETIC_TEST_KEY'},
                )
                self.assertEqual(report['status'], 'STOPPED_UPSTREAM_LIMIT')
                self.assertEqual(report['stopped_reason'], f'ESPN_HTTP_{code}')
                self.assertEqual(prescan_calls, [('eng.1', '20261209'), ('eng.1', '20261210')])
                self.assertEqual(report['espn_requests'], 2)
                self.assertEqual(report['odds_api_calls'], 0)
                collector.assert_not_called()

        # Non-stop ESPN HTTP 500 must NOT abort subsequent prescan or Odds API collection
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = Path(tmp) / 'market' / 'runs'

            def fake_board_500(comp, day):
                if comp == 'eng.1' and day == '20261209':
                    raise HTTPError(
                        'https://site.api.espn.com/apis/site/v2/sports/soccer/eng.1/scoreboard',
                        500, 'Server Error', {}, None,
                    )
                if comp == 'esp.1' and day == '20261209':
                    return _make_board('esp.1', in_window, event_id='8002')
                return _empty_board(comp)

            called_comps = []

            def fake_collect(out_dir, *, competition, **kwargs):
                called_comps.append(competition)
                return _write_validated_channel(
                    out_dir,
                    [{
                        'created_at': self.now.isoformat(),
                        'target': {'match_id': 'espn:8002', 'cutoff_at': self.now.isoformat()},
                        'observations': [_h2h_obs()],
                    }],
                    created_at=self.now.isoformat(),
                )

            report = run_batch(
                runs_dir,
                competitions=['eng.1', 'esp.1'],
                min_hours=16,
                max_hours=22,
                now=self.now,
                board_fetcher=fake_board_500,
                collector=fake_collect,
                environ={'WCPP_ODDS_API_KEY': 'SYNTHETIC_TEST_KEY'},
            )
            self.assertEqual(report['status'], 'COMPLETED')
            self.assertIsNone(report['stopped_reason'])
            self.assertEqual(report['odds_api_calls'], 1)
            self.assertEqual(called_comps, ['esp.1'])

    def test_totals_only_or_invalid_1x2_early_channel_does_not_skip_collection(self):
        sat_morning_utc = datetime(2026, 12, 12, 0, 30, 0, tzinfo=timezone.utc)
        fresh_cutoff = '2026-12-11T22:15:00+00:00'
        cases = [
            (
                'totals_only_observations',
                [{
                    'field': 'market_quote',
                    'value': {
                        'bookmaker': 'pinnacle',
                        'market': 'totals',
                        'line': 2.5,
                        'odds': {'over': 1.92, 'under': 1.96},
                    },
                }],
            ),
            (
                'incomplete_1x2_missing_draw',
                [{
                    'field': 'market_quote',
                    'value': {'market': '1x2', 'decimal_odds': {'home': 2.1, 'away': 3.5}},
                }],
            ),
            (
                'non_positive_edge_1x2_price_eq_1',
                [{
                    'field': 'market_quote',
                    'value': {'market': 'h2h', 'odds': {'home': 1.0, 'draw': 3.4, 'away': 3.5}},
                }],
            ),
        ]
        for label, obs in cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as tmp:
                runs_dir = Path(tmp) / 'market' / 'runs'
                _write_validated_channel(
                    runs_dir / '20261212-eng.1-early-2215Z',
                    [{
                        'created_at': fresh_cutoff,
                        'target': {'match_id': 'espn:9101', 'cutoff_at': fresh_cutoff},
                        'observations': obs,
                    }],
                    created_at=fresh_cutoff,
                )

                def fake_board(comp, day):
                    if comp == 'eng.1' and day == '20261212':
                        return _make_board('eng.1', '2026-12-12T18:00:00Z', event_id='9101')
                    return _empty_board(comp)

                called_dirs = []

                def fake_collect(out_dir, **kwargs):
                    called_dirs.append(Path(out_dir).name)
                    return _write_validated_channel(
                        out_dir,
                        [{
                            'created_at': sat_morning_utc.isoformat(),
                            'target': {'match_id': 'espn:9101', 'cutoff_at': sat_morning_utc.isoformat()},
                            'observations': [_h2h_obs()],
                        }],
                        created_at=sat_morning_utc.isoformat(),
                    )

                report = run_batch(
                    runs_dir,
                    competitions=['eng.1'],
                    min_hours=16,
                    max_hours=22,
                    now=sat_morning_utc,
                    board_fetcher=fake_board,
                    collector=fake_collect,
                    environ={'WCPP_ODDS_API_KEY': 'SYNTHETIC_TEST_KEY'},
                )
                self.assertEqual(report['status'], 'COMPLETED')
                self.assertEqual(report['odds_api_calls'], 1)
                self.assertEqual(report['skipped_already_validated'], [])
                self.assertEqual(called_dirs, ['20261212-eng.1-early-0030Z'])

    def test_default_competitions_includes_aus1_and_matches_scopes(self):
        if __package__:
            from .collect_early_market import DEFAULT_COMPETITIONS
            from .market_snapshot import SCOPES
        else:
            from collect_early_market import DEFAULT_COMPETITIONS
            from market_snapshot import SCOPES
        self.assertIn('aus.1', DEFAULT_COMPETITIONS)
        self.assertEqual(set(DEFAULT_COMPETITIONS), set(SCOPES))


if __name__ == '__main__':
    unittest.main()
