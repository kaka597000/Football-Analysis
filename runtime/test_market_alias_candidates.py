"""Forward-only reviewed identities, scoped sport keys and read-only freeze export."""
from copy import deepcopy
from datetime import datetime, timedelta
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from runtime import quote_contract as contract
from runtime.automation.market_snapshot import team_identity
from runtime.prediction_service import run
from runtime.research.analysis_freeze import DEFAULT_TRACK, save
from runtime.test_single_model_review import _make_live_fixture
from scripts.export_market_alias_candidates import export_candidates

ROOT = Path(__file__).resolve().parents[1]
BOOKS = [('Pinnacle', {'home': 2.1, 'draw': 3.3, 'away': 3.5}, {'over': 1.92, 'under': 1.96})]


def fixture(cohort, home, away, **kwargs):
    return _make_live_fixture('espn:99000888', cohort, home, away, books=BOOKS, **kwargs)


def at_cutoff(cohort, team, cutoff, **kwargs):
    # Provide bookmaker time, query time and kickoff relative to this exact test cutoff.
    with patch('runtime.test_single_model_review.datetime', wraps=datetime) as clock:
        clock.now.return_value = cutoff + timedelta(minutes=2)
        game = fixture(cohort, team['espn_name'], 'Review opponent',
                       raw_home=team['provider_name'], **kwargs)
    game['home_id'] = 'espn:' + team['espn_id']
    return game


def freeze(root, game, payload=None):
    return save(payload if payload is not None else run(game), game, stage='prematch',
                track=DEFAULT_TRACK, root=root)


class MarketAliasReviewTests(unittest.TestCase):
    def test_registered_pairs_are_bound_and_formal_only_at_applicable_cutoffs(self):
        reviews = json.loads((ROOT / 'configs/market-team-alias-reviews.json').read_text(encoding='utf-8'))
        tested = set()
        for review in reviews:
            if not review['version'].startswith('club-identities-20261205-'):
                continue
            cohort = review['cohort']
            sk = contract.COMPETITION_TO_ODDS_SPORT_KEY[cohort]
            self.assertEqual((review['provider'], review['sport_key']), ('the-odds-api', sk))
            self.assertTrue(review['phase'])
            for field in ('raw_odds_sha256', 'identity_sha256'):
                self.assertRegex(review['evidence'][field], r'^[0-9a-f]{64}$')
            reviewed = contract.aware(review['reviewed_at'])
            for team in review['teams']:
                pair = (cohort, team['espn_name'], team['provider_name'])
                tested.add(pair)
                for delta in (-1, 0, 1):
                    cutoff = reviewed + timedelta(microseconds=delta)
                    case_only = team['espn_name'].casefold() == team['provider_name'].casefold()
                    with self.subTest(pair=pair, microseconds=delta):
                        game = at_cutoff(cohort, team, cutoff,
                                         source_url=f'https://api.the-odds-api.com/v4/sports/{sk}/odds')
                        binding = contract.check_quote_row_event_binding(game, game['total_quote'])
                        pred = run(game)
                        if delta >= 0 or case_only:
                            self.assertEqual(binding['status'], 'CONFIRMED', binding['reasons'])
                            self.assertEqual((pred['status'], pred['formal_kpi_eligible']), ('AVAILABLE', True))
                        else:
                            self.assertIn('RAW_EVENT_TEAM_MISMATCH', binding['reasons'])
                            self.assertEqual((pred['status'], pred['formal_kpi_eligible']), ('ABSTAIN', False))
                        collected = team_identity({'id': team['espn_id'], 'displayName': team['espn_name']},
                                                  team['provider_name'], cutoff.isoformat(), cohort)
                        self.assertEqual(collected, team if delta >= 0 else None)
        required = {
            ('eng.1', 'AFC Bournemouth', 'Bournemouth'), ('esp.1', 'Athletic Club', 'Athletic Bilbao'),
            ('fra.1', 'Paris Saint-Germain', 'Paris Saint Germain'),
            ('ger.1', 'SC Paderborn 07', 'SC Paderborn'), ('ger.1', 'FC Cologne', '1. FC Köln'),
            ('ger.1', 'Borussia Mönchengladbach', 'Borussia Monchengladbach'),
            ('ita.1', 'Internazionale', 'Inter Milan'), ('ned.1', 'Telstar', 'SC Telstar'),
            ('ned.1', 'FC Groningen', 'Groningen'), ('usa.1', 'LAFC', 'Los Angeles FC'),
            ('usa.1', 'Houston Dynamo FC', 'Houston Dynamo'), ('usa.1', 'St. Louis CITY SC', 'St. Louis City SC'),
            ('aus.1', 'Western Sydney Wanderers FC', 'Western Sydney Wanderers'),
            ('aus.1', 'Perth Glory FC', 'Perth Glory'),
            ('jpn.1', 'Kyoto Sanga', 'Kyoto Purple Sanga'), ('nor.1', 'Bodo/Glimt', 'Bodø/Glimt'),
            ('ger.dfb_pokal', 'FC Cologne', '1. FC Köln'),
            ('ita.coppa_italia', 'Internazionale', 'Inter Milan'),
        }
        self.assertFalse(required - tested, required - tested)

    def test_no_implicit_spelling_swapped_sides_wrong_id_provider_or_competition(self):
        for home, away, raw_sport, home_id, reason in (
            ('Paris Saint  Germain', 'Toulouse', None, '160', 'RAW_EVENT_TEAM_MISMATCH'),
            ('Toulouse', 'Paris Saint Germain', None, '160', 'RAW_EVENT_TEAMS_SWAPPED'),
            ('Paris Saint Germain', 'Toulouse', None, '999999', 'RAW_EVENT_TEAM_MISMATCH'),
            ('Paris Saint Germain', 'Toulouse', 'soccer_epl', '160', 'RAW_EVENT_COMPETITION_MISMATCH'),
        ):
            with self.subTest(home=home, away=away, raw_sport=raw_sport, home_id=home_id):
                test_team = {'espn_name': 'Paris Saint-Germain', 'provider_name': home, 'espn_id': home_id}
                stamp = contract.aware('2026-12-08T10:00:00+08:00')
                game = at_cutoff('fra.1', test_team, stamp, raw_away=away, raw_sport_key=raw_sport)
                game['away'] = 'Toulouse'
                pred = run(game)
                self.assertEqual((pred['status'], pred['formal_kpi_eligible']), ('ABSTAIN', False))
                self.assertIn(reason, pred['reasons'])
        for competition, provider in (('eng.1', 'the-odds-api'), ('fra.1', 'infersports')):
            self.assertFalse(contract.team_identity_matches(
                {'id': '160', 'name': 'Paris Saint-Germain'}, 'Paris Saint Germain',
                competition=competition, provider=provider, cutoff=stamp,
            ))

    def test_official_sport_keys_are_event_markets_and_provider_specific(self):
        expected = {'fin.1': 'soccer_finland_veikkausliiga', 'fifa.world': 'soccer_fifa_world_cup',
                    'conmebol.libertadores': 'soccer_conmebol_copa_libertadores',
                    'ksa.1': 'soccer_saudi_arabia_pro_league'}
        for code, key in expected.items():
            self.assertEqual(contract.COMPETITION_TO_ODDS_SPORT_KEY[code], key)
            self.assertEqual(contract.ODDS_SPORT_KEY_TO_COMPETITION[key], code)
            game = fixture(code, 'Hosts', 'Visitors', raw_sport_key=key)
            self.assertEqual(contract.check_quote_row_event_binding(game, game['total_quote'])['status'], 'CONFIRMED')
            wrong = fixture(code, 'Hosts', 'Visitors', raw_sport_key='soccer_fifa_world_cup_winner')
            self.assertIn('RAW_EVENT_COMPETITION_MISMATCH', run(wrong)['reasons'])
        for code in ('afc.champions', 'afc.cup', 'ned.cup', 'kor.2'):
            self.assertNotIn(code, contract.COMPETITION_TO_ODDS_SPORT_KEY)


class MarketAliasExportTests(unittest.TestCase):
    def infer_case(self, raw_dir, nested=None):
        event_id = 'evt_AUDIT001'
        event_url = 'https://api.infersports.dev/v1/events'
        odds_url = f'{event_url}/{event_id}/odds'
        game = fixture('kor.2', 'Fixture Home', 'Fixture Away', source_url=odds_url)
        quote = game['total_quote']
        odds = json.loads(game['quote_source_evidence'][quote['source_sha256']]['payload'])
        odds['event_id'] = event_id
        if nested is not None:
            odds['event'] = nested
        proof = self.raw_file(raw_dir, 'odds.json', odds, odds_url, game['cutoff_at'])
        game['quote_source_evidence'] = {proof['sha256']: proof}
        game['market_snapshots'] = game['market_snapshots'][:1]
        for item in (quote, *game['market_snapshots']):
            item.update(provider_match_id=event_id, source_sha256=proof['sha256'])
        return game

    @staticmethod
    def raw_file(raw_dir, filename, payload, url, cutoff):
        raw = json.dumps(payload, separators=(',', ':')).encode('utf-8')
        (raw_dir / filename).write_bytes(raw)
        return {'file': filename, 'url': url, 'sha256': hashlib.sha256(raw).hexdigest(), 'captured_at': cutoff}

    def auxiliary(self, raw_dir, game, filename, home='Market Home', kickoff=None):
        event = {'id': 'evt_AUDIT001', 'sport': 'football',
                 'home_team': {'name': home}, 'away_team': {'name': 'Market Away'},
                 'league': {'id': 'lg_AUDIT', 'name': 'Korea K2'},
                 'scheduled_at': kickoff or game['kickoff_at']}
        return self.raw_file(raw_dir, filename, {'data': [event]}, 'https://api.infersports.dev/v1/events',
                             game['cutoff_at'])

    def export_frozen(self, root, raw_dir, game):
        freeze(root, game, {'status': 'ABSTAIN', 'reasons': ['RAW_EVENT_TEAM_MISMATCH']})
        def fingerprints():
            return {p: hashlib.sha256(p.read_bytes()).digest() for folder in (root, raw_dir)
                    for p in folder.rglob('*') if p.is_file()}
        before = fingerprints()
        cli = [sys.executable, '-B', str(ROOT / 'scripts/export_market_alias_candidates.py'),
               '--freeze-root', str(root), '--evidence-root', str(raw_dir)]
        report = json.loads(subprocess.run(cli, cwd=raw_dir, capture_output=True, check=True).stdout)
        self.assertEqual(before, fingerprints())
        self.assertEqual((report['freezes_scanned'], report['flagged_freezes']), (1, 1))
        row, = report['candidates']
        return row

    def test_duplicate_quotes_preserve_row_local_conflict_in_both_orders(self):
        with tempfile.TemporaryDirectory() as directory:
            raw = Path(directory) / 'raw'
            raw.mkdir()
            game = self.infer_case(raw)
            game['provider_event_evidence'] = self.auxiliary(raw, game, 'global.json')
            conflicting = self.auxiliary(raw, game, 'row.json', home='Conflicting Home')
            exports = []
            for index in (0, 1):
                with self.subTest(conflict_at=index):
                    copy = deepcopy(game)
                    items = [copy['total_quote'], *copy['market_snapshots']]
                    items[index]['provider_event_evidence'] = conflicting
                    bindings = [contract.check_quote_row_event_binding(copy, item, evidence_root=raw)
                                for item in items]
                    self.assertIn('DUPLICATE_CONFLICTING_RAW_EVENT_ID', bindings[index]['reasons'])
                    self.assertIn('RAW_EVENT_TEAM_MISMATCH', bindings[1 - index]['reasons'])
                    row = self.export_frozen(Path(directory) / str(index), raw, copy)
                    self.assertEqual((row['source_sha256'], row['provider_event_id']),
                                     (game['total_quote']['source_sha256'], 'evt_AUDIT001'))
                    self.assertEqual((row['evidence_status'], row['provider_home'], row['provider_away']),
                                     ('unavailable', None, None))
                    self.assertEqual(row['raw_reasons'], ['DUPLICATE_CONFLICTING_RAW_EVENT_ID',
                                                        'RAW_EVENT_TEAM_MISMATCH', 'UNMAPPED_RAW_COMPETITION'])
                    exports.append({k: v for k, v in row.items() if k != 'freeze_id'})
            self.assertEqual(exports[0], exports[1])

    def test_duplicate_quotes_compare_separate_valid_identity_captures(self):
        with tempfile.TemporaryDirectory() as directory:
            raw = Path(directory) / 'raw'
            raw.mkdir()
            game = self.infer_case(raw)
            first = self.auxiliary(raw, game, 'first.json')
            kickoff = contract.aware(game['kickoff_at'])
            # Metadata and timezone spelling can differ while the underlying identity is the same.
            equivalent = self.auxiliary(raw, game, 'equivalent.json',
                                        kickoff=kickoff.isoformat().replace('+00:00', 'Z'))
            another_home = self.auxiliary(raw, game, 'different-home.json', home='Other Home')
            another_kickoff = self.auxiliary(raw, game, 'different-time.json',
                                             kickoff=(kickoff + timedelta(minutes=4)).isoformat())
            late = dict(another_home, captured_at=game['kickoff_at'])
            for label, second, is_conflict in (('same', equivalent, False), ('late', late, False),
                                               ('teams', another_home, True), ('kickoff', another_kickoff, True)):
                for index in (0, 1):
                    with self.subTest(label=label, first_at=index):
                        copy = deepcopy(game)
                        items = [copy['total_quote'], *copy['market_snapshots']]
                        items[index]['provider_event_evidence'] = first
                        items[1 - index]['provider_event_evidence'] = second
                        copy['market_snapshots'].append(deepcopy(items[index]))
                        row = self.export_frozen(Path(directory) / (label + str(index)), raw, copy)
                        verdict = row['evidence_status'], row['provider_home'], row['provider_away']
                        if is_conflict:
                            self.assertEqual(verdict, ('unavailable', None, None))
                            self.assertIn('DUPLICATE_CONFLICTING_RAW_EVENT_ID', row['raw_reasons'])
                        else:
                            self.assertEqual(verdict, ('verified', 'Market Home', 'Market Away'))
                            self.assertNotIn('DUPLICATE_CONFLICTING_RAW_EVENT_ID', row['raw_reasons'])

    def test_conflicting_espn_home_ids_are_isolated_to_their_own_quote_group(self):
        with tempfile.TemporaryDirectory() as directory:
            raw = Path(directory)
            game = fixture('fra.1', 'Fixture Home', 'Fixture Away', raw_home='Market Home')
            quote = game['total_quote']
            first, second = game['market_snapshots']
            sha = quote['source_sha256']
            payload = json.loads(game['quote_source_evidence'][sha]['payload'])
            payload[0]['bookmakers'] = []
            other = self.raw_file(raw, 'other-odds.json', payload, quote['source_url'], game['cutoff_at'])
            game['quote_source_evidence'][other['sha256']] = other
            second['source_sha256'] = other['sha256']
            for item, home_id in ((quote, '10'), (first, '11'), (second, '10')):
                competitors = [{'homeAway': 'home', 'team': {'id': home_id, 'displayName': 'Fixture Home'}},
                               {'homeAway': 'away', 'team': {'id': '20', 'displayName': 'Fixture Away'}}]
                board = {'events': [{'id': game['match_id'].split(':')[1], 'date': game['kickoff_at'],
                                     'competitions': [{'competitors': competitors}]}]}
                url = 'https://site.api.espn.com/apis/site/v2/sports/soccer/fra.1/scoreboard'
                item['identity_evidence'] = self.raw_file(raw, home_id + '.json', board, url, game['cutoff_at'])
            root = raw / 'issued'
            freeze(root, game, {'status': 'ABSTAIN', 'reasons': ['RAW_EVENT_TEAM_MISMATCH']})
            report = export_candidates(root, raw)
            by_sha = {row['source_sha256']: row for row in report['candidates']}
            self.assertEqual(set(by_sha), {sha, other['sha256']})
            self.assertEqual((by_sha[sha]['evidence_status'], by_sha[sha]['provider_home']), ('unavailable', None))
            self.assertIn('FIXTURE_IDENTITY_BOARD_CONFLICT', by_sha[sha]['raw_reasons'])
            self.assertEqual((by_sha[other['sha256']]['evidence_status'], by_sha[other['sha256']]['provider_home']),
                             ('verified', 'Market Home'))

    def test_infer_nested_identity_must_agree_with_enclosing_event_id(self):
        for ids, conflict in (({'event_id': 'evt_WRONG002'}, True),
                              ({'id': 'evt_AUDIT001', 'event_id': 'evt_WRONG002'}, True),
                              ({'id': 'evt_WRONG002', 'event_id': 'evt_AUDIT001'}, True),
                              ({'id': 'evt_AUDIT001', 'event_id': 'evt_AUDIT001'}, False),
                              ({'event_id': 'evt_AUDIT001'}, False), ({}, False)):
            with self.subTest(ids=ids), tempfile.TemporaryDirectory() as directory:
                raw = Path(directory) / 'raw'
                raw.mkdir()
                nested = dict(ids, home_team={'name': 'Market Home'}, away_team={'name': 'Market Away'})
                game = self.infer_case(raw, nested)
                row = self.export_frozen(Path(directory) / 'issued', raw, game)
                if conflict:
                    self.assertEqual((row['evidence_status'], row['provider_home'], row['provider_away']),
                                     ('unavailable', None, None))
                    self.assertIn('RAW_EVENT_ID_MISMATCH', row['raw_reasons'])
                else:
                    self.assertEqual((row['evidence_status'], row['provider_home'], row['provider_away']),
                                     ('verified', 'Market Home', 'Market Away'))

    def test_explicit_foreign_nested_id_vetoes_names_from_valid_auxiliary_proof(self):
        with tempfile.TemporaryDirectory() as directory:
            raw = Path(directory) / 'raw'
            raw.mkdir()
            game = self.infer_case(raw, {'event_id': 'evt_WRONG002'})
            game['provider_event_evidence'] = self.auxiliary(raw, game, 'event.json')
            row = self.export_frozen(Path(directory) / 'issued', raw, game)
            self.assertIn('RAW_EVENT_ID_MISMATCH', row['raw_reasons'])
            self.assertEqual((row['evidence_status'], row['provider_home'], row['provider_away']),
                             ('unavailable', None, None))

    def test_cli_exports_only_flagged_abstentions_deduplicates_and_never_writes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            bad = fixture('fra.1', 'New Home', 'Away', raw_home='Home FC')
            first = freeze(root, bad)
            freeze(root, fixture('fra.1', 'Home', 'Away'))
            freeze(root, bad, {'status': 'ABSTAIN', 'reasons': ['NO_REAL_TOTAL_QUOTE']})
            files = {p: p.read_bytes() for p in root.rglob('*') if p.is_file()}
            cli = [sys.executable, '-B', str(ROOT / 'scripts/export_market_alias_candidates.py'), '--freeze-root', directory]
            result = subprocess.run(cli, cwd=root, check=True, capture_output=True)
            report = json.loads(result.stdout)
            self.assertEqual((report['freezes_scanned'], report['flagged_freezes'], len(report['candidates'])), (3, 1, 1))
            row = report['candidates'][0]
            self.assertEqual((row['freeze_id'], row['competition'], row['espn_home'], row['espn_away'],
                              row['provider_home'], row['provider_away'], row['source_sha256'], row['sport_key']),
                             (first['freeze_id'], 'fra.1', 'New Home', 'Away', 'Home FC', 'Away',
                              bad['total_quote']['source_sha256'], 'soccer_france_ligue_one'))
            self.assertEqual(row['frozen_reasons'], ['RAW_EVENT_TEAM_MISMATCH'])
            self.assertEqual(row['evidence_status'], 'verified')
            self.assertEqual(files, {p: p.read_bytes() for p in root.rglob('*') if p.is_file()})
            path = Path(first['path'])
            path.write_bytes(path.read_bytes().replace(b'New Home', b'Bad Home'))
            with self.assertRaises(ValueError):
                export_candidates(root)

    def test_infer_auxiliary_evidence_keeps_real_league_and_identity_namespace(self):
        with tempfile.TemporaryDirectory() as directory:
            game = fixture('kor.2', 'Daegu FC', 'Hwaseong', raw_home='Daegu',
                           source_url='https://api.infersports.dev/v1/events/test/odds')
            game['match_id'] = 'apifb:99000888'
            evidence = game['quote_source_evidence']
            sha = next(k for k, v in evidence.items() if v.get('url'))
            proof = evidence.pop(sha)
            event = json.loads(proof['payload'])
            event['data'][0]['league'] = {'id': 'lg_sample', 'name': 'Korea K2'}
            proof['payload'] = json.dumps(event)
            proof['sha256'] = hashlib.sha256(proof['payload'].encode()).hexdigest()
            evidence[proof['sha256']] = proof
            freeze(directory, game, {'status': 'ABSTAIN', 'formal_kpi_ineligible_reasons': ['UNMAPPED_RAW_COMPETITION']})
            row, = export_candidates(directory)['candidates']
            self.assertEqual((row['fixture_home'], row['espn_home'], row['fixture_away'], row['espn_away']),
                             ('Daegu FC', None, 'Hwaseong', None))
            self.assertEqual((row['provider'], row['provider_home'], row['provider_away'], row['sport_key'],
                              row['provider_league_id'], row['provider_league_name']),
                             ('infersports', 'Daegu', 'Hwaseong', None, 'lg_sample', 'Korea K2'))
            self.assertIn('UNMAPPED_RAW_COMPETITION', row['raw_reasons'])

    def test_relative_raw_files_require_valid_bytes_and_a_unique_event(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / 'freezes'
            evidence_root = Path(directory) / 'raw'
            evidence_root.mkdir()
            game = fixture('fra.1', 'New Home', 'Away', raw_home='Home FC')
            stated = {'status': 'ABSTAIN', 'reasons': ['RAW_EVENT_TEAM_MISMATCH']}
            sha = game['total_quote']['source_sha256']
            proof = game['quote_source_evidence'][sha]
            path = evidence_root / 'book.json'
            path.write_text(proof.pop('payload'), encoding='utf-8')
            proof['file'] = 'book.json'
            freeze(root, game, stated)
            self.assertEqual(export_candidates(root, evidence_root)['candidates'][0]['provider_home'], 'Home FC')
            content = json.loads(path.read_bytes())
            path.write_text('[]', encoding='utf-8')
            row, = export_candidates(root, evidence_root)['candidates']
            self.assertEqual((row['evidence_status'], row['provider_home']), ('unavailable', None))
            duplicate = json.dumps(content * 2)
            duplicate_sha = hashlib.sha256(duplicate.encode()).hexdigest()
            for quote in [game['total_quote'], *game['market_snapshots']]:
                quote['source_sha256'] = duplicate_sha
            game['quote_source_evidence'] = {duplicate_sha: {'payload': duplicate}}
            freeze(root, game, stated)
            row = export_candidates(root, evidence_root)['candidates'][-1]
            self.assertIn('DUPLICATE_CONFLICTING_RAW_EVENT_ID', row['raw_reasons'])
            self.assertIsNone(row['provider_home'])


class ClubCrossCompetitionAliasTests(unittest.TestCase):
    def test_ucl_20261208_aliases_are_verified_and_forward_only(self):
        reviews = json.loads((ROOT / 'configs/market-team-alias-reviews.json').read_text(encoding='utf-8'))
        ucl = [r for r in reviews if r['version'].startswith('club-identities-20261208-uefa.champions-')]
        self.assertEqual(len(ucl), 4)
        expected_pairs = {
            ('142', 'Feyenoord Rotterdam', 'Feyenoord'),
            ('2250', 'Sporting CP', 'Sporting Lisbon'),
            ('160', 'Paris Saint-Germain', 'Paris Saint Germain'),
            ('494', 'Slavia Prague', 'Slavia Praha'),
        }
        seen_pairs = set()
        for rev in ucl:
            self.assertEqual((rev['provider'], rev['cohort'], rev['sport_key']),
                             ('the-odds-api', 'uefa.champions', 'soccer_uefa_champs_league'))
            reviewed = contract.aware(rev['reviewed_at'])
            for team in rev['teams']:
                seen_pairs.add((team['espn_id'], team['espn_name'], team['provider_name']))
                # Strictly before reviewed_at: rejected in both quote_contract and market_snapshot
                before = reviewed - timedelta(microseconds=1)
                game_before = at_cutoff('uefa.champions', team, before,
                                        source_url='https://api.the-odds-api.com/v4/sports/soccer_uefa_champs_league/odds')
                pred_before = run(game_before)
                self.assertEqual((pred_before['status'], pred_before['formal_kpi_eligible']), ('ABSTAIN', False))
                self.assertIn('RAW_EVENT_TEAM_MISMATCH', pred_before['reasons'])
                self.assertIsNone(team_identity({'id': team['espn_id'], 'displayName': team['espn_name']},
                                                team['provider_name'], before.isoformat(), 'uefa.champions'))
                # At or after reviewed_at: confirmed and formal KPI eligible
                game_at = at_cutoff('uefa.champions', team, reviewed,
                                    source_url='https://api.the-odds-api.com/v4/sports/soccer_uefa_champs_league/odds')
                binding = contract.check_quote_row_event_binding(game_at, game_at['total_quote'])
                pred_at = run(game_at)
                self.assertEqual(binding['status'], 'CONFIRMED', binding['reasons'])
                self.assertEqual((pred_at['status'], pred_at['formal_kpi_eligible']), ('AVAILABLE', True))
                self.assertEqual(team_identity({'id': team['espn_id'], 'displayName': team['espn_name']},
                                               team['provider_name'], reviewed.isoformat(), 'uefa.champions'), team)
        self.assertEqual(seen_pairs, expected_pairs)

    def test_uel_uecl_20261210_aliases_are_verified_and_forward_only(self):
        reviews = json.loads((ROOT / 'configs/market-team-alias-reviews.json').read_text(encoding='utf-8'))
        euro = [r for r in reviews if r['version'].startswith('club-identities-20261210-uefa.europa')]
        self.assertEqual(len(euro), 27)
        expected_sport_keys = {
            'uefa.europa': 'soccer_uefa_europa_league',
            'uefa.europa.conf': 'soccer_uefa_europa_conference_league',
        }
        seen_by_cohort = {'uefa.europa': set(), 'uefa.europa.conf': set()}
        for rev in euro:
            cohort = rev['cohort']
            sk = expected_sport_keys[cohort]
            self.assertEqual((rev['provider'], rev['sport_key'], rev['phase']), ('the-odds-api', sk, 'league_phase'))
            self.assertEqual(rev['evidence']['data_commit'], '2c8c8f63681bd6ed4c76731a550d4daa8d00ca73')
            for field in ('raw_odds_sha256', 'identity_sha256'):
                self.assertRegex(rev['evidence'][field], r'^[0-9a-f]{64}$')
            reviewed = contract.aware(rev['reviewed_at'])
            before = reviewed - timedelta(microseconds=1)
            for team in rev['teams']:
                seen_by_cohort[cohort].add((team['espn_id'], team['espn_name'], team['provider_name']))
                self.assertNotIn(team['espn_id'], {'349', '152', '139'})
                self.assertIsNone(team_identity({'id': team['espn_id'], 'displayName': team['espn_name']},
                                                team['provider_name'], before.isoformat(), cohort))
                self.assertFalse(contract.team_identity_matches(
                    {'id': team['espn_id'], 'name': team['espn_name']}, team['provider_name'],
                    competition=cohort, provider='the-odds-api', cutoff=before,
                ))
                self.assertEqual(team_identity({'id': team['espn_id'], 'displayName': team['espn_name']},
                                               team['provider_name'], reviewed.isoformat(), cohort), team)
                self.assertTrue(contract.team_identity_matches(
                    {'id': team['espn_id'], 'name': team['espn_name']}, team['provider_name'],
                    competition=cohort, provider='the-odds-api', cutoff=reviewed,
                ))
        self.assertEqual(len(seen_by_cohort['uefa.europa']), 12)
        self.assertEqual(len(seen_by_cohort['uefa.europa.conf']), 18)

    def test_cross_competition_club_reuse_respects_effective_gate_and_preserves_source_audit(self):
        effective = contract.aware(contract.CLUB_CROSS_COMPETITION_ALIAS_EFFECTIVE_AT)
        before = effective - timedelta(microseconds=1)
        # Domestic clubs registered in fra.1 / ned.1 / eng.1 reused in uefa.europa / uefa.champions
        cases = [
            ('160', 'Paris Saint-Germain', 'Paris Saint Germain', 'fra.1', 'uefa.europa', 'soccer_uefa_europa_league'),
            ('142', 'Feyenoord Rotterdam', 'Feyenoord', 'ned.1', 'uefa.europa', 'soccer_uefa_europa_league'),
            ('349', 'AFC Bournemouth', 'Bournemouth', 'eng.1', 'uefa.champions', 'soccer_uefa_champs_league'),
            ('349', 'AFC Bournemouth', 'Bournemouth', 'eng.1', 'uefa.europa', 'soccer_uefa_europa_league'),
        ]
        for espn_id, espn_name, prov_name, src_cohort, target_comp, sport_key in cases:
            team = {'espn_id': espn_id, 'espn_name': espn_name, 'provider_name': prov_name}
            with self.subTest(espn_id=espn_id, target=target_comp):
                # 1. Strictly before EFFECTIVE_AT: zero historical regression (rejected in both!)
                game_before = at_cutoff(target_comp, team, before,
                                        source_url=f'https://api.the-odds-api.com/v4/sports/{sport_key}/odds')
                pred_before = run(game_before)
                self.assertEqual((pred_before['status'], pred_before['formal_kpi_eligible']), ('ABSTAIN', False))
                self.assertIn('RAW_EVENT_TEAM_MISMATCH', pred_before['reasons'])
                self.assertFalse(contract.team_identity_matches(
                    {'id': espn_id, 'name': espn_name}, prov_name,
                    competition=target_comp, provider='the-odds-api', cutoff=before,
                ))
                self.assertIsNone(team_identity(
                    {'id': espn_id, 'displayName': espn_name}, prov_name, before.isoformat(), target_comp,
                ))

                # 2. At or after EFFECTIVE_AT: confirmed in both quote_contract & market_snapshot,
                #    preserving the true original rule's version, cohort, and reviewed_at.
                game_after = at_cutoff(target_comp, team, effective,
                                       source_url=f'https://api.the-odds-api.com/v4/sports/{sport_key}/odds')
                binding = contract.check_quote_row_event_binding(game_after, game_after['total_quote'])
                qa = contract.quote_audit(game_after)
                pred_after = run(game_after)
                self.assertEqual(binding['status'], 'CONFIRMED', binding['reasons'])
                self.assertEqual((pred_after['status'], pred_after['formal_kpi_eligible']), ('AVAILABLE', True))
                self.assertTrue(qa['eligible'])
                audit_entries = binding['matched_alias_reviews']
                self.assertEqual(len(audit_entries), 1)
                self.assertEqual(audit_entries[0]['cohort'], src_cohort)
                self.assertNotEqual(audit_entries[0]['cohort'], target_comp)
                self.assertTrue(audit_entries[0]['cross_competition_reused'])
                self.assertTrue(audit_entries[0]['version'].startswith('club-identities-'))
                self.assertEqual(qa['alias_reviews'], audit_entries)
                collected = team_identity(
                    {'id': espn_id, 'displayName': espn_name}, prov_name, effective.isoformat(), target_comp,
                )
                self.assertEqual(collected, team)

    def test_cross_competition_rejects_missing_id_wrong_id_national_teams_provider_and_conflicts(self):
        effective = contract.aware(contract.CLUB_CROSS_COMPETITION_ALIAS_EFFECTIVE_AT)
        after = effective + timedelta(minutes=5)

        # Missing espn_id: strictly rejected cross-competition
        self.assertFalse(contract.team_identity_matches(
            {'id': None, 'name': 'AFC Bournemouth'}, 'Bournemouth',
            competition='uefa.champions', provider='the-odds-api', cutoff=after,
        ))
        self.assertIsNone(team_identity(
            {'id': '', 'displayName': 'AFC Bournemouth'}, 'Bournemouth', after.isoformat(), 'uefa.champions',
        ))

        # Wrong espn_id or wrong espn_name: strictly rejected in both
        for bad_id, bad_name in (('999999', 'AFC Bournemouth'), ('349', 'Wrong Club Name')):
            self.assertFalse(contract.team_identity_matches(
                {'id': bad_id, 'name': bad_name}, 'Bournemouth',
                competition='uefa.champions', provider='the-odds-api', cutoff=after,
            ))
            self.assertIsNone(team_identity(
                {'id': bad_id, 'displayName': bad_name}, 'Bournemouth', after.isoformat(), 'uefa.champions',
            ))

        # National team competitions: excluded as target AND as source rule
        for nat_comp in ('uefa.nations', 'fifa.world', 'uefa.euro', 'conmebol.america', 'afc.asian', 'caf.nations'):
            self.assertFalse(contract.is_club_competition(nat_comp))
            self.assertFalse(contract.team_identity_matches(
                {'id': '349', 'name': 'AFC Bournemouth'}, 'Bournemouth',
                competition=nat_comp, provider='the-odds-api', cutoff=after,
            ))
            self.assertIsNone(team_identity(
                {'id': '349', 'displayName': 'AFC Bournemouth'}, 'Bournemouth', after.isoformat(), nat_comp,
            ))
        # National-team rule (Turkey espn:465 from uefa.nations) can never leak into a club competition
        self.assertFalse(contract.team_identity_matches(
            {'id': '465', 'name': 'Türkiye'}, 'Turkey',
            competition='uefa.champions', provider='the-odds-api', cutoff=after,
        ))
        self.assertIsNone(team_identity(
            {'id': '465', 'displayName': 'Türkiye'}, 'Turkey', after.isoformat(), 'uefa.champions',
        ))

        # Cross-provider isolation: infersports and None cannot reuse the-odds-api club aliases
        for bad_provider in ('infersports', None):
            self.assertFalse(contract.team_identity_matches(
                {'id': '349', 'name': 'AFC Bournemouth'}, 'Bournemouth',
                competition='uefa.champions', provider=bad_provider, cutoff=after,
            ))

        # Conflict 1: same espn_id mapped to two conflicting provider_names under the-odds-api -> reject (not first-wins)
        conflicting_id_rules = (
            contract._normalize_trusted_alias_rule({
                'version': 'v-conflict-1', 'provider': 'the-odds-api', 'cohort': 'fra.1',
                'reviewed_at': '2026-12-05T10:00:00+00:00',
                'espn_id': '160', 'espn_name': 'Paris Saint-Germain', 'provider_name': 'Paris Saint Germain',
            }),
            contract._normalize_trusted_alias_rule({
                'version': 'v-conflict-2', 'provider': 'the-odds-api', 'cohort': 'fra.coupe_de_france',
                'reviewed_at': '2026-12-06T10:00:00+00:00',
                'espn_id': '160', 'espn_name': 'Paris Saint-Germain', 'provider_name': 'PSG',
            }),
        )
        self.assertIsNone(contract.resolve_reviewed_team_alias(
            {'id': '160', 'name': 'Paris Saint-Germain'}, 'Paris Saint Germain',
            competition='uefa.europa', provider='the-odds-api', cutoff=after, rules=conflicting_id_rules,
        ))
        # Conflict 2: two distinct espn_ids mapped to the same provider_name -> reject ambiguous reuse
        ambiguous_name_rules = (
            contract._normalize_trusted_alias_rule({
                'version': 'v-ambig-1', 'provider': 'the-odds-api', 'cohort': 'por.1',
                'reviewed_at': '2026-12-05T10:00:00+00:00',
                'espn_id': '2250', 'espn_name': 'Sporting CP', 'provider_name': 'Sporting',
            }),
            contract._normalize_trusted_alias_rule({
                'version': 'v-ambig-2', 'provider': 'the-odds-api', 'cohort': 'esp.2',
                'reviewed_at': '2026-12-05T10:00:00+00:00',
                'espn_id': '3788', 'espn_name': 'Sporting Gijon', 'provider_name': 'Sporting',
            }),
        )
        self.assertIsNone(contract.resolve_reviewed_team_alias(
            {'id': '2250', 'name': 'Sporting CP'}, 'Sporting',
            competition='uefa.europa', provider='the-odds-api', cutoff=after, rules=ambiguous_name_rules,
        ))
        # Conflict 3: same-match collision on two cross-competition rules pointing to the same raw name
        r1 = {'espn_id': '101', 'provider_name': 'Shared Name', 'cross_competition_reused': True}
        r2 = {'espn_id': '202', 'provider_name': 'Shared Name', 'cross_competition_reused': True}
        self.assertTrue(contract.cross_competition_alias_sides_conflict(r1, r2, 'Shared Name', 'Shared Name'))

    def test_snapshot_and_quote_contract_parity_across_all_cross_competition_boundaries(self):
        effective = contract.aware(contract.CLUB_CROSS_COMPETITION_ALIAS_EFFECTIVE_AT)
        before = effective - timedelta(seconds=1)
        after = effective + timedelta(seconds=1)
        matrix = [
            ('uefa.europa', {'id': '160', 'name': 'Paris Saint-Germain'}, 'Paris Saint Germain', after, True),
            ('uefa.europa', {'id': '160', 'name': 'Paris Saint-Germain'}, 'Paris Saint Germain', before, False),
            ('uefa.champions', {'id': '349', 'name': 'AFC Bournemouth'}, 'Bournemouth', after, True),
            ('uefa.champions', {'id': '349', 'name': 'AFC Bournemouth'}, 'Bournemouth', before, False),
            ('uefa.champions', {'id': None, 'name': 'AFC Bournemouth'}, 'Bournemouth', after, False),
            ('uefa.champions', {'id': '999', 'name': 'AFC Bournemouth'}, 'Bournemouth', after, False),
            ('uefa.champions', {'id': '349', 'name': 'Wrong Team'}, 'Bournemouth', after, False),
            ('uefa.nations', {'id': '349', 'name': 'AFC Bournemouth'}, 'Bournemouth', after, False),
            ('fifa.world', {'id': '349', 'name': 'AFC Bournemouth'}, 'Bournemouth', after, False),
            ('uefa.champions', {'id': '465', 'name': 'Türkiye'}, 'Turkey', after, False),
            ('uefa.champions', {'id': '349', 'name': 'AFC Bournemouth'}, 'Bournemouth FC', after, False),
        ]
        for comp, target, raw_name, cutoff, expected in matrix:
            with self.subTest(comp=comp, target=target, raw_name=raw_name, cutoff=cutoff.isoformat()):
                qc_ok = contract.team_identity_matches(
                    target, raw_name, competition=comp, provider='the-odds-api', cutoff=cutoff,
                )
                ms_ok = team_identity(
                    {'id': target['id'] or '', 'displayName': target['name']},
                    raw_name, cutoff.isoformat(), comp,
                ) is not None
                self.assertEqual(qc_ok, expected)
                self.assertEqual(ms_ok, expected)
                self.assertEqual(qc_ok, ms_ok)
