"""Offline unit tests for the zero-waste early-market batch collector."""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock

if __package__:
    from .collect_early_market import run_batch
else:
    from collect_early_market import run_batch


def _make_board(competition, kickoff_iso, *, event_id='9001'):
    if competition in ('uefa.champions', 'uefa.europa', 'uefa.europa.conf'):
        league_season = {'year': 2026, 'type': {'id': '1', 'type': 14534, 'name': 'League Phase'}}
        event_season = {'year': 2026, 'type': 14534, 'slug': 'league-phase'}
    else:
        league_season = {'year': 2026, 'type': {'id': '1', 'type': 1, 'name': 'Regular Season'}}
        event_season = {'year': 2026, 'type': 1, 'slug': 'regular-season'}
    return {
        'leagues': [{'slug': competition, 'season': league_season}],
        'events': [{
            'id': event_id,
            'date': kickoff_iso,
            'season': event_season,
            'status': {'type': {'state': 'pre', 'completed': False}},
            'competitions': [{
                'competitors': [
                    {'homeAway': 'home', 'team': {'id': '10', 'displayName': 'Home FC'}},
                    {'homeAway': 'away', 'team': {'id': '20', 'displayName': 'Away FC'}},
                ],
            }],
        }],
    }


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
                Path(out_dir).mkdir(parents=True, exist_ok=False)
                channel = {'status': 'VALIDATED', 'market_model_ready': True, 'verified_quote_count': 42, 'covered_fixture_count': 1}
                (Path(out_dir) / 'market-channel.json').write_text(json.dumps(channel), encoding='utf-8')
                return channel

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


if __name__ == '__main__':
    unittest.main()
