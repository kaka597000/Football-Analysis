"""Offline synthetic-contract tests; these fixtures are never production freezes."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

if __package__:
    from . import infer_market_snapshot as adapter
    from . import market_bridge
    from . import market_snapshot as odds_api_adapter
    from .. import prediction_service, quote_contract
else:
    import infer_market_snapshot as adapter
    import market_bridge
    import market_snapshot as odds_api_adapter
    import prediction_service
    import quote_contract


class FixedClock(datetime):
    @classmethod
    def now(cls, tz=None):
        return cls(2026, 11, 12, 15, 46, tzinfo=timezone.utc)


class InferSnapshotTests(unittest.TestCase):
    now = FixedClock.now()

    def inputs(self):
        events = {'data': [{'id': 'evt_SYNTHETIC', 'sport': 'football',
                           'league': {'id': 'lg_BEJAVP29', 'name': 'UEFANLA'},
                           'home_team': {'id': 'tm_HOME', 'name': 'Home'},
                           'away_team': {'id': 'tm_AWAY', 'name': 'Away'},
                           'scheduled_at': '2026-11-12T17:00:00Z', 'status': 'scheduled'}],
                  'page': {'next_cursor': None}}
        odds = {'event_id': 'evt_SYNTHETIC', 'as_of': '2026-11-12T15:45:00Z', 'stale': False,
                'odds': [{'bookmaker': 'crown', 'market_type': 'totals', 'period': 'full_time',
                          'line': 2.5, 'handicap_components': None,
                          'prices': {'over': 1.9, 'under': 2.01}, 'format': 'decimal',
                          'status': 'open', 'as_of': '2026-11-12T15:40:00Z'}]}
        board = {'leagues': [{'slug': 'uefa.nations'}], 'events': [{
            'id': 'SYNTHETIC', 'date': '2026-11-12T17:00Z', 'season': {'slug': 'league-phase', 'type': {'id': '1'}},
            'status': {'type': {'state': 'pre', 'completed': False}},
            'competitions': [{'group': {'name': 'Group A1'}, 'competitors': [
                {'homeAway': 'home', 'team': {'id': '10', 'displayName': 'Home'}},
                {'homeAway': 'away', 'team': {'id': '20', 'displayName': 'Away'}}]}]}]}
        return events, odds, board

    def metadata(self, root, name, data, url):
        path = root / name
        path.write_text(json.dumps(data))
        return {'file': name, 'sha256': hashlib.sha256(path.read_bytes()).hexdigest(), 'url': url,
                'requested_at': '2026-11-12T15:44:59Z', 'captured_at': '2026-11-12T15:45:00Z'}

    def fixtures(self):
        return [{'match_id': 'espn:SYNTHETIC', 'competition': 'uefa.nations',
                 'cohort': 'uefa.nations:A:league-phase', 'stage': 'league-phase',
                 'home': 'espn:10', 'away': 'espn:20', 'kickoff_at': '2026-11-12T17:00Z'}]

    def run_case(self, mutate=lambda e, o, b: None, *, modify_meta=None, fixtures=None, now=None,
                 identity_review_at=None):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            events, odds, board = self.inputs()
            mutate(events, odds, board)
            metas = [self.metadata(root, 'events.json', events, adapter.BASE + '/v1/events?limit=50'),
                     self.metadata(root, 'odds.json', odds, adapter.BASE + '/v1/events/evt_SYNTHETIC/odds'),
                     self.metadata(root, 'identity.json', board, adapter.ESPN)]
            if modify_meta:
                modify_meta(root, metas)
            now = now or self.now
            return adapter.build(root, *metas, cutoff=now.isoformat(), now=now, fixtures=fixtures,
                                 identity_review_at=identity_review_at)

    def test_offline_identity_review_label_survives_snapshot_copy(self):
        live = self.run_case()['snapshots'][0]
        historical = self.run_case(identity_review_at='2026-11-18T00:00:00Z')['snapshots'][0]
        self.assertNotIn('retrospective_identity_replay', live['claims'])
        self.assertTrue(historical['claims']['retrospective_identity_replay'])
        self.assertEqual(historical['snapshot_sha256'],
                         adapter.digest({k: v for k, v in historical.items() if k != 'snapshot_sha256'}))
        self.assertNotEqual(live['snapshot_sha256'], historical['snapshot_sha256'])

    def test_multiple_alias_reviews_for_one_team_are_time_and_id_bound(self):
        team = {'id': '10', 'displayName': 'Home'}
        rules = [{'espn_name': 'Home', 'espn_id': '10', 'provider_name': alias, 'reviewed_at': stamp}
                 for alias, stamp in [('First', '2026-11-11T12:00Z'), ('Second', '2026-11-13T12:00Z')]]
        with patch.object(adapter, 'ALIAS_REVIEWS', rules):
            for name, expected in [('Home', True), ('First', True), ('Second', False), ('Other', False)]:
                self.assertEqual(adapter.team_identity(team, name, self.now.isoformat()), expected)
            self.assertTrue(adapter.team_identity(team, 'Second', rules[1]['reviewed_at']))
            self.assertFalse(adapter.team_identity(dict(team, id='99'), 'First', self.now.isoformat()))

    def test_complete_quote_preserves_row_time_and_full_identity(self):
        result = self.run_case(fixtures=self.fixtures())
        self.assertTrue(result['market_model_ready'])
        self.assertEqual(result['verified_quote_count'], 1)
        snap = result['snapshots'][0]
        self.assertEqual(snap['target']['cohort'], 'uefa.nations:A:league-phase')
        self.assertEqual(snap['target']['stage'], 'league-phase')
        self.assertEqual(snap['target']['competition'], 'uefa.nations')
        self.assertEqual(snap['policy']['market_max_age_seconds'], 3600)
        row = snap['observations'][0]
        self.assertEqual(row['value']['quoted_at'], '2026-11-12T15:40:00Z')
        self.assertNotEqual(row['observed_at'], row['value']['quoted_at'])
        self.assertIn('provider_event_evidence', row)
        self.assertFalse(result['quote_time_inferred_from_capture'])

    def test_missing_quote_time_never_replaced_with_global_or_capture(self):
        self.assertFalse(self.run_case(lambda e, o, b: o['odds'][0].pop('as_of'))['market_model_ready'])

    def test_nations_phase_requires_regular_structured_evidence(self):
        for phase in ({'type': 3}, {'type': 14105}, {'type': {'id': '1', 'name': 'Play\u2011offs'}}, {'type': None}):
            with self.subTest(phase=phase):
                def setup(events, odds, board):
                    board['leagues'][0]['season'] = {'type': {'id': '1', 'name': 'League Phase'}}
                    board['events'][0]['season'].update(phase)
                self.assertEqual(self.run_case(setup)['eligible_fixture_count'], 0)

        def real_shape(events, odds, board):
            board['leagues'][0]['season'] = {'type': {'id': '1', 'type': 14105, 'name': 'League Phase'}}
            board['events'][0]['season'].update(type='14105', slug='league\u2011phase')
        self.assertEqual(self.run_case(real_shape)['eligible_fixture_count'], 1)

    def test_old_quote_rejected_using_source_age(self):
        result = self.run_case(lambda e, o, b: o['odds'][0].update(as_of='2026-11-12T14:45:59Z'))
        self.assertEqual(result['verified_quote_count'], 0)
        self.assertEqual(result['snapshots'][0]['excluded']['stale_current_evidence'], 1)

    def test_stale_or_unknown_response_rejected(self):
        for value in (True, None, 'false', 0):
            with self.subTest(stale=value):
                self.assertFalse(self.run_case(lambda e, o, b: o.update(stale=value))['market_model_ready'])

    def test_after_capture_future_naive_and_postkickoff_quote_rejected(self):
        for timestamp in ('2026-11-12T15:45:01Z', '2026-11-12T17:00:00Z', '2026-11-12T15:40:00', None):
            with self.subTest(timestamp=timestamp):
                self.assertFalse(self.run_case(lambda e, o, b: o['odds'][0].update(as_of=timestamp))['market_model_ready'])

    def test_already_started_or_completed_target_rejected(self):
        for mutate in (lambda e, o, b: b['events'][0]['status']['type'].update(state='post', completed=True),
                       lambda e, o, b: b['events'][0].update(date='2026-11-12T15:00Z'),
                       lambda e, o, b: b['events'][0]['competitions'][0].update(status={'type': {'state': 'post', 'completed': True}})):
            self.assertFalse(self.run_case(mutate)['market_model_ready'])

    def test_wrong_team_kickoff_provider_league_and_grade_rejected(self):
        for change in (
            lambda e, o, b: e['data'][0]['home_team'].update(name='Away'),
            lambda e, o, b: e['data'][0].update(scheduled_at='2026-11-12T18:00Z'),
            lambda e, o, b: e['data'][0]['league'].update(id='lg_UNKNOWN'),
            lambda e, o, b: e['data'][0]['league'].update(name='UEFA Nations League'),
            lambda e, o, b: b['events'][0]['competitions'][0]['group'].update(name='Group C1'),
            lambda e, o, b: b['events'][0]['season'].update(slug='final'),
            lambda e, o, b: b['events'][0]['competitions'][0].pop('group'),
            lambda e, o, b: b['events'][0]['competitions'][0].update(id='DIFFERENT'),
            lambda e, o, b: b['events'][0]['competitions'][0].update(date='2026-11-12T18:00Z'),
        ):
            self.assertFalse(self.run_case(change)['market_model_ready'])

    def test_requested_fixture_cannot_override_independent_identity(self):
        for field, value in [('cohort', 'uefa.nations:C:league-phase'), ('home', 'espn:999'),
                             ('stage', 'final'), ('kickoff_at', '2026-11-12T18:00Z')]:
            fixtures = self.fixtures(); fixtures[0][field] = value
            self.assertFalse(self.run_case(fixtures=fixtures)['market_model_ready'])

    def test_grade_c_verified_by_both_sources(self):
        def change(e, o, b):
            e['data'][0]['league'] = {'id': 'lg_FDN4KCTA', 'name': 'UEFANLC'}
            b['events'][0]['competitions'][0]['group']['name'] = 'Group C2'
        result = self.run_case(change)
        self.assertEqual(result['snapshots'][0]['target']['cohort'], 'uefa.nations:C:league-phase')

    def test_grade_b_and_requested_population_coverage(self):
        def change(e, o, b):
            e['data'][0]['league'] = {'id': 'lg_4GXKQVPJ', 'name': 'UEFANLB'}
            b['events'][0]['competitions'][0]['group']['name'] = 'Group B4'
        fixtures = self.fixtures()
        fixtures[0]['cohort'] = 'uefa.nations:B:league-phase'
        fixtures.append(dict(fixtures[0], match_id='espn:MISSING'))
        result = self.run_case(change, fixtures=fixtures)
        self.assertEqual(result['covered_fixture_count'], 1)
        self.assertEqual(result['eligible_fixture_count'], 1)
        self.assertEqual(result['requested_fixture_count'], 2)
        self.assertEqual(result['coverage'], .5)

    def test_new_aliases_are_id_bound_and_not_backdated(self):
        for rule in adapter.ALIAS_REVIEWS[1:]:
            with self.subTest(name=rule['provider_name']):
                team = {'id': rule['espn_id'], 'displayName': rule['espn_name']}
                self.assertFalse(adapter.team_identity(team, rule['provider_name'], self.now.isoformat()))
                self.assertTrue(adapter.team_identity(team, rule['provider_name'], rule['reviewed_at']))
                self.assertFalse(adapter.team_identity(dict(team, id='999'), rule['provider_name'], rule['reviewed_at']))

    def test_unverified_d_provider_mapping_stays_in_coverage_denominator(self):
        def change(e, o, b):
            e['data'][0]['league'] = {'id': 'lg_UNKNOWN_D', 'name': 'UEFANLD'}
            b['events'][0]['competitions'][0]['group']['name'] = 'Group D2'
        result = self.run_case(change)
        self.assertEqual(result['eligible_fixture_count'], 1)
        self.assertEqual(result['coverage'], 0)
        self.assertEqual(result['excluded']['missing_or_ambiguous_provider_identity'], 1)

    def test_pagination_finds_target_after_first_page_and_retains_page_evidence(self):
        for max_pages, expected_quotes in ((1, 0), (3, 1)):
            with self.subTest(max_pages=max_pages), tempfile.TemporaryDirectory() as d, patch.dict(
                    'os.environ', {'WCPP_INFERSPORTS_KEY': 'synthetic-private-key'}, clear=True), patch.object(adapter, 'datetime', FixedClock):
                events, odds, board = self.inputs()
                calls = []
                def fake_fetch(url, path, **kwargs):
                    calls.append(url)
                    if url.startswith(adapter.ESPN):
                        body = board
                    elif '/odds?' in url:
                        body = odds
                    else:
                        params = parse_qs(urlsplit(url).query)
                        self.assertEqual(params['date'], ['2026-11-12'])
                        self.assertEqual(params['timezone'], ['UTC'])
                        body = events if params.get('cursor') == ['MTAw'] else {'data': [], 'page': {'next_cursor': 'MTAw'}}
                    return self.metadata(path.parent, path.name, body, url)
                out = Path(d) / 'run'
                with patch.object(adapter, 'fetch', side_effect=fake_fetch):
                    result = adapter.collect(out, self.fixtures(), max_pages=max_pages)
                self.assertEqual(result['verified_quote_count'], expected_quotes)
                self.assertEqual(len(calls), 4 if expected_quotes else 2)
                if expected_quotes:
                    row = result['snapshots'][0]['observations'][0]
                    self.assertEqual(row['provider_event_evidence']['file'], 'events-2.json')
                    self.assertEqual(result['status'], 'VALIDATED')
                else:
                    self.assertTrue(result['provider_events_page_truncated'])

    def test_live_day_without_future_fixture_uses_no_provider_quota(self):
        with tempfile.TemporaryDirectory() as d, patch.dict('os.environ', {
                'WCPP_INFERSPORTS_KEY': 'synthetic-private-key'}, clear=True), patch.object(adapter, 'datetime', FixedClock):
            _, _, board = self.inputs()
            board['events'][0]['status']['type'] = {'state': 'post', 'completed': True}
            def fake_fetch(url, path, **kwargs):
                self.assertTrue(url.startswith(adapter.ESPN))
                return self.metadata(path.parent, path.name, board, url)
            with patch.object(adapter, 'fetch', side_effect=fake_fetch) as fetch:
                result = adapter.collect(Path(d) / 'run', date='20261112')
            self.assertEqual(fetch.call_count, 1)
            self.assertEqual(result['status'], 'NO_FUTURE_FIXTURES')
            self.assertEqual(result['coverage'], None)

    def test_reviewed_alias_requires_exact_national_team_id(self):
        def change(e, o, b):
            e['data'][0]['home_team']['name'] = 'Turkey'
            b['events'][0]['competitions'][0]['competitors'][0]['team'] = {'id': '465', 'displayName': 'Türkiye'}
        self.assertTrue(self.run_case(change)['market_model_ready'])
        def incorrect(e, o, b):
            change(e, o, b)
            b['events'][0]['competitions'][0]['competitors'][0]['team']['id'] = '999'
        self.assertFalse(self.run_case(incorrect)['market_model_ready'])

    def test_named_single_book_only_and_full_time_open_decimal(self):
        for field, values in [('bookmaker', ['Consensus', 'best', None, 'unknown']),
                              ('period', ['half_time', None]), ('status', ['closed', None]),
                              ('format', ['hongkong', None]), ('market_type', ['asian_handicap'])]:
            for value in values:
                with self.subTest(field=field, value=value):
                    self.assertFalse(self.run_case(lambda e, o, b: o['odds'][0].update({field: value}))['market_model_ready'])

    def test_incomplete_or_mixed_line_prices_rejected(self):
        for patch_quote in ({'prices': {'over': 1.9}}, {'prices': {'over': {'line': 2.5, 'price': 1.9}, 'under': 2.0}},
                            {'under_line': 3}, {'line': 2.7}, {'line': -1}, {'line': True},
                            {'handicap_components': [2, 3]}, {'prices': {'over': 1.0, 'under': 2.0}}):
            self.assertFalse(self.run_case(lambda e, o, b: o['odds'][0].update(patch_quote))['market_model_ready'])

    def test_valid_quarter_line_components_retained(self):
        result = self.run_case(lambda e, o, b: o['odds'][0].update(line=2.25, handicap_components=[2, 2.5]))
        self.assertTrue(result['market_model_ready'])

    def test_duplicate_quotes_deduplicated_and_conflicts_removed(self):
        def duplicate(e, o, b):
            o['odds'].append(deepcopy(o['odds'][0]))
        self.assertEqual(self.run_case(duplicate)['verified_quote_count'], 1)
        def conflict(e, o, b):
            duplicate(e, o, b); o['odds'][1]['prices']['over'] = 1.8
        self.assertFalse(self.run_case(conflict)['market_model_ready'])

    def test_ambiguous_event_identity_not_selected(self):
        self.assertFalse(self.run_case(lambda e, o, b: e['data'].append(deepcopy(e['data'][0])))['market_model_ready'])
        self.assertFalse(self.run_case(lambda e, o, b: b['events'].append(deepcopy(b['events'][0])))['market_model_ready'])

    def test_raw_hash_path_url_and_capture_are_verified(self):
        changes = [lambda root, m: (root / m[0]['file']).write_text('{}'),
                   lambda root, m: m[1].update(file='../odds.json'),
                   lambda root, m: m[2].update(url='https://evil.example/identity'),
                   lambda root, m: m[0].update(captured_at='2026-11-12T15:47:00Z'),
                   lambda root, m: m[0].update(url=adapter.BASE + '/v1/events?apiKey=secret')]
        for change in changes:
            with self.assertRaises(ValueError):
                self.run_case(modify_meta=change)

    def test_odds_endpoint_identity_bound_to_body(self):
        with self.assertRaises(ValueError):
            self.run_case(lambda e, o, b: o.update(event_id='evt_OTHER'))

    def test_missing_credential_makes_no_requests(self):
        with tempfile.TemporaryDirectory() as d, patch.dict('os.environ', {}, clear=True), patch.object(adapter, 'fetch') as fetch:
            result = adapter.collect(Path(d) / 'run', self.fixtures())
            self.assertEqual(result['status'], 'MISSING_CREDENTIAL')
            fetch.assert_not_called()

    def test_auth_error_stops_service_and_does_not_save_secret_text(self):
        for code in (401, 403, 429):
            with tempfile.TemporaryDirectory() as d, patch.dict('os.environ', {'infer_yapan_zhishu': 'synthetic-private-key'}, clear=True), patch.object(adapter, 'datetime', FixedClock):
                out = Path(d) / 'run'
                events, odds, board = self.inputs()
                second = deepcopy(events['data'][0]); second['id'] = 'evt_SECOND'
                second['home_team']['name'] = 'Second home'; events['data'].append(second)
                second_board = deepcopy(board['events'][0]); second_board['id'] = 'SECOND'
                second_board['competitions'][0]['competitors'][0]['team'] = {'id': '30', 'displayName': 'Second home'}
                board['events'].append(second_board)
                fixtures = self.fixtures(); fixtures.append(dict(fixtures[0], match_id='espn:SECOND', home='espn:30'))
                calls = []
                def fake_fetch(url, path, **kwargs):
                    calls.append(url)
                    if '/odds?' in url:
                        raise HTTPError(url + '&key=synthetic-private-key', code, 'Bearer synthetic-private-key', {}, None)
                    return self.metadata(path.parent, path.name, board if url.startswith(adapter.ESPN) else events, url)
                with patch.object(adapter, 'fetch', side_effect=fake_fetch):
                    result = adapter.collect(out, fixtures)
                self.assertEqual(len(calls), 3)
                self.assertEqual(result['status'], 'COLLECTION_FAILED')
                self.assertEqual(result['failures'][0]['http_status'], code)
                self.assertNotIn('synthetic-private-key', ''.join(p.read_text() for p in out.iterdir()))

    def test_fetch_fixed_host_bearer_no_redirect_and_safe_metadata(self):
        with tempfile.TemporaryDirectory() as d:
            opener = MagicMock()
            opener.open.return_value.__enter__.return_value.read.return_value = b'{"data": []}'
            with patch.object(adapter, 'build_opener', return_value=opener) as create:
                meta = adapter.fetch(adapter.BASE + '/v1/events?limit=1', Path(d) / 'events.json', credential='synthetic-private-key')
            request = opener.open.call_args.args[0]
            self.assertEqual(request.get_header('Authorization'), 'Bearer synthetic-private-key')
            self.assertIsInstance(create.call_args.args[0], adapter.NoRedirect)
            self.assertIsNone(adapter.NoRedirect().redirect_request(request, None, 302, '', {}, 'https://evil.example'))
            self.assertNotIn('synthetic-private-key', json.dumps(meta))
            with self.assertRaises(ValueError):
                adapter.fetch('https://evil.example/v1/events', Path(d) / 'evil.json', credential='synthetic-private-key')

    def test_echoed_credential_response_never_saved(self):
        with tempfile.TemporaryDirectory() as d:
            opener = MagicMock()
            opener.open.return_value.__enter__.return_value.read.return_value = b'{"detail": "synthetic-private-key"}'
            path = Path(d) / 'events.json'
            with patch.object(adapter, 'build_opener', return_value=opener), self.assertRaises(ValueError):
                adapter.fetch(adapter.BASE + '/v1/events', path, credential='synthetic-private-key')
            self.assertFalse(path.exists())

    def test_sharp_books_h2h_totals_and_per_book_freshness_isolation(self):
        def mutate(e, o, b):
            o['odds'] = [
                {
                    'bookmaker': 'pinnacle', 'market_type': '1x2', 'period': 'full_time',
                    'prices': {'home': 2.05, 'draw': 3.55, 'away': 3.90}, 'format': 'decimal',
                    'status': 'open', 'as_of': '2026-11-12T15:35:00Z',
                },
                {
                    'bookmaker': 'pinnacle', 'market_type': 'totals', 'period': 'full_time',
                    'line': 2.5, 'handicap_components': None,
                    'prices': {'over': 1.92, 'under': 1.98}, 'format': 'decimal',
                    'status': 'open', 'as_of': '2026-11-12T15:35:00Z',
                },
                {
                    'bookmaker': 'bet365', 'market_type': 'h2h', 'period': 'full_time',
                    'prices': {'home': 2.00, 'draw': 3.50, 'away': 3.80}, 'format': 'decimal',
                    'status': 'open', 'as_of': '2026-11-12T15:30:00Z',
                },
                {
                    'bookmaker': 'betfair', 'market_type': 'h2h', 'period': 'full_time',
                    'prices': {'home': 2.10, 'draw': 3.50, 'away': 3.70}, 'format': 'decimal',
                    'status': 'open', 'as_of': '2026-11-12T14:00:00Z',  # >1h stale
                },
            ]
        result = self.run_case(mutate)
        self.assertTrue(result['market_model_ready'])
        self.assertEqual(result['verified_quote_count'], 3)
        self.assertEqual(result['sharp_books_present'], ['bet365', 'pinnacle'])
        self.assertEqual(result['snapshots'][0]['excluded']['stale_current_evidence'], 1)

    def _club_inputs(self, *, competition='ger.1', league_id='lg_PGYWSDEA', league_name='GER',
                     event_id='evt_PYMCVAWS', espn_id='401884709',
                     home_espn=('124', 'Borussia Dortmund'), away_espn=('3841', 'FC Augsburg'),
                     home_prov='Dortmund', away_prov='Augsburg',
                     kickoff='2026-12-12T23:30:00Z', now_iso='2026-12-12T22:15:00Z',
                     as_of='2026-12-12T22:14:00Z'):
        events = {
            'data': [{
                'id': event_id, 'sport': 'football',
                'league': {'id': league_id, 'name': league_name},
                'home_team': {'id': 'tm_H', 'name': home_prov},
                'away_team': {'id': 'tm_A', 'name': away_prov},
                'scheduled_at': kickoff, 'status': 'scheduled',
            }],
            'page': {'next_cursor': None},
        }
        books = [
            ('crown', {'home': 1.62, 'draw': 4.10, 'away': 5.20}, 2.75, {'over': 1.92, 'under': 1.96}),
            ('sbobet', {'home': 1.60, 'draw': 4.15, 'away': 5.30}, 2.75, {'over': 1.94, 'under': 1.94}),
            ('m8bet', {'home': 1.61, 'draw': 4.05, 'away': 5.25}, 2.75, {'over': 1.93, 'under': 1.95}),
            ('nova88', {'home': 1.63, 'draw': 4.10, 'away': 5.15}, 2.75, {'over': 1.91, 'under': 1.97}),
            ('macau', {'home': 1.58, 'draw': 4.00, 'away': 5.10}, 2.75, {'over': 1.90, 'under': 1.94}),
            ('hkjc', {'home': 1.56, 'draw': 3.95, 'away': 5.00}, 2.5, {'over': 1.85, 'under': 1.95}),
        ]
        odds_rows = []
        for bk, h2h_prices, line, tot_prices in books:
            odds_rows.append({
                'bookmaker': bk, 'market_type': '1x2', 'period': 'full_time',
                'prices': h2h_prices, 'format': 'decimal', 'status': 'open', 'as_of': as_of,
            })
            odds_rows.append({
                'bookmaker': bk, 'market_type': 'totals', 'period': 'full_time',
                'line': line, 'handicap_components': [line - 0.25, line + 0.25] if line * 2 != round(line * 2) else None,
                'prices': tot_prices, 'format': 'decimal', 'status': 'open', 'as_of': as_of,
            })
        # Add alternate totals lines with identical as_of to verify main-line selection avoids bridge ambiguity
        odds_rows.append({
            'bookmaker': 'crown', 'market_type': 'totals', 'period': 'full_time',
            'line': 2.5, 'handicap_components': None,
            'prices': {'over': 1.70, 'under': 2.20}, 'format': 'decimal', 'status': 'open', 'as_of': as_of,
        })
        odds_rows.append({
            'bookmaker': 'crown', 'market_type': 'totals', 'period': 'full_time',
            'line': 3.0, 'handicap_components': None,
            'prices': {'over': 2.25, 'under': 1.68}, 'format': 'decimal', 'status': 'open', 'as_of': as_of,
        })
        odds = {'event_id': event_id, 'as_of': now_iso, 'stale': False, 'odds': odds_rows}
        board = {
            'leagues': [{'slug': competition, 'season': {'type': {'id': '1', 'type': 1, 'name': 'Regular Season'}}}],
            'events': [{
                'id': espn_id, 'date': kickoff,
                'season': {'slug': 'regular-season', 'type': 1},
                'status': {'type': {'state': 'pre', 'completed': False}},
                'competitions': [{
                    'competitors': [
                        {'homeAway': 'home', 'team': {'id': home_espn[0], 'displayName': home_espn[1]}},
                        {'homeAway': 'away', 'team': {'id': away_espn[0], 'displayName': away_espn[1]}},
                    ],
                }],
            }],
        }
        return events, odds, board

    def test_club_scopes_match_quote_contract_and_parser_defaults(self):
        expected_club_comps = {
            comp for comp, _name, _grade in quote_contract.INFER_LEAGUE_MAP.values()
            if comp != 'uefa.nations'
        }
        self.assertEqual(set(adapter.CLUB_SCOPES), expected_club_comps)
        self.assertGreaterEqual(len(adapter.CLUB_SCOPES), 24)
        for comp in ('eng.1', 'esp.1', 'ger.1', 'ita.1', 'fra.1', 'jpn.1', 'aus.1', 'uefa.champions'):
            self.assertIn(comp, adapter.CLUB_SCOPES)
        parser = adapter.build_arg_parser()
        default_args = parser.parse_args(['--out', 'out-dir'])
        self.assertEqual(default_args.competition, 'uefa.nations')
        self.assertEqual(default_args.market_max_age_seconds, 3600)
        club_args = parser.parse_args(['--out', 'out-dir', '--competition', 'ger.1', '--market-max-age-seconds', '1800'])
        self.assertEqual(club_args.competition, 'ger.1')
        self.assertEqual(club_args.market_max_age_seconds, 1800)

    def test_market_max_age_seconds_and_competition_validation(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            events, odds, board = self.inputs()
            metas = [self.metadata(root, 'events.json', events, adapter.BASE + '/v1/events?limit=50'),
                     self.metadata(root, 'odds.json', odds, adapter.BASE + '/v1/events/evt_SYNTHETIC/odds'),
                     self.metadata(root, 'identity.json', board, adapter.ESPN)]
            for bad_age in (0, -1, 3601, True, 30.5):
                with self.subTest(bad_age=bad_age):
                    with self.assertRaises(ValueError):
                        adapter.build(root, *metas, cutoff=self.now.isoformat(), now=self.now,
                                      market_max_age_seconds=bad_age)
                    with self.assertRaises(ValueError):
                        adapter.collect(root / f'run-{bad_age}', self.fixtures(),
                                        market_max_age_seconds=bad_age)
            with self.assertRaises(ValueError):
                adapter.build(root, *metas, cutoff=self.now.isoformat(), now=self.now, competition='unknown.99')
            with self.assertRaises(ValueError):
                adapter.collect(root / 'run-bad-comp', self.fixtures(), competition='unknown.99')

    def test_club_end_to_end_main_totals_selection_bridge_and_formal_prediction(self):
        now = datetime(2026, 12, 12, 22, 15, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as d:
            run_dir = Path(d) / '20261212-ger.1-infer-live'
            run_dir.mkdir()
            events, odds, board = self._club_inputs()
            def write_meta(filename, payload, url):
                p = run_dir / filename
                p.write_text(json.dumps(payload), encoding='utf-8')
                return {'file': filename, 'sha256': hashlib.sha256(p.read_bytes()).hexdigest(),
                        'url': url, 'requested_at': '2026-12-12T22:14:50Z', 'captured_at': '2026-12-12T22:14:55Z'}
            ev_meta = write_meta('events.json', events, adapter.BASE + '/v1/events?sport=football&status=scheduled&date=2026-12-12&timezone=UTC&limit=100')
            od_meta = write_meta('evt_PYMCVAWS-odds.json', odds, adapter.BASE + '/v1/events/evt_PYMCVAWS/odds?markets=h2h%2Ctotals&format=decimal')
            id_meta = write_meta('identity.json', board, adapter.ESPN_TEMPLATE.format(competition='ger.1') + '?dates=20261212&limit=1000')
            channel = adapter.build(run_dir, [ev_meta], [od_meta], id_meta,
                                    cutoff=now.isoformat(), now=now, competition='ger.1')
            self.assertTrue(channel['market_model_ready'])
            self.assertEqual(channel['competition'], 'ger.1')
            self.assertEqual(channel['covered_fixture_count'], 1)
            # 6 books * (1 h2h + 1 selected main totals line) = 12 verified quotes
            self.assertEqual(channel['verified_quote_count'], 12)
            crown_totals = [
                r for r in channel['snapshots'][0]['observations']
                if r['value']['bookmaker'] == 'crown' and r['value']['market'] == 'totals'
            ]
            self.assertEqual(len(crown_totals), 1)
            self.assertEqual(crown_totals[0]['value']['line'], 2.75)
            # Verify channel attaches cleanly via market_bridge and certifies formally in prediction_service
            (run_dir / 'source-metadata.json').write_text(json.dumps({'identity': id_meta, 'events': [ev_meta], 'odds': [od_meta]}), encoding='utf-8')
            (run_dir / 'market-channel.json').write_text(json.dumps(channel), encoding='utf-8')
            fixture = {
                'match_id': 'espn:401884709', 'competition': 'ger.1', 'cohort': 'ger.1', 'stage': 'regular',
                'home': 'espn:124', 'away': 'espn:3841',
                'home_name': 'Borussia Dortmund', 'away_name': 'FC Augsburg',
                'kickoff_at': '2026-12-12T23:30:00Z', 'cutoff_at': now.isoformat(),
                'score_basis': 'regulation_90',
            }
            attached, audit = market_bridge.attach_market_bundle(fixture, market_dir=run_dir, now=now)
            self.assertNotIn('AMBIGUOUS_LATEST_BOOK_LINE_OR_PRICE', audit['excluded'])
            self.assertEqual(audit['eligible_1x2_provider_books'], 6)
            self.assertEqual(audit['eligible_provider_books'], 6)
            pred = prediction_service.run(attached)
            self.assertEqual(pred['status'], 'AVAILABLE')
            self.assertTrue(pred['formal_kpi_eligible'])
            self.assertEqual(pred['market_quality_tier'], 'tier2_standard')

    def test_club_main_totals_prefers_fresh_line_over_stale_balanced_line(self):
        now = datetime(2026, 12, 12, 22, 15, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as d:
            run_dir = Path(d)
            events, odds, board = self._club_inputs(
                home_espn=('160', 'Paris Saint-Germain'), away_espn=('6851', 'Paris FC'),
                home_prov='Paris Saint Germain', away_prov='Paris FC',
                competition='fra.1', league_id='lg_CNSP3BPA', league_name='FRA',
                event_id='evt_QND4GWCS', espn_id='401876370',
            )
            odds['odds'] = [
                {
                    'bookmaker': 'crown', 'market_type': 'totals', 'period': 'full_time',
                    'line': 2.5, 'handicap_components': None,
                    'prices': {'over': 1.94, 'under': 1.94}, 'format': 'decimal',
                    'status': 'open', 'as_of': '2026-12-12T20:00:00Z',  # stale (> 1h)
                },
                {
                    'bookmaker': 'crown', 'market_type': 'totals', 'period': 'full_time',
                    'line': 3.0, 'handicap_components': None,
                    'prices': {'over': 2.08, 'under': 1.82}, 'format': 'decimal',
                    'status': 'open', 'as_of': '2026-12-12T22:14:00Z',  # fresh
                },
            ]
            def write_meta(filename, payload, url):
                p = run_dir / filename
                p.write_text(json.dumps(payload), encoding='utf-8')
                return {'file': filename, 'sha256': hashlib.sha256(p.read_bytes()).hexdigest(),
                        'url': url, 'requested_at': '2026-12-12T22:14:50Z', 'captured_at': '2026-12-12T22:14:55Z'}
            ev_meta = write_meta('events.json', events, adapter.BASE + '/v1/events')
            od_meta = write_meta('odds.json', odds, adapter.BASE + '/v1/events/evt_QND4GWCS/odds')
            id_meta = write_meta('identity.json', board, adapter.ESPN_TEMPLATE.format(competition='fra.1'))
            channel = adapter.build(run_dir, [ev_meta], [od_meta], id_meta,
                                    cutoff=now.isoformat(), now=now, competition='fra.1')
            self.assertEqual(channel['verified_quote_count'], 1)
            self.assertEqual(channel['snapshots'][0]['observations'][0]['value']['line'], 3.0)

    def test_infersports_big5_aliases_are_provider_cohort_id_and_time_isolated(self):
        reviews = [
            r for r in odds_api_adapter.ADDITIONAL_ALIAS_REVIEWS
            if r.get('provider') == 'infersports'
        ]
        af_reviewed_pairs = {
            (r['cohort'], str(t['espn_id']), t['provider_name'])
            for r in odds_api_adapter.ADDITIONAL_ALIAS_REVIEWS
            if r.get('provider') == 'api-football'
            for t in r.get('teams') or ()
        }
        odds_api_reviewed_pairs = {
            (r['cohort'], str(t['espn_id']), t['provider_name'])
            for r in odds_api_adapter.ADDITIONAL_ALIAS_REVIEWS
            if r.get('provider', 'the-odds-api') == 'the-odds-api'
            for t in r.get('teams') or ()
        }
        self.assertGreaterEqual(len(reviews), 13)
        for review in reviews:
            cohort = review['cohort']
            at_review = review['reviewed_at']
            before_review = (datetime.fromisoformat(at_review) - timedelta(seconds=1)).isoformat()
            for team in review['teams']:
                espn_team = {'id': team['espn_id'], 'displayName': team['espn_name']}
                qc_team = {'id': team['espn_id'], 'name': team['espn_name']}
                key = (cohort, str(team['espn_id']), team['provider_name'])
                with self.subTest(cohort=cohort, team=team['espn_name']):
                    # Match at >= reviewed_at in both collector and quote_contract
                    self.assertTrue(adapter.team_identity(espn_team, team['provider_name'], at_review, cohort))
                    self.assertTrue(quote_contract.team_identity_matches(
                        qc_team, team['provider_name'], competition=cohort, provider='infersports', cutoff=at_review,
                    ))
                    # Not backdated before reviewed_at
                    self.assertFalse(adapter.team_identity(espn_team, team['provider_name'], before_review, cohort))
                    self.assertFalse(quote_contract.team_identity_matches(
                        qc_team, team['provider_name'], competition=cohort, provider='infersports', cutoff=before_review,
                    ))
                    # Wrong espn_id rejected
                    self.assertFalse(adapter.team_identity(
                        dict(espn_team, id='999999'), team['provider_name'], at_review, cohort,
                    ))
                    self.assertFalse(quote_contract.team_identity_matches(
                        dict(qc_team, id='999999'), team['provider_name'], competition=cohort, provider='infersports', cutoff=at_review,
                    ))
                    # Wrong competition rejected
                    other_comp = 'eng.1' if cohort != 'eng.1' else 'ger.1'
                    self.assertFalse(adapter.team_identity(espn_team, team['provider_name'], at_review, other_comp))
                    self.assertFalse(quote_contract.team_identity_matches(
                        qc_team, team['provider_name'], competition=other_comp, provider='infersports', cutoff=at_review,
                    ))
                    # Provider isolation: infersports aliases never leak into providers without an independent review
                    if key not in af_reviewed_pairs:
                        self.assertFalse(quote_contract.team_identity_matches(
                            qc_team, team['provider_name'], competition=cohort, provider='api-football', cutoff=at_review,
                        ))
                    if key not in odds_api_reviewed_pairs:
                        self.assertFalse(quote_contract.team_identity_matches(
                            qc_team, team['provider_name'], competition=cohort, provider='the-odds-api', cutoff=at_review,
                        ))
                    # Also never appear in the-odds-api alias_registry
                    self.assertNotIn(
                        review['version'],
                        {r['version'] for r in odds_api_adapter.alias_registry(cohort)['reviews']},
                    )
        # Explicit eng.2 provider-specific divergence: WBA (infersports) vs West Brom (api-football)
        wba = {'id': '383', 'name': 'West Bromwich Albion'}
        eng2_cutoff = '2027-01-02T01:00:00+08:00'
        self.assertTrue(quote_contract.team_identity_matches(
            wba, 'WBA', competition='eng.2', provider='infersports', cutoff=eng2_cutoff,
        ))
        self.assertFalse(quote_contract.team_identity_matches(
            wba, 'WBA', competition='eng.2', provider='api-football', cutoff=eng2_cutoff,
        ))
        self.assertTrue(quote_contract.team_identity_matches(
            wba, 'West Brom', competition='eng.2', provider='api-football', cutoff=eng2_cutoff,
        ))
        self.assertFalse(quote_contract.team_identity_matches(
            wba, 'West Brom', competition='eng.2', provider='infersports', cutoff=eng2_cutoff,
        ))

    def test_quote_contract_rejects_mismatched_infer_league_id_and_non_scheduled_status(self):
        now = datetime(2026, 12, 12, 22, 15, tzinfo=timezone.utc)
        fixture = {
            'match_id': 'espn:401884709', 'competition': 'ger.1', 'cohort': 'ger.1', 'stage': 'regular',
            'home': 'Borussia Dortmund', 'away': 'FC Augsburg',
            'home_id': 'espn:124', 'away_id': 'espn:3841',
            'kickoff_at': '2026-12-12T23:30:00Z', 'cutoff_at': now.isoformat(),
        }
        odds_payload = {'event_id': 'evt_PYMCVAWS', 'stale': False, 'odds': []}
        item = {
            'provider_match_id': 'evt_PYMCVAWS',
            'source_url': 'https://api.infersports.dev/v1/events/evt_PYMCVAWS/odds',
        }
        # Fake league_id paired with real league_name 'GER' must fail closed
        bad_league_ev = {'data': [{
            'id': 'evt_PYMCVAWS', 'sport': 'football', 'status': 'scheduled',
            'league': {'id': 'lg_FAKE9999', 'name': 'GER'},
            'home_team': {'name': 'Dortmund'}, 'away_team': {'name': 'Augsburg'},
            'scheduled_at': '2026-12-12T23:30:00Z',
        }]}
        res_league = quote_contract.verify_raw_event_binding(
            fixture, item, odds_payload, 'api.infersports.dev', extra_events=[bad_league_ev],
        )
        self.assertEqual(res_league['status'], 'MISMATCH')
        self.assertIn('RAW_EVENT_COMPETITION_MISMATCH', res_league['mismatch_reasons'])
        # Non-scheduled status (postponed/live/finished) must fail closed
        for bad_status in ('postponed', 'cancelled', 'live', 'finished'):
            with self.subTest(status=bad_status):
                bad_status_ev = {'data': [{
                    'id': 'evt_PYMCVAWS', 'sport': 'football', 'status': bad_status,
                    'league': {'id': 'lg_PGYWSDEA', 'name': 'GER'},
                    'home_team': {'name': 'Dortmund'}, 'away_team': {'name': 'Augsburg'},
                    'scheduled_at': '2026-12-12T23:30:00Z',
                }]}
                res_status = quote_contract.verify_raw_event_binding(
                    fixture, item, odds_payload, 'api.infersports.dev', extra_events=[bad_status_ev],
                )
                self.assertEqual(res_status['status'], 'MISMATCH')
                self.assertIn('RAW_EVENT_NOT_SCHEDULED', res_status['mismatch_reasons'])

    def test_collect_stops_batch_on_unbound_odds_event_id(self):
        with tempfile.TemporaryDirectory() as d, patch.dict(
                'os.environ', {'WCPP_INFERSPORTS_KEY': 'synthetic-private-key'}, clear=True), patch.object(adapter, 'datetime', FixedClock):
            out = Path(d) / 'run'
            events, odds, board = self.inputs()
            second = deepcopy(events['data'][0]); second['id'] = 'evt_SECOND'
            second['home_team']['name'] = 'Second home'; events['data'].append(second)
            second_board = deepcopy(board['events'][0]); second_board['id'] = 'SECOND'
            second_board['competitions'][0]['competitors'][0]['team'] = {'id': '30', 'displayName': 'Second home'}
            board['events'].append(second_board)
            fixtures = self.fixtures(); fixtures.append(dict(fixtures[0], match_id='espn:SECOND', home='espn:30'))
            calls = []
            def fake_fetch(url, path, **kwargs):
                calls.append(url)
                if '/odds?' in url:
                    params = parse_qs(urlsplit(url).query)
                    self.assertEqual(params.get('markets'), ['1x2,totals'])
                    self.assertEqual(params.get('format'), ['decimal'])
                    return self.metadata(path.parent, path.name, dict(odds, event_id='evt_WRONG'), url)
                return self.metadata(path.parent, path.name, board if url.startswith(adapter.ESPN) else events, url)
            with patch.object(adapter, 'fetch', side_effect=fake_fetch):
                result = adapter.collect(out, fixtures)
            # 1 identity + 1 events page + 1 unbound odds request (second event NOT fetched)
            self.assertEqual(len(calls), 3)
            self.assertEqual(result['status'], 'COLLECTION_FAILED')
            self.assertEqual(result['failures'][0]['failure_kind'], 'unbound_odds_response')
            self.assertEqual(result['failures'][0]['provider_match_id'], 'evt_SYNTHETIC')


if __name__ == '__main__':
    unittest.main()
