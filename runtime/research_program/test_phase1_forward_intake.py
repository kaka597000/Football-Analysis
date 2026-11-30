"""Offline pre-match capture, clock, identity and persistence contracts."""
import copy
import hashlib
import json
from datetime import datetime, timedelta
from pathlib import Path
import tempfile
import unittest

from scripts import phase1_forward_intake as intake


class ForwardIntakeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.store = self.root / 'frozen'
        self.ko = datetime(2030, 2, 10, 22, tzinfo=intake.BJT)
        self.prior_time = self.ko - timedelta(days=8)
        self.prior = {'match_id': 'prior', 'home_id': 'H', 'away_id': 'C',
                      'game_date': self.prior_time.date().isoformat(), 'kickoff_at': intake.clock(self.prior_time),
                      'provider_home_id': '10', 'provider_away_id': '30', 'provider_match_id': '190',
                      'provider_league_id': '47'}
        (self.root / 'model').write_bytes(b'fixed toy release')
        self.model_sha = hashlib.sha256((self.root / 'model').read_bytes()).hexdigest()
        version = {'version': 'v1', 'sha256': self.model_sha, 'artifact_file': 'model',
                   'source_hosts': ['models.example.org'], 'repository_url': 'https://example.org/releases/1',
                   'revision': 'ab' * 20, 'license': 'MIT', 'trained_through': '2029-12-31'}
        self.plan = {'schema': intake.SCHEMA, 'match_id': 'fixture', 'home_id': 'H', 'away_id': 'A',
                     'game_date': self.ko.date().isoformat(), 'kickoff_at': intake.clock(self.ko), 'history': [self.prior],
                     'market_identity': {'event_id': 'e', 'sport_key': 'soccer_epl', 'home_name': 'Home', 'away_name': 'Away'},
                     'official_hosts': {'H': ['h.example.org'], 'A': ['a.example.org']},
                     'models': {'open_xg': version, 'ratings': dict(version, scale='rating-10')}}
        self.sequence = 0

    def capture(self, kind, raw, captured, host, **extra):
        self.sequence += 1
        path = self.root / f'raw-{self.sequence}.json'
        content = json.dumps(raw, ensure_ascii=False).encode()
        path.write_bytes(content)
        return {'kind': kind, 'url': 'https://' + host + '/sports',
                'file': path.name, 'sha256': hashlib.sha256(content).hexdigest(), 'captured_at': intake.clock(captured),
                **extra}

    def save(self, meta, now):
        return intake.ingest(self.plan, meta, self.root, self.store, now=now)

    def markets(self, when, over, line=2.5):
        return {'id': 'e', 'sport_key': 'soccer_epl', 'home_team': 'Home', 'away_team': 'Away',
                'commence_time': intake.clock(self.ko), 'bookmakers': [{'key': 'Pinnacle', 'markets': [
                    {'key': 'totals', 'last_update': intake.clock(when),
                     'outcomes': [{'name': 'Over', 'price': over, 'point': line},
                                  {'name': 'Under', 'price': 1.95, 'point': line}]}]}]}

    def fotmob(self):
        return {'general': {'matchId': 190, 'leagueId': 47, 'gender': 'male',
                            'matchTimeUTCDate': intake.clock(self.prior_time)},
                'header': {'teams': [{'id': 10}, {'id': 30}], 'status': {'finished': True, 'reason': {'short': 'FT'}}},
                'content': {'shotmap': {'shots': [
                    {'id': 15, 'teamId': 10, 'period': 'FirstHalf', 'min': 24, 'expectedGoals': .32, 'situation': 'RegularPlay'},
                    {'id': 21, 'teamId': 30, 'period': 'SecondHalf', 'min': 74,
                     'expectedGoals': .77, 'situation': 'Penalty'}]}}}

    def test_fotmob_official_xis_ratings_and_three_distinct_quote_waves(self):
        evidence = None
        for hrs, over in ((24, 1.88), (6, 1.95), (1, 1.83)):
            stamp = self.ko - timedelta(hours=hrs, minutes=5)
            meta = self.capture('market', self.markets(stamp, over), stamp, 'api.the-odds-api.com')
            self.save(meta, stamp)
        before = self.ko - timedelta(hours=1, minutes=4)
        raw = self.fotmob()
        shot = self.capture('fotmob', raw, before, 'www.fotmob.com', prior_match_id='prior')
        self.assertEqual(self.save(shot, before), self.save(shot, before + timedelta(seconds=5)))
        rating_rows = {}
        for team, value in (('H', 6.5), ('A', 5.)):
            players = [team + str(i) for i in range(11)]
            xi = {'match_id': 'fixture', 'team_id': team, 'published_at': intake.clock(before),
                  'confirmed': True, 'starters': players}
            self.save(self.capture('official_xi', xi, before, team.lower() + '.example.org', team_id=team), before)
            rating_rows[team] = dict.fromkeys(players, value)
        ratings = {'model_version': 'v1', 'model_sha256': self.model_sha, 'inputs_through': '2030-02-08',
                   'built_at': intake.clock(before), 'scale': 'rating-10', 'ratings_by_team': rating_rows}
        self.save(self.capture('ratings', ratings, before, 'models.example.org'), before)
        evidence = intake.freeze(self.plan, 1, self.store, now=self.ko - timedelta(minutes=59))
        out = evidence['payload']
        self.assertFalse(out['prediction_values_modified'])
        self.assertAlmostEqual(1.5, out['xi_strength_home_minus_away'])
        shots, = out['shot_observations']
        self.assertFalse(shots['possession_eligible'])
        self.assertEqual(.0, shots['teams']['C']['npxg'])
        self.assertEqual(.32, shots['teams']['H']['npxg'])
        self.assertIsNone(out['recent_six']['H']['fotmob']['npxg_per_match'])
        track, = out['market_paths']
        self.assertAlmostEqual(-.12, track['waves']['1']['price_change']['over'])
        self.assertEqual('2030-02-10T21:00:00+08:00', out['as_of'])
        self.assertEqual(evidence, intake.freeze(self.plan, 1, self.store, now=self.ko + timedelta(hours=1)))

    def test_past_provider_timestamps_cannot_backdate_late_observations(self):
        stamp = self.ko - timedelta(hours=1, minutes=4)
        late = self.ko - timedelta(minutes=59)
        self.save(self.capture('market', self.markets(stamp, 1.9), stamp, 'api.the-odds-api.com'), late)
        xi = dict(match_id='fixture', team_id='H', confirmed=True, published_at=intake.clock(stamp),
                  starters=['p' + str(i) for i in range(11)])
        self.save(self.capture('official_xi', xi, stamp, 'h.example.org', team_id='H'), late)
        out = intake.freeze(self.plan, 1, self.store, now=late)['payload']
        self.assertEqual([], out['receipts'])
        self.assertIsNone(out['xi_strength_home_minus_away'])
        self.assertIn('NO_CONFIRMED_XI_H', out['missing'])
        self.assertIn('NO_FRESH_SAME_BOOK_MARKET_AT_WAVE', out['missing'])
        with self.assertRaisesRegex(ValueError, 'before kickoff'):
            self.save(self.capture('market', self.markets(stamp, 1.88), stamp, 'api.the-odds-api.com'), self.ko)

    def test_incomplete_conflicting_different_line_or_different_book_never_form_a_pair(self):
        stamp = self.ko - timedelta(hours=1, minutes=10)
        raw = self.markets(stamp, 2.00)
        market = raw['bookmakers'][0]['markets'][0]
        raw['bookmakers'].append({'key': 'Beta', 'markets': [copy.deepcopy(market)]})
        raw['bookmakers'][1]['markets'][0]['outcomes'].pop(0)
        market['outcomes'][1]['point'] = 3.25
        raw['bookmakers'][0]['markets'].append({'key': 'totals', 'outcomes': market['outcomes']})
        self.save(self.capture('market', raw, stamp, 'api.the-odds-api.com'), stamp)
        out = intake.freeze(self.plan, 1, self.store, now=self.ko - timedelta(hours=1))['payload']
        self.assertFalse(out['market_paths'])
        self.assertIn('MISSING_OR_LATE_MARKET_CLOCK', out['missing'])
        self.assertIn('INCOMPLETE_OR_CONFLICTING_SAME_LINE_PAIR', out['missing'])

    def test_source_hash_native_identity_and_prior_day_gates(self):
        at = self.ko - timedelta(hours=4)
        raw = self.fotmob()
        meta = self.capture('fotmob', raw, at, 'www.fotmob.com', prior_match_id='prior')
        with self.assertRaisesRegex(ValueError, 'SHA256'):
            self.save(dict(meta, sha256='0' * 64), at)
        self.prior['game_date'] = self.plan['game_date']
        with self.assertRaisesRegex(ValueError, 'history date'):
            self.save(meta, at)
        self.prior['game_date'] = self.prior_time.date().isoformat()
        raw['content']['shotmap']['shots'][0]['teamId'] = 404
        wrong = self.capture('fotmob', raw, at, 'www.fotmob.com', prior_match_id='prior')
        with self.assertRaisesRegex(ValueError, 'shot identity'):
            self.save(wrong, at)
        self.save(meta, at)
        with self.assertRaisesRegex(ValueError, 'already registered differently'):
            intake.freeze(dict(self.plan, home_id='ZZ'), 1, self.store, now=self.ko - timedelta(minutes=30))
        raw_file = self.store / intake.digest('fixture') / 'raw' / meta['sha256']
        raw_file.write_bytes(b'tampered')
        with self.assertRaisesRegex(ValueError, 'SHA256'):
            intake.freeze(self.plan, 1, self.store, now=self.ko - timedelta(minutes=30))

    def test_open_model_release_and_missing_values_preserved(self):
        at = self.ko - timedelta(hours=3)
        raw = {key: self.prior[key] for key in ('match_id', 'game_date', 'kickoff_at', 'home_id', 'away_id')}
        raw.update(complete=True, status='FT90', model_sha256=self.model_sha, model_version='v1',
                   shots=[{'id': 8, 'team_id': 'H', 'period': 1, 'minute': 32, 'xg': None,
                           'penalty': False, 'sequence': 888}])
        self.save(self.capture('open_xg', raw, at, 'models.example.org', prior_match_id='prior'), at)
        fake = dict(raw, model_sha256='b' * 64)
        with self.assertRaisesRegex(ValueError, 'unregistered model'):
            self.save(self.capture('open_xg', fake, at, 'models.example.org', prior_match_id='prior'), at)
        frozen = intake.freeze(self.plan, 1, self.store, now=self.ko - timedelta(minutes=58))['payload']
        shot, = frozen['shot_observations']
        self.assertIsNone(shot['teams']['H']['xg'])
        self.assertFalse(shot['possession_eligible'])
        self.assertIn('INCOMPLETE_SHOT_XG_OR_PENALTY', frozen['missing'])

    def test_six_match_window_deduplicates_captures_and_never_shortens(self):
        self.plan['history'] = []
        records = []
        stamp = self.ko - timedelta(hours=5)
        for weeks in range(1, 8):
            game = dict(self.prior, match_id='g' + str(weeks))
            when = self.ko - timedelta(weeks=weeks)
            game.update(game_date=when.date().isoformat(), kickoff_at=intake.clock(when))
            self.plan['history'].append(game)
            records.append({'kind': 'fotmob', 'captured_at': intake.clock(stamp), 'facts': {
                'match_id': game['match_id'], 'teams': {'H': {'npxg': float(weeks)}, 'C': {'npxg': 1.}}}})
        records.append(copy.deepcopy(records[0]))
        full = intake.recent_xg(self.plan, records)['H']['fotmob']
        self.assertEqual(3.5, full['npxg_per_match'])
        self.assertEqual(1., full['npxga_per_match'])
        self.assertNotIn('g7', full['prior_ids'])
        records[1]['facts']['teams']['C']['npxg'] = None
        partial = intake.recent_xg(self.plan, records)['H']['fotmob']
        self.assertEqual(5, len(partial['covered_ids']))
        self.assertIsNone(partial['npxg_per_match'])


if __name__ == '__main__':
    unittest.main()
