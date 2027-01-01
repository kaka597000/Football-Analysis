"""Offline evidence/identity/freshness regressions for the market adapter."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch

if __package__:
    from .market_snapshot import ALIAS_REVIEW, ADDITIONAL_ALIAS_REVIEWS, ESPN, ODDS, NoRedirect, build, collect, fetch, team_identity
else:
    from market_snapshot import ALIAS_REVIEW, ADDITIONAL_ALIAS_REVIEWS, ESPN, ODDS, NoRedirect, build, collect, fetch, team_identity


class MarketSnapshotTests(unittest.TestCase):
    now = datetime(2026, 11, 12, 12, 0, 30, tzinfo=timezone.utc)

    def inputs(self, root):
        board = {'leagues': [{'slug': 'uefa.nations'}], 'events': [{
            'id': '1', 'date': '2026-11-12T17:00Z', 'season': {'slug': 'league-phase', 'type': {'id': '1'}},
            'status': {'type': {'state': 'pre', 'completed': False}},
            'competitions': [{'group': {'name': 'Group A1'}, 'competitors': [
                {'homeAway': 'home', 'team': {'id': '10', 'displayName': 'Home'}},
                {'homeAway': 'away', 'team': {'id': '20', 'displayName': 'Away'}}]}]}]}
        odds = [{'id': 'o1', 'sport_key': 'soccer_uefa_nations_league',
                 'home_team': 'Home', 'away_team': 'Away', 'commence_time': '2026-11-12T17:00:00Z',
                 'bookmakers': [{'key': 'test', 'markets': [{'key': 'totals',
                 'last_update': '2026-11-12T12:00:00Z', 'outcomes': [
                     {'name': 'Over', 'price': 1.9, 'point': 2.5},
                     {'name': 'Under', 'price': 2.0, 'point': 2.5}]}]}]}]
        return odds, board

    def run_case(self, mutate=lambda o, b: None, *, now=None, captured_at='2026-11-12T12:00:20Z',
                 competition='uefa.nations'):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder); odds, board = self.inputs(root); mutate(odds, board)
            metas = []
            for name, data in [('odds', odds), ('identity', board)]:
                p = root / (name + '.json'); p.write_text(json.dumps(data))
                metas.append({'file': p.name, 'sha256': hashlib.sha256(p.read_bytes()).hexdigest(),
                              'url': 'https://example.org/' + name, 'captured_at': captured_at})
            now = now or self.now
            return build(root, *metas, cutoff=now.isoformat(), now=now, competition=competition)

    def test_real_group_identity_is_carried_to_prediction_bridge(self):
        def mutate(odds, board):
            board['events'][0]['competitions'][0]['group'] = {'name': 'GROUP C2'}
        result = self.run_case(mutate)
        target = result['snapshots'][0]['target']
        self.assertEqual(target['cohort'], 'uefa.nations:C:league-phase')
        self.assertEqual(target['competition'], 'uefa.nations')
        self.assertEqual(target['stage'], 'league-phase')
        self.assertEqual(result['snapshots'][0]['observations'][0]['cohort'], target['cohort'])

    def test_domestic_scope_requires_matching_provider_and_regular_stage(self):
        def mutate(odds, board):
            board['leagues'][0]['slug'] = 'eng.1'
            board['events'][0]['season']['slug'] = 'regular-season'
            odds[0]['sport_key'] = 'soccer_epl'
        result = self.run_case(mutate, competition='eng.1')
        self.assertEqual(result['covered_fixture_count'], 1)
        self.assertEqual(result['snapshots'][0]['target']['stage'], 'regular')
        def wrong_stage(odds, board):
            mutate(odds, board)
            board['events'][0]['season']['slug'] = 'playoffs'
        self.assertFalse(self.run_case(wrong_stage, competition='eng.1')['market_model_ready'])

    def test_unverified_nations_grade_cannot_be_ready(self):
        result = self.run_case(lambda o, b: b['events'][0]['competitions'][0].pop('group'))
        self.assertFalse(result['market_model_ready'])
        self.assertEqual(result['excluded']['missing_verified_nations_grade'], 1)

    def test_complete_same_line_keeps_real_quote_time(self):
        r = self.run_case(); self.assertTrue(r['market_model_ready'])
        self.assertEqual(r['covered_fixture_count'], 1)
        row = r['snapshots'][0]['observations'][0]
        self.assertEqual(row['value']['quoted_at'], '2026-11-12T12:00:00Z')
        self.assertEqual(row['match_id'], 'espn:1')

    def test_missing_time_not_replaced_with_bookmaker_or_capture(self):
        r = self.run_case(lambda o, b: o[0]['bookmakers'][0]['markets'][0].pop('last_update'))
        self.assertFalse(r['market_model_ready'])

    def test_old_quote_remains_missing(self):
        r = self.run_case(lambda o, b: o[0]['bookmakers'][0]['markets'][0].update(last_update='2026-11-12T11:59:00Z'))
        self.assertEqual(r['verified_quote_count'], 0)
        self.assertEqual(r['snapshots'][0]['excluded']['stale_current_evidence'], 1)

    def test_incomplete_mixed_line_and_future_quotes_rejected(self):
        for mutate in [lambda m: m['outcomes'].pop(),
                       lambda m: m['outcomes'][1].update(point=3.0),
                       lambda m: m.update(last_update='2026-11-12T12:00:25Z')]:
            r = self.run_case(lambda o, b: mutate(o[0]['bookmakers'][0]['markets'][0]))
            self.assertFalse(r['market_model_ready'])

    def test_wrong_identity_and_ambiguous_event_rejected(self):
        for mutate in [lambda o, b: o[0].update(home_team='Different'),
                       lambda o, b: o[0].update(commence_time='2026-11-12T18:00Z'),
                       lambda o, b: o.append(deepcopy(o[0]))]:
            self.assertFalse(self.run_case(mutate)['market_model_ready'])

    def test_conflicting_scoreboard_identity_or_status_cannot_supply_quotes(self):
        def duplicate_side(odds, board):
            board['events'][0]['competitions'][0]['competitors'].insert(0,
                {'homeAway': 'home', 'team': {'id': '999', 'displayName': 'Other'}})
        mutations = [duplicate_side,
                     lambda o, b: b['events'].append(deepcopy(b['events'][0])),
                     lambda o, b: b['events'][0]['competitions'].append(deepcopy(b['events'][0]['competitions'][0])),
                     lambda o, b: b['events'][0]['competitions'][0].update(id='OTHER'),
                     lambda o, b: b['events'][0]['competitions'][0].update(date='2026-11-12T18:00Z'),
                     lambda o, b: b['events'][0]['competitions'][0].update(status={'type': {'state': 'in', 'completed': False}}),
                     lambda o, b: b['events'][0]['competitions'][0].update(status={'type': {'state': 'post', 'completed': True}})]
        for mutate in mutations:
            with self.subTest(mutate=mutate):
                result = self.run_case(mutate)
                self.assertFalse(result['market_model_ready'])
                self.assertGreater(result['excluded']['unverified_target_identity_or_status'], 0)

    def test_bad_scoreboard_event_does_not_discard_independent_valid_fixture(self):
        def mutate(odds, board):
            broken = deepcopy(board['events'][0]); broken['id'] = 'broken'
            broken['competitions'] = []
            board['events'].insert(0, broken)
        result = self.run_case(mutate)
        self.assertEqual(result['verified_quote_count'], 1)
        self.assertEqual(result['excluded']['unverified_target_identity_or_status'], 1)

    def test_provider_id_cannot_refer_to_two_different_fixtures(self):
        def mutate(odds, board):
            duplicate = deepcopy(odds[0]); duplicate['home_team'] = 'Different fixture'
            odds.append(duplicate)
        self.assertFalse(self.run_case(mutate)['market_model_ready'])

    def test_missing_secret_reports_no_request(self):
        with tempfile.TemporaryDirectory() as d, patch.dict('os.environ', {}, clear=True), patch(collect.__module__ + '.build_opener') as fetch:
            r = collect(Path(d) / 'run')
            self.assertEqual(r['status'], 'MISSING_CREDENTIAL'); fetch.assert_not_called()

    def test_fetch_blocks_redirects_and_retains_safe_evidence_once(self):
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / 'odds.json'
            opener = MagicMock()
            opener.open.return_value.__enter__.return_value.read.return_value = b'[]'
            with patch(fetch.__module__ + '.build_opener', return_value=opener) as create:
                meta = fetch(ODDS + '?apiKey=SYNTHETIC_ONLY', ODDS, target)
                with self.assertRaises(FileExistsError):
                    fetch(ODDS + '?apiKey=SYNTHETIC_ONLY', ODDS, target)
            self.assertIsInstance(create.call_args.args[0], NoRedirect)
            self.assertEqual(meta['sha256'], hashlib.sha256(b'[]').hexdigest())
            self.assertNotIn('SYNTHETIC_ONLY', json.dumps(meta))
            self.assertEqual(target.read_bytes(), b'[]')

    def test_nonempty_provider_response_preserves_business_keys_through_fetch_and_build(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            odds, board = self.inputs(root)
            odds[0]['bookmakers'][0]['markets'].append({
                'key': 'h2h', 'last_update': '2026-11-12T12:00:00Z',
                'outcomes': [{'name': 'Home', 'price': 2.5},
                             {'name': 'Draw', 'price': 3.2},
                             {'name': 'Away', 'price': 2.8}]})
            odds_body, board_body = (json.dumps(value).encode() for value in (odds, board))
            opener = MagicMock()
            opener.open.return_value.__enter__.return_value.read.side_effect = [odds_body, board_body]
            with patch(fetch.__module__ + '.build_opener', return_value=opener), \
                    patch(fetch.__module__ + '.datetime') as clock:
                clock.now.return_value = self.now
                odds_meta = fetch(ODDS + '?apiKey=SYNTHETIC_ONLY', ODDS, root / 'odds.json')
                identity_meta = fetch(ESPN, ESPN, root / 'identity.json')
            self.assertEqual((root / 'odds.json').read_bytes(), odds_body)
            result = build(root, odds_meta, identity_meta, cutoff=self.now.isoformat(), now=self.now)
            self.assertEqual(result['verified_quote_count'], 2)
            self.assertEqual({row['value']['market'] for row in result['snapshots'][0]['observations']},
                             {'totals', 'h2h'})
            self.assertTrue(result['market_model_ready'])

    def test_fetch_refuses_unapproved_endpoint_or_mismatched_public_url_before_request(self):
        cases = [('https://evil.example/odds?apiKey=SYNTHETIC_ONLY', ODDS),
                 (ODDS + '?apiKey=SYNTHETIC_ONLY', ESPN),
                 (ESPN + '?apiKey=SYNTHETIC_ONLY', ESPN),
                 (ODDS + '?apiKey=SYNTHETIC_ONLY&markets=totals', ODDS),
                 (ODDS + '?apiKey=SYNTHETIC_ONLY', ODDS + '?apiKey=SYNTHETIC_ONLY')]
        with tempfile.TemporaryDirectory() as folder, patch(fetch.__module__ + '.build_opener') as create:
            for url, public in cases:
                with self.subTest(url=url), self.assertRaises(ValueError):
                    fetch(url, public, Path(folder) / 'odds.json')
            create.assert_not_called()

    def test_unsafe_or_oversized_response_is_not_saved(self):
        bodies = [b'[{"message":"SYNTHETIC_ONLY"}]',
                  b'[{"message":"\\u0053YNTHETIC_ONLY"}]',
                  b'[{"apiKey":"other-key"}]', b'{"error":"provider rejection"}',
                  b' ' * 20_000_001]
        for body in bodies:
            with self.subTest(size=len(body)), tempfile.TemporaryDirectory() as folder:
                target = Path(folder) / 'odds.json'
                opener = MagicMock()
                opener.open.return_value.__enter__.return_value.read.return_value = body
                with patch(fetch.__module__ + '.build_opener', return_value=opener), self.assertRaises(ValueError):
                    fetch(ODDS + '?apiKey=SYNTHETIC_ONLY', ODDS, target)
                self.assertFalse(target.exists())

    def test_missing_price_or_bookmaker_preserves_other_books(self):
        for missing in ('price', 'bookmaker'):
            def mutate(odds, board):
                books = odds[0]['bookmakers']; bad = deepcopy(books[0])
                if missing == 'price':
                    bad['key'] = 'broken'; bad['markets'][0]['outcomes'][0].pop('price')
                else:
                    bad.pop('key')
                books.insert(0, bad)
            r = self.run_case(mutate)
            self.assertEqual(r['verified_quote_count'], 1)
            self.assertEqual(r['excluded']['invalid_quote_or_timestamp'], 1)

    def test_exact_duplicates_count_once(self):
        r = self.run_case(lambda o,b: o[0]['bookmakers'].append(deepcopy(o[0]['bookmakers'][0])))
        self.assertEqual(r['verified_quote_count'], 1)
        self.assertEqual(r['excluded']['duplicate_quote'], 1)

    def test_conflicting_book_rejected_without_discarding_other_books(self):
        def mutate(o,b):
            books = o[0]['bookmakers']; conflict = deepcopy(books[0]); good = deepcopy(books[0])
            conflict['markets'][0]['outcomes'][0]['price'] = 2.1
            good['key'] = 'unaffected'; books.extend([conflict, good])
        r = self.run_case(mutate)
        self.assertEqual(r['verified_quote_count'], 1)
        self.assertEqual(r['excluded']['conflicting_market_group'], 1)
        self.assertEqual(r['snapshots'][0]['observations'][0]['value']['bookmaker'], 'unaffected')

    def alias_case(self, rule, *, side='home', mutate=lambda o, b: None, before_review=False):
        def setup(odds, board):
            team = board['events'][0]['competitions'][0]['competitors'][0 if side == 'home' else 1]['team']
            team.update(id=rule['espn_id'], displayName=rule['espn_name'])
            odds[0][side + '_team'] = rule['provider_name']
            if not before_review:
                odds[0]['bookmakers'][0]['markets'][0]['last_update'] = '2026-11-12T14:00:00Z'
            mutate(odds, board)
        return self.run_case(setup, now=None if before_review else self.now.replace(hour=14),
                             captured_at='2026-11-12T12:00:20Z' if before_review else '2026-11-12T14:00:20Z')

    def test_reviewed_team_ids_work_on_either_side_and_keep_raw_identity(self):
        for rule in ALIAS_REVIEW['teams']:
            for side in ('home', 'away'):
                with self.subTest(rule=rule, side=side):
                    r = self.alias_case(rule, side=side)
                    self.assertEqual(r['verified_quote_count'], 1)
                    row = r['snapshots'][0]['observations'][0]
                    evidence = row['identity_alias_review']
                    self.assertEqual(evidence['teams'][side], rule)
                    self.assertEqual(evidence['provider_source_names'][side], rule['provider_name'])
                    self.assertEqual(evidence['identity_source_names'][side], rule['espn_name'])
                    self.assertEqual(evidence['review_sha256'], r['identity_alias_review']['sha256'])
                    self.assertEqual(row['value']['quoted_at'], '2026-11-12T14:00:00Z')
                    self.assertEqual(row['observed_at'], '2026-11-12T14:00:20Z')
                    self.assertEqual(row['evidence']['sha256'], r['identity_mappings'][0]['odds_evidence_sha256'])

    def test_alias_cannot_be_backdated_before_identity_review(self):
        for rule in ALIAS_REVIEW['teams']:
            self.assertFalse(self.alias_case(rule, before_review=True)['market_model_ready'])

    def test_bosnia_alias_has_its_own_review_time_and_exact_team_id(self):
        if __package__:
            from .market_snapshot import team_identity
        else:
            from market_snapshot import team_identity
        team={'id':'452','displayName':'Bosnia-Herzegovina'}
        self.assertIsNone(team_identity(team,'Bosnia & Herzegovina','2026-11-15T12:00:00Z'))
        self.assertEqual(team_identity(team,'Bosnia & Herzegovina','2026-11-16T10:00:00Z')['espn_id'],'452')
        self.assertIsNone(team_identity({**team,'id':'999'},'Bosnia & Herzegovina','2026-11-16T10:00:00Z'))

    def test_alias_rejects_wrong_id_name_opponent_side_time_competition_and_phase(self):
        rule = ALIAS_REVIEW['teams'][0]
        mutations = [
            lambda o, b: b['events'][0]['competitions'][0]['competitors'][0]['team'].update(id='999'),
            lambda o, b: b['events'][0]['competitions'][0]['competitors'][0]['team'].update(displayName='Türkiye U21'),
            lambda o, b: o[0].update(home_team='turkey'),
            lambda o, b: o[0].update(away_team='Different'),
            lambda o, b: o[0].update(home_team='Away', away_team='Turkey'),
            lambda o, b: o[0].update(commence_time='2026-11-12T18:00:00Z'),
            lambda o, b: o[0].update(sport_key='soccer_other'),
            lambda o, b: b['events'][0]['season'].update(slug='knockout'),
        ]
        for mutate in mutations:
            self.assertFalse(self.alias_case(rule, mutate=mutate)['market_model_ready'])

    def test_exact_and_alias_candidates_are_ambiguous_not_first_wins(self):
        def mutate(odds, board):
            duplicate = deepcopy(odds[0]); duplicate.update(id='o2', home_team='Türkiye')
            odds.append(duplicate)
        r = self.alias_case(ALIAS_REVIEW['teams'][0], mutate=mutate)
        self.assertFalse(r['market_model_ready'])
        self.assertEqual(r['excluded']['missing_or_ambiguous_identity'], 1)

    def test_exact_matches_have_no_alias_metadata_added_to_observations(self):
        row = self.run_case()['snapshots'][0]['observations'][0]
        self.assertNotIn('identity_alias_review', row)

    def test_nations_registry_remains_pr39_and_cannot_cross_competition(self):
        from automation.market_snapshot import (ALIAS_REGISTRY, ALIAS_REVIEW_SHA256,
                                                alias_registry, review_sha)
        self.assertEqual(alias_registry('uefa.nations'), ALIAS_REGISTRY)
        self.assertEqual(review_sha(ALIAS_REGISTRY), ALIAS_REVIEW_SHA256)
        self.assertEqual(ALIAS_REVIEW_SHA256,
                         '9dcd2ea9e399208f12bdeea51dd7d1b5c22f7b99c412d7503a2ea384e2fb1b3f')
        self.assertEqual([r['version'] for r in ALIAS_REGISTRY['reviews']],
                         ['nations-national-teams-20261112-1', 'nations-bosnia-20261116-1'])
        self.assertEqual(ALIAS_REGISTRY['reviews'][1]['reviewed_at'], '2026-11-16T09:30:46+00:00')
        team = {'id': '452', 'displayName': 'Bosnia-Herzegovina'}
        self.assertIsNone(team_identity(team, 'Bosnia & Herzegovina', '2026-11-17T00:00:00Z', 'bra.1'))
        self.assertEqual(review_sha(alias_registry('bra.1')),
                         'd1ed04b608f8942cd4f1f08900a3274806f57f527b43f0e5acb15a38637870ef')
        self.assertEqual({r['cohort'] for r in ADDITIONAL_ALIAS_REVIEWS}, {
            'bra.1', 'eng.1', 'eng.2', 'esp.1', 'ger.1', 'ita.1', 'fra.1', 'ned.1', 'nor.1',
            'jpn.1', 'usa.1', 'aus.1', 'por.1', 'ger.dfb_pokal', 'ita.coppa_italia',
            'uefa.champions', 'uefa.europa', 'uefa.europa.conf',
        })

    def test_brazil_calendar_season_is_regular_but_cup_and_wrong_year_are_not(self):
        def setup(o, b):
            b['leagues'][0]['slug'] = 'bra.1'
            b['events'][0]['season'].update(year=2026, slug='2026-brasileiro-serie-a')
            o[0]['sport_key'] = 'soccer_brazil_campeonato'
        result = self.run_case(setup, competition='bra.1')
        self.assertEqual(result['covered_fixture_count'], 1)
        self.assertEqual(result['snapshots'][0]['target']['cohort'], 'bra.1')
        self.assertEqual(result['snapshots'][0]['target']['stage'], 'regular')
        for season in ({'year':2026,'slug':'2026-copa-do-brasil'},
                       {'year':2025,'slug':'2025-brasileiro-serie-a'},
                       {'slug':'2026-brasileiro-serie-a'}):
            def bad(o,b):
                setup(o,b); b['events'][0]['season'] = dict(season, type={'id': '1'})
            self.assertFalse(self.run_case(bad, competition='bra.1')['market_model_ready'])

    def test_new_aliases_keep_scope_id_and_review_time_boundaries(self):
        from automation.market_snapshot import alias_registry

        for review in ADDITIONAL_ALIAS_REVIEWS:
            rule = review['teams'][0]
            team = {'id': rule['espn_id'], 'displayName': rule['espn_name']}
            at = datetime.fromisoformat(review['reviewed_at'])
            if review.get('provider', 'the-odds-api') != 'the-odds-api':
                # Non-Odds-API aliases (e.g. api-football) must stay isolated from the-odds-api registry.
                self.assertNotIn(review, alias_registry(review['cohort'])['reviews'])
                if rule['espn_name'] != rule['provider_name'] and review['provider'] == 'api-football':
                    # Distinct provider-only spellings must not resolve through market_snapshot.team_identity
                    # unless an independent the-odds-api review also exists for the exact pair.
                    odds_pairs = {
                        (t['espn_id'], t['espn_name'], t['provider_name'])
                        for r in alias_registry(review['cohort'])['reviews']
                        for t in r['teams']
                    }
                    if (rule['espn_id'], rule['espn_name'], rule['provider_name']) not in odds_pairs:
                        self.assertIsNone(team_identity(team, rule['provider_name'], at.isoformat(), review['cohort']))
                continue
            args = (team, rule['provider_name'], at.isoformat(), review['cohort'])
            self.assertEqual(team_identity(*args), rule)
            self.assertIsNone(team_identity(team, rule['provider_name'], (at - timedelta(seconds=1)).isoformat(), review['cohort']))
            self.assertIsNone(team_identity(dict(team, id='999'), *args[1:]))
            other = 'bra.1' if review['cohort'] == 'uefa.nations' else 'uefa.nations'
            self.assertIsNone(team_identity(team, rule['provider_name'], args[2], other))

    def test_new_alias_snapshot_records_its_own_review_not_the_old_catalog(self):
        from automation.market_snapshot import SCOPES

        for review in ADDITIONAL_ALIAS_REVIEWS:
            if review.get('provider', 'the-odds-api') != 'the-odds-api':
                continue
            rule = review['teams'][0]
            at = datetime.fromisoformat(review['reviewed_at'])
            if review['cohort'] in {'usa.1', 'ger.dfb_pokal', 'ita.coppa_italia'}:
                # A quote-contract alias does not enable a new scheduled-collector route.
                self.assertNotIn(review['cohort'], SCOPES)
                with self.assertRaises(KeyError):
                    self.run_case(competition=review['cohort'])
                continue
            def setup(o,b):
                b['leagues'][0]['slug'] = review['cohort']
                event=b['events'][0]; event['date']=(at+timedelta(hours=3)).isoformat()
                year = datetime.fromisoformat(event['date']).year
                if review['cohort'] == 'bra.1':
                    event['season'].update(year=year, slug=f'{year}-brasileiro-serie-a')
                else:
                    event['season'].update(slug=SCOPES[review['cohort']][1])
                event['competitions'][0]['competitors'][1]['team'].update(id=rule['espn_id'],displayName=rule['espn_name'])
                o[0].update(sport_key=review['sport_key'],commence_time=event['date'],away_team=rule['provider_name'])
                o[0]['bookmakers'][0]['markets'][0]['last_update']=at.isoformat()
            result=self.run_case(setup,now=at+timedelta(seconds=30),captured_at=(at+timedelta(seconds=20)).isoformat(),competition=review['cohort'])
            self.assertEqual(result['covered_fixture_count'],1)
            evidence=result['snapshots'][0]['observations'][0]['identity_alias_review']
            self.assertEqual(evidence['used_reviews'],[review])
            self.assertEqual(evidence['reviewed_at'],review['reviewed_at'])
            self.assertEqual(evidence['teams']['away'],rule)
            self.assertEqual(evidence['review_sha256'],result['identity_alias_review']['sha256'])

    def test_stale_sharp_book_does_not_discard_other_fresh_sharp_books(self):
        from automation.market_snapshot import COLLECT_MAX_AGE_SECONDS, DEFAULT_REGIONS
        self.assertEqual(DEFAULT_REGIONS, 'eu,uk')
        self.assertEqual(COLLECT_MAX_AGE_SECONDS, 3600)
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            odds, board = self.inputs(root)
            odds[0]['bookmakers'] = [
                {
                    'key': 'pinnacle',
                    'markets': [{
                        'key': 'h2h',
                        'last_update': '2026-11-12T10:30:00Z',  # >1h stale
                        'outcomes': [
                            {'name': 'Home', 'price': 2.1},
                            {'name': 'Draw', 'price': 3.4},
                            {'name': 'Away', 'price': 3.6},
                        ],
                    }],
                },
                {
                    'key': 'betfair_ex_eu',
                    'markets': [{
                        'key': 'h2h',
                        'last_update': '2026-11-12T11:45:00Z',  # 15m old -> fresh within 1h
                        'outcomes': [
                            {'name': 'Home', 'price': 2.12},
                            {'name': 'Draw', 'price': 3.45},
                            {'name': 'Away', 'price': 3.55},
                        ],
                    }],
                },
                {
                    'key': 'bet365',
                    'markets': [{
                        'key': 'totals',
                        'last_update': '2026-11-12T11:50:00Z',  # 10m old -> fresh within 1h
                        'outcomes': [
                            {'name': 'Over', 'price': 1.92, 'point': 2.5},
                            {'name': 'Under', 'price': 1.96, 'point': 2.5},
                        ],
                    }],
                },
            ]
            metas = []
            for name, data in [('odds', odds), ('identity', board)]:
                p = root / (name + '.json')
                p.write_text(json.dumps(data), encoding='utf-8')
                metas.append({
                    'file': p.name,
                    'sha256': hashlib.sha256(p.read_bytes()).hexdigest(),
                    'url': 'https://example.org/' + name,
                    'captured_at': '2026-11-12T12:00:20Z',
                })
            result = build(root, *metas, cutoff=self.now.isoformat(), now=self.now,
                           market_max_age_seconds=3600)
            self.assertTrue(result['market_model_ready'])
            self.assertEqual(result['verified_quote_count'], 2)
            self.assertEqual(result['sharp_books_present'], ['bet365', 'betfair_ex_eu'])
            self.assertEqual(result['snapshots'][0]['excluded']['stale_current_evidence'], 1)

    def test_real_espn_season_slugs_pass_and_playoffs_or_cups_stay_rejected(self):
        real_cases = [
            ('eng.1', 'soccer_epl', '2026-27-english-premier-league', 14308),
            ('esp.1', 'soccer_spain_la_liga', '2026-27-laliga', 14357),
            ('ita.1', 'soccer_italy_serie_a', '2026-27-italian-serie-a', 14240),
            ('ger.1', 'soccer_germany_bundesliga', '2026-27-german-bundesliga', 14358),
            ('fra.1', 'soccer_france_ligue_one', '2026-27-ligue-1', 14252),
            ('por.1', 'soccer_portugal_primeira_liga', '2026-27-portuguese-primeira-liga', 14361),
            ('nor.1', 'soccer_norway_eliteserien', '2026-eliteserien', 13943),
            ('ned.1', 'soccer_netherlands_eredivisie', 'regular-season', 14250),
        ]
        for comp, sport_key, slug, season_type in real_cases:
            with self.subTest(comp=comp, slug=slug):
                def setup(odds, board, _comp=comp, _sk=sport_key, _slug=slug, _st=season_type):
                    board['leagues'][0] = {
                        'slug': _comp,
                        'season': {'year': 2026, 'type': {'id': '1', 'type': _st, 'name': _slug}},
                    }
                    board['events'][0]['season'] = {'year': 2026, 'type': _st, 'slug': _slug}
                    odds[0]['sport_key'] = _sk
                res = self.run_case(setup, competition=comp)
                self.assertEqual(res['covered_fixture_count'], 1)
                self.assertEqual(res['snapshots'][0]['target']['stage'], 'regular')

        # Non-regular playoff / cup / relegation slugs (including hyphenated play-offs) must remain rejected
        for bad_slug in (
            '2026-27-italian-serie-a-relegation-playoffs',
            '2026-27-italian-serie-a-play-offs',
            '2026-27-italian-serie-a-play\u2011offs',
            '2026-27-knock\u2212out-stage',
            '2026-27-play-off-descida',
            '2026-27-knock-out-stage',
            '2026-coppa-italia-cup',
            'knockout',
        ):
            with self.subTest(bad_slug=bad_slug):
                def setup_bad(odds, board, _slug=bad_slug):
                    board['leagues'][0] = {
                        'slug': 'ita.1',
                        'season': {'year': 2026, 'type': {'id': '1', 'type': 14240, 'name': 'Regular Season'}},
                    }
                    board['events'][0]['season'] = {'year': 2026, 'type': 14240, 'slug': _slug}
                    odds[0]['sport_key'] = 'soccer_italy_serie_a'
                res = self.run_case(setup_bad, competition='ita.1')
                self.assertFalse(res['market_model_ready'])
                self.assertEqual(res['eligible_fixture_count'], 0)

        # Structured season.type VETO overrides a normal regular-season slug!
        structured_veto_cases = [
            (
                'event_type_dict_id_2_relegation',
                {'slug': 'ita.1', 'season': {'year': 2026, 'type': {'id': '1', 'type': 14240, 'name': '2026-27 Italian Serie A'}}},
                {'year': 2026, 'slug': '2026-27-italian-serie-a', 'type': {'id': '2', 'type': 2, 'name': 'Relegation Play-offs'}},
            ),
            (
                'league_type_dict_relegation_name',
                {'slug': 'ita.1', 'season': {'year': 2026, 'type': {'id': '2', 'type': 14240, 'name': 'Relegation'}}},
                {'year': 2026, 'slug': '2026-27-italian-serie-a', 'type': 14240},
            ),
            (
                'event_type_code_differs_from_league_regular_type',
                {'slug': 'ita.1', 'season': {'year': 2026, 'type': {'id': '1', 'type': 14240, 'name': '2026-27 Italian Serie A'}}},
                {'year': 2026, 'slug': '2026-27-italian-serie-a', 'type': 99999},
            ),
            (
                'standalone_postseason_type_code_2',
                {'slug': 'ita.1'},
                {'year': 2026, 'slug': '2026-27-italian-serie-a', 'type': 2},
            ),
            (
                'postseason_code_3_with_incomplete_regular_league_type',
                {'slug': 'ita.1', 'season': {'type': {'id': '1', 'name': 'Regular Season'}}},
                {'year': 2026, 'slug': '2026-27-italian-serie-a', 'type': 3},
            ),
            (
                'unknown_event_code_with_incomplete_league_type',
                {'slug': 'ita.1', 'season': {'type': {'id': '1'}}},
                {'year': 2026, 'slug': '2026-27-italian-serie-a', 'type': 14240},
            ),
            (
                'unicode_playoffs_in_structured_type_name',
                {'slug': 'ita.1'},
                {'year': 2026, 'slug': '2026-27-italian-serie-a', 'type': {'id': '1', 'name': 'Play\u2011offs'}},
            ),
        ]
        for label, league_obj, ev_season in structured_veto_cases:
            with self.subTest(structured_veto=label):
                def setup_veto(odds, board, _lg=league_obj, _es=ev_season):
                    board['leagues'][0] = deepcopy(_lg)
                    board['events'][0]['season'] = deepcopy(_es)
                    odds[0]['sport_key'] = 'soccer_italy_serie_a'
                res = self.run_case(setup_veto, competition='ita.1')
                self.assertFalse(res['market_model_ready'])
                self.assertEqual(res['eligible_fixture_count'], 0)

    def test_espn_proxy_url_or_inferred_quote_time_rejected(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            odds, board = self.inputs(root)
            odds_path = root / 'odds.json'
            board_path = root / 'identity.json'
            odds_path.write_text(json.dumps(odds), encoding='utf-8')
            board_path.write_text(json.dumps(board), encoding='utf-8')
            id_meta = {
                'file': board_path.name,
                'sha256': hashlib.sha256(board_path.read_bytes()).hexdigest(),
                'url': 'https://site.api.espn.com/apis/site/v2/sports/soccer/uefa.nations/scoreboard',
                'captured_at': '2026-11-12T12:00:20Z',
            }
            for espn_url in (
                'https://site.api.espn.com/apis/site/v2/sports/soccer/ita.1/summary?event=1',
                'https://site.api.espn.com./apis/site/v2/sports/soccer/ita.1/summary?event=1',
                'https://a.espncdn.com/soccer/odds',
            ):
                with self.subTest(espn_url=espn_url):
                    espn_odds_meta = {
                        'file': odds_path.name,
                        'sha256': hashlib.sha256(odds_path.read_bytes()).hexdigest(),
                        'url': espn_url,
                        'captured_at': '2026-11-12T12:00:20Z',
                    }
                    with self.assertRaisesRegex(ValueError, 'ESPN capture-time proxy'):
                        build(root, espn_odds_meta, id_meta, cutoff=self.now.isoformat(), now=self.now)

        # Inferred / proxy quote_time_basis and variant price_time_basis inside provider market are excluded
        for field_name in ('quote_time_basis', 'price_time_basis'):
            with self.subTest(field_name=field_name):
                res = self.run_case(lambda o, b, _k=field_name: o[0]['bookmakers'][0]['markets'][0].update(
                    {_k: 'capture_time_proxy_espn_omits_quoted_at'}
                ))
                self.assertFalse(res['market_model_ready'])
                self.assertEqual(res['excluded']['proxy_or_inferred_quote_time'], 1)

    def test_cross_competition_club_reuse_in_build_preserves_source_cohort_and_gates_on_effective_at(self):
        if __package__:
            from .market_snapshot import CLUB_CROSS_COMPETITION_ALIAS_EFFECTIVE_AT
        else:
            from market_snapshot import CLUB_CROSS_COMPETITION_ALIAS_EFFECTIVE_AT
        effective = datetime.fromisoformat(CLUB_CROSS_COMPETITION_ALIAS_EFFECTIVE_AT)
        # AFC Bournemouth (espn:349) is registered in eng.1; reuse in ita.1 (a club SCOPES target)
        # must fail before EFFECTIVE_AT and pass at/after EFFECTIVE_AT while recording cohort='eng.1'.
        for label, cutoff_dt, expected_ready in (
            ('before_effective', effective - timedelta(seconds=1), False),
            ('at_effective', effective + timedelta(seconds=30), True),
        ):
            with self.subTest(label=label):
                def setup(o, b, _dt=cutoff_dt):
                    b['leagues'][0]['slug'] = 'ita.1'
                    ev = b['events'][0]
                    ev['date'] = (_dt + timedelta(hours=3)).isoformat()
                    ev['season']['slug'] = 'regular-season'
                    ev['competitions'][0]['competitors'][0]['team'].update(
                        id='349', displayName='AFC Bournemouth',
                    )
                    o[0].update(
                        sport_key='soccer_italy_serie_a',
                        commence_time=ev['date'],
                        home_team='Bournemouth',
                    )
                    o[0]['bookmakers'][0]['markets'][0]['last_update'] = (_dt - timedelta(seconds=10)).isoformat()

                res = self.run_case(
                    setup,
                    now=cutoff_dt,
                    captured_at=(cutoff_dt - timedelta(seconds=5)).isoformat(),
                    competition='ita.1',
                )
                self.assertEqual(res['market_model_ready'], expected_ready)
                if expected_ready:
                    row = res['snapshots'][0]['observations'][0]
                    ev_alias = row['identity_alias_review']
                    self.assertTrue(ev_alias['cross_competition_reused'])
                    self.assertEqual(ev_alias['cross_competition_effective_at'], CLUB_CROSS_COMPETITION_ALIAS_EFFECTIVE_AT)
                    self.assertEqual(ev_alias['used_reviews'][0]['cohort'], 'eng.1')
                    self.assertEqual(ev_alias['matched_rules'][0]['cohort'], 'eng.1')
                    self.assertEqual(ev_alias['matched_rules'][0]['version'], ev_alias['used_reviews'][0]['version'])
                    self.assertEqual(ev_alias['matched_rules'][0]['reviewed_at'], ev_alias['used_reviews'][0]['reviewed_at'])

    def test_cross_competition_conflicting_rules_rejected_in_market_snapshot(self):
        if __package__:
            from . import market_snapshot as ms
        else:
            import market_snapshot as ms
        effective = datetime.fromisoformat(ms.CLUB_CROSS_COMPETITION_ALIAS_EFFECTIVE_AT)
        after = (effective + timedelta(minutes=1)).isoformat()
        fake_conflict = deepcopy(ms.ADDITIONAL_ALIAS_REVIEWS) + [{
            'version': 'conflict-test-20261208-1',
            'reviewed_at': '2026-12-05T17:58:24.721038+08:00',
            'provider': 'the-odds-api',
            'sport_key': 'soccer_france_coupe_de_france',
            'cohort': 'fra.coupe_de_france',
            'phase': 'cup',
            'teams': [{'espn_id': '160', 'espn_name': 'Paris Saint-Germain', 'provider_name': 'PSG'}],
        }]
        with patch.object(ms, 'ADDITIONAL_ALIAS_REVIEWS', fake_conflict):
            self.assertIsNone(ms.team_identity(
                {'id': '160', 'displayName': 'Paris Saint-Germain'},
                'Paris Saint Germain',
                after,
                'uefa.europa',
            ))

    def test_uefa_club_scopes_validate_league_phase_knockout_and_reject_qualifying_or_aet(self):
        if __package__:
            from .market_snapshot import CLUB_CROSS_COMPETITION_ALIAS_EFFECTIVE_AT, SCOPES
        else:
            from market_snapshot import CLUB_CROSS_COMPETITION_ALIAS_EFFECTIVE_AT, SCOPES
        self.assertEqual(SCOPES['uefa.champions'][0], 'soccer_uefa_champs_league')
        self.assertEqual(SCOPES['uefa.europa'][0], 'soccer_uefa_europa_league')
        self.assertEqual(SCOPES['uefa.europa.conf'][0], 'soccer_uefa_europa_conference_league')

        after = datetime.fromisoformat(CLUB_CROSS_COMPETITION_ALIAS_EFFECTIVE_AT) + timedelta(minutes=5)
        for comp, sport_key, type_id in (
            ('uefa.champions', 'soccer_uefa_champs_league', 14534),
            ('uefa.europa', 'soccer_uefa_europa_league', 14540),
            ('uefa.europa.conf', 'soccer_uefa_europa_conference_league', 14546),
        ):
            with self.subTest(competition=comp, mode='league_phase_and_club_reuse'):
                def setup_lp(o, b, _comp=comp, _sport=sport_key, _tid=type_id):
                    b['leagues'] = [{
                        'slug': _comp,
                        'season': {
                            'year': 2026,
                            'type': {'id': '1', 'type': _tid, 'name': 'League Phase', 'abbreviation': 'League Phase'},
                        },
                    }]
                    ev = b['events'][0]
                    ev['date'] = (after + timedelta(hours=3)).isoformat()
                    ev['season'] = {'year': 2026, 'type': _tid, 'slug': 'league-phase'}
                    # Internazionale (espn:110) registered in ita.1 -> Inter Milan must cross-reuse in UEFA clubs
                    ev['competitions'][0]['competitors'][0]['team'].update(id='110', displayName='Internazionale')
                    o[0].update(sport_key=_sport, commence_time=ev['date'], home_team='Inter Milan')
                    o[0]['bookmakers'][0]['markets'][0]['last_update'] = (after - timedelta(seconds=10)).isoformat()

                res = self.run_case(
                    setup_lp,
                    now=after,
                    captured_at=(after - timedelta(seconds=5)).isoformat(),
                    competition=comp,
                )
                self.assertTrue(res['market_model_ready'])
                self.assertEqual(res['covered_fixture_count'], 1)
                self.assertEqual(res['snapshots'][0]['target']['stage'], 'league_phase')
                self.assertEqual(res['snapshots'][0]['target']['cohort'], comp)
                ev_alias = res['snapshots'][0]['observations'][0]['identity_alias_review']
                self.assertTrue(ev_alias['cross_competition_reused'])
                self.assertEqual(ev_alias['matched_rules'][0]['cohort'], 'ita.1')

        # Knockout regulation_90 accepted as stage='knockout'
        for slug in ('knockout-phase-playoffs', 'round-of-16', 'quarterfinals'):
            with self.subTest(knockout_slug=slug):
                def setup_ko(o, b, _slug=slug):
                    b['leagues'] = [{
                        'slug': 'uefa.champions',
                        'season': {'year': 2026, 'type': {'id': '2', 'type': 14535, 'name': 'Knockout Phase'}},
                    }]
                    ev = b['events'][0]
                    ev['date'] = (after + timedelta(hours=3)).isoformat()
                    ev['season'] = {'year': 2026, 'type': 14535, 'slug': _slug}
                    o[0].update(sport_key='soccer_uefa_champs_league', commence_time=ev['date'])
                    o[0]['bookmakers'][0]['markets'][0]['last_update'] = (after - timedelta(seconds=10)).isoformat()

                res = self.run_case(
                    setup_ko,
                    now=after,
                    captured_at=(after - timedelta(seconds=5)).isoformat(),
                    competition='uefa.champions',
                )
                self.assertTrue(res['market_model_ready'])
                self.assertEqual(res['snapshots'][0]['target']['stage'], 'knockout')

        # Disallowed phases or non-regulation-90 (AET/penalties/qualifying/super-cup/type mismatch) rejected fail-closed
        rejected_cases = [
            ('qualifying_slug', lambda ev, lg: ev['season'].update(slug='qualifying')),
            ('preliminary_slug', lambda ev, lg: ev['season'].update(slug='preliminary-round')),
            ('super_cup_slug', lambda ev, lg: ev['season'].update(slug='super-cup')),
            ('aet_score_basis', lambda ev, lg: ev.update(score_basis='after_extra_time')),
            ('penalties_status', lambda ev, lg: ev['status']['type'].update(detail='Penalties')),
            ('extra_time_note', lambda ev, lg: ev['competitions'][0].update(notes=[{'headline': 'After Extra Time'}])),
            ('phase_type_mismatch', lambda ev, lg: ev['season'].update(type=99999)),
            ('league_qualifying_type', lambda ev, lg: lg['season']['type'].update(name='First Qualifying Round')),
        ]
        for label, mutate_ev in rejected_cases:
            with self.subTest(rejected=label):
                def setup_bad(o, b, _fn=mutate_ev):
                    b['leagues'] = [{
                        'slug': 'uefa.champions',
                        'season': {'year': 2026, 'type': {'id': '1', 'type': 14534, 'name': 'League Phase'}},
                    }]
                    ev = b['events'][0]
                    ev['date'] = (after + timedelta(hours=3)).isoformat()
                    ev['season'] = {'year': 2026, 'type': 14534, 'slug': 'league-phase'}
                    _fn(ev, b['leagues'][0])
                    o[0].update(sport_key='soccer_uefa_champs_league', commence_time=ev['date'])
                    o[0]['bookmakers'][0]['markets'][0]['last_update'] = (after - timedelta(seconds=10)).isoformat()

                res = self.run_case(
                    setup_bad,
                    now=after,
                    captured_at=(after - timedelta(seconds=5)).isoformat(),
                    competition='uefa.champions',
                )
                self.assertFalse(res['market_model_ready'])
                self.assertEqual(res['eligible_fixture_count'], 0)

    def test_jpn1_2026_27_regular_season_phase_id_4_allowed_and_fail_closed(self):
        # ESPN's real 2026-27 J1 League regular-season shape uses season.type.id='4' with
        # explicit name='Regular Season', positive type=14287, and event season.slug='regular-season'.
        def setup_jpn1_ok(o, b):
            b['leagues'] = [{
                'slug': 'jpn.1',
                'season': {
                    'year': 2026,
                    'displayName': '2026-27 Japanese J1 League',
                    'type': {'id': '4', 'type': 14287, 'name': 'Regular Season', 'abbreviation': 'Regular Season'},
                },
            }]
            b['events'][0]['season'] = {'year': 2026, 'type': 14287, 'slug': 'regular-season'}
            o[0]['sport_key'] = 'soccer_japan_j_league'

        res_ok = self.run_case(setup_jpn1_ok, competition='jpn.1')
        self.assertTrue(res_ok['market_model_ready'])
        self.assertEqual(res_ok['covered_fixture_count'], 1)
        self.assertEqual(res_ok['snapshots'][0]['target']['stage'], 'regular')

        # Strict fail-closed boundaries: non-regular names/slugs/codes, mismatched codes, and other leagues stay rejected.
        rejected = [
            (
                'jpn.1', 'soccer_japan_j_league',
                {'id': '4', 'type': 14287, 'name': 'Relegation Playoffs', 'abbreviation': 'Playoffs'},
                {'year': 2026, 'type': 14287, 'slug': 'regular-season'},
            ),
            (
                'jpn.1', 'soccer_japan_j_league',
                {'id': '4', 'type': 14287, 'name': 'Regular Season', 'abbreviation': 'Playoffs'},
                {'year': 2026, 'type': 14287, 'slug': 'regular-season'},
            ),
            (
                'jpn.1', 'soccer_japan_j_league',
                {'id': '4', 'type': 2, 'name': 'Regular Season', 'abbreviation': 'Regular Season'},
                {'year': 2026, 'type': 2, 'slug': 'regular-season'},
            ),
            (
                'jpn.1', 'soccer_japan_j_league',
                {'id': '4', 'type': 14287, 'name': 'Regular Season', 'abbreviation': 'Regular Season'},
                {'year': 2026, 'type': 99999, 'slug': 'regular-season'},
            ),
            (
                'jpn.1', 'soccer_japan_j_league',
                {'id': '4', 'type': 14287, 'name': 'Regular Season', 'abbreviation': 'Regular Season'},
                {'year': 2026, 'type': 14287, 'slug': '2026-27-j1-league-playoffs'},
            ),
            (
                'jpn.1', 'soccer_japan_j_league',
                {'id': '4', 'type': 14287, 'name': 'Regular Season', 'abbreviation': 'Regular Season'},
                {'year': 2026, 'type': 14287, 'slug': '2026-j1-league'},
            ),
            (
                'ita.1', 'soccer_italy_serie_a',
                {'id': '4', 'type': 14240, 'name': 'Regular Season', 'abbreviation': 'Regular Season'},
                {'year': 2026, 'type': 14240, 'slug': 'regular-season'},
            ),
        ]
        for idx, (comp, sport_key, lg_type, ev_season) in enumerate(rejected):
            with self.subTest(case=idx, comp=comp, lg_type=lg_type, ev_season=ev_season):
                def setup_bad(o, b, _comp=comp, _sk=sport_key, _lt=lg_type, _es=ev_season):
                    b['leagues'] = [{'slug': _comp, 'season': {'year': 2026, 'type': dict(_lt)}}]
                    b['events'][0]['season'] = dict(_es)
                    o[0]['sport_key'] = _sk
                res_bad = self.run_case(setup_bad, competition=comp)
                self.assertFalse(res_bad['market_model_ready'])
                self.assertEqual(res_bad['eligible_fixture_count'], 0)

    def test_aus1_regular_season_validated_and_finals_or_cup_rejected(self):
        if __package__:
            from .market_snapshot import SCOPES
        else:
            from market_snapshot import SCOPES
        self.assertEqual(SCOPES['aus.1'], ('soccer_australia_aleague', 'regular-season', 'regular'))

        # Real ESPN 2026-27 A-League Men regular-season shape with reviewed aus.1 aliases
        now = datetime(2026, 12, 15, 7, 10, 0, tzinfo=timezone.utc)
        kickoff = (now + timedelta(hours=1, minutes=20)).isoformat()
        quote_time = (now - timedelta(seconds=20)).isoformat()
        captured = (now - timedelta(seconds=5)).isoformat()

        def setup_aus1_ok(o, b):
            b['leagues'] = [{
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
            }]
            ev = b['events'][0]
            ev['date'] = kickoff
            ev['season'] = {'year': 2026, 'type': 14401, 'slug': 'regular-season'}
            ev['competitions'][0]['competitors'][0]['team'].update(id='5321', displayName='Adelaide United FC')
            ev['competitions'][0]['competitors'][1]['team'].update(id='5326', displayName='Brisbane Roar FC')
            o[0].update(
                sport_key='soccer_australia_aleague',
                home_team='Adelaide United',
                away_team='Brisbane Roar',
                commence_time=kickoff,
            )
            o[0]['bookmakers'][0]['markets'][0]['last_update'] = quote_time

        res_ok = self.run_case(setup_aus1_ok, now=now, captured_at=captured, competition='aus.1')
        self.assertTrue(res_ok['market_model_ready'])
        self.assertEqual(res_ok['covered_fixture_count'], 1)
        self.assertEqual(res_ok['snapshots'][0]['target']['cohort'], 'aus.1')
        self.assertEqual(res_ok['snapshots'][0]['target']['stage'], 'regular')

        # Regular-season slugs without league.season mapping also validate via REGULAR_SEASON_SLUG_PATTERNS
        for slug in ('regular-season', '2026-27-australian-a-league-men', '2026-27-a-league'):
            with self.subTest(regular_slug=slug):
                def setup_pattern(o, b, _slug=slug):
                    b['leagues'] = [{'slug': 'aus.1'}]
                    b['events'][0]['season'] = {'year': 2026, 'type': {'id': '1'}, 'slug': _slug}
                    o[0]['sport_key'] = 'soccer_australia_aleague'
                res_pat = self.run_case(setup_pattern, competition='aus.1')
                self.assertTrue(res_pat['market_model_ready'])
                self.assertEqual(res_pat['snapshots'][0]['target']['stage'], 'regular')

        # Finals, playoffs, cup, postseason phase codes, and mismatched league/event phase codes stay fail-closed
        rejected = [
            ('finals_series_slug', {'id': '1', 'type': 14401, 'name': 'Regular Season'}, {'year': 2026, 'type': 14401, 'slug': 'finals-series'}),
            ('a_league_finals_slug', {'id': '1', 'type': 14401, 'name': 'Regular Season'}, {'year': 2026, 'type': 14401, 'slug': '2026-27-a-league-finals'}),
            ('grand_final_slug', {'id': '1', 'type': 14401, 'name': 'Regular Season'}, {'year': 2026, 'type': 14401, 'slug': 'grand-final'}),
            ('playoffs_slug', {'id': '1', 'type': 14401, 'name': 'Regular Season'}, {'year': 2026, 'type': 14401, 'slug': 'playoffs'}),
            ('australia_cup_slug', {'id': '1', 'type': 14401, 'name': 'Regular Season'}, {'year': 2026, 'type': 14401, 'slug': 'australia-cup'}),
            ('league_finals_name', {'id': '1', 'type': 14401, 'name': 'Finals Series'}, {'year': 2026, 'type': 14401, 'slug': 'regular-season'}),
            ('phase_code_mismatch', {'id': '1', 'type': 14401, 'name': 'Regular Season'}, {'year': 2026, 'type': 99999, 'slug': 'regular-season'}),
            ('postseason_type_id_2', {'id': '2', 'type': 14402, 'name': 'Finals'}, {'year': 2026, 'type': 14402, 'slug': 'regular-season'}),
            ('postseason_code_3', {'id': '1', 'type': 3, 'name': 'Regular Season'}, {'year': 2026, 'type': 3, 'slug': 'regular-season'}),
        ]
        for label, lg_type, ev_season in rejected:
            with self.subTest(rejected=label):
                def setup_bad(o, b, _lt=lg_type, _es=ev_season):
                    b['leagues'] = [{'slug': 'aus.1', 'season': {'year': 2026, 'type': dict(_lt)}}]
                    b['events'][0]['season'] = dict(_es)
                    o[0]['sport_key'] = 'soccer_australia_aleague'
                res_bad = self.run_case(setup_bad, competition='aus.1')
                self.assertFalse(res_bad['market_model_ready'])
                self.assertEqual(res_bad['eligible_fixture_count'], 0)


if __name__ == '__main__':
    unittest.main()
