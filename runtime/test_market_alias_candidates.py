"""Forward-only reviewed identities, scoped sport keys and read-only freeze export."""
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
