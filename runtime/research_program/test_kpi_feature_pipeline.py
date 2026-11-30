import csv
from hashlib import sha256
from io import StringIO
from pathlib import Path
import unittest

from runtime.research_program.kpi_feature_pipeline import (
    CERTIFIED, HISTORICAL, TeamMemory, build_contexts, load_market_paths, load_market_paths_from_csvs,
)


def fixture(match_id, day, *, cohort='eng.1', goals=(1, 0), xg=(1.2, 0.8)):
    return {
        'match_id': match_id, 'game_date': day, 'cohort': cohort, 'score_basis': 'regulation_90',
        'home_id': 'team:a', 'away_id': 'team:b', 'home_goals': goals[0], 'away_goals': goals[1],
        'historical_proxy': True, 'xg_understat': {'provider': 'Understat', 'home': xg[0], 'away': xg[1]},
    }


class Phase1ContextTests(unittest.TestCase):
    def test_only_previous_days_feed_team_state(self):
        prior = [fixture(f'earlier-{index}', f'2024-03-0{index}') for index in range(1, 4)]
        first = fixture('target-1', '2024-03-04')
        second = fixture('target-2', '2024-03-04')
        tomorrow = fixture('next-day', '2024-03-05')
        changed_first = fixture('target-1', '2024-03-04', goals=(0, 5), xg=(0.0, 4.0))
        paths = {row['match_id']: {'match_id': row['match_id'], 'result_shots': {'home': 10, 'away': 4}}
                 for row in prior}

        original = build_contexts([second, first, tomorrow, *reversed(prior)], market_paths=paths)
        changed = build_contexts([second, changed_first, tomorrow, *prior], market_paths=paths)
        self.assertEqual([row['match_id'] for row in original[:3]], ['target-2', 'target-1', 'next-day'])
        self.assertEqual(original[:2], changed[:2])
        self.assertNotEqual(original[2]['attack_diff'], changed[2]['attack_diff'])
        self.assertNotIn('home_goals', original[0])
        self.assertTrue(original[0]['has_history'])
        self.assertAlmostEqual(original[0]['shot_efficiency_diff'], 0.1)
        self.assertEqual(original[0]['attack_volatility'], 0)
        self.assertTrue(original[0]['masks']['attack_volatility'])
        self.assertEqual(original[0]['history_counts']['home']['games'], 3)

    def test_memory_rejects_same_day_reentry_and_isolates_non_big_five(self):
        memory = TeamMemory()
        day = fixture('one', '2024-03-01', cohort='kor.1')
        tomorrow = fixture('two', '2024-03-02', cohort='kor.1')
        with self.assertRaisesRegex(ValueError, 'one whole calendar day'):
            memory.update_day([day, tomorrow])
        for index in range(1, 5):
            row = fixture(f'match-{index}', f'2024-03-0{index}', cohort='kor.1')
            self.assertFalse(memory.context(row)['has_history'])
            memory.update_day([row])
            with self.assertRaisesRegex(ValueError, 'committed day'):
                memory.context(row)

    def test_ah_orientation_settlement_movement_and_observed_zero(self):
        row = fixture('target', '2024-03-05')
        row['books_wdl'] = {'Bet365': {'home': 2.8, 'draw': 3.4, 'away': 2.8},
                            'Pinnacle': {'home': 2.8, 'draw': 3.4, 'away': 2.8}}
        zero = {'wdl': row['books_wdl']['Bet365'], 'total': {'over': 1.9, 'under': 1.9}, 'total_line': 2.5,
                'ah': {'home': 1.9, 'away': 1.9}, 'ah_line': 0.0}
        first = {'match_id': 'target', 'bookmaker': 'Bet365', 'open_proxy': zero, 'close_proxy': zero}
        context = TeamMemory().context(row, first)
        self.assertEqual(context['clock_mode'], HISTORICAL)
        self.assertTrue(context['has_ah'])
        self.assertEqual(context['ah_line'], 0.0)
        self.assertEqual(context['ah_probs'], {'home': 0.5, 'away': 0.5})
        self.assertAlmostEqual(context['market_agreement'], 1.0)
        for field in ('ah_line', 'wdl_steam', 'total_steam', 'ah_steam', 'ah_line_move', 'books_disagreement'):
            self.assertEqual(context[field], 0.0)
            self.assertTrue(context['masks'][field])

        moved = TeamMemory().context(row, {**first, 'close_proxy': {**zero, 'ah_line': 0.25}})
        self.assertEqual(moved['ah_line'], 0.25)
        self.assertEqual(moved['ah_line_move'], 0.25)
        self.assertIsNone(moved['ah_steam'])
        self.assertFalse(moved['masks']['ah_steam'])
        self.assertLess(moved['market_agreement'], 1.0)
        total_moved = TeamMemory().context(row, {**first, 'close_proxy': {**zero, 'total_line': 2.75}})
        self.assertIsNone(total_moved['total_steam'])
        self.assertFalse(total_moved['masks']['total_steam'])

    def test_certified_context_uses_beijing_day_without_historical_proxy(self):
        row = {**fixture('certified', '2024-03-05'), 'historical_proxy': False,
               'timestamp_certified': True, 'kickoff_at': '2024-03-05T20:00:00+00:00',
               'cutoff_at': '2024-03-05T19:00:00+00:00'}
        context = TeamMemory().context(row)
        self.assertEqual(context['clock_mode'], CERTIFIED)
        self.assertEqual(context['game_date'], '2024-03-06')
        self.assertFalse(context['has_history'])
        self.assertFalse(context['has_ah'])
        with self.assertRaisesRegex(ValueError, 'clock or date conflicts'):
            TeamMemory().context({**row, 'cutoff_at': row['kickoff_at']})

    def test_external_season_enforces_raw_line_and_source_identity(self):
        columns = {'Div': 'E0', 'Date': '01/03/2024', 'HomeTeam': 'Home FC', 'AwayTeam': 'Away FC',
                   'FTHG': '1', 'FTAG': '0', 'FTR': 'H', 'HS': '0', 'AS': '4',
                   'B365H': '2.1', 'B365D': '2.9', 'B365A': '4.1', 'B365>2.5': '1.8', 'B365<2.5': '2',
                   'B365CH': '2', 'B365CD': '3', 'B365CA': '4', 'B365C>2.5': '1.9', 'B365C<2.5': '1.9',
                   'AHh': '0', 'B365AHH': '2.0', 'B365AHA': '2.0',
                   'AHCh': '-0.5', 'B365CAHH': '2.0', 'B365CAHA': '2.0',
                   'PSH': '2.25', 'PSD': '3.05', 'PSA': '4.30', 'PSCH': '2.2',
                   'AvgCH': '2.3', 'AvgCD': '3.1', 'AvgCA': '4.2',
                   'MaxCH': '3.0', 'MaxCD': '3.9', 'MaxCA': '5.0'}
        stream = StringIO(newline='')
        writer = csv.DictWriter(stream, columns, lineterminator='\n')
        writer.writeheader()
        writer.writerow(columns)
        csv_data = stream.getvalue().encode()
        identity = 'eng.1|2024-03-01|Home FC|Away FC'
        match_id = 'football-data:' + sha256(identity.encode()).hexdigest()[:24]
        wdl = {'home': 2.0, 'draw': 3.0, 'away': 4.0}
        total = {'over': 1.9, 'under': 1.9}
        row = {**fixture(match_id, '2024-03-01'), 'home': 'Home FC', 'away': 'Away FC',
               'home_id': 'football-data-team:eng.1:Home FC', 'away_id': 'football-data-team:eng.1:Away FC',
               'season': '2324', 'stage': 'regular', 'source_file': '2324_E0.csv', 'source_line': 2,
               'source_sha256': sha256(csv_data).hexdigest(), 'timestamp_certified': False,
               'source_url': 'https://www.football-data.co.uk/mmz4281/2324/E0.csv',
               'bookmaker': 'Bet365', 'books_wdl': {'Bet365': wdl}, 'books_total': {'Bet365': total},
               'wdl_prices': wdl, 'total_prices': total, 'line': 2.5}
        lookup = {row['source_file']: csv_data}
        path = load_market_paths_from_csvs([row], lookup, seasons=('2324',))[match_id]
        self.assertEqual(path['result_shots']['home'], 0)
        self.assertEqual(path['close_proxy']['ah_line'], -0.5)
        references = path['market_references']
        self.assertEqual(references['market_average']['close_proxy']['wdl'], {'home': 2.3, 'draw': 3.1, 'away': 4.2})
        self.assertEqual(references['market_maximum']['close_proxy']['wdl'], {'home': 3.0, 'draw': 3.9, 'away': 5.0})
        self.assertTrue(references['market_average']['close_proxy']['masks']['wdl'])
        self.assertTrue(references['market_maximum']['close_proxy']['masks']['wdl'])
        self.assertEqual(references['raw_closing_wdl']['AvgCH'], 2.3)
        self.assertEqual(references['raw_closing_wdl']['MaxCH'], 3.0)
        self.assertEqual(references['raw_closing_wdl']['PSCH'], 2.2)
        self.assertFalse(references['raw_closing_wdl_masks']['PSCD'])
        pinnacle = references['bookmakers']['Pinnacle']
        self.assertTrue(pinnacle['open_proxy']['masks']['wdl'])
        self.assertFalse(pinnacle['close_proxy']['masks']['wdl'])
        self.assertIsNone(pinnacle['close_proxy']['wdl'])
        self.assertFalse(pinnacle['comparable']['wdl'])
        bet365 = references['bookmakers']['Bet365']
        self.assertTrue(bet365['comparable']['total'])
        self.assertEqual(bet365['open_proxy']['ah_line'], 0)
        self.assertTrue(bet365['open_proxy']['masks']['ah'])
        self.assertTrue(bet365['close_proxy']['masks']['ah'])
        self.assertFalse(bet365['comparable']['ah'])
        self.assertEqual(build_contexts([row], market_paths={match_id: path}, include_market_references=True)[0]
                         ['market_references'], references)
        self.assertNotIn('market_references', build_contexts([row], market_paths={match_id: path})[0])
        with self.assertRaisesRegex(ValueError, 'outside the permitted'):
            load_market_paths([row], Path('/nonexistent'), seasons=('2223',))
        with self.assertRaisesRegex(ValueError, 'checksum'):
            load_market_paths_from_csvs([row], {row['source_file']: b'\n' + csv_data}, seasons=('2324',))
        with self.assertRaisesRegex(ValueError, 'fixture identity'):
            load_market_paths_from_csvs([{**row, 'home_goals': 4}], lookup, seasons=('2324',))
        with self.assertRaisesRegex(ValueError, 'closing quotes differ'):
            load_market_paths_from_csvs([{**row, 'total_prices': {'over': 1.8, 'under': 1.9}}], lookup, seasons=('2324',))


if __name__ == '__main__':
    unittest.main()
