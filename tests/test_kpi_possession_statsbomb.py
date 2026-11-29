"""Synthetic checks of native StatsBomb field contracts and paired aggregation."""

import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts import kpi_possession_statsbomb as sb


def fixture(goals=(0, 0)):
    record = {
        'source': sb.SOURCE, 'league': 'eng.1', 'season': '1516', 'source_match_id': '71',
        'source_match_status': 'available', 'game_date': '2015-08-08',
        'home_name': 'Synthetic Home', 'away_name': 'Synthetic Away',
    }
    return sb.Fixture(record, (1, 2), goals)


def shot(team, possession, q, *, owner=None, kind='Open Play'):
    return ('Shot', team, possession, team if owner is None else owner,
            {'type': {'id': 88 if kind == 'Penalty' else 87, 'name': kind},
             'outcome': {'name': 'Saved'}, 'statsbomb_xg': q})


def stream(first=(), second=()):
    events = []
    position, owner = 1, 1

    def put(category, team, period, shot_value=None):
        index = len(events) + 1
        event = {'id': f'synthetic-{index}', 'index': index, 'period': period,
                 'type': {'name': category}, 'team': {'id': team},
                 'possession': position, 'possession_team': {'id': owner}}
        if shot_value is not None:
            event['shot'] = shot_value
        events.append(event)

    for team in (1, 2):
        put('Starting XI', team, 1)
    for period, plays in enumerate((first, second), 1):
        for team in (1, 2):
            put('Half Start', team, period)
        for category, team, position, owner, shot_value in plays:
            put(category, team, period, shot_value)
        for team in (1, 2):
            put('Half End', team, period)
    return events


class CachedFixture:
    blobs = {}

    def __init__(self, events):
        self.events = events

    def read(self, path):
        if self.events is None:
            raise FileNotFoundError('Synthetic cache gap')
        return json.dumps(self.events).encode(), {'source_url': sb.raw_url(path), 'source_sha256': 'a' * 64}


class StatsBombPossessionTests(unittest.TestCase):
    def test_team_possession_union_and_later_nonpenalty_rebounds(self):
        events = stream(
            (
                shot(1, 2, 0.5, kind='Penalty'), shot(1, 2, 0.2), shot(1, 2, 0.25),
                shot(2, 3, 0.4),
                ('Own Goal Against', 2, 4, 2, None), ('Own Goal For', 1, 4, 2, None),
            ),
            (shot(1, 5, 0.1),),
        )
        match, shots, diagnostic = sb.build_match(CachedFixture(events), fixture((1, 0)))
        self.assertTrue(match['paired_usable'])
        self.assertIsNone(diagnostic)
        self.assertAlmostEqual(match['home_sum_npxg'], 0.55)
        self.assertAlmostEqual(match['home_pos_npxg'], 0.5)
        self.assertEqual(match['away_sum_npxg'], 0.4)
        self.assertEqual(match['away_pos_npxga'], match['home_pos_npxg'])
        self.assertEqual(match['home_sum_npxga'], match['away_sum_npxg'])
        self.assertEqual((match['home_shot_count'], match['home_possession_count']), (3, 2))
        self.assertEqual((match['home_penalty_xg'], match['home_penalty_shots']), (0.5, 1))
        self.assertEqual(match['home_nonpenalty_followups_in_penalty_possession'], 2)
        self.assertEqual([r['event_index'] for r in shots], [5, 6, 7, 8, 15])
        self.assertNotIn('outcome', shots[0])

    def test_true_verified_zero_is_distinct_from_an_unavailable_event_file(self):
        match, _, _ = sb.build_match(CachedFixture(stream((shot(1, 2, 0.15),))), fixture())
        self.assertTrue(match['away_available'])
        self.assertEqual(match['away_pos_npxg'], 0.0)
        self.assertEqual(match['away_shot_count'], 0)
        missing, _, diagnostic = sb.build_match(CachedFixture(None), fixture())
        self.assertFalse(missing['paired_usable'])
        self.assertIsNone(missing['away_pos_npxg'])
        self.assertIsNone(missing['home_penalty_shots'])
        self.assertIn('raw_event_stream_unavailable', diagnostic['unavailable_sides']['away'])

    def test_ambiguous_attack_is_unavailable_without_pooling_a_second_team(self):
        events = stream((shot(1, 2, 0.3, owner=2), shot(2, 2, 0.2)))
        match, shots, diagnostic = sb.build_match(CachedFixture(events), fixture())
        self.assertFalse(match['paired_usable'])
        self.assertFalse(match['home_available'])
        self.assertTrue(match['away_available'])
        self.assertIsNone(match['home_sum_npxg'])
        self.assertIsNone(match['away_sum_npxga'])
        self.assertEqual(match['home_sum_npxga'], 0.2)
        self.assertEqual(match['away_pos_npxg'], 0.2)
        self.assertFalse(shots[0]['source_side_available'])
        self.assertEqual(diagnostic['unavailable_sides']['home'], ['shooter_is_not_native_possession_team'])

    def test_native_possession_id_decrease_keeps_ordered_shots(self):
        events = stream((shot(1, 3, 0.2), shot(1, 2, 0.1), shot(1, 3, 0.3)))
        match, shots, diagnostic = sb.build_match(CachedFixture(events), fixture())
        self.assertTrue(match['paired_usable'])
        self.assertAlmostEqual(match['home_pos_npxg'], 0.54)
        self.assertEqual([r['possession_id'] for r in shots], [3, 2, 3])
        self.assertEqual(diagnostic['warnings'][0]['reason'], 'native_possession_id_decreases')

    def test_group_spanning_halves_has_ambiguous_attacking_identity(self):
        match, _, diagnostic = sb.build_match(CachedFixture(stream((shot(1, 2, 0.2),), (shot(1, 2, 0.3),))), fixture())
        self.assertFalse(match['paired_usable'])
        self.assertEqual(diagnostic['unavailable_sides']['home'], ['native_shot_possession_spans_halves'])

    def test_truncation_and_repeated_native_event_id_are_fixture_wide(self):
        events = stream((shot(1, 2, 0.2),))[:-1]
        events[5]['id'] = events[4]['id']
        match, _, diagnostic = sb.build_match(CachedFixture(events), fixture())
        self.assertFalse(match['home_available'])
        self.assertFalse(match['away_available'])
        self.assertIn('event_index_or_id_conflict', diagnostic['unavailable_sides']['home'])
        self.assertIn('missing_or_duplicate_stream_marker', diagnostic['unavailable_sides']['away'])

    def test_missing_or_nonfinite_xg_is_not_a_zero_shot(self):
        for value in (None, float('nan'), 1.1, -0.01, True):
            with self.subTest(value=value):
                match, _, diagnostic = sb.build_match(CachedFixture(stream((shot(1, 2, value),))), fixture())
                self.assertIsNone(match['home_pos_npxg'])
                self.assertEqual(diagnostic['observed_nonpenalty_shots']['home'], 1)
                self.assertEqual(diagnostic['unavailable_sides']['home'], ['missing_or_invalid_shot_xg'])


if __name__ == '__main__':
    unittest.main()
