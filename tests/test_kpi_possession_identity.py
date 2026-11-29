import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'runtime'))
from research_program.kpi_possession_identity import bind_events, club_key


def fixture(**changes):
    return dict(match_id='fd:a', cohort='eng.1', season='1516', game_date='2015-09-01',
                home='Man United', away='Bournemouth') | changes


def native(**changes):
    return dict(match_id=12, competition={'competition_id': 2}, season={'season_name': '2015/2016'},
                match_date='2015-09-01',
                home_team={'home_team_name': 'Manchester United', 'home_team_gender': 'male'},
                away_team={'away_team_name': 'AFC Bournemouth', 'away_team_gender': 'male'}) | changes


class PossessionIdentityTests(unittest.TestCase):
    def test_only_ordered_scoped_aliases_enter_identity(self):
        a = native()
        bindings, audit = bind_events([fixture(source_match_id='secondary')], [a])
        self.assertIs(bindings['fd:a'], a)
        self.assertEqual(audit['matched_by_league'], {'eng.1': 1})
        self.assertEqual(club_key('esp.1', 'Deportivo A Coruña'), club_key('esp.1', 'La Coruna'))
        self.assertNotEqual(club_key('fra.1', 'AC Ajaccio'), club_key('fra.1', 'Gazélec Ajaccio'))
        self.assertNotEqual(club_key('fra.1', 'Paris FC'), club_key('fra.1', 'Paris SG'))
        self.assertEqual(club_key('ger.1', 'Union Berlin'), club_key('ger.1', '1. FC Union Berlin'))
        self.assertNotEqual(club_key('esp.1', 'Deportivo'), club_key('esp.1', 'Deportivo Alavés'))

    def test_no_auto_match_by_nearest_date_reverse_teams_or_outcome(self):
        for change in [dict(game_date='2015-09-02'), dict(home='Bournemouth', away='Man United'),
                       dict(cohort='ita.1'), dict(season='1415')]:
            with self.subTest(change=change):
                bound, audit = bind_events([fixture(**change, home_goals=1, away_goals=0)],
                                           [native(home_score=1, away_score=0)])
                self.assertEqual(bound, {})
                self.assertEqual(audit['matched'], 0)
        _, mismatch = bind_events([fixture(game_date='2015-09-02')], [native()])
        self.assertEqual(mismatch['unmatched_events'][0]['reason'], 'date_discrepancy')

    def test_duplicate_ids_or_keys_in_either_source_are_ambiguous(self):
        for fs, es in [
            ([fixture(), fixture(match_id='fd:b')], [native()]),
            ([fixture(), fixture(game_date='2015-10-02')], [native()]),
            ([fixture()], [native(), native(match_id=13)]),
            ([fixture()], [native(), native(match_date='2015-10-02')]),
        ]:
            with self.subTest(fs=len(fs), es=len(es)):
                bound, audit = bind_events(fs, es)
                self.assertEqual(bound, {})
                self.assertEqual(audit['fixture_count'], len(fs))
                self.assertEqual(audit['event_count'], len(es))

    def test_espn_names_override_provider_ids_and_normalized_features_bind(self):
        espn = fixture(home='espn:360', away='espn:361', home_name='Manchester United',
                       away_name='AFC Bournemouth', season='2015/16')
        line = fixture(match_id=None, source_match_id='statsbomb:12', home_name='Manchester United',
                       away_name='AFC Bournemouth', season='2015/2016')
        bound, _ = bind_events([espn], [line])
        self.assertIs(bound['fd:a'], line)
        self.assertFalse(bind_events([fixture(home='espn:360')], [native()])[0])

    def test_invalid_date_gender_scope_and_unknown_names_do_not_join(self):
        self.assertFalse(bind_events([fixture()], [native(home_team={'home_team_gender': 'female',
                                                                    'home_team_name': 'Man United'})])[0])
        for bad in [fixture(season='1518'), fixture(game_date='2015-02-31'), fixture(home='Manchester'),
                    fixture(cohort='eng.2'), fixture(match_id='')]:
            bound, audit = bind_events([bad], [native()])
            self.assertEqual(bound, {})
            self.assertEqual(audit['fixture_count'], 1)


if __name__ == '__main__':
    unittest.main()
