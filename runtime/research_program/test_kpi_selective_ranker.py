from copy import deepcopy
import json
import unittest

import numpy as np

from research_program import kpi_selective_ranker as ranker


def _forecast(primary_mass=.15, **fields):
    matrix = np.zeros(ranker.SHAPE)
    matrix[0, 0], matrix[1, 0], matrix[1, 1] = primary_mass, .10, .08
    matrix[0, 1] = 1. - matrix.sum()
    return {'score_matrix': matrix, 'primary': '0-0', 'top3': ['0-0', '1-0', '1-1'], **fields}


def _historical(match_id, day='2024-02-01', **fields):
    return {'match_id': match_id, 'cohort': 'eng.1', 'game_date': day,
            'clock_mode': ranker.HISTORICAL_DATE_PROXY, **fields}


def _as_of(match_id, kickoff, **fields):
    return {'match_id': match_id, 'cohort': 'eng.1', 'kickoff_at': kickoff,
            'clock_mode': ranker.AS_OF, 'batch_cutoff_at': '2024-03-01T14:00:00Z',
            'available_at': '2024-03-01T13:58:00Z', **fields}


def _constant_artifact():
    return ranker.fit_ranker([_forecast()] * 2, [_historical('fit-a'), _historical('fit-b')],
                             ['0-0', '1-0'])


class RankerTests(unittest.TestCase):
    def test_fit_target_is_displayed_primary_even_when_another_score_is_the_mode(self):
        fit_ids = [f'fit-{i:02}' for i in range(20)]
        contexts = [_historical(match_id, team_stability=.6) for match_id in fit_ids]
        forecasts = [_forecast(.30)] * 10 + [_forecast(.09)] * 10
        labels = [{'match_id': match_id, 'home_goals': int(i >= 10), 'away_goals': 0}
                  for i, match_id in enumerate(fit_ids)]
        artifact = ranker.fit_ranker(forecasts, contexts, labels)
        self.assertEqual(artifact['fit']['primary_hits'], 10)
        self.assertEqual(artifact['fit']['labeled_eligible_n'], 20)
        self.assertEqual(np.unravel_index(np.argmax(forecasts[0]['score_matrix']), ranker.SHAPE), (0, 1))
        self.assertEqual(artifact['fit']['feature_available_n']['team_stability'], 20)
        self.assertEqual(artifact['fit']['feature_available_n']['books_disagreement'], 0)
        self.assertEqual(artifact['model']['coefficients'][3:], [0., 0., 0.])
        self.assertEqual(artifact, ranker.fit_ranker(forecasts[::-1], contexts[::-1], labels[::-1]))

        restored = ranker.PredictabilityScorer(json.loads(json.dumps(artifact, allow_nan=False)))
        scored = restored.confidence_scores(forecasts, contexts)
        self.assertGreater(scored[fit_ids[0]], scored[fit_ids[-1]])
        self.assertEqual(scored[fit_ids[0]], restored.confidence_scores(forecasts[:1], contexts[:1])[fit_ids[0]])

    def test_fit_all_miss_is_finite_and_missing_inputs_remain_null(self):
        fit_context = _historical('f')
        artifact = ranker.fit_ranker([_forecast(top3=None)], [fit_context], ['2-0'])
        self.assertEqual(artifact['fit']['primary_hits'], 0)
        self.assertEqual(artifact['fit']['feature_available_n']['top3_mass'], 0)
        self.assertAlmostEqual(ranker.confidence_scores(artifact, [_forecast()], [fit_context])['f'], 1. / 3.)
        self.assertEqual(ranker.confidence_scores(artifact, {}, [fit_context]), {'f': None})

    def test_select_thresholds_are_label_independent_nested_and_json_locked(self):
        artifact = _constant_artifact()
        fixtures = [_historical(f'select-{i}', '2024-02-02') for i in reversed(range(10))]
        forecasts = [_forecast()] * len(fixtures)
        locked = ranker.lock_tiers(artifact, forecasts, fixtures, ['1-0'] * len(fixtures))
        flipped = ranker.lock_tiers(artifact, forecasts[::-1], fixtures[::-1], ['0-0'] * len(fixtures))
        self.assertNotIn('tiers', artifact)
        self.assertEqual(locked['model'], flipped['model'])
        self.assertEqual(locked['tiers']['thresholds'], flipped['tiers']['thresholds'])
        self.assertEqual(locked['tiers']['direction'], 'higher_is_more_predictable')
        self.assertEqual(locked['tiers']['select_label_audit']['top_20']['primary_hits'], 0)
        self.assertEqual(flipped['tiers']['select_label_audit']['top_20']['primary_hits'], 2)

        members = ranker.tier_membership(json.loads(json.dumps(locked)), forecasts, fixtures)
        self.assertEqual(list(members), [f'select-{i}' for i in range(10)])
        expected = {50: 5, 30: 3, 20: 2}
        for coverage, count in expected.items():
            self.assertEqual([k for k, row in members.items() if row[f'in_top_{coverage}']],
                             [f'select-{i}' for i in range(count)])
        self.assertEqual(members['select-0']['tier'], '20%')
        self.assertEqual(members['select-2']['tier'], '30%')
        self.assertEqual(members['select-3']['tier'], '50%')
        self.assertEqual(members['select-9']['tier'], 'remainder')
        self.assertEqual(ranker.tier_membership(locked, forecasts[-1:], fixtures[-1:]),
                         {'select-0': members['select-0']})
        with self.assertRaisesRegex(ValueError, 'already locked'):
            ranker.lock_tiers(locked, forecasts, fixtures)
        tampered = deepcopy(locked)
        tampered['tiers']['thresholds']['top_20']['score'] = 0
        with self.assertRaisesRegex(ValueError, 'artifact'):
            ranker.tier_membership(tampered, forecasts, fixtures)

    def test_fit_select_time_and_id_overlap_fail_independently(self):
        artifact = _constant_artifact()
        with self.assertRaisesRegex(ValueError, 'after all fit dates'):
            ranker.lock_tiers(artifact, [_forecast()], [_historical('different-id')])
        with self.assertRaisesRegex(ValueError, 'disjoint match IDs'):
            ranker.lock_tiers(artifact, [_forecast()], [_historical('fit-a', '2024-02-02')])

    def test_all_days_retained_and_partial_days_have_no_three_match_flag(self):
        artifact = _constant_artifact()
        fixtures = [_historical('solo', '2024-02-03'), _historical('empty', '2024-02-04')]
        fixtures.extend(_historical(match_id, '2024-02-02') for match_id in ('d', 'a', 'c', 'b', 'no'))
        forecasts = {mid: _forecast() for mid in ('d', 'a', 'c', 'b', 'solo')}
        days = ranker.select_daily_top3(artifact, forecasts, fixtures)
        self.assertEqual(days, ranker.select_daily_top3(artifact, forecasts, fixtures[::-1]))
        self.assertEqual(tuple(days), ('2024-02-02', '2024-02-03', '2024-02-04'))
        self.assertEqual(days['2024-02-02']['candidate_ids'], ['a', 'b', 'c', 'd', 'no'])
        self.assertEqual(days['2024-02-02']['eligible_ids'], ['a', 'b', 'c', 'd'])
        self.assertEqual(days['2024-02-02']['selected_ids'], ['a', 'b', 'c'])
        self.assertTrue(days['2024-02-02']['eligible_for_three'])
        self.assertEqual(days['2024-02-03']['selected_ids'], ['solo'])
        self.assertFalse(days['2024-02-03']['eligible_for_three'])
        self.assertEqual(days['2024-02-04']['selected_ids'], [])
        self.assertFalse(days['2024-02-04']['eligible_for_three'])

        locked = ranker.lock_tiers(artifact, forecasts, fixtures)
        self.assertEqual(locked['tiers']['population_n'], 7)
        self.assertEqual(locked['tiers']['eligible_n'], 5)
        members = ranker.tier_membership(locked, forecasts, fixtures)
        self.assertIsNone(members['no']['score'])
        self.assertFalse(members['no']['in_top_50'])

    def test_utc8_midnight_and_independent_daily_cutoff(self):
        artifact = _constant_artifact()
        fixtures = [_as_of('before-local-midnight', '2024-03-01T15:59:00Z'),
                    _as_of('at-local-midnight', '2024-03-01T16:00:00Z'),
                    _as_of('later-same-local-day', '2024-03-02T00:00:00Z')]
        days = ranker.select_daily_top3(artifact, [_forecast()] * 3, fixtures)
        self.assertEqual(days['2024-03-01']['candidate_ids'], ['before-local-midnight'])
        self.assertEqual(days['2024-03-02']['candidate_ids'], ['at-local-midnight', 'later-same-local-day'])
        self.assertEqual(days['2024-03-02']['cutoff_at'], '2024-03-01T22:00:00+08:00')
        with self.assertRaisesRegex(ValueError, 'differs from kickoff in UTC'):
            ranker.select_daily_top3(artifact, [_forecast()], [dict(fixtures[1], game_date='2024-03-01')])

    def test_late_quote_and_straddled_batch_cutoffs_are_rejected(self):
        artifact = _constant_artifact()
        early = _as_of('early', '2024-03-01T16:00:00Z')
        late = _as_of('late', '2024-03-01T23:00:00Z')
        # This later game's quote is pre-kickoff for that fixture only.
        with self.assertRaisesRegex(ValueError, 'after the shared batch cutoff'):
            ranker.select_daily_top3(artifact, [_forecast(), _forecast()],
                                     [early, dict(late, quote_available_at='2024-03-01T17:00:00Z')])
        with self.assertRaisesRegex(ValueError, 'after the shared batch cutoff'):
            ranker.select_daily_top3(artifact, [_forecast(), _forecast(generated_at='2024-03-01T14:01:00Z')],
                                     [early, late])
        with self.assertRaisesRegex(ValueError, 'common batch cutoff'):
            ranker.select_daily_top3(artifact, [None, _forecast()],
                                     [early, dict(late, batch_cutoff_at='2024-03-01T17:00:00Z')])
        with self.assertRaisesRegex(ValueError, 'precede every kickoff'):
            ranker.select_daily_top3(artifact, [None, _forecast()],
                                     [dict(early, batch_cutoff_at='2024-03-01T16:00:00Z'), late])

    def test_timestamp_contract_rejects_unsafe_fallbacks(self):
        artifact = _constant_artifact()
        policy = _as_of('m', '2024-03-01T16:00:00Z')
        with self.assertRaisesRegex(ValueError, 'availability timestamp'):
            ranker.confidence_scores(artifact, [_forecast()], [dict(policy, available_at=None)])
        with self.assertRaisesRegex(ValueError, 'timezone required'):
            ranker.confidence_scores(artifact, [_forecast()], [dict(policy, available_at='2024-03-01T13:00:00')])
        with self.assertRaisesRegex(ValueError, 'timestamped inputs'):
            ranker.confidence_scores(artifact, [_forecast()], [_historical('m', quoted_at='2024-02-01T15:00:00Z')])
        with self.assertRaisesRegex(ValueError, 'registered batch_cutoff_at'):
            ranker.confidence_scores(artifact, [_forecast()], [dict(_historical('m'), clock_mode=ranker.AS_OF)])
        with self.assertRaisesRegex(ValueError, 'common batch cutoff and clock mode'):
            ranker.select_daily_top3(artifact, [_forecast(), _forecast()],
                                     [policy, _historical('proxy', '2024-03-02')])

    def test_invalid_ids_and_embedded_outcomes_are_rejected(self):
        artifact = _constant_artifact()
        context = _historical('m')
        for forecasts, contexts in (([_forecast(match_id='other')], [context]),
                                    ({'other': _forecast()}, [context]),
                                    ([_forecast(home_goals=2)], [context]),
                                    ([_forecast()], [dict(context, actual='1-0')]),
                                    ([_forecast()] * 2, [context, context])):
            with self.subTest(contexts=contexts), self.assertRaises(ValueError):
                ranker.confidence_scores(artifact, forecasts, contexts)
        with self.assertRaisesRegex(ValueError, 'regulation-90'):
            ranker.fit_ranker([_forecast()], [context],
                              [{'home_goals': 1, 'away_goals': 0, 'score_basis': 'after_extra_time'}])

    def test_matrix_quality_display_and_numeric_features_are_validated(self):
        artifact = _constant_artifact()
        context = _historical('m')
        for forecast in (_forecast(score_matrix=np.ones(ranker.SHAPE)),
                         _forecast(score_matrix=[[1.]]),
                         _forecast(primary='21-0', top3=None),
                         _forecast(top3=['1-0', '0-0', '1-1']),
                         _forecast(top3=['0-0', '0-0', '1-1'])):
            with self.assertRaises(ValueError):
                ranker.confidence_scores(artifact, [forecast], [context])
        for features in ({'books_disagreement': float('nan')}, {'market_agreement': 1.01}, {'team_stability': -.01}):
            with self.assertRaisesRegex(ValueError, 'invalid pregame feature'):
                ranker.confidence_scores(artifact, [_forecast()], [dict(context, **features)])


if __name__ == '__main__':
    unittest.main()
