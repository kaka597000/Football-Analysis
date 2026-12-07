"""Source-backed market attachment and missing-quote regressions."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from runtime.automation.infer_market_snapshot import build as build_infer_channel
from runtime.automation.market_bridge import attach_market_bundle, attach_total_quote
from runtime.automation.market_snapshot import build as build_odds_channel
from runtime.prediction_service import run as run_prediction
from runtime.quote_contract import digest, quote_time_authenticity, snapshot


class MarketBridgeTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime.now(timezone.utc)
        self.cutoff = self.now - timedelta(seconds=2)
        self.fixture = {'match_id': 'espn:1', 'cohort': 'eng.1', 'stage': 'regular',
                        'home': 'espn:10', 'away': 'espn:20',
                        'kickoff_at': (self.now + timedelta(hours=3)).isoformat(),
                        'cutoff_at': self.now.isoformat()}

    def channel(self, root, *, provider='provider-a', bookmaker='book-a', line=2.5,
                quote_age=10, target_changes=None, extra_rows=()):
        root.mkdir(parents=True)
        identity = root/'identity.json'; identity.write_text('{"source":"synthetic identity"}')
        odds = root/'odds.json'; odds.write_text('{"source":"synthetic full market"}')
        evidence = {'file': odds.name, 'sha256': hashlib.sha256(odds.read_bytes()).hexdigest(),
                    'url': 'https://example.org/odds', 'query_time': self.cutoff.isoformat(),
                    'identity_verified': True}
        row = {'provider': provider, 'cohort': 'eng.1', 'match_id': 'espn:1',
               'entity_id': 'espn:10', 'field': 'market_quote', 'period': 'regulation_90',
               'observed_at': self.cutoff.isoformat(), 'event_kickoff_at': self.fixture['kickoff_at'],
               'evidence': evidence,
               'identity_evidence': {'file': identity.name,
                   'sha256': hashlib.sha256(identity.read_bytes()).hexdigest(),
                   'url': 'https://example.org/identity', 'captured_at': self.cutoff.isoformat()},
               'value': {'bookmaker': bookmaker, 'market': 'totals', 'line': line,
                         'quoted_at': (self.now-timedelta(seconds=quote_age)).isoformat(),
                         'odds': {'over': 1.9, 'under': 2.0}}}
        rows = [row]
        for fields in extra_rows:
            other = deepcopy(row); other['value'].update(fields); rows.append(other)
        target = dict(self.fixture, home_id=self.fixture['home'], away_id=self.fixture['away'],
                      cutoff_at=self.cutoff.isoformat())
        snap = snapshot(rows, target, root, provider=provider, now=self.cutoff,
                        market_max_age_seconds=3600)
        if target_changes:
            snap['target'].update(target_changes)
            snap['snapshot_sha256'] = digest({k:v for k,v in snap.items() if k!='snapshot_sha256'})
        data = {'schema': 'WCPP-MARKET-CHANNEL-1', 'snapshots': [snap]}
        path = root/'market-channel.json'; path.write_text(json.dumps(data))
        return path, data

    def certified_channel(self, root, fixture, quote_at, prices, *, event_id='fixture-1', bookmaker='pinnacle'):
        root.mkdir()
        captured_at = quote_at + timedelta(seconds=5)
        frozen_at = captured_at + timedelta(seconds=2)
        identity = {
            'leagues': [{'slug': 'eng.1'}],
            'events': [{
                'id': '1', 'date': fixture['kickoff_at'],
                'season': {'slug': 'regular-season', 'type': {'id': '1'}},
                'status': {'type': {'state': 'pre', 'completed': False}},
                'competitions': [{'competitors': [
                    {'homeAway': 'home', 'team': {'id': '10', 'displayName': 'Home'}},
                    {'homeAway': 'away', 'team': {'id': '20', 'displayName': 'Away'}},
                ]}],
            }],
        }
        odds = [{
            'id': event_id, 'sport_key': 'soccer_epl', 'commence_time': fixture['kickoff_at'],
            'home_team': 'Home', 'away_team': 'Away',
            'bookmakers': [{'key': bookmaker, 'markets': [
                {'key': 'h2h', 'last_update': quote_at.isoformat(), 'outcomes': [
                    {'name': side.title(), 'price': price} for side, price in prices.items()
                ]},
                {'key': 'totals', 'last_update': quote_at.isoformat(), 'outcomes': [
                    {'name': 'Over', 'point': 2.5, 'price': 1.9},
                    {'name': 'Under', 'point': 2.5, 'price': 2.0},
                ]},
            ]}],
        }]
        metadata = []
        for name, payload, url in (
            ('odds.json', odds, 'https://api.the-odds-api.com/v4/sports/soccer_epl/odds'),
            ('identity.json', identity, 'https://site.api.espn.com/apis/site/v2/sports/soccer/eng.1/scoreboard'),
        ):
            raw = json.dumps(payload).encode()
            (root / name).write_bytes(raw)
            metadata.append({'file': name, 'sha256': hashlib.sha256(raw).hexdigest(), 'url': url,
                             'captured_at': captured_at.isoformat()})
        channel = build_odds_channel(root, *metadata, cutoff=frozen_at.isoformat(), now=frozen_at,
                                     competition='eng.1', market_max_age_seconds=3600)
        self.assertEqual(channel['verified_quote_count'], 2, channel['excluded'])
        (root / 'market-channel.json').write_text(json.dumps(channel), encoding='utf-8')
        return channel

    def alert_fixture(self):
        kickoff = self.now + timedelta(hours=2) - timedelta(seconds=10)
        fixture = dict(self.fixture, competition='eng.1', score_basis='regulation_90', kickoff_at=kickoff.isoformat())
        return fixture, kickoff

    def assert_same_live_prediction(self, baseline, with_history):
        for key in ('matrix', 'matrix_hash', 'consensus_matrix_sha256', 'kernel_matrix_sha256',
                    'primary', 'primary_probability', 'top3', 'wdl', 'wdl_probabilities',
                    'full_win_total', 'implied_means', 'formal_kpi_eligible', 'market_quality_tier',
                    'book_provenance', 'market_movement'):
            self.assertEqual(baseline[key], with_history[key], key)
        self.assertEqual(baseline['match_alerts']['high_scoring_alert'],
                         with_history['match_alerts']['high_scoring_alert'])

    def test_independent_earlier_freeze_supplies_only_verified_alert_history(self):
        fixture, kickoff = self.alert_fixture()
        fixture['source_evidence'] = {'notes': {'recorded': True}}
        first_quote = kickoff - timedelta(hours=12)
        last_quote = kickoff - timedelta(hours=2)
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            self.certified_channel(root / 'live', fixture, last_quote, {'home': 1.80, 'draw': 3.75, 'away': 4.80})
            live_only, _ = attach_market_bundle(fixture, root, now=self.now)
            self.assertEqual(live_only['source_evidence'], fixture['source_evidence'])
            origin_dir = root / 'earlier'
            origin = self.certified_channel(origin_dir, fixture, first_quote,
                                            {'home': 1.36, 'draw': 5.30, 'away': 9.50})
            attached, audit = attach_market_bundle(fixture, root, now=self.now)
            self.assertEqual(audit['attached_snapshot_count'], 2)
            for key in ('total_quote', 'market_snapshots', 'quote_source_evidence'):
                self.assertEqual(attached[key], live_only[key])
            self.assertEqual(attached['source_evidence']['notes'], fixture['source_evidence']['notes'])
            self.assertNotIn('alert_history_1x2', fixture['source_evidence'])
            history = attached['source_evidence']['alert_history_1x2']
            earlier, = history
            self.assertEqual(earlier['market'], '1x2')
            self.assertEqual(earlier['quoted_at'], first_quote.isoformat())
            self.assertEqual(earlier['origin_cutoff_at'], origin['snapshots'][0]['target']['cutoff_at'])
            self.assertEqual(earlier['origin_created_at'], origin['created_at'])
            self.assertEqual(earlier['origin_market_max_age_seconds'], 3600)
            self.assertEqual(earlier['origin_snapshot_sha256'], origin['snapshots'][0]['snapshot_sha256'])
            self.assertNotIn(earlier['source_sha256'], attached['quote_source_evidence'])
            for key, name in (('source_evidence', 'odds.json'), ('identity_evidence', 'identity.json')):
                proof = earlier[key]
                self.assertEqual(proof['payload'].encode(), (origin_dir / name).read_bytes())
                self.assertEqual(proof['sha256'], hashlib.sha256(proof['payload'].encode()).hexdigest())
            again, _ = attach_market_bundle(attached, root, now=self.now)
            self.assertEqual(again['source_evidence'], attached['source_evidence'])
            for name in ('odds.json', 'identity.json'):
                (origin_dir / name).unlink()

            baseline = run_prediction(live_only)
            result = run_prediction(attached)
            self.assertTrue(baseline['formal_kpi_eligible'])
            self.assert_same_live_prediction(baseline, result)
            baseline_upset = baseline['match_alerts']['upset_alert']
            with_drift = result['match_alerts']['upset_alert']
            self.assertIsNone(baseline_upset['signals_detail']['favorite_drift_change'])
            self.assertLess(with_drift['signals_detail']['favorite_drift_change'], -0.04)
            self.assertIn('FAVORITE_DRIFT_MOVEMENT', with_drift['triggered_signals'])

    def test_ineligible_original_capture_never_becomes_alert_history(self):
        rejected = ('outside_24h', 'policy', 'late_identity', 'late_capture', 'late_creation',
                    'after_target', 'tampered', 'changed_price', 'different_event', 'different_book',
                    'proxy', 'clock_conflict', 'unsafe_raw')
        fixture, kickoff = self.alert_fixture()
        for case in rejected:
            with self.subTest(case=case), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                self.certified_channel(root / 'live', fixture, kickoff - timedelta(hours=2),
                                       {'home': 1.80, 'draw': 3.75, 'away': 4.80})
                live_only, _ = attach_market_bundle(fixture, root, now=self.now)
                prior = root / 'earlier'
                channel = self.certified_channel(
                    prior, fixture, kickoff - timedelta(hours=27 if case == 'outside_24h' else 12),
                    {'home': 1.36, 'draw': 5.30, 'away': 9.50},
                    event_id='wrong-event' if case == 'different_event' else 'fixture-1',
                    bookmaker='bet365' if case == 'different_book' else 'pinnacle',
                )
                saved = channel['snapshots'][0]
                if case == 'policy':
                    saved['policy']['market_max_age_seconds'] = 1
                elif case in ('late_identity', 'late_capture'):
                    late = (self.now - timedelta(hours=9)).isoformat()
                    for row in saved['observations']:
                        if case == 'late_identity':
                            row['identity_evidence']['captured_at'] = late
                        else:
                            row['observed_at'] = late
                            row['evidence']['query_time'] = late
                elif case in ('late_creation', 'after_target'):
                    late = self.now + timedelta(seconds=1 if case == 'after_target' else -1)
                    channel['created_at'] = saved['created_at'] = late.isoformat()
                elif case == 'tampered':
                    (prior / 'odds.json').write_text('[]', encoding='utf-8')
                elif case == 'changed_price':
                    h2h = next(row for row in saved['observations'] if row['value']['market'] == 'h2h')
                    h2h['value']['odds']['home'] = 1.40
                elif case == 'proxy':
                    channel['quote_time_inferred_from_capture'] = True
                elif case == 'clock_conflict':
                    for row in saved['observations']:
                        row['evidence']['captured_at'] = self.now.isoformat()
                elif case == 'unsafe_raw':
                    path = prior / 'odds.json'
                    payload = json.loads(path.read_bytes())
                    payload[0]['token'] = 'synthetic-not-a-credential'
                    path.write_text(json.dumps(payload), encoding='utf-8')
                    for row in saved['observations']:
                        row['evidence']['sha256'] = hashlib.sha256(path.read_bytes()).hexdigest()
                saved['snapshot_sha256'] = digest({k: v for k, v in saved.items() if k != 'snapshot_sha256'})
                (prior / 'market-channel.json').write_text(json.dumps(channel), encoding='utf-8')
                attached, _ = attach_market_bundle(fixture, root, now=self.now)
                self.assertNotIn('source_evidence', attached)
                for key in ('total_quote', 'market_snapshots', 'quote_source_evidence'):
                    self.assertEqual(attached[key], live_only[key])

    def test_infer_history_retains_independent_provider_event_evidence(self):
        fixture, kickoff = self.alert_fixture()
        fixture.update(competition='uefa.nations', cohort='uefa.nations:A:league-phase', stage='league-phase')
        board = {'leagues': [{'slug': 'uefa.nations'}], 'events': [{
            'id': '1', 'date': fixture['kickoff_at'], 'season': {'slug': 'league-phase', 'type': {'id': '1'}},
            'status': {'type': {'state': 'pre', 'completed': False}}, 'competitions': [
                {'group': {'name': 'Group A1'}, 'competitors': [
                    {'homeAway': side, 'team': {'id': number, 'displayName': side.title()}}
                    for side, number in (('home', '10'), ('away', '20'))
                ]},
            ],
        }]}
        provider_events = {'data': [{
            'id': 'evt_SYNTHETIC', 'sport': 'football', 'league': {'id': 'lg_BEJAVP29', 'name': 'UEFANLA'},
            'home_team': {'id': 'tm_HOME', 'name': 'Home'}, 'away_team': {'id': 'tm_AWAY', 'name': 'Away'},
            'scheduled_at': fixture['kickoff_at'], 'status': 'scheduled',
        }], 'page': {'next_cursor': None}}
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            for name, hours, home in (('earlier', 12, 1.40), ('live', 2, 1.80)):
                channel_dir = root / name
                channel_dir.mkdir()
                quote_at = kickoff - timedelta(hours=hours)
                capture_at = quote_at + timedelta(seconds=5)
                frozen_at = capture_at + timedelta(seconds=2)
                odds = {'event_id': 'evt_SYNTHETIC', 'stale': False, 'odds': [{
                    'bookmaker': 'pinnacle', 'market_type': 'h2h', 'period': 'full_time',
                    'prices': {'home': home, 'draw': 3.75, 'away': 4.80}, 'format': 'decimal',
                    'status': 'open', 'as_of': quote_at.isoformat(),
                }]}
                metadata = []
                for source, payload, url in (
                    ('events.json', provider_events, 'https://api.infersports.dev/v1/events'),
                    ('odds.json', odds, 'https://api.infersports.dev/v1/events/evt_SYNTHETIC/odds'),
                    ('identity.json', board, 'https://site.api.espn.com/apis/site/v2/sports/soccer/uefa.nations/scoreboard'),
                ):
                    raw = json.dumps(payload).encode()
                    (channel_dir / source).write_bytes(raw)
                    metadata.append({'file': source, 'sha256': hashlib.sha256(raw).hexdigest(),
                                     'url': url, 'captured_at': capture_at.isoformat()})
                events, odds, identity = metadata
                channel = build_infer_channel(channel_dir, events, [odds], identity, cutoff=frozen_at.isoformat(),
                                              now=frozen_at, fixtures=[fixture])
                self.assertEqual(channel['verified_quote_count'], 1, channel['excluded'])
                (channel_dir / 'market-channel.json').write_text(json.dumps(channel), encoding='utf-8')

            attached, _ = attach_market_bundle(fixture, root, now=self.now)
            earlier, = attached['source_evidence']['alert_history_1x2']
            proof = earlier['provider_event_evidence']
            self.assertEqual(json.loads(proof['payload']), provider_events)
            self.assertEqual(proof['sha256'], hashlib.sha256(proof['payload'].encode()).hexdigest())
            self.assertTrue(quote_time_authenticity(fixture, earlier)['authentic'])
            del earlier['provider_event_evidence']
            self.assertFalse(quote_time_authenticity(fixture, earlier)['authentic'])

    def test_bad_alert_history_cannot_veto_a_live_quote_or_change_other_diagnostics(self):
        fixture, kickoff = self.alert_fixture()
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            self.certified_channel(root / 'live', fixture, kickoff - timedelta(hours=2),
                                   {'home': 1.80, 'draw': 3.75, 'away': 4.80})
            live, _ = attach_market_bundle(fixture, root, now=self.now)
            baseline = run_prediction(live)
            self.assertTrue(baseline['formal_kpi_eligible'])
            suspect = deepcopy(live)
            late = (self.now + timedelta(seconds=1)).isoformat()
            bogus = dict(live['market_snapshots'][0], quote_time_basis='capture_time_proxy',
                         quoted_at=late, query_time=late)
            suspect['source_evidence'] = {'alert_history_1x2': [None, bogus]}
            result = run_prediction(suspect)
            self.assert_same_live_prediction(baseline, result)
            self.assertEqual(baseline['match_alerts']['upset_alert'], result['match_alerts']['upset_alert'])

            suspect['market_snapshots'][0]['quote_time_basis'] = 'capture_time_proxy'
            live_proxy = run_prediction(suspect)
            self.assertFalse(live_proxy['formal_kpi_eligible'])
            self.assertIn('PROXY_OR_UNVERIFIED_QUOTE_TIME_BASIS', live_proxy['formal_kpi_ineligible_reasons'])

    def test_valid_source_quote_is_attached_without_mutating_original(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, source = self.channel(Path(tmp)/'one')
            before = deepcopy(self.fixture)
            result, audit = attach_total_quote(self.fixture, tmp, now=self.now)
            self.assertEqual(audit['status'], 'ATTACHED')
            self.assertEqual(self.fixture, before)
            quote = result['total_quote']; row = source['snapshots'][0]['observations'][0]
            self.assertEqual(quote['quoted_at'], row['value']['quoted_at'])
            self.assertEqual(quote['query_time'], row['observed_at'])
            self.assertEqual(quote['source_sha256'], row['evidence']['sha256'])
            self.assertEqual(quote['line'], 2.5)
            self.assertFalse(audit['first_freeze_backfilled'])

    def test_certified_bridge_keeps_original_response_for_portable_formal_eligibility(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'channel'
            prices = {'home': 2.1, 'draw': 3.4, 'away': 3.8}
            path, channel = self.channel(root, provider='the-odds-api', bookmaker='pinnacle', extra_rows=(
                {'market': 'h2h', 'line': None, 'odds': prices},
            ))
            snap = channel['snapshots'][0]
            stamp = snap['observations'][0]['value']['quoted_at']
            board_raw = json.dumps({
                'leagues': [{'slug': 'eng.1'}],
                'events': [{
                    'id': '1',
                    'date': self.fixture['kickoff_at'],
                    'competitions': [{
                        'competitors': [
                            {'homeAway': 'home', 'team': {'id': '10', 'displayName': 'Home'}},
                            {'homeAway': 'away', 'team': {'id': '20', 'displayName': 'Away'}},
                        ],
                    }],
                }],
            })
            (root / 'identity.json').write_bytes(board_raw.encode())
            board_sha = hashlib.sha256(board_raw.encode()).hexdigest()
            raw = json.dumps([{
                'id': 'fixture-1',
                'sport_key': 'soccer_epl',
                'commence_time': self.fixture['kickoff_at'],
                'home_team': 'Home',
                'away_team': 'Away',
                'bookmakers': [
                    {'key': 'pinnacle', 'markets': [
                        {'key': 'totals', 'last_update': stamp, 'outcomes': [
                            {'name': 'Over', 'point': 2.5, 'price': 1.9}, {'name': 'Under', 'point': 2.5, 'price': 2.0},
                        ]},
                        {'key': 'h2h', 'last_update': stamp, 'outcomes': [
                            {'name': name, 'price': prices[side]}
                            for side, name in (('home', 'Home'), ('draw', 'Draw'), ('away', 'Away'))
                        ]},
                    ]},
                ],
            }])
            (root / 'odds.json').write_bytes(raw.encode())
            checksum = hashlib.sha256(raw.encode()).hexdigest()
            for row in snap['observations']:
                row['provider_match_id'] = 'fixture-1'
                row['value']['quote_time_basis'] = 'provider_last_update'
                row['identity_evidence']['sha256'] = board_sha
                row['identity_evidence']['url'] = 'https://site.api.espn.com/apis/site/v2/sports/soccer/eng.1/scoreboard'
                row['evidence'].update(url='https://api.the-odds-api.com/v4/sports/soccer_epl/odds', sha256=checksum)
            snap['snapshot_sha256'] = digest({k: v for k, v in snap.items() if k != 'snapshot_sha256'})
            path.write_text(json.dumps(channel), encoding='utf-8')

            attached, _ = attach_market_bundle(self.fixture, tmp, now=self.now)
            self.assertEqual(attached['quote_source_evidence'][checksum], {'payload': raw})
            self.assertEqual(attached['quote_source_evidence'][board_sha], {
                'payload': board_raw, 'sha256': board_sha, 'captured_at': self.cutoff.isoformat(),
                'url': 'https://site.api.espn.com/apis/site/v2/sports/soccer/eng.1/scoreboard',
            })
            (root / 'odds.json').unlink()
            (root / 'identity.json').unlink()
            self.assertTrue(run_prediction(dict(attached, score_basis='regulation_90'))['formal_kpi_eligible'])

    def test_identity_stage_cohort_sides_and_kickoff_must_match(self):
        for change in [{'stage': 'playoffs'}, {'cohort': 'esp.1'}, {'home_id': 'espn:20'},
                       {'away_id': 'espn:30'}, {'match_id': 'espn:99'},
                       {'kickoff_at': (self.now+timedelta(hours=4)).isoformat()},
                       {'stage': None}]:
            with self.subTest(change=change), tempfile.TemporaryDirectory() as tmp:
                self.channel(Path(tmp)/'one', target_changes=change)
                result, audit = attach_total_quote(self.fixture, tmp, now=self.now)
                self.assertNotIn('total_quote', result)
                self.assertEqual(audit['excluded']['FIXTURE_IDENTITY_OR_STAGE_MISMATCH'], 1)

    def test_tampered_snapshot_or_raw_identity_or_odds_is_not_accepted(self):
        for name in ('market-channel.json', 'identity.json', 'odds.json'):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)/'one'; path, data = self.channel(root)
                if name == 'market-channel.json':
                    data['snapshots'][0]['observations'][0]['value']['line'] = 3.5
                    path.write_text(json.dumps(data))
                else:
                    (root/name).write_text('{"changed":true}')
                result, audit = attach_total_quote(self.fixture, tmp, now=self.now)
                self.assertNotIn('total_quote', result)
                self.assertGreater(audit['excluded']['INVALID_SNAPSHOT_OR_SOURCE_EVIDENCE'], 0)

    def test_stale_or_after_cutoff_does_not_supply_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.channel(Path(tmp)/'one', quote_age=3599)
            future = dict(self.fixture, cutoff_at=(self.now+timedelta(seconds=5)).isoformat())
            result, audit = attach_total_quote(future, tmp, now=self.now+timedelta(seconds=5))
            self.assertNotIn('total_quote', result)
            self.assertEqual(audit['excluded']['stale_current_evidence'], 1)
        with tempfile.TemporaryDirectory() as tmp:
            self.channel(Path(tmp)/'one')
            earlier = dict(self.fixture, cutoff_at=(self.cutoff-timedelta(seconds=1)).isoformat())
            result, audit = attach_total_quote(earlier, tmp, now=self.now)
            self.assertNotIn('total_quote', result)

    def test_infer_requires_retained_provider_event_identity(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.channel(Path(tmp)/'one', provider='infersports')
            result, audit = attach_total_quote(self.fixture, tmp, now=self.now)
            self.assertNotIn('total_quote', result)
            self.assertEqual(audit['excluded']['INVALID_SNAPSHOT_OR_SOURCE_EVIDENCE'], 1)

    def test_replay_labels_and_late_alias_reviews_yield_to_available_live_quote(self):
        for kind, reason in (
            ('channel', 'RETROSPECTIVE_IDENTITY_REPLAY'), ('snapshot', 'RETROSPECTIVE_IDENTITY_REPLAY'),
            ('alias', 'ALIAS_REVIEW_AFTER_CUTOFF'), ('aliases', 'ALIAS_REVIEW_AFTER_CUTOFF'),
            ('legacy-capture', 'REPLAY_ONLY_CAPTURE_TIME')
        ):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as tmp:
                path, data = self.channel(Path(tmp)/'prior', provider='preferred')
                snap = data['snapshots'][0]
                row = snap['observations'][0]
                late = {'reviewed_at': (self.now + timedelta(minutes=1)).isoformat()}
                if kind == 'channel':
                    data['retrospective_identity_replay'] = True
                elif kind == 'snapshot':
                    snap['claims']['retrospective_identity_replay'] = True
                elif kind == 'alias':
                    row['identity_alias_review'] = late
                elif kind == 'aliases':
                    row['identity_alias_reviews'] = [late]
                else:
                    row['identity_evidence']['capture_time_basis'] = 'legacy_query_time_proxy_REPLAY_ONLY'
                snap['snapshot_sha256'] = digest({k:v for k,v in snap.items() if k != 'snapshot_sha256'})
                path.write_text(json.dumps(data))
                self.channel(Path(tmp)/'live', provider='other', line=3.)
                fixture, audit = attach_total_quote(self.fixture, tmp, provider_order=['preferred'], now=self.now)
                self.assertEqual(fixture['total_quote']['provider'], 'other')
                self.assertEqual(audit['excluded'][reason], 1)

    def test_provider_events_source_hash_time_and_path_are_rechecked(self):
        for provider in ('infersports', 'provider-a'):
            for problem in ('valid', 'tampered', 'late', 'outside'):
                with self.subTest(provider=provider, problem=problem), tempfile.TemporaryDirectory() as tmp:
                    root=Path(tmp)/'one';path, data=self.channel(root, provider=provider)
                    events=root/'events.json';events.write_text('{"event_id":"one","teams":[10,20]}')
                    metadata={'file':events.name,'sha256':hashlib.sha256(events.read_bytes()).hexdigest(),
                              'url':'https://example.org/events','captured_at':self.cutoff.isoformat()}
                    if problem == 'late':
                        metadata['captured_at']=(self.now+timedelta(seconds=1)).isoformat()
                    elif problem == 'outside':
                        outside=Path(tmp)/'outside.json';outside.write_bytes(events.read_bytes())
                        metadata['file']='../outside.json'
                    saved=data['snapshots'][0]
                    saved['observations'][0]['provider_event_evidence']=metadata
                    saved['snapshot_sha256']=digest({k:v for k,v in saved.items() if k!='snapshot_sha256'})
                    path.write_text(json.dumps(data))
                    if problem == 'tampered':
                        events.write_text('{"event_id":"one","teams":[999,888]}')
                    result,audit=attach_total_quote(self.fixture,tmp,now=self.now)
                    if problem == 'valid':
                        self.assertEqual(result['total_quote']['provider'],provider)
                    else:
                        self.assertNotIn('total_quote',result)
                        self.assertEqual(audit['excluded']['INVALID_SNAPSHOT_OR_SOURCE_EVIDENCE'],1)

    def test_fallback_preserves_valid_provider_after_broken_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp)/'bad'; self.channel(bad, provider='preferred')
            (bad/'odds.json').write_text('tampered')
            self.channel(Path(tmp)/'good', provider='fallback')
            result, audit = attach_total_quote(self.fixture, tmp, provider_order=['preferred','fallback'], now=self.now)
            self.assertEqual(result['total_quote']['provider'], 'fallback')
            self.assertEqual(audit['eligible_provider_books'], 1)

    def test_ambiguous_latest_line_or_price_does_not_choose_using_prediction(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.channel(Path(tmp)/'ambiguous', extra_rows=[{'line':3.0}])
            result, audit = attach_total_quote(self.fixture, tmp, now=self.now)
            self.assertNotIn('total_quote', result)
            self.assertEqual(audit['excluded']['AMBIGUOUS_LATEST_BOOK_LINE_OR_PRICE'], 1)

    def test_explicit_provider_and_book_priority_is_reproducible(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.channel(Path(tmp)/'a', provider='a', bookmaker='a')
            self.channel(Path(tmp)/'b', provider='b', bookmaker='a', line=3.0)
            self.channel(Path(tmp)/'c', provider='b', bookmaker='b', line=3.5)
            result, _ = attach_total_quote(self.fixture, tmp, provider_order=['b','a'],
                                            bookmaker_order=['b','a'], now=self.now)
            self.assertEqual(result['total_quote']['provider'], 'b')
            self.assertEqual(result['total_quote']['bookmaker'], 'b')
            self.assertEqual(result['total_quote']['line'], 3.5)

    def test_no_source_keeps_fixture_and_explicit_missing_reason(self):
        with tempfile.TemporaryDirectory() as tmp:
            result, audit = attach_total_quote(self.fixture, tmp, now=self.now)
            self.assertNotIn('total_quote', result)
            self.assertEqual(result['match_id'], self.fixture['match_id'])
            self.assertEqual(audit['status'], 'NO_ELIGIBLE_RETAINED_TOTAL_QUOTE')

    def test_multi_book_bundle_reaches_tier1_sharp_consensus_end_to_end(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'multi'
            root.mkdir(parents=True)
            identity = root / 'identity.json'
            identity.write_text('{"source":"synthetic identity"}', encoding='utf-8')
            odds = root / 'odds.json'
            odds.write_text('{"source":"synthetic multi-book market"}', encoding='utf-8')
            evidence = {
                'file': odds.name,
                'sha256': hashlib.sha256(odds.read_bytes()).hexdigest(),
                'url': 'https://api.the-odds-api.com/v4/sports/soccer_epl/odds',
                'query_time': self.cutoff.isoformat(),
                'identity_verified': True,
            }
            id_ev = {
                'file': identity.name,
                'sha256': hashlib.sha256(identity.read_bytes()).hexdigest(),
                'url': 'https://site.api.espn.com/apis/site/v2/sports/soccer/eng.1/scoreboard',
                'captured_at': self.cutoff.isoformat(),
            }
            base_row = {
                'provider': 'the-odds-api',
                'cohort': 'eng.1',
                'match_id': 'espn:1',
                'provider_match_id': 'evt-tier1-001',
                'entity_id': 'espn:10',
                'field': 'market_quote',
                'period': 'regulation_90',
                'observed_at': self.cutoff.isoformat(),
                'event_kickoff_at': self.fixture['kickoff_at'],
                'evidence': evidence,
                'identity_evidence': id_ev,
            }
            fresh_ts = (self.now - timedelta(minutes=5)).isoformat()
            stale_ts = (self.now - timedelta(minutes=75)).isoformat()
            rows = [
                # Pinnacle fresh 1X2 (overround ~1.025 <= 1.05) + totals 2.5
                dict(base_row, value={'bookmaker': 'pinnacle', 'market': 'h2h', 'quoted_at': fresh_ts,
                                      'odds': {'home': 2.05, 'draw': 3.55, 'away': 3.90}}),
                dict(base_row, value={'bookmaker': 'pinnacle', 'market': 'totals', 'line': 2.5, 'quoted_at': fresh_ts,
                                      'odds': {'over': 1.92, 'under': 1.98}}),
                # Betfair Exchange EU key fresh 1X2 + totals 2.5
                dict(base_row, value={'bookmaker': 'betfair_ex_eu', 'market': 'h2h', 'quoted_at': fresh_ts,
                                      'odds': {'home': 2.08, 'draw': 3.60, 'away': 3.85}}),
                dict(base_row, value={'bookmaker': 'betfair_ex_eu', 'market': 'totals', 'line': 2.5, 'quoted_at': fresh_ts,
                                      'odds': {'over': 1.94, 'under': 1.96}}),
                # Bet365 fresh 1X2, but totals on mismatched line 3.0 -> 1X2 kept, totals rejected
                dict(base_row, value={'bookmaker': 'bet365', 'market': 'h2h', 'quoted_at': fresh_ts,
                                      'odds': {'home': 2.00, 'draw': 3.50, 'away': 3.80}}),
                dict(base_row, value={'bookmaker': 'bet365', 'market': 'totals', 'line': 3.0, 'quoted_at': fresh_ts,
                                      'odds': {'over': 2.40, 'under': 1.60}}),
                # Stale sharp/soft book (>1h old) -> rejected without dropping fresh books
                dict(base_row, value={'bookmaker': 'draftkings', 'market': 'h2h', 'quoted_at': stale_ts,
                                      'odds': {'home': 1.95, 'draw': 3.40, 'away': 3.75}}),
            ]
            target = dict(self.fixture, home_id=self.fixture['home'], away_id=self.fixture['away'],
                          cutoff_at=self.cutoff.isoformat())
            snap = snapshot(rows, target, root, provider='the-odds-api', now=self.cutoff,
                            market_max_age_seconds=3600)
            # Re-inject stale row into snapshot only via cutoff advance to test bridge-level age isolation
            channel = {'schema': 'WCPP-MARKET-CHANNEL-1', 'snapshots': [snap]}
            (root / 'market-channel.json').write_text(json.dumps(channel), encoding='utf-8')

            attached, audit = attach_market_bundle(self.fixture, tmp, now=self.now)
            self.assertEqual(audit['status'], 'ATTACHED')
            self.assertEqual(attached['total_quote']['bookmaker'], 'pinnacle')
            self.assertEqual(audit['expected_market_quality_tier'], 'tier1_sharp_consensus')
            self.assertEqual(audit['sharp_book_count'], 3)
            self.assertEqual(audit['tier1_gap_reasons'], [])
            self.assertIn('betfair exchange', audit['attached_1x2_books'])
            self.assertIn('pinnacle', audit['attached_1x2_books'])
            self.assertIn('bet365', audit['attached_1x2_books'])
            self.assertEqual(audit['attached_total_books'], ['betfair exchange', 'pinnacle'])
            self.assertEqual(audit['excluded']['TOTAL_LINE_MISMATCH_WITH_PRIMARY'], 1)
            self.assertTrue(any(r['reason'] == 'TOTAL_LINE_MISMATCH_WITH_PRIMARY' for r in audit['rejected_quotes']))
            self.assertEqual(len(attached['market_snapshots']), 5)  # 3x 1x2 + 2x totals(2.5)

            # End-to-end into WCPP-SHARP-KERNEL-1 must classify as Tier 1!
            pred = run_prediction(attached)
            self.assertEqual(pred['status'], 'AVAILABLE')
            self.assertEqual(pred['market_quality_tier'], 'tier1_sharp_consensus')
            self.assertEqual(pred['sharp_book_count'], 3)
            self.assertLessEqual(pred['h2h_overround'], 1.05)

    def test_single_soft_book_bundle_reports_tier1_gap_reasons(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'soft'
            self.channel(
                root,
                provider='espn',
                bookmaker='draftkings',
                line=2.5,
                extra_rows=[{'market': 'h2h', 'line': None, 'odds': {'home': 2.00, 'draw': 3.25, 'away': 3.60}}],
            )
            attached, audit = attach_market_bundle(self.fixture, tmp, now=self.now)
            self.assertEqual(audit['status'], 'ATTACHED')
            self.assertEqual(audit['expected_market_quality_tier'], 'tier2_standard')
            self.assertIn('INSUFFICIENT_SHARP_BOOKS', audit['tier1_gap_reasons'])
            self.assertIn('H2H_OVERROUND_ABOVE_1_05', audit['tier1_gap_reasons'])
            self.assertEqual(len(attached['market_snapshots']), 2)

    def test_bridge_cutoff_drops_only_stale_book_while_keeping_tier1_fresh_books(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'window'
            root.mkdir(parents=True)
            identity = root / 'identity.json'
            identity.write_text('{"source":"synthetic identity"}', encoding='utf-8')
            odds = root / 'odds.json'
            odds.write_text('{"source":"synthetic multi-book market"}', encoding='utf-8')
            snap_cutoff = self.cutoff - timedelta(minutes=20)
            evidence = {
                'file': odds.name,
                'sha256': hashlib.sha256(odds.read_bytes()).hexdigest(),
                'url': 'https://api.the-odds-api.com/v4/sports/soccer_epl/odds',
                'query_time': snap_cutoff.isoformat(),
                'identity_verified': True,
            }
            id_ev = {
                'file': identity.name,
                'sha256': hashlib.sha256(identity.read_bytes()).hexdigest(),
                'url': 'https://site.api.espn.com/apis/site/v2/sports/soccer/eng.1/scoreboard',
                'captured_at': snap_cutoff.isoformat(),
            }
            base_row = {
                'provider': 'the-odds-api',
                'cohort': 'eng.1',
                'match_id': 'espn:1',
                'provider_match_id': 'evt-window-001',
                'entity_id': 'espn:10',
                'field': 'market_quote',
                'period': 'regulation_90',
                'observed_at': snap_cutoff.isoformat(),
                'event_kickoff_at': self.fixture['kickoff_at'],
                'evidence': evidence,
                'identity_evidence': id_ev,
            }
            # At snap_cutoff (now - 20m): bet365 was 50m old -> by prediction cutoff (now), it is 70m old (>1h stale!)
            # Meanwhile pinnacle & betfair_ex_eu were 25m old at prediction cutoff (<=1h fresh!)
            expiring_ts = (self.now - timedelta(minutes=70)).isoformat()
            fresh_ts = (self.now - timedelta(minutes=25)).isoformat()
            rows = [
                dict(base_row, value={'bookmaker': 'pinnacle', 'market': 'h2h', 'quoted_at': fresh_ts,
                                      'odds': {'home': 2.05, 'draw': 3.55, 'away': 3.90}}),
                dict(base_row, value={'bookmaker': 'pinnacle', 'market': 'totals', 'line': 2.5, 'quoted_at': fresh_ts,
                                      'odds': {'over': 1.92, 'under': 1.98}}),
                dict(base_row, value={'bookmaker': 'betfair_ex_eu', 'market': 'h2h', 'quoted_at': fresh_ts,
                                      'odds': {'home': 2.08, 'draw': 3.60, 'away': 3.85}}),
                dict(base_row, value={'bookmaker': 'bet365', 'market': 'h2h', 'quoted_at': expiring_ts,
                                      'odds': {'home': 2.00, 'draw': 3.50, 'away': 3.80}}),
            ]
            target = dict(self.fixture, home_id=self.fixture['home'], away_id=self.fixture['away'],
                          cutoff_at=snap_cutoff.isoformat())
            snap = snapshot(rows, target, root, provider='the-odds-api', now=snap_cutoff,
                            market_max_age_seconds=3600)
            self.assertEqual(len(snap['observations']), 4)
            (root / 'market-channel.json').write_text(
                json.dumps({'schema': 'WCPP-MARKET-CHANNEL-1', 'snapshots': [snap]}),
                encoding='utf-8',
            )
            attached, audit = attach_market_bundle(self.fixture, tmp, now=self.now)
            self.assertEqual(audit['status'], 'ATTACHED')
            self.assertEqual(audit['expected_market_quality_tier'], 'tier1_sharp_consensus')
            self.assertEqual(audit['attached_1x2_books'], ['betfair exchange', 'pinnacle'])
            self.assertEqual(audit['excluded']['stale_current_evidence'], 1)
            self.assertTrue(any(
                r['bookmaker'] == 'bet365' and r['reason'] == 'STALE_OVER_WINDOW'
                for r in audit['rejected_quotes']
            ))


if __name__ == '__main__':
    unittest.main()
