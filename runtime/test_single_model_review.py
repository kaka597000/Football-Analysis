"""Tests for single-model freeze readback, TOP3 selection verification, and bucketed review."""
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

RUNTIME = Path(__file__).resolve().parent
ROOT = RUNTIME.parent
for _p in (str(ROOT), str(RUNTIME)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from prediction_service import run as run_prediction
from research.analysis_freeze import DEFAULT_TRACK, LEGACY_ARCHIVE_TAG, load_verified, save
from single_model_review import review_batch, review_top3_selections


def _make_live_fixture(
    match_id,
    competition,
    home,
    away,
    *,
    books,
    line=2.5,
    primary_book='Pinnacle',
    over_odds=1.92,
    under_odds=1.96,
):
    now = datetime.now(timezone.utc)
    cutoff = (now - timedelta(minutes=2)).isoformat()
    quoted = (now - timedelta(minutes=10)).isoformat()
    kickoff = (now + timedelta(hours=3)).isoformat()
    sha = hashlib.sha256(f'{match_id}-{primary_book}'.encode()).hexdigest()
    snaps = []
    for bk, h2h_odds, tot_odds in books:
        snaps.append({
            'match_id': match_id,
            'provider_match_id': f'evt-{match_id}',
            'bookmaker': bk,
            'market': '1x2',
            'period': 'regulation_90',
            'line': None,
            'decimal_odds': h2h_odds,
            'quoted_at': quoted,
            'query_time': cutoff,
            'source_url': 'https://api.the-odds-api.com/v4/sports/soccer_epl/odds',
            'source_sha256': sha,
        })
        if tot_odds is not None:
            snaps.append({
                'match_id': match_id,
                'provider_match_id': f'evt-{match_id}',
                'bookmaker': bk,
                'market': 'totals',
                'period': 'regulation_90',
                'line': line,
                'decimal_odds': tot_odds,
                'quoted_at': quoted,
                'query_time': cutoff,
                'source_url': 'https://api.the-odds-api.com/v4/sports/soccer_epl/odds',
                'source_sha256': sha,
            })
    return {
        'match_id': match_id,
        'competition': competition,
        'cohort': competition,
        'stage': 'regular',
        'home': home,
        'away': away,
        'score_basis': 'regulation_90',
        'kickoff_at': kickoff,
        'cutoff_at': cutoff,
        'total_quote': {
            'verified': True,
            'match_id': match_id,
            'provider_match_id': f'evt-{match_id}',
            'bookmaker': primary_book,
            'market': 'asian_total',
            'line': line,
            'over_odds': over_odds,
            'under_odds': under_odds,
            'quoted_at': quoted,
            'query_time': cutoff,
            'source_url': 'https://api.the-odds-api.com/v4/sports/soccer_epl/odds',
            'source_sha256': sha,
        },
        'market_snapshots': snaps,
    }


class SingleModelReviewTests(unittest.TestCase):
    def test_end_to_end_single_model_freeze_top3_and_bucketed_review_with_push_denominator(self):
        with tempfile.TemporaryDirectory() as tmp:
            freeze_root = Path(tmp) / 'freezes'
            # Match 1: Big-5 primary scope + Tier 1 sharp consensus (Pinnacle + Betfair Exchange) on line 3.0
            f1 = _make_live_fixture(
                'espn:9001', 'eng.1', 'Arsenal', 'Brentford',
                line=3.0, primary_book='Pinnacle', over_odds=2.05, under_odds=1.85,
                books=[
                    ('Pinnacle', {'home': 1.55, 'draw': 4.30, 'away': 6.40}, {'over': 2.05, 'under': 1.85}),
                    ('Betfair Exchange', {'home': 1.57, 'draw': 4.35, 'away': 6.50}, {'over': 2.06, 'under': 1.84}),
                ],
            )
            out1 = run_prediction(f1)
            self.assertEqual(out1['market_quality_tier'], 'tier1_sharp_consensus')
            self.assertTrue(out1['in_primary_scope'])
            self.assertEqual(out1['calibration_domain'], 'in_domain_big5')
            ref1 = save(out1, f1, stage='prematch', track=DEFAULT_TRACK, root=freeze_root)

            # Match 2: Open-scope OOD transfer + Tier 2 standard (single DraftKings book) on line 2.5
            f2 = _make_live_fixture(
                'espn:9002', 'por.1', 'Benfica', 'Famalicao',
                line=2.5, primary_book='DraftKings', over_odds=1.85, under_odds=1.95,
                books=[
                    ('DraftKings', {'home': 1.30, 'draw': 5.20, 'away': 9.50}, {'over': 1.85, 'under': 1.95}),
                ],
            )
            out2 = run_prediction(f2)
            self.assertEqual(out2['market_quality_tier'], 'tier2_standard')
            self.assertFalse(out2['in_primary_scope'])
            self.assertEqual(out2['calibration_domain'], 'ood_transfer')
            ref2 = save(out2, f2, stage='prematch', track=DEFAULT_TRACK, root=freeze_root)

            # Verify readback via analysis_freeze.load_verified without active-model.json
            loaded = load_verified(freeze_root, stage='prematch', track=DEFAULT_TRACK)
            self.assertEqual(len(loaded), 2)

            # Freeze a single-model TOP3 selection referencing sharp-consensus-kernel directly
            batch_fixture = {
                'match_id': 'slate:2026-11-30',
                'cutoff_at': datetime.now(timezone.utc).isoformat(),
                'kickoff_at': f1['kickoff_at'],
            }
            top3_payload = {
                'top3': [{
                    'rank': 1,
                    'match_id': 'espn:9001',
                    'primary': out1['primary'],
                    'wdl': out1['wdl'],
                    'total_line': out1['full_win_total']['line'],
                    'total_direction': out1['full_win_total']['strict_full_win_direction'],
                    'single_model_reference': ref1,
                }],
            }
            top3_receipt = save(top3_payload, batch_fixture, stage='prematch', track='top3-selection', root=freeze_root)
            top3_saved = json.loads(Path(top3_receipt['path']).read_text(encoding='utf-8'))
            self.assertEqual(top3_saved['selection_audit']['model_mode'], 'single_model')
            self.assertEqual(top3_saved['selection_audit']['reference_track'], DEFAULT_TRACK)

            # Match 1 result: exact 3 total goals on line 3.0 -> PUSH!
            # Match 2 result: matches out2['primary'] exactly (or 3-0 -> over win on 2.5)
            h2, a2 = map(int, out2['primary'].split('-'))
            # Pick a 3-0 result for f1 (push on line 3.0) and an exact primary hit for f2
            results = [
                {'match_id': 'espn:9001', 'home_goals': 2, 'away_goals': 1, 'score_basis': 'regulation_90'},
                {'match_id': 'espn:9002', 'home_goals': h2, 'away_goals': a2, 'score_basis': 'regulation_90'},
            ]
            report = review_batch(freeze_root, results)
            ov = report['overall']
            self.assertEqual(ov['issued_count'], 2)
            self.assertEqual(ov['settled_count'], 2)
            self.assertEqual(ov['asian_total']['evaluated_count'], 2)
            self.assertEqual(ov['asian_total']['push'], 1)
            self.assertEqual(ov['asian_total']['non_push_count'], 1)
            # strict_full_win_rate must divide by (total - push) = 1, not 2!
            expected_win = ov['asian_total']['win']
            self.assertAlmostEqual(ov['asian_total']['strict_full_win_rate'], expected_win / 1.0)
            self.assertAlmostEqual(ov['asian_total']['strict_full_win_rate_all'], expected_win / 2.0)

            # Check non-diluted bucket separations
            self.assertEqual(report['buckets']['in_primary_scope']['primary_scope']['issued_count'], 1)
            self.assertEqual(report['buckets']['in_primary_scope']['open_scope_other']['issued_count'], 1)
            self.assertEqual(report['buckets']['calibration_domain']['in_domain_big5']['issued_count'], 1)
            self.assertEqual(report['buckets']['calibration_domain']['ood_transfer']['issued_count'], 1)
            self.assertEqual(report['buckets']['market_quality_tier']['tier1_sharp_consensus']['issued_count'], 1)
            self.assertEqual(report['buckets']['market_quality_tier']['tier2_standard']['issued_count'], 1)
            self.assertIn('high_scoring_alert', report['buckets'])
            self.assertIn('upset_alert', report['buckets'])

            # Review TOP3 selection track directly
            top3_report = review_top3_selections(freeze_root, results)
            self.assertEqual(top3_report['mode'], 'top3')
            self.assertEqual(top3_report['overall']['issued_count'], 1)
            self.assertEqual(top3_report['matches'][0]['match_id'], 'espn:9001')

    def test_legacy_dual_model_freeze_rejected_with_archive_tag_hint(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'legacy'
            now = datetime.now(timezone.utc)
            fixture = {
                'match_id': 'espn:legacy-1',
                'kickoff_at': (now + timedelta(hours=2)).isoformat(),
                'cutoff_at': (now - timedelta(minutes=1)).isoformat(),
            }
            save(
                {'current_model': {'primary': '1-0'}, 'test_model': {'primary': '2-1'}},
                fixture,
                stage='prematch',
                track='current-test-pair',
                root=root,
            )
            with self.assertRaisesRegex(ValueError, LEGACY_ARCHIVE_TAG):
                review_batch(root, [], track='current-test-pair')
            with self.assertRaisesRegex(ValueError, LEGACY_ARCHIVE_TAG):
                review_batch(root, [], track=None)

    def test_cli_help_works_without_pythonpath(self):
        env = dict(os.environ)
        env.pop('PYTHONPATH', None)
        with tempfile.TemporaryDirectory() as d:
            proc = subprocess.run(
                [sys.executable, str(RUNTIME / 'single_model_review.py'), '--help'],
                cwd=d,
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn('WCPP-SHARP-KERNEL-1', proc.stdout)


if __name__ == '__main__':
    unittest.main()
