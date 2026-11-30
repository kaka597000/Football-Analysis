import unittest
from unittest.mock import patch

import numpy as np

from research_program import kpi_score_candidate as model
from research_program.kpi_validation import xg_coverage


def artifact(recipe, **config):
    result = {'version': model.VERSION, 'selected_recipe': recipe, 'form_goals': 'goals',
              'built_at': '2026-08-01T00:00:00Z', 'selection_end': '2026-05-20',
              'tilt': np.zeros((4, 25)).tolist(), **config}
    if result.get('use_xg', True):
        result['form_xg'] = 'xg'
    result['artifact_sha256'] = model.artifact_identity(result)
    return result


def fixture(away_xg=None):
    target = {'cohort': 'eng.1', 'stage': 'regular', 'score_basis': 'regulation_90', 'match_id': 'next',
              'cutoff_at': '2026-11-30T17:00:00Z', 'kickoff_at': '2026-11-30T18:00:00Z',
              'home': 'A', 'away': 'B', 'neutral': False, 'total_quote': {'line': 2.5}}
    form = {'cohort': target['cohort'], 'match_id': target['match_id']}
    for side, pair in [('home', 0.), ('away', away_xg)]:
        row = {'id': 'previous-' + side, 'cohort': target['cohort'], 'score_basis': 'regulation_90',
               'kickoff_at': '2026-11-22T14:00:00Z', 'observed_at': '2026-11-22T18:00:00Z',
               'source_url': 'https://example.org/match', 'source_sha256': 'a' * 64,
               'gf': 1, 'ga': 0, 'xgf': pair, 'xga': pair}
        form[side] = {'team_id': target[side], 'matches': [row]}
    target['recent_league_form'] = form
    return target


MARKET = {'status': 'AVAILABLE', 'quote_snapshot': {'h2h': {'prices': {'home': 2., 'draw': 3.2, 'away': 4.}},
          'total': {'prices': {'over': 1.9, 'under': 1.9}, 'line': 2.5}}}


class ForwardCoverageTest(unittest.TestCase):
    def evaluate(self, fitted, target, market=MARKET):
        with patch.object(model, 'market_forecast', return_value=market), \
                patch.object(model, 'expected_form', return_value=np.array([[1.4, 1.1]])) as forecast:
            result = model.predict(fitted, target)
        return result, forecast

    def test_legacy_xg_recipe_reports_actual_forecast_and_real_zero(self):
        missing, estimator = self.evaluate(artifact('form_xg'), fixture())
        self.assertEqual(estimator.call_args.args[0], 'goals')
        self.assertEqual(missing['effective_recipe'], 'form_goals')
        self.assertFalse(missing['feature_triggered'])
        self.assertEqual(missing['fallback_reason'], 'missing_paired_prior_xg')
        present, estimator = self.evaluate(artifact('form_xg'), fixture(0.))
        self.assertEqual(estimator.call_args.args[0], 'xg')
        self.assertTrue(present['feature_triggered'])
        self.assertIsNone(present['fallback_reason'])
        self.assertEqual(present['prior_window']['away']['xg_pairs'], 1)

    def test_blend_discloses_goals_substitution_and_market_only_is_inactive(self):
        blend, _ = self.evaluate(artifact('blend_25'), fixture())
        self.assertEqual((blend['effective_recipe'], blend['form_component']), ('blend_25', 'form_goals'))
        self.assertFalse(blend['feature_triggered'])
        market, estimator = self.evaluate(artifact('market'), fixture(1.5))
        estimator.assert_not_called()
        self.assertFalse(market['feature_triggered'])
        self.assertFalse(market['fallback_reasons'])

    def test_goals_only_artifact_handles_missing_quotes_without_xg_booster(self):
        result, estimator = self.evaluate(artifact('market', use_xg=False), fixture(1.), {'status': 'ABSTAIN'})
        self.assertEqual(estimator.call_args.args[0], 'goals')
        self.assertEqual(result['form_component'], 'form_goals')
        self.assertEqual(result['fallback_reasons'], ['missing_verified_market'])
        self.assertFalse(result['feature_triggered'])

    def test_independent_xg_source_must_have_its_own_observation_clock(self):
        target = fixture(.25)
        entry = target['recent_league_form']['away']['matches'][0]
        entry.update(xg_source_url='https://example.org/shots', xg_source_sha256='b' * 64)
        for clock in (None, '2026-11-30T17:01:00Z'):
            with self.subTest(clock=clock), self.assertRaisesRegex(ValueError, 'cutoff'):
                entry['xg_observed_at'] = clock
                self.evaluate(artifact('form_xg'), target)
        entry['xg_observed_at'] = target['cutoff_at']
        result, _ = self.evaluate(artifact('form_xg'), target)
        self.assertTrue(result['feature_triggered'])

    def test_rates_do_not_count_missing_historical_proof_as_zero(self):
        yes, _ = self.evaluate(artifact('form_xg'), fixture(1.))
        no, _ = self.evaluate(artifact('form_xg'), fixture())
        report = xg_coverage([yes, no])
        self.assertEqual(report['feature_triggered_fraction'], .5)
        self.assertEqual(report['fallback_reasons']['missing_paired_prior_xg']['fraction_of_all'], .5)
        partial = xg_coverage([yes, no, {}])
        self.assertEqual(partial['unrecorded_matches'], 1)
        self.assertIsNone(partial['feature_triggered_fraction'])


if __name__ == '__main__':
    unittest.main()
