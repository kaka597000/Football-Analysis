import copy
from pathlib import Path
import sys
import unittest

RUNTIME = Path(__file__).resolve().parents[1]
for path in (str(RUNTIME.parent), str(RUNTIME)):
    if path not in sys.path:
        sys.path.insert(0, path)

from runtime.research.review_market_diagnostics import market_diagnostics_markdown, review_market_diagnostics


SHADOW_BASELINE = ['2-1', '1-0', '0-1']


def _quote(match_id, line):
    return {
        'verified': True,
        'match_id': match_id,
        'line': line,
        'bookmaker': 'Pinnacle',
        'source_url': 'https://api.the-odds-api.com/v4/sports/soccer_epl/odds',
        'quoted_at': '2026-12-05T11:00:00+00:00',
    }


def _row(match_id, **changes):
    return {
        'match_id': match_id,
        'freeze_id': f'freeze-{match_id}',
        'status': 'AVAILABLE',
        'formal_kpi_eligible': True,
        'settled': True,
        'display_contract_error': None,
        'actual_total_goals': 3,
        'actual_total_ge_4': False,
        'actual_total_ge_5': False,
        'actual_margin_ge_3': False,
        'actual_favorite_upset': None,
        'favorite_side': None,
        'high_scoring_alert_level': 'none',
        'predicted_primary': '2-1',
        'underlying_model_primary': '2-1',
        'primary_probability': 0.13,
        'predicted_total_line': 2.5,
        'predicted_total_direction': 'over',
        'model_total_quote': _quote(match_id, 2.5),
        'model_full_win_total': {
            'line': 2.5,
            'strict_full_win_direction': 'over',
            'legacy_net_direction': 'over',
            'quarter_line_asymmetry_flip': False,
        },
        'exact_primary_hit': True,
        'top3_hit': True,
        'consensus_top3_hit': True,
        'wdl_hit': True,
        'wdl_brier': None,
        'wdl_log_loss': None,
        'asian_total_outcome': 'win',
        **changes,
    }


def _flip_row(match_id, strict, legacy, goals, *, line=2.75, quote_line=None, **changes):
    return _row(
        match_id,
        actual_total_goals=goals,
        model_total_quote=_quote(match_id, line if quote_line is None else quote_line),
        model_full_win_total={
            'line': line,
            'strict_full_win_direction': strict,
            'legacy_net_direction': legacy,
            'quarter_line_asymmetry_flip': True,
        },
        **changes,
    )


def _shadow_match(match_id, *, score='1-1', upset='1-1', diversified='0-0', **changes):
    row = _row(
        match_id, actual_score=score, record_sha256=f'sha-{match_id}',
        qualification={'F': {'status': 'PASS'}, 'R': {'status': 'PASS'}}, **changes,
    )
    payload = {
        'version': 'WCPP-SHARP-KERNEL-1',
        'primary': '2-1',
        'matrix': [[1 / 12] * 3 for _ in range(4)],
        'decoupled_top3': list(SHADOW_BASELINE),
        'top3': list(SHADOW_BASELINE),
        'match_alerts': {
            'shadow_top3_arms': {
                'version': 'WCPP-ALERT-TOP3-1',
                'status': 'AVAILABLE',
                'baseline_d1': list(SHADOW_BASELINE),
                'upset_hedge_top3': [*SHADOW_BASELINE[:2], upset],
                'diversified_top3': [*SHADOW_BASELINE[:2], diversified],
            },
        },
    }
    return row, {'match_id': match_id, 'record_sha256': row['record_sha256'], 'payload': payload}


def _diagnostics_for_shadow(matches):
    return review_market_diagnostics(
        [row for row, _ in matches],
        frozen_records={row['record_sha256']: freeze for row, freeze in matches},
    )


class MarketReviewDiagnosticsTests(unittest.TestCase):
    def test_hs_cohorts_keep_high_without_quote_and_unknown_in_batch(self):
        rows = [
            _row('low'),
            _row('watch', high_scoring_alert_level='watch', settled=False),
            _row('high', high_scoring_alert_level='high', formal_kpi_eligible=False,
                 model_total_quote=None, exact_primary_hit=False, wdl_hit=False),
            _row('unknown', high_scoring_alert_level='unavailable', formal_kpi_eligible=False,
                 asian_total_outcome='loss'),
            _row('abstain', high_scoring_alert_level=None, status='ABSTAIN',
                 settled=False, formal_kpi_eligible=False, model_total_quote=None),
        ]
        original = copy.deepcopy(rows)
        groups = review_market_diagnostics(rows)['high_scoring_alert']
        self.assertEqual(groups['full_batch']['batch_count'], 5)
        self.assertEqual(groups['full_batch']['settled_count'], 3)
        self.assertEqual(groups['full_batch']['all']['top1']['evaluated_count'], 3)
        self.assertEqual(groups['full_batch']['formal']['top1']['evaluated_count'], 1)
        self.assertEqual(groups['full_batch']['all']['asian_total']['evaluated_count'], 2)
        self.assertEqual(groups['full_batch']['all']['asian_total']['strict_full_win_rate'], 0.5)
        self.assertEqual(groups['low_mid']['batch_count'], 2)
        self.assertEqual(groups['low_mid']['batch_coverage'], 0.4)
        self.assertEqual(groups['low_mid']['settled_count'], 1)
        self.assertEqual(groups['low_mid']['all']['top1']['batch_coverage'], 0.2)
        self.assertEqual(groups['high']['batch_count'], 1)
        self.assertEqual(groups['high']['all']['top1']['evaluated_count'], 1)
        self.assertEqual(groups['high']['all']['top3']['rate'], 1.0)
        self.assertEqual(groups['high']['all']['wdl']['rate'], 0.0)
        self.assertEqual(groups['high']['model_quote_count'], 0)
        self.assertEqual(groups['high']['all']['asian_total']['evaluated_count'], 0)
        self.assertIsNone(groups['high']['all']['asian_total']['strict_full_win_rate'])
        self.assertEqual(groups['unknown']['batch_count'], 2)
        self.assertEqual(groups['unknown']['all']['asian_total']['evaluated_count'], 1)
        self.assertEqual(rows, original)

    def test_probability_buckets_have_fixed_boundaries_and_separate_missing_evidence(self):
        probabilities = (0.0, 0.099999, 0.10, 0.149999, 0.15, 0.199999, 0.20, 1.0)
        rows = [
            _row(str(i), primary_probability=p, settled=i != 7, formal_kpi_eligible=i != 6)
            for i, p in enumerate(probabilities)
        ]
        missing = (None, float('nan'), float('inf'), '0.18', True, -0.1, 1.1)
        rows.extend(_row(f'unknown-{i}', primary_probability=p) for i, p in enumerate(missing))
        rows.append(_row('changed-primary', predicted_primary='1-1', primary_probability=0.25))
        report = review_market_diagnostics(rows)['primary_probability']

        self.assertEqual(report['thresholds'], [0.10, 0.15, 0.20])
        groups = report['buckets']
        self.assertEqual(
            [g['batch_count'] for g in groups.values()],
            [2, 2, 2, 2, len(missing) + 1],
        )
        self.assertEqual(sum(g['batch_coverage'] for g in groups.values()), 1.0)
        highest = groups['gte_20_pct']
        self.assertEqual(highest['all']['top1']['evaluated_count'], 1)
        self.assertEqual(highest['all']['top3']['evaluated_count'], 1)
        self.assertEqual(highest['all']['wdl']['evaluated_count'], 1)
        self.assertEqual(highest['all']['asian_total']['non_push_count'], 1)
        self.assertEqual(highest['all']['asian_total']['batch_coverage'], 1 / len(rows))
        self.assertEqual(highest['formal']['top1']['evaluated_count'], 0)
        self.assertEqual(highest['formal']['top3']['evaluated_count'], 0)
        self.assertEqual(highest['formal']['wdl']['evaluated_count'], 0)
        self.assertEqual(highest['formal']['asian_total']['evaluated_count'], 0)
        self.assertEqual(groups['unknown']['all']['top1']['evaluated_count'], len(missing) + 1)

    def test_flip_pairs_same_frozen_quote_and_keeps_all_five_outcomes(self):
        rows = [
            _flip_row('display-rewrote', 'over', 'under', 4,
                      predicted_total_direction='under', predicted_total_line=3.5,
                      asian_total_outcome='loss'),
            _flip_row('informal', 'over', 'under', 4, formal_kpi_eligible=False),
            _flip_row('loss', 'under', 'over', 4),
            _flip_row('half-win', 'over', 'under', 3),
            _flip_row('half-loss', 'under', 'over', 3),
            _flip_row('push', 'over', 'under', 3, line=3.0, formal_kpi_eligible=False),
        ]
        diagnostics = review_market_diagnostics(rows)
        flip = diagnostics['quarter_line_asymmetry_flip']
        all_scope = flip['all']
        self.assertEqual(all_scope['flag_counts'], {'true': 6, 'false': 0, 'unknown': 0})
        self.assertEqual(all_scope['paired_count'], 6)
        self.assertEqual(all_scope['paired_coverage'], 1.0)
        self.assertEqual(all_scope['non_push_count'], 5)
        self.assertEqual(all_scope['strict'], {'win': 2, 'half_win': 1, 'push': 1, 'half_loss': 1, 'loss': 1})
        self.assertEqual(all_scope['legacy'], {'win': 1, 'half_win': 1, 'push': 1, 'half_loss': 1, 'loss': 2})
        self.assertEqual(all_scope['strict_full_win_rate'], 0.4)
        self.assertEqual(all_scope['legacy_full_win_rate'], 0.2)
        self.assertEqual(all_scope['net_full_wins'], 1)
        self.assertEqual(all_scope['full_win_rate_delta'], 0.2)
        self.assertEqual(flip['formal']['paired_count'], 4)
        self.assertEqual(flip['formal']['net_full_wins'], 0)
        self.assertEqual(flip['matches'][0]['strict_direction'], 'over')
        self.assertEqual(flip['matches'][0]['strict_outcome'], 'win')
        self.assertEqual(flip['matches'][0]['line'], 2.75)
        self.assertEqual(flip['matches'][0]['quote']['source_url'], rows[0]['model_total_quote']['source_url'])
        self.assertEqual(diagnostics['high_scoring_alert']['full_batch']['all']['asian_total']['evaluated_count'], 0)

    def test_flip_needs_literal_frozen_flag_and_keeps_unpaired_reasons(self):
        missing_quote = _flip_row('missing', 'over', 'under', 3)
        missing_quote.pop('model_total_quote')
        wrong_match = _flip_row('wrong-match', 'over', 'under', 3)
        wrong_match['model_total_quote']['match_id'] = 'different-match'
        false_flag = _flip_row('false-flag', 'over', 'under', 4)
        false_flag['model_full_win_total']['quarter_line_asymmetry_flip'] = False
        missing_flag = _flip_row('missing-flag', 'over', 'under', 4)
        missing_flag['model_full_win_total'].pop('quarter_line_asymmetry_flip')
        invalid_flag = _flip_row('invalid-flag', 'over', 'under', 4)
        invalid_flag['model_full_win_total']['quarter_line_asymmetry_flip'] = 1
        rows = [
            missing_quote,
            wrong_match,
            false_flag,
            missing_flag,
            invalid_flag,
            _flip_row('wrong-line', 'over', 'under', 3, quote_line=2.5),
            _flip_row('missing-side', 'over', None, 3),
            _flip_row('same-side', 'over', 'over', 3),
            _flip_row('pending', 'over', 'under', 3, settled=False),
        ]
        diagnostics = review_market_diagnostics(rows)
        flip = diagnostics['quarter_line_asymmetry_flip']['all']
        self.assertEqual(flip['flag_counts'], {'true': 6, 'false': 1, 'unknown': 2})
        self.assertEqual(flip['paired_count'], 0)
        self.assertEqual(flip['non_push_count'], 0)
        self.assertIsNone(flip['strict_full_win_rate'])
        self.assertIsNone(flip['net_full_wins'])
        self.assertEqual(flip['missing_evidence_counts'], {
            'MISSING_OR_INCONSISTENT_FROZEN_DIRECTIONS': 2,
            'MISSING_VERIFIED_MODEL_QUOTE': 2,
            'MODEL_QUOTE_LINE_MISMATCH': 1,
            'NO_CERTIFIED_REGULATION_RESULT': 1,
        })
        markdown = '\n'.join(market_diagnostics_markdown(diagnostics))
        self.assertIn('HS 低中预警与全批对照', markdown)
        self.assertIn('首选比分冻结概率分档', markdown)
        self.assertIn('大小球改边同场对照', markdown)
        self.assertIn('证据不足', markdown)
        self.assertIn('缺少经核验的 90 分钟赛果 1 场', markdown)

    def test_shadow_scores_pair_per_arm_using_identical_results_and_retain_coverage(self):
        legacy = _shadow_match('legacy')
        legacy[1]['payload']['match_alerts'].pop('shadow_top3_arms')
        pending = _shadow_match('pending', formal_kpi_eligible=False)
        pending[0]['qualification']['R']['status'] = 'PENDING'
        matches = [
            _shadow_match('gain'),
            _shadow_match('loss', score='0-1', diversified='0-1', high_scoring_alert_level='watch'),
            _shadow_match('high', diversified='1-1', high_scoring_alert_level='high', formal_kpi_eligible=False),
            _shadow_match('unknown', score='2-1', upset='0-1', diversified='0-1', high_scoring_alert_level='unavailable'),
            pending,
            legacy,
        ]
        original = copy.deepcopy(matches)
        diagnostics = _diagnostics_for_shadow(matches)
        section = diagnostics['shadow_top3_arms']
        self.assertEqual(section['version'], 'WCPP-ALERT-TOP3-1')
        self.assertEqual(matches, original)
        self.assertIsNone(section['matches'][4]['actual_score'])
        self.assertIsNone(section['matches'][4]['arms']['upset_hedge_top3']['arm_hit'])
        self.assertTrue(section['matches'][4]['arms']['upset_hedge_top3']['changed'])

        full = section['cohorts']['full_batch']
        hedge = full['all']['upset_hedge_top3']
        self.assertEqual((hedge['batch_count'], hedge['frozen_arm_count'], hedge['paired_count']), (6, 5, 4))
        self.assertEqual((hedge['baseline_hits'], hedge['baseline_rate']), (2, 0.5))
        self.assertEqual((hedge['arm_hits'], hedge['arm_rate']), (3, 0.75))
        self.assertEqual((hedge['changed_count'], hedge['gained_count'], hedge['lost_count']), (3, 2, 1))
        self.assertEqual((hedge['net_hits'], hedge['rate_delta']), (1, 0.25))
        self.assertEqual(hedge['missing_evidence_counts'], {
            'NO_FROZEN_SHADOW_ARMS': 1, 'NO_CERTIFIED_REGULATION_RESULT': 1,
        })
        diversified = full['all']['diversified_top3']
        self.assertEqual((diversified['paired_count'], diversified['changed_count']), (4, 2))
        self.assertEqual((diversified['gained_count'], diversified['lost_count'], diversified['net_hits']), (1, 0, 1))

        formal = full['formal']['upset_hedge_top3']
        self.assertEqual((formal['scope_count'], formal['paired_count']), (4, 3))
        self.assertEqual((formal['baseline_hits'], formal['arm_hits'], formal['net_hits']), (2, 2, 0))
        low_mid = section['cohorts']['low_mid']['formal']['upset_hedge_top3']
        self.assertEqual((low_mid['scope_count'], low_mid['cohort_count'], low_mid['batch_count']), (3, 4, 6))
        self.assertEqual((low_mid['scope_coverage'], low_mid['cohort_coverage'], low_mid['batch_coverage']),
                         (0.666667, 0.5, 0.333333))

        markdown = '\n'.join(market_diagnostics_markdown(diagnostics))
        self.assertIn('冻结影子三比分同场对照', markdown)
        self.assertIn('冷门对冲', markdown)
        self.assertIn('情景多样化', markdown)
        self.assertIn('+0（+0.0 个百分点）', markdown)
        self.assertIn('原冻结缺少影子方案 1 场', markdown)

    def test_a_malformed_alternative_excludes_only_its_own_pair(self):
        cases = (
            (None, 'INVALID_FROZEN_SHADOW_ARM'),
            (['2-1', '1-0'], 'INVALID_FROZEN_SHADOW_ARM'),
            (['2-1', '1-0', '1-0'], 'INVALID_FROZEN_SHADOW_ARM'),
            (['2-1', '1-0', '01-1'], 'INVALID_FROZEN_SHADOW_ARM'),
            (['2-1', '1-0', [1, 1]], 'INVALID_FROZEN_SHADOW_ARM'),
            (['1-0', '2-1', '1-1'], 'INVALID_FROZEN_SHADOW_ARM'),
            (['2-1', '3-0', '1-1'], 'FROZEN_SHADOW_ARM_CHANGED_FIRST_TWO'),
        )
        for alternative, reason in cases:
            with self.subTest(alternative=alternative):
                match = _shadow_match('match', diversified='1-1')
                match[1]['payload']['match_alerts']['shadow_top3_arms']['upset_hedge_top3'] = alternative
                diagnostics = _diagnostics_for_shadow([match])
                arms = diagnostics['shadow_top3_arms']['cohorts']['full_batch']['all']
                hedge = arms['upset_hedge_top3']
                self.assertEqual((hedge['paired_count'], hedge['cohort_count'], hedge['cohort_coverage']), (0, 1, 0.0))
                self.assertEqual(hedge['missing_evidence_counts'], {reason: 1})
                for field in ('baseline_rate', 'arm_rate', 'net_hits', 'rate_delta'):
                    self.assertIsNone(hedge[field])
                self.assertEqual(arms['diversified_top3']['net_hits'], 1)
                self.assertIn('证据不足', '\n'.join(market_diagnostics_markdown(diagnostics)))

    def test_shadow_pairs_require_the_original_d1_and_supported_frozen_version(self):
        cases = (
            ({'decoupled_top3': None}, {}, 'INVALID_FROZEN_D1'),
            ({'decoupled_top3': ['1-0', '2-1', '0-1']}, {}, 'INVALID_FROZEN_D1'),
            ({}, {'baseline_d1': ['2-1', '1-0', '1-1']}, 'FROZEN_D1_MISMATCH'),
            ({}, {'version': 'WCPP-ALERT-TOP3-2'}, 'UNSUPPORTED_SHADOW_ARMS_VERSION'),
            ({}, {'status': 'UNAVAILABLE'}, 'FROZEN_SHADOW_ARMS_UNAVAILABLE'),
            ({}, {'status': None}, 'INVALID_FROZEN_SHADOW_ARMS'),
        )
        for model_changes, arm_changes, reason in cases:
            with self.subTest(reason=reason, model_changes=model_changes):
                match = _shadow_match('match')
                payload = match[1]['payload']
                payload.update(model_changes)
                payload['match_alerts']['shadow_top3_arms'].update(arm_changes)
                arms = _diagnostics_for_shadow([match])['shadow_top3_arms']['matches'][0]['arms']
                self.assertEqual({arm['status'] for arm in arms.values()}, {reason})
                self.assertTrue(all(arm['scores'] is None for arm in arms.values()))

        match = _shadow_match('match')
        match[1]['record_sha256'] = 'different-revision'
        arms = _diagnostics_for_shadow([match])['shadow_top3_arms']['matches'][0]['arms']
        self.assertEqual({arm['status'] for arm in arms.values()}, {'NO_VERIFIED_PREMATCH_FREEZE'})

    def test_shadow_pairs_reject_incompatible_kernel_version_in_flat_and_enveloped_models(self):
        for envelope in (False, True):
            for canonical, explicit, reason in (
                (None, 'WCPP-SHARP-KERNEL-1', 'MISSING_FROZEN_SHARP_VERSION'),
                ('WCPP-SHARP-KERNEL-2', 'WCPP-SHARP-KERNEL-1', 'UNSUPPORTED_FROZEN_SHARP_VERSION'),
                ('WCPP-SHARP-KERNEL-1', 'WCPP-SHARP-KERNEL-2', 'CONFLICTING_FROZEN_SHARP_VERSION'),
            ):
                with self.subTest(envelope=envelope, reason=reason):
                    match = _shadow_match('match')
                    payload = match[1]['payload']
                    model = payload
                    if envelope:
                        model = {key: payload[key] for key in ('primary', 'decoupled_top3', 'matrix')}
                        payload['model'] = model
                    payload.pop('version')
                    payload['model_version'] = explicit
                    if canonical is not None:
                        model['version'] = canonical
                    arms = _diagnostics_for_shadow([match])['shadow_top3_arms']['matches'][0]['arms']
                    self.assertEqual({arm['status'] for arm in arms.values()}, {reason})

        match = _shadow_match('match')
        match[1]['payload']['match_id'] = 'different-match'
        arms = _diagnostics_for_shadow([match])['shadow_top3_arms']['matches'][0]['arms']
        self.assertEqual({arm['status'] for arm in arms.values()}, {'FROZEN_SHARP_MATCH_ID_MISMATCH'})

    def test_shadow_score_choices_stay_in_frozen_and_canonical_matrix_support(self):
        rectangular = [[1 / 9] * 3 for _ in range(3)]
        oversized = [[1 / 66] * 3 for _ in range(22)]
        for matrix, outside in ((oversized, '21-1'), (rectangular, '2-3'), (rectangular, '3-2')):
            with self.subTest(outside=outside):
                match = _shadow_match('match', upset=outside, diversified='1-1')
                match[1]['payload']['matrix'] = matrix
                arms = _diagnostics_for_shadow([match])['shadow_top3_arms']['matches'][0]['arms']
                self.assertEqual(arms['upset_hedge_top3']['status'], 'INVALID_FROZEN_SHADOW_ARM')
                self.assertEqual(arms['diversified_top3']['status'], 'paired')

        match = _shadow_match('match')
        payload = match[1]['payload']
        payload['matrix'] = [[1 / 6] * 3 for _ in range(2)]
        model_scores = _diagnostics_for_shadow([match])['shadow_top3_arms']['matches'][0]['arms']
        self.assertEqual({arm['status'] for arm in model_scores.values()}, {'INVALID_FROZEN_D1'})

    def test_shadow_pairs_require_a_usable_matrix_on_the_canonical_model(self):
        for matrix, reason in (
            (None, 'MISSING_FROZEN_SHARP_MATRIX'),
            ([[0.1], []], 'INVALID_FROZEN_SHARP_MATRIX'),
            ([[1.1, -0.1]], 'INVALID_FROZEN_SHARP_MATRIX'),
            ([[float('nan')]], 'INVALID_FROZEN_SHARP_MATRIX'),
            ([[float('inf')]], 'INVALID_FROZEN_SHARP_MATRIX'),
            ([[0.4, 0.4]], 'INVALID_FROZEN_SHARP_MATRIX'),
        ):
            with self.subTest(matrix=matrix):
                match = _shadow_match('match')
                payload = match[1]['payload']
                canonical = {key: payload[key] for key in ('version', 'primary', 'decoupled_top3')}
                if matrix is not None:
                    canonical['matrix'] = matrix
                payload['model'] = canonical
                diagnostics = _diagnostics_for_shadow([match])
                arms = diagnostics['shadow_top3_arms']['cohorts']['full_batch']['formal']
                for stats in arms.values():
                    self.assertEqual((stats['batch_count'], stats['paired_count']), (1, 0))
                    self.assertEqual(stats['missing_evidence_counts'], {reason: 1})
                    self.assertIsNone(stats['arm_rate'])
                if matrix is None:
                    self.assertIn('原冻结缺少模型矩阵 1 场', '\n'.join(market_diagnostics_markdown(diagnostics)))

    def test_shadow_diagnostics_render_old_reports_and_empty_cohorts(self):
        diagnostics = review_market_diagnostics([])
        stats = diagnostics['shadow_top3_arms']['cohorts']['low_mid']['formal']['diversified_top3']
        self.assertEqual((stats['scope_count'], stats['cohort_count'], stats['batch_count']), (0, 0, 0))
        for field in ('scope_coverage', 'cohort_coverage', 'batch_coverage', 'baseline_rate', 'arm_rate', 'net_hits'):
            self.assertIsNone(stats[field])
        del diagnostics['shadow_top3_arms']
        self.assertNotIn('冻结影子三比分同场对照', '\n'.join(market_diagnostics_markdown(diagnostics)))


if __name__ == '__main__':
    unittest.main()
