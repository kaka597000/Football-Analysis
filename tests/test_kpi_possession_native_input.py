"""Portable lock, byte identity, timing and window tests for the prospective event reader."""
from datetime import datetime, timedelta, timezone
from hashlib import sha1, sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from scripts import issue_kpi_possession as issue
from scripts import kpi_possession_statsbomb as sb
from test_kpi_possession_statsbomb import shot, stream
from test_issue_kpi_possession import TEAMS, fixture, forecast


class NativeIssueInputTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        entries = []

        def put(path, payload):
            raw = sb.compact(payload)
            dst = self.root / path
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(raw)
            blob = sha1(f'blob {len(raw)}\0'.encode() + raw).hexdigest()
            entries.append((path, '100644', 'blob', blob, len(raw)))

        catalog = {'competition_id': 2, 'season_id': 10, 'season_name': '2026/2027',
                   'competition_gender': 'male', 'competition_name': 'Premier League', 'country_name': 'England'}
        put('data/competitions.json', [catalog])
        self.history = []
        matches = []
        for n in range(1, 8):
            day = f'2026-08-{n:02d}'
            row = {'match_id': f'espn:{n}', 'cohort': 'eng.1', 'season': '2627', 'game_date': day,
                   'home': 'Home', 'away': f'Visitors{n}', 'home_goals': 0, 'away_goals': 0}
            self.history.append(row)
            matches.append({'match_id': n, 'match_date': day, 'match_status': 'available',
                            'competition_stage': {'name': 'Regular Season'}, 'competition': catalog,
                            'season': catalog, 'home_score': 0, 'away_score': 0,
                            'home_team': {'home_team_id': 1, 'home_team_name': row['home']},
                            'away_team': {'away_team_id': 2, 'away_team_name': row['away']}})
            put(f'data/events/{n}.json', stream([shot(1, 1, .4), shot(1, 1, .5)]))
        put('data/matches/2/10.json', matches)
        keys = ['path', 'mode', 'type', 'sha', 'size']
        (self.root/'git-tree.json').write_text(json.dumps({
            'truncated': False, 'tree': [dict(zip(keys, e)) for e in entries]}))
        self.lock = {'statsbomb_open_data': {'commit': 'a' * 40, 'tree_fingerprint_sha256':
                                             sha256(sb.compact(sorted(entries))).hexdigest()}}
        self.target = {'match_id': 'espn:99', 'cohort': 'eng.1', 'season': '2627', 'game_date': '2026-08-08',
                       'home': 'Home', 'away': 'Opponent'}
        self.model = {'means': {'eng.1': {'home': 1.4, 'away': 1.1, 'through': '2025-12-01'}}, 'selected_k': 6}

    def run_forecast(self, path):
        prep = issue._native_predictor(self.history, self.model, path, self.lock)
        predict, audit = prep(self.target)
        return predict(self.target, {}), audit

    def test_verified_raw_streams_activate_only_prior_six(self):
        start = datetime.now(timezone.utc)
        p, audit = self.run_forecast(self.root)
        self.assertLessEqual(start, datetime.fromisoformat(audit['observed_at']))
        self.assertLessEqual(datetime.fromisoformat(audit['observed_at']), datetime.now(timezone.utc))
        self.assertEqual(p['active_sides'], 1)
        self.assertNotIn('espn:1', audit['verified'])
        self.assertEqual(len(audit['verified']), 6)
        self.assertNotEqual(p['lambda_delta']['home'], 0)
        self.assertEqual(audit['verified']['espn:2']['source_sha256'],
                         sha256((self.root/'data/events/2.json').read_bytes()).hexdigest())

    def test_hash_mismatch_and_uncached_inputs_fall_back_without_substituting_older_match(self):
        file = self.root/'data/events/2.json'
        file.write_text('{"home_sum_npxg": 123}')
        for expected in ('NATIVE_EVENTS_UNVERIFIED', 'NATIVE_EVENTS_NOT_CACHED'):
            p, audit = self.run_forecast(self.root)
            self.assertEqual(p['active_sides'], 0)
            self.assertEqual(audit['reason_by_match']['espn:2'], expected)
            self.assertNotIn('espn:1', audit['verified'])
            file.unlink(missing_ok=True)
        p, audit = self.run_forecast(None)
        self.assertEqual(p['active_sides'], 0)
        self.assertEqual(audit['reason'], 'NATIVE_ARCHIVE_NOT_SUPPLIED')

    def test_actual_issuer_binds_observation_and_preserves_existing_freeze(self):
        row = fixture(datetime.now(timezone.utc))
        out = self.root / 'out'
        observed = datetime.now(timezone.utc).isoformat()
        arguments = dict(out=out, evidence_root=self.root, plan_sha='a' * 64, history_sha='b' * 64)
        with patch.object(issue, '_espn_schedule', return_value=TEAMS), patch.object(
                issue, '_checked_market', return_value={'status': 'ABSTAIN', 'reasons': ['NO_QUOTE']}):
            future = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
            with self.assertRaisesRegex(ValueError, 'exceeds issue cutoff'):
                issue._issue_one(row, **arguments, prepare=lambda r: (forecast, {'observed_at': future}))
            result = issue._issue_one(row, **arguments, prepare=lambda r: (forecast, {'observed_at': observed}))
            record = issue.analysis_freeze.verify(issue.read(out / result['record_file']))
            self.assertEqual(record['payload']['native_input']['observed_at'], observed)
            self.assertLessEqual(datetime.fromisoformat(observed), datetime.fromisoformat(record['fixture']['cutoff_at']))
            self.assertEqual(issue._issue_one(row, **arguments, prepare=lambda r: self.fail('already frozen')), result)

    def test_unpinned_tree_rejected(self):
        self.lock['statsbomb_open_data']['tree_fingerprint_sha256'] = 'b' * 64
        with self.assertRaisesRegex(ValueError, 'tree differs'):
            self.run_forecast(self.root)
