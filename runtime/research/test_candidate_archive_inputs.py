"""Offline unit tests for candidate_archive_inputs OddsPapi & backward-compatible archive scanning."""
import copy
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from runtime.research.candidate_archive_inputs import (
    LEAGUE_RUNS,
    load_native_market_index,
    prepare_candidate_fixture,
    supplement_fixture,
)
from runtime.research.score_market_features import score_market_features
from scripts.audit_candidate_feature_coverage import audit


KICKOFF = '2026-12-20T20:00:00Z'
CUTOFF = '2026-12-20T19:00:00Z'
CAPTURED = '2026-12-20T18:55:00Z'
REQUESTED = '2026-12-20T18:54:50Z'
LATE_CAPTURED = '2026-12-20T19:05:00Z'  # After cutoff -> must NOT be mounted
FRESH_CHANGED = '2026-12-20T18:50:00Z'


def _write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(value, sort_keys=True).encode('utf-8')
    path.write_bytes(raw)
    return hashlib.sha256(raw).hexdigest()


def _base_fixture(match_id='espn:920001'):
    return {
        'match_id': match_id,
        'home_id': 'espn:359',
        'away_id': 'espn:363',
        'home': 'Arsenal',
        'away': 'Chelsea',
        'kickoff_at': KICKOFF,
        'cutoff_at': CUTOFF,
        'competition': 'eng.1',
        'cohort': 'eng.1',
        'stage': 'regular',
        'score_basis': 'regulation_90',
    }


def _oddspapi_payload(fid='id1000001761301153', *, home='Arsenal', away='Chelsea',
                      kickoff=KICKOFF, changed_at=FRESH_CHANGED, tournament_id=17):
    return {
        'fixtureId': fid,
        'sportId': 10,
        'tournamentId': tournament_id,
        'participant1Name': home,
        'participant2Name': away,
        'startTime': kickoff,
        'statusId': 0,
        'statusName': 'Pre-Game',
        'bookmakerOdds': {
            'betfair-ex': {
                'bookmakerIsActive': True,
                'markets': {
                    '10336': {
                        'marketActive': True,
                        'outcomes': {
                            '10337': {  # 1:0 (home-fastest: 10336 + 1 + 0*8)
                                'players': {
                                    '0': {
                                        'active': True,
                                        'changedAt': changed_at,
                                        'exchangeMeta': {
                                            'availableToBack': [{'price': 7.4, 'size': 200.0}],
                                            'availableToLay': [{'price': 7.6, 'size': 150.0}],
                                            'tradedVolume': 4200.0,
                                        },
                                    },
                                },
                            },
                            '10346': {  # 2:1 (home-fastest: 10336 + 2 + 1*8)
                                'players': {
                                    '0': {
                                        'active': True,
                                        'changedAt': changed_at,
                                        'exchangeMeta': {
                                            'availableToBack': [{'price': 8.2, 'size': 170.0}],
                                            'availableToLay': [{'price': 8.4, 'size': 130.0}],
                                            'tradedVolume': 3100.0,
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
                    '10336': {
                        'marketActive': True,
                        'outcomes': {
                            '10337': {'players': {'0': {'active': True, 'price': 7.45, 'changedAt': changed_at}}},
                            '10346': {'players': {'0': {'active': True, 'price': 8.25, 'changedAt': changed_at}}},
                        },
                    },
                },
            },
        },
    }


def _create_oddspapi_run(root, run_name, *, fid='id1000001761301153', captured=CAPTURED,
                         include_channel=True, include_identity=True, match_id='espn:920001',
                         failed_http_status=None, tamper_file=False):
    run = root / LEAGUE_RUNS / run_name
    meta = {
        'provider': 'oddspapi',
        'market_id': '10336',
        'bookmakers': ['betfair-ex', 'pinnacle'],
        'odds': [],
    }
    if include_identity:
        board = {
            'leagues': [{'slug': 'eng.1'}],
            'events': [{
                'id': '920001',
                'date': KICKOFF,
                'season': {'slug': 'regular-season', 'type': 1},
                'status': {'type': {'state': 'pre', 'completed': False}},
                'competitions': [{
                    'competitors': [
                        {'homeAway': 'home', 'team': {'id': '359', 'displayName': 'Arsenal'}},
                        {'homeAway': 'away', 'team': {'id': '363', 'displayName': 'Chelsea'}},
                    ],
                }],
            }],
        }
        id_sha = _write_json(run / 'identity.json', board)
        meta['identity'] = {
            'file': 'identity.json',
            'sha256': id_sha,
            'url': 'https://site.api.espn.com/apis/site/v2/sports/soccer/eng.1/scoreboard?dates=20261220&limit=1000',
            'requested_at': REQUESTED,
            'captured_at': captured,
            'fetched_at': captured,
            'http_status': 200,
            'status': 'OK',
        }

    url = f'https://api.oddspapi.io/v4/odds?fixtureId={fid}&bookmakers=betfair-ex%2Cpinnacle'
    if failed_http_status is not None:
        failed = {
            'status': 'FAILED',
            'url': url,
            'provider': 'oddspapi',
            'provider_match_id': fid,
            'market_id': '10336',
            'markets': ['correct_score'],
            'bookmakers': ['betfair-ex', 'pinnacle'],
            'requested_at': REQUESTED,
            'http_status': failed_http_status,
            'failure': {'category': 'RATE_LIMIT', 'http_status': failed_http_status, 'retryable': False},
        }
        if match_id:
            failed['match_id'] = match_id
        meta['odds'].append(failed)
    else:
        payload = _oddspapi_payload(fid)
        sha = _write_json(run / f'oddspapi-cs-{fid}.json', payload)
        if tamper_file:
            (run / f'oddspapi-cs-{fid}.json').write_text('{"tampered":true}', encoding='utf-8')
        entry = {
            'file': f'oddspapi-cs-{fid}.json',
            'sha256': sha,
            'url': url,
            'provider': 'oddspapi',
            'provider_match_id': fid,
            'competition': 'eng.1',
            'tournament_id': 17,
            'market_id': '10336',
            'markets': ['correct_score'],
            'bookmakers': ['betfair-ex', 'pinnacle'],
            'requested_at': REQUESTED,
            'captured_at': captured,
            'fetched_at': captured,
            'http_status': 200,
            'status': 'OK',
        }
        if match_id:
            entry['match_id'] = match_id
        meta['odds'].append(entry)

    _write_json(run / 'source-metadata.json', meta)
    if include_channel:
        _write_json(run / 'market-channel.json', {
            'schema': 'WCPP-MARKET-CHANNEL-1',
            'status': 'STOPPED_UPSTREAM_LIMIT' if failed_http_status else 'VALIDATED',
            'created_at': captured,
            'provider': 'oddspapi',
            'competition': 'eng.1',
            'tournament_id': 17,
            'market_id': '10336',
            'markets': ['correct_score'],
            'bookmakers': ['betfair-ex', 'pinnacle'],
            'snapshots': [],
            'market_model_ready': False,
            'verified_quote_count': 0,
            'quote_time_inferred_from_capture': False,
        })
    return run


class CandidateArchiveInputsOddsPapiTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_prepare_candidate_fixture_attaches_espn_matched_oddspapi_run(self):
        _create_oddspapi_run(self.root, '20261220-eng.1-oddspapi-cs-1855Z')
        idx = load_native_market_index(self.root)
        self.assertEqual(idx.problems, [])
        self.assertEqual(idx.runs['oddspapi:VALIDATED'], 1)

        prepared = prepare_candidate_fixture(_base_fixture(), self.root)
        self.assertIn('score_market_captures', prepared)
        self.assertEqual(len(prepared['score_market_captures']), 1)
        self.assertEqual(prepared['score_market_captures'][0]['provider'], 'oddspapi')
        self.assertNotIn('candidate_market_captures', prepared)

        parsed = score_market_features(prepared)
        self.assertEqual(parsed['correct_score']['status'], 'AVAILABLE')
        self.assertEqual(parsed['correct_score']['source_provider'], 'oddspapi')
        self.assertEqual(parsed['correct_score']['books'], ['betfair-ex', 'pinnacle'])

    def test_prepare_candidate_fixture_attaches_standalone_fixture_id_oddspapi_run_and_resolves_espn_id_tokens(self):
        # Standalone run without market-channel.json or identity.json (collected via --fixture-id)
        _create_oddspapi_run(
            self.root,
            '20261220-eng.1-oddspapi-standalone',
            include_channel=False,
            include_identity=False,
            match_id=None,
        )
        # Fixture uses espn:<id> tokens for home/away and provides ESPN scoreboard in quote_source_evidence
        board = {
            'leagues': [{'slug': 'eng.1'}],
            'events': [{
                'id': '920001',
                'date': KICKOFF,
                'competitions': [{
                    'competitors': [
                        {'homeAway': 'home', 'team': {'id': '359', 'displayName': 'Arsenal'}},
                        {'homeAway': 'away', 'team': {'id': '363', 'displayName': 'Chelsea'}},
                    ],
                }],
            }],
        }
        board_raw = json.dumps(board, sort_keys=True)
        board_sha = hashlib.sha256(board_raw.encode('utf-8')).hexdigest()
        fx = {
            'match_id': 'espn:920001',
            'home': 'espn:359',
            'away': 'espn:363',
            'kickoff_at': KICKOFF,
            'cutoff_at': CUTOFF,
            'competition': 'eng.1',
            'cohort': 'eng.1',
            'stage': 'regular',
            'score_basis': 'regulation_90',
            'quote_source_evidence': {
                board_sha: {
                    'sha256': board_sha,
                    'url': 'https://site.api.espn.com/apis/site/v2/sports/soccer/eng.1/scoreboard?dates=20261220',
                    'captured_at': CAPTURED,
                    'payload': board_raw,
                },
            },
        }
        prepared = prepare_candidate_fixture(fx, self.root)
        self.assertIn('score_market_captures', prepared)
        self.assertEqual(len(prepared['score_market_captures']), 1)
        parsed = score_market_features(prepared)
        self.assertEqual(parsed['correct_score']['status'], 'AVAILABLE')
        self.assertEqual(parsed['correct_score']['source_provider'], 'oddspapi')

    def test_post_cutoff_and_tampered_oddspapi_receipts_not_mounted(self):
        # 1) Capture after cutoff -> excluded by cutoff guard
        late_root = self.root / 'late'
        _create_oddspapi_run(late_root, '20261220-eng.1-oddspapi-late', captured=LATE_CAPTURED)
        prepared_late = prepare_candidate_fixture(_base_fixture(), late_root)
        self.assertNotIn('score_market_captures', prepared_late)

        # 2) Tampered file SHA -> rejected, not mounted
        tamper_root = self.root / 'tamper'
        _create_oddspapi_run(tamper_root, '20261220-eng.1-oddspapi-tamper', tamper_file=True)
        prepared_tamper = prepare_candidate_fixture(_base_fixture(), tamper_root)
        self.assertNotIn('score_market_captures', prepared_tamper)

    def test_failed_oddspapi_receipt_reported_as_requested_missing_receipt_in_coverage_audit(self):
        failed_root = self.root / 'failed-audit'
        _create_oddspapi_run(failed_root, '20261220-eng.1-oddspapi-429', failed_http_status=429)
        fx_path = self.root / 'fx-429.json'
        _write_json(fx_path, _base_fixture())
        report = audit(data_root=failed_root, fixture_paths=[fx_path], include_details=True)
        cs_entry = report['cohorts']['fixture_files']['fixtures'][0]['modes']['retained_at_cutoff']['score_markets']['correct_score']
        self.assertTrue(cs_entry['requested'])
        self.assertEqual(cs_entry['status'], 'UNAVAILABLE')
        self.assertEqual(cs_entry['reason'], 'MISSING_RECEIPT')
        self.assertEqual(cs_entry['source_provider'], 'oddspapi')

    def test_backward_compatibility_when_no_oddspapi_receipts_exist(self):
        empty_data_root = self.root / 'empty-data'
        (empty_data_root / LEAGUE_RUNS).mkdir(parents=True)
        fx = _base_fixture()
        before = copy.deepcopy(fx)
        prepared = prepare_candidate_fixture(fx, empty_data_root)
        self.assertEqual(prepared, before)
        self.assertNotIn('score_market_captures', prepared)
        parsed = score_market_features(prepared)
        self.assertEqual(parsed['correct_score']['status'], 'UNAVAILABLE')
        self.assertEqual(parsed['correct_score']['reason'], 'NOT_REQUESTED')

    def test_mismatched_espn_board_oddspapi_capture_fails_closed_and_standalone_failed_receipt_audited(self):
        # 1) ESPN board says Arsenal vs Chelsea (espn:920001), but oddspapi payload says Liverpool vs Everton
        bad_root = self.root / 'bad-board-binding'
        run = _create_oddspapi_run(bad_root, '20261220-eng.1-oddspapi-mismatch')
        wrong_payload = _oddspapi_payload('id1000001761301153', home='Liverpool', away='Everton')
        wrong_sha = _write_json(run / 'oddspapi-cs-id1000001761301153.json', wrong_payload)
        meta_path = run / 'source-metadata.json'
        meta = json.loads(meta_path.read_text(encoding='utf-8'))
        meta['odds'][0]['sha256'] = wrong_sha
        meta_path.write_text(json.dumps(meta, indent=2), encoding='utf-8')

        idx = load_native_market_index(bad_root)
        self.assertEqual(len(idx.unkeyed_oddspapi_attempts), 0)
        prepared = prepare_candidate_fixture(_base_fixture(), bad_root)
        self.assertNotIn('score_market_captures', prepared)

        # 2) Standalone (--fixture-id, no identity.json) FAILED 429 receipt with match_id -> audited as MISSING_RECEIPT
        sa_fail_root = self.root / 'standalone-429'
        _create_oddspapi_run(
            sa_fail_root,
            '20261220-eng.1-oddspapi-sa-429',
            include_identity=False,
            failed_http_status=429,
        )
        fx_path = self.root / 'fx-sa-429.json'
        _write_json(fx_path, _base_fixture())
        report = audit(data_root=sa_fail_root, fixture_paths=[fx_path], include_details=True)
        cs_entry = report['cohorts']['fixture_files']['fixtures'][0]['modes']['retained_at_cutoff']['score_markets']['correct_score']
        self.assertTrue(cs_entry['requested'])
        self.assertEqual(cs_entry['status'], 'UNAVAILABLE')
        self.assertEqual(cs_entry['reason'], 'MISSING_RECEIPT')
        self.assertEqual(cs_entry['source_provider'], 'oddspapi')

    def test_targeted_fixtures_429_and_timeout_register_target_and_failed_attempt_for_coverage_audit(self):
        from datetime import datetime, timedelta, timezone
        import io
        from unittest.mock import MagicMock
        from urllib.error import HTTPError
        from urllib.parse import urlsplit
        from runtime.automation import oddspapi_correct_score_snapshot as op
        from runtime.automation.test_oddspapi_correct_score_snapshot import _FakeHTTPResponse

        now = datetime.now(timezone.utc)
        ko = (now + timedelta(hours=4)).replace(microsecond=0).isoformat().replace('+00:00', 'Z')
        cutoff = (now + timedelta(hours=1)).replace(microsecond=0).isoformat().replace('+00:00', 'Z')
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
        for label, exc_factory in (
            ('http_429', lambda u: HTTPError(u, 429, 'rate limit', None, io.BytesIO(b'{}'))),
            ('timeout', lambda u: TimeoutError('timed out')),
        ):
            with self.subTest(fixtures_failure=label):
                data_root = self.root / f'fx-fail-{label}'
                run_dir = data_root / LEAGUE_RUNS / f'20261220-eng.1-oddspapi-{label}'

                def fake_open(req, timeout=20, _factory=exc_factory):
                    parsed = urlsplit(req.full_url)
                    if parsed.netloc == 'site.api.espn.com':
                        return _FakeHTTPResponse(board, status=200, url=req.full_url)
                    if parsed.path == '/v4/fixtures':
                        raise _factory(req.full_url)
                    raise AssertionError(f'unexpected request {req.full_url}')

                opener = MagicMock()
                opener.open.side_effect = fake_open
                op.collect(
                    run_dir,
                    competition='eng.1',
                    date=now.strftime('%Y%m%d'),
                    match_ids=['espn:920001'],
                    request_interval_seconds=0,
                    api_key='TEST_ODDSPAPI_FAIL_KEY_123456',
                    opener=opener,
                )
                idx = load_native_market_index(data_root)
                self.assertEqual(idx.problems, [])
                # Exactly 1 target registered and 1 failed attempt recorded for espn:920001
                self.assertEqual(len(idx.targets['oddspapi_correct_score']), 1)
                self.assertIn('espn:920001', idx.targets['oddspapi_correct_score'])
                self.assertEqual(len(idx.attempts['espn:920001']), 1)
                self.assertEqual(len(idx.attempts.get('espn:920002', {})), 0)

                fx = {
                    'match_id': 'espn:920001',
                    'home_id': 'espn:359',
                    'away_id': 'espn:363',
                    'home': 'Arsenal',
                    'away': 'Chelsea',
                    'kickoff_at': ko,
                    'cutoff_at': cutoff,
                    'competition': 'eng.1',
                    'cohort': 'eng.1',
                    'stage': 'regular',
                    'score_basis': 'regulation_90',
                }
                fx_path = self.root / f'fx-{label}.json'
                _write_json(fx_path, fx)
                report = audit(data_root=data_root, fixture_paths=[fx_path], include_details=True)
                cs_entry = report['cohorts']['fixture_files']['fixtures'][0]['modes']['retained_at_cutoff']['score_markets']['correct_score']
                self.assertTrue(cs_entry['requested'])
                self.assertEqual(cs_entry['status'], 'UNAVAILABLE')
                self.assertEqual(cs_entry['reason'], 'MISSING_RECEIPT')
                self.assertEqual(cs_entry['source_provider'], 'oddspapi')
                # Native OddsPapi target cohort also reports denominator=1, requested=1, missing_receipt=1
                native_cs = report['cohorts']['native_oddspapi_targets']['modes']['retained_at_cutoff']['all']['score_markets']['correct_score']
                self.assertEqual(native_cs['total_fixtures'], 1)
                self.assertEqual(native_cs['requested'], 1)
                self.assertEqual(native_cs['missing_receipt'], 1)
                self.assertEqual(native_cs['not_requested'], 0)

    def test_targeted_fixtures_http_200_empty_list_registers_target_and_attempt_not_unrequested(self):
        from datetime import datetime, timedelta, timezone
        from unittest.mock import MagicMock
        from urllib.parse import urlsplit
        from runtime.automation import oddspapi_correct_score_snapshot as op
        from runtime.automation.test_oddspapi_correct_score_snapshot import _FakeHTTPResponse

        now = datetime.now(timezone.utc)
        ko = (now + timedelta(hours=4)).replace(microsecond=0).isoformat().replace('+00:00', 'Z')
        cutoff = (now + timedelta(hours=1)).replace(microsecond=0).isoformat().replace('+00:00', 'Z')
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
            ('empty_200', [], 'NO_UPSTREAM_MATCH'),
            (
                'ambiguous_200',
                [
                    {
                        'fixtureId': 'id4000001',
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
                        'fixtureId': 'id4000002',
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
                'NO_UNIQUE_PROVIDER_EVENT',
            ),
        )
        for label, fx_payload, expected_attempt_status in cases:
            with self.subTest(case=label):
                data_root = self.root / f'fx-unmatched-{label}'
                run_dir = data_root / LEAGUE_RUNS / f'20261220-eng.1-oddspapi-{label}'

                def fake_open(req, timeout=20, _payload=fx_payload):
                    parsed = urlsplit(req.full_url)
                    if parsed.netloc == 'site.api.espn.com':
                        return _FakeHTTPResponse(board, status=200, url=req.full_url)
                    if parsed.path == '/v4/fixtures':
                        return _FakeHTTPResponse(_payload, status=200, url=req.full_url, compress_gzip=True)
                    raise AssertionError(f'unexpected request {req.full_url}')

                opener = MagicMock()
                opener.open.side_effect = fake_open
                collect_res = op.collect(
                    run_dir,
                    competition='eng.1',
                    date=now.strftime('%Y%m%d'),
                    match_ids=['espn:920001'],
                    request_interval_seconds=0,
                    api_key='TEST_ODDSPAPI_EMPTY_KEY_123456',
                    opener=opener,
                )
                self.assertEqual(collect_res['status'], 'NO_VALID_QUOTES')
                self.assertEqual(collect_res['unmatched_events'], 1)

                idx = load_native_market_index(data_root)
                self.assertEqual(idx.problems, [])
                self.assertEqual(idx.runs['oddspapi:NO_VALID_QUOTES'], 1)
                # Archived target count = 1, attempt count = 1 for espn:920001 (and 0 for non-targeted espn:920002)
                self.assertEqual(len(idx.targets['oddspapi_correct_score']), 1)
                self.assertIn('espn:920001', idx.targets['oddspapi_correct_score'])
                self.assertEqual(len(idx.attempts['espn:920001']), 1)
                attempt = next(iter(idx.attempts['espn:920001'].values()))
                self.assertEqual(attempt.status, expected_attempt_status)
                self.assertIsNone(attempt.capture)
                self.assertEqual(len(idx.attempts.get('espn:920002', {})), 0)

                fx = {
                    'match_id': 'espn:920001',
                    'home_id': 'espn:359',
                    'away_id': 'espn:363',
                    'home': 'Arsenal',
                    'away': 'Chelsea',
                    'kickoff_at': ko,
                    'cutoff_at': cutoff,
                    'competition': 'eng.1',
                    'cohort': 'eng.1',
                    'stage': 'regular',
                    'score_basis': 'regulation_90',
                }
                # prepare_candidate_fixture must NOT attach fake score_market_captures
                prepared = prepare_candidate_fixture(fx, data_root)
                self.assertNotIn('score_market_captures', prepared)

                fx_path = self.root / f'fx-{label}.json'
                _write_json(fx_path, fx)
                report = audit(data_root=data_root, fixture_paths=[fx_path], include_details=True)
                self.assertEqual(report['status'], 'OK')
                self.assertEqual(report['input_problems'], [])

                cs_entry = report['cohorts']['fixture_files']['fixtures'][0]['modes']['retained_at_cutoff']['score_markets']['correct_score']
                self.assertTrue(cs_entry['requested'])
                self.assertEqual(cs_entry['status'], 'UNAVAILABLE')
                self.assertEqual(cs_entry['reason'], 'NO_UPSTREAM_MATCH')
                self.assertNotEqual(cs_entry['reason'], 'NOT_REQUESTED')
                self.assertEqual(cs_entry['source_provider'], 'oddspapi')

                native_cs = report['cohorts']['native_oddspapi_targets']['modes']['retained_at_cutoff']['all']['score_markets']['correct_score']
                self.assertEqual(native_cs['total_fixtures'], 1)
                self.assertEqual(native_cs['requested'], 1)
                self.assertEqual(native_cs['available'], 0)
                self.assertEqual(native_cs['no_upstream_match'], 1)
                self.assertEqual(native_cs['not_requested'], 0)
                self.assertEqual(native_cs['reasons'], {'NO_UPSTREAM_MATCH': 1})
                self.assertEqual(native_cs['source_providers'], {'oddspapi': 1})


if __name__ == '__main__':
    unittest.main()
