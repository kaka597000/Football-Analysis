"""Tests for certified API-Football v3 quote contract, snapshot builder, bridge, and drift."""
import copy
from datetime import datetime, timedelta, timezone
import hashlib
import inspect
import io
import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from runtime.automation.api_football_market_snapshot import (
    BASE,
    DEFAULT_REQUEST_INTERVAL_SECONDS,
    ESPN_TEMPLATE,
    build as build_api_football_channel,
    build_arg_parser,
    collect as collect_api_football,
    fetch as fetch_api_football,
    matched_fixtures,
)
from runtime.automation.market_bridge import attach_market_bundle
from runtime.automation.market_snapshot import build as build_odds_channel
from runtime.prediction_service import run as run_prediction
from runtime.quote_contract import (
    API_FOOTBALL_HOST,
    _api_football_quote_rows,
    check_quote_row_event_binding,
    is_certified_quote_host,
    quote_time_authenticity,
    verify_raw_event_binding,
)
from runtime.research.match_alerts import analyze as analyze_alerts


def _write_raw(root, name, payload, url, *, requested_at, captured_at):
    raw = json.dumps(payload, ensure_ascii=False).encode('utf-8')
    (root / name).write_bytes(raw)
    return {
        'file': name,
        'sha256': hashlib.sha256(raw).hexdigest(),
        'url': url,
        'requested_at': requested_at.isoformat(),
        'captured_at': captured_at.isoformat(),
    }


def _espn_board(competition='esp.1', event_id='401882773', kickoff='2026-12-11T20:00:00Z',
                home=('3751', 'Elche'), away=('243', 'Sevilla'),
                season_slug='regular-season', season_type=1):
    return {
        'leagues': [{
            'slug': competition,
            'season': {'type': {'id': str(season_type), 'type': season_type, 'name': 'Regular Season'}},
        }],
        'events': [{
            'id': event_id,
            'date': kickoff,
            'season': {'slug': season_slug, 'type': season_type},
            'status': {'type': {'state': 'pre', 'completed': False}},
            'competitions': [{'competitors': [
                {'homeAway': 'home', 'team': {'id': home[0], 'displayName': home[1]}},
                {'homeAway': 'away', 'team': {'id': away[0], 'displayName': away[1]}},
            ]}],
        }],
    }


def _af_fixtures_payload(fid=1570486, league_id=140, league_name='La Liga',
                         round_name='Regular Season - 16', kickoff='2026-12-11T20:00:00+00:00',
                         home='Elche', away='Sevilla', status_short='NS', errors=None):
    return {
        'get': 'fixtures',
        'errors': [] if errors is None else errors,
        'response': [{
            'fixture': {
                'id': fid,
                'timezone': 'UTC',
                'date': kickoff,
                'status': {'short': status_short},
            },
            'league': {'id': league_id, 'name': league_name, 'season': 2026, 'round': round_name},
            'teams': {'home': {'id': 797, 'name': home}, 'away': {'id': 536, 'name': away}},
        }],
    }


def _af_odds_payload(fid=1570486, league_id=140, kickoff='2026-12-11T20:00:00+00:00',
                     update='2026-12-11T12:30:00+00:00', *,
                     pinnacle_1x2=('4.02', '3.69', '1.97'),
                     betfair_1x2=('4.00', '3.60', '1.95'),
                     bet365_1x2=('4.00', '3.55', '1.93'),
                     soft_1x2=('4.10', '3.50', '1.90'),
                     errors=None):
    def _book(bid, name, h2h, totals_vals):
        return {
            'id': bid,
            'name': name,
            'bets': [
                {'id': 1, 'name': 'Match Winner', 'values': [
                    {'value': 'Home', 'odd': h2h[0]},
                    {'value': 'Draw', 'odd': h2h[1]},
                    {'value': 'Away', 'odd': h2h[2]},
                ]},
                {'id': 5, 'name': 'Goals Over/Under', 'values': totals_vals},
                # First-half market must always be ignored (non-90m scope).
                {'id': 6, 'name': 'Goals Over/Under First Half', 'values': [
                    {'value': 'Over 0.5', 'odd': '1.40'},
                    {'value': 'Under 0.5', 'odd': '3.03'},
                ]},
            ],
        }

    pinnacle_totals = [
        {'value': 'Over 1.5', 'odd': '1.31'},
        {'value': 'Under 1.5', 'odd': '3.70'},
        {'value': 'Over 2.5', 'odd': '1.96'},
        {'value': 'Under 2.5', 'odd': '1.94'},
        {'value': 'Over 3.5', 'odd': '3.40'},
        {'value': 'Under 3.5', 'odd': '1.33'},
    ]
    standard_totals = [
        {'value': 'Over 1.5', 'odd': '1.28'},
        {'value': 'Under 1.5', 'odd': '3.75'},
        {'value': 'Over 2.5', 'odd': '1.91'},
        {'value': 'Under 2.5', 'odd': '1.91'},
    ]
    return {
        'get': 'odds',
        'errors': [] if errors is None else errors,
        'response': [{
            'league': {'id': league_id, 'name': 'La Liga', 'season': 2026},
            'fixture': {'id': fid, 'timezone': 'UTC', 'date': kickoff},
            'update': update,
            'bookmakers': [
                _book(4, 'Pinnacle', pinnacle_1x2, pinnacle_totals),
                _book(3, 'Betfair', betfair_1x2, standard_totals),
                _book(8, 'Bet365', bet365_1x2, standard_totals),
                _book(11, '1xBet', soft_1x2, standard_totals),
            ],
        }],
    }


class ApiFootballMarketSnapshotTests(unittest.TestCase):
    def setUp(self):
        self.kickoff = datetime(2026, 12, 11, 20, 0, tzinfo=timezone.utc)
        self.live_update = datetime(2026, 12, 11, 12, 30, tzinfo=timezone.utc)
        self.live_capture = datetime(2026, 12, 11, 12, 50, tzinfo=timezone.utc)
        self.now = datetime(2026, 12, 11, 12, 55, tzinfo=timezone.utc)

    def _base_fixture(self, *, competition='esp.1', event_id='401882773',
                      home='espn:3751', away='espn:243', cutoff=None):
        return {
            'match_id': f'espn:{event_id}',
            'competition': competition,
            'cohort': competition,
            'stage': 'regular',
            'score_basis': 'regulation_90',
            'home': home,
            'away': away,
            'home_id': home,
            'away_id': away,
            'kickoff_at': self.kickoff.isoformat(),
            'cutoff_at': (cutoff or self.now).isoformat(),
        }

    def _write_af_channel(self, root, *, competition='esp.1', league_id=140,
                          fid=1570486, update_dt=None, capture_dt=None,
                          pinnacle_1x2=('4.02', '3.69', '1.97'),
                          betfair_1x2=('4.00', '3.60', '1.95'),
                          bet365_1x2=('4.00', '3.55', '1.93'),
                          soft_1x2=('4.10', '3.50', '1.90'),
                          home_espn=('3751', 'Elche'), away_espn=('243', 'Sevilla'),
                          home_af='Elche', away_af='Sevilla',
                          round_name='Regular Season - 16'):
        root.mkdir(parents=True, exist_ok=True)
        update_dt = update_dt or self.live_update
        capture_dt = capture_dt or self.live_capture
        req_dt = capture_dt - timedelta(seconds=2)
        frozen_dt = capture_dt + timedelta(seconds=2)

        id_url = f"{ESPN_TEMPLATE.format(competition=competition)}?dates=20261211&limit=1000"
        ev_url = f"{BASE}/fixtures?date=2026-12-11"
        od_url = f"{BASE}/odds?fixture={fid}"
        id_meta = _write_raw(
            root, 'identity.json',
            _espn_board(competition=competition, home=home_espn, away=away_espn, kickoff=self.kickoff.isoformat()),
            id_url, requested_at=req_dt, captured_at=capture_dt,
        )
        ev_meta = _write_raw(
            root, 'events.json',
            _af_fixtures_payload(
                fid=fid, league_id=league_id, round_name=round_name,
                kickoff=self.kickoff.isoformat(), home=home_af, away=away_af,
            ),
            ev_url, requested_at=req_dt, captured_at=capture_dt,
        )
        od_meta = _write_raw(
            root, f'odds-{fid}.json',
            _af_odds_payload(
                fid=fid, league_id=league_id, kickoff=self.kickoff.isoformat(),
                update=update_dt.isoformat(),
                pinnacle_1x2=pinnacle_1x2, betfair_1x2=betfair_1x2,
                bet365_1x2=bet365_1x2, soft_1x2=soft_1x2,
            ),
            od_url, requested_at=req_dt, captured_at=capture_dt,
        )
        channel = build_api_football_channel(
            root, ev_meta, [od_meta], id_meta,
            competition=competition, cutoff=frozen_dt.isoformat(), now=frozen_dt,
        )
        (root / 'source-metadata.json').write_text(
            json.dumps({'identity': id_meta, 'events': ev_meta, 'odds': [od_meta]}), encoding='utf-8',
        )
        (root / 'market-channel.json').write_text(json.dumps(channel), encoding='utf-8')
        return channel

    def test_end_to_end_tier1_formal_prediction_and_bridge_attachment(self):
        self.assertTrue(is_certified_quote_host(f'https://{API_FOOTBALL_HOST}/odds?fixture=1570486'))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            chan_dir = root / '20261211-esp.1-af-live'
            channel = self._write_af_channel(chan_dir)
            self.assertEqual(channel['status'], 'VALIDATED')
            self.assertEqual(channel['provider'], 'api-football')
            self.assertTrue(channel['market_model_ready'])
            self.assertEqual(channel['covered_fixture_count'], 1)
            self.assertEqual(channel['verified_quote_count'], 8)  # 4 books x (1x2 + main totals line)
            self.assertEqual(channel['sharp_books_present'], ['bet365', 'betfair', 'pinnacle'])

            fixture = self._base_fixture()
            attached, audit = attach_market_bundle(fixture, root, now=self.now)
            self.assertEqual(audit['expected_market_quality_tier'], 'tier1_sharp_consensus')
            self.assertEqual(attached['total_quote']['provider'], 'api-football')
            self.assertEqual(attached['total_quote']['bookmaker'], 'pinnacle')
            self.assertEqual(attached['total_quote']['line'], 2.5)
            self.assertEqual(len([s for s in attached['market_snapshots'] if s['market'] == '1x2']), 4)

            # Delete raw files to confirm portable retained evidence carries identity + fixtures + odds.
            shutil.rmtree(chan_dir)
            auth = quote_time_authenticity(attached, require_quote_evidence=True)
            self.assertTrue(auth['authentic'], auth)
            self.assertEqual(auth['certified_hosts'], [API_FOOTBALL_HOST])

            pred = run_prediction(attached)
            self.assertEqual(pred['status'], 'AVAILABLE')
            self.assertTrue(pred['formal_kpi_eligible'], pred)
            self.assertEqual(pred['market_quality_tier'], 'tier1_sharp_consensus')
            self.assertEqual(pred['sharp_book_count'], 3)
            self.assertEqual(pred['wdl'], 'away')

    def test_championship_eng2_builds_and_attaches_cleanly(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            chan_dir = root / '20261211-eng.2-af-live'
            channel = self._write_af_channel(
                chan_dir, competition='eng.2', league_id=40, fid=1563324,
                home_espn=('358', 'Bolton Wanderers'), away_espn=('352', 'Wrexham'),
                home_af='Bolton Wanderers', away_af='Wrexham',
                round_name='Regular Season - 21',
            )
            self.assertTrue(channel['market_model_ready'])
            fixture = self._base_fixture(competition='eng.2', home='espn:358', away='espn:352')
            attached, _ = attach_market_bundle(fixture, root, now=self.now)
            pred = run_prediction(attached)
            self.assertTrue(pred['formal_kpi_eligible'], pred)
            self.assertEqual(pred['market_quality_tier'], 'tier1_sharp_consensus')

    def test_multi_round_api_football_drift_and_cross_host_isolation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            early_dir = root / '20261211-esp.1-af-early'
            live_dir = root / '20261211-esp.1-af-live'
            # Early capture: away favorite much stronger (1.45 -> ~66%), later drifts to 1.72 (~56%, -10pp!).
            self._write_af_channel(
                early_dir,
                update_dt=datetime(2026, 12, 11, 2, 0, tzinfo=timezone.utc),
                capture_dt=datetime(2026, 12, 11, 2, 10, tzinfo=timezone.utc),
                pinnacle_1x2=('7.20', '4.40', '1.45'),
                betfair_1x2=('7.00', '4.30', '1.47'),
                bet365_1x2=('7.00', '4.30', '1.45'),
                soft_1x2=('6.80', '4.20', '1.47'),
            )
            self._write_af_channel(
                live_dir,
                update_dt=self.live_update,
                capture_dt=self.live_capture,
                pinnacle_1x2=('5.00', '3.85', '1.72'),
                betfair_1x2=('4.90', '3.80', '1.73'),
                bet365_1x2=('4.80', '3.75', '1.72'),
                soft_1x2=('4.80', '3.75', '1.72'),
            )
            fixture = self._base_fixture()
            attached, _ = attach_market_bundle(fixture, root, now=self.now)
            history = attached['source_evidence']['alert_history_1x2']
            pool = attached['source_evidence']['alert_history_evidence']
            self.assertEqual(len(history), 4)
            # 3 unique early files: odds + identity + events.
            self.assertEqual(len(pool), 3)
            for row in history:
                for inline_key in ('source_evidence', 'identity_evidence', 'provider_event_evidence'):
                    self.assertNotIn(inline_key, row)
                self.assertIn('capture_receipt', row)
                self.assertIn('identity_receipt', row)
                self.assertIn('provider_event_receipt', row)

            shutil.rmtree(early_dir)
            shutil.rmtree(live_dir)
            pred = run_prediction(attached)
            self.assertTrue(pred['formal_kpi_eligible'])
            alert = analyze_alerts(pred, attached)['upset_alert']
            self.assertIn('FAVORITE_DRIFT_MOVEMENT', alert['triggered_signals'])
            self.assertLess(alert['signals_detail']['favorite_drift_change'], -0.04)
            self.assertEqual(alert['signals_detail']['favorite_drift_evidence']['provider_host'], API_FOOTBALL_HOST)

        # Cross-host isolation: The Odds API early + API-Football live must NOT chain into drift.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            odds_early = root / '20261211-esp.1-odds-early'
            odds_early.mkdir()
            early_q = datetime(2026, 12, 11, 2, 0, tzinfo=timezone.utc)
            early_cap = datetime(2026, 12, 11, 2, 5, tzinfo=timezone.utc)
            early_frozen = datetime(2026, 12, 11, 2, 7, tzinfo=timezone.utc)
            odds_payload = [{
                'id': 'odds-evt-1', 'sport_key': 'soccer_spain_la_liga',
                'commence_time': self.kickoff.isoformat(), 'home_team': 'Elche', 'away_team': 'Sevilla',
                'bookmakers': [{'key': 'pinnacle', 'markets': [
                    {'key': 'h2h', 'last_update': early_q.isoformat(), 'outcomes': [
                        {'name': 'Elche', 'price': 7.2}, {'name': 'Draw', 'price': 4.4}, {'name': 'Sevilla', 'price': 1.45},
                    ]},
                    {'key': 'totals', 'last_update': early_q.isoformat(), 'outcomes': [
                        {'name': 'Over', 'point': 2.5, 'price': 1.92}, {'name': 'Under', 'point': 2.5, 'price': 1.95},
                    ]},
                ]}],
            }]
            o_meta = _write_raw(
                odds_early, 'odds.json', odds_payload,
                'https://api.the-odds-api.com/v4/sports/soccer_spain_la_liga/odds',
                requested_at=early_cap - timedelta(seconds=1), captured_at=early_cap,
            )
            i_meta = _write_raw(
                odds_early, 'identity.json',
                _espn_board(competition='esp.1', kickoff=self.kickoff.isoformat()),
                f"{ESPN_TEMPLATE.format(competition='esp.1')}?dates=20261211&limit=1000",
                requested_at=early_cap - timedelta(seconds=1), captured_at=early_cap,
            )
            o_chan = build_odds_channel(
                odds_early, o_meta, i_meta, cutoff=early_frozen.isoformat(), now=early_frozen,
                competition='esp.1', market_max_age_seconds=3600,
            )
            (odds_early / 'source-metadata.json').write_text(
                json.dumps({'odds': o_meta, 'identity': i_meta}), encoding='utf-8',
            )
            (odds_early / 'market-channel.json').write_text(json.dumps(o_chan), encoding='utf-8')

            af_live = root / '20261211-esp.1-af-live'
            self._write_af_channel(
                af_live, update_dt=self.live_update, capture_dt=self.live_capture,
                pinnacle_1x2=('5.00', '3.85', '1.72'),
                betfair_1x2=('4.90', '3.80', '1.73'),
                bet365_1x2=('4.80', '3.75', '1.72'),
                soft_1x2=('4.80', '3.75', '1.72'),
            )
            attached, _ = attach_market_bundle(self._base_fixture(), root, now=self.now)
            pred = run_prediction(attached)
            alert = analyze_alerts(pred, attached)['upset_alert']
            self.assertNotIn('FAVORITE_DRIFT_MOVEMENT', alert['triggered_signals'])
            self.assertIsNone(alert['signals_detail']['favorite_drift_change'])

    def test_fail_closed_rejections_for_stale_missing_fixtures_mismatch_and_errors(self):
        # 1. Stale update (> 3600s) is rejected by market_bridge.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            chan_dir = root / '20261211-esp.1-af-stale'
            self._write_af_channel(
                chan_dir,
                update_dt=self.now - timedelta(minutes=120),
                capture_dt=self.live_capture,
            )
            attached, audit = attach_market_bundle(self._base_fixture(), root, now=self.now)
            self.assertNotIn('total_quote', attached)
            self.assertEqual(attached.get('market_snapshots', []), [])
            self.assertFalse(audit['selected'] if 'selected' in audit else False)

        # 2. Quote contract fail-closed checks on retained fixture.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            chan_dir = root / '20261211-esp.1-af-live'
            self._write_af_channel(chan_dir)
            base_attached, _ = attach_market_bundle(self._base_fixture(), root, now=self.now)
            ev_sha = json.loads((chan_dir / 'source-metadata.json').read_text(encoding='utf-8'))['events']['sha256']
            od_sha = json.loads((chan_dir / 'source-metadata.json').read_text(encoding='utf-8'))['odds'][0]['sha256']

            # Missing /fixtures provider_event_evidence -> INCOMPLETE, never authentic.
            missing_ev = copy.deepcopy(base_attached)
            missing_ev['quote_source_evidence'].pop(ev_sha)
            binding = check_quote_row_event_binding(missing_ev, missing_ev['total_quote'])
            self.assertEqual(binding['status'], 'INCOMPLETE')
            self.assertIn('MISSING_POSITIVE_EVENT_IDENTITY_EVIDENCE', binding['reasons'])
            self.assertFalse(quote_time_authenticity(missing_ev, require_quote_evidence=True)['authentic'])

            def _replace_payload(fix_obj, old_sha, new_payload, *, is_odds=False):
                raw = json.dumps(new_payload).encode('utf-8')
                new_sha = hashlib.sha256(raw).hexdigest()
                entry = fix_obj['quote_source_evidence'].pop(old_sha)
                entry['payload'] = raw.decode('utf-8')
                if 'sha256' in entry:
                    entry['sha256'] = new_sha
                fix_obj['quote_source_evidence'][new_sha] = entry
                if is_odds:
                    fix_obj['total_quote']['source_sha256'] = new_sha
                    for s in fix_obj['market_snapshots']:
                        s['source_sha256'] = new_sha

            bad_fixture_cases = (
                ('wrong_league', _af_fixtures_payload(league_id=135), 'RAW_EVENT_COMPETITION_MISMATCH'),
                ('playoff_round', _af_fixtures_payload(round_name='Playoffs - Semi-finals'), 'RAW_EVENT_STAGE_MISMATCH'),
                ('swapped_teams', _af_fixtures_payload(home='Sevilla', away='Elche'), 'RAW_EVENT_TEAMS_SWAPPED'),
                # The Odds API alias 'Elche CF' must NOT cross-match under api-football!
                ('no_cross_provider_alias', _af_fixtures_payload(home='Elche CF', away='Sevilla'), 'RAW_EVENT_TEAM_MISMATCH'),
                ('aet_status', _af_fixtures_payload(status_short='AET'), 'NON_REGULATION_90_SCOPE'),
            )
            for label, payload, expected_reason in bad_fixture_cases:
                with self.subTest(case=label):
                    mutated = copy.deepcopy(base_attached)
                    _replace_payload(mutated, ev_sha, payload, is_odds=False)
                    binding = check_quote_row_event_binding(mutated, mutated['total_quote'])
                    self.assertEqual(binding['status'], 'MISMATCH')
                    self.assertIn(expected_reason, binding['reasons'])
                    self.assertFalse(quote_time_authenticity(mutated, require_quote_evidence=True)['authentic'])

            # Non-empty API-Football errors payload on /odds -> rejected fail-closed.
            err_odds = copy.deepcopy(base_attached)
            _replace_payload(
                err_odds, od_sha,
                _af_odds_payload(errors={'requests': 'You have reached the request limit for the day'}),
                is_odds=True,
            )
            self.assertFalse(quote_time_authenticity(err_odds, require_quote_evidence=True)['authentic'])

            # Duplicate conflicting totals line or duplicate bookmaker -> skipped fail-closed.
            dup_odds = _af_odds_payload()
            dup_odds['response'][0]['bookmakers'][0]['bets'][1]['values'].append({'value': 'Over 2.5', 'odd': '2.10'})
            rows = list(_api_football_quote_rows(dup_odds, '1570486'))
            pinnacle_25 = [r for r in rows if r[1] == 'Pinnacle' and r[2] == 'totals' and r[3] == 2.5]
            self.assertEqual(pinnacle_25, [])

    def test_collect_zero_waste_missing_key_and_circuit_breaker(self):
        # 1. Missing credential -> 0 network calls.
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / 'missing'
            with patch.dict(os.environ, {}, clear=True), \
                    patch('runtime.automation.api_football_market_snapshot.fetch',
                          side_effect=AssertionError('must not fetch without credential')):
                res = collect_api_football(out, competition='esp.1', date='20261211', request_interval_seconds=0)
            self.assertEqual(res['status'], 'MISSING_CREDENTIAL')

        # 2. Zero eligible ESPN fixtures -> 0 API-Football requests.
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / 'empty'
            calls = []

            def fake_fetch(url, path, *, credential=None):
                calls.append(url)
                return _write_raw(
                    path.parent, path.name, {'leagues': [{'slug': 'eng.1'}], 'events': []},
                    url, requested_at=self.live_capture - timedelta(seconds=1), captured_at=self.live_capture,
                )

            with patch.dict(os.environ, {'WCPP_API_FOOTBALL_KEY': 'test-af-secret-placeholder'}, clear=False), \
                    patch('runtime.automation.api_football_market_snapshot.fetch', side_effect=fake_fetch):
                res = collect_api_football(out, competition='eng.1', date='20261211', request_interval_seconds=0)
            self.assertEqual(res['status'], 'NO_ELIGIBLE_FIXTURES')
            self.assertEqual(res['requests'], 0)
            self.assertEqual(len(calls), 1)
            self.assertIn('site.api.espn.com', calls[0])

        # 3. HTTP 429 on first of 2 matched fixtures immediately trips same-service circuit breaker.
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / 'cb429'
            now_utc = datetime.now(timezone.utc)
            future_ko = (now_utc + timedelta(hours=6)).replace(microsecond=0).isoformat().replace('+00:00', 'Z')
            future_ko_af = future_ko.replace('Z', '+00:00')
            board = {
                'leagues': [{'slug': 'esp.1', 'season': {'type': {'id': '1', 'type': 1, 'name': 'Regular Season'}}}],
                'events': [
                    {
                        'id': '401882773', 'date': future_ko, 'season': {'slug': 'regular-season', 'type': 1},
                        'status': {'type': {'state': 'pre', 'completed': False}},
                        'competitions': [{'competitors': [
                            {'homeAway': 'home', 'team': {'id': '3751', 'displayName': 'Elche'}},
                            {'homeAway': 'away', 'team': {'id': '243', 'displayName': 'Sevilla'}},
                        ]}],
                    },
                    {
                        'id': '401882774', 'date': future_ko, 'season': {'slug': 'regular-season', 'type': 1},
                        'status': {'type': {'state': 'pre', 'completed': False}},
                        'competitions': [{'competitors': [
                            {'homeAway': 'home', 'team': {'id': '83', 'displayName': 'Barcelona'}},
                            {'homeAway': 'away', 'team': {'id': '86', 'displayName': 'Real Madrid'}},
                        ]}],
                    },
                ],
            }
            af_fx = {
                'get': 'fixtures',
                'errors': [],
                'response': [
                    _af_fixtures_payload(fid=1570486, kickoff=future_ko_af, home='Elche', away='Sevilla')['response'][0],
                    _af_fixtures_payload(fid=1570487, kickoff=future_ko_af, home='Barcelona', away='Real Madrid')['response'][0],
                ],
            }
            af_calls = []

            def fake_fetch(url, path, *, credential=None):
                cap = datetime.now(timezone.utc)
                if 'site.api.espn.com' in url:
                    return _write_raw(path.parent, path.name, board, url,
                                      requested_at=cap - timedelta(seconds=1), captured_at=cap)
                af_calls.append(url)
                if '/fixtures' in url:
                    return _write_raw(path.parent, path.name, af_fx, url,
                                      requested_at=cap - timedelta(seconds=1), captured_at=cap)
                raise HTTPError(url, 429, 'Too Many Requests', {}, io.BytesIO(b'{}'))

            with patch.dict(os.environ, {'WCPP_API_FOOTBALL_KEY': 'test-af-secret-placeholder'}, clear=False), \
                    patch('runtime.automation.api_football_market_snapshot.fetch', side_effect=fake_fetch):
                res = collect_api_football(out, competition='esp.1', date='20261211', request_interval_seconds=0)
            self.assertEqual(res['status'], 'STOPPED_UPSTREAM_LIMIT')
            self.assertEqual(res['stopped_reason'], 'API_FOOTBALL_HTTP_429')
            # 1 /fixtures + 1 failed /odds; must NOT request second fixture's odds!
            self.assertEqual(len(af_calls), 2)

        # 4. fetch() rejects unapproved hosts and credentials in query URLs.
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                fetch_api_football('https://example.com/odds', Path(tmp) / 'bad.json')
            with self.assertRaises(ValueError):
                fetch_api_football(f'{BASE}/odds?apiKey=leaked', Path(tmp) / 'bad2.json')

    def test_jpn1_2026_27_regular_season_and_api_football_reviewed_aliases(self):
        from runtime.automation.api_football_market_snapshot import team_identity as af_team_identity
        from runtime.quote_contract import resolve_reviewed_team_alias

        reviewed_at = datetime.fromisoformat('2026-12-12T14:30:14+08:00')
        before_review = (reviewed_at - timedelta(seconds=1)).isoformat()
        at_review = reviewed_at.isoformat()
        expected_aliases = [
            ('3393', 'Tokyo Verdy 1969', 'Tokyo Verdy'),
            ('7104', 'Shimizu S-Pulse', 'Shimizu S-pulse'),
            ('19001', 'V-Varen Nagasaki', 'V-varen Nagasaki'),
            ('7111', 'JEF United Ichihara-Chiba', 'JEF United Chiba'),
            ('7115', 'Kashima Antlers', 'Kashima'),
            ('3385', 'Urawa Red Diamonds', 'Urawa'),
        ]
        for espn_id, espn_name, af_name in expected_aliases:
            with self.subTest(espn_id=espn_id, af_name=af_name):
                team = {'id': espn_id, 'displayName': espn_name}
                matched = af_team_identity(team, af_name, at_review, 'jpn.1')
                self.assertIsNotNone(matched)
                self.assertEqual(matched['espn_id'], espn_id)
                self.assertEqual(matched['provider_name'], af_name)
                # Strict review-time, espn_id, competition, and provider isolation
                self.assertIsNone(af_team_identity(team, af_name, before_review, 'jpn.1'))
                self.assertIsNone(af_team_identity({'id': '999999', 'displayName': espn_name}, af_name, at_review, 'jpn.1'))
                self.assertIsNone(af_team_identity(team, af_name, at_review, 'aus.1'))

                qc_rule = resolve_reviewed_team_alias(
                    {'id': espn_id, 'name': espn_name}, af_name,
                    competition='jpn.1', provider='api-football', cutoff=at_review,
                )
                self.assertIsNotNone(qc_rule)
                self.assertEqual(qc_rule['cohort'], 'jpn.1')
                self.assertIn('api-football', qc_rule['provider'])
                self.assertIsNone(resolve_reviewed_team_alias(
                    {'id': espn_id, 'name': espn_name}, af_name,
                    competition='jpn.1', provider='api-football', cutoff=before_review,
                ))
                self.assertIsNone(resolve_reviewed_team_alias(
                    {'id': espn_id, 'name': espn_name}, af_name,
                    competition='jpn.1', provider='infersports', cutoff=at_review,
                ))

        # End-to-end J1 League 2026-27 (season.type.id='4', name='Regular Season', slug='regular-season')
        # with an api-football reviewed alias (Urawa Red Diamonds <-> Urawa) must build, bridge, and certify.
        ko = datetime(2026, 12, 13, 6, 0, tzinfo=timezone.utc)
        now = datetime(2026, 12, 13, 4, 0, tzinfo=timezone.utc)
        upd = (now - timedelta(minutes=25)).isoformat()
        board = {
            'leagues': [{
                'slug': 'jpn.1',
                'season': {
                    'year': 2026,
                    'displayName': '2026-27 Japanese J1 League',
                    'type': {'id': '4', 'type': 14287, 'name': 'Regular Season', 'abbreviation': 'Regular Season'},
                },
            }],
            'events': [{
                'id': '401877508',
                'date': ko.isoformat().replace('+00:00', 'Z'),
                'season': {'year': 2026, 'type': 14287, 'slug': 'regular-season'},
                'status': {'type': {'state': 'pre', 'completed': False}},
                'competitions': [{'competitors': [
                    {'homeAway': 'home', 'team': {'id': '3385', 'displayName': 'Urawa Red Diamonds'}},
                    {'homeAway': 'away', 'team': {'id': '7112', 'displayName': 'Kawasaki Frontale'}},
                ]}],
            }],
        }
        af_fx = _af_fixtures_payload(
            fid=1556189, league_id=98, league_name='J1 League',
            round_name='Regular Season - 19',
            kickoff=ko.isoformat(), home='Urawa', away='Kawasaki Frontale',
        )
        af_odds = _af_odds_payload(fid=1556189, league_id=98, kickoff=ko.isoformat(), update=upd)

        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = Path(tmp) / 'runs'
            run_dir = runs_dir / '20261213-jpn.1-live-apifootball'
            run_dir.mkdir(parents=True)
            req_t = now - timedelta(seconds=10)
            cap_t = now - timedelta(seconds=5)
            id_meta = _write_raw(
                run_dir, 'identity.json', board,
                ESPN_TEMPLATE.format(competition='jpn.1') + '?dates=20261213&limit=1000',
                requested_at=req_t, captured_at=cap_t,
            )
            ev_meta = _write_raw(
                run_dir, 'events.json', af_fx,
                f'{BASE}/fixtures?date=2026-12-13',
                requested_at=req_t, captured_at=cap_t,
            )
            od_meta = _write_raw(
                run_dir, 'odds-1556189.json', af_odds,
                f'{BASE}/odds?fixture=1556189',
                requested_at=req_t, captured_at=cap_t,
            )
            channel = build_api_football_channel(
                run_dir, ev_meta, [od_meta], id_meta,
                competition='jpn.1', cutoff=now.isoformat(), now=now,
            )
            self.assertEqual(channel['status'], 'VALIDATED')
            self.assertTrue(channel['market_model_ready'])
            self.assertEqual(channel['eligible_fixture_count'], 1)
            self.assertEqual(channel['covered_fixture_count'], 1)
            self.assertEqual(channel['snapshots'][0]['target']['stage'], 'regular')
            (run_dir / 'market-channel.json').write_text(json.dumps(channel), encoding='utf-8')

            fixture = {
                'match_id': 'espn:401877508',
                'competition': 'jpn.1',
                'cohort': 'jpn.1',
                'stage': 'regular',
                'score_basis': 'regulation_90',
                'home': 'espn:3385',
                'away': 'espn:7112',
                'home_id': 'espn:3385',
                'away_id': 'espn:7112',
                'home_name': 'Urawa Red Diamonds',
                'away_name': 'Kawasaki Frontale',
                'kickoff_at': ko.isoformat(),
                'cutoff_at': now.isoformat(),
            }
            attached, attach_meta = attach_market_bundle(fixture, market_dir=runs_dir, now=now)
            self.assertEqual(attach_meta['status'], 'ATTACHED')
            pred = run_prediction(attached)
            self.assertEqual(pred['status'], 'AVAILABLE')
            self.assertTrue(pred['formal_kpi_eligible'])
            self.assertEqual(pred['market_quality_tier'], 'tier1_sharp_consensus')

            # Backdating before reviewed_at must still reject the alias cleanly
            early_now = reviewed_at - timedelta(minutes=5)
            early_ko = early_now + timedelta(hours=2)
            early_board = copy.deepcopy(board)
            early_board['events'][0]['date'] = early_ko.astimezone(timezone.utc).isoformat().replace('+00:00', 'Z')
            early_fx = _af_fixtures_payload(
                fid=1556189, league_id=98, league_name='J1 League',
                round_name='Regular Season - 19',
                kickoff=early_ko.astimezone(timezone.utc).isoformat(), home='Urawa', away='Kawasaki Frontale',
            )
            early_od = _af_odds_payload(
                fid=1556189, league_id=98,
                kickoff=early_ko.astimezone(timezone.utc).isoformat(),
                update=(early_now - timedelta(minutes=10)).astimezone(timezone.utc).isoformat(),
            )
            early_dir = Path(tmp) / 'early'
            early_dir.mkdir()
            e_req = early_now.astimezone(timezone.utc) - timedelta(seconds=10)
            e_cap = early_now.astimezone(timezone.utc) - timedelta(seconds=5)
            e_id = _write_raw(early_dir, 'identity.json', early_board,
                              ESPN_TEMPLATE.format(competition='jpn.1') + '?dates=20261212&limit=1000',
                              requested_at=e_req, captured_at=e_cap)
            e_ev = _write_raw(early_dir, 'events.json', early_fx,
                              f'{BASE}/fixtures?date=2026-12-12',
                              requested_at=e_req, captured_at=e_cap)
            e_od = _write_raw(early_dir, 'odds-1556189.json', early_od,
                              f'{BASE}/odds?fixture=1556189',
                              requested_at=e_req, captured_at=e_cap)
            early_ch = build_api_football_channel(
                early_dir, e_ev, [e_od], e_id,
                competition='jpn.1',
                cutoff=early_now.astimezone(timezone.utc).isoformat(),
                now=early_now.astimezone(timezone.utc),
            )
            self.assertFalse(early_ch['market_model_ready'])
            self.assertEqual(early_ch['covered_fixture_count'], 0)

    def test_default_request_interval_is_10s_in_collect_and_cli(self):
        self.assertEqual(DEFAULT_REQUEST_INTERVAL_SECONDS, 10.0)
        sig = inspect.signature(collect_api_football)
        self.assertEqual(sig.parameters['request_interval_seconds'].default, 10.0)
        cli_args = build_arg_parser().parse_args(['--out', 'dummy'])
        self.assertEqual(cli_args.request_interval_seconds, 10.0)

        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / 'default_sleep'
            now_utc = datetime.now(timezone.utc)
            future_ko = (now_utc + timedelta(hours=6)).replace(microsecond=0)
            future_ko_z = future_ko.isoformat().replace('+00:00', 'Z')
            future_ko_af = future_ko.isoformat()
            board = _espn_board(competition='esp.1', event_id='401882773', kickoff=future_ko_z)
            af_fx = _af_fixtures_payload(fid=1570486, kickoff=future_ko_af)
            af_od = _af_odds_payload(
                fid=1570486, kickoff=future_ko_af,
                update=(now_utc - timedelta(minutes=10)).isoformat(),
            )
            sleeps = []

            def fake_fetch(url, path, *, credential=None):
                cap = datetime.now(timezone.utc)
                if 'site.api.espn.com' in url:
                    return _write_raw(path.parent, path.name, board, url,
                                      requested_at=cap - timedelta(seconds=1), captured_at=cap)
                if '/fixtures' in url:
                    return _write_raw(path.parent, path.name, af_fx, url,
                                      requested_at=cap - timedelta(seconds=1), captured_at=cap)
                return _write_raw(path.parent, path.name, af_od, url,
                                  requested_at=cap - timedelta(seconds=1), captured_at=cap)

            with patch.dict(os.environ, {'WCPP_API_FOOTBALL_KEY': 'test-af-secret-placeholder'}, clear=False), \
                    patch('runtime.automation.api_football_market_snapshot.fetch', side_effect=fake_fetch), \
                    patch('runtime.automation.api_football_market_snapshot.time.sleep', side_effect=sleeps.append):
                res = collect_api_football(out, competition='esp.1', date='20261211')
            self.assertEqual(res['status'], 'VALIDATED')
            self.assertEqual(sleeps, [10.0])

    def test_fixture_status_strict_ns_allowlist_in_collector_and_quote_contract(self):
        target = {
            'match_id': 'espn:401882773',
            'competition': 'esp.1',
            'cohort': 'esp.1',
            'stage': 'regular',
            'home_id': 'espn:3751',
            'away_id': 'espn:243',
            'kickoff_at': '2026-12-11T20:00:00Z',
            'cutoff_at': self.now.isoformat(),
        }
        sides = {
            'home': {'id': '3751', 'displayName': 'Elche'},
            'away': {'id': '243', 'displayName': 'Sevilla'},
        }
        fixture = {
            'match_id': 'espn:401882773',
            'competition': 'esp.1',
            'cohort': 'esp.1',
            'stage': 'regular',
            'score_basis': 'regulation_90',
            'home': 'Elche',
            'away': 'Sevilla',
            'home_id': 'espn:3751',
            'away_id': 'espn:243',
            'kickoff_at': '2026-12-11T20:00:00Z',
            'cutoff_at': self.now.isoformat(),
        }
        item = {
            'provider_match_id': '1570486',
            'period': 'regulation_90',
            'bookmaker': 'pinnacle',
            'market': '1x2',
            'source_url': f'{BASE}/odds?fixture=1570486',
        }
        odds_payload = _af_odds_payload(fid=1570486)

        # NS passes both matched_fixtures and verify_raw_event_binding.
        ns_fx = _af_fixtures_payload(fid=1570486, status_short='NS')
        self.assertEqual(
            len(matched_fixtures([('1570486', ns_fx['response'][0])], target, sides,
                                 league_id=140, cutoff=self.now.isoformat())),
            1,
        )
        ns_bind = verify_raw_event_binding(
            fixture, item, odds_payload, API_FOOTBALL_HOST, extra_events=[ns_fx],
        )
        self.assertEqual(ns_bind['status'], 'CONFIRMED')

        # Non-NS statuses (PST, TBD, SUSP, INT, 1H, HT, 2H, FT, CANC, empty, None, missing status)
        # must be skipped by matched_fixtures and fail-closed with RAW_EVENT_NOT_SCHEDULED in quote_contract.
        non_ns_cases = [
            ('PST', lambda e: e['fixture'].update(status={'short': 'PST'})),
            ('TBD', lambda e: e['fixture'].update(status={'short': 'TBD'})),
            ('SUSP', lambda e: e['fixture'].update(status={'short': 'SUSP'})),
            ('INT', lambda e: e['fixture'].update(status={'short': 'INT'})),
            ('1H', lambda e: e['fixture'].update(status={'short': '1H'})),
            ('HT', lambda e: e['fixture'].update(status={'short': 'HT'})),
            ('2H', lambda e: e['fixture'].update(status={'short': '2H'})),
            ('FT', lambda e: e['fixture'].update(status={'short': 'FT'})),
            ('CANC', lambda e: e['fixture'].update(status={'short': 'CANC'})),
            ('empty_short', lambda e: e['fixture'].update(status={'short': ''})),
            ('none_short', lambda e: e['fixture'].update(status={'short': None})),
            ('missing_short', lambda e: e['fixture'].update(status={})),
            ('missing_status', lambda e: e['fixture'].pop('status', None)),
        ]
        for label, mutate in non_ns_cases:
            with self.subTest(status_case=label):
                fx_payload = _af_fixtures_payload(fid=1570486, status_short='NS')
                mutate(fx_payload['response'][0])
                self.assertEqual(
                    matched_fixtures([('1570486', fx_payload['response'][0])], target, sides,
                                     league_id=140, cutoff=self.now.isoformat()),
                    [],
                )
                res = verify_raw_event_binding(
                    fixture, item, odds_payload, API_FOOTBALL_HOST, extra_events=[fx_payload],
                )
                self.assertEqual(res['status'], 'MISMATCH')
                self.assertIn('RAW_EVENT_NOT_SCHEDULED', res['mismatch_reasons'])

        # AET and PEN must still be skipped in matched_fixtures and report NON_REGULATION_90_SCOPE.
        for extra_status in ('AET', 'PEN'):
            with self.subTest(status_case=extra_status):
                fx_payload = _af_fixtures_payload(fid=1570486, status_short=extra_status)
                self.assertEqual(
                    matched_fixtures([('1570486', fx_payload['response'][0])], target, sides,
                                     league_id=140, cutoff=self.now.isoformat()),
                    [],
                )
                res = verify_raw_event_binding(
                    fixture, item, odds_payload, API_FOOTBALL_HOST, extra_events=[fx_payload],
                )
                self.assertEqual(res['status'], 'MISMATCH')
                self.assertIn('NON_REGULATION_90_SCOPE', res['mismatch_reasons'])

    def test_market_max_age_seconds_enforced_at_collect_and_build_entry(self):
        invalid_values = (3601, 0, -1, True, False, 3600.0)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for idx, bad_age in enumerate(invalid_values):
                with self.subTest(fn='collect', bad_age=bad_age):
                    out = root / f'collect_{idx}'
                    with self.assertRaises(ValueError):
                        collect_api_football(
                            out, competition='esp.1', date='20261211',
                            market_max_age_seconds=bad_age, request_interval_seconds=0,
                        )
                    self.assertFalse(out.exists())
                with self.subTest(fn='build', bad_age=bad_age):
                    with self.assertRaises(ValueError):
                        build_api_football_channel(
                            root, {}, [], {},
                            competition='esp.1', cutoff=self.now.isoformat(), now=self.now,
                            market_max_age_seconds=bad_age,
                        )

    def test_unbound_or_conflicting_odds_response_circuit_breaks_batch(self):
        now_utc = datetime.now(timezone.utc)
        future_ko = (now_utc + timedelta(hours=6)).replace(microsecond=0)
        future_ko_z = future_ko.isoformat().replace('+00:00', 'Z')
        future_ko_af = future_ko.isoformat()
        board = {
            'leagues': [{'slug': 'esp.1', 'season': {'type': {'id': '1', 'type': 1, 'name': 'Regular Season'}}}],
            'events': [
                {
                    'id': '401882773', 'date': future_ko_z, 'season': {'slug': 'regular-season', 'type': 1},
                    'status': {'type': {'state': 'pre', 'completed': False}},
                    'competitions': [{'competitors': [
                        {'homeAway': 'home', 'team': {'id': '3751', 'displayName': 'Elche'}},
                        {'homeAway': 'away', 'team': {'id': '243', 'displayName': 'Sevilla'}},
                    ]}],
                },
                {
                    'id': '401882774', 'date': future_ko_z, 'season': {'slug': 'regular-season', 'type': 1},
                    'status': {'type': {'state': 'pre', 'completed': False}},
                    'competitions': [{'competitors': [
                        {'homeAway': 'home', 'team': {'id': '83', 'displayName': 'Barcelona'}},
                        {'homeAway': 'away', 'team': {'id': '86', 'displayName': 'Real Madrid'}},
                    ]}],
                },
            ],
        }
        af_fx = {
            'get': 'fixtures',
            'errors': [],
            'response': [
                _af_fixtures_payload(fid=1570486, kickoff=future_ko_af, home='Elche', away='Sevilla')['response'][0],
                _af_fixtures_payload(fid=1570487, kickoff=future_ko_af, home='Barcelona', away='Real Madrid')['response'][0],
            ],
        }
        upd = (now_utc - timedelta(minutes=10)).isoformat()
        valid_entry = _af_odds_payload(fid=1570486, kickoff=future_ko_af, update=upd)['response'][0]
        second_valid_odds = _af_odds_payload(fid=1570487, kickoff=future_ko_af, update=upd)
        wrong_fid_entry = _af_odds_payload(fid=9999999, kickoff=future_ko_af, update=upd)['response'][0]
        bool_fid_entry = copy.deepcopy(valid_entry)
        bool_fid_entry['fixture']['id'] = True

        # Empty response list with no errors means no pre-match odds posted yet for fixture 1:
        # must NOT circuit-break; skip fixture 1 and collect valid odds for fixture 2.
        with self.subTest(case='empty_response_continues_batch'), tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / 'empty_continues'
            af_calls = []

            def fake_fetch_empty_first(url, path, *, credential=None):
                cap = datetime.now(timezone.utc)
                if 'site.api.espn.com' in url:
                    return _write_raw(path.parent, path.name, board, url,
                                      requested_at=cap - timedelta(seconds=1), captured_at=cap)
                af_calls.append(url)
                if '/fixtures' in url:
                    return _write_raw(path.parent, path.name, af_fx, url,
                                      requested_at=cap - timedelta(seconds=1), captured_at=cap)
                if 'fixture=1570486' in url:
                    return _write_raw(path.parent, path.name, {'get': 'odds', 'errors': [], 'response': []}, url,
                                      requested_at=cap - timedelta(seconds=1), captured_at=cap)
                return _write_raw(path.parent, path.name, second_valid_odds, url,
                                  requested_at=cap - timedelta(seconds=1), captured_at=cap)

            with patch.dict(os.environ, {'WCPP_API_FOOTBALL_KEY': 'test-af-secret-placeholder'}, clear=False), \
                    patch('runtime.automation.api_football_market_snapshot.fetch', side_effect=fake_fetch_empty_first):
                res = collect_api_football(out, competition='esp.1', date='20261211', request_interval_seconds=0)

            self.assertNotEqual(res['status'], 'STOPPED_UPSTREAM_LIMIT')
            self.assertEqual(res['status'], 'VALIDATED')
            self.assertNotIn('stopped_reason', res)
            self.assertTrue(res['market_model_ready'])
            self.assertEqual(res['covered_fixture_count'], 1)
            self.assertGreater(res['verified_quote_count'], 0)
            self.assertEqual(len(af_calls), 3)
            self.assertIn('fixture=1570486', af_calls[1])
            self.assertIn('fixture=1570487', af_calls[2])
            meta = json.loads((out / 'source-metadata.json').read_text(encoding='utf-8'))
            self.assertEqual([m['file'] for m in meta['odds']], ['odds-1570486.json', 'odds-1570487.json'])
            self.assertEqual([s['target']['match_id'] for s in res['snapshots']], ['espn:401882774'])

        # Non-list response or non-empty response lacking a unique bound fixture.id must still circuit-break.
        bad_payloads = [
            ('non_list_response', {'get': 'odds', 'errors': [], 'response': {}}),
            ('wrong_fixture_id', {'get': 'odds', 'errors': [], 'response': [wrong_fid_entry]}),
            ('bool_fixture_id', {'get': 'odds', 'errors': [], 'response': [bool_fid_entry]}),
            ('duplicate_entries', {'get': 'odds', 'errors': [], 'response': [valid_entry, copy.deepcopy(valid_entry)]}),
            ('mixed_other_fixture', {'get': 'odds', 'errors': [], 'response': [valid_entry, wrong_fid_entry]}),
        ]
        for label, bad_odds in bad_payloads:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as tmp:
                out = Path(tmp) / label
                af_calls = []

                def fake_fetch(url, path, *, credential=None, _bad=bad_odds):
                    cap = datetime.now(timezone.utc)
                    if 'site.api.espn.com' in url:
                        return _write_raw(path.parent, path.name, board, url,
                                          requested_at=cap - timedelta(seconds=1), captured_at=cap)
                    af_calls.append(url)
                    if '/fixtures' in url:
                        return _write_raw(path.parent, path.name, af_fx, url,
                                          requested_at=cap - timedelta(seconds=1), captured_at=cap)
                    return _write_raw(path.parent, path.name, _bad, url,
                                      requested_at=cap - timedelta(seconds=1), captured_at=cap)

                with patch.dict(os.environ, {'WCPP_API_FOOTBALL_KEY': 'test-af-secret-placeholder'}, clear=False), \
                        patch('runtime.automation.api_football_market_snapshot.fetch', side_effect=fake_fetch):
                    res = collect_api_football(out, competition='esp.1', date='20261211', request_interval_seconds=0)

                self.assertEqual(res['status'], 'STOPPED_UPSTREAM_LIMIT')
                self.assertEqual(res['stopped_reason'], 'API_FOOTBALL_UNBOUND_ODDS_RESPONSE')
                self.assertFalse(res['market_model_ready'])
                self.assertEqual(res['verified_quote_count'], 0)
                # Must stop immediately after 1 /fixtures + 1 unbound /odds (never requesting 2nd fixture).
                self.assertEqual(len(af_calls), 2)
                self.assertIn('fixture=1570486', af_calls[1])
                meta = json.loads((out / 'source-metadata.json').read_text(encoding='utf-8'))
                self.assertEqual(meta['odds'], [])


if __name__ == '__main__':
    unittest.main()
