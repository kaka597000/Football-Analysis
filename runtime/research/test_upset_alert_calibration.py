import unittest
from datetime import date, datetime, timedelta

from scripts.audit_upset_alert_calibration import observation, report


def archive_item(match_id, kickoff_day=6, *, revision=1, total_mean=2.9, divergence=None, drift=None):
    kickoff = datetime.fromisoformat(f'2026-12-{kickoff_day:02d}T00:30:00+08:00')
    return {
        'scope_hash': match_id, 'filename': f'{revision:06d}.json',
        'record': {
            'match_id': match_id, 'freeze_id': f'{match_id}-v{revision:06d}',
            'record_sha256': 'f' * 64, 'revision': revision,
            'evaluation_slot': 'FIRST_PREMATCH' if revision == 1 else 'SEPARATE_REVISION_OR_STAGE',
            'recorded_at': (kickoff - timedelta(minutes=90)).isoformat(),
            'fixture': {
                'match_id': match_id, 'home': 'Home FC', 'away': 'Away FC',
                'competition': 'ita.1', 'stage': 'regular_season', 'score_basis': 'regulation_90',
                'cutoff_at': (kickoff - timedelta(hours=2)).isoformat(), 'kickoff_at': kickoff.isoformat(),
            },
            'payload': {
                'match_alerts': {
                    'version': 'WCPP-MATCH-ALERTS-1', 'high_scoring_alert': {'level': 'none'},
                    'upset_alert': {
                        'status': 'AVAILABLE', 'level': 'none', 'triggered_signals': [],
                        'favorite_side': 'home', 'favorite_win_probability': 0.60, 'upset_probability': 0.40,
                        'signals_detail': {
                            'total_mean': total_mean, 'favorite_drift_change': drift,
                            'sharp_favorite_prob': .55 if divergence is not None else None,
                            'soft_favorite_prob': .55 - divergence if divergence is not None else None,
                            'sharp_soft_divergence': divergence,
                        },
                    },
                },
            },
        },
    }


class UpsetAlertCalibrationTest(unittest.TestCase):
    def test_first_freeze_is_required_and_unique(self):
        first = observation(archive_item('match'))
        revision = observation(archive_item('match', revision=2))
        for rows in ([first, first], [revision], [dict(first, evaluation_slot='SEPARATE_REVISION_OR_STAGE')],
                     [first, dict(revision, evaluation_slot='FIRST_PREMATCH')]):
            with self.subTest(rows=rows), self.assertRaisesRegex(ValueError, 'exactly one marked first'):
                report('data-commit', rows, date(2026, 12, 7))

    def test_coverage_distinguishes_zero_missing_and_kickoff_period(self):
        zero = observation(archive_item('zero', divergence=0.0, drift=0.0))
        missing = observation(archive_item('missing'))
        late = observation(archive_item('late', kickoff_day=7, total_mean=2.60))
        late_revision = observation(archive_item('late', kickoff_day=7, revision=2, total_mean=2.80))

        audit = report('data-commit', [zero, missing, late, late_revision], date(2026, 12, 7))
        self.assertEqual(audit['archive_counts'], {'prematch_freezes': 4, 'first_fixtures': 3, 'revisions': 1})
        periods = audit['big5_regular_by_period']
        earlier = periods['earlier']['combined']
        for key in ('sharp_soft_divergence', 'frozen_v1_favorite_drift'):
            self.assertEqual(earlier[key]['observed'], 1)
            self.assertEqual(earlier[key]['missing'], 1)
            self.assertEqual(earlier[key]['quantiles']['p50'], 0.0)
        self.assertTrue(late['recorded_at'].startswith('2026-12-06'))
        self.assertEqual(periods['later']['combined']['candidate_levels'], {'watch': 1})
        self.assertEqual(audit['revisions'][0]['candidate_level'], 'none')

    def test_unrelated_fields_do_not_enter_observation(self):
        item = archive_item('match', divergence=-.015)
        expected = observation(item)
        item['record']['result'] = object()
        item['record']['payload']['settlement'] = object()
        self.assertEqual(observation(item), expected)
        self.assertEqual(expected['candidate_signals'], ['SHARP_SOFT_DIVERGENCE'])


if __name__ == '__main__':
    unittest.main()
