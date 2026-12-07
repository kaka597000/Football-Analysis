import copy
import gzip
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

try:
    from runtime.research.candidate_elo import load_espn_result_history, prematch_elo, validate_frozen_elo_evidence
except ModuleNotFoundError:
    from candidate_elo import load_espn_result_history, prematch_elo, validate_frozen_elo_evidence


ESPN = 'https://site.api.espn.com/apis/site/v2/sports/soccer/'
CUTOFF = '2026-11-06T12:00:00Z'
KICKOFF = '2026-11-06T18:00:00Z'


def timestamp(day, hour):
    return f'2026-11-{day:02d}T{hour:02d}:00:00Z'


def event(match_id, kickoff, home, away, score, *, status='STATUS_FULL_TIME', lines=None, shootout=None):
    sides = []
    for index, (side, team_id) in enumerate(zip(('home', 'away'), (home, away))):
        side = {'homeAway': side, 'team': {'id': str(team_id), 'displayName': f'Team {team_id}'},
                'score': str(score[index])}
        if lines is not None:
            side['linescores'] = [{'displayValue': str(value)} for value in lines[index]]
        if shootout is not None:
            side['shootoutScore'] = shootout[index]
        sides.append(side)
    completed = status != 'STATUS_SCHEDULED'
    competition = {'id': str(match_id), 'date': kickoff, 'competitors': sides,
                   'status': {'type': {'name': status, 'state': 'post' if completed else 'pre',
                                       'completed': completed}},
                   'format': {'regulation': {'periods': 2}}}
    return {'id': str(match_id), 'date': kickoff, 'competitions': [competition]}


def receipt(payload, captured_at, url):
    raw = json.dumps(payload, ensure_ascii=False, separators=(',', ':'))
    return {'url': url, 'sha256': hashlib.sha256(raw.encode('utf-8')).hexdigest(),
            'captured_at': captured_at, 'payload': raw}


def scoreboard(events, captured_at, competition='eng.1', query=''):
    payload = {'leagues': [{'slug': competition}], 'events': events}
    return receipt(payload, captured_at, f'{ESPN}{competition}/scoreboard{query}')


def summary(row, captured_at):
    header = dict(row, league={'slug': 'eng.1'})
    del header['date']
    payload = {'header': header, 'format': {'regulation': {'periods': 2, 'clock': 2700}}}
    return receipt(payload, captured_at, f'{ESPN}eng.1/summary?event={row["id"]}')


def fixture(history):
    return {'match_id': 'espn:900', 'competition': 'eng.1', 'score_basis': 'regulation_90',
            'home': 'Team 1', 'away': 'Team 2', 'home_id': 'espn:1', 'away_id': 'espn:2',
            'kickoff_at': KICKOFF, 'cutoff_at': CUTOFF, 'elo_history': history}


def base_history():
    return [scoreboard([event(101, timestamp(4, 10), 1, 3, (2, 0))], timestamp(4, 12)),
            scoreboard([event(102, timestamp(5, 10), 2, 4, (0, 1))], timestamp(5, 12))]


def archive_entry(root, capture, *, checksum_valid=True, archive_clock=None):
    path = f'raw/{capture["sha256"]}.json.gz'
    raw = capture['payload'].encode('utf-8') if checksum_valid else b'{}'
    (root / path).write_bytes(gzip.compress(raw))
    ref = {'path': path, 'sha256': capture['sha256'], 'source_url': capture['url'],
           'captured_at': archive_clock or capture['captured_at']}
    return {'captured_at': capture['captured_at'], 'started_at': capture['captured_at'],
            'raw': ref, 'source_url': capture['url'], 'status': 'OK'}


class PrematchEloTests(unittest.TestCase):
    def test_observed_history_returns_numeric_ratings_without_mutating_fixture(self):
        original = fixture(base_history())
        before = copy.deepcopy(original)
        result = prematch_elo(original)
        self.assertEqual(original, before)
        self.assertEqual((result['status'], result['reason']), ('AVAILABLE', None))
        self.assertEqual((result['home_rating'], result['away_rating']), (1510.0, 1490.0))
        self.assertEqual(result['as_of'], '2026-11-05T12:00:00+00:00')
        proof = result['evidence']
        self.assertEqual((proof['competition'], proof['score_basis']), ('eng.1', 'regulation_90'))
        self.assertEqual((proof['home_matches'], proof['away_matches']), (1, 1))
        self.assertEqual([row['match_id'] for row in proof['results']], ['espn:101', 'espn:102'])
        first_receipt = proof['results'][0]['capture_receipt']
        self.assertEqual(first_receipt['sha256'], before['elo_history'][0]['sha256'])
        self.assertEqual(first_receipt['url'], before['elo_history'][0]['url'])
        json.dumps(result, allow_nan=False)

    def test_future_self_and_disconnected_inputs_do_not_change_result_or_evidence(self):
        history = base_history()
        expected = prematch_elo(fixture(history))
        future = scoreboard([event(104, timestamp(6, 9), 1, 3, (0, 8))], timestamp(6, 13))
        at_cutoff = scoreboard([event(103, timestamp(6, 8), 1, 3, (0, 2))], CUTOFF)
        self_match = scoreboard([event(900, timestamp(5, 10), 1, 2, (0, 3))], timestamp(5, 13))
        disconnected = scoreboard([event(106, timestamp(6, 9), 5, 6, (5, 0))], timestamp(6, 11))
        different_comp = scoreboard([event(107, timestamp(6, 9), 1, 2, (0, 7))], timestamp(6, 11), 'esp.1')
        reobserved = dict(history[0], captured_at=timestamp(6, 11))
        same_event_after_cutoff = scoreboard([event(101, timestamp(4, 10), 1, 3, (0, 2))], timestamp(6, 14))
        invalid_future = scoreboard([event(108, timestamp(6, 14), 1, 3, (0, 8))], timestamp(6, 11))
        noisy = history + [future, at_cutoff, self_match, disconnected, different_comp, reobserved,
                           same_event_after_cutoff, invalid_future, None, {'home_rating': 9000}]
        self.assertEqual(prematch_elo(fixture(noisy)), expected)
        self.assertEqual(prematch_elo(fixture(list(reversed(noisy)))), expected)
        earlier_today = dict(at_cutoff, captured_at=timestamp(6, 11))
        with_today = prematch_elo(fixture([*history, earlier_today]))
        self.assertNotEqual(with_today['home_rating'], expected['home_rating'])
        self.assertEqual(with_today['as_of'], '2026-11-06T11:00:00+00:00')

    def test_expectation_uses_only_results_known_before_each_kickoff(self):
        early = scoreboard([event(101, timestamp(4, 8), 3, 5, (2, 0))], timestamp(4, 11))
        home = scoreboard([event(103, timestamp(4, 11), 1, 3, (2, 0))], timestamp(4, 13))
        away = base_history()[1]
        at_kickoff = prematch_elo(fixture([early, home, away]))
        self.assertEqual(at_kickoff['home_rating'], 1510.0)
        self.assertEqual(at_kickoff, prematch_elo(fixture([home, away])))
        earlier_capture = dict(early, captured_at=timestamp(4, 10))
        before_kickoff = prematch_elo(fixture([earlier_capture, home, away]))
        self.assertGreater(before_kickoff['home_rating'], 1510.0)
        self.assertEqual([row['match_id'] for row in before_kickoff['evidence']['results']],
                         ['espn:101', 'espn:103', 'espn:102'])

    def test_simultaneous_kickoffs_share_preupdate_ratings(self):
        home, away = base_history()
        simultaneous = scoreboard([event(104, timestamp(4, 10), 1, 5, (2, 0))], timestamp(4, 14))
        history = [home, away, simultaneous]
        result = prematch_elo(fixture(history))
        self.assertEqual(result['home_rating'], 1520.0)
        self.assertEqual(result, prematch_elo(fixture(list(reversed(history)))))

    def test_roster_identity_must_be_available_before_cutoff_and_directional(self):
        named = fixture(base_history())
        del named['home_id'], named['away_id']
        self.assertEqual(prematch_elo(named)['reason'], 'MISSING_ELO_TEAM_IDENTITY')
        scheduled = event(900, KICKOFF, 1, 2, (0, 0), status='STATUS_SCHEDULED')
        proof = scoreboard([scheduled], timestamp(6, 11), query='?dates=20261106')
        result = prematch_elo(dict(named, identity_evidence=proof))
        self.assertEqual(result['status'], 'AVAILABLE')
        self.assertEqual(result['as_of'], '2026-11-06T11:00:00+00:00')
        self.assertEqual(result['evidence']['fixture_identity']['sha256'], proof['sha256'])
        for changes in ({'identity_evidence': dict(proof, captured_at=CUTOFF)},
                        {'identity_evidence': dict(proof, sha256='0' * 64)},
                        {'identity_evidence': proof, 'home': 'Team 2', 'away': 'Team 1'},
                        {'identity_evidence': proof, 'home_id': 'espn:3'},
                        {'identity_evidence': proof, 'kickoff_at': timestamp(6, 19)}):
            with self.subTest(changes=changes.keys()):
                self.assertEqual(prematch_elo({**named, **changes})['reason'], 'MISSING_ELO_TEAM_IDENTITY')

    def test_extra_time_and_shootouts_require_reconciled_native_period_scores(self):
        after_extra_time = event(101, timestamp(4, 10), 1, 3, (1, 0), status='STATUS_FINAL_AET',
                                 lines=((0, 0, 1, 0), (0, 0, 0, 0)))
        after_penalties = event(102, timestamp(5, 10), 2, 4, (2, 2), status='STATUS_FINAL_PEN',
                                lines=((0, 1, 1, 0, 5), (0, 1, 0, 1, 4)), shootout=(5, 4))
        home, away = summary(after_extra_time, timestamp(4, 13)), summary(after_penalties, timestamp(5, 13))
        result = prematch_elo(fixture([home, away]))
        self.assertEqual((result['home_rating'], result['away_rating']), (1500.0, 1500.0))
        self.assertEqual([(row['home_goals'], row['away_goals']) for row in result['evidence']['results']],
                         [(0, 0), (1, 1)])
        bad_home = copy.deepcopy(after_extra_time)
        bad_home['competitions'][0]['competitors'][0]['linescores'][0]['displayValue'] = '1'
        bad_away = event(102, timestamp(5, 10), 2, 4, (1, 1), status='STATUS_FINAL_PEN', shootout=(5, 4))
        self.assertEqual(prematch_elo(fixture([summary(bad_home, timestamp(4, 13)), away]))['status'],
                         'UNAVAILABLE')
        self.assertEqual(prematch_elo(fixture([home, summary(bad_away, timestamp(5, 13))]))['status'],
                         'UNAVAILABLE')

    def test_uncertified_or_mutated_source_cannot_seed_missing_team(self):
        home, away = base_history()
        base = {'status': 'UNAVAILABLE', 'reason': 'INSUFFICIENT_ELO_HISTORY', 'as_of': None, 'evidence': None}
        claims = {'match_id': 'espn:101', 'home_id': 'espn:1', 'away_id': 'espn:3',
                  'home_goals': 2, 'away_goals': 0, 'score_basis': 'regulation_90', 'certified': True,
                  'known_at': timestamp(4, 12)}
        query_only = {key: value for key, value in home.items() if key != 'captured_at'}
        query_only['query_time'] = home['captured_at']
        for rejected in (claims, dict(home, payload=home['payload'] + ' '),
                         query_only,
                         dict(home, url=f'{ESPN}eng.1/scoreboard?dates=20261105'),
                         dict(home, url=f'{ESPN}esp.1/scoreboard'),
                         dict(home, url='https://example.invalid/scoreboard'),
                         dict(home, captured_at=timestamp(4, 11)),
                         dict(home, captured_at='2026-11-04T12:00:00'),
                         dict(home, request_started_at=timestamp(4, 13)),
                         dict(home, inferred=True),
                         dict(home, payload=json.loads(home['payload']))):
            with self.subTest(rejected=rejected.keys()):
                self.assertEqual(prematch_elo(fixture([rejected, away])), base)
        self.assertEqual(prematch_elo(fixture([away])), base)
        self.assertEqual(prematch_elo(fixture([])), base)
        self.assertEqual(prematch_elo(fixture({'home_rating': 1510.0, 'away_rating': 1490.0}))['reason'],
                         'MISSING_ELO_HISTORY')
        self.assertEqual(prematch_elo(dict(fixture([home, away]), cutoff_at=KICKOFF))['reason'],
                         'INVALID_ELO_FIXTURE')

    def test_source_variants_are_resolved_only_within_cutoff(self):
        home, away = base_history()
        conflict = scoreboard([event(101, timestamp(4, 10), 1, 3, (0, 2))], timestamp(6, 11))
        prior_only = dict(fixture([home, away, conflict]), cutoff_at=timestamp(6, 10))
        self.assertEqual(prematch_elo(prior_only), prematch_elo(dict(prior_only, elo_history=[home, away])))
        later = prematch_elo(fixture([home, away, conflict]))
        self.assertEqual(later['reason'], 'INSUFFICIENT_ELO_HISTORY')
        self.assertEqual(later, prematch_elo(fixture([dict(conflict, match_ids=[]), away, home])))
        same_capture = scoreboard([event(101, timestamp(4, 10), 1, 3, (0, 2)),
                                    event(101, timestamp(4, 10), 1, 3, (2, 0))], timestamp(6, 11))
        self.assertEqual(later, prematch_elo(fixture([home, away, same_capture])))

    def test_archive_only_materializes_verified_prior_variants_and_replays_them(self):
        home, away = base_history()
        corrected = scoreboard([event(101, timestamp(4, 10), 1, 3, (0, 2)),
                                event(104, timestamp(5, 9), 1, 5, (3, 0))], timestamp(6, 10))
        mismatched_clock = scoreboard([event(108, timestamp(4, 10), 1, 2, (0, 9))], timestamp(4, 13))
        bad_bytes = scoreboard([event(109, timestamp(4, 10), 1, 2, (0, 9))], timestamp(4, 13))
        at_cutoff = scoreboard([event(110, timestamp(4, 10), 1, 2, (0, 9))], CUTOFF)
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / 'raw').mkdir()
            entries = [archive_entry(root, item) for item in (home, away, corrected, at_cutoff)]
            entries.append(archive_entry(root, dict(away, captured_at=timestamp(6, 11))))
            entries.append(archive_entry(root, mismatched_clock, archive_clock=timestamp(6, 11)))
            entries.append(archive_entry(root, bad_bytes, checksum_valid=False))
            (root / 'requests.jsonl').write_bytes(b'\xff\n' + '\n'.join(json.dumps(x) for x in entries).encode())
            (root / 'normalized-results.jsonl').write_text('{"certified":true,"home_rating":9999}\n')
            history = load_espn_result_history(root)
            target = fixture(history)
            result = prematch_elo(target)
            self.assertEqual(result['status'], 'AVAILABLE')
            self.assertEqual([row['match_id'] for row in result['evidence']['results']], ['espn:104', 'espn:102'])
            portable = history.receipts_before(target)
            self.assertEqual({capture['sha256'] for capture in portable},
                             {item['sha256'] for item in (home, away, corrected)})
            cold_target = dict(target, home_id='espn:99')
            cold_history = history.receipts_before(cold_target)
        # Both comparisons run after the original archive directory has vanished.
        self.assertEqual(prematch_elo(fixture(json.loads(json.dumps(portable)))), result)
        self.assertEqual(prematch_elo(dict(cold_target, elo_history=cold_history)), prematch_elo(cold_target))
        self.assertEqual(prematch_elo(cold_target)['reason'], 'INSUFFICIENT_ELO_HISTORY')

    def test_frozen_evidence_revalidates_rating_values_clocks_and_raw_inputs(self):
        target = fixture(base_history())
        result = prematch_elo(target)
        frozen = {key: result[key] for key in ('home_rating', 'away_rating', 'as_of')}
        frozen['source'] = result['evidence']
        self.assertTrue(validate_frozen_elo_evidence(json.loads(json.dumps(target)), frozen))
        for changes in ({'as_of': CUTOFF}, {'home_rating': 1700.0}, {'home_rating': float('nan')},
                        {'away_rating': frozen['away_rating'] + 0.25},
                        {'source': dict(frozen['source'], home_matches=True)},
                        {'source': dict(frozen['source'], results=frozen['source']['results'][:1])}):
            self.assertFalse(validate_frozen_elo_evidence(target, {**frozen, **changes}))
        altered = copy.deepcopy(frozen)
        altered['source']['results'][0]['capture_receipt']['captured_at'] = timestamp(4, 13)
        self.assertFalse(validate_frozen_elo_evidence(target, altered))
        changed_raw = copy.deepcopy(target)
        changed_raw['elo_history'][0]['payload'] += ' '
        self.assertFalse(validate_frozen_elo_evidence(changed_raw, frozen))
        changed_clock = copy.deepcopy(target)
        changed_clock['elo_history'][0]['captured_at'] = CUTOFF
        self.assertFalse(validate_frozen_elo_evidence(changed_clock, frozen))


if __name__ == '__main__':
    unittest.main()
