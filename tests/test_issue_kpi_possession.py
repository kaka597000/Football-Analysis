"""Test the new shadow track in an isolated temporary ledger."""

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from scripts import issue_kpi_possession as issue


TEAMS = {'home': {'displayName': 'Example Home'}, 'away': {'displayName': 'Example Away'}}


def fixture(now, *, match_id='espn:100', cohort='eng.1'):
    return {'match_id': match_id, 'cohort': cohort, 'competition': cohort, 'stage': 'regular',
            'score_basis': 'regulation_90', 'identity_verified': True, 'home': 'espn:11', 'away': 'espn:12',
            'game_date': (now + timedelta(days=1)).date().isoformat(),
            'kickoff_at': (now + timedelta(days=1)).isoformat(),
            'market_evidence': {'espn': {'captured_at': (now - timedelta(minutes=10)).isoformat()}}}


def forecast(row, controls):
    picks = {'primary': '1-0', 'top3': ['1-0', '1-1', '0-0'], 'wdl': 'home',
             'line': row['line'], 'total_direction': 'under' if row['line'] is not None else None}
    return {'sum': picks, 'pos': picks.copy(), **controls, 'route': 'goals_only'}


def write_json(path, value):
    path.write_text(json.dumps(value), encoding='utf-8')
    return path


class IssuePossessionTests(unittest.TestCase):
    def test_lock_requires_the_full_unique_window(self):
        now = datetime.now(timezone.utc)
        rows = [fixture(now), fixture(now, match_id='espn:101', cohort='ita.1')]
        content = {'fixtures': rows, 'fixture_count': 2, 'league_counts': {'eng.1': 1, 'ita.1': 1, 'fra.1': 0},
                   'kickoff_start_inclusive_utc': (now + timedelta(hours=20)).isoformat(),
                   'kickoff_end_exclusive_utc': (now + timedelta(hours=40)).isoformat(), 'outcomes_opened': False}
        with TemporaryDirectory() as directory:
            root = Path(directory)
            universe = write_json(root / 'universe.json', content)
            artifact = write_json(root / 'artifact.json', {})
            protocol = write_json(root / 'protocol.json', {})
            lock = write_json(root / 'lock.json', {'artifact_file_sha256': issue.sha(artifact),
                              'protocol_sha256': issue.sha(protocol), 'universe_sha256': issue.sha(universe),
                              'recorded_at': now.isoformat(), 'selection_through': '2025-05-25'})
            _, plan = issue._window(rows[::-1], universe, lock, artifact, protocol)
            self.assertEqual(plan['fixture_count'], 2)
            with self.assertRaisesRegex(ValueError, 'complete locked'):
                issue._window(rows[:1], universe, lock, artifact, protocol)
            write_json(artifact, {'changed': True})
            with self.assertRaisesRegex(ValueError, 'selection lock differs'):
                issue._window(rows, universe, lock, artifact, protocol)

    def test_missing_quotes_still_freeze_team_forecast_and_recover_first(self):
        row = fixture(datetime.now(timezone.utc))
        market = {'status': 'ABSTAIN', 'reasons': ['NO_REAL_TOTAL_QUOTE']}
        with TemporaryDirectory() as directory:
            out = Path(directory)
            with patch.object(issue, '_espn_schedule', return_value=TEAMS), \
                    patch.object(issue, '_checked_market', return_value=market):
                result = issue._issue_one(row, out=out, evidence_root=out, plan_sha='a' * 64,
                                          history_sha='b' * 64, predict=forecast)
            self.assertEqual(result['status'], 'FROZEN')
            record = issue.analysis_freeze.verify(issue.read(out / result['record_file']))
            self.assertEqual(record['track'], issue.TRACK)
            self.assertIsNone(record['payload']['model_input']['line'])
            self.assertIsNone(record['payload']['predictions']['B0'])
            self.assertIsNone(record['payload']['predictions']['sum']['total_direction'])
            with patch.object(issue, '_espn_schedule', side_effect=AssertionError('unneeded reacquisition')):
                self.assertEqual(issue._issue_one(row, out=out, evidence_root=out, plan_sha='a' * 64,
                                 history_sha='b' * 64, predict=forecast), result)

    def test_expired_quote_cannot_survive_real_issuance_cutoff(self):
        earliest = datetime.now(timezone.utc) - timedelta(seconds=8)
        row = fixture(earliest)
        selected = {'status': 'AVAILABLE', 'line': 2.75, 'model_row': {},
                    'book_provenance': {'book': {'1x2': {'quoted_at': (
                        earliest - timedelta(hours=1) + timedelta(seconds=1)).isoformat()}}}}
        controls = {'B0': {'primary': '1-0', 'wdl': 'home', 'issued_wdl': 'home'}, 'sharp': None}
        clocks = [earliest, earliest + timedelta(seconds=2), earliest + timedelta(seconds=3)]
        with TemporaryDirectory() as directory:
            out = Path(directory)
            with patch.object(issue, '_espn_schedule', return_value=TEAMS), \
                    patch.object(issue, '_checked_market', return_value=selected), \
                    patch.object(issue, '_now', side_effect=clocks), \
                    patch.object(issue.kpi_sharp_replay, 'baseline_forecasts', return_value=controls):
                result = issue._issue_one(row, out=out, evidence_root=out, plan_sha='a' * 64,
                                          history_sha='b' * 64, predict=forecast)
            record = issue.read(out / result['record_file'])
            self.assertEqual(record['payload']['market']['reasons'], ['COHERENT_QUOTES_EXPIRED_DURING_FORECAST'])
            self.assertIsNone(record['payload']['model_input']['line'])

    def test_wrong_or_missing_line_rejects_a_manufactured_total(self):
        row = fixture(datetime.now(timezone.utc))
        with self.assertRaisesRegex(ValueError, 'unverified total line'):
            issue._predict(row, TEAMS, {'status': 'ABSTAIN'},
                           lambda *_: {'sum': {'line': 2.5, 'total_direction': 'under'}})

    def test_target_fixture_cannot_reenter_completed_history(self):
        now = datetime.now(timezone.utc)
        kickoff = now - timedelta(days=2)
        item = {'match_id': 'espn:200', 'kickoff_at': kickoff.isoformat(), 'game_date': kickoff.date().isoformat(),
                'observed_at': (now - timedelta(days=1)).isoformat(), 'score_basis': 'regulation_90', 'stage': 'regular',
                'provider_status': 'STATUS_FULL_TIME', 'status': 'completed', 'home_goals': 1, 'away_goals': 0}
        with TemporaryDirectory() as directory:
            source = write_json(Path(directory) / 'history.jsonl', item)
            self.assertEqual(issue._history_rows(source, {'espn:201'}, now), [item])
            with self.assertRaisesRegex(ValueError, 'outside the target'):
                issue._history_rows(source, {item['match_id']}, now)
            for change in ({'provider_status': 'STATUS_HALFTIME'}, {'away_goals': None}, {'home_goals': True},
                           {'observed_at': (kickoff + timedelta(minutes=45)).isoformat()},
                           {'observed_at': (now + timedelta(seconds=1)).isoformat()}):
                with self.subTest(change=change):
                    write_json(source, dict(item, **change))
                    with self.assertRaisesRegex(ValueError, 'regulation history or observation time'):
                        issue._history_rows(source, set(), now)


if __name__ == '__main__':
    unittest.main()
