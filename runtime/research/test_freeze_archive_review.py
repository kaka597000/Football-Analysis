"""Tests for append-only freeze archiving and post-match bucketed review."""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

RESEARCH = Path(__file__).resolve().parent
RUNTIME = RESEARCH.parent
ROOT = RUNTIME.parent
for p in (str(ROOT), str(RUNTIME)):
    if p not in sys.path:
        sys.path.insert(0, p)

from runtime.research import analysis_freeze as af
from runtime.research import freeze_archive_review as far


def _make_fixture(match_id, comp, home, away, *, hours_ahead=4):
    now = datetime.now(timezone.utc)
    return {
        'match_id': match_id,
        'competition': comp,
        'home': home,
        'away': away,
        'kickoff_at': (now + timedelta(hours=hours_ahead)).isoformat(),
        'cutoff_at': (now - timedelta(minutes=2)).isoformat(),
        'score_basis': 'regulation_90',
    }


def _make_payload(
    *,
    status='AVAILABLE',
    comp='ita.1',
    in_primary=True,
    cal_domain='in_domain_big5',
    tier='tier1_sharp_consensus',
    primary='2-1',
    top3=('2-1', '1-1', '2-0'),
    consensus_top3=('2-1', '1-1', '2-0'),
    wdl='home',
    wdl_probs=None,
    total_line=2.5,
    total_dir='over',
    hs_level='none',
    up_level='none',
    fav_side='home',
):
    if status != 'AVAILABLE':
        return {
            'status': status,
            'competition': comp,
            'in_primary_scope': in_primary,
            'calibration_domain': cal_domain,
            'market_quality_tier': tier,
            'match_alerts': {
                'status': 'UNAVAILABLE',
                'prediction_modified': False,
                'high_scoring_alert': {'status': 'UNAVAILABLE', 'level': 'none', 'triggered_signals': []},
                'upset_alert': {'status': 'UNAVAILABLE', 'level': 'none', 'triggered_signals': []},
            },
        }
    return {
        'status': 'AVAILABLE',
        'model_version': 'WCPP-SHARP-KERNEL-1',
        'competition': comp,
        'in_primary_scope': in_primary,
        'calibration_domain': cal_domain,
        'market_quality_tier': tier,
        'h2h_overround': 1.03 if tier == 'tier1_sharp_consensus' else 1.06,
        'sharp_book_count': 2 if tier == 'tier1_sharp_consensus' else 0,
        'primary': primary,
        'top3': list(top3),
        'decoupled_top3': list(top3),
        'consensus_top3': list(consensus_top3),
        'wdl': wdl,
        'wdl_probabilities': wdl_probs or {'home': 0.60, 'draw': 0.24, 'away': 0.16},
        'full_win_total': {
            'line': total_line,
            'strict_full_win_direction': total_dir,
        },
        'match_alerts': {
            'version': 'WCPP-MATCH-ALERTS-1',
            'status': 'AVAILABLE',
            'prediction_modified': False,
            'high_scoring_alert': {
                'status': 'AVAILABLE',
                'level': hs_level,
                'triggered_signals': ['HIGH_TOTAL_MASS'] if hs_level != 'none' else [],
            },
            'upset_alert': {
                'status': 'AVAILABLE' if fav_side else 'NO_CLEAR_FAVORITE',
                'level': up_level,
                'favorite_side': fav_side,
                'triggered_signals': ['SHARP_SOFT_DIVERGENCE'] if up_level != 'none' else [],
            },
        },
    }


class FreezeArchiveAndReviewTests(unittest.TestCase):
    def test_settle_asian_total_quarter_and_half_lines(self):
        self.assertEqual(far.settle_asian_total(3, 2.5, 'over'), 'win')
        self.assertEqual(far.settle_asian_total(2, 2.5, 'over'), 'loss')
        self.assertEqual(far.settle_asian_total(2, 2.5, 'under'), 'win')
        self.assertEqual(far.settle_asian_total(3, 3.0, 'over'), 'push')
        self.assertEqual(far.settle_asian_total(3, 2.75, 'over'), 'half_win')
        self.assertEqual(far.settle_asian_total(3, 2.75, 'under'), 'half_loss')
        self.assertEqual(far.settle_asian_total(2, 2.25, 'under'), 'half_win')
        self.assertEqual(far.settle_asian_total(2, 2.25, 'over'), 'half_loss')

    def test_append_only_archive_idempotent_and_rejects_tampering(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            src = tmp_path / 'src-freezes'
            repo = tmp_path / 'data-repo'
            repo.mkdir()
            subprocess.run(['git', 'init'], cwd=repo, check=True, capture_output=True)
            subprocess.run(['git', 'config', 'user.name', 'Test'], cwd=repo, check=True)
            subprocess.run(['git', 'config', 'user.email', 'test@example.com'], cwd=repo, check=True)

            fix = _make_fixture('espn:1001', 'ita.1', 'Inter', 'Roma')
            af.save(_make_payload(), fix, stage='prematch', track='sharp-consensus-kernel', root=src)
            slate = tmp_path / 'slate.json'
            slate.write_text(json.dumps({'slate': '2026-11-30', 'count': 1}), encoding='utf-8')

            receipt1 = far.archive_freezes(
                src, repo, slate_summary_path=slate, slate_id='2026-11-30-test', commit=True
            )
            self.assertEqual(receipt1['verified_count'], 1)
            self.assertEqual(receipt1['copied_count'], 1)
            self.assertEqual(receipt1['skipped_existing_count'], 0)
            self.assertIsNotNone(receipt1['commit_sha'])
            self.assertEqual(receipt1['slate_file'], 'forecasts/slates/2026-11-30-test.json')

            # Second identical run is idempotent (0 copied, 1 skipped, no empty commit).
            receipt2 = far.archive_freezes(
                src, repo, slate_summary_path=slate, slate_id='2026-11-30-test', commit=True
            )
            self.assertEqual(receipt2['copied_count'], 0)
            self.assertEqual(receipt2['skipped_existing_count'], 1)
            self.assertIsNone(receipt2['commit_sha'])

            # Tampering with archived copy causes append-only refusal.
            archived_file = repo / receipt1['copied_files'][0]
            archived_file.write_text('{"tampered": true}', encoding='utf-8')
            with self.assertRaises(FileExistsError):
                far.archive_freezes(src, repo)

    def test_archive_rejects_corrupted_source_freeze(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            src = tmp_path / 'src-freezes'
            repo = tmp_path / 'data-repo'
            repo.mkdir()
            fix = _make_fixture('espn:1002', 'esp.1', 'Sevilla', 'Betis')
            receipt = af.save(_make_payload(comp='esp.1'), fix, stage='prematch', track='sharp-consensus-kernel', root=src)
            rec_path = Path(receipt['path'])
            tampered = json.loads(rec_path.read_text(encoding='utf-8'))
            tampered['payload']['primary'] = '9-9'
            rec_path.write_text(json.dumps(tampered), encoding='utf-8')

            with self.assertRaises(ValueError):
                far.archive_freezes(src, repo)

    def test_bucketed_review_full_denominator_and_alerts(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'freezes'
            # Match 1: Big-5 primary scope, Tier 1, exact hit + strict over win, high HS alert -> 4 goals (3-1)
            f1 = _make_fixture('espn:2001', 'ita.1', 'Milan', 'Lazio')
            af.save(
                _make_payload(
                    comp='ita.1',
                    in_primary=True,
                    cal_domain='in_domain_big5',
                    tier='tier1_sharp_consensus',
                    primary='3-1',
                    top3=('3-1', '2-1', '2-0'),
                    wdl='home',
                    total_line=2.5,
                    total_dir='over',
                    hs_level='high',
                    up_level='none',
                    fav_side='home',
                ),
                f1,
                stage='prematch',
                track='sharp-consensus-kernel',
                root=root,
            )
            # Match 2: OOD non-primary, Tier 2, Top3 hit (not primary), upset alert watch -> favorite loses (1-2)
            f2 = _make_fixture('espn:2002', 'por.1', 'Benfica', 'Braga')
            af.save(
                _make_payload(
                    comp='por.1',
                    in_primary=False,
                    cal_domain='ood_transfer',
                    tier='tier2_standard',
                    primary='2-0',
                    top3=('2-0', '1-2', '1-1'),
                    wdl='home',
                    total_line=2.75,
                    total_dir='over',
                    hs_level='watch',
                    up_level='watch',
                    fav_side='home',
                ),
                f2,
                stage='prematch',
                track='sharp-consensus-kernel',
                root=root,
            )
            # Match 3: ABSTAIN (must remain in denominator and coverage!)
            f3 = _make_fixture('espn:2003', 'nor.1', 'Molde', 'Brann')
            af.save(
                _make_payload(
                    status='ABSTAIN',
                    comp='nor.1',
                    in_primary=True,
                    cal_domain='ood_transfer',
                    tier='tier2_standard',
                ),
                f3,
                stage='prematch',
                track='sharp-consensus-kernel',
                root=root,
            )
            # Match 4: Unsettled match (not in results yet)
            f4 = _make_fixture('espn:2004', 'esp.1', 'Espanyol', 'Getafe')
            af.save(
                _make_payload(
                    comp='esp.1',
                    in_primary=True,
                    cal_domain='in_domain_big5',
                    tier='tier2_standard',
                    primary='1-1',
                    top3=('1-1', '1-0', '0-0'),
                    wdl='home',
                    total_line=2.5,
                    total_dir='under',
                    hs_level='none',
                    up_level='none',
                    fav_side=None,
                ),
                f4,
                stage='prematch',
                track='sharp-consensus-kernel',
                root=root,
            )

            results_file = Path(tmp) / 'results.json'
            results_file.write_text(json.dumps([
                {'match_id': 'espn:2001', 'home_goals': 3, 'away_goals': 1, 'score_basis': 'regulation_90'},
                {'match_id': 'espn:2002', 'home_goals': 1, 'away_goals': 2, 'score_basis': 'regulation_90'},
                {'match_id': 'espn:2003', 'home_goals': 0, 'away_goals': 0, 'score_basis': 'regulation_90'},
                # Extra-time result must be ignored by normalize_result
                {'match_id': 'espn:2004', 'home_goals': 2, 'away_goals': 1, 'score_basis': 'extra_time_120'},
            ]), encoding='utf-8')

            results = far.load_results(results_file)
            self.assertNotIn('espn:2004', results)
            report = far.evaluate_freezes(root, results)
            ov = report['overall']

            self.assertEqual(ov['issued_count'], 4)
            self.assertEqual(ov['available_count'], 3)
            self.assertEqual(ov['abstained_count'], 1)
            self.assertAlmostEqual(ov['coverage'], 0.75)
            self.assertEqual(ov['settled_count'], 3)
            self.assertEqual(ov['settled_available_count'], 2)
            self.assertEqual(ov['unsettled_count'], 1)
            self.assertEqual(ov['exact_primary_hits'], 1)
            self.assertAlmostEqual(ov['exact_primary_rate'], 0.5)
            self.assertAlmostEqual(ov['exact_primary_rate_full_denominator'], 1 / 3, places=5)
            self.assertEqual(ov['top3_hits'], 2)
            self.assertEqual(ov['wdl_hits'], 1)
            self.assertEqual(ov['asian_total']['strict_full_win'], 1)
            self.assertEqual(ov['asian_total']['half_win'], 1)

            # Check bucket breakdowns
            self.assertIn('primary_scope', report['buckets']['in_primary_scope'])
            self.assertIn('open_scope_other', report['buckets']['in_primary_scope'])
            self.assertEqual(
                report['buckets']['market_quality_tier']['tier1_sharp_consensus']['exact_primary_hits'],
                1,
            )
            self.assertEqual(
                report['buckets']['high_scoring_alert']['high']['observed_outcomes']['total_ge_4_count'],
                1,
            )
            self.assertEqual(
                report['buckets']['upset_alert']['watch']['observed_outcomes']['favorite_upset_count'],
                1,
            )

            # Markdown renderer works cleanly without raising
            md = far.render_markdown(report)
            self.assertIn('WCPP-SHARP-KERNEL-1 赛后分桶复盘报告', md)
            self.assertIn('tier1_sharp_consensus', md)
            self.assertIn('未完场', md)


if __name__ == '__main__':
    unittest.main()
