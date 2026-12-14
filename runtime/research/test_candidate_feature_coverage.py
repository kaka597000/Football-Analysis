import copy
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from runtime.quote_contract import digest
from runtime.research.candidate_archive_inputs import (
    LEAGUE_RUNS, TEAM_RUNS, load_native_market_index, prepare_candidate_fixture, supplement_fixture,
)
from runtime.research.candidate_market_features import market_features
from scripts.audit_candidate_feature_coverage import audit


KICKOFF = '2026-12-07T20:00Z'
CUTOFF = '2026-12-07T19:00Z'
REQUESTED = '2026-12-07T18:39Z'
CAPTURED = '2026-12-07T18:40Z'
PRICE_TIME = '2026-12-07T18:38Z'
TEAM_KEYS = ['team_totals', 'alternate_team_totals']


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(value, sort_keys=True).encode()
    path.write_bytes(raw)
    return hashlib.sha256(raw).hexdigest()


def fixture(number, competition='eng.1'):
    return {'match_id': f'espn:{number}', 'home_id': f'espn:{number}1', 'away_id': f'espn:{number}2',
            'home': f'Home {number}', 'away': f'Away {number}', 'kickoff_at': KICKOFF, 'cutoff_at': CUTOFF,
            'competition': competition, 'cohort': competition, 'score_basis': 'regulation_90', 'stage': 'regular'}


def target(row):
    sport = 'soccer_epl' if row['competition'] == 'eng.1' else 'soccer_brazil_campeonato'
    event_id = row['match_id'].split(':')[1] + '-event'
    return dict(row, provider_match_id=event_id, sport_key=sport, identity_verified=True,
                home_name=row['home'], away_name=row['away'])


def schedule_board(fixtures):
    events = []
    for row in fixtures:
        events.append({'id': row['match_id'].split(':')[1], 'date': row['kickoff_at'],
                       'status': {'type': {'state': 'pre', 'completed': False}},
                       'season': {'slug': 'regular-season', 'type': 1},
                       'competitions': [{'competitors': [
                           {'homeAway': side, 'team': {'id': row[side + '_id'].split(':')[1],
                                                       'displayName': row[side]}}
                           for side in ('home', 'away')]}]})
    return {'leagues': [{'slug': fixtures[0]['competition']}], 'events': events}


def raw_event(row, *, prices):
    markets = []
    if prices:
        for key, point in zip(TEAM_KEYS, (1.5, 2.5)):
            outcomes = [{'name': direction, 'description': row[side], 'point': point, 'price': 1.9}
                        for side in ('home', 'away') for direction in ('Over', 'Under')]
            markets.append({'key': key, 'last_update': PRICE_TIME, 'outcomes': outcomes})
        for line in (-0.75, -0.5):
            markets.append({'key': 'spreads', 'last_update': PRICE_TIME,
                            'outcomes': [{'name': row['home'], 'point': line, 'price': 2.05},
                                         {'name': row['away'], 'point': -line, 'price': 1.9}]})
    return {'id': row['provider_match_id'], 'sport_key': row['sport_key'], 'home_team': row['home'],
            'away_team': row['away'], 'commence_time': row['kickoff_at'],
            'bookmakers': [{'key': 'fixture-book', 'markets': markets}]}


def native_event_receipt(run, row, *, prices=True, captured=CAPTURED, requested=REQUESTED):
    filename = row['provider_match_id'] + '.json'
    url = (f"https://api.the-odds-api.com/v4/sports/{row['sport_key']}"
           f"/events/{row['provider_match_id']}/odds?markets=team_totals,alternate_team_totals,spreads")
    return {'source_file': filename, 'source_sha256': write_json(run / filename, raw_event(row, prices=prices)),
            'source_url': url, 'match_id': row['match_id'], 'provider_match_id': row['provider_match_id'],
            'requested_at': requested, 'captured_at': captured, 'http_status': 200, 'status': 'OK'}


class CandidateFeatureCoverageTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def test_full_denominator_independent_market_rates_and_post_cutoff_exclusion(self):
        fixtures = [fixture(1), fixture(2), fixture(3, 'bra.1'), fixture(4)]
        targets = [target(row) for row in fixtures]
        run = self.root / TEAM_RUNS / 'run-a'
        requests = [native_event_receipt(run, targets[0]),
                    native_event_receipt(run, targets[1], captured='2026-12-07T19:05Z'),
                    native_event_receipt(run, targets[2], prices=False)]
        write_json(run / 'targets.json', targets)
        write_json(run / 'requests.json', requests + [requests[0]])
        path = self.root / 'input.json'
        write_json(path, {'fixtures': fixtures + [fixtures[0]]})

        result = audit(data_root=self.root, fixture_paths=[path], include_details=True)
        cohort = result['cohorts']['fixture_files']
        self.assertEqual(result['status'], 'OK')
        self.assertEqual(cohort['denominator'], 4)
        self.assertEqual(cohort['population']['duplicate_fixture_rows'], 1)
        self.assertEqual(cohort['fixtures_with_post_cutoff_matched_receipts'], {'event_odds': 1})
        attached = cohort['modes']['attached']['all']
        self.assertEqual(attached['features']['team_totals']['usable'], 0)
        retained = cohort['modes']['retained_at_cutoff']
        for feature in ('team_totals', 'spreads', 'redundant_spreads'):
            self.assertEqual(retained['all']['features'][feature]['usable_rate'], 0.25)
        self.assertEqual(retained['by_league']['eng.1']['features']['team_totals']['usable_rate'], 1 / 3)
        for key in TEAM_KEYS:
            self.assertEqual(retained['all']['native_key_rates'][key]['observed_price_payload_rate'], 0.25)
            self.assertEqual(retained['all']['native_key_evidence'][key], {
                'observed_price_payload': 1, 'requested_response_without_market': 1,
                'response_unknown_at_cutoff': 1, 'no_linked_request_evidence': 1,
            })
        count = result['native_archive']['request_receipts'][0]['fixture_request_receipts']
        self.assertEqual(count, 3)
        self.assertEqual(result['cohorts']['native_event_targets']['denominator'], 4)
        self.assertEqual(json.loads(path.read_text())['fixtures'][-1], fixtures[0])

    def test_archive_reader_uses_the_receipt_contract_without_model_dependencies(self):
        native = target(fixture(1))
        run = self.root / TEAM_RUNS / 'portable-receipt'
        write_json(run / 'targets.json', [native])
        write_json(run / 'requests.json', [native_event_receipt(run, native)])
        script = """
import sys
from runtime.research.candidate_archive_inputs import load_native_market_index

receipt, = load_native_market_index(sys.argv[1]).attempts['espn:1'].values()
assert receipt.status == 'VERIFIED'
assert 'numpy' not in sys.modules
"""
        completed = subprocess.run([sys.executable, '-E', '-S', '-B', '-c', script, str(self.root)],
                                   cwd=Path(__file__).resolve().parents[2], text=True, capture_output=True,
                                   timeout=30)
        self.assertEqual(completed.returncode, 0, completed.stderr)

    def test_preparation_preserves_original_fields_and_retains_distinct_receipt_clocks(self):
        original = dict(fixture(1), elo_history=[], custom=['keep', {'identity': 'verbatim'}])
        native_target = target(original)
        original['home'], original['away'] = original['home_id'], original['away_id']
        run = self.root / TEAM_RUNS / 'run-a'
        first = native_event_receipt(run, native_target)
        second = native_event_receipt(run, native_target, captured='2026-12-07T18:45Z')
        write_json(run / 'targets.json', [native_target])
        write_json(run / 'requests.json', [first, second, first])
        pristine = copy.deepcopy(original)

        prepared = prepare_candidate_fixture(original, self.root)
        self.assertEqual(original, pristine)
        self.assertEqual({key: value for key, value in prepared.items() if key != 'candidate_market_captures'}, pristine)
        receipts = prepared['candidate_market_captures']
        self.assertEqual({row['captured_at'] for row in receipts}, {CAPTURED, '2026-12-07T18:45Z'})
        self.assertTrue(all(isinstance(row['payload'], str) and 'file' not in row for row in receipts))
        index = load_native_market_index(self.root, market_paths=[run, run / 'requests.json'])
        self.assertEqual(supplement_fixture(prepared, index), prepared)
        prepared_earlier = supplement_fixture(original, index, as_of='2026-12-07T18:35Z')
        self.assertEqual(prepared_earlier, pristine)

    def test_bound_clocks_survive_archive_conversion_and_identical_bytes_do_not_hide_a_valid_clock(self):
        match = fixture(1)
        run = self.root / TEAM_RUNS / 'event'
        native = target(match)
        row = native_event_receipt(run, native)
        write_json(run / 'targets.json', [native])
        equivalently_timed = '2026-12-08T02:40:00+08:00'
        receipt = {'url': row['source_url'], 'sha256': row['source_sha256'], 'captured_at': CAPTURED,
                   'query_time': equivalently_timed, 'request_started_at': CAPTURED}
        row.update(query_time=equivalently_timed, request_started_at=CAPTURED,
                   capture_receipt=dict(receipt, file=row['source_file']), quoted_at=PRICE_TIME,
                   origin_cutoff_at=CAPTURED, origin_created_at=CAPTURED, origin_channel_created_at=CAPTURED)
        write_json(run / 'requests.json', [row])
        prepared = prepare_candidate_fixture(match, self.root)
        good, = prepared['candidate_market_captures']
        self.assertEqual(good['capture_receipt'], receipt)
        self.assertEqual(good['query_time'], equivalently_timed)
        self.assertEqual(good['request_started_at'], CAPTURED)
        self.assertEqual(good['quoted_at'], PRICE_TIME)
        self.assertEqual(market_features(prepared)['spreads']['status'], 'AVAILABLE')

        # A later channel publication has identical prices but was unknown at the match cutoff.
        future = dict(row, origin_channel_created_at=KICKOFF)
        write_json(run / 'requests.json', [future])
        self.assertEqual(market_features(prepare_candidate_fixture(match, self.root))['spreads']['status'], 'UNAVAILABLE')
        for rows in ([row, future], [future, row]):
            write_json(run / 'requests.json', rows)
            attached = dict(match, candidate_market_captures=[dict(good, price_time_basis='capture_proxy')])
            pool = prepare_candidate_fixture(attached, self.root)
            self.assertEqual(market_features(pool)['spreads']['status'], 'AVAILABLE')
            self.assertEqual(prepare_candidate_fixture(pool, self.root), pool)

    def test_original_capture_receipt_is_checked_before_retaining_its_clocks(self):
        match = fixture(1)
        native = target(match)
        run = self.root / TEAM_RUNS / 'receipts'
        row = native_event_receipt(run, native)
        write_json(run / 'targets.json', [native])
        other_file = 'other.json'
        write_json(run / other_file, {})
        inner = {'sha256': row['source_sha256'], 'url': row['source_url'], 'captured_at': CAPTURED}
        for change, reason in (
            ({'request_started_at': '2026-12-07T18:40:00.000001Z'}, 'INVALID_EVENT_REQUEST_CLOCK'),
            ({'query_time': '2026-12-07T18:40:00'}, 'INVALID_EVENT_REQUEST_CLOCK'),
            ({'audit': {'price_time_basis': 'capture_proxy'}}, 'INVALID_EVENT_REQUEST_CLOCK'),
            ({'sha256': '0' * 64}, 'INVALID_EVENT_REQUEST_CLOCK'),
            ({'file': other_file}, 'NATIVE_SOURCE_HASH_MISMATCH'),
            ({'file': row['source_file'], 'payload': '{}'}, 'NATIVE_SOURCE_HASH_MISMATCH'),
        ):
            with self.subTest(change=change):
                bad = dict(row, capture_receipt=dict(inner, **change))
                write_json(run / 'requests.json', [bad, row, bad])
                index = load_native_market_index(self.root)
                attempts = index.attempts[match['match_id']].values()
                self.assertCountEqual([item.status for item in attempts], [reason, 'VERIFIED'])
                attached, = supplement_fixture(match, index)['candidate_market_captures']
                self.assertNotIn('capture_receipt', attached)

    def test_native_league_board_counts_all_targets_and_keeps_source_off_disk(self):
        run = self.root / LEAGUE_RUNS / 'league-a'
        fixtures = [target(fixture(1)), target(fixture(2))]

        board = schedule_board(fixtures)
        evidence = {'requested_at': REQUESTED, 'captured_at': CAPTURED}
        odds = raw_event(fixtures[0], prices=True)
        odds['bookmakers'][0]['markets'] = [row for row in odds['bookmakers'][0]['markets'] if row['key'] == 'spreads']
        write_json(run / 'market-channel.json', {'status': 'VALIDATED', 'created_at': '2026-12-07T18:41Z',
                                                'eligible_fixture_count': 2})
        write_json(run / 'source-metadata.json', {
            'odds': dict(evidence, file='odds.json', sha256=write_json(run / 'odds.json', [odds]),
                         url='https://api.the-odds-api.com/v4/sports/soccer_epl/odds/?markets=spreads'),
            'identity': dict(evidence, file='identity.json', sha256=write_json(run / 'identity.json', board),
                             url='https://site.api.espn.com/apis/site/v2/sports/soccer/eng.1/scoreboard'),
        })
        result = audit(market_paths=[run / 'market-channel.json'])
        mode = result['cohorts']['native_league_targets']['modes']['retained_at_cutoff']['all']
        self.assertEqual(mode['denominator'], 2)
        self.assertEqual(mode['features']['spreads']['historical_asof_rate'], 0.5)
        self.assertEqual(mode['native_key_evidence']['spreads'], {
            'observed_price_payload': 1, 'requested_provider_event_missing': 1,
        })
        self.assertEqual(set(path.name for path in run.iterdir()), {
            'market-channel.json', 'source-metadata.json', 'odds.json', 'identity.json',
        })
        # Invalid league odds leave the verified schedule in the denominator. A missing
        # trustworthy identity board cannot bind any league quote to these targets.
        original = json.loads((run / 'source-metadata.json').read_bytes())
        for change in ({'request_started_at': '2026-12-07T18:40:00.000001Z'},
                       {'query_time': '2026-12-07T18:41Z'}, {'audit': {'price_time_basis': 'capture_proxy'}}):
            for source in ('odds', 'identity'):
                with self.subTest(source=source, change=change):
                    meta = dict(original, **{source: dict(original[source], **change)})
                    write_json(run / 'source-metadata.json', meta)
                    index = load_native_market_index(self.root)
                    self.assertNotIn('candidate_market_captures', supplement_fixture(fixtures[0], index))
                    if source == 'odds':
                        self.assertEqual(len(index.targets['league_odds']), 2)
                        self.assertEqual({a.status for attempts in index.attempts.values() for a in attempts.values()},
                                         {'INVALID_LEAGUE_REQUEST_CLOCK'})

        for fields in ({'stale': True}, {'live': True}, {'in_play': True}, {'suspended': True},
                       {'status': 'error'}, {'http_status': 503}, {'tls_verification_disabled': True}):
            with self.subTest(identity_status=fields):
                write_json(run / 'source-metadata.json', dict(original, identity=dict(original['identity'], **fields)))
                self.assertNotIn('candidate_market_captures',
                                 prepare_candidate_fixture(fixtures[0], self.root))
        write_json(run / 'source-metadata.json', original)
        channel = json.loads((run / 'market-channel.json').read_bytes())
        for fields in ({'tls_verification_disabled': True}, {'quote_time_inferred_from_capture': True}):
            with self.subTest(channel_status=fields):
                write_json(run / 'market-channel.json', dict(channel, **fields))
                index = load_native_market_index(self.root)
                self.assertEqual(len(index.targets['league_odds']), 2)
                self.assertNotIn('candidate_market_captures', supplement_fixture(fixtures[0], index))

    def test_native_archive_and_serialized_receipts_follow_direct_capture_eligibility(self):
        match = fixture(1)
        native = target(match)
        regular = {'match_id': match['match_id'], 'provider_match_id': native['provider_match_id'],
                   'event_id': native['provider_match_id'], 'sport_key': native['sport_key'],
                   'period': 'regulation_90', 'score_basis': 'regulation_90'}
        flags = ('in_play', 'live', 'stale', 'suspended', 'tls_verification_disabled')
        open_status = dict.fromkeys(flags, False) | {'status': 'open', 'http_status': 200}
        negative_status = (
            *((flag, {flag: True}) for flag in flags),
            ('closed', {'status': 'closed'}), ('http_error', {'http_status': 503}),
        )
        negative_identity = (
            ('match_id', {'match_id': 'espn:2'}), ('provider_match_id', {'provider_match_id': 'other'}),
            ('event_id', {'event_id': 'other'}), ('sport_key', {'sport_key': 'soccer_efl_champ'}),
            ('period', {'period': 'extra_time'}), ('score_basis', {'score_basis': 'extra_time'}),
        )
        common_clocks = (
            ('request_started_at', {'request_started_at': '2026-12-07T18:40:00.000001Z'}),
            ('requested_at', {'requested_at': '2026-12-07T18:41Z'}),
            ('query_time', {'query_time': '2026-12-07T18:39Z'}),
            ('proxy', {'audit': {'price_time_basis': 'capture_proxy'}}),
        )
        for scope, archive_root in (('event', TEAM_RUNS), ('league', LEAGUE_RUNS)):
            root = self.root / scope
            run = root / archive_root / 'test-run'
            endpoint = 'https://api.the-odds-api.com/v4/sports/soccer_epl'
            if scope == 'event':
                endpoint += f"/events/{native['provider_match_id']}"
                write_json(run / 'targets.json', [native])
            else:
                write_json(run / 'market-channel.json', {'status': 'VALIDATED', 'created_at': CUTOFF,
                                                        'eligible_fixture_count': 1})
            url = endpoint + '/odds?markets=team_totals,spreads'
            event = raw_event(native, prices=True)
            sha = write_json(run / 'odds.json', event if scope == 'event' else [event])
            raw = (run / 'odds.json').read_text(encoding='utf-8')
            identity = dict(url='https://site.api.espn.com/apis/site/v2/sports/soccer/eng.1/scoreboard',
                            sha256=write_json(run / 'identity.json', schedule_board([native])), file='identity.json',
                            captured_at=CAPTURED, requested_at=REQUESTED)
            outer = dict(regular, sha256=sha, url=url, requested_at=REQUESTED, captured_at=CAPTURED)
            inner = {'sha256': sha, 'url': url, 'captured_at': CAPTURED,
                     'request_started_at': REQUESTED}
            wrong_source = (
                ('sha_alias', {'source_sha256': 'f' * 64}),
                ('url_alias', {'source_url': url.replace('.com/', '.com:8080/')}),
                ('unbound_inline_payload', {'payload': '{}'}),
            )
            cases = [
                ('legacy_valid', {}, True), ('explicit_open', open_status, True),
                ('equal_time_and_source_aliases', {'query_time': '2026-12-08T02:40+08:00',
                                                  'source_sha256': sha, 'source_url': url}, True),
                ('bound_nested_receipt', {'capture_receipt': dict(inner, **open_status)}, True),
                ('optional_identity_null', {'identity_evidence': None}, True),
                ('optional_identity_future', {'identity_evidence': {'captured_at': KICKOFF}}, True),
                ('quoted_at_equals_capture', {'quoted_at': CAPTURED}, False),
                ('origin_after_cutoff', {'origin_cutoff_at': CAPTURED, 'origin_created_at': CAPTURED,
                                         'origin_channel_created_at': KICKOFF}, False),
                ('captured_after_cutoff', {'captured_at': '2026-12-07T19:00:01Z'}, False),
                ('no_timezone', {'captured_at': '2026-12-07T18:40:00'}, False),
                ('invalid_endpoint', {'url': url.replace('.com/', '.com:8080/')}, False),
                ('ambiguous_odds_format', {'url': url + '&oddsFormat=american'}, False),
                *((name, fields, False) for name, fields in
                  (*negative_status, *negative_identity, *common_clocks, *wrong_source)),
                *((f'nested_{name}', {'capture_receipt': dict(inner, **fields)}, False)
                  for name, fields in (*negative_status, *negative_identity, *common_clocks, *wrong_source)),
            ]
            for name, fields, expected in cases:
                with self.subTest(scope=scope, case=name):
                    receipt = dict(outer, **fields)
                    # Both representations refer to the same original bytes. An additional
                    # inline payload remains a separate claim about those bytes.
                    direct = dict(receipt, file=str(run / 'odds.json'))
                    archived = dict(receipt, file='odds.json')
                    if scope == 'event':
                        archived.setdefault('source_url', receipt['url'])
                        archived.setdefault('source_sha256', receipt['sha256'])
                        write_json(run / 'requests.json', [archived])
                    else:
                        write_json(run / 'source-metadata.json', {'odds': archived, 'identity': identity})
                    direct_fixture = dict(match, candidate_market_captures=[direct])
                    prepared = prepare_candidate_fixture(match, root)
                    status = 'AVAILABLE' if expected else 'UNAVAILABLE'
                    for route, candidate in (
                        ('direct-file', direct_fixture), ('archive', prepared),
                        ('serialized-archive', json.loads(json.dumps(prepared))),
                    ):
                        features = market_features(candidate)
                        self.assertEqual([features[key]['status'] for key in ('team_totals', 'spreads')],
                                         [status, status], route)
                    if expected:
                        proof, = prepared['candidate_market_captures']
                        self.assertNotIn('file', proof)
                        self.assertEqual(proof['payload'], raw)

    def test_team_archive_can_reuse_a_valid_copy_of_the_same_original_after_invalid_claims(self):
        match = fixture(1)
        native = target(match)
        run = self.root / TEAM_RUNS / 'same-bytes'
        good = native_event_receipt(run, native)
        bad = dict(good, period='extra_time')
        write_json(run / 'targets.json', [native])
        for receipts in ([bad, good], [good, bad], [bad]):
            with self.subTest(receipts=len(receipts), first=receipts[0].get('period')):
                write_json(run / 'requests.json', receipts)
                prepared = prepare_candidate_fixture(match, self.root)
                expected = 'AVAILABLE' if len(receipts) == 2 else 'UNAVAILABLE'
                result = market_features(json.loads(json.dumps(prepared)))
                self.assertEqual(result['team_totals']['status'], expected)
                self.assertEqual(result['spreads']['status'], expected)

    def test_one_invalid_market_in_a_shared_response_does_not_disqualify_the_other(self):
        match = fixture(1)
        native = target(match)
        run = self.root / TEAM_RUNS / 'market-status'
        receipt = native_event_receipt(run, native)
        write_json(run / 'targets.json', [native])
        for key, section in (('team_totals', 'team_totals'), ('spreads', 'spreads')):
            with self.subTest(key=key):
                event = raw_event(native, prices=True)
                markets = event['bookmakers'][0]['markets']
                for market in markets:
                    if market['key'] == key:
                        market['outcomes'][0]['suspended'] = True
                sha = write_json(run / receipt['source_file'], event)
                capture = dict(receipt, source_sha256=sha, source_url=receipt['source_url'].replace(
                    'team_totals,alternate_team_totals,spreads', 'team_totals,spreads'))
                write_json(run / 'requests.json', [capture])
                direct = dict(match, candidate_market_captures=[
                    dict(capture, file=str(run / receipt['source_file'])),
                ])
                archive = prepare_candidate_fixture(match, self.root)
                for fixture_input in (direct, json.loads(json.dumps(archive))):
                    features = market_features(fixture_input)
                    statuses = {name: features[name]['status'] for name in ('team_totals', 'spreads')}
                    self.assertEqual(statuses, {name: 'UNAVAILABLE' if name == section else 'AVAILABLE'
                                                for name in ('team_totals', 'spreads')})

    def test_explicit_missing_file_and_zero_denominator_are_reported(self):
        empty = self.root / 'empty.json'
        write_json(empty, [])
        result = audit(fixture_paths=[empty, self.root / 'missing.json'])
        self.assertEqual(result['status'], 'NO_FIXTURES')
        self.assertEqual(result['input_problems'][0]['reason'], 'INVALID_OR_MISSING_FIXTURE_FILE')
        all_fixtures = result['cohorts']['fixture_files']['modes']['attached']['all']
        self.assertEqual(all_fixtures['denominator'], 0)
        self.assertIsNone(all_fixtures['features']['elo']['usable_rate'])
        self.assertIsNone(all_fixtures['features']['team_totals']['historical_asof_rate'])
        self.assertIsNone(all_fixtures['native_key_rates']['spreads']['observed_price_payload_rate'])

    def test_hash_failure_and_missing_market_raw_file_have_explicit_errors(self):
        run = self.root / TEAM_RUNS / 'run-a'
        targets = [target(fixture(1)), target(fixture(2))]
        first, second = [native_event_receipt(run, row) for row in targets]
        first['source_sha256'] = '0' * 64
        (run / second['source_file']).unlink()
        write_json(run / 'targets.json', targets)
        write_json(run / 'requests.json', [first, second])
        report = audit(market_paths=[run])
        statuses = {row['status'] for row in report['native_archive']['request_receipts']}
        self.assertEqual(statuses, {'NATIVE_SOURCE_HASH_MISMATCH', 'MISSING_NATIVE_RESPONSE_FILE'})
        scores = report['cohorts']['native_event_targets']['modes']['retained_at_cutoff']['all']['features']
        self.assertEqual(scores['team_totals']['categories'], {'error': 2})

    def test_prior_freeze_revision_determines_denominator_and_fixture(self):
        original = fixture(1)
        scope = {'match_id': original['match_id'], 'stage': 'prematch', 'track': 'sharp-consensus-kernel'}
        tag = digest(scope)
        root = self.root / 'issued'
        first = dict(scope, schema='WCPP-ISSUED-FREEZE-1', revision=1, previous_sha256=None,
                     evaluation_slot='FIRST_PREMATCH', recorded_at=CUTOFF, fixture=original)
        first['record_sha256'] = digest(first)
        second = dict(first, revision=2, previous_sha256=first['record_sha256'],
                      evaluation_slot='SEPARATE_REVISION_OR_STAGE', fixture=dict(original, elo_history=[]))
        second.pop('record_sha256')
        second['record_sha256'] = digest(second)
        write_json(root / tag / '000001.json', first)
        write_json(root / tag / '000002.json', second)

        report = audit(freeze_root=root)
        cohort = report['cohorts']['first_frozen']
        self.assertEqual(cohort['population']['records_outside_cohort'], 1)
        self.assertEqual(cohort['denominator'], 1)
        self.assertEqual(cohort['modes']['attached']['all']['features']['elo']['reasons'], {'MISSING_ELO_HISTORY': 1})

    def test_audit_reports_score_markets_and_api_football_archive_without_partial(self):
        # Fixture 1: fresh Odds API extra_odds (dual sharp btts + bilateral alternate_totals)
        # Fixture 2: stale API-Football archive (correct_score + btts > 60m -> STALE_OVER_60M)
        # Fixture 3: unrequested fixture (-> NOT_REQUESTED)
        f1, f2, f3 = fixture(1), fixture(2), fixture(3)
        t1 = target(f1)
        run_odds = self.root / LEAGUE_RUNS / 'odds-extra-run'
        board1 = schedule_board([t1])
        ev_extra = {
            'id': t1['provider_match_id'],
            'sport_key': t1['sport_key'],
            'home_team': t1['home'],
            'away_team': t1['away'],
            'commence_time': KICKOFF,
            'bookmakers': [
                {
                    'key': 'pinnacle',
                    'markets': [
                        {'key': 'btts', 'last_update': PRICE_TIME, 'outcomes': [
                            {'name': 'Yes', 'price': 1.85}, {'name': 'No', 'price': 2.02},
                        ]},
                        {'key': 'alternate_totals', 'last_update': PRICE_TIME, 'outcomes': [
                            {'name': 'Over', 'point': 2.5, 'price': 1.92},
                            {'name': 'Under', 'point': 2.5, 'price': 1.98},
                        ]},
                    ],
                },
                {
                    'key': 'betfair_ex_uk',
                    'markets': [
                        {'key': 'btts', 'last_update': PRICE_TIME, 'outcomes': [
                            {'name': 'Yes', 'price': 1.88}, {'name': 'No', 'price': 2.05},
                        ]},
                        {'key': 'alternate_totals', 'last_update': PRICE_TIME, 'outcomes': [
                            {'name': 'Over', 'point': 2.5, 'price': 1.94},
                            {'name': 'Under', 'point': 2.5, 'price': 2.01},
                            {'name': 'Over', 'point': 7.5, 'price': 55.0},
                        ]},
                    ],
                },
            ],
        }
        write_json(run_odds / 'market-channel.json', {
            'status': 'VALIDATED', 'created_at': '2026-12-07T18:41Z', 'eligible_fixture_count': 1,
        })
        write_json(run_odds / 'source-metadata.json', {
            'identity': {
                'file': 'identity.json', 'sha256': write_json(run_odds / 'identity.json', board1),
                'url': 'https://site.api.espn.com/apis/site/v2/sports/soccer/eng.1/scoreboard',
                'requested_at': REQUESTED, 'captured_at': CAPTURED,
            },
            'odds': {
                'file': 'odds.json', 'sha256': write_json(run_odds / 'odds.json', [raw_event(t1, prices=True)]),
                'url': 'https://api.the-odds-api.com/v4/sports/soccer_epl/odds/?markets=h2h,totals&oddsFormat=decimal',
                'requested_at': REQUESTED, 'captured_at': CAPTURED,
            },
            'extra_odds': [{
                'file': f"extra-{t1['provider_match_id']}.json",
                'sha256': write_json(run_odds / f"extra-{t1['provider_match_id']}.json", ev_extra),
                'url': (f"https://api.the-odds-api.com/v4/sports/soccer_epl/events/{t1['provider_match_id']}"
                        "/odds?bookmakers=pinnacle,betfair_ex_uk&markets=btts,alternate_totals&oddsFormat=decimal"),
                'match_id': f1['match_id'],
                'provider_match_id': t1['provider_match_id'],
                'requested_at': REQUESTED, 'captured_at': '2026-12-07T18:42Z', 'http_status': 200, 'status': 'OK',
            }],
        })

        # Archived API-Football run for fixture 2 with stale (>60m) update
        run_af = self.root / LEAGUE_RUNS / '20261207-eng.1-live-1840Z-apifootball'
        board2 = schedule_board([f2])
        af_events = {
            'get': 'fixtures', 'errors': [],
            'response': [{
                'fixture': {'id': 20002, 'date': KICKOFF, 'status': {'short': 'NS'}},
                'league': {'id': 39, 'name': 'Premier League', 'season': 2026, 'round': 'Regular Season - 15'},
                'teams': {'home': {'name': f2['home']}, 'away': {'name': f2['away']}},
            }],
        }
        af_odds = {
            'get': 'odds', 'errors': [],
            'response': [{
                'fixture': {'id': 20002, 'date': KICKOFF},
                'league': {'id': 39, 'name': 'Premier League', 'season': 2026},
                'update': '2026-12-07T17:30:00+00:00',  # 90m before 19:00Z cutoff -> STALE_OVER_60M
                'bookmakers': [{
                    'id': 4, 'name': 'Pinnacle',
                    'bets': [
                        {'id': 8, 'name': 'Both Teams Score', 'values': [
                            {'value': 'Yes', 'odd': '1.90'}, {'value': 'No', 'odd': '1.95'},
                        ]},
                        {'id': 10, 'name': 'Exact Score', 'values': [
                            {'value': '1:0', 'odd': '7.0'}, {'value': '1:1', 'odd': '6.5'},
                        ]},
                    ],
                }],
            }],
        }
        write_json(run_af / 'market-channel.json', {
            'schema': 'WCPP-MARKET-CHANNEL-1', 'status': 'VALIDATED', 'created_at': '2026-12-07T18:41Z',
            'provider': 'api-football', 'competition': 'eng.1', 'league_id': 39, 'eligible_fixture_count': 1,
        })
        write_json(run_af / 'source-metadata.json', {
            'identity': {
                'file': 'identity.json', 'sha256': write_json(run_af / 'identity.json', board2),
                'url': 'https://site.api.espn.com/apis/site/v2/sports/soccer/eng.1/scoreboard',
                'requested_at': REQUESTED, 'captured_at': CAPTURED,
            },
            'events': {
                'file': 'events.json', 'sha256': write_json(run_af / 'events.json', af_events),
                'url': 'https://v3.football.api-sports.io/fixtures?date=2026-12-07',
                'requested_at': REQUESTED, 'captured_at': CAPTURED,
            },
            'odds': [{
                'file': 'odds-20002.json', 'sha256': write_json(run_af / 'odds-20002.json', af_odds),
                'url': 'https://v3.football.api-sports.io/odds?fixture=20002',
                'requested_at': REQUESTED, 'captured_at': CAPTURED,
            }],
        })

        fx_file = self.root / 'fixtures.json'
        write_json(fx_file, {'fixtures': [f1, f2, f3]})
        report = audit(data_root=self.root, fixture_paths=[fx_file], include_details=True)

        # Must be OK (zero input_problems from API-Football directory!)
        self.assertEqual(report['status'], 'OK')
        self.assertEqual(report['input_problems'], [])
        self.assertEqual(report['native_archive']['run_status_counts']['api-football:VALIDATED'], 1)
        self.assertIn('native_api_football_targets', report['cohorts'])

        # Backward-compatible existing keys + new score_markets keys
        retained_all = report['cohorts']['fixture_files']['modes']['retained_at_cutoff']['all']
        for legacy_key in ('denominator', 'features', 'native_key_rates', 'native_key_evidence'):
            self.assertIn(legacy_key, retained_all)
        sm = retained_all['score_markets']
        self.assertEqual(sm['btts']['total_fixtures'], 3)
        self.assertEqual(sm['btts']['requested'], 2)
        self.assertEqual(sm['btts']['available'], 1)
        self.assertEqual(sm['btts']['stale_over_60m'], 1)
        self.assertEqual(sm['btts']['not_requested'], 1)
        self.assertEqual(sm['btts']['dual_sharp_book_count'], 1)

        self.assertEqual(sm['alternate_totals']['total_fixtures'], 3)
        self.assertEqual(sm['alternate_totals']['requested'], 1)
        self.assertEqual(sm['alternate_totals']['available'], 1)
        self.assertEqual(sm['alternate_totals']['dual_sharp_book_count'], 1)
        self.assertEqual(sm['alternate_totals']['not_requested'], 2)

        self.assertEqual(sm['correct_score']['total_fixtures'], 3)
        self.assertEqual(sm['correct_score']['requested'], 1)
        self.assertEqual(sm['correct_score']['available'], 0)
        self.assertEqual(sm['correct_score']['stale_over_60m'], 1)
        self.assertEqual(sm['correct_score']['not_requested'], 2)

    def test_audit_counts_failed_archive_attempts_as_requested_missing_receipt(self):
        # Fixture 1: TEAM_RUNS event_odds btts,alternate_totals with NATIVE_SOURCE_HASH_MISMATCH
        # Fixture 2: LEAGUE_RUNS extra_odds btts,alternate_totals with MISSING_NATIVE_RESPONSE_FILE
        # Fixture 3: LEAGUE_RUNS api-football odds with NATIVE_SOURCE_HASH_MISMATCH
        f1, f2, f3 = fixture(1), fixture(2), fixture(3)
        t1, t2 = target(f1), target(f2)

        # 1) TEAM_RUNS hash mismatch for btts,alternate_totals
        run_team = self.root / TEAM_RUNS / 'bad-hash-team'
        ev1_file = t1['provider_match_id'] + '.json'
        write_json(run_team / ev1_file, raw_event(t1, prices=True))
        write_json(run_team / 'targets.json', [t1])
        write_json(run_team / 'requests.json', [{
            'source_file': ev1_file,
            'source_sha256': '0' * 64,  # triggers NATIVE_SOURCE_HASH_MISMATCH
            'source_url': (
                f"https://api.the-odds-api.com/v4/sports/{t1['sport_key']}"
                f"/events/{t1['provider_match_id']}/odds?markets=btts,alternate_totals&oddsFormat=decimal"
            ),
            'match_id': f1['match_id'],
            'provider_match_id': t1['provider_match_id'],
            'requested_at': REQUESTED,
            'captured_at': CAPTURED,
            'http_status': 200,
            'status': 'OK',
        }])

        # 2) LEAGUE_RUNS extra_odds missing file for btts,alternate_totals
        run_league = self.root / LEAGUE_RUNS / 'missing-extra-file'
        board2 = schedule_board([t2])
        write_json(run_league / 'market-channel.json', {
            'status': 'VALIDATED', 'created_at': '2026-12-07T18:41Z', 'eligible_fixture_count': 1,
        })
        write_json(run_league / 'source-metadata.json', {
            'identity': {
                'file': 'identity.json', 'sha256': write_json(run_league / 'identity.json', board2),
                'url': 'https://site.api.espn.com/apis/site/v2/sports/soccer/eng.1/scoreboard',
                'requested_at': REQUESTED, 'captured_at': CAPTURED,
            },
            'odds': {
                'file': 'odds.json', 'sha256': write_json(run_league / 'odds.json', [raw_event(t2, prices=True)]),
                'url': 'https://api.the-odds-api.com/v4/sports/soccer_epl/odds/?markets=h2h,totals&oddsFormat=decimal',
                'requested_at': REQUESTED, 'captured_at': CAPTURED,
            },
            'extra_odds': [{
                'file': f"extra-{t2['provider_match_id']}.json",  # intentionally not written -> MISSING_NATIVE_RESPONSE_FILE
                'sha256': 'a' * 64,
                'url': (
                    f"https://api.the-odds-api.com/v4/sports/soccer_epl/events/{t2['provider_match_id']}"
                    "/odds?bookmakers=pinnacle,betfair_ex_uk&markets=btts,alternate_totals&oddsFormat=decimal"
                ),
                'match_id': f2['match_id'],
                'provider_match_id': t2['provider_match_id'],
                'requested_at': REQUESTED,
                'captured_at': '2026-12-07T18:42Z',
                'http_status': 200,
                'status': 'OK',
            }],
        })

        # 3) LEAGUE_RUNS api-football odds hash mismatch
        run_af = self.root / LEAGUE_RUNS / '20261207-eng.1-live-1840Z-apifootball-badhash'
        board3 = schedule_board([f3])
        af_events = {
            'get': 'fixtures', 'errors': [],
            'response': [{
                'fixture': {'id': 30003, 'date': KICKOFF, 'status': {'short': 'NS'}},
                'league': {'id': 39, 'name': 'Premier League', 'season': 2026, 'round': 'Regular Season - 15'},
                'teams': {'home': {'name': f3['home']}, 'away': {'name': f3['away']}},
            }],
        }
        write_json(run_af / 'odds-30003.json', {'get': 'odds', 'errors': [], 'response': []})
        write_json(run_af / 'market-channel.json', {
            'schema': 'WCPP-MARKET-CHANNEL-1', 'status': 'VALIDATED', 'created_at': '2026-12-07T18:41Z',
            'provider': 'api-football', 'competition': 'eng.1', 'league_id': 39, 'eligible_fixture_count': 1,
        })
        write_json(run_af / 'source-metadata.json', {
            'identity': {
                'file': 'identity.json', 'sha256': write_json(run_af / 'identity.json', board3),
                'url': 'https://site.api.espn.com/apis/site/v2/sports/soccer/eng.1/scoreboard',
                'requested_at': REQUESTED, 'captured_at': CAPTURED,
            },
            'events': {
                'file': 'events.json', 'sha256': write_json(run_af / 'events.json', af_events),
                'url': 'https://v3.football.api-sports.io/fixtures?date=2026-12-07',
                'requested_at': REQUESTED, 'captured_at': CAPTURED,
            },
            'odds': [{
                'file': 'odds-30003.json',
                'sha256': 'f' * 64,  # triggers NATIVE_SOURCE_HASH_MISMATCH
                'url': 'https://v3.football.api-sports.io/odds?fixture=30003',
                'requested_at': REQUESTED,
                'captured_at': CAPTURED,
            }],
        })

        fx_file = self.root / 'failed_archive_fixtures.json'
        write_json(fx_file, {'fixtures': [f1, f2, f3]})
        report = audit(data_root=self.root, fixture_paths=[fx_file], include_details=True)

        self.assertEqual(report['status'], 'OK')
        cohort = report['cohorts']['fixture_files']
        retained_sm = cohort['modes']['retained_at_cutoff']['all']['score_markets']
        self.assertEqual(retained_sm['btts']['requested'], 3)
        self.assertEqual(retained_sm['btts']['available'], 0)
        self.assertEqual(retained_sm['btts']['missing_receipt'], 3)
        self.assertEqual(retained_sm['btts']['not_requested'], 0)
        self.assertEqual(retained_sm['btts']['reasons'], {'MISSING_RECEIPT': 3})

        self.assertEqual(retained_sm['alternate_totals']['requested'], 2)
        self.assertEqual(retained_sm['alternate_totals']['missing_receipt'], 2)
        self.assertEqual(retained_sm['alternate_totals']['not_requested'], 1)
        self.assertEqual(retained_sm['alternate_totals']['reasons'], {'MISSING_RECEIPT': 2, 'NOT_REQUESTED': 1})

        self.assertEqual(retained_sm['correct_score']['requested'], 1)
        self.assertEqual(retained_sm['correct_score']['missing_receipt'], 1)
        self.assertEqual(retained_sm['correct_score']['not_requested'], 2)
        self.assertEqual(retained_sm['correct_score']['reasons'], {'MISSING_RECEIPT': 1, 'NOT_REQUESTED': 2})

        # Mode isolation: attached mode has no attached failed receipts, so remains NOT_REQUESTED
        attached_sm = cohort['modes']['attached']['all']['score_markets']
        for key in ('btts', 'alternate_totals', 'correct_score'):
            self.assertEqual(attached_sm[key]['requested'], 0)
            self.assertEqual(attached_sm[key]['not_requested'], 3)

        # Fixture-level details verify requested=True and reason='MISSING_RECEIPT'
        by_id = {row['match_id']: row['modes']['retained_at_cutoff']['score_markets'] for row in cohort['fixtures']}
        for mid in (f1['match_id'], f2['match_id']):
            self.assertTrue(by_id[mid]['btts']['requested'])
            self.assertEqual(by_id[mid]['btts']['reason'], 'MISSING_RECEIPT')
            self.assertTrue(by_id[mid]['alternate_totals']['requested'])
            self.assertEqual(by_id[mid]['alternate_totals']['reason'], 'MISSING_RECEIPT')
        self.assertTrue(by_id[f3['match_id']]['correct_score']['requested'])
        self.assertEqual(by_id[f3['match_id']]['correct_score']['reason'], 'MISSING_RECEIPT')
        self.assertTrue(by_id[f3['match_id']]['btts']['requested'])
        self.assertEqual(by_id[f3['match_id']]['btts']['reason'], 'MISSING_RECEIPT')


if __name__ == '__main__':
    unittest.main()
