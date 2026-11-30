from contextlib import redirect_stdout
from datetime import date, timedelta
from io import StringIO
import gzip
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import numpy as np

import train_kpi_candidate as training
import train_market_score_ranker as ranker_training
from research_program import kpi_score_candidate as model


def fixture(match_id, game_date, season='1920', *, xg=None, market=False, cohort='eng.1'):
    row = {'match_id': match_id, 'cohort': cohort, 'game_date': game_date, 'season': season,
           'historical_proxy': True, 'stage': 'regular', 'score_basis': 'regulation_90',
           'home': 'alpha', 'away': 'beta', 'home_goals': 2, 'away_goals': 1,
           'xg_understat': xg}
    if market:
        row['market'] = {'h2h': {'home': 2.1, 'draw': 3.4, 'away': 3.8},
                         'total': {'line': 2.5, 'over': 1.9, 'under': 2.0}}
    return row


class TrainingPreflightTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.data = Path(tmp.name) / 'data.jsonl'
        self.protocol = Path(tmp.name) / 'protocol.json'
        self.protocol.write_text('{}\n')
        self.out = Path(tmp.name) / 'training'

    def write_rows(self, rows, *, other_league=False):
        cohort = 'fra.1' if other_league else 'eng.1'
        future_splits = [fixture('selection', '2024-08-01', '2425', market=True),
                         fixture('holdout', '2025-08-01', '2526', market=True),
                         fixture('final', '2026-08-01', '2627', market=True)]
        for row in future_splits:
            row['cohort'] = cohort
        self.data.write_text(''.join(json.dumps(row) + '\n' for row in rows + future_splits))

    def test_valid_zero_and_only_complete_finite_nonnegative_pairs(self):
        base = date(2019, 8, 10)
        values = [(0., 0.), (None, 0.), (float('nan'), 1.), (1., float('inf')),
                  (-.25, 1.), (True, 1.)]
        games = [fixture(str(i), (base - timedelta(days=i + 1)).isoformat(),
                         xg={'home': xgf, 'away': xga})
                 for i, (xgf, xga) in enumerate(values)]
        summary = training.prior_form(list(reversed(games)), base, None, 'alpha')
        self.assertEqual(summary['xg_n'], 1)
        self.assertEqual((summary['raw_xgf'], summary['raw_xga']), (0., 0.))
        self.assertEqual(summary['n'], 6)

    def test_provider_pairs_are_validated_before_fallback(self):
        invalid = {'xg_understat': {'home': 0}, 'xg': {'away': 0}}
        self.assertIsNone(training.historical_xg_pair(invalid))
        invalid['xg'] = {'home': .5, 'away': 0}
        self.assertEqual(training.historical_xg_pair(invalid), (.5, 0))
        invalid['xg_understat']['away'] = 0
        self.assertEqual(training.historical_xg_pair(invalid), (0, 0))

    def test_source_availability_is_checked_against_explicit_cutoff(self):
        first = fixture('first', '2019-08-09',
                        xg={'home': 0., 'away': 0., 'data_available_at': '2019-08-10T19:00:00Z'})
        second = dict(fixture('second', '2019-08-10'),
                      cutoff_at='2019-08-10T18:00:00Z', kickoff_at='2019-08-10T20:00:00Z')
        third = fixture('third', '2019-08-11')
        self.write_rows([first, second, third])
        examples, _ = training.read_examples(self.data)
        self.assertEqual([min(x[:, training.OWN_XG_COUNT]) for _, _, _, x in examples[:3]], [0., 0., 1.])

    def test_same_day_and_target_outcomes_cannot_contribute_to_pre_match_features(self):
        self.write_rows([fixture('first', '2019-08-09', xg={'home': 0., 'away': 0.}),
                         fixture('same-day', '2019-08-09', xg={'home': 2., 'away': .1}),
                         fixture('next-day', '2019-08-10', xg={'home': float('inf'), 'away': 0.}),
                         fixture('other-league', '2019-08-10', cohort='fra.1')])
        examples, _ = training.read_examples(self.data)
        counts = {r['match_id']: tuple(x[:, training.OWN_XG_COUNT]) for r, _, _, x in examples}
        self.assertEqual(counts['first'], (0., 0.))
        self.assertEqual(counts['same-day'], (0., 0.))
        self.assertEqual(counts['next-day'], (2., 2.))
        self.assertEqual(counts['other-league'], (0., 0.))
        fit = training.xg_training_preflight(examples, True)['splits']['fit']
        self.assertEqual(fit['both_teams_prior_xg_matches'], 1)
        self.assertEqual(fit['same_match_xg_pairs_postmatch_only'], 2)

    def test_threshold_is_strict_and_includes_unpriced_training_rows(self):
        self.write_rows([fixture('unpriced', '2019-08-09', xg={'home': 0., 'away': 0.}),
                         fixture('priced', '2019-08-10', market=True)])
        stdout = StringIO()
        with redirect_stdout(stdout), patch.object(training, 'means_fit') as fit:
            with self.assertRaisesRegex(ValueError, 'strictly greater than 50%.*1/2'):
                training.train(self.data, self.out, self.protocol, 1, use_xg=True)
            fit.assert_not_called()
        self.assertFalse(self.out.exists())
        preflight = json.loads(stdout.getvalue())['xg_training_preflight']
        self.assertEqual(preflight['status'], 'INSUFFICIENT_PRIOR_XG_COVERAGE')
        self.assertEqual(preflight['splits']['fit']['prior_xg_coverage'], .5)

    def test_preflight_passes_above_threshold_and_reports_all_partitions(self):
        self.write_rows([fixture('first', '2019-08-09', xg={'home': 0., 'away': 0.}),
                         fixture('second', '2019-08-10', market=True),
                         fixture('third', '2019-08-11', market=True)])
        with redirect_stdout(StringIO()), patch.object(training, 'means_fit') as fit:
            preflight = training.train(self.data, self.out, self.protocol, 1, preflight_only=True)
            fit.assert_not_called()
        self.assertFalse(self.out.exists())
        self.assertEqual(preflight['status'], 'PASSED')
        self.assertEqual(set(preflight['splits']), set(training.SEASONS))
        self.assertEqual(preflight['splits']['fit']['prior_xg_coverage'], 2/3)
        self.assertFalse(preflight['historical_asof_certified'])

    def test_compressed_input_works_with_preflight(self):
        self.write_rows([fixture('first', '2019-08-09', xg={'home': 0., 'away': 0.}),
                         fixture('second', '2019-08-10'), fixture('third', '2019-08-11')])
        compressed = self.data.with_suffix('.jsonl.gz')
        compressed.write_bytes(gzip.compress(self.data.read_bytes()))
        with redirect_stdout(StringIO()):
            result = training.train(compressed, self.out, None, 1, preflight_only=True)
        self.assertEqual(result['source_data_sha256'], training.signature(compressed))
        self.assertEqual(result['gated_fit']['both_teams_prior_xg_matches'], 2)

    def test_missing_market_schema_fails_before_any_fit(self):
        self.write_rows([fixture('fit', '2019-08-09')])
        stdout = StringIO()
        with redirect_stdout(stdout), patch.object(training, 'means_fit') as fit:
            with self.assertRaisesRegex(ValueError, 'normalized market input.*fit'):
                training.train(self.data, self.out, self.protocol, 1, use_xg=False)
            fit.assert_not_called()
        report = json.loads(stdout.getvalue().splitlines()[1])['training_input_preflight']
        self.assertEqual(report['status'], 'MISSING_MARKET_PARTITIONS')
        self.assertEqual(report['missing_partitions'], ['fit'])
        self.assertFalse(self.out.exists())

    def test_coverage_requires_both_teams_within_the_six_match_window(self):
        start = date(2019, 8, 9)
        fixtures = [fixture(str(i), (start + timedelta(days=i)).isoformat()) for i in range(9)]
        fixtures[0]['xg_understat'] = {'home': 0, 'away': 0}
        fixtures[1]['away'] = 'new-opponent'
        self.write_rows(fixtures)
        examples, _ = training.read_examples(self.data)
        coverage = training.bilateral_prior_xg(np.stack([r[3] for r in examples]))
        self.assertEqual(coverage[:9].tolist(), [False, False, True, True, True, True, True, False, False])

    def test_goals_only_fit_produces_no_xg_arm_on_unsupported_data(self):
        self.write_rows([fixture('fit', '2019-08-09', market=True)])
        with redirect_stdout(StringIO()):
            training.train(self.data, self.out, self.protocol, 1, use_xg=False)
        artifact = json.loads((self.out / 'artifact.json').read_text())
        report = json.loads((self.out / 'evaluation.json').read_text())
        self.assertFalse(artifact['use_xg'])
        self.assertNotIn('form_xg', artifact)
        self.assertNotIn('blend_25', report['selection'])
        self.assertIn(artifact['selected_recipe'], ('market', 'market_tilt', 'form_goals'))
        self.assertEqual(artifact['xg_training_preflight']['status'], 'NOT_REQUIRED')
        self.assertEqual(artifact['artifact_sha256'], model.artifact_identity(artifact))

    def test_all_fallback_selection_does_not_select_an_xg_comparison(self):
        self.write_rows([fixture('first', '2019-08-09', xg={'home': 1., 'away': 0.}, market=True),
                         fixture('second', '2019-08-10', market=True),
                         fixture('third', '2019-08-11', market=True)], other_league=True)
        with redirect_stdout(StringIO()):
            training.train(self.data, self.out, self.protocol, 1)
        artifact = json.loads((self.out / 'artifact.json').read_text())
        report = json.loads((self.out / 'evaluation.json').read_text())
        self.assertIn('form_xg', artifact)
        self.assertEqual(report['xg_evaluation']['select'],
                         {'status': 'FALLBACK_ONLY', 'priced_matches': 1,
                          'form_xg_matches': 0, 'form_goals_fallback_matches': 1,
                          'fallback_reasons': {'insufficient_prior_matches': {'matches': 1, 'fraction_of_population': 1.}}})
        self.assertFalse(set(training.XG_RECIPES) & report['selection'].keys())
        evaluation = report['checks']['final']['all_trials']
        self.assertEqual(evaluation['form_goals'], evaluation['form_xg'])
        comparison = json.loads((self.out / 'final-predictions.jsonl').read_text())['forecast']
        self.assertFalse(comparison['form_xg']['feature_triggered'])
        self.assertEqual(comparison['form_xg']['form_component'], 'form_goals')
        self.assertEqual(comparison['form_xg']['fallback_reason'], 'missing_paired_prior_xg')
        self.assertFalse(comparison['market']['feature_triggered'])
        self.assertIsNone(comparison['market']['fallback_reason'])

    def test_market_ranker_gate_uses_its_actual_priced_fit_population(self):
        self.write_rows([fixture('first-priced', '2019-08-09', xg={'home': 1., 'away': 0.}, market=True),
                         fixture('second', '2019-08-10'), fixture('third', '2019-08-11')])
        stdout = StringIO()
        with redirect_stdout(stdout), patch.object(ranker_training, 'fit') as fit:
            with self.assertRaisesRegex(ValueError, 'strictly greater than 50%.*0/1'):
                ranker_training.train(self.data, self.protocol, self.out, jobs=1)
            fit.assert_not_called()
        self.assertFalse(self.out.exists())
        preflight = json.loads(stdout.getvalue())['xg_training_preflight']
        self.assertEqual(preflight['gate_population'], 'PRICED_FIT_FIXTURES')
        self.assertEqual(preflight['gated_fit']['prior_xg_coverage'], 0.)
        self.assertEqual(preflight['splits']['fit']['prior_xg_coverage'], 2/3)


if __name__ == '__main__':
    unittest.main()
