"""Parity with the native quote-only controls and the ordered replay cache."""

from copy import deepcopy
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'runtime'))
from research_program import kpi_sharp_replay as replay, market_baseline, sharp_consensus_kernel as sharp
from research_program.test_sharp_consensus_kernel import _fixture
from v2_test.data_contract import digest


def market_row(fixture):
    quote = fixture['total_quote']
    primary, reason = market_baseline._paired_capture(fixture, quote)
    if reason is not None:
        raise ValueError(reason)
    pools, reason = sharp._verified_book_captures(fixture, quote)
    if reason is not None:
        raise ValueError(reason)
    return {'match_id': fixture['match_id'], 'bookmaker': quote['bookmaker'], 'line': quote['line'],
            'wdl_prices': primary['h2h']['decimal_odds'], 'total_prices': primary['total']['decimal_odds'],
            'books_wdl': pools['h2h'], 'books_total': pools['totals']}


class KPISharpReplayTests(unittest.TestCase):
    def test_picks_and_digests_match_authentic_predictors_with_independent_pools(self):
        for line in (2.0, 2.5, 2.75, 3.25):
            with self.subTest(line=line):
                fixture = _fixture(line=line)
                snapshots = fixture['market_snapshots']
                snapshots.extend([
                    dict(snapshots[0], bookmaker='Betfair Exchange',
                         decimal_odds={'home': 1.70, 'draw': 4.2, 'away': 5.7}),
                    dict(snapshots[1], bookmaker='Betfair Exchange', line=line + 0.5),
                    dict(snapshots[1], bookmaker='William Hill',
                         decimal_odds={'over': 1.82, 'under': 2.08}),
                ])
                b0, locked = market_baseline.predict(fixture), sharp.predict(fixture)
                row = market_row(fixture)
                self.assertEqual(locked['pooled_h2h_books'], ['bet365', 'betfair exchange', 'pinnacle'])
                self.assertEqual(locked['pooled_total_books'], ['bet365', 'pinnacle', 'william hill'])
                # Malformed extra quotes are outside the normalized pools.
                row['books_total']['invalid incomplete'] = {'over': 1.75}
                forecasts = replay.baseline_forecasts(row)
                matrices = replay.baseline_matrices(row)
                for side in ('primary', 'top3'):
                    self.assertEqual(forecasts['B0'][side], b0[side])
                    self.assertEqual(forecasts['sharp'][side], locked[side])
                self.assertEqual(forecasts['B0']['issued_wdl'], b0['lowest_price_1x2'])
                self.assertEqual(forecasts['sharp']['wdl'], locked['wdl'])
                self.assertEqual(forecasts['B0']['total_direction'], b0['full_win_total']['direction'])
                self.assertEqual(forecasts['sharp']['total_direction'],
                                 locked['full_win_total']['strict_full_win_direction'])
                self.assertEqual(digest(matrices['B0'].tolist()), b0['matrix_sha256'])
                for name in ('consensus_matrix', 'kernel_matrix'):
                    self.assertEqual(digest(matrices[name].tolist()), locked[f'{name}_sha256'])

    def test_b0_tied_wdl_and_sharp_quarter_line_settlement(self):
        fixture = _fixture(line=2.75, over_odds=1.86, under_odds=2.04, extra_book=False)
        fixture['market_snapshots'][0]['decimal_odds'] = {'home': 2.8, 'draw': 3.0, 'away': 2.8}
        forecasts = replay.baseline_forecasts(market_row(fixture))
        self.assertEqual(forecasts['B0']['wdl'], 'home')
        self.assertIsNone(forecasts['B0']['issued_wdl'])
        self.assertEqual(forecasts['sharp']['total_direction'], 'under')
        self.assertEqual(forecasts['sharp']['legacy_total_direction'], 'over')

    def test_native_sharp_abstention_preserves_b0_and_match_order(self):
        fixture = _fixture(line=2.5, over_odds=1.13, under_odds=6.0, extra_book=False)
        fixture['market_snapshots'][0]['decimal_odds'] = {'home': 1.04, 'draw': 19.0, 'away': 50.0}
        self.assertEqual(sharp.predict(fixture)['reasons'], ['MARKET_CONSTRAINTS_UNREPRESENTABLE'])
        row = market_row(fixture)
        prepared = replay.prepare_baselines([row])
        forecast, = prepared['forecasts']
        self.assertEqual(forecast['B0']['primary'], market_baseline.predict(fixture)['primary'])
        self.assertEqual(forecast['sharp']['status'], 'ABSTAIN')
        self.assertIsNone(forecast['sharp']['primary'])
        self.assertTrue(np.isnan(prepared['consensus_matrix']).all())
        self.assertTrue(np.isnan(prepared['kernel_matrix']).all())
        self.assertTrue(np.isnan(prepared['over_share']).all())

    def test_prepared_cache_uses_price_identity_and_order_only(self):
        rows = [market_row(_fixture(line=2.5)), market_row(_fixture(line=3.25))]
        rows[1]['match_id'] = 'espn:900002'
        serial = replay.prepare_baselines(rows)
        parallel = replay.prepare_baselines(rows, workers=2)
        self.assertEqual(serial['forecasts'], parallel['forecasts'])
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'market-array.npz'
            replay.save_prepared_baselines(path, parallel)
            actuals_added = [dict(row, home_goals=2, away_goals=1) for row in rows]
            loaded = replay.load_prepared_baselines(path, actuals_added)
            self.assertEqual(serial['forecasts'], loaded['forecasts'])
            self.assertEqual(serial['input_sha256'], loaded['input_sha256'])
            for field in ('match_ids', 'lines', 'wdl_probabilities', 'over_share',
                          'consensus_matrix', 'kernel_matrix'):
                np.testing.assert_array_equal(serial[field], loaded[field])
            with self.assertRaisesRegex(ValueError, 'input_sha256'):
                replay.load_prepared_baselines(path, rows[::-1])
            changed = deepcopy(rows)
            changed[0]['books_wdl']['pinnacle']['home'] += 0.02
            with self.assertRaisesRegex(ValueError, 'input_sha256'):
                replay.load_prepared_baselines(path, changed)


if __name__ == '__main__':
    unittest.main()
