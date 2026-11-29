import unittest

from scripts.kpi_possession_experiment import History, forecast_one, normal


def fixture(i, home='Lecce', away='AS Roma'):
    return {'match_id': f'm{i}', 'home': home, 'away': away, 'cohort': 'ita.1',
            'season': '2026/27', 'game_date': f'2026-09-{i:02d}'}


class TestPossessionExperiment(unittest.TestCase):
    def setUp(self):
        self.model = {'means': {'ita.1': {'home': 1.7, 'away': 1.2, 'through': '2024-05-01'}}, 'selected_k': 6}
        self.controls = {'sharp': {'primary': '2-0', 'top3': ['2-0', '1-0', '2-1'], 'wdl': 'home',
                                    'total_direction': 'under', 'line': 2.5}, 'B0': None}

    def test_canonical_seasons_and_labels_as_of(self):
        good = [dict(fixture(i), season='2627', home_goals=3, away_goals=1) for i in range(1, 11)]
        history = History.from_completed([*good, dict(fixture(11), provider_status='STATUS_HALFTIME',
                                                     home_goals=0, away_goals=0)], {})
        self.assertEqual([r['match_id'] for r in history.before(normal(fixture(8)), 'home')],
                         [f'm{i}' for i in range(2, 8)])
        self.assertNotIn('m11', history.seen)
        self.assertEqual(normal(dict(fixture(6), season='2026-2027'))['season'], '2627')
        with self.assertRaises(ValueError):
            forecast_one(good[0], history, self.model, self.controls)
        matched = forecast_one(dict(fixture(8), line=2.5), history, self.model, self.controls)
        self.assertEqual((matched['active_sides'], matched['route'], matched['sum'], matched['pos']),
                         (0, 'sharp', self.controls['sharp'], self.controls['sharp']))

    def test_real_aggregate_line_can_only_settle_diagnostic(self):
        output = forecast_one(dict(fixture(1), aggregate_line=2.5), History(), self.model, {})
        self.assertEqual(output['route'], 'goals')
        self.assertEqual(output['pos'], output['sum'])
        self.assertIsNone(output['pos']['line'])
        self.assertIsNone(output['pos']['total_direction'])
        self.assertIn(output['aggregate_total_direction']['sum'], ('under', 'over'))

    def test_uncovered_outside_league_does_not_borrow_team_form(self):
        row = dict(fixture(9), cohort='bra.1')
        result = forecast_one(row, History(), self.model, {})
        self.assertEqual((result['route'], result['sum'], result['pos']), ('unavailable', None, None))


if __name__ == '__main__':
    unittest.main()
