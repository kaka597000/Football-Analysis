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
from runtime.research.verified_favorite_drift import _timed_identity_context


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

    def retained_metadata(self, root, name, payload, url, captured_at, changes):
        raw = json.dumps(payload).encode()
        (root / f'{name}.json').write_bytes(raw)
        return {
            'file': f'{name}.json', 'sha256': hashlib.sha256(raw).hexdigest(), 'url': url,
            'captured_at': captured_at.isoformat(),
            'query_time': captured_at.astimezone(timezone(timedelta(hours=8))).isoformat(),
            'requested_at': (captured_at - timedelta(seconds=3)).isoformat(),
            'request_started_at': (captured_at - timedelta(seconds=2)).isoformat(),
            **changes.get(name, {}),
        }

    def certified_channel(self, root, fixture, quote_at, prices, *, event_id='fixture-1', bookmaker='pinnacle',
                          bookmakers=None, extra_events=(), clock_changes=None, capture_delay_seconds=5, total_line=2.5):
        root.mkdir()
        captured_at = quote_at + timedelta(seconds=capture_delay_seconds)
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
        books = list(bookmakers) if bookmakers is not None else [bookmaker]
        odds = [{
            'id': event_id, 'sport_key': 'soccer_epl', 'commence_time': fixture['kickoff_at'],
            'home_team': 'Home', 'away_team': 'Away',
            'bookmakers': [{
                'key': bk, 'markets': [
                    {'key': 'h2h', 'last_update': quote_at.isoformat(), 'outcomes': [
                        {'name': side.title(), 'price': price} for side, price in prices.items()
                    ]},
                    {'key': 'totals', 'last_update': quote_at.isoformat(), 'outcomes': [
                        {'name': 'Over', 'point': total_line, 'price': 1.9},
                        {'name': 'Under', 'point': total_line, 'price': 2.0},
                    ]},
                ],
            } for bk in books],
        }, *extra_events]
        sources = (
            ('odds', odds, 'https://api.the-odds-api.com/v4/sports/soccer_epl/odds'),
            ('identity', identity, 'https://site.api.espn.com/apis/site/v2/sports/soccer/eng.1/scoreboard'),
        )
        metadata = [self.retained_metadata(root, name, payload, url, captured_at, clock_changes or {})
                    for name, payload, url in sources]
        channel = build_odds_channel(root, *metadata, cutoff=frozen_at.isoformat(), now=frozen_at,
                                     competition='eng.1', market_max_age_seconds=3600)
        self.assertEqual(channel['verified_quote_count'], 2 * len(books), channel['excluded'])
        (root / 'source-metadata.json').write_text(json.dumps(dict(zip(('odds', 'identity'), metadata))), encoding='utf-8')
        (root / 'market-channel.json').write_text(json.dumps(channel), encoding='utf-8')
        return channel

    def certified_infer_channel(self, root, fixture, quote_at, prices, *, clock_changes=None, total_line=2.5):
        root.mkdir()
        captured_at = quote_at + timedelta(seconds=5)
        frozen_at = captured_at + timedelta(seconds=2)
        identity = {'leagues': [{'slug': 'uefa.nations'}], 'events': [{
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
        odds = {'event_id': 'evt_SYNTHETIC', 'stale': False, 'odds': [
            {'bookmaker': 'pinnacle', 'market_type': 'h2h', 'period': 'full_time', 'prices': prices,
             'format': 'decimal', 'status': 'open', 'as_of': quote_at.isoformat()},
            {'bookmaker': 'pinnacle', 'market_type': 'totals', 'period': 'full_time', 'line': total_line,
             'prices': {'over': 1.9, 'under': 2.0}, 'format': 'decimal', 'status': 'open', 'as_of': quote_at.isoformat()},
        ]}
        events_meta, odds_meta, identity_meta = [
            self.retained_metadata(root, name, payload, url, captured_at, clock_changes or {})
            for name, payload, url in (
                ('events', provider_events, 'https://api.infersports.dev/v1/events'),
                ('odds', odds, 'https://api.infersports.dev/v1/events/evt_SYNTHETIC/odds'),
                ('identity', identity, 'https://site.api.espn.com/apis/site/v2/sports/soccer/uefa.nations/scoreboard'),
            )
        ]
        channel = build_infer_channel(root, events_meta, [odds_meta], identity_meta, cutoff=frozen_at.isoformat(),
                                      now=frozen_at, fixtures=[fixture])
        self.assertEqual(channel['verified_quote_count'], 2, channel['excluded'])
        (root / 'source-metadata.json').write_text(json.dumps({'identity': identity_meta, 'events': [events_meta],
                                                              'odds': [odds_meta]}), encoding='utf-8')
        (root / 'market-channel.json').write_text(json.dumps(channel), encoding='utf-8')
        return channel

    def alert_fixture(self):
        kickoff = self.now + timedelta(hours=2) - timedelta(seconds=10)
        fixture = dict(self.fixture, competition='eng.1', score_basis='regulation_90', kickoff_at=kickoff.isoformat())
        return fixture, kickoff

    def assert_same_live_prediction(self, baseline, with_history, *, compare_movement=True):
        for key in ('matrix', 'matrix_hash', 'consensus_matrix_sha256', 'kernel_matrix_sha256',
                    'primary', 'primary_probability', 'top3', 'wdl', 'wdl_probabilities',
                    'full_win_total', 'implied_means', 'formal_kpi_eligible', 'market_quality_tier',
                    'book_provenance'):
            self.assertEqual(baseline[key], with_history[key], key)
        if compare_movement:
            self.assertEqual(baseline['market_movement'], with_history['market_movement'])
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
            for inline_key in ('source_evidence', 'identity_evidence', 'provider_event_evidence'):
                self.assertNotIn(inline_key, earlier)
            evidence_pool = attached['source_evidence']['alert_history_evidence']
            for receipt_key, name in (('capture_receipt', 'odds.json'), ('identity_receipt', 'identity.json')):
                receipt = earlier[receipt_key]
                self.assertNotIn('payload', receipt)
                proof = evidence_pool[receipt['sha256']]
                self.assertEqual(proof['url'], receipt['url'])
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

    def test_multi_book_multi_round_alert_history_deduplicates_evidence_and_rejects_pool_conflict(self):
        fixture, kickoff = self.alert_fixture()
        books = [
            'pinnacle', 'betfair_ex_eu', 'bet365', 'marathonbet', 'williamhill', 'unibet_eu',
            'nordicbet', 'betsson', 'matchbook', 'tipico_de', 'coolbet', 'betclic_fr',
        ]
        # Pad each league response with unrelated matches so inline duplication would explode size.
        padding = [
            {
                'id': f'other-{idx}', 'sport_key': 'soccer_epl', 'commence_time': kickoff.isoformat(),
                'home_team': f'Club H{idx}', 'away_team': f'Club A{idx}',
                'bookmakers': [{'key': bk, 'markets': [
                    {'key': 'h2h', 'last_update': (kickoff - timedelta(hours=12)).isoformat(), 'outcomes': [
                        {'name': f'Club H{idx}', 'price': 2.1}, {'name': 'Draw', 'price': 3.4},
                        {'name': f'Club A{idx}', 'price': 3.6},
                    ]},
                ]} for bk in books],
            }
            for idx in range(20)
        ]
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            self.certified_channel(root / 'live', fixture, kickoff - timedelta(hours=2),
                                   {'home': 1.80, 'draw': 3.75, 'away': 4.80},
                                   bookmakers=books, extra_events=padding)
            live_only, _ = attach_market_bundle(fixture, root, now=self.now)
            self.certified_channel(root / 'early1', fixture, kickoff - timedelta(hours=14),
                                   {'home': 1.36, 'draw': 5.30, 'away': 9.50},
                                   bookmakers=books, extra_events=padding)
            self.certified_channel(root / 'early2', fixture, kickoff - timedelta(hours=6),
                                   {'home': 1.55, 'draw': 4.40, 'away': 6.40},
                                   bookmakers=books, extra_events=padding)

            attached, _ = attach_market_bundle(fixture, root, now=self.now)
            for key in ('total_quote', 'market_snapshots', 'quote_source_evidence'):
                self.assertEqual(attached[key], live_only[key], key)
            history = attached['source_evidence']['alert_history_1x2']
            pool = attached['source_evidence']['alert_history_evidence']
            self.assertEqual(len(history), 2 * len(books))
            # Only 2 unique historical odds payloads + 1 shared identity payload (3 entries, not 48).
            self.assertEqual(len(pool), 3)
            for row in history:
                for inline_key in ('source_evidence', 'identity_evidence', 'provider_event_evidence'):
                    self.assertNotIn(inline_key, row)
                self.assertIn(row['capture_receipt']['sha256'], pool)
                self.assertIn(row['identity_receipt']['sha256'], pool)
                self.assertNotIn('payload', row['capture_receipt'])
                self.assertNotIn('payload', row['identity_receipt'])
            dedup_bytes = len(json.dumps(attached).encode('utf-8'))
            naive_inline_bytes = sum(
                len(pool[row['capture_receipt']['sha256']]['payload'].encode('utf-8'))
                + len(pool[row['identity_receipt']['sha256']]['payload'].encode('utf-8'))
                for row in history
            )
            self.assertLess(dedup_bytes * 5, naive_inline_bytes)

            # Idempotent on repeated attach_market_bundle().
            again, _ = attach_market_bundle(attached, root, now=self.now)
            self.assertEqual(again['source_evidence'], attached['source_evidence'])

            # Conflicting pre-existing entry for the same sha skips conflicting historical rows fail-closed.
            conflict_sha = history[0]['capture_receipt']['sha256']
            poisoned_input = deepcopy(fixture)
            poisoned_input['source_evidence'] = {
                'alert_history_evidence': {
                    conflict_sha: {'sha256': conflict_sha, 'url': 'https://evil.example/odds', 'payload': '[]'},
                },
            }
            poisoned, _ = attach_market_bundle(poisoned_input, root, now=self.now)
            self.assertEqual(len(poisoned['source_evidence']['alert_history_1x2']), len(books))
            self.assertTrue(all(r['source_sha256'] != conflict_sha for r in poisoned['source_evidence']['alert_history_1x2']))
            self.assertEqual(poisoned['source_evidence']['alert_history_evidence'][conflict_sha]['payload'], '[]')

            for folder_name in ('early1', 'early2'):
                for fname in ('odds.json', 'identity.json'):
                    (root / folder_name / fname).unlink()
            baseline = run_prediction(live_only)
            result = run_prediction(attached)
            self.assert_same_live_prediction(baseline, result)
            alert = result['match_alerts']['upset_alert']
            self.assertLess(alert['signals_detail']['favorite_drift_change'], -0.04)
            self.assertIn('FAVORITE_DRIFT_MOVEMENT', alert['triggered_signals'])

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
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            for name, hours, home in (('earlier', 12, 1.40), ('live', 2, 1.80)):
                self.certified_infer_channel(root / name, fixture, kickoff - timedelta(hours=hours),
                                             {'home': home, 'draw': 3.75, 'away': 4.80})

            attached, _ = attach_market_bundle(fixture, root, now=self.now)
            earlier, = attached['source_evidence']['alert_history_1x2']
            pool = attached['source_evidence']['alert_history_evidence']
            self.assertNotIn('provider_event_evidence', earlier)
            receipt = earlier['provider_event_receipt']
            proof = pool[receipt['sha256']]
            self.assertEqual(proof['payload'].encode(), (root / 'earlier' / 'events.json').read_bytes())
            self.assertEqual(proof['sha256'], hashlib.sha256(proof['payload'].encode()).hexdigest())
            self.assertEqual(proof['url'], receipt['url'])
            with_drift = run_prediction(attached)['match_alerts']['upset_alert']
            self.assertIsNotNone(with_drift['signals_detail']['favorite_drift_change'])
            missing_receipt = deepcopy(attached)
            del missing_receipt['source_evidence']['alert_history_1x2'][0]['provider_event_receipt']
            self.assertIsNone(run_prediction(missing_receipt)['match_alerts']['upset_alert']['signals_detail']['favorite_drift_change'])
            # Legacy inline format still passes quote_time_authenticity directly.
            legacy_row = dict(earlier, source_evidence={**earlier['capture_receipt'], 'payload': pool[earlier['capture_receipt']['sha256']]['payload']},
                              identity_evidence={**earlier['identity_receipt'], 'payload': pool[earlier['identity_receipt']['sha256']]['payload']},
                              provider_event_evidence={**receipt, 'payload': proof['payload']})
            self.assertTrue(quote_time_authenticity(fixture, legacy_row)['authentic'])
            del legacy_row['provider_event_evidence']
            self.assertFalse(quote_time_authenticity(fixture, legacy_row)['authentic'])

    def test_infer_auxiliary_receipt_bytes_must_match_before_reusing_later_identity(self):
        fixture, kickoff = self.alert_fixture()
        fixture.update(competition='uefa.nations', cohort='uefa.nations:A:league-phase', stage='league-phase')
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            for name, hours, prices in (
                ('earlier', 12, {'home': 1.36, 'draw': 5.30, 'away': 9.50}),
                ('live', 2, {'home': 1.80, 'draw': 3.75, 'away': 4.80}),
            ):
                self.certified_infer_channel(root / name, fixture, kickoff - timedelta(hours=hours),
                                             prices, total_line=3.5)
            attached, _ = attach_market_bundle(fixture, root, now=self.now)
            baseline = run_prediction(attached)
            bad_payload = '{"data":[]}'
            bad_file = root / 'different.json'
            bad_file.write_bytes(bad_payload.encode())
            for key, receipt_key, filename in (
                ('identity_evidence', 'identity_receipt', 'identity.json'),
                ('provider_event_evidence', 'provider_event_receipt', 'events.json'),
            ):
                sample = deepcopy(attached)
                earlier, = sample['source_evidence']['alert_history_1x2']
                origin_receipt = earlier.pop(receipt_key)
                raw_entry = sample['source_evidence']['alert_history_evidence'].pop(origin_receipt['sha256'])
                proof = {**origin_receipt, 'payload': raw_entry['payload']}
                cached = sample['quote_source_evidence'][proof['sha256']]
                self.assertEqual(proof['payload'], cached['payload'])
                self.assertLess(datetime.fromisoformat(proof['captured_at']),
                                datetime.fromisoformat(cached['captured_at']))
                clock = {k: v for k, v in proof.items() if k != 'payload'}
                good_file = str(root / 'earlier' / filename)
                cases = (
                    ('no_early_receipt', None, False),
                    ('clock_only', clock, True),
                    ('valid_payload', proof, True),
                    ('valid_file', dict(clock, file=good_file), True),
                    ('wrong_payload', dict(clock, payload=bad_payload), False),
                    ('wrong_file', dict(clock, file=str(bad_file)), False),
                    ('conflicting_representations', dict(proof, file=str(bad_file)), False),
                    ('valid_nested_receipt', dict(clock, capture_receipt=proof), True),
                    ('wrong_nested_receipt', dict(clock, capture_receipt=dict(clock, payload=bad_payload)), False),
                )
                for name, receipt, valid in cases:
                    with self.subTest(source=key, receipt=name):
                        if receipt is None:
                            earlier.pop(receipt_key, None)
                        else:
                            earlier[receipt_key] = receipt
                        prediction = run_prediction(sample)
                        self.assert_same_live_prediction(baseline, prediction)
                        alert = prediction['match_alerts']['upset_alert']
                        self.assertEqual(alert['level'], 'high' if valid else 'none')
                        if valid:
                            self.assertAlmostEqual(alert['signals_detail']['favorite_drift_change'], -0.18106019022144249)
                        else:
                            self.assertIsNone(alert['signals_detail']['favorite_drift_change'])
                            self.assertIsNone(alert['signals_detail']['favorite_drift_evidence'])

    def test_identity_receipt_cannot_mask_conflicting_bytes_in_the_retained_response(self):
        payload = '{"data":[{"id":"evt_SYNTHETIC"}]}'
        sha = hashlib.sha256(payload.encode()).hexdigest()
        receipt = {'url': 'https://api.infersports.dev/v1/events', 'sha256': sha,
                   'captured_at': self.cutoff.isoformat(), 'payload': payload}
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'events.json'
            path.write_bytes(b'{"data":[]}')
            file_response = {'file': str(path), 'url': receipt['url'], 'sha256': sha}
            bad_nested = dict(receipt, payload='{"data":[]}')
            for name, raw in (
                ('untimed_file', file_response),
                ('timed_file_and_payload', dict(receipt, file=str(path))),
                ('nested_clock', dict(receipt, capture_receipt=bad_nested)),
            ):
                with self.subTest(raw=name), self.assertRaisesRegex(ValueError, 'checksum mismatch'):
                    _timed_identity_context({}, {'provider_event_receipt': receipt}, {sha: raw}, self.cutoff)
            path.write_bytes(payload.encode())
            _, item = _timed_identity_context({}, {'provider_event_receipt': receipt}, {sha: file_response}, self.cutoff)
            self.assertEqual(item['provider_event_evidence']['sha256'], sha)

    def test_original_capture_clocks_agree_between_directory_and_serialized_history(self):
        fixture, kickoff = self.alert_fixture()
        earlier_quote = kickoff - timedelta(hours=12)
        late_alias = (earlier_quote + timedelta(seconds=6)).isoformat()
        nations = dict(fixture, competition='uefa.nations', cohort='uefa.nations:A:league-phase', stage='league-phase')
        for build, match in ((self.certified_channel, fixture), (self.certified_infer_channel, nations)):
            variations = (None, ('odds', 'request_started_at'), ('odds', 'query_time'),
                          ('identity', 'request_started_at'))
            if build == self.certified_infer_channel:
                variations += (('events', 'request_started_at'),)
            else:
                variations += (('odds', 'requested_at'),)
            for variation in variations:
                with self.subTest(provider=build.__name__, variation=variation), tempfile.TemporaryDirectory() as folder:
                    root = Path(folder)
                    early_dir, live_dir = root / 'earlier', root / 'live'
                    changes = {variation[0]: {variation[1]: late_alias}} if variation else {}
                    origin = build(early_dir, match, earlier_quote, {'home': 1.36, 'draw': 5.30, 'away': 9.50},
                                   clock_changes=changes, total_line=3.0)
                    origin_time = origin['created_at']
                    early_input = dict(match, cutoff_at=origin_time)
                    early, _ = attach_market_bundle(early_input, early_dir, now=datetime.fromisoformat(origin_time))
                    early_row = next(row for row in early['market_snapshots'] if row['market'] == '1x2')
                    self.assertTrue(run_prediction(early)['formal_kpi_eligible'])

                    saved = origin['snapshots'][0]
                    upstream = next(row for row in saved['observations'] if row['value']['market'] == 'h2h')
                    saved_receipt = upstream['evidence']['capture_receipt']
                    self.assertEqual(saved_receipt['captured_at'], upstream['observed_at'])
                    self.assertTrue(saved_receipt['query_time'].endswith('+08:00') or variation == ('odds', 'query_time'))
                    self.assertTrue(saved_receipt['requested_at'])
                    self.assertTrue(saved_receipt['request_started_at'])
                    if variation:
                        field = {'odds': 'evidence', 'identity': 'identity_evidence', 'events': 'provider_event_evidence'}
                        metadata = upstream[field[variation[0]]]
                        self.assertEqual(metadata.get('capture_receipt', metadata)[variation[1]], late_alias)
                        self.assertIsNone(early_row['capture_receipt'])
                    else:
                        self.assertEqual(early_row['capture_receipt'], saved_receipt)
                        self.assertEqual(early_row['origin_channel_created_at'], origin_time)
                        self.assertEqual(early_row['origin_snapshot_sha256'], saved['snapshot_sha256'])
                        self.assertEqual(early_row['origin_market_max_age_seconds'], 3600)
                        self.assertEqual(set(early['quote_source_evidence'][early_row['source_sha256']]), {'payload'})

                    build(live_dir, match, kickoff - timedelta(hours=2), {'home': 1.80, 'draw': 3.75, 'away': 4.80})
                    clean, _ = attach_market_bundle(match, live_dir, now=self.now)
                    directory_path, _ = attach_market_bundle(match, root, now=self.now)
                    serialized = json.loads(json.dumps(early))
                    serialized['cutoff_at'] = match['cutoff_at']
                    reused, _ = attach_market_bundle(serialized, live_dir, now=self.now)
                    self.assertEqual(clean['total_quote'], reused['total_quote'])
                    self.assertEqual(clean['market_snapshots'], directory_path['market_snapshots'])
                    baseline = run_prediction(clean)
                    self.assertTrue(baseline['formal_kpi_eligible'])
                    details = []
                    for path, compare_movement in ((directory_path, True), (reused, False)):
                        output = run_prediction(path)
                        self.assert_same_live_prediction(baseline, output, compare_movement=compare_movement)
                        details.append(output['match_alerts']['upset_alert']['signals_detail'])
                    self.assertEqual(*details)
                    if variation:
                        self.assertIsNone(details[0]['favorite_drift_change'])
                        self.assertNotIn('source_evidence', directory_path)
                    else:
                        self.assertLess(details[0]['favorite_drift_change'], -0.04)
                        earlier, = directory_path['source_evidence']['alert_history_1x2']
                        for key in ('capture_receipt', 'identity_receipt', 'origin_channel_created_at'):
                            self.assertEqual(earlier[key], early_row[key])
                        aux_key = 'identity_receipt'
                        early_aux = early_row[aux_key]
                        last_row = next(row for row in clean['market_snapshots'] if row['market'] == '1x2')
                        self.assertEqual(early_aux['sha256'], last_row[aux_key]['sha256'])
                        self.assertNotEqual(early_aux['captured_at'], last_row[aux_key]['captured_at'])

    def test_channel_creation_after_latest_capture_prevents_reuse_as_earlier_history(self):
        fixture, kickoff = self.alert_fixture()
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            early_dir, live_dir = root / 'earlier', root / 'live'
            origin = self.certified_channel(early_dir, fixture, kickoff - timedelta(hours=2, minutes=15),
                                            {'home': 1.36, 'draw': 5.30, 'away': 9.50})
            after_live_capture = self.now - timedelta(seconds=1)
            origin['created_at'] = after_live_capture.isoformat()
            (early_dir / 'market-channel.json').write_text(json.dumps(origin), encoding='utf-8')
            early_fixture = dict(fixture, cutoff_at=origin['created_at'])
            early, _ = attach_market_bundle(early_fixture, early_dir, now=after_live_capture)
            normalized = json.loads(json.dumps(early))
            earlier, = [row for row in normalized['market_snapshots'] if row['market'] == '1x2']
            self.assertEqual(earlier['origin_channel_created_at'], after_live_capture.isoformat())
            self.assertEqual(earlier['origin_created_at'], origin['snapshots'][0]['created_at'])
            self.assertIsInstance(earlier['capture_receipt'], dict)
            self.certified_channel(live_dir, fixture, kickoff - timedelta(hours=2),
                                   {'home': 1.80, 'draw': 3.75, 'away': 4.80})
            directory, _ = attach_market_bundle(fixture, root, now=self.now)
            reused, _ = attach_market_bundle(dict(fixture, market_snapshots=[earlier],
                                                  quote_source_evidence=normalized['quote_source_evidence']),
                                             live_dir, now=self.now)
            self.assertNotIn('source_evidence', directory)
            for path in (directory, reused):
                output = run_prediction(path)
                self.assertTrue(output['formal_kpi_eligible'])
                self.assertIsNone(output['match_alerts']['upset_alert']['signals_detail']['favorite_drift_change'])

    def test_legacy_channel_reconciles_independent_adjacent_capture_metadata(self):
        fixture, kickoff = self.alert_fixture()
        nations = dict(fixture, competition='uefa.nations', cohort='uefa.nations:A:league-phase', stage='league-phase')
        for build, match in ((self.certified_channel, fixture), (self.certified_infer_channel, nations)):
            for case in ('valid', 'late_request', 'unreadable', 'ambiguous', 'wrong_checksum'):
                with self.subTest(provider=build.__name__, case=case), tempfile.TemporaryDirectory() as folder:
                    root = Path(folder)
                    earlier_dir, live_dir = root / 'earlier', root / 'live'
                    first_quote = kickoff - timedelta(hours=12)
                    changes = {'odds': {'request_started_at': (first_quote + timedelta(seconds=6)).isoformat()}}
                    origin = build(earlier_dir, match, first_quote, {'home': 1.36, 'draw': 5.30, 'away': 9.50},
                                   total_line=3.0, clock_changes=changes if case == 'late_request' else None)
                    saved = origin['snapshots'][0]
                    for row in saved['observations']:
                        row['evidence'].pop('capture_receipt', None)
                    saved['snapshot_sha256'] = digest({k: v for k, v in saved.items() if k != 'snapshot_sha256'})
                    (earlier_dir / 'market-channel.json').write_text(json.dumps(origin), encoding='utf-8')
                    manifest_path = earlier_dir / 'source-metadata.json'
                    manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
                    odds_meta = manifest['odds'][0] if isinstance(manifest['odds'], list) else manifest['odds']
                    if case == 'ambiguous':
                        manifest['odds'] = [odds_meta, odds_meta]
                    elif case == 'wrong_checksum':
                        odds_meta['sha256'] = '0' * 64
                    manifest_path.write_text('{' if case == 'unreadable' else json.dumps(manifest), encoding='utf-8')

                    origin_time = origin['created_at']
                    early, _ = attach_market_bundle(dict(match, cutoff_at=origin_time), earlier_dir,
                                                     now=datetime.fromisoformat(origin_time))
                    early_row = next(row for row in early['market_snapshots'] if row['market'] == '1x2')
                    self.assertTrue(run_prediction(early)['formal_kpi_eligible'])
                    if case == 'valid':
                        self.assertEqual(early_row['capture_receipt'], {k: v for k, v in odds_meta.items() if k != 'file'})
                    else:
                        self.assertIsNone(early_row['capture_receipt'])
                    build(live_dir, match, kickoff - timedelta(hours=2), {'home': 1.80, 'draw': 3.75, 'away': 4.80})
                    clean, _ = attach_market_bundle(match, live_dir, now=self.now)
                    both, _ = attach_market_bundle(match, root, now=self.now)
                    serial = json.loads(json.dumps(early))
                    serial['cutoff_at'] = match['cutoff_at']
                    reused, _ = attach_market_bundle(serial, live_dir, now=self.now)
                    baseline = run_prediction(clean)
                    for candidate in (both, reused):
                        output = run_prediction(candidate)
                        self.assert_same_live_prediction(baseline, output, compare_movement=False)
                        drift = output['match_alerts']['upset_alert']['signals_detail']['favorite_drift_change']
                        if case == 'valid':
                            self.assertLess(drift, -0.04)
                        else:
                            self.assertIsNone(drift)

    def test_same_response_bytes_keep_independent_live_capture_receipts(self):
        fixture, kickoff = self.alert_fixture()
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            early_dir, live_dir = root / 'earlier', root / 'live'
            quoted_at = kickoff - timedelta(hours=2, seconds=15)
            prices = {'home': 1.80, 'draw': 3.75, 'away': 4.80}
            origin = self.certified_channel(early_dir, fixture, quoted_at, prices)
            early, _ = attach_market_bundle(dict(fixture, cutoff_at=origin['created_at']), early_dir,
                                             now=datetime.fromisoformat(origin['created_at']))
            serial = json.loads(json.dumps(early))
            self.certified_channel(live_dir, fixture, quoted_at, prices, capture_delay_seconds=20)
            attached, _ = attach_market_bundle(dict(fixture, market_snapshots=serial['market_snapshots'],
                                                    quote_source_evidence=serial['quote_source_evidence']),
                                               live_dir, now=self.now)
            first, last = [row for row in attached['market_snapshots'] if row['market'] == '1x2']
            sha = first['source_sha256']
            self.assertEqual(sha, last['source_sha256'])
            self.assertEqual(set(attached['quote_source_evidence'][sha]), {'payload'})
            self.assertNotEqual(first['query_time'], last['query_time'])
            for row in (first, last):
                self.assertEqual(row['capture_receipt']['sha256'], sha)
                self.assertEqual(row['capture_receipt']['captured_at'], row['query_time'])
            prediction = run_prediction(attached)
            self.assertTrue(prediction['formal_kpi_eligible'])
            self.assertIsNone(prediction['match_alerts']['upset_alert']['signals_detail']['favorite_drift_change'])

    def test_reattach_restores_only_compatible_exact_live_capture_provenance(self):
        fixture, kickoff = self.alert_fixture()
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            self.certified_channel(root / 'earlier', fixture, kickoff - timedelta(hours=12),
                                   {'home': 1.36, 'draw': 5.30, 'away': 9.50})
            live_dir = root / 'live'
            self.certified_channel(live_dir, fixture, kickoff - timedelta(hours=2),
                                   {'home': 1.80, 'draw': 3.75, 'away': 4.80})
            live, _ = attach_market_bundle(fixture, live_dir, now=self.now)
            original = next(row for row in live['market_snapshots'] if row['market'] == '1x2')
            clean, _ = attach_market_bundle(fixture, root, now=self.now)
            baseline = run_prediction(clean)
            expected = baseline['match_alerts']['upset_alert']['signals_detail']['favorite_drift_change']
            self.assertLess(expected, -0.04)
            legacy = json.loads(json.dumps(live))
            anchor = next(row for row in legacy['market_snapshots'] if row['market'] == '1x2')
            for key in ('capture_receipt', 'identity_receipt', 'provider_event_receipt'):
                anchor.pop(key, None)
            for key in list(anchor):
                if key.startswith('origin_'):
                    del anchor[key]

            for case in ('missing', 'explicit_invalid', 'conflicting_receipt', 'conflicting_source',
                         'conflicting_source_with_receipt', 'other_valid_fetch', 'conflicting_identity', 'different_url'):
                with self.subTest(case=case):
                    prior = deepcopy(live if case in ('conflicting_source_with_receipt', 'other_valid_fetch') else legacy)
                    prior_row = next(row for row in prior['market_snapshots'] if row['market'] == '1x2')
                    if case == 'explicit_invalid':
                        prior_row['capture_receipt'] = None
                    elif case == 'conflicting_receipt':
                        prior_row['capture_receipt'] = dict(original['capture_receipt'], requested_at=self.now.isoformat())
                    elif case in ('conflicting_source', 'conflicting_source_with_receipt'):
                        proof = prior['quote_source_evidence'][anchor['source_sha256']]
                        proof.update(captured_at=anchor['query_time'], request_started_at=self.now.isoformat())
                    elif case == 'other_valid_fetch':
                        proof = prior['quote_source_evidence'][anchor['source_sha256']]
                        earlier_capture = datetime.fromisoformat(anchor['query_time']) - timedelta(seconds=1)
                        proof.update(captured_at=earlier_capture.isoformat(), request_started_at=earlier_capture.isoformat())
                    elif case == 'conflicting_identity':
                        identity = original['identity_receipt']
                        raw = prior['quote_source_evidence'][identity['sha256']]['payload']
                        prior_row['identity_evidence'] = dict(identity, payload=raw, captured_at=self.now.isoformat())
                    elif case == 'different_url':
                        prior_row['source_url'] += '?bookmakers=pinnacle'
                    result, _ = attach_market_bundle(prior, root, now=self.now)
                    attached, = [row for row in result['market_snapshots'] if row['market'] == '1x2']
                    prediction = run_prediction(result)
                    self.assert_same_live_prediction(baseline, prediction)
                    drift = prediction['match_alerts']['upset_alert']['signals_detail']['favorite_drift_change']
                    if case in ('missing', 'other_valid_fetch'):
                        self.assertEqual(attached, original)
                        self.assertEqual(drift, expected)
                    else:
                        expected_row = dict(prior_row, capture_receipt=None) if case.startswith('conflicting_source') else prior_row
                        self.assertEqual(attached, expected_row)
                        self.assertIsNone(drift)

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
