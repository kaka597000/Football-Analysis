"""Prospective issuance regressions with synthetic fixtures and local evidence."""

from datetime import datetime, timedelta, timezone
import gzip
import json
from pathlib import Path
from shutil import copy2, copytree
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from scripts import issue_kpi_local_market as issuer
from scripts.kpi_local_market_experiment import code_id
from research_program import club_market_capture, kpi_local_market_shape, kpi_validation


class IssueKPILocalMarketTests(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.raw = self.root / 'raw'
        self.raw.mkdir()
        self.out, self.freeze = self.root / 'output', self.root / 'ledger'
        self.now = datetime.now(timezone.utc)
        self.kickoff = self.now + timedelta(days=1)
        self.start, self.end = self.now - timedelta(days=1), self.kickoff + timedelta(days=1)
        self.protocol = self.root / 'protocol.json'
        self.protocol.write_text(json.dumps({'forward': {'start_utc': self.start.isoformat(),
                                                        'end_exclusive_utc': self.end.isoformat()}}), encoding='utf-8')
        self.locked = {
            'version': kpi_local_market_shape.VERSION,
            'protocol_sha256': issuer.sha(self.protocol), 'code_sha256': code_id(),
            'selection_through': (self.now - timedelta(days=5)).date().isoformat(),
            'weights': dict.fromkeys(('primary', 'backups', 'wdl', 'total'), 0.),
            'memory': {'through': (self.now - timedelta(days=10)).date().isoformat(),
                       'records': [[0., 4., 6., 22], [1., 5., 6., 21]]},
        }
        self.locked['artifact_sha256'] = issuer.digest(self.locked)
        self.artifact = self.root / 'model.json.gz'
        self.artifact.write_bytes(gzip.compress(json.dumps(self.locked).encode()))
        self.universe = self.raw / 'fixture-universe.json'
        self.selection = self.root / 'selection-lock.json'

    def lock_window(self, fixtures):
        universe = {'fixtures': fixtures, 'fixture_count': len(fixtures), 'outcomes_opened': False,
                    'kickoff_start_inclusive_utc': self.start.isoformat(),
                    'kickoff_end_exclusive_utc': self.end.isoformat()}
        self.universe.write_text(json.dumps(universe), encoding='utf-8')
        selection = {k: v for k, v in self.locked.items() if k != 'memory'}
        selection.update({'recorded_at': (self.now - timedelta(hours=1)).isoformat(),
                          'next_window_schedule_sha256': issuer.sha(self.universe),
                          'artifact_file_sha256': issuer.sha(self.artifact),
                          'experiment_runner_sha256': issuer.sha(issuer.experiment.__file__),
                          'scorer_sha256': issuer.sha(issuer.kpi_stage1_scorecard.__file__)})
        self.selection.write_text(json.dumps(selection), encoding='utf-8')

    def raw_receipt(self, filename, url, payload, *, captured=None):
        path = self.raw / filename
        path.write_text(json.dumps(payload), encoding='utf-8')
        return {'file': filename, 'url': url, 'sha256': issuer.sha(path),
                'captured_at': (captured or self.now).isoformat()}

    def scheduled_fixture(self, index, *, event_status='STATUS_SCHEDULED', suffix='', kickoff=None):
        kickoff = kickoff or self.kickoff
        home_id, away_id = str(index * 2 + 100), str(index * 2 + 101)
        sides = [{'homeAway': side, 'team': {'id': entity, 'displayName': name}}
                 for side, entity, name in [('home', home_id, 'Test Home'), ('away', away_id, 'Test Away')]]
        status = {'name': event_status, 'state': 'pre', 'completed': False}
        competition = {'id': str(index), 'date': kickoff.isoformat(), 'competitors': sides,
                       'timeValid': True, 'format': {'regulation': {'periods': 2}},
                       'altGameNote': 'English Premier League', 'status': {'type': status}}
        season = {'year': kickoff.year, 'type': 1}
        event = {'id': str(index), 'date': kickoff.isoformat(), 'season': season,
                 'status': {'type': status}, 'competitions': [competition]}
        board = {'leagues': [{'slug': 'eng.1', 'name': 'English Premier League',
                              'season': {'year': kickoff.year, 'type': {'type': 1}}}], 'events': [event]}
        source = self.raw_receipt(f'espn-{index}{suffix}.json', issuer.ESPN_SCOREBOARD.format(cohort='eng.1'),
                                  board, captured=min(self.now, kickoff - timedelta(minutes=5)))
        return {'match_id': f'espn:{index}', 'cohort': 'eng.1', 'stage': 'regular',
                'home': 'espn:' + home_id, 'away': 'espn:' + away_id, 'kickoff_at': kickoff.isoformat(),
                'cutoff_at': '2000-01-01T05:00:00Z', 'score_basis': 'regulation_90', 'identity_verified': True,
                'market_evidence': {'espn': source}}

    def with_quotes(self, fixture, *, stale=False, wrong_sides=False):
        match_id = fixture['match_id']
        index = match_id.split(':')[1]
        event_id = 'evt_TEST' + index
        quoted_at = self.now - (timedelta(hours=2) if stale else timedelta(minutes=2))
        event = {'id': event_id, 'sport': 'football', 'status': 'scheduled',
                 'league': {'id': 'lg_T9268DXK', 'name': 'ENPL'}, 'scheduled_at': fixture['kickoff_at'],
                 'home_team': {'id': 'tm_home', 'name': 'Test Away' if wrong_sides else 'Test Home'},
                 'away_team': {'id': 'tm_away', 'name': 'Test Home' if wrong_sides else 'Test Away'}}
        common = {'status': 'open', 'period': 'full_time', 'format': 'decimal',
                  'as_of': quoted_at.isoformat(), 'bookmaker': 'crown'}
        body = {'event_id': event_id, 'stale': False, 'odds': [
            dict(common, market_type='1x2', line=None, prices={'home': 2.65, 'draw': 3.3, 'away': 2.65}),
            dict(common, market_type='totals', line=2.25, prices={'over': 1.95, 'under': 1.95}),
        ]}
        events = self.raw_receipt(f'events-{index}.json', issuer.BASE + '/v1/events', {'data': [event]})
        odds = self.raw_receipt(f'odds-{index}.json', f'{issuer.BASE}/v1/events/{event_id}/odds', body,
                                captured=quoted_at + timedelta(minutes=1))
        prices = club_market_capture.fresh_rows(body, odds, match_id, issuer.aware(odds['captured_at']))
        total = club_market_capture.choose_total(prices)
        quote = {key: total[key] for key in ('match_id', 'provider_match_id', 'bookmaker', 'line', 'quoted_at',
                                             'query_time', 'source_url', 'source_sha256')}
        quote.update(market='asian_total', verified=True, over_odds=1.95, under_odds=1.95)
        return dict(fixture, market_snapshots=prices, total_quote=quote,
                    market_evidence=dict(fixture['market_evidence'], event_id=event_id, events=events, odds=odds))

    def issue(self, rows):
        return issuer.issue(rows, artifact=self.artifact, protocol=self.protocol, evidence_root=self.raw,
                            out=self.out, freeze_root=self.freeze)

    def attempts(self):
        return list((self.out / 'attempts').glob('*/*.json'))

    def test_retries_keep_all_planned_matches_and_new_quotes_issue_only_the_first(self):
        fixtures = [dict(self.scheduled_fixture(i), market_gap='NO_FRESH_ASIAN_TOTAL') for i in range(1, 5)]
        self.lock_window(fixtures)
        waiting = self.issue(fixtures)
        self.assertEqual((waiting['planned'], waiting['issued']), (4, 0))
        self.assertEqual(self.issue(fixtures), waiting)
        self.assertEqual(len(self.attempts()), 4)
        plan_path = Path(waiting['register']['path'])
        plan = issuer.read(plan_path)
        self.assertEqual(plan_path.parent.parent, self.freeze)
        self.assertEqual(set(plan['payload']['fixtures']), {fixture['match_id'] for fixture in fixtures})
        self.assertEqual(len(list(self.freeze.glob('*/000001.json'))), 1)
        self.assertIn('NO_FRESH_ASIAN_TOTAL', waiting['matches']['espn:1']['reasons'])

        fixtures[0] = self.with_quotes(fixtures[0])
        before_run = datetime.now(timezone.utc)
        issued = self.issue(fixtures)
        self.assertEqual((issued['planned'], issued['issued']), (4, 1))
        self.assertEqual(issued['register'], waiting['register'])
        self.assertEqual(len(self.attempts()), 5)
        status = issued['matches']['espn:1']
        evidence_path = self.out / status['attempt']['file']
        evidence = issuer.read(evidence_path)
        record = kpi_validation._first(issuer.read(status['receipt']['path']), kpi_validation.FORECAST)
        cutoff, generated_at, recorded_at = (issuer.aware(t) for t in (
            evidence['fixture']['cutoff_at'], evidence['generated_at'], record['recorded_at']))
        self.assertLessEqual(before_run, cutoff)
        self.assertLessEqual(cutoff, generated_at)
        self.assertLessEqual(generated_at, recorded_at)
        self.assertLess(recorded_at, self.kickoff)
        self.assertEqual(set(evidence['predictions']), {'candidate', 'B0', 'sharp'})
        self.assertIsNotNone(evidence['predictions']['sharp']['primary'])
        self.assertIsNotNone(evidence['predictions']['B0']['historical_wdl'])
        self.assertIsNone(record['payload']['market_baseline']['wdl'])
        for role in ('candidate', 'market_baseline'):
            self.assertEqual(record['payload'][role]['forecast_evidence_sha256'], issuer.sha(evidence_path))
            self.assertEqual(record['payload'][role]['total_line'], 2.25)
        self.assertEqual(evidence['artifact_file_sha256'], issuer.sha(self.artifact))
        self.assertEqual(evidence['locked_code_sha256'], code_id())
        self.assertEqual(self.issue(fixtures), issued)
        self.assertEqual(len(list(self.freeze.glob('*/0000*.json'))), 2)
        evidence['predictions']['sharp']['primary'] = '99-99'
        evidence_path.write_text(json.dumps(evidence), encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'checksum differs'):
            self.issue(fixtures)

    def test_actual_cutoff_rejects_stale_prices_and_proof_rejects_wrong_provider_sides(self):
        stale = self.with_quotes(self.scheduled_fixture(8), stale=True)
        stale['cutoff_at'] = stale['market_evidence']['odds']['captured_at']
        swapped = self.with_quotes(self.scheduled_fixture(9), wrong_sides=True)
        self.lock_window([stale, swapped])
        result = self.issue([stale, swapped])
        self.assertEqual((result['planned'], result['issued']), (2, 0))
        self.assertIn('QUOTE_TOO_OLD_FOR_LOCKED_3600_SECOND_WINDOW', result['matches']['espn:8']['reasons'])
        self.assertEqual(result['matches']['espn:9']['reasons'], ['INFERSPORTS_EVIDENCE_OR_IDENTITY_UNVERIFIED'])

    def test_existing_plan_retains_closed_and_non_scheduled_fixtures(self):
        fixture = self.scheduled_fixture(15)
        self.lock_window([fixture])
        plan = self.issue([fixture])['register']
        contradictory = self.with_quotes(self.scheduled_fixture(15, event_status='STATUS_FULL_TIME', suffix='-final'))
        result = self.issue([contradictory])
        self.assertEqual(result['matches']['espn:15']['status'], 'WAITING_FOR_SCHEDULE')
        with patch.object(issuer, '_now', return_value=self.kickoff + timedelta(seconds=1)):
            closed = self.issue([contradictory])
        self.assertEqual((closed['planned'], closed['issued'], closed['register']), (1, 0, plan))
        self.assertEqual(closed['matches']['espn:15']['status'], 'WINDOW_CLOSED')
        self.assertEqual(len(list(self.freeze.glob('*/000001.json'))), 1)

    def test_plan_cannot_start_late_or_change_population(self):
        late = self.scheduled_fixture(20, kickoff=self.now - timedelta(minutes=5))
        self.lock_window([late])
        with self.assertRaisesRegex(ValueError, 'only future fixtures'):
            self.issue([late])
        fixtures = [self.scheduled_fixture(21), self.scheduled_fixture(22)]
        self.lock_window(fixtures)
        self.issue(fixtures)
        with self.assertRaisesRegex(ValueError, 'differ from the complete locked window'):
            self.issue(fixtures[:1])
        with self.assertRaisesRegex(ValueError, 'unlabeled'):
            self.issue([dict(fixtures[0], home_goals=0), fixtures[1]])

    def test_first_registration_requires_checksum_complete_identities_and_protocol_dates(self):
        first, second = (self.scheduled_fixture(i) for i in (31, 32))
        self.lock_window([first, second])
        with self.assertRaisesRegex(ValueError, 'complete locked window'):
            self.issue([first])
        with self.assertRaisesRegex(ValueError, 'complete locked window'):
            self.issue([first, dict(second, away='espn:305')])
        self.universe.write_bytes(self.universe.read_bytes() + b'\n')
        with self.assertRaisesRegex(ValueError, 'window checksum'):
            self.issue([first, second])
        self.assertFalse(self.out.exists())

        outside = self.scheduled_fixture(33, kickoff=self.end)
        self.lock_window([first, outside])
        with self.assertRaisesRegex(ValueError, 'predeclared protocol window'):
            self.issue([first, outside])
        self.assertFalse(self.out.exists())

    def test_plan_evidence_and_first_receipts_survive_directory_copy(self):
        fixtures = [self.with_quotes(self.scheduled_fixture(40)), self.scheduled_fixture(41)]
        self.lock_window(fixtures)
        original = self.issue(fixtures)
        self.assertEqual(original['issued'], 1)
        relocated = self.root / 'relocated checkout'
        relocated.mkdir()
        for path in (self.raw, self.out, self.freeze):
            copytree(path, relocated / path.name)
        for path in (self.protocol, self.artifact, self.selection):
            copy2(path, relocated / path.name)

        copied_out = relocated / self.out.name
        copied = issuer.issue(fixtures, artifact=relocated / self.artifact.name, protocol=relocated / self.protocol.name,
                              evidence_root=relocated / self.raw.name, out=copied_out,
                              freeze_root=relocated / self.freeze.name,
                              universe=relocated / self.raw.name / self.universe.name,
                              selection_lock=relocated / self.selection.name)
        self.assertEqual(copied['issued'], 1)
        self.assertEqual(copied['register']['sha256'], original['register']['sha256'])
        self.assertNotEqual(copied['register']['path'], original['register']['path'])
        original_issue = original['matches']['espn:40']
        copied_issue = copied['matches']['espn:40']
        self.assertEqual(copied_issue['receipt']['sha256'], original_issue['receipt']['sha256'])
        self.assertNotEqual(copied_issue['receipt']['path'], original_issue['receipt']['path'])
        self.assertEqual(copied_issue['attempt'], original_issue['attempt'])
        self.assertEqual(copied['matches']['espn:41'], original['matches']['espn:41'])
        self.assertEqual(len(list((copied_out / 'attempts').glob('*/*.json'))), 2)
        for path in (copied_out / 'plan.json', copied_out / copied_issue['attempt']['file']):
            self.assertNotIn(str(self.root), path.read_text(encoding='utf-8'))
