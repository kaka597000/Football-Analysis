from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from scripts import kpi_market_history_inputs as history


class ClosingHistoryInputsTests(unittest.TestCase):
    def test_separate_markets_and_same_book_baseline(self):
        raw = {
            'B365CH': '2.4', 'B365CD': '3.3', 'B365CA': '3.1',
            'B365C>2.5': '1.91', 'B365C<2.5': '', 'B365<2.5': '1.92',
            'PSCH': '2.42', 'PSCD': '3.32', 'PSCA': '3.12', 'PC>2.5': '1.95', 'PC<2.5': '1.97',
            'BFEC>2.5': '1.99', 'BFEC<2.5': '1.98', 'BFECH': 'nan', 'BFECD': '3.4', 'BFECA': '3.11',
            'AvgCH': '2.4', 'AvgCD': '3.3', 'AvgCA': '3.1', 'AvgC>2.5': '1.91', 'AvgC<2.5': '1.92',
            'MaxCH': '2.5', 'MaxCD': '3.4', 'MaxCA': '3.3', 'MaxC>2.5': '1.99', 'MaxC<2.5': '1.98',
        }
        wdl, total = history.closing_books(raw)
        self.assertEqual(set(wdl), {'Bet365', 'Pinnacle'})
        self.assertEqual(set(total), {'Pinnacle', 'Betfair Exchange'})
        baseline = history.paired_baseline(wdl, total)
        self.assertEqual(baseline, {'bookmaker': 'Pinnacle', 'h2h': wdl['Pinnacle'],
                                    'total': {'line': 2.5, **total['Pinnacle']}})
        self.assertIsNone(history.paired_baseline({'Bet365': wdl['Bet365']}, total))

    def test_sportsbook_exchange_and_archived_brand_codes(self):
        raw = {
            'BFCH': '2.41', 'BFCD': '3.31', 'BFCA': '3.11',
            'BFECH': '2.42', 'BFECD': '3.32', 'BFECA': '3.12',
            'VCCH': '2.43', 'VCCD': '3.33', 'VCCA': '3.13',
            'SKBCH': '2.44', 'SKBCD': '3.34', 'SKBCA': '3.14',
        }
        wdl, total = history.closing_books(raw)
        self.assertEqual({book: prices['home'] for book, prices in wdl.items()}, {
            'Betfair Sportsbook': 2.41, 'Betfair Exchange': 2.42, 'BetVictor': 2.43, 'SKB': 2.44,
        })
        self.assertEqual(total, {})

    def test_historical_source_checks_and_unavailable_clocks(self):
        raw = {'Div': 'E0', 'Date': '15/08/2024', 'HomeTeam': 'Club A', 'AwayTeam': 'Club B',
               'FTHG': '1', 'FTAG': '0', 'FTR': 'H', 'B365CH': '2', 'B365CD': '3', 'B365CA': '4',
               'B365C>2.5': '1.9', 'B365C<2.5': '2'}
        source = {'url': 'https://www.football-data.co.uk/mmz4281/2425/E0.csv', 'sha256': 'a' * 64}
        match_id = 'football-data:' + sha256(b'eng.1|2024-08-15|Club A|Club B').hexdigest()[:24]
        b0 = {'bookmaker': 'Bet365', 'h2h': dict(home=2.0, draw=3.0, away=4.0),
              'total': dict(line=2.5, over=1.9, under=2.0)}
        base = dict(
            match_id=match_id, cohort='eng.1', game_date='2024-08-15', season='2425', partition='tune_2425',
            stage='regular', home='Club A', away='Club B', home_goals=1, away_goals=0, score_basis='regulation_90',
            source_file='2425_E0.csv', source_line=2, source_url=source['url'], source_sha256=source['sha256'],
            historical_proxy=True, timestamp_certified=False, market=b0, xg=None, xg_understat=None,
        )
        archived = {**base, 'market_paths': {'Bet365': {'close': {'h2h': b0['h2h'], 'total': b0['total']}}}}
        row = history.normalise_row(base, archived, raw, source)
        self.assertEqual(row['evidence_type'], 'historical_closing_proxy')
        self.assertEqual(row['home_id'], 'football-data-team:eng.1:Club A')
        self.assertIsNone(row['quoted_at'])
        self.assertIsNone(row['first_known_at'])
        self.assertFalse(row['timestamp_certified'])
        with self.assertRaisesRegex(ValueError, 'paired baseline differs'):
            history.normalise_row(base, archived, {**raw, 'B365CH': '2.1'}, source)
        with self.assertRaisesRegex(ValueError, 'archive and round-two data differ'):
            history.normalise_row(base, {**archived, 'away': 'Club C'}, raw, source)

    def test_failed_write_preserves_completed_output(self):
        def interrupted_records():
            yield b'partial\n'
            raise RuntimeError('interrupted')

        with TemporaryDirectory() as directory:
            output = Path(directory) / 'inputs.jsonl'
            complete = b'complete\n'
            self.assertEqual(history.write_output(output, [complete]), sha256(complete).hexdigest())
            with self.assertRaisesRegex(RuntimeError, 'interrupted'):
                history.write_output(output, interrupted_records())
            self.assertEqual(output.read_bytes(), complete)
            self.assertEqual(list(output.parent.iterdir()), [output])


if __name__ == '__main__':
    unittest.main()
