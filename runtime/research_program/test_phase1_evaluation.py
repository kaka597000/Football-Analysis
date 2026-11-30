import json
import sys
from collections import defaultdict
from copy import deepcopy
from pathlib import Path
from unittest import TestCase

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from research_program.phase1_evaluation import RECONSTRUCTED_CUTOFF, render_report, score_panel


def fixture(mid, day='2022-01-01', *, home=1, away=0, line=2.5, competition_id='eng.1', **clock):
    return {'match_id': mid, 'game_date': day, 'home_goals': home, 'away_goals': away,
            'line': line, 'competition_id': competition_id, **clock}


def forecast(primary='1-0', top3=('1-0', '2-0', '1-1'), *, wdl='home', direction='under', line=2.5):
    return {'primary': primary, 'top3': top3, 'wdl': wdl, 'total_direction': direction, 'total_line': line}


def bundle(pick, b0=None, d1=None):
    return {'candidate': pick, 'B0': b0, 'D1': d1}


def rules(rows, per_day):
    groups = defaultdict(list)
    for row in rows:
        groups[row['game_date']].append(row['match_id'])
    return {day: {'candidate_ids': ids, 'eligible_ids': per_day[day], 'selected_ids': per_day[day][:3],
                  'eligible_for_three': len(per_day[day]) >= 3, 'clock_mode': 'HISTORICAL_DATE_PROXY',
                  'cutoff_at': None} for day, ids in groups.items()}


class PhaseOneEvaluationTests(TestCase):
    def test_total_uses_same_line_full_win_and_full_denominator(self):
        rows = [fixture('half-win', line=2.25, home=2), fixture('half-loss', line=2.75, home=3),
                fixture('full-win', line=2.25, home=3), fixture('full-loss', line=2.75, home=1),
                fixture('push', line=2, home=2), fixture('different', line=1.75),
                fixture('missing-line', line=None), fixture('pending', home=None), fixture('conflicting')]
        wrong_market = forecast(line=1.5)
        conflict = dict(forecast(), line=2.25)
        arm = [forecast(line=2.25), forecast(line=2.75), forecast(line=2.25, direction='over'),
               forecast(line=2.75, direction='over'), forecast(line=2), wrong_market,
               forecast(), forecast(), conflict]
        baseline = [forecast(line=row['line']) for row in rows]
        alias = dict(forecast(), line=2)
        alias.pop('total_line')
        baseline[4] = alias
        scores = score_panel(rows, [bundle(a, b, b) for a, b in zip(arm, baseline)], {}, draws=100)
        full = scores['full']
        total = full['tracks']['candidate']['metrics']['actual_ou']
        self.assertEqual((full['planned'], full['resolved'], full['common_total_pushes']), (9, 8, 1))
        self.assertEqual((total['hits'], total['effective_n'], total['full_n'], total['issued']), (1, 4, 8, 6))
        self.assertAlmostEqual(total['rate_pct'], 25.0)
        self.assertAlmostEqual(total['full_rate_pct'], 12.5)
        self.assertAlmostEqual(total['full_delta_target_pp'], -57.5)
        self.assertAlmostEqual(total['coverage_pct'], 400 / 9)
        self.assertEqual(full['tracks']['candidate']['total_settlements'],
                         {'FULL_WIN': 1, 'HALF_WIN': 1, 'PUSH': 1, 'HALF_LOSS': 1, 'FULL_LOSS': 1})
        self.assertEqual(total['unscorable_reasons'], {'wrong_prediction_line': 1, 'missing_actual_line': 1,
                                                     'missing_result': 1, 'conflicting_prediction_lines': 1})
        self.assertEqual(full['tracks']['B0']['total_settlements']['PUSH'], 1)
        self.assertEqual(scores['cohorts']['nonpush_quarter']['planned'], 5)
        checks = scores['certified_scope_checks']
        self.assertEqual([checks[name]['expected_n'] for name in ('full', 'big_five', 'nonpush_quarter')], [86, 45, 47])
        self.assertFalse(checks['full']['strict_settlement_aligned'])
        json.dumps(scores, allow_nan=False)

    def test_date_bootstrap_preserves_unequal_day_sizes_and_reports_both_baselines(self):
        correct = forecast()
        wrong = forecast('0-0', ('0-0', '0-1', '1-1'), wdl='draw')
        rows = [fixture(f'gain-{i}') for i in range(3)]
        rows += [fixture('loss', '2022-01-02'), fixture('missing-b0', '2022-01-03')]
        picks = [bundle(correct, wrong, correct)] * 3 + [bundle(wrong, correct, correct), bundle(correct, None, correct)]
        panel = score_panel(rows, picks, {}, seed=123)
        primary = panel['full']['paired']['B0']['score_top1']
        self.assertEqual((primary['corrected'], primary['lost'], primary['net']), (3, 1, 2))
        self.assertEqual((primary['common_n'], primary['delta_pp'], primary['match_dates']), (4, 50, 2))
        self.assertEqual(primary['date_block_ci_95_pp'], [-100.0, 100.0])
        self.assertEqual(primary['date_block_ci_95_net'], [-2.0, 6.0])
        self.assertEqual(primary['full_denominator']['n'], 5)
        self.assertEqual(primary['full_denominator']['net'], 3)
        self.assertEqual(panel['full']['paired']['D1']['score_top1']['net'], -1)
        reverse = score_panel(rows[::-1], picks[::-1], {}, seed=123)
        self.assertEqual(reverse['full']['paired'], panel['full']['paired'])

    def test_three_score_miss_bands_and_wilson_endpoints(self):
        pick = forecast('1-0', ('1-0', '3-0', '3-1'))
        rows = [fixture('gap', home=2), fixture('same-total', home=2, away=1),
                fixture('high', home=3, away=2), fixture('low', home=0), fixture('hit'), fixture('pending', home=None)]
        panel = score_panel(rows, [bundle(pick, pick, pick)] * len(rows), {}, draws=10)
        miss = panel['top3_misses']['candidate']
        self.assertEqual(miss['misses'], 4)
        self.assertEqual(miss['beyond_envelope']['rate_pct'], 50.0)
        self.assertEqual(miss['missing_total_band']['rate_pct'], 25.0)
        self.assertEqual(miss['absent_from_displayed_totals']['rate_pct'], 75.0)
        self.assertEqual(miss['same_total_wrong_split']['rate_pct'], 25.0)
        single = score_panel([fixture('single')], [bundle(pick)], {}, draws=10)
        candidate = single['full']['tracks']['candidate']['metrics']['score_top1']
        baseline = single['full']['tracks']['B0']['metrics']['score_top1']
        self.assertAlmostEqual(candidate['full_wilson_ci_95_pct'][0], 20.6549314377)
        self.assertEqual(candidate['full_wilson_ci_95_pct'][1], 100.0)
        self.assertEqual(baseline['full_wilson_ci_95_pct'][0], 0.0)
        self.assertTrue(candidate['stably_above_target'])
        self.assertIsNone(single['full']['paired']['B0']['score_top1']['date_block_ci_95_pp'])

    def test_frozen_tier_coverages_and_three_match_day_denominators(self):
        a, b, c = '2022-01-01', '2022-01-02', '2022-01-04'
        rows = [fixture(mid, a) for mid in ('one', 'two', 'three', 'four')]
        rows += [fixture('five', b), fixture('six', b), fixture('no-rank', c)]
        rank = {a: ['two', 'three', 'one', 'four'], b: ['five', 'six'], c: []}
        receipt = rules(rows, rank)
        tiers = {100: [row['match_id'] for row in rows], 50: ['two', 'five', 'three', 'one'],
                 'top_30': ['two', 'five', 'three'], '20%': ['two'],
                 'selected_three': ['two', 'three', 'one', 'five', 'six']}
        right = forecast()
        wrong = forecast('0-0', ('0-0', '0-1', '1-1'))
        picks = [bundle(right, wrong, right)] * 6 + [bundle(None)]
        threshold = {'top_50': {'score': .431, 'match_id': 'select-original', 'selected_n': 172}}
        panel = score_panel(rows, picks, tiers, selection_rule=receipt, tier_thresholds=threshold, draws=100)
        tier50 = panel['tiers']['50']
        self.assertEqual((tier50['planned'], tier50['nominal_pct']), (4, 50))
        self.assertAlmostEqual(tier50['cohort_coverage_pct'], 400 / 7)
        self.assertEqual(tier50['threshold']['selected_n'], 172)
        daily = panel['selection']['by_tier']['selected_three']
        self.assertEqual((daily['days_with_three'], daily['all_days'], daily['calendar_days']), (1, 3, 4))
        self.assertEqual(daily['selected_ids_by_date'], {a: ['two', 'three', 'one'], b: ['five', 'six'], c: []})
        metrics = daily['tracks']['candidate']['metrics']['score_top1']
        self.assertEqual(daily['per_match']['tracks']['candidate']['metrics']['score_top1']['hits'], 5)
        self.assertEqual(metrics['three_match_days']['rate_pct'], 100.0)
        self.assertAlmostEqual(metrics['all_days']['rate_pct'], 100 / 3)
        self.assertEqual(metrics['calendar_days']['rate_pct'], 25.0)
        self.assertEqual(daily['tracks']['B0']['metrics']['score_top1']['all_days']['hits'], 0)
        self.assertEqual(panel['selection']['by_tier']['30']['days_with_three'], 0)
        self.assertTrue(panel['selection']['rule']['structure_verified'])
        altered = deepcopy(receipt)
        altered[a]['selected_ids'] = ['two', 'three', 'four']
        with self.assertRaisesRegex(ValueError, 'first three'):
            score_panel(rows, picks, tiers, selection_rule=altered, draws=10)
        wrong_prefix = dict(tiers)
        wrong_prefix['20%'] = ['three']
        with self.assertRaisesRegex(ValueError, 'prefix'):
            score_panel(rows, picks, wrong_prefix, selection_rule=receipt, draws=10)

    def test_certified_selection_with_missing_or_reconstructed_cutoff(self):
        day = '2022-01-02'
        rows = [fixture(mid, day, kickoff_at=f'2022-01-01T{hour}:00:00Z', available_at=available)
                for mid, hour, available in (('a', 16, '2022-01-01T15:00:00Z'),
                                             ('b', 18, '2022-01-01T15:30:00Z'),
                                             ('c', 20, '2022-01-01T19:00:00Z'))]
        pick = forecast()
        picks = [bundle(pick, pick, pick)] * 3
        no_cutoff = score_panel(rows, picks, {'100': ['a', 'b', 'c'], '50': ['a', 'c']},
                                require_common_cutoff=True, draws=10)
        self.assertEqual(no_cutoff['tiers']['50']['planned'], 2)
        self.assertEqual(no_cutoff['tiers']['selected_three']['planned'], 0)
        self.assertEqual(no_cutoff['selection']['rule']['clock_modes'], {'NO_COMMON_CUTOFF': 1})
        no_daily = no_cutoff['selection']['by_tier']['selected_three']
        self.assertEqual((no_daily['days_with_three'], no_daily['all_days'], no_daily['calendar_days']), (0, 1, 1))
        self.assertIsNone(no_daily['tracks']['candidate']['metrics']['score_top1']['three_match_days']['rate_pct'])

        receipt = rules(rows, {day: ['a', 'b']})
        receipt[day].update(clock_mode='AS_OF', cutoff_at='2022-01-01T15:59:59.999999Z',
                            cutoff_basis=RECONSTRUCTED_CUTOFF)
        panel = score_panel(rows, picks, {'50': ['a', 'c']}, selection_rule=receipt, require_common_cutoff=True,
                            draws=10)
        self.assertEqual(panel['tiers']['selected_three']['match_ids'], ['a', 'b'])
        self.assertEqual(panel['selection']['by_tier']['50']['selected_ids_by_date'], {day: ['a']})
        self.assertEqual(panel['selection']['rule']['reconstructed_cutoff_days'], 1)
        self.assertEqual(panel['selection']['rule']['as_of_verified_days'], 1)
        self.assertTrue(panel['certified_scope_checks']['full']['strict_settlement_aligned'])
        late = deepcopy(receipt)
        late[day].update(eligible_ids=['a', 'b', 'c'], selected_ids=['a', 'b', 'c'], eligible_for_three=True)
        with self.assertRaisesRegex(ValueError, 'incompatible'):
            score_panel(rows, picks, {}, selection_rule=late, require_common_cutoff=True, draws=10)
        incomplete_clock = [dict(row, available_at=None) for row in rows]
        with self.assertRaisesRegex(ValueError, 'eligible quote timestamps'):
            score_panel(incomplete_clock, picks, {}, selection_rule=receipt, require_common_cutoff=True, draws=10)

    def test_panel_contract_and_report_labels(self):
        row = fixture('only', competition_id='usa.1')
        pick = forecast()
        with self.assertRaisesRegex(ValueError, 'one-to-one'):
            score_panel([row], [], {})
        with self.assertRaisesRegex(ValueError, 'distinct'):
            score_panel([row, row], [bundle(pick), bundle(pick)], {})
        with self.assertRaisesRegex(ValueError, 'complete panel'):
            score_panel([row], [bundle(pick)], {'100': []})
        with self.assertRaisesRegex(ValueError, 'match_id'):
            score_panel([row], [bundle(dict(pick, match_id='other'))], {})
        panel = score_panel([row], [bundle(pick)], {}, draws=10)
        empty = score_panel([], [], {}, draws=10)
        self.assertEqual(empty['full']['planned'], 0)
        self.assertIsNone(empty['full']['tracks']['candidate']['metrics']['score_top1']['full_wilson_ci_95_pct'])
        inputs = {'select': panel, 'increment': empty, 'certified': panel}
        report = render_report(inputs, generated_at='2022-01-01T22:30:00Z')
        for text in ('北京时间 2022-01-02 06:30:00', '选择段（开发诊断）', '增量样本', '认证回放',
                     '非走盘四分之一盘口', '候选 − B0', '候选 − D1', 'Wilson', '70.2%', '复算口径'):
            self.assertIn(text, report)
        saved = json.loads(json.dumps(inputs, sort_keys=True, allow_nan=False))
        self.assertEqual(render_report(saved, generated_at='2022-01-01T22:30:00Z'), report)
