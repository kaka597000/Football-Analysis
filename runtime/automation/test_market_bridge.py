"""Source-backed market attachment and missing-quote regressions."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from runtime.automation.market_bridge import attach_market_bundle, attach_total_quote
from runtime.prediction_service import run as run_prediction
from runtime.quote_contract import digest, snapshot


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
