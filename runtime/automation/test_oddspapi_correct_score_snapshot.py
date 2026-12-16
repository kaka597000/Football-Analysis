"""Offline unit tests for opt-in OddsPapi v4 Market 10336 Correct Score collector."""
from datetime import datetime, timedelta, timezone
import gzip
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

from runtime.automation import oddspapi_correct_score_snapshot as op


TEST_API_KEY = 'TEST_ODDSPAPI_KEY_9988776655'


class _FakeHTTPResponse:
    def __init__(self, payload, *, status=200, headers=None, url=None, compress_gzip=False):
        if isinstance(payload, (bytes, bytearray)):
            raw = bytes(payload)
        else:
            raw = json.dumps(payload, sort_keys=True).encode('utf-8')
        if compress_gzip:
            raw = gzip.compress(raw)
        self._body = raw
        self.status = status
        self.headers = dict(headers or {})
        self._url = url

    def read(self, n=-1):
        return self._body if n < 0 else self._body[:n]

    def getcode(self):
        return self.status

    def geturl(self):
        return self._url

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def _sample_raw_odds(fixture_id='id1000001761301153', *, kickoff='2026-12-20T20:00:00Z',
                     changed_at='2026-12-20T18:50:00Z', tournament_id=17,
                     home='Arsenal', away='Chelsea'):
    return {
        'fixtureId': fixture_id,
        'sportId': 10,
        'tournamentId': tournament_id,
        'participant1Name': home,
        'participant2Name': away,
        'startTime': kickoff,
        'statusId': 0,
        'statusName': 'Pre-Game',
        'hasOdds': True,
        'bookmakerOdds': {
            'betfair-ex': {
                'bookmakerIsActive': True,
                'markets': {
                    '101': {'marketActive': True, 'outcomes': {'101': {'players': {'0': {'price': 1.90}}}}},
                    '10336': {
                        'marketActive': True,
                        'outcomes': {
                            '10337': {  # 1:0 (home-fastest: 10336 + 1 + 0*8)
                                'players': {
                                    '0': {
                                        'active': True,
                                        'price': 7.4,
                                        'changedAt': changed_at,
                                        'exchangeMeta': {
                                            'availableToBack': [{'price': 7.4, 'size': 210.0}],
                                            'availableToLay': [{'price': 7.6, 'size': 155.0}],
                                            'tradedVolume': 4820.0,
                                        },
                                    },
                                },
                            },
                            '10346': {  # 2:1 (home-fastest: 10336 + 2 + 1*8)
                                'players': {
                                    '0': {
                                        'active': True,
                                        'price': 8.2,
                                        'changedAt': changed_at,
                                        'exchangeMeta': {
                                            'availableToBack': [{'price': 8.2, 'size': 180.0}],
                                            'availableToLay': [{'price': 8.4, 'size': 120.0}],
                                            'tradedVolume': 3150.0,
                                        },
                                    },
                                },
                            },
                        },
                    },
                },
            },
            'pinnacle': {
                'bookmakerIsActive': True,
                'markets': {
                    '101': {'marketActive': True, 'outcomes': {'101': {'players': {'0': {'price': 1.88}}}}},
                    '10336': {
                        'marketActive': True,
                        'outcomes': {
                            '10337': {'players': {'0': {'active': True, 'price': 7.35, 'changedAt': changed_at}}},
                            '10346': {'players': {'0': {'active': True, 'price': 8.15, 'changedAt': changed_at}}},
                        },
                    },
                },
            },
            'unrequested-book': {
                'bookmakerIsActive': True,
                'markets': {
                    '10336': {
                        'marketActive': True,
                        'outcomes': {
                            '10337': {'players': {'0': {'active': True, 'price': 6.9, 'changedAt': changed_at}}},
                        },
                    },
                },
            },
        },
    }


class OddsPapiCorrectScoreCollectorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_static_market_10336_map_and_optional_cache_loader(self):
        self.assertEqual(len(op.MARKET_10336_OUTCOME_MAP), 64)
        # Live-verified home-fastest encoding: 10336 + home + away * 8
        self.assertEqual(op.MARKET_10336_OUTCOME_MAP['10336'], '0:0')
        self.assertEqual(op.MARKET_10336_OUTCOME_MAP['10337'], '1:0')
        self.assertEqual(op.MARKET_10336_OUTCOME_MAP['10338'], '2:0')
        self.assertEqual(op.MARKET_10336_OUTCOME_MAP['10344'], '0:1')
        self.assertEqual(op.MARKET_10336_OUTCOME_MAP['10345'], '1:1')
        self.assertEqual(op.MARKET_10336_OUTCOME_MAP['10346'], '2:1')
        self.assertEqual(op.MARKET_10336_OUTCOME_MAP['10353'], '1:2')
        self.assertEqual(op.MARKET_10336_OUTCOME_MAP['10399'], '7:7')
        self.assertNotIn('10400', op.MARKET_10336_OUTCOME_MAP)

        # Optional local /v4/markets cache file overrides cleanly and ignores non-score labels
        cache_file = self.root / 'markets-cache.json'
        cache_file.write_text(json.dumps([
            {'marketId': 101, 'outcomes': [{'outcomeId': 101, 'outcomeName': '1'}]},
            {
                'marketId': 10336,
                'outcomes': [
                    {'outcomeId': 10336, 'outcomeName': '0:0'},
                    {'outcomeId': 10337, 'outcomeName': '1-0'},
                    {'outcomeId': 99999, 'outcomeName': 'Any Other Score'},
                ],
            },
        ]), encoding='utf-8')
        loaded = op.load_market_10336_outcome_map(cache_file)
        self.assertEqual(loaded, {'10336': '0:0', '10337': '1:0'})

    def test_url_building_host_allowlist_and_apikey_sanitization(self):
        expected_tournaments = {
            'eng.1': 17,
            'esp.1': 8,
            'ita.1': 23,
            'ger.1': 35,
            'fra.1': 34,
            'eng.2': 18,
            'ned.1': 37,
            'por.1': 238,
            'aus.1': 136,
            'jpn.1': 196,
            'kor.1': 410,
            'uefa.champions': 7,
            'uefa.europa': 679,
            'uefa.europa.conf': 34480,
        }
        for comp, tid in expected_tournaments.items():
            self.assertEqual(op.COMPETITION_TO_ODDSPAPI_TOURNAMENT_ID[comp], tid, comp)
            self.assertEqual(op.ODDSPAPI_TOURNAMENT_ID_TO_COMPETITION[tid], comp, tid)
        self.assertEqual(
            len(op.COMPETITION_TO_ODDSPAPI_TOURNAMENT_ID),
            len(op.ODDSPAPI_TOURNAMENT_ID_TO_COMPETITION),
        )

        fx_url = op.build_fixtures_url(
            17,
            from_time='2026-12-20T18:00:00Z',
            to_time='2026-12-20T22:00:00Z',
        )
        parsed = urlsplit(fx_url)
        qs = parse_qs(parsed.query)
        self.assertEqual(parsed.netloc, 'api.oddspapi.io')
        self.assertEqual(parsed.path, '/v4/fixtures')
        self.assertEqual(qs['sportId'], ['10'])
        self.assertEqual(qs['tournamentId'], ['17'])
        self.assertNotIn('apiKey', qs)

        odds_url, fid, books = op.build_odds_url('id1000001761301153')
        self.assertEqual(fid, 'id1000001761301153')
        self.assertEqual(books, ('betfair-ex', 'pinnacle'))
        self.assertNotIn('apiKey', odds_url)

        dirty = f'{odds_url}&apiKey={TEST_API_KEY}&token=TEST_TOKEN_0000'
        clean = op.sanitize_oddspapi_url(dirty)
        self.assertNotIn(TEST_API_KEY, clean)
        self.assertNotIn('apiKey', clean)
        self.assertNotIn('token', clean)

        # Reject non-oddspapi host or HTTP scheme
        with self.assertRaises(ValueError):
            op.sanitize_oddspapi_url('https://evil.example.com/v4/odds?fixtureId=1')
        with self.assertRaises(ValueError):
            op.sanitize_oddspapi_url('http://api.oddspapi.io/v4/odds?fixtureId=1')

    def test_gzip_decompression_apikey_redaction_and_market_10336_pruning(self):
        raw_payload = _sample_raw_odds()
        seen_requests = []

        def fake_open(req, timeout=20):
            seen_requests.append((req.full_url, dict(req.header_items())))
            return _FakeHTTPResponse(
                raw_payload,
                status=200,
                headers={'Content-Encoding': 'gzip', 'Content-Type': 'application/json'},
                url=req.full_url,
                compress_gzip=True,
            )

        opener = MagicMock()
        opener.open.side_effect = fake_open

        out_file = self.root / 'oddspapi-cs-id1000001761301153.json'
        receipt = op.fetch_correct_score_odds(
            'id1000001761301153',
            out_file,
            api_key=TEST_API_KEY,
            competition='eng.1',
            match_id='espn:920001',
            opener=opener,
        )

        # Wire request carried gzip header and apiKey
        self.assertEqual(len(seen_requests), 1)
        wire_url, wire_headers = seen_requests[0]
        self.assertIn(f'apiKey={TEST_API_KEY}', wire_url)
        lowered_headers = {k.lower(): v for k, v in wire_headers.items()}
        self.assertIn('gzip', lowered_headers.get('accept-encoding', '').lower())

        # Receipt & persisted JSON strictly redact apiKey and match SHA-256
        receipt_json = json.dumps(receipt)
        self.assertNotIn(TEST_API_KEY, receipt_json)
        self.assertNotIn('apiKey', receipt['url'])
        self.assertEqual(receipt['status'], 'OK')
        self.assertEqual(receipt['http_status'], 200)
        self.assertEqual(receipt['bookmakers'], ['betfair-ex', 'pinnacle'])
        self.assertEqual(receipt['captured_at'], receipt['fetched_at'])
        self.assertEqual(receipt['match_id'], 'espn:920001')

        persisted_bytes = out_file.read_bytes()
        expected_raw_bytes = json.dumps(raw_payload, sort_keys=True).encode('utf-8')
        self.assertNotIn(TEST_API_KEY.encode('utf-8'), persisted_bytes)
        self.assertEqual(receipt['sha256'], hashlib.sha256(persisted_bytes).hexdigest())
        self.assertEqual(receipt['raw_response_sha256'], hashlib.sha256(expected_raw_bytes).hexdigest())
        self.assertEqual(receipt['raw_response_bytes'], len(expected_raw_bytes))
        self.assertNotEqual(receipt['raw_response_sha256'], receipt['sha256'])
        self.assertTrue(receipt['derived_from_raw_response'])
        self.assertEqual(receipt['derivation'], 'pruned_market_10336_subset')

        persisted = json.loads(persisted_bytes.decode('utf-8'))
        self.assertEqual(persisted['fixtureId'], 'id1000001761301153')
        self.assertEqual(persisted['participant1Name'], 'Arsenal')
        self.assertEqual(persisted['participant2Name'], 'Chelsea')
        # Only requested bookmakers and only Market 10336 kept
        self.assertEqual(set(persisted['bookmakerOdds'].keys()), {'betfair-ex', 'pinnacle'})
        for bk in ('betfair-ex', 'pinnacle'):
            self.assertEqual(set(persisted['bookmakerOdds'][bk]['markets'].keys()), {'10336'})

    def test_echoed_credential_rejected_without_writing_file(self):
        bad = _sample_raw_odds()
        bad['participant1Name'] = f'Arsenal {TEST_API_KEY}'
        opener = MagicMock()
        opener.open.return_value = _FakeHTTPResponse(bad, status=200, compress_gzip=True)
        out_file = self.root / 'oddspapi-cs-echo.json'
        with self.assertRaises(ValueError):
            op.fetch_correct_score_odds('id1000001761301153', out_file, api_key=TEST_API_KEY, opener=opener)
        self.assertFalse(out_file.exists())

    def test_missing_env_key_exits_cleanly_without_network_calls(self):
        opener = MagicMock()
        out_dir = self.root / 'missing-key-run'
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop(op.ODDSPAPI_API_KEY_ENV, None)
            result = op.collect(
                out_dir,
                competition='eng.1',
                fixture_ids=['id1000001761301153'],
                request_interval_seconds=0,
                opener=opener,
            )
        self.assertEqual(result['status'], 'MISSING_CREDENTIAL')
        self.assertEqual(result['requests'], 0)
        self.assertEqual(opener.open.call_count, 0)
        channel = json.loads((out_dir / 'market-channel.json').read_text(encoding='utf-8'))
        self.assertEqual(channel['status'], 'MISSING_CREDENTIAL')
        self.assertEqual(channel['provider'], 'oddspapi')

    def test_circuit_breaker_stops_immediately_on_401_403_429_and_writes_failed_receipt(self):
        for code in (401, 403, 429):
            with self.subTest(http_status=code):
                called_urls = []

                def failing_open(req, timeout=20):
                    called_urls.append(req.full_url)
                    raise HTTPError(
                        url=req.full_url,
                        code=code,
                        msg='blocked',
                        hdrs=None,
                        fp=io.BytesIO(b'{"error":"limit"}'),
                    )

                opener = MagicMock()
                opener.open.side_effect = failing_open
                out_dir = self.root / f'cb-{code}'
                result = op.collect(
                    out_dir,
                    competition='eng.1',
                    fixture_ids=['id1000001', 'id1000002', 'id1000003'],
                    request_interval_seconds=0,
                    api_key=TEST_API_KEY,
                    opener=opener,
                )
                # Strictly stopped after first request — remaining 2 fixtures NOT called!
                self.assertEqual(len(called_urls), 1)
                self.assertEqual(result['status'], 'STOPPED_UPSTREAM_LIMIT')
                self.assertEqual(result['stopped_reason'], f'ODDSPAPI_HTTP_{code}')
                self.assertEqual(result['attempted_events'], 1)
                self.assertEqual(result['collected_events'], 0)
                self.assertEqual(result['skipped_after_service_stop'], 2)

                meta_text = (out_dir / 'source-metadata.json').read_text(encoding='utf-8')
                self.assertNotIn(TEST_API_KEY, meta_text)
                self.assertNotIn('apiKey', meta_text)
                meta = json.loads(meta_text)
                self.assertEqual(len(meta['odds']), 1)
                self.assertEqual(meta['odds'][0]['status'], 'FAILED')
                self.assertEqual(meta['odds'][0]['http_status'], code)
                self.assertNotIn('file', meta['odds'][0])
                self.assertNotIn('sha256', meta['odds'][0])

    def test_selective_on_demand_espn_flow_queries_only_targeted_fixture(self):
        now = datetime.now(timezone.utc)
        ko = (now + timedelta(hours=3)).replace(microsecond=0).isoformat().replace('+00:00', 'Z')
        changed = (now - timedelta(minutes=8)).replace(microsecond=0).isoformat().replace('+00:00', 'Z')

        board = {
            'leagues': [{'slug': 'eng.1'}],
            'events': [
                {
                    'id': '920001',
                    'date': ko,
                    'season': {'slug': 'regular-season', 'type': 1},
                    'status': {'type': {'state': 'pre', 'completed': False}},
                    'competitions': [{
                        'competitors': [
                            {'homeAway': 'home', 'team': {'id': '359', 'displayName': 'Arsenal'}},
                            {'homeAway': 'away', 'team': {'id': '363', 'displayName': 'Chelsea'}},
                        ],
                    }],
                },
                {
                    'id': '920002',
                    'date': ko,
                    'season': {'slug': 'regular-season', 'type': 1},
                    'status': {'type': {'state': 'pre', 'completed': False}},
                    'competitions': [{
                        'competitors': [
                            {'homeAway': 'home', 'team': {'id': '364', 'displayName': 'Liverpool'}},
                            {'homeAway': 'away', 'team': {'id': '382', 'displayName': 'Manchester City'}},
                        ],
                    }],
                },
            ],
        }
        # Only espn:920001 is in SELECTIVE_SCORE_POOL
        freeze_dir = self.root / 'freezes'
        freeze_dir.mkdir()
        (freeze_dir / 'm1.json').write_text(json.dumps({
            'match_id': 'espn:920001',
            'payload': {'match_alerts': {'score_selectivity': {'selective_score_tier': 'SELECTIVE_SCORE_POOL'}}},
        }), encoding='utf-8')
        (freeze_dir / 'm2.json').write_text(json.dumps({
            'match_id': 'espn:920002',
            'payload': {'match_alerts': {'score_selectivity': {'selective_score_tier': 'HIGH_ENTROPY_SKIP'}}},
        }), encoding='utf-8')

        fixtures_resp = [
            {
                'fixtureId': 'id1000001',
                'sportId': 10,
                'tournamentId': 17,
                'participant1Name': 'Arsenal',
                'participant2Name': 'Chelsea',
                'startTime': ko,
                'statusId': 0,
                'statusName': 'Pre-Game',
                'hasOdds': True,
            },
            {
                'fixtureId': 'id1000002',
                'sportId': 10,
                'tournamentId': 17,
                'participant1Name': 'Liverpool',
                'participant2Name': 'Manchester City',
                'startTime': ko,
                'statusId': 0,
                'statusName': 'Pre-Game',
                'hasOdds': True,
            },
        ]
        odds_resp = _sample_raw_odds('id1000001', kickoff=ko, changed_at=changed)
        called_paths = []

        def fake_open(req, timeout=20):
            parsed = urlsplit(req.full_url)
            called_paths.append(parsed.path)
            if parsed.netloc == 'site.api.espn.com':
                return _FakeHTTPResponse(board, status=200, url=req.full_url)
            if parsed.path == '/v4/fixtures':
                return _FakeHTTPResponse(fixtures_resp, status=200, url=req.full_url, compress_gzip=True)
            if parsed.path == '/v4/odds':
                qs = parse_qs(parsed.query)
                self.assertEqual(qs['fixtureId'], ['id1000001'])
                return _FakeHTTPResponse(odds_resp, status=200, url=req.full_url, compress_gzip=True)
            raise AssertionError(f'unexpected url {req.full_url}')

        opener = MagicMock()
        opener.open.side_effect = fake_open
        out_dir = self.root / 'selective-run'
        result = op.collect(
            out_dir,
            competition='eng.1',
            date=now.strftime('%Y%m%d'),
            selective_from=[freeze_dir],
            request_interval_seconds=0,
            api_key=TEST_API_KEY,
            opener=opener,
        )
        self.assertEqual(result['status'], 'VALIDATED')
        self.assertEqual(result['collected_events'], 1)
        self.assertEqual(result['requests'], 2)  # 1 /v4/fixtures + 1 /v4/odds ONLY
        self.assertEqual(called_paths, ['/apis/site/v2/sports/soccer/eng.1/scoreboard', '/v4/fixtures', '/v4/odds'])
        self.assertTrue((out_dir / 'oddspapi-cs-id1000001.json').is_file())
        self.assertFalse((out_dir / 'oddspapi-cs-id1000002.json').exists())

    def test_requires_explicit_on_demand_target_by_default(self):
        with self.assertRaises(ValueError):
            op.collect(
                self.root / 'no-target',
                competition='eng.1',
                date='20261220',
                api_key=TEST_API_KEY,
            )

    def test_fixtures_endpoint_429_retains_selected_target_and_per_match_failed_receipt(self):
        now = datetime.now(timezone.utc)
        ko = (now + timedelta(hours=3)).replace(microsecond=0).isoformat().replace('+00:00', 'Z')
        board = {
            'leagues': [{'slug': 'eng.1'}],
            'events': [
                {
                    'id': '920001',
                    'date': ko,
                    'season': {'slug': 'regular-season', 'type': 1},
                    'status': {'type': {'state': 'pre', 'completed': False}},
                    'competitions': [{
                        'competitors': [
                            {'homeAway': 'home', 'team': {'id': '359', 'displayName': 'Arsenal'}},
                            {'homeAway': 'away', 'team': {'id': '363', 'displayName': 'Chelsea'}},
                        ],
                    }],
                },
                {
                    'id': '920002',
                    'date': ko,
                    'season': {'slug': 'regular-season', 'type': 1},
                    'status': {'type': {'state': 'pre', 'completed': False}},
                    'competitions': [{
                        'competitors': [
                            {'homeAway': 'home', 'team': {'id': '364', 'displayName': 'Liverpool'}},
                            {'homeAway': 'away', 'team': {'id': '382', 'displayName': 'Manchester City'}},
                        ],
                    }],
                },
            ],
        }

        def fake_open(req, timeout=20):
            parsed = urlsplit(req.full_url)
            if parsed.netloc == 'site.api.espn.com':
                return _FakeHTTPResponse(board, status=200, url=req.full_url)
            if parsed.path == '/v4/fixtures':
                raise HTTPError(
                    url=req.full_url,
                    code=429,
                    msg='rate limited',
                    hdrs=None,
                    fp=io.BytesIO(b'{"error":"rate_limit"}'),
                )
            raise AssertionError(f'unexpected call after /v4/fixtures 429: {req.full_url}')

        opener = MagicMock()
        opener.open.side_effect = fake_open
        out_dir = self.root / 'fixtures-429'
        result = op.collect(
            out_dir,
            competition='eng.1',
            date=now.strftime('%Y%m%d'),
            match_ids=['espn:920001'],
            request_interval_seconds=0,
            api_key=TEST_API_KEY,
            opener=opener,
        )
        self.assertEqual(result['status'], 'STOPPED_UPSTREAM_LIMIT')
        self.assertEqual(result['stopped_reason'], 'ODDSPAPI_HTTP_429')
        self.assertEqual(result['eligible_fixture_count'], 1)
        self.assertEqual(result['failed_events'], 1)
        self.assertEqual(result['target_match_ids'], ['espn:920001'])

        meta_text = (out_dir / 'source-metadata.json').read_text(encoding='utf-8')
        self.assertNotIn(TEST_API_KEY, meta_text)
        self.assertNotIn('apiKey', meta_text)
        meta = json.loads(meta_text)
        self.assertEqual(len(meta['targets']), 1)
        self.assertEqual(meta['targets'][0]['match_id'], 'espn:920001')
        self.assertEqual(meta['fixtures']['status'], 'FAILED')
        self.assertEqual(meta['fixtures']['http_status'], 429)
        self.assertEqual(meta['fixtures']['target_match_ids'], ['espn:920001'])
        self.assertEqual(len(meta['odds']), 1)
        self.assertEqual(meta['odds'][0]['status'], 'FAILED')
        self.assertEqual(meta['odds'][0]['match_id'], 'espn:920001')
        self.assertEqual(meta['odds'][0]['http_status'], 429)
        self.assertEqual(meta['odds'][0]['failed_stage'], 'fixtures_discovery')

    def test_fixtures_empty_or_unmatched_records_per_match_unmatched_discovery(self):
        now = datetime.now(timezone.utc)
        ko = (now + timedelta(hours=3)).replace(microsecond=0).isoformat().replace('+00:00', 'Z')
        board = {
            'leagues': [{'slug': 'eng.1'}],
            'events': [
                {
                    'id': '920001',
                    'date': ko,
                    'season': {'slug': 'regular-season', 'type': 1},
                    'status': {'type': {'state': 'pre', 'completed': False}},
                    'competitions': [{
                        'competitors': [
                            {'homeAway': 'home', 'team': {'id': '359', 'displayName': 'Arsenal'}},
                            {'homeAway': 'away', 'team': {'id': '363', 'displayName': 'Chelsea'}},
                        ],
                    }],
                },
                {
                    'id': '920002',
                    'date': ko,
                    'season': {'slug': 'regular-season', 'type': 1},
                    'status': {'type': {'state': 'pre', 'completed': False}},
                    'competitions': [{
                        'competitors': [
                            {'homeAway': 'home', 'team': {'id': '364', 'displayName': 'Liverpool'}},
                            {'homeAway': 'away', 'team': {'id': '382', 'displayName': 'Manchester City'}},
                        ],
                    }],
                },
            ],
        }
        cases = (
            ('empty_list', [], 'EMPTY_UPSTREAM_FIXTURES', []),
            (
                'other_match_only',
                [{
                    'fixtureId': 'id2000002',
                    'sportId': 10,
                    'tournamentId': 17,
                    'participant1Name': 'Liverpool',
                    'participant2Name': 'Manchester City',
                    'startTime': ko,
                    'statusId': 0,
                    'statusName': 'Pre-Game',
                    'hasOdds': True,
                }],
                'NO_UPSTREAM_MATCH',
                [],
            ),
            (
                'ambiguous_duplicate',
                [
                    {
                        'fixtureId': 'id3000001',
                        'sportId': 10,
                        'tournamentId': 17,
                        'participant1Name': 'Arsenal',
                        'participant2Name': 'Chelsea',
                        'startTime': ko,
                        'statusId': 0,
                        'statusName': 'Pre-Game',
                        'hasOdds': True,
                    },
                    {
                        'fixtureId': 'id3000002',
                        'sportId': 10,
                        'tournamentId': 17,
                        'participant1Name': 'Arsenal',
                        'participant2Name': 'Chelsea',
                        'startTime': ko,
                        'statusId': 0,
                        'statusName': 'Pre-Game',
                        'hasOdds': True,
                    },
                ],
                'AMBIGUOUS_UPSTREAM_MATCH',
                ['id3000001', 'id3000002'],
            ),
        )
        for label, fx_payload, expected_reason, expected_cands in cases:
            with self.subTest(case=label):
                called_paths = []

                def fake_open(req, timeout=20, _payload=fx_payload):
                    parsed = urlsplit(req.full_url)
                    called_paths.append(parsed.path)
                    if parsed.netloc == 'site.api.espn.com':
                        return _FakeHTTPResponse(board, status=200, url=req.full_url)
                    if parsed.path == '/v4/fixtures':
                        return _FakeHTTPResponse(_payload, status=200, url=req.full_url, compress_gzip=True)
                    raise AssertionError(f'unexpected call when unmatched: {req.full_url}')

                opener = MagicMock()
                opener.open.side_effect = fake_open
                out_dir = self.root / f'unmatched-{label}'
                result = op.collect(
                    out_dir,
                    competition='eng.1',
                    date=now.strftime('%Y%m%d'),
                    match_ids=['espn:920001'],
                    request_interval_seconds=0,
                    api_key=TEST_API_KEY,
                    opener=opener,
                )
                self.assertEqual(called_paths, ['/apis/site/v2/sports/soccer/eng.1/scoreboard', '/v4/fixtures'])
                self.assertEqual(result['status'], 'NO_VALID_QUOTES')
                self.assertEqual(result['eligible_fixture_count'], 1)
                self.assertEqual(result['target_match_ids'], ['espn:920001'])
                self.assertEqual(result['attempted_events'], 1)
                self.assertEqual(result['collected_events'], 0)
                self.assertEqual(result['failed_events'], 0)
                self.assertEqual(result['unmatched_events'], 1)
                self.assertEqual(result['requests'], 1)
                self.assertEqual(result['unmatched_targets'], [{
                    'match_id': 'espn:920001',
                    'status': 'UNMATCHED',
                    'reason': expected_reason,
                }])

                meta_text = (out_dir / 'source-metadata.json').read_text(encoding='utf-8')
                self.assertNotIn(TEST_API_KEY, meta_text)
                self.assertNotIn('apiKey', meta_text)
                meta = json.loads(meta_text)
                self.assertEqual(len(meta['targets']), 1)
                self.assertEqual(meta['targets'][0]['match_id'], 'espn:920001')
                self.assertEqual(meta['fixtures']['status'], 'OK')
                self.assertEqual(meta['fixtures']['http_status'], 200)
                self.assertEqual(meta['fixtures']['target_match_ids'], ['espn:920001'])
                self.assertEqual(meta['odds'], [])
                self.assertEqual(len(meta['unmatched_targets']), 1)
                u = meta['unmatched_targets'][0]
                self.assertEqual(u['status'], 'UNMATCHED')
                self.assertEqual(u['reason'], expected_reason)
                self.assertEqual(u['discovery_stage'], 'fixtures_discovery')
                self.assertEqual(u['match_id'], 'espn:920001')
                self.assertEqual(u['home_id'], 'espn:359')
                self.assertEqual(u['away_id'], 'espn:363')
                self.assertEqual(u['home_name'], 'Arsenal')
                self.assertEqual(u['away_name'], 'Chelsea')
                self.assertEqual(u['kickoff_at'], ko)
                self.assertEqual(u['competition'], 'eng.1')
                self.assertEqual(u['tournament_id'], 17)
                self.assertEqual(u['candidate_fixture_ids'], expected_cands)

    def test_upcoming_status_name_accepted_as_pregame(self):
        self.assertTrue(op._is_oddspapi_pregame({'statusId': 0, 'statusName': 'Upcoming'}))
        self.assertFalse(op._is_oddspapi_pregame({'statusId': 1, 'statusName': 'Upcoming'}))
        ko = '2026-12-16T10:00:00.000Z'
        target = {
            'match_id': 'espn:401877526',
            'competition': 'jpn.1',
            'kickoff_at': '2026-12-16T10:00:00Z',
        }
        sides = {
            'home': {'id': '7102', 'displayName': 'Gamba Osaka'},
            'away': {'id': '7476', 'displayName': 'Kashiwa Reysol'},
        }
        fixtures = [{
            'fixtureId': 'id1000019672149912',
            'sportId': 10,
            'tournamentId': 196,
            'participant1Name': 'Gamba Osaka',
            'participant2Name': 'Kashiwa Reysol',
            'startTime': ko,
            'statusId': 0,
            'statusName': 'Upcoming',
            'hasOdds': True,
        }]
        matched = op.match_oddspapi_fixtures(
            fixtures, target, sides, tournament_id=196, cutoff='2026-12-16T06:00:00Z',
        )
        self.assertEqual(len(matched), 1)
        self.assertEqual(matched[0][0], 'id1000019672149912')


if __name__ == '__main__':
    unittest.main()
