import unittest

import numpy as np

from research_program import kpi_local_market_shape as model
from research_program import sharp_consensus_kernel as sharp


def example(mid, day, goals=(1, 0)):
    return {'match_id': mid, 'game_date': day, 'cohort': 'eng.1', 'line': 2.5,
            'bookmaker': 'Pinnacle', 'wdl_prices': {'home': 2.2, 'draw': 3.2, 'away': 3.8},
            'total_prices': {'over': 1.9, 'under': 1.95}, 'books_wdl': {}, 'books_total': {},
            'home_goals': goals[0], 'away_goals': goals[1]}


class LocalScoreTests(unittest.TestCase):
    def test_labels_cannot_change_forecast_inputs_or_distribution(self):
        early = example('fit', '2024-05-01')
        memory = model.LocalScores(model.fit_memory([early]))
        later = example('test', '2025-09-01', (9, 8))
        polluted = dict(later, home_goals=0, away_goals=0, final_score='0-0', postmatch_xg=[8, 6])
        with self.assertRaisesRegex(ValueError, 'strictly after'):
            memory.distribution(model.pregame(early))
        self.assertEqual(model.pregame(later), model.pregame(polluted))
        np.testing.assert_array_equal(memory.distribution(model.pregame(later)),
                                      memory.distribution(model.pregame(polluted)))
        self.assertIsNone(memory.distribution(model.pregame(dict(later, cohort='nor.1'))))

    def test_tied_neighbours_follow_training_identity_order(self):
        rows = [example(str(i).zfill(3), '2024-05-01', (1, 0) if i < 384 else (0, 1))
                for i in reversed(range(385))]
        memory = model.LocalScores(model.fit_memory(rows))
        mass = memory.distribution(model.pregame(example('after', '2025-08-01')))
        self.assertEqual(mass[1, 0], 1)

    def test_market_coordinates_use_actual_split_line(self):
        for line in (2., 2.25, 2.5, 2.75, 3.):
            self.assertAlmostEqual(model.implied_total(line, .53),
                sum(sharp._implied_poisson_means(np.array([.4, .3, .3]), line, .53)), places=9)
        self.assertGreater(model.implied_total(3.25, .53), model.implied_total(2.25, .53))

    def test_registered_dates_and_fixture_identity(self):
        rows = [example('a', '2023-01-02'), example('b', '2023-01-03')]
        spec = {'n': 2, 'from': '2023-01-02', 'through': '2023-01-03'}
        self.assertEqual(model.check_block(rows, spec), {'a', 'b'})
        with self.assertRaisesRegex(ValueError, 'duplicate'):
            model.check_block(rows, spec, known_ids={'b'})
        with self.assertRaisesRegex(ValueError, 'boundaries'):
            model.check_block(rows, dict(spec, through='2023-01-04'))

    def test_selection_prioritizes_primary_and_keeps_distinct_backups(self):
        row = example('select', '2024-08-15')
        primary = {w: ('1-0' if w == .2 else '0-0') for w in model.SCORE_WEIGHTS}
        backups = {w: ['1-0', '2-0', '2-1'] for w in model.SCORE_WEIGHTS}
        wdl = dict.fromkeys(model.DIRECTION_WEIGHTS, 'home')
        total = dict.fromkeys(model.DIRECTION_WEIGHTS, 'under')
        options = primary, backups, wdl, total
        weights, audit = model.choose([(row, options)])
        self.assertEqual(weights, {'primary': .2, 'backups': 0, 'wdl': 0, 'total': 0})
        self.assertEqual(audit['top1'][.2], 1)
        self.assertEqual(model.pick(row, options, weights, {})['top3'], ['1-0', '2-0', '2-1'])
