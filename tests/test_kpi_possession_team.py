"""Synthetic regression coverage for the paired possession team forecasts."""

from datetime import date, timedelta
from math import exp, factorial
from unittest import TestCase

from research_program import kpi_possession_team as model


COHORT = 'eng.1'
SEASON = '2526'
TARGET = '2025-11-10'


def fixture(match_id, day, *, home='Home', away='Away', goals=(1, 0), **fields):
    return {'match_id': match_id, 'game_date': day, 'cohort': COHORT, 'season': SEASON,
            'home': home, 'away': away, 'home_goals': goals[0], 'away_goals': goals[1], **fields}


def shot_record(source='understat', **changes):
    return {'source': source, 'home_sum_npxg': 2.7, 'away_sum_npxg': 1.8,
            'home_pos_npxg': 1.9, 'away_pos_npxg': 1.2,
            'home_penalty_xg': .7, 'away_penalty_xg': .2, **changes}


def history(team, n, *, home_count=None, shots=None, goals=(1, 0)):
    home_count = n if home_count is None else home_count
    games = []
    for i in range(n):
        day = (date(2025, 11, 1) + timedelta(days=i)).isoformat()
        sides = (team, 'Previous opponent') if i < home_count else ('Previous opponent', team)
        row = fixture(f'{team}-{i}', day, home=sides[0], away=sides[1], goals=goals)
        games.append(dict(row, shots=shots) if shots is not None else row)
    return games


class PossessionTeamTests(TestCase):
    def setUp(self):
        self.means = model.fit_means([fixture('fit', '2025-05-01', goals=(2, 1))])

    def predict(self, home_history, away_history=(), *, line=None, goal_only=False):
        return model.team_forecast(self.means, 3, home_history, away_history, cohort=COHORT,
                                   game_date=TARGET, season=SEASON, home='Home', away='Away',
                                   line=line, goal_only=goal_only)

    def test_fitted_means_use_only_goal_labels_and_are_date_isolated(self):
        first = fixture('fit-1', '2025-05-01', goals=(3, 0), shots=shot_record())
        second = fixture('fit-2', '2025-05-02', goals=(1, 2))
        another_league = dict(fixture('fit-3', '2025-05-03', goals=(0, 4)), cohort='ita.1')
        means = model.fit_means([another_league, second, first])
        self.assertEqual(means[COHORT], {'home': 2., 'away': 1., 'n': 2, 'through': '2025-05-02'})
        self.assertEqual(means['ita.1'], {'home': 0., 'away': 4., 'n': 1, 'through': '2025-05-03'})
        with self.assertRaisesRegex(ValueError, 'complete regulation goals'):
            model.fit_means([dict(first, away_goals=None)])
        with self.assertRaisesRegex(ValueError, 'strictly before'):
            model.team_forecast(means, 3, [], [], cohort=COHORT, game_date='2025-05-02',
                                season=SEASON, home='Home', away='Away', line=None)

    def test_history_is_the_true_same_season_league_window_before_target_date(self):
        games = history('Home', 7, shots=shot_record())
        expected = self.predict(games)
        self.assertEqual(expected['active_sides'], 1)
        self.assertEqual(expected['history']['home']['match_ids'], [f'Home-{i}' for i in range(6, 0, -1)])
        irrelevant = [
            fixture('target-day', TARGET, away='Opponent', goals=(99, 99)),
            fixture('future', '2025-11-11', away='Opponent', goals=(99, 99)),
            dict(fixture('other-season', '2025-11-09', away='Opponent', goals=(99, 99)), season='2425'),
            dict(fixture('other-league', '2025-11-09', away='Opponent', goals=(99, 99)), cohort='es.1'),
            fixture('other-team', '2025-11-09', home='Another', away='Opponent', goals=(99, 99)),
            fixture('postponed', '2025-11-09', away='Opponent', status='postponed', goals=(99, 99)),
            fixture('extra-time', '2025-11-09', away='Opponent', score_basis='extra_time', goals=(99, 99)),
        ]
        self.assertEqual(self.predict([*irrelevant, *reversed(games)]), expected)

    def test_missing_shots_keep_the_canonical_window_and_partial_goals_keep_separate_exposure(self):
        games = history('Home', 7, shots=shot_record(), goals=(1, 0))
        games[0] = dict(games[0], home_goals=99, away_goals=99)
        games[-1] = dict(games[-1], shots=None, home_goals=3, away_goals=None)
        result = self.predict(games)
        self.assertEqual(result['active_sides'], 0)
        self.assertEqual(result['sum'], result['pos'])
        home = result['history']['home']
        self.assertEqual((home['window_n'], home['goal_n'], home['goals_for_n'], home['goals_against_n']), (6, 5, 6, 5))
        self.assertEqual((home['source'], home['fallback_reason']), ('goals', 'MISSING_NATIVE_SHOT_RECORD'))
        self.assertAlmostEqual(result['sum']['mu_home'], 2 * (4.5 + 8) / (4.5 + 12))
        self.assertAlmostEqual(result['sum']['mu_away'], 4.5 / (4.5 + 5))
        self.assertEqual(result['history']['away']['source'], 'league_mean')
        self.assertEqual(result['history']['away']['fallback_reason'], 'NO_PRIOR_FIXTURES')
        self.assertIsNone(result['sum']['total_direction'])
        self.assertEqual(len(result['sum']['top3']), 3)
        self.assertEqual(result['sum']['primary'], result['sum']['top3'][0])

    def test_native_and_mixed_sources_are_checked_per_side(self):
        home = history('Home', 6, shots=shot_record())
        other_source = history('Away', 6, shots=shot_record('statsbomb'))
        both = self.predict(home, other_source)
        self.assertEqual(both['active_sides'], 2)
        self.assertEqual(both['history']['away']['source'], 'statsbomb')
        invalid = [
            (shot_record('statsbomb'), 'MIXED_NATIVE_SHOT_SOURCES'),
            (shot_record(home_pos_npxg=3.2), 'INVALID_NATIVE_SHOT_VALUES'),
            (dict(shot_record(), away_penalty_xg=None), 'INCOMPLETE_NATIVE_SHOT_RECORD'),
            (shot_record(estimated=True), 'NON_NATIVE_SHOT_RECORD'),
        ]
        for shot, reason in invalid:
            with self.subTest(reason=reason):
                varied = [*home[:-1], dict(home[-1], shots=shot)]
                result = self.predict(varied, other_source)
                self.assertEqual(result['active_sides'], 1)
                self.assertEqual(result['history']['home']['fallback_reason'], reason)
                self.assertEqual(result['history']['home']['ratios']['sum'], result['history']['home']['ratios']['pos'])

    def test_penalty_allowance_uses_shot_xg_in_both_arms_and_respects_previous_venues(self):
        games = history('Home', 6, home_count=4, shots=shot_record(), goals=(9, 9))
        result = self.predict(games)
        self.assertEqual(result['active_sides'], 1)
        exposure_for, exposure_against = 4 * 2 + 2 * 1, 4 * 1 + 2 * 2
        for arm, xg_home, xg_away in (('sum', 2.7, 1.8), ('pos', 1.9, 1.2)):
            own_xg, opponent_xg = xg_home + .7, xg_away + .2
            observed_for = 4 * own_xg + 2 * opponent_xg
            observed_against = 4 * opponent_xg + 2 * own_xg
            self.assertAlmostEqual(result[arm]['mu_home'], 2 * (4.5 + observed_for) / (4.5 + exposure_for))
            self.assertAlmostEqual(result[arm]['mu_away'], (4.5 + observed_against) / (4.5 + exposure_against))
        self.assertGreater(result['sum']['mu_home'], result['pos']['mu_home'])
        self.assertGreater(result['sum']['mu_away'], result['pos']['mu_away'])
        self.assertNotEqual(result['sum']['primary'], result['pos']['primary'])

    def test_goal_only_select_uses_full_population_and_ranks_primary_then_backups_then_smaller_k(self):
        def selection(match_id, previous, goals):
            return fixture(match_id, TARGET, goals=goals, home_history=history('Home', 1, goals=previous), away_history=[])

        backup = selection('backup', (0, 0), (2, 0))
        top3_tie = model.select_k(self.means, [backup])
        self.assertEqual(top3_tie['selected_k'], 6)
        self.assertEqual(top3_tie['scores'][3], {'top1_hits': 0, 'top3_hits': 0})
        self.assertEqual(top3_tie['scores'][6], top3_tie['scores'][12])
        primary = selection('primary', (8, 8), (3, 2))
        higher_primary = model.select_k(self.means, [primary, backup])
        self.assertEqual((higher_primary['n'], higher_primary['selected_k']), (2, 3))
        self.assertGreater(higher_primary['scores'][6]['top3_hits'], higher_primary['scores'][3]['top3_hits'])
        cold = fixture('cold', TARGET, home_history=[], away_history=[])
        self.assertEqual(model.select_k(self.means, [cold])['selected_k'], 3)

        shots = history('Home', 6, shots=shot_record())
        without_shots = [dict(row, shots=None) for row in shots]
        qualified = fixture('qualified', TARGET, home_history=shots, away_history=[])
        self.assertEqual(model.select_k(self.means, [qualified]),
                         model.select_k(self.means, [dict(qualified, home_history=without_shots)]))
        self.assertEqual(self.predict(shots, goal_only=True)['active_sides'], 0)
        with self.assertRaisesRegex(ValueError, 'complete regulation goals'):
            model.select_k(self.means, [backup, dict(cold, away_goals=None)])

    def test_strict_total_picks_preserve_the_actual_quarter_line_and_rate_bounds(self):
        for line, total, state in ((2.25, 2, 'half_loss'), (2.75, 3, 'half_win')):
            with self.subTest(line=line):
                result = self.predict([], line=line)['sum']
                self.assertEqual(result['line'], line)
                self.assertAlmostEqual(result['total']['settlements']['over'][state], exp(-3) * 3**total / factorial(total))
                self.assertEqual(result['total']['settlements']['over']['push'], 0.)
                self.assertEqual(result['total_direction'], result['total']['direction'])
        with self.assertRaisesRegex(ValueError, 'quarter-goal'):
            self.predict([], line=2.1)
        capped = self.predict(history('Home', 6, goals=(40, 40)), history('Away', 6, goals=(40, 40)))['sum']
        self.assertEqual((capped['mu_home'], capped['mu_away']), (6., 6.))
        self.means = model.fit_means([fixture('all-zero-fit', '2025-06-01', goals=(0, 0))])
        floored = self.predict([])['sum']
        self.assertEqual((floored['mu_home'], floored['mu_away']), (.08, .08))
