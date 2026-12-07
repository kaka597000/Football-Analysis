import gzip
from collections import Counter
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from scripts import replay_candidate_history as replay


def closing_proxy(**changes):
    fixture = {
        'match_id': 'football-data:52a8fdea45f72d963568d645', 'cohort': 'esp.1',
        'game_date': '2024-08-15', 'season': '2425', 'partition': 'tune_2425', 'stage': 'regular',
        'home': 'Ath Bilbao', 'away': 'Getafe', 'home_goals': 1, 'away_goals': 1,
        'score_basis': 'regulation_90', 'evidence_type': 'historical_closing_proxy',
        'timestamp_certified': False, 'historical_proxy': True, 'quoted_at': None, 'first_known_at': None,
        'bookmaker': 'Bet365', 'line': 2.5, 'wdl_prices': {'home': 1.57, 'draw': 3.6, 'away': 7.0},
        'total_prices': {'over': 2.63, 'under': 1.5},
    }
    fixture.update(books_wdl={'Bet365': fixture['wdl_prices']}, books_total={'Bet365': fixture['total_prices']})
    fixture.update(changes)
    return fixture


def fixture_input(fixture, copies=1):
    return replay.fixture_input(fixture, '2024/25', 'tune_2425', 1, Counter({fixture['match_id']: copies}))


class CandidateHistoryTest(unittest.TestCase):
    def test_split_assets_disclose_absent_malformed_and_short_coverage(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            (root / 'selection.jsonl.gz').write_bytes(gzip.compress(json.dumps(closing_proxy()).encode() + b'\n'))
            (root / '2026-27.jsonl.gz').write_bytes(b'not a gzip archive')
            rows, report = replay.load_splits(root, None)
        self.assertEqual(len(rows), 1)
        assets = report['splits']
        self.assertEqual(assets['2024/25']['status'], 'SPLIT_SIZE_MISMATCH')
        self.assertFalse(assets['2024/25']['matches_registered_sha256'])
        self.assertEqual(assets['2025/26']['status'], 'SPLIT_ASSET_ABSENT')
        self.assertEqual(assets['2026/27']['status'], 'SPLIT_ASSET_MALFORMED')

    def test_fixture_label_cannot_enter_model_market_and_absence_is_reported(self):
        result = fixture_input(closing_proxy(home_goals=None, xg={'home': 2.5}))
        self.assertEqual(result['issues'], ['RESULT_ABSENT'])
        self.assertEqual(set(result['market']), {'match_id', 'line', 'bookmaker', 'wdl_prices', 'total_prices',
                                                'books_wdl', 'books_total'})
        self.assertIsNone(fixture_input(closing_proxy(line=None))['market'])
        self.assertEqual(fixture_input(closing_proxy(line=None))['issues'], ['ACTUAL_LINE_ABSENT'])

    def test_conflicting_primary_book_duplicate_fixture_and_certified_inputs_are_rejected(self):
        issue = fixture_input(closing_proxy(books_total={'Bet365': {'over': 2.0, 'under': 1.8}}))
        self.assertEqual(issue['issues'], ['BOOKS_TOTAL_PRIMARY_BOOK_CONFLICT'])
        self.assertIsNone(issue['market'])
        self.assertEqual(fixture_input(closing_proxy(), copies=2)['issues'], ['DUPLICATE_FIXTURE_ID'])
        self.assertEqual(fixture_input(closing_proxy(timestamp_certified=True))['issues'],
                         ['CLOSING_PROXY_PROVENANCE_REQUIRED'])

    def test_d1_only_replaces_two_backups(self):
        from runtime import sharp_consensus_kernel as sharp

        picks = replay.sharp_forecasts(sharp, fixture_input(closing_proxy())['market'])
        self.assertIsNone(replay.c1_d1_issue(picks))
        picks['D1']['wdl'] = next(side for side in replay.WDL if side != picks['C1']['wdl'])
        self.assertEqual(replay.c1_d1_issue(picks), 'C1_D1_PREDICTIONS_DIFFER_OUTSIDE_TOP3')

    def test_paired_counts_use_only_common_evaluated_rows(self):
        self.assertEqual(replay.paired([True, True, False, None, False], [None, False, True, True, True]),
                         {'n': 3, 'before_hits': 1, 'after_hits': 2, 'improved': 2, 'worsened': 1, 'net_hits': 1})

    def test_settlement_keeps_push_and_half_win_out_of_full_win_count(self):
        with patch.object(sys, 'path', [str(replay.ROOT / 'runtime'), *sys.path]):
            from runtime.research.freeze_archive_review import settle_asian_total

        fixture = fixture_input(closing_proxy(line=2.0, home_goals=1, away_goals=1))
        pick = {'status': 'AVAILABLE', 'primary': '1-1', 'top3': ['1-1', '1-0', '0-0'], 'wdl': 'draw',
                'total': {'line': 2.0, 'direction': 'over'}}
        scores, result = replay.score(pick, fixture, settle_asian_total)
        self.assertIsNone(scores['total_full_win'])
        self.assertEqual(result, 'push')
        fixture['market']['line'] = 1.75
        pick['total']['line'] = 1.75
        scores, result = replay.score(pick, fixture, settle_asian_total)
        self.assertFalse(scores['total_full_win'])
        self.assertEqual(result, 'half_win')


if __name__ == '__main__':
    unittest.main()
