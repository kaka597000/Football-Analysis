import json
from unittest import TestCase

from research_program.kpi_stage1_scorecard import build_scorecard


def fixture(match_id, game_date='2026-11-01', *, home=1, away=0, line=2.5):
    return {'match_id': match_id, 'game_date': game_date, 'home_goals': home,
            'away_goals': away, 'line': line}


def picks(primary='1-0', top3=('1-0', '2-0', '0-0'), *, wdl='home', direction='over', line=2.5):
    return {'primary': primary, 'top3': top3, 'wdl': wdl, 'total_direction': direction, 'line': line}


class KPIStageOneScorecardTests(TestCase):
    def test_displayed_primary_and_ordered_backups_are_scored_independently(self):
        forecasts = {
            'primary': picks(),
            'first_backup': picks('0-0', ('0-0', '1-0', '2-0')),
            'second_backup': picks('2-0', ('2-0', '0-0', '1-0')),
            'duplicates': picks('1-0', ('1-0', '1-0', '0-0')),
            'wrong_order': picks('1-0', ('2-0', '1-0', '0-0')),
            'missing_primary': picks(None),
        }
        scorecard = build_scorecard([fixture(mid) for mid in forecasts], {'candidate': forecasts})
        outcomes = {row['match_id']: row['tracks']['candidate']['outcomes'] for row in scorecard['rows']}
        self.assertTrue(outcomes['primary']['score_top1'])
        self.assertTrue(outcomes['primary']['score_top3'])
        for backup in ('first_backup', 'second_backup'):
            self.assertFalse(outcomes[backup]['score_top1'])
            self.assertTrue(outcomes[backup]['score_top3'])
        self.assertIsNone(outcomes['missing_primary']['score_top1'])
        metrics = scorecard['tracks']['candidate']['metrics']
        primary, top3 = metrics['score_top1'], metrics['score_top3']
        self.assertEqual((primary['hits'], primary['effective_n'], primary['rate_pct']), (3, 5, 60.))
        self.assertEqual((primary['target_pct'], primary['delta_target_pp']), (20., 40.))
        self.assertEqual((top3['hits'], top3['effective_n'], top3['rate_pct']), (3, 3, 100.))
        self.assertEqual((top3['target_pct'], top3['delta_target_pp']), (40., 60.))
        self.assertEqual((top3['resolved_gate_n'], top3['resolved_gate_rate_pct']), (6, 50.))
        self.assertEqual(top3['unscorable_reasons'], {'invalid_top3': 1, 'top3_primary_mismatch': 2})
        self.assertEqual(metrics['wdl']['effective_n'], 6)
        self.assertEqual(metrics['wdl']['target_pct'], 65.)

    def test_actual_totals_keep_all_settlement_states_and_require_the_same_line(self):
        rows = [fixture('full_win', home=3), fixture('half_win', home=2, line=2.25),
                fixture('push', home=2, line=2), fixture('half_loss', home=2, line=2.25),
                fixture('full_loss', home=2), fixture('missing_odds', home=2, line=None),
                fixture('wrong_line', home=2, line=2.25), fixture('prediction_line_missing', home=2, line=2.25),
                fixture('wrong_line_at_push', home=2, line=2)]
        candidate = {
            'full_win': picks(), 'half_win': picks(direction='under', line=2.25),
            'push': picks(line=2), 'half_loss': picks(line=2.25), 'full_loss': picks(),
            'missing_odds': picks(), 'wrong_line': picks(line=2),
            'prediction_line_missing': picks(line=None), 'wrong_line_at_push': picks(line=2.25),
        }
        baseline = {row['match_id']: picks(direction='under', line=row['line']) for row in rows}
        scorecard = build_scorecard(rows, {'candidate': candidate, 'B0': baseline})
        self.assertEqual(scorecard['actual_line_issues'], {'missing_actual_line': 1})
        self.assertEqual(scorecard['common_total_pushes'], 2)
        model = scorecard['tracks']['candidate']
        self.assertEqual(model['total_settlements'], {
            'FULL_WIN': 1, 'HALF_WIN': 1, 'PUSH': 1, 'HALF_LOSS': 1, 'FULL_LOSS': 1,
        })
        total = model['metrics']['actual_ou']
        self.assertEqual((total['hits'], total['effective_n'], total['rate_pct']), (1, 4, 25.))
        self.assertEqual((total['target_pct'], total['delta_target_pp']), (70., -45.))
        self.assertEqual((total['issued'], total['whole_pushes'], total['resolved_gate_n']), (5, 1, 7))
        self.assertEqual(total['unscorable'], 4)
        self.assertEqual(total['unscorable_reasons'], {
            'missing_actual_line': 1, 'wrong_prediction_line': 2, 'missing_prediction_line': 1,
        })
        self.assertAlmostEqual(total['coverage_pct'], 400 / 9)
        self.assertEqual(model['metrics']['wdl']['effective_n'], 9)
        paired = scorecard['paired']['B0']['actual_ou']
        self.assertEqual((paired['common_n'], paired['corrected'], paired['lost'], paired['net']), (4, 1, 1, 0))

    def test_pending_invalid_and_missing_predictions_stay_in_planned_coverage(self):
        rows = [
            fixture('fallback', home=0, away=0), fixture('pending', home=None, away=0),
            fixture('no_prediction', line=None), dict(fixture('extra_time'), score_basis='extra_time'),
            fixture('invalid_result', home=True),
        ]
        forecasts = {
            'fallback': dict(picks('0-0', ('0-0', '1-0', '1-1'), wdl='draw', direction='under'),
                             effective_recipe='B0_FALLBACK'),
            'pending': picks(), 'extra_time': picks(), 'invalid_result': picks(), 'unplanned': picks(),
        }
        scorecard = build_scorecard(rows, {'candidate': forecasts, 'B0': {'fallback': forecasts['fallback']}})
        self.assertEqual((scorecard['planned'], scorecard['resolved'], scorecard['unresolved']), (5, 2, 3))
        self.assertEqual(scorecard['result_issues'], {'missing_result': 1, 'invalid_result': 1, 'non_regulation_result': 1})
        model = scorecard['tracks']['candidate']
        for metric in model['metrics'].values():
            self.assertEqual((metric['issued'], metric['effective_n'], metric['hits']), (4, 1, 1))
            self.assertEqual((metric['issued_coverage_pct'], metric['coverage_pct']), (80., 20.))
            self.assertEqual((metric['unscorable'], metric['rate_pct'], metric['resolved_gate_rate_pct']), (4, 100., 50.))
        self.assertEqual(scorecard['paired']['B0']['score_top1']['tied'], 1)
        self.assertEqual(scorecard['paired']['sharp']['score_top1']['common_n'], 0)
        self.assertIsNone(scorecard['paired']['sharp']['score_top1']['delta_pp'])
        json.dumps(scorecard, allow_nan=False)

    def test_pairing_intersects_models_and_resamples_whole_match_dates(self):
        right, wrong = picks(), picks('0-0', ('0-0', '1-1', '0-1'))
        rows = [fixture(f'gained-{i}') for i in range(5)]
        rows.extend([fixture('lost', '2026-11-02'), fixture('candidate_only', '2026-11-03'),
                     fixture('baseline_only', '2026-11-03')])
        candidate = {row['match_id']: right for row in rows if row['match_id'] != 'baseline_only'}
        baseline = {row['match_id']: wrong for row in rows if row['match_id'] != 'candidate_only'}
        candidate['lost'], baseline['lost'] = wrong, right
        forecasts = {'candidate': candidate, 'B0': baseline, 'sharp': {'lost': wrong}}
        scorecard = build_scorecard(rows, forecasts)
        paired = scorecard['paired']['B0']['score_top1']
        self.assertEqual((paired['common_n'], paired['common_coverage_pct']), (6, 75.))
        self.assertEqual((paired['candidate_hits'], paired['baseline_hits']), (5, 1))
        self.assertEqual((paired['corrected'], paired['lost'], paired['net']), (5, 1, 4))
        self.assertAlmostEqual(paired['delta_pp'], 400 / 6)
        self.assertEqual(paired['match_dates'], 2)
        self.assertEqual(paired['date_block_ci_95_pp'], [-100., 100.])
        self.assertEqual(scorecard['paired']['B0']['wdl']['tied'], 6)
        self.assertEqual(scorecard['paired']['sharp']['score_top1']['common_n'], 1)
        self.assertIsNone(scorecard['paired']['sharp']['score_top1']['date_block_ci_95_pp'])
        self.assertEqual(build_scorecard(reversed(rows), forecasts)['paired']['B0']['score_top1'], paired)

    def test_empty_cohort_has_no_rates_and_duplicate_fixture_ids_are_rejected(self):
        scorecard = build_scorecard([], {}, 'challenger', ('control',))
        self.assertEqual(scorecard['planned'], 0)
        self.assertIsNone(scorecard['tracks']['challenger']['metrics']['score_top1']['rate_pct'])
        self.assertIsNone(scorecard['paired']['control']['actual_ou']['date_block_ci_95_pp'])
        with self.assertRaisesRegex(ValueError, 'distinct nonempty match IDs'):
            build_scorecard([fixture('repeat'), fixture('repeat', '2026-11-02')], {})
        with self.assertRaisesRegex(ValueError, 'game_date'):
            build_scorecard([fixture('invalid_day', '2026-02-30')], {})
