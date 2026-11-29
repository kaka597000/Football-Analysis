"""Coverage for legacy market rows and the pinned benchmark bridge."""

import csv
from hashlib import sha256
from io import StringIO
import unittest

from scripts import kpi_possession_market_panel as panel


def csv_fixture(fields):
    output = StringIO()
    writer = csv.DictWriter(output, fieldnames=fields)
    writer.writeheader()
    writer.writerow(fields)
    raw = output.getvalue().encode()
    source = {'file': 'fixture.csv', 'url': 'https://example.org/fixture.csv',
              'sha256': sha256(raw).hexdigest(), 'observed_at_utc': '2026-11-29T12:00:00+00:00'}
    return raw, source


class PossessionMarketPanelTests(unittest.TestCase):
    def test_betbrain_average_preserves_actual_line_without_named_control(self):
        source = csv_fixture({'Div': 'E0', 'Date': '08/08/15', 'HomeTeam': 'Leicester', 'AwayTeam': 'Sunderland',
                              'FTHG': 2, 'FTAG': 1, 'FTR': 'H', 'HTHG': 1, 'HTAG': 1, 'HTR': 'D',
                              'PSCH': 2.15, 'PSCD': 3.3, 'PSCA': 3.6,
                              'BbAv>2.5': 1.92, 'BbAv<2.5': 1.89, 'BbMx>2.5': 1.97, 'BbMx<2.5': 2.01})
        rows, columns = panel.panel_rows(*source, 'E0', '1516')
        row, = rows
        self.assertEqual(row['game_date'], '2015-08-08')
        self.assertEqual(row['market_reason'], 'NO_NAMED_TOTAL_AT_2_5')
        self.assertIsNone(row['line'])
        self.assertIsNone(row['bookmaker'])
        self.assertEqual(row['aggregate_line'], 2.5)
        self.assertEqual(row['aggregate_total_prices'], {'over': 1.92, 'under': 1.89})
        self.assertEqual(row['aggregate_total_source']['columns'], ['BbAv>2.5', 'BbAv<2.5'])
        self.assertIn('BbMx<2.5', columns)
        self.assertTrue(row['archive_received_after_match_day'])
        self.assertIsNone(row['quoted_at'])
        inputs = panel.input_row(row, 'supplementary')
        self.assertTrue(set(panel.RESULT_KEYS).isdisjoint(inputs))
        self.assertEqual(list(panel.native_controls([inputs])),
                         [{'match_id': row['match_id'], 'B0': None, 'sharp': None}])

    def test_open_and_closing_prices_of_a_book_cannot_be_joined(self):
        prices = {'PSCH': '2.1', 'PSCD': '3.4', 'PSCA': '3.65', 'P>2.5': '1.9', 'P<2.5': '2.0'}
        rejected = panel._market(prices)
        self.assertEqual(rejected['market_reason'], 'NO_COMPLETE_NAMED_SAME_PHASE_PAIR')
        self.assertFalse(rejected['market_available'])
        matched = panel._market({**prices, 'PSH': '2.2', 'PSD': '3.5', 'PSA': '3.7'})
        self.assertEqual(matched['quote_phase'], 'pre_closing')
        self.assertEqual(matched['line'], 2.5)
        self.assertEqual(matched['bookmaker'], 'Pinnacle')
        self.assertEqual(matched['wdl_prices']['home'], 2.2)

    def test_awarded_fixture_preserves_schedule_but_has_no_regulation_label(self):
        source = csv_fixture({'Div': 'I1', 'Date': '23/09/12', 'HomeTeam': 'Cagliari', 'AwayTeam': 'Roma',
                              'FTHG': 0, 'FTAG': 3, 'FTR': 'A', 'HTHG': '', 'HTAG': '', 'HTR': ''})
        rows, _ = panel.panel_rows(*source, 'I1', '1213')
        row, = rows
        self.assertEqual(row['regulation_status'], 'AWARDED_WITHOUT_PLAY')
        self.assertEqual(row['result_evidence_url'], panel.AWARD_EVIDENCE)
        self.assertIsNone(row['home_goals'])
        self.assertIsNone(row['away_goals'])
        self.assertIn('match_id', panel.input_row(row, 'early-fit'))

    def test_certified_clock_and_named_ids_remain_bound_through_projection(self):
        row = {
            'match_id': 'espn:100', 'home': 'espn:11', 'away': 'espn:12', 'home_name': 'Home Town',
            'away_name': 'Away Town', 'home_goals': 2, 'away_goals': 0, 'bookmaker': 'pinnacle',
            'kickoff_at': '2026-11-14T20:00:00+00:00', 'cutoff_at': '2026-11-14T19:00:00+00:00',
            'market_evidence': {'source_url': 'https://example.org/odds.json', 'source_sha256': 'a' * 64,
                                'file': 'odds.json', 'query_time': '2026-11-14T18:45:00Z',
                                'book_quotes': {'h2h': {'pinnacle': {'quoted_at': '2026-11-14T18:44:00Z'}},
                                                'totals': {'pinnacle': {'quoted_at': '2026-11-14T18:43:00Z'}}}},
            'freeze_evidence': {}, 'provider_match_id': 'same-provider-event',
        }
        prepared = panel.input_row(row, 'certified_archive')
        self.assertEqual((prepared['home'], prepared['home_id']), ('Home Town', 'espn:11'))
        self.assertEqual(prepared['primary_market_quoted_at']['h2h'], '2026-11-14T18:44:00Z')
        self.assertEqual(prepared['quoted_at'], '2026-11-14T18:43:00Z')
        self.assertTrue(prepared['timestamp_certified'])
        self.assertTrue(set(panel.RESULT_KEYS).isdisjoint(prepared))
        row['market_evidence']['query_time'] = '2026-11-14T21:00:00Z'
        with self.assertRaisesRegex(ValueError, 'market clock conflicts'):
            panel.input_row(row, 'certified_archive')

    def test_statsbomb_team_names_use_explicit_ids_with_exact_name_fallback(self):
        self.assertEqual(panel.football_data_team_name('esp.1', '1516', 215, 'Athletic Club'), 'Ath Bilbao')
        self.assertEqual(panel.football_data_team_name('esp.1', '1516', 1000, 'Getafe'), 'Getafe')
        self.assertEqual(panel.football_data_team_name('esp.1', '2021', 215, 'Athletic Club'), 'Athletic Club')


if __name__ == '__main__':
    unittest.main()
