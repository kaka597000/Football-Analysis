"""Offline unit tests for opt-in The Odds API per-event extra market collection."""
from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

from runtime.automation.extra_market_snapshot import (
    ECO_EXTRA_BOOKMAKERS,
    MAX_ECO_BOOKMAKERS,
    build_extra_event_url,
    build_extra_query,
    collect_extra_markets,
    fetch_extra_event_odds,
)
from runtime.automation import market_snapshot
from runtime.research.candidate_archive_inputs import LEAGUE_RUNS, load_native_market_index, supplement_fixture
from runtime.research.score_market_features import score_market_features
from scripts.audit_candidate_feature_coverage import audit


class _FakeHTTPResponse:
    def __init__(self, payload, *, status=200, headers=None):
        self._body = json.dumps(payload).encode('utf-8') if not isinstance(payload, (bytes, bytearray)) else bytes(payload)
        self.status = status
        self.headers = dict(headers or {})

    def read(self, n=-1):
        return self._body if n < 0 else self._body[:n]

    def getcode(self):
        return self.status

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class ExtraMarketSnapshotTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_eco_bookmakers_query_assembly_and_max_10_validation(self):
        self.assertEqual(len(ECO_EXTRA_BOOKMAKERS), 10)
        self.assertEqual(MAX_ECO_BOOKMAKERS, 10)
        public, markets, books, regions = build_extra_event_url(
            'soccer_epl', 'ev_123', 'btts,alternate_totals',
        )
        self.assertEqual(markets, ('btts', 'alternate_totals'))
        self.assertEqual(books, ECO_EXTRA_BOOKMAKERS)
        self.assertIsNone(regions)
        parsed = urlsplit(public)
        qs = parse_qs(parsed.query)
        self.assertNotIn('apiKey', qs)
        self.assertNotIn('regions', qs)
        self.assertEqual(qs['markets'], ['btts,alternate_totals'])
        self.assertEqual(qs['oddsFormat'], ['decimal'])
        self.assertEqual(qs['bookmakers'], [','.join(ECO_EXTRA_BOOKMAKERS)])

        # Override with <= 10 books works
        params, _, books2, _ = build_extra_query(['btts'], bookmakers=['pinnacle', 'betfair_ex_uk'])
        self.assertEqual(books2, ('pinnacle', 'betfair_ex_uk'))
        self.assertEqual(params['bookmakers'], 'pinnacle,betfair_ex_uk')

        # > 10 books strictly rejected
        eleven = [f'book_{i}' for i in range(11)]
        with self.assertRaises(ValueError):
            build_extra_query('btts,alternate_totals', bookmakers=eleven)

        # Explicit regions mode omits bookmakers when bookmakers is None
        params_reg, _, books3, regions3 = build_extra_query('btts', regions='eu,uk')
        self.assertIsNone(books3)
        self.assertEqual(regions3, ('eu', 'uk'))
        self.assertEqual(params_reg['regions'], 'eu,uk')
        self.assertNotIn('bookmakers', params_reg)

        # Unsupported market rejected
        with self.assertRaises(ValueError):
            build_extra_query('invalid_market')

    def test_fetch_records_billing_headers_and_redacts_api_key(self):
        secret = 'TOP_SECRET_ODDS_KEY_987654'
        payload = {
            'id': 'ev_abc',
            'sport_key': 'soccer_epl',
            'home_team': 'Arsenal',
            'away_team': 'Chelsea',
            'commence_time': '2026-12-20T15:00:00Z',
            'bookmakers': [],
        }
        seen_urls = []

        def fake_open(req, timeout=15):
            seen_urls.append(req.full_url)
            return _FakeHTTPResponse(
                payload,
                status=200,
                headers={
                    'x-requests-last': '2',
                    'x-requests-used': '48',
                    'x-requests-remaining': '452',
                },
            )

        opener = MagicMock()
        opener.open.side_effect = fake_open
        with patch('runtime.automation.extra_market_snapshot.build_opener', return_value=opener):
            receipt = fetch_extra_event_odds(
                'soccer_epl', 'ev_abc', self.root / 'extra-ev_abc.json',
                api_key=secret, markets='btts,alternate_totals', match_id='espn:999',
            )

        self.assertEqual(len(seen_urls), 1)
        self.assertIn(f'apiKey={secret}', seen_urls[0])
        # Secret NEVER appears in receipt or persisted file
        serialized = json.dumps(receipt)
        self.assertNotIn(secret, serialized)
        self.assertNotIn('apiKey', receipt['url'])
        self.assertEqual(receipt['http_status'], 200)
        self.assertEqual(receipt['x_requests_last'], 2)
        self.assertEqual(receipt['x_requests_used'], 48)
        self.assertEqual(receipt['x_requests_remaining'], 452)
        self.assertEqual(receipt['match_id'], 'espn:999')
        raw_bytes = (self.root / 'extra-ev_abc.json').read_bytes()
        self.assertEqual(receipt['sha256'], hashlib.sha256(raw_bytes).hexdigest())

    def test_fetch_rejects_echoed_credential_without_writing_file(self):
        secret = 'SECRET_ECHO_TEST_12345'
        bad_payload = {
            'id': 'ev_echo',
            'sport_key': 'soccer_epl',
            'note': f'echoed {secret}',
            'bookmakers': [],
        }
        opener = MagicMock()
        opener.open.return_value = _FakeHTTPResponse(bad_payload)
        target = self.root / 'extra-ev_echo.json'
        with patch('runtime.automation.extra_market_snapshot.build_opener', return_value=opener):
            with self.assertRaises(ValueError):
                fetch_extra_event_odds('soccer_epl', 'ev_echo', target, api_key=secret, markets='btts')
        self.assertFalse(target.exists())

    def test_circuit_breaker_stops_batch_immediately_on_401_403_429(self):
        secret = 'SECRET_LIMIT_KEY_777'
        mappings = [
            {'match_id': 'espn:1', 'provider_match_id': 'ev1'},
            {'match_id': 'espn:2', 'provider_match_id': 'ev2'},
            {'match_id': 'espn:3', 'provider_match_id': 'ev3'},
        ]
        for code in (429, 401, 403):
            with self.subTest(http_status=code):
                calls = []

                def failing_fetcher(sport_key, event_id, path, **kwargs):
                    calls.append(event_id)
                    raise HTTPError(
                        url=f'https://api.the-odds-api.com/v4/sports/{sport_key}/events/{event_id}/odds',
                        code=code,
                        msg='limit',
                        hdrs=None,
                        fp=io.BytesIO(b'{}'),
                    )

                receipts, summary = collect_extra_markets(
                    self.root,
                    sport_key='soccer_epl',
                    identity_mappings=mappings,
                    api_key=secret,
                    markets='btts,alternate_totals',
                    fetcher=failing_fetcher,
                )
                self.assertEqual(calls, ['ev1'])
                self.assertEqual(len(receipts), 1)
                self.assertEqual(receipts[0]['status'], 'FAILED')
                self.assertEqual(receipts[0]['provider_match_id'], 'ev1')
                self.assertEqual(receipts[0]['match_id'], 'espn:1')
                self.assertEqual(receipts[0]['http_status'], code)
                self.assertNotIn('file', receipts[0])
                self.assertNotIn('sha256', receipts[0])
                self.assertNotIn('apiKey', receipts[0]['url'])
                self.assertNotIn(secret, json.dumps(receipts))
                self.assertEqual(summary['status'], 'STOPPED_UPSTREAM_LIMIT')
                self.assertEqual(summary['stopped_reason'], f'ODDS_API_HTTP_{code}')
                self.assertEqual(summary['attempted_events'], 1)
                self.assertEqual(summary['collected_events'], 0)
                self.assertEqual(summary['failed_events'], 1)
                self.assertEqual(summary['skipped_after_service_stop'], 2)
                self.assertNotIn(secret, json.dumps(summary))

    def test_collect_default_unchanged_and_opt_in_end_to_end_archive_parse(self):
        now = datetime.now(timezone.utc).replace(microsecond=0)
        kickoff = (now + timedelta(hours=3)).isoformat().replace('+00:00', 'Z')
        quote_time = (now - timedelta(minutes=2)).isoformat().replace('+00:00', 'Z')
        day = now.strftime('%Y%m%d')
        secret = 'OFFLINE_COLLECT_SECRET_XYZ'

        board = {
            'leagues': [{'slug': 'eng.1'}],
            'events': [{
                'id': '910001',
                'date': kickoff,
                'season': {'slug': 'regular-season', 'type': {'id': '1'}},
                'status': {'type': {'state': 'pre', 'completed': False}},
                'competitions': [{
                    'competitors': [
                        {'homeAway': 'home', 'team': {'id': '359', 'displayName': 'Arsenal'}},
                        {'homeAway': 'away', 'team': {'id': '363', 'displayName': 'Chelsea'}},
                    ],
                }],
            }],
        }
        league_odds = [{
            'id': 'ev_epl_910001',
            'sport_key': 'soccer_epl',
            'home_team': 'Arsenal',
            'away_team': 'Chelsea',
            'commence_time': kickoff,
            'bookmakers': [{
                'key': 'pinnacle',
                'markets': [
                    {
                        'key': 'h2h',
                        'last_update': quote_time,
                        'outcomes': [
                            {'name': 'Arsenal', 'price': 1.95},
                            {'name': 'Draw', 'price': 3.55},
                            {'name': 'Chelsea', 'price': 4.10},
                        ],
                    },
                    {
                        'key': 'totals',
                        'last_update': quote_time,
                        'outcomes': [
                            {'name': 'Over', 'price': 1.92, 'point': 2.5},
                            {'name': 'Under', 'price': 1.98, 'point': 2.5},
                        ],
                    },
                ],
            }],
        }]
        extra_event_payload = {
            'id': 'ev_epl_910001',
            'sport_key': 'soccer_epl',
            'home_team': 'Arsenal',
            'away_team': 'Chelsea',
            'commence_time': kickoff,
            'bookmakers': [
                {
                    'key': 'pinnacle',
                    'markets': [
                        {
                            'key': 'btts',
                            'last_update': quote_time,
                            'outcomes': [
                                {'name': 'Yes', 'price': 1.85},
                                {'name': 'No', 'price': 2.02},
                            ],
                        },
                        {
                            'key': 'alternate_totals',
                            'last_update': quote_time,
                            'outcomes': [
                                {'name': 'Over', 'price': 1.35, 'point': 1.75},
                                {'name': 'Under', 'price': 3.30, 'point': 1.75},
                                {'name': 'Over', 'price': 1.92, 'point': 2.5},
                                {'name': 'Under', 'price': 1.98, 'point': 2.5},
                            ],
                        },
                    ],
                },
                {
                    'key': 'betfair_ex_uk',
                    'markets': [
                        {
                            'key': 'btts',
                            'last_update': quote_time,
                            'outcomes': [
                                {'name': 'Yes', 'price': 1.88},
                                {'name': 'No', 'price': 2.06},
                            ],
                        },
                        {
                            'key': 'alternate_totals',
                            'last_update': quote_time,
                            'outcomes': [
                                {'name': 'Over', 'price': 1.08, 'point': 0.5},
                                {'name': 'Under', 'price': 12.0, 'point': 0.5},
                                {'name': 'Over', 'price': 1.94, 'point': 2.5},
                                {'name': 'Under', 'price': 2.02, 'point': 2.5},
                                {'name': 'Over', 'price': 40.0, 'point': 7.5},
                            ],
                        },
                    ],
                },
            ],
        }

        def fake_open_factory():
            opener = MagicMock()

            def _open(req, timeout=15):
                url = req.full_url
                if 'site.api.espn.com' in url:
                    return _FakeHTTPResponse(board)
                if '/events/ev_epl_910001/odds' in url:
                    return _FakeHTTPResponse(
                        extra_event_payload,
                        headers={'x-requests-last': '2', 'x-requests-used': '4', 'x-requests-remaining': '496'},
                    )
                return _FakeHTTPResponse(league_odds)

            opener.open.side_effect = _open
            return opener

        with patch.dict(os.environ, {'WCPP_ODDS_API_KEY': secret, 'THE_ODDS': ''}, clear=False):
            # 1) Default collect() makes 0 extra requests and adds no extra keys
            default_out = self.root / 'default-run'
            opener1 = fake_open_factory()
            with patch('runtime.automation.market_snapshot.build_opener', return_value=opener1), \
                 patch('runtime.automation.extra_market_snapshot.build_opener', return_value=opener1):
                res_default = market_snapshot.collect(default_out, competition='eng.1', date=day)
            self.assertEqual(res_default['status'], 'VALIDATED')
            self.assertNotIn('extra_markets', res_default)
            meta_default = json.loads((default_out / 'source-metadata.json').read_text(encoding='utf-8'))
            self.assertNotIn('extra_odds', meta_default)
            self.assertEqual(opener1.open.call_count, 2)

            # 2) Opt-in collect() with extra_markets collects extra event odds & mounts cleanly via archive reader
            optin_root = self.root / 'data-repo'
            optin_out = optin_root / LEAGUE_RUNS / f'{day}-eng.1-live-extra'
            opener2 = fake_open_factory()
            with patch('runtime.automation.market_snapshot.build_opener', return_value=opener2), \
                 patch('runtime.automation.extra_market_snapshot.build_opener', return_value=opener2):
                res_extra = market_snapshot.collect(
                    optin_out, competition='eng.1', date=day,
                    extra_markets='btts,alternate_totals',
                )
            self.assertEqual(res_extra['status'], 'VALIDATED')
            self.assertEqual(res_extra['extra_markets']['status'], 'COLLECTED')
            self.assertEqual(res_extra['extra_markets']['collected_events'], 1)
            self.assertEqual(res_extra['extra_markets']['total_requests_last'], 2)
            self.assertEqual(res_extra['extra_markets']['last_requests_remaining'], 496)
            self.assertEqual(opener2.open.call_count, 3)

            meta_text = (optin_out / 'source-metadata.json').read_text(encoding='utf-8')
            self.assertNotIn(secret, meta_text)
            meta_extra = json.loads(meta_text)
            self.assertEqual(len(meta_extra['extra_odds']), 1)
            self.assertTrue((optin_out / 'extra-ev_epl_910001.json').is_file())

            # Archive loader + supplement_fixture + score_market_features end-to-end
            idx = load_native_market_index(optin_root)
            self.assertEqual(idx.problems, [])
            fixture = {
                'match_id': 'espn:910001',
                'home_id': 'espn:359',
                'away_id': 'espn:363',
                'home': 'Arsenal',
                'away': 'Chelsea',
                'competition': 'eng.1',
                'cohort': 'eng.1',
                'stage': 'regular',
                'score_basis': 'regulation_90',
                'kickoff_at': kickoff,
                'cutoff_at': (now + timedelta(minutes=5)).isoformat().replace('+00:00', 'Z'),
            }
            mounted = supplement_fixture(fixture, idx)
            parsed = score_market_features(mounted)
            self.assertEqual(parsed['btts']['status'], 'AVAILABLE')
            self.assertTrue(parsed['btts']['has_dual_sharp_books'])
            self.assertEqual(parsed['alternate_totals']['status'], 'AVAILABLE')
            self.assertEqual(parsed['alternate_totals']['one_sided_only_count'], 1)
            self.assertEqual(parsed['alternate_totals']['pinnacle_core_lines'], [1.75, 2.5])
            self.assertEqual(parsed['alternate_totals']['betfair_half_lines'], [0.5, 2.5])

    def test_timeout_writes_auditable_failure_receipt_indexed_and_audited_as_missing_receipt(self):
        now = datetime.now(timezone.utc).replace(microsecond=0)
        kickoff = (now + timedelta(hours=3)).isoformat().replace('+00:00', 'Z')
        quote_time = (now - timedelta(minutes=2)).isoformat().replace('+00:00', 'Z')
        day = now.strftime('%Y%m%d')
        secret = 'TIMEOUT_SECRET_KEY_555999'

        board = {
            'leagues': [{'slug': 'eng.1'}],
            'events': [{
                'id': '910002',
                'date': kickoff,
                'season': {'slug': 'regular-season', 'type': {'id': '1'}},
                'status': {'type': {'state': 'pre', 'completed': False}},
                'competitions': [{
                    'competitors': [
                        {'homeAway': 'home', 'team': {'id': '359', 'displayName': 'Arsenal'}},
                        {'homeAway': 'away', 'team': {'id': '363', 'displayName': 'Chelsea'}},
                    ],
                }],
            }],
        }
        league_odds = [{
            'id': 'ev_timeout_910002',
            'sport_key': 'soccer_epl',
            'home_team': 'Arsenal',
            'away_team': 'Chelsea',
            'commence_time': kickoff,
            'bookmakers': [{
                'key': 'pinnacle',
                'markets': [
                    {
                        'key': 'h2h', 'last_update': quote_time,
                        'outcomes': [
                            {'name': 'Arsenal', 'price': 1.95},
                            {'name': 'Draw', 'price': 3.55},
                            {'name': 'Chelsea', 'price': 4.10},
                        ],
                    },
                    {
                        'key': 'totals', 'last_update': quote_time,
                        'outcomes': [
                            {'name': 'Over', 'price': 1.92, 'point': 2.5},
                            {'name': 'Under', 'price': 1.98, 'point': 2.5},
                        ],
                    },
                ],
            }],
        }]

        opener = MagicMock()

        def _open(req, timeout=15):
            url = req.full_url
            if 'site.api.espn.com' in url:
                return _FakeHTTPResponse(board)
            if '/events/ev_timeout_910002/odds' in url:
                raise TimeoutError('read timed out')
            return _FakeHTTPResponse(league_odds)

        opener.open.side_effect = _open
        data_root = self.root / 'timeout-data-repo'
        run_dir = data_root / LEAGUE_RUNS / f'{day}-eng.1-live-timeout'

        with patch.dict(os.environ, {'WCPP_ODDS_API_KEY': secret, 'THE_ODDS': ''}, clear=False), \
             patch('runtime.automation.market_snapshot.build_opener', return_value=opener), \
             patch('runtime.automation.extra_market_snapshot.build_opener', return_value=opener):
            res = market_snapshot.collect(
                run_dir, competition='eng.1', date=day,
                extra_markets='btts,alternate_totals',
            )

        self.assertEqual(res['status'], 'VALIDATED')
        self.assertEqual(res['extra_markets']['status'], 'COLLECTION_FAILED')
        self.assertEqual(res['extra_markets']['attempted_events'], 1)
        self.assertEqual(res['extra_markets']['collected_events'], 0)
        self.assertEqual(res['extra_markets']['failed_events'], 1)

        meta_text = (run_dir / 'source-metadata.json').read_text(encoding='utf-8')
        self.assertNotIn(secret, meta_text)
        meta = json.loads(meta_text)
        self.assertEqual(len(meta['extra_odds']), 1)
        failed_row = meta['extra_odds'][0]
        self.assertEqual(failed_row['status'], 'FAILED')
        self.assertEqual(failed_row['match_id'], 'espn:910002')
        self.assertEqual(failed_row['provider_match_id'], 'ev_timeout_910002')
        self.assertEqual(failed_row['sport_key'], 'soccer_epl')
        self.assertEqual(failed_row['markets'], ['btts', 'alternate_totals'])
        self.assertIsNone(failed_row['http_status'])
        self.assertEqual(failed_row['failure']['category'], 'TIMEOUT')
        self.assertNotIn('file', failed_row)
        self.assertNotIn('sha256', failed_row)
        self.assertNotIn('apiKey', failed_row['url'])

        # 1) load_native_market_index converts failed receipt into a failed MarketAttempt with 0 problems
        idx = load_native_market_index(data_root)
        self.assertEqual(idx.problems, [])
        extra_attempts = [a for a in idx.attempts['espn:910002'].values() if a.source == 'extra_event_odds']
        self.assertEqual(len(extra_attempts), 1)
        self.assertEqual(extra_attempts[0].status, 'EXTRA_MARKET_REQUEST_TIMEOUT')
        self.assertEqual(extra_attempts[0].markets, ('alternate_totals', 'btts'))
        self.assertIsNotNone(extra_attempts[0].requested_at)
        self.assertIsNone(extra_attempts[0].capture)

        # 2) Coverage audit attributes both btts and alternate_totals as requested=True / MISSING_RECEIPT
        fixture_doc = self.root / 'timeout_fixture.json'
        fixture = {
            'match_id': 'espn:910002',
            'home_id': 'espn:359',
            'away_id': 'espn:363',
            'home': 'Arsenal',
            'away': 'Chelsea',
            'competition': 'eng.1',
            'cohort': 'eng.1',
            'stage': 'regular',
            'score_basis': 'regulation_90',
            'kickoff_at': kickoff,
            'cutoff_at': (now + timedelta(minutes=5)).isoformat().replace('+00:00', 'Z'),
        }
        fixture_doc.write_text(json.dumps({'fixtures': [fixture]}), encoding='utf-8')
        report = audit(data_root=data_root, fixture_paths=[fixture_doc], include_details=True)
        self.assertEqual(report['status'], 'OK')
        cohort = report['cohorts']['fixture_files']
        retained_sm = cohort['modes']['retained_at_cutoff']['all']['score_markets']
        for mkey in ('btts', 'alternate_totals'):
            self.assertEqual(retained_sm[mkey]['requested'], 1, mkey)
            self.assertEqual(retained_sm[mkey]['available'], 0, mkey)
            self.assertEqual(retained_sm[mkey]['missing_receipt'], 1, mkey)
            self.assertEqual(retained_sm[mkey]['not_requested'], 0, mkey)
            self.assertEqual(retained_sm[mkey]['reasons'], {'MISSING_RECEIPT': 1}, mkey)
        detail_sm = cohort['fixtures'][0]['modes']['retained_at_cutoff']['score_markets']
        self.assertTrue(detail_sm['btts']['requested'])
        self.assertEqual(detail_sm['btts']['reason'], 'MISSING_RECEIPT')
        self.assertTrue(detail_sm['alternate_totals']['requested'])
        self.assertEqual(detail_sm['alternate_totals']['reason'], 'MISSING_RECEIPT')

    def test_aus1_optin_extra_markets_auto_indexed_and_mounted(self):
        now = datetime.now(timezone.utc).replace(microsecond=0)
        kickoff = (now + timedelta(hours=3)).isoformat().replace('+00:00', 'Z')
        quote_time = (now - timedelta(minutes=2)).isoformat().replace('+00:00', 'Z')
        day = now.strftime('%Y%m%d')
        secret = 'AUS1_SECRET_KEY_20261215'

        board = {
            'leagues': [{
                'slug': 'aus.1',
                'season': {
                    'year': 2026,
                    'displayName': '2026-27 Australian A-League Men',
                    'type': {
                        'id': '1',
                        'type': 14401,
                        'name': 'Regular Season',
                        'abbreviation': '2026-27 A-League',
                    },
                },
            }],
            'events': [{
                'id': '910157',
                'date': kickoff,
                'season': {'year': 2026, 'type': 14401, 'slug': 'regular-season'},
                'status': {'type': {'state': 'pre', 'completed': False}},
                'competitions': [{
                    'competitors': [
                        {'homeAway': 'home', 'team': {'id': '5327', 'displayName': 'Sydney FC'}},
                        {'homeAway': 'away', 'team': {'id': '5324', 'displayName': 'Melbourne Victory'}},
                    ],
                }],
            }],
        }
        league_odds = [{
            'id': 'ev_aus1_910157',
            'sport_key': 'soccer_australia_aleague',
            'home_team': 'Sydney FC',
            'away_team': 'Melbourne Victory',
            'commence_time': kickoff,
            'bookmakers': [{
                'key': 'pinnacle',
                'markets': [
                    {
                        'key': 'h2h',
                        'last_update': quote_time,
                        'outcomes': [
                            {'name': 'Sydney FC', 'price': 2.15},
                            {'name': 'Draw', 'price': 3.55},
                            {'name': 'Melbourne Victory', 'price': 3.30},
                        ],
                    },
                    {
                        'key': 'totals',
                        'last_update': quote_time,
                        'outcomes': [
                            {'name': 'Over', 'price': 1.88, 'point': 2.5},
                            {'name': 'Under', 'price': 2.02, 'point': 2.5},
                        ],
                    },
                ],
            }],
        }]
        extra_event_payload = {
            'id': 'ev_aus1_910157',
            'sport_key': 'soccer_australia_aleague',
            'home_team': 'Sydney FC',
            'away_team': 'Melbourne Victory',
            'commence_time': kickoff,
            'bookmakers': [
                {
                    'key': 'pinnacle',
                    'markets': [
                        {
                            'key': 'btts',
                            'last_update': quote_time,
                            'outcomes': [
                                {'name': 'Yes', 'price': 1.72},
                                {'name': 'No', 'price': 2.18},
                            ],
                        },
                        {
                            'key': 'alternate_totals',
                            'last_update': quote_time,
                            'outcomes': [
                                {'name': 'Over', 'price': 1.88, 'point': 2.5},
                                {'name': 'Under', 'price': 2.02, 'point': 2.5},
                                {'name': 'Over', 'price': 2.95, 'point': 3.5},
                                {'name': 'Under', 'price': 1.41, 'point': 3.5},
                            ],
                        },
                    ],
                },
                {
                    'key': 'betfair_ex_uk',
                    'markets': [
                        {
                            'key': 'btts',
                            'last_update': quote_time,
                            'outcomes': [
                                {'name': 'Yes', 'price': 1.74},
                                {'name': 'No', 'price': 2.20},
                            ],
                        },
                        {
                            'key': 'alternate_totals',
                            'last_update': quote_time,
                            'outcomes': [
                                {'name': 'Over', 'price': 1.90, 'point': 2.5},
                                {'name': 'Under', 'price': 2.04, 'point': 2.5},
                                {'name': 'Over', 'price': 3.00, 'point': 3.5},
                                {'name': 'Under', 'price': 1.43, 'point': 3.5},
                            ],
                        },
                    ],
                },
            ],
        }

        opener = MagicMock()

        def _open(req, timeout=15):
            url = req.full_url
            if 'site.api.espn.com' in url:
                return _FakeHTTPResponse(board)
            if '/events/ev_aus1_910157/odds' in url:
                return _FakeHTTPResponse(
                    extra_event_payload,
                    headers={'x-requests-last': '2', 'x-requests-used': '5', 'x-requests-remaining': '495'},
                )
            return _FakeHTTPResponse(league_odds)

        opener.open.side_effect = _open

        data_root = self.root / 'aus1-data-repo'
        out_dir = data_root / LEAGUE_RUNS / f'{day}-aus.1-live-extra'
        with patch.dict(os.environ, {'WCPP_ODDS_API_KEY': secret, 'THE_ODDS': ''}, clear=False), \
             patch('runtime.automation.market_snapshot.build_opener', return_value=opener), \
             patch('runtime.automation.extra_market_snapshot.build_opener', return_value=opener):
            result = market_snapshot.collect(
                out_dir, competition='aus.1', date=day,
                extra_markets='btts,alternate_totals',
            )

        self.assertEqual(result['status'], 'VALIDATED')
        self.assertEqual(result['extra_markets']['status'], 'COLLECTED')
        self.assertEqual(result['extra_markets']['collected_events'], 1)
        self.assertNotIn(secret, (out_dir / 'source-metadata.json').read_text(encoding='utf-8'))

        idx = load_native_market_index(data_root)
        self.assertEqual(idx.problems, [])
        fixture = {
            'match_id': 'espn:910157',
            'home_id': 'espn:5327',
            'away_id': 'espn:5324',
            'home': 'Sydney FC',
            'away': 'Melbourne Victory',
            'competition': 'aus.1',
            'cohort': 'aus.1',
            'stage': 'regular',
            'score_basis': 'regulation_90',
            'kickoff_at': kickoff,
            'cutoff_at': (now + timedelta(minutes=5)).isoformat().replace('+00:00', 'Z'),
        }
        mounted = supplement_fixture(fixture, idx)
        parsed = score_market_features(mounted)
        self.assertEqual(parsed['btts']['status'], 'AVAILABLE')
        self.assertTrue(parsed['btts']['has_dual_sharp_books'])
        self.assertEqual(parsed['alternate_totals']['status'], 'AVAILABLE')
        self.assertEqual(parsed['alternate_totals']['pinnacle_core_lines'], [2.5, 3.5])
        self.assertEqual(parsed['alternate_totals']['betfair_half_lines'], [2.5, 3.5])


if __name__ == '__main__':
    unittest.main()
