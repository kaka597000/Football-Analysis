import copy
from pathlib import Path
import sys
import unittest

RUNTIME = Path(__file__).resolve().parents[1]
for path in (str(RUNTIME.parent), str(RUNTIME)):
    if path not in sys.path:
        sys.path.insert(0, path)

from runtime.research.review_market_diagnostics import market_diagnostics_markdown, review_market_diagnostics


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


if __name__ == '__main__':
    unittest.main()
