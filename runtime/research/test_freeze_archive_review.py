"""Tests for append-only freeze archiving and post-match bucketed review."""
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

RESEARCH = Path(__file__).resolve().parent
RUNTIME = RESEARCH.parent
ROOT = RUNTIME.parent
for p in (str(ROOT), str(RUNTIME)):
    if p not in sys.path:
        sys.path.insert(0, p)

from unittest.mock import patch

from runtime.quote_contract import COMPETITION_TO_ODDS_SPORT_KEY
from runtime.research import analysis_freeze as af
from runtime.research import freeze_archive_review as far


def _ft(match_id, hg, ag, **extra):
    res = {
        'match_id': match_id,
        'home_goals': hg,
        'away_goals': ag,
        'score_basis': 'regulation_90',
        'status': 'STATUS_FULL_TIME',
        'source': 'https://site.api.espn.com/apis/site/v2/sports/soccer/test/scoreboard',
    }
    res.update(extra)
    return res


def _rejecting_hook(hook_dir, name, marker):
    hook = Path(hook_dir) / name
    hook.write_bytes(f'#!/bin/sh\nprintf "%s\\n" {marker} >&2\nexit 1\n'.encode('ascii'))
    hook.chmod(0o755)
    return hook


def _git_repo_with_origin(tmp_path):
    origin, repo = tmp_path / 'origin.git', tmp_path / 'data-repo'
    subprocess.run(['git', 'init', '--bare', '--initial-branch=main', str(origin)], check=True, capture_output=True)
    subprocess.run(['git', 'clone', str(origin), str(repo)], check=True, capture_output=True)
    far._git(repo, 'config', 'user.name', 'Test')
    far._git(repo, 'config', 'user.email', 'test@example.com')
    (repo / 'README.md').write_text('init\n', encoding='utf-8')
    far._git(repo, 'add', '--', 'README.md')
    far._git(repo, 'commit', '-m', 'init')
    far._git(repo, 'push', 'origin', 'HEAD')
    return repo, origin


def _make_fixture(match_id, comp, home, away, *, hours_ahead=4, include_certified_quote=True, line=2.5):
    now = datetime.now(timezone.utc)
    cutoff = (now - timedelta(minutes=2)).isoformat()
    quoted = (now - timedelta(minutes=10)).isoformat()
    kickoff = (now + timedelta(hours=hours_ahead)).isoformat()
    fix = {
        'match_id': match_id,
        'competition': comp,
        'home': home,
        'away': away,
        'kickoff_at': kickoff,
        'cutoff_at': cutoff,
        'score_basis': 'regulation_90',
    }
    if include_certified_quote:
        event_id = f'test-{match_id}'
        sport_key = COMPETITION_TO_ODDS_SPORT_KEY.get(comp, 'soccer_epl')
        raw = json.dumps([{
            'id': event_id,
            'sport_key': sport_key,
            'commence_time': kickoff,
            'home_team': home,
            'away_team': away,
            'bookmakers': [{'key': 'pinnacle', 'markets': [
                {'key': 'totals', 'last_update': quoted, 'outcomes': [
                    {'name': 'Over', 'price': 1.92, 'point': line}, {'name': 'Under', 'price': 1.96, 'point': line},
                ]},
            ]}],
        }])
        checksum = hashlib.sha256(raw.encode()).hexdigest()
        fix['total_quote'] = {
            'verified': True,
            'match_id': match_id,
            'provider_match_id': event_id,
            'bookmaker': 'Pinnacle',
            'market': 'asian_total',
            'line': line,
            'over_odds': 1.92,
            'under_odds': 1.96,
            'quoted_at': quoted,
            'query_time': cutoff,
            'source_url': 'https://api.the-odds-api.com/v4/sports/soccer_epl/odds',
            'source_sha256': checksum,
            'quote_time_basis': 'provider_last_update',
        }
        fix['quote_source_evidence'] = {checksum: {'payload': raw}}
    return fix


def _make_payload(
    *,
    status='AVAILABLE',
    formal_kpi_eligible=True,
    comp='ita.1',
    in_primary=True,
    cal_domain='in_domain_big5',
    tier='tier1_sharp_consensus',
    primary='2-1',
    top3=('2-1', '1-1', '2-0'),
    consensus_top3=None,
    wdl='home',
    wdl_probs=None,
    total_line=2.5,
    total_dir='over',
    hs_level='none',
    up_level='none',
    fav_side='home',
):
    if consensus_top3 is None:
        consensus_top3 = top3
    if status != 'AVAILABLE':
        return {
            'status': status,
            'formal_kpi_eligible': False,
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
        'formal_kpi_eligible': formal_kpi_eligible,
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
    def test_invalid_legacy_scores_leave_independent_markets_settleable(self):
        mid = 'espn:8613'
        fixture = _make_fixture(mid, 'ita.1', 'Inter', 'Roma')
        for formal, primary_valid in ((True, True), (False, True), (True, False)):
            with self.subTest(formal=formal, primary_valid=primary_valid), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                payload = _make_payload(primary='1-0', top3=('1-0', '2-0', '1-1'), wdl='home',
                                        total_line=2.5, total_dir='under', formal_kpi_eligible=formal)
                receipt = af.save(payload, fixture, stage='prematch', track='sharp-consensus-kernel', root=root)
                path = Path(receipt['path'])
                legacy = json.loads(path.read_bytes())
                legacy['payload']['top3'] = ['1-0', '2-0']
                if not primary_valid:
                    legacy['payload']['primary'] = 'invalid-score'
                legacy.pop('record_sha256')
                legacy['record_sha256'] = af.digest(legacy)
                path.write_text(json.dumps(legacy), encoding='utf-8')

                report = far.evaluate_freezes(root, far.collect_certified_results([_ft(mid, 1, 0)]))
                stats = report['overall' if formal else 'informal_research']
                self.assertEqual(stats['wdl_hits'], 1)
                self.assertEqual(stats['wdl_evaluated_count'], 1)
                self.assertEqual(stats['asian_total']['win'], 1)
                self.assertEqual(stats['asian_total']['evaluated_count'], 1)
                self.assertEqual(stats['top1_hits'], int(primary_valid))
                self.assertEqual(stats['top1_evaluated_count'], int(primary_valid))
                self.assertEqual(stats['top3_evaluated_count'], 0)
                self.assertEqual(report['overall']['quarantined_count'], 1)

    def test_conflicting_result_identity_survives_recertification_and_public_cli(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            freezes = root / 'freezes'
            mid = 'espn:8610'
            fixture = _make_fixture(mid, 'ger.1', 'Dortmund', 'Leipzig')
            af.save(_make_payload(comp='ger.1'), fixture, stage='prematch', track='sharp-consensus-kernel', root=freezes)
            entry = _ft(mid, 2, 1, home='Dortmund', away='Leipzig', home_team='Leipzig', away_team='Dortmund')
            first = far.certify_result(entry, expected_fixture=fixture)
            second = far.certify_result(json.loads(json.dumps(first)), expected_fixture=fixture)
            self.assertEqual(second, first)
            self.assertFalse(second['settleable'])
            self.assertIn('RESULT_INTERNAL_IDENTITY_CONFLICT', second['reasons'])

            input_path, output_path = root / 'results.json', root / 'review.json'
            input_path.write_text(json.dumps([first]), encoding='utf-8')
            for command in ([RUNTIME / 'single_model_review.py'], [ROOT / 'scripts/archive_and_review.py', 'review']):
                child = subprocess.run([sys.executable, *map(str, command), '--freeze-root', str(freezes),
                                        '--results', str(input_path), '--out', str(output_path)], capture_output=True, text=True)
                self.assertEqual(child.returncode, 0, child.stderr)
                report = json.loads(output_path.read_bytes())
                self.assertEqual(report['overall']['eligible_settled_count'], 0)
                self.assertEqual(report['overall']['top1_hits'], 0)
                self.assertIn('RESULT_INTERNAL_IDENTITY_CONFLICT', report['matches'][0]['result_reasons'])

    def test_period_only_extra_time_remains_settleable_after_resource_round_trip(self):
        mid = 'espn:8611'
        fixture = _make_fixture(mid, 'ger.dfb_pokal', 'Kiel', 'Cologne')
        periods = {'p1': {'home': 1, 'away': 0}, 'p2': {'home': 0, 'away': 1}, 'et': {'home': 1, 'away': 0}}
        raw = {'match_id': mid, 'source': 'https://site.api.espn.com/test', 'period_scores': periods}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            af.save(_make_payload(comp='ger.dfb_pokal', primary='1-1', top3=('1-1', '2-1', '1-0')),
                    fixture, stage='prematch', track='sharp-consensus-kernel', root=root)
            for status in ('STATUS_FINAL_AET', 'STATUS_FINAL_PEN', 'final'):
                with self.subTest(status=status):
                    entry = dict(raw, status=status)
                    certified = far.certify_result(entry, expected_fixture=fixture)
                    self.assertTrue(certified['settleable'])
                    self.assertEqual(certified['score'], '1-1')
                    self.assertIsNone(certified.get('final_score'))
                    self.assertEqual(far.certify_result(json.loads(json.dumps(certified)), expected_fixture=fixture), certified)
                    report = far.evaluate_freezes(root, far.collect_certified_results([entry]))
                    self.assertEqual(report['overall']['eligible_settled_count'], 1)
                    self.assertEqual(report['matches'][0]['actual_score'], '1-1')
                    asserted_wrong = dict(entry, score_basis='regulation_90', score='2-1')
                    self.assertFalse(far.certify_result(asserted_wrong)['settleable'])

    def test_final_score_fallback_in_certification_and_both_batch_clis(self):
        aet = {
            'status': 'STATUS_FINAL_AET',
            'score': '3-1',
            'period_scores': {'p1': {'home': 1, 'away': 0}, 'p2': {'home': 0, 'away': 1}, 'et': {'home': 1, 'away': 0}},
        }
        pen = {
            'status': 'STATUS_FINAL_PEN',
            'score': '2-2',
            'scoring_events': [
                {'period': 1, 'side': 'home'}, {'period': 2, 'side': 'away'},
                {'period': 3, 'side': 'home'}, {'period': 4, 'side': 'away'},
                {'period': 5, 'side': 'home'},
            ],
        }
        cases = (
            ('AET absent', aet, None),
            ('AET null', dict(aet, final_score=None), None),
            ('AET empty', dict(aet, final_score=''), None),
            ('AET N/A', dict(aet, final_score='N/A'), None),
            ('AET regulation', dict(aet, score_basis='regulation_90', score='1-1', final_score='N/A'), '1-1'),
            ('PEN absent', pen, '1-1'),
            ('PEN empty', dict(pen, final_score=''), '1-1'),
        )
        source = 'https://site.api.espn.com/test'
        explicit_final = far.certify_result(dict(aet, match_id='espn:8620', source=source, final_score='2-1'))
        self.assertTrue(explicit_final['settleable'])
        self.assertEqual(explicit_final['final_score'], '2-1')
        self.assertEqual(explicit_final['score'], '1-1')

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            freezes = root / 'freezes'
            entries, expected_scores = [], {}
            payload = _make_payload(comp='ger.dfb_pokal', primary='1-1', top3=('1-1', '2-1', '1-0'),
                                    wdl='draw', total_line=2.5, total_dir='under')
            for number, (label, raw, expected) in enumerate(cases, start=8621):
                mid = f'espn:{number}'
                fixture = _make_fixture(mid, 'ger.dfb_pokal', 'Kiel', 'Cologne')
                af.save(payload, fixture, stage='prematch', track='sharp-consensus-kernel', root=freezes)
                entry = dict(raw, match_id=mid, source=source)
                entries.append(entry)
                expected_scores[mid] = expected
                with self.subTest(case=label):
                    certified = far.certify_result(entry, expected_fixture=fixture)
                    self.assertEqual(certified['settleable'], expected is not None)
                    self.assertEqual(certified.get('score'), expected)
                    if raw['status'] == 'STATUS_FINAL_PEN':
                        self.assertEqual(certified['final_score'], '2-2')
                    restored = json.loads(json.dumps(certified))
                    self.assertEqual(far.certify_result(restored, expected_fixture=fixture), certified)

            results_path = root / 'results.json'
            results_path.write_text(json.dumps(entries), encoding='utf-8')
            for command in ([RUNTIME / 'single_model_review.py'], [ROOT / 'scripts/archive_and_review.py', 'review']):
                with self.subTest(cli=command[0].name):
                    output_path = root / f'{command[0].stem}.json'
                    child = subprocess.run([sys.executable, *map(str, command), '--mode', 'batch',
                                            '--freeze-root', str(freezes), '--results', str(results_path),
                                            '--out', str(output_path)], capture_output=True, text=True)
                    self.assertEqual(child.returncode, 0, child.stderr)
                    report = json.loads(output_path.read_bytes())
                    stats = report['overall']
                    self.assertEqual(stats['total_batch_count'], 7)
                    self.assertEqual(stats['settled_batch_count'], 3)
                    self.assertEqual(stats['eligible_settled_count'], 3)
                    for metric in ('top1', 'top3', 'wdl'):
                        self.assertEqual(stats[f'{metric}_evaluated_count'], 3, metric)
                        self.assertEqual(stats[f'{metric}_hits'], 3, metric)
                    self.assertEqual(stats['asian_total']['non_push_count'], 3)
                    self.assertEqual(stats['asian_total']['win'], 3)
                    self.assertEqual({row['match_id']: row['actual_score'] for row in report['matches']}, expected_scores)

    def test_result_sources_check_stage_group_and_team_ids_before_merge_in_both_orders(self):
        mid = 'espn:8612'
        fixture = dict(_make_fixture(mid, 'ger.dfb_pokal', 'Kiel', 'Cologne'), stage='quarter-final',
                       group='A', home_id='espn:10', away_id='espn:20')
        ft = _ft(mid, 1, 1, stage='quarter-final', group='A', home_team_id='10', away_team_id='20')
        aet = {'match_id': mid, 'status': 'STATUS_FINAL_AET', 'source': 'https://site.api.espn.com/test',
               'period_scores': {'p1': {'home': 1, 'away': 0}, 'p2': {'home': 0, 'away': 1}, 'et': {'home': 1, 'away': 0}}}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            af.save(_make_payload(comp='ger.dfb_pokal', primary='1-1', top3=('1-1', '2-1', '1-0')),
                    fixture, stage='prematch', track='sharp-consensus-kernel', root=root)
            for changes, reason in (({'stage': 'semi-final'}, 'RESULT_STAGE_MISMATCH'),
                                    ({'group': 'B'}, 'RESULT_GROUP_MISMATCH'),
                                    ({'home_team_id': 'espn:99'}, 'RESULT_TEAM_ID_MISMATCH'),
                                    ({'group': 'A', 'stage': 'quarter-final', 'home_team_id': 'espn:10'}, None)):
                with self.subTest(changes=changes):
                    other = dict(aet, **changes)
                    snapshots = []
                    for entries in ([ft, other], [other, ft]):
                        combined = far.CertifiedResultMap()
                        for entry in entries:
                            combined.merge(far.collect_certified_results([entry]))
                        report = far.evaluate_freezes(root, combined)
                        row = report['matches'][0]
                        snapshots.append((row['result_status'], row['result_reasons'], row['actual_score']))
                        self.assertEqual(report['overall']['eligible_settled_count'], 1 if reason is None else 0)
                        if reason:
                            self.assertEqual(row['result_status'], 'CONFLICTING_RESULTS')
                            self.assertIn(reason, row['result_reasons'])
                        else:
                            self.assertEqual(row['actual_score'], '1-1')
                    self.assertEqual(snapshots[0], snapshots[1])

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
                _ft('espn:2001', 3, 1),
                _ft('espn:2002', 1, 2),
                _ft('espn:2003', 0, 0),
                # Extra-time result must be ignored by normalize_result
                _ft('espn:2004', 2, 1, score_basis='extra_time_120'),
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

            # Markdown renderer works cleanly without raising and shows dual denominators
            md = far.render_markdown(report)
            self.assertIn('WCPP-SHARP-KERNEL-1 赛后分桶复盘报告', md)
            self.assertIn('tier1_sharp_consensus', md)
            self.assertIn('未完场', md)
            self.assertIn('`1/2`', md)  # eligible_settled denominator
            self.assertIn('`1/3`', md)  # settled_batch full denominator

    def test_formal_kpi_false_and_proxy_quote_time_excluded_from_formal_kpis(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'freezes'
            # Match 1: formal KPI eligible hit (2-1)
            f1 = _make_fixture('espn:3001', 'ita.1', 'Inter', 'Napoli')
            af.save(
                _make_payload(formal_kpi_eligible=True, primary='2-1', top3=('2-1', '1-1', '2-0'), wdl='home'),
                f1, stage='prematch', track='sharp-consensus-kernel', root=root,
            )
            # Match 2: explicit formal_kpi_eligible=False (even though it guessed 1-0 right!)
            f2 = _make_fixture('espn:3002', 'esp.1', 'Sevilla', 'Valencia')
            af.save(
                _make_payload(formal_kpi_eligible=False, comp='esp.1', primary='1-0', top3=('1-0', '1-1', '2-0'), wdl='home'),
                f2, stage='prematch', track='sharp-consensus-kernel', root=root,
            )
            # Match 3: ESPN capture-time proxy quote_time_basis (must be excluded from formal KPI even if flag was True!)
            f3 = dict(
                _make_fixture('espn:3003', 'por.1', 'Benfica', 'Porto'),
                quote_time_basis='capture_time_proxy_espn_omits_quoted_at',
            )
            af.save(
                _make_payload(formal_kpi_eligible=True, comp='por.1', primary='2-0', top3=('2-0', '1-0', '2-1'), wdl='home'),
                f3, stage='prematch', track='sharp-consensus-kernel', root=root,
            )
            # Match 4: ABSTAIN (settled)
            f4 = _make_fixture('espn:3004', 'nor.1', 'Molde', 'Brann')
            af.save(
                _make_payload(status='ABSTAIN', comp='nor.1'),
                f4, stage='prematch', track='sharp-consensus-kernel', root=root,
            )
            results = {
                'espn:3001': far.normalize_result(_ft('espn:3001', 2, 1)),
                'espn:3002': far.normalize_result(_ft('espn:3002', 1, 0)),
                'espn:3003': far.normalize_result(_ft('espn:3003', 2, 0)),
                'espn:3004': far.normalize_result(_ft('espn:3004', 0, 0)),
            }
            report = far.evaluate_freezes(root, results)
            ov = report['overall']
            self.assertEqual(ov['total_batch_count'], 4)
            self.assertEqual(ov['settled_batch_count'], 4)
            self.assertEqual(ov['eligible_count'], 1)
            self.assertEqual(ov['eligible_settled_count'], 1)
            self.assertEqual(ov['informal_research_count'], 2)
            self.assertEqual(ov['abstained_count'], 1)
            # Only Match 1 may count toward formal KPI hits!
            self.assertEqual(ov['top1_hits'], 1)
            self.assertAlmostEqual(ov['top1_rate'], 1.0)
            self.assertAlmostEqual(ov['top1_rate_full_batch'], 0.25)
            self.assertEqual(ov['wdl_hits'], 1)
            self.assertEqual(ov['asian_total']['evaluated_count'], 1)
            # Informal research bucket separately records Matches 2 & 3
            inf = report['informal_research']
            self.assertEqual(inf['total_batch_count'], 2)
            self.assertEqual(inf['top1_hits'], 2)
            self.assertIn('informal_research', report['buckets']['formal_kpi_eligibility'])
            md = far.render_markdown(report)
            self.assertIn('`1/1`', md)
            self.assertIn('`1/4`', md)
            self.assertIn('非正式 / 研究记录独立统计', md)

    def test_concurrent_archive_same_freeze_id_conflict_rejected_and_identical_idempotent(self):
        from concurrent.futures import ThreadPoolExecutor
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            src_a = tmp_path / 'src-a'
            src_b = tmp_path / 'src-b'
            repo = tmp_path / 'data-repo'
            repo.mkdir()
            fix = _make_fixture('espn:4001', 'ita.1', 'Roma', 'Lazio')
            # Same match_id/stage/track -> identical freeze_id (v000001), DIFFERENT payload hashes!
            rec_a = af.save(_make_payload(primary='2-1', top3=('2-1', '1-1', '2-0')), fix, stage='prematch', track='sharp-consensus-kernel', root=src_a)
            rec_b = af.save(_make_payload(primary='0-0', top3=('0-0', '1-0', '1-1')), fix, stage='prematch', track='sharp-consensus-kernel', root=src_b)
            self.assertEqual(rec_a['freeze_id'], rec_b['freeze_id'])
            self.assertNotEqual(rec_a['sha256'], rec_b['sha256'])

            def _run(src):
                return far.archive_freezes(src, repo)

            with ThreadPoolExecutor(max_workers=2) as pool:
                fut_a = pool.submit(_run, src_a)
                fut_b = pool.submit(_run, src_b)
                outcomes = []
                errors = []
                for fut in (fut_a, fut_b):
                    try:
                        outcomes.append(fut.result())
                    except FileExistsError as exc:
                        errors.append(exc)
            self.assertEqual(len(outcomes), 1)
            self.assertEqual(len(errors), 1)
            archived_files = list((repo / far.DEFAULT_ISSUED_SUBDIR).glob('*/*.json'))
            self.assertEqual(len(archived_files), 1)
            # Persisted file must remain valid and uncorrupted
            far.verify_freeze_file(archived_files[0])

            # Concurrent identical writes are idempotent and leave bytes unchanged
            repo2 = tmp_path / 'data-repo-idem'
            repo2.mkdir()
            with ThreadPoolExecutor(max_workers=4) as pool:
                receipts = list(pool.map(lambda _: far.archive_freezes(src_a, repo2), range(4)))
            self.assertEqual(sum(r['copied_count'] for r in receipts), 1)
            self.assertEqual(sum(r['skipped_existing_count'] for r in receipts), 3)

    def test_archive_commit_only_commits_target_files_not_unrelated_staged_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            src = tmp_path / 'src-freezes'
            repo = tmp_path / 'data-repo'
            repo.mkdir()
            subprocess.run(['git', 'init'], cwd=repo, check=True, capture_output=True)
            subprocess.run(['git', 'config', 'user.name', 'Test'], cwd=repo, check=True)
            subprocess.run(['git', 'config', 'user.email', 'test@example.com'], cwd=repo, check=True)

            # Create initial commit, then stage an unrelated file in the git index
            (repo / 'README.md').write_text('init\n', encoding='utf-8')
            subprocess.run(['git', 'add', 'README.md'], cwd=repo, check=True)
            subprocess.run(['git', 'commit', '-m', 'init'], cwd=repo, check=True, capture_output=True)
            (repo / 'unrelated-staged.txt').write_text('do not commit me\n', encoding='utf-8')
            subprocess.run(['git', 'add', 'unrelated-staged.txt'], cwd=repo, check=True)

            fix = _make_fixture('espn:5001', 'eng.1', 'Arsenal', 'Chelsea')
            af.save(_make_payload(comp='eng.1'), fix, stage='prematch', track='sharp-consensus-kernel', root=src)
            receipt = far.archive_freezes(src, repo, commit=True)
            self.assertIsNotNone(receipt['commit_sha'])

            committed = subprocess.check_output(
                ['git', '-C', str(repo), 'show', '--name-only', '--format=', 'HEAD'],
                text=True,
            ).strip().splitlines()
            self.assertEqual(committed, receipt['copied_files'])
            self.assertNotIn('unrelated-staged.txt', committed)
            status = subprocess.check_output(['git', '-C', str(repo), 'status', '--short'], text=True)
            self.assertIn('A  unrelated-staged.txt', status)

            # Second idempotent run must NOT commit the still-staged unrelated file!
            receipt2 = far.archive_freezes(src, repo, commit=True)
            self.assertIsNone(receipt2['commit_sha'])
            status2 = subprocess.check_output(['git', '-C', str(repo), 'status', '--short'], text=True)
            self.assertIn('A  unrelated-staged.txt', status2)

    def test_archive_review_report_commits_only_review_files_and_auto_pushes(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            origin = tmp_path / 'origin.git'
            repo = tmp_path / 'data-repo'
            freezes = tmp_path / 'freezes'
            subprocess.run(['git', 'init', '--bare', str(origin)], check=True, capture_output=True)
            subprocess.run(['git', 'clone', str(origin), str(repo)], check=True, capture_output=True)
            subprocess.run(['git', 'config', 'user.name', 'Test'], cwd=repo, check=True)
            subprocess.run(['git', 'config', 'user.email', 'test@example.com'], cwd=repo, check=True)
            (repo / 'README.md').write_text('init\n', encoding='utf-8')
            subprocess.run(['git', 'add', 'README.md'], cwd=repo, check=True)
            subprocess.run(['git', 'commit', '-m', 'init'], cwd=repo, check=True, capture_output=True)
            subprocess.run(['git', 'push', '-u', 'origin', 'HEAD'], cwd=repo, check=True, capture_output=True)

            # Pre-stage unrelated file that must NOT be committed
            (repo / 'staged-other.txt').write_text('ignore\n', encoding='utf-8')
            subprocess.run(['git', 'add', 'staged-other.txt'], cwd=repo, check=True)

            fix = _make_fixture('espn:6001', 'ita.1', 'Milan', 'Roma')
            af.save(_make_payload(primary='2-1'), fix, stage='prematch', track='sharp-consensus-kernel', root=freezes)
            res = {'espn:6001': far.normalize_result(_ft('espn:6001', 2, 1))}
            report = far.evaluate_freezes(freezes, res)

            receipt = far.archive_review_report(report, repo, review_id='2026-12-01-test', commit=True, push=True)
            self.assertTrue(receipt['pushed'])
            self.assertIsNotNone(receipt['commit_sha'])
            self.assertEqual(
                sorted(receipt['written_files']),
                ['forecasts/reviews/2026-12-01-test.json', 'forecasts/reviews/2026-12-01-test.md'],
            )
            committed = subprocess.check_output(
                ['git', '-C', str(repo), 'show', '--name-only', '--format=', 'HEAD'],
                text=True,
            ).strip().splitlines()
            self.assertEqual(sorted(committed), sorted(receipt['written_files']))
            self.assertNotIn('staged-other.txt', committed)
            remote_head = subprocess.check_output(
                ['git', '--git-dir', str(origin), 'rev-parse', 'HEAD'],
                text=True,
            ).strip()
            self.assertEqual(remote_head, receipt['commit_sha'])

            retried = far.archive_review_report(dict(report, generated_at='2099-01-01T00:00:00+08:00'), repo,
                                               review_id='2026-12-01-test', commit=True, push=True)
            self.assertEqual(set(retried['skipped_files']), set(receipt['written_files']))
            mutated = dict(report, revision_policy='latest')
            with self.assertRaises(FileExistsError):
                far.archive_review_report(mutated, repo, review_id='2026-12-01-test', commit=True, push=True)

            # Archived JSON and Markdown must sanitize freeze_root (no drive letter, C:\Users\, or /Users/)
            archived_json_text = (repo / receipt['json_file']).read_text(encoding='utf-8')
            archived_md_text = (repo / receipt['markdown_file']).read_text(encoding='utf-8')
            self.assertEqual(json.loads(archived_json_text)['generated_at'], report['generated_at'])
            for text in (archived_json_text, archived_md_text):
                self.assertNotRegex(text, r'(?<![A-Za-z])[A-Za-z]:[\\/]')
                self.assertNotIn('/Users/', text)
                self.assertNotIn('C:\\Users\\', text)
            self.assertIn('正式命中 / 全批完场分母 (`settled_batch / total_batch`)', archived_md_text)

    def test_archive_review_report_retries_uncommitted_and_unpushed_and_fails_nonzero_on_push_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            origin = tmp_path / 'origin.git'
            repo = tmp_path / 'data-repo'
            freezes = repo / far.DEFAULT_ISSUED_SUBDIR
            subprocess.run(['git', 'init', '--bare', str(origin)], check=True, capture_output=True)
            subprocess.run(['git', 'clone', str(origin), str(repo)], check=True, capture_output=True)
            subprocess.run(['git', 'config', 'user.name', 'Test'], cwd=repo, check=True)
            subprocess.run(['git', 'config', 'user.email', 'test@example.com'], cwd=repo, check=True)
            (repo / 'README.md').write_text('init\n', encoding='utf-8')
            subprocess.run(['git', 'add', 'README.md'], cwd=repo, check=True)
            subprocess.run(['git', 'commit', '-m', 'init'], cwd=repo, check=True, capture_output=True)
            subprocess.run(['git', 'push', '-u', 'origin', 'HEAD'], cwd=repo, check=True, capture_output=True)

            # Pre-stage unrelated file to verify commit --only holds even on retry
            (repo / 'staged-unrelated.txt').write_text('keep staged\n', encoding='utf-8')
            subprocess.run(['git', 'add', 'staged-unrelated.txt'], cwd=repo, check=True)

            fix = _make_fixture('espn:6002', 'esp.1', 'Espanyol', 'Getafe')
            af.save(_make_payload(comp='esp.1', primary='1-1', top3=('1-1', '1-0', '2-1')), fix, stage='prematch', track='sharp-consensus-kernel', root=freezes)
            res = {'espn:6002': far.normalize_result(_ft('espn:6002', 1, 1))}
            report = far.evaluate_freezes(freezes, res)

            # Step 1: Write files only (simulate earlier run that wrote files before failing commit)
            r_write = far.archive_review_report(report, repo, review_id='2026-12-01-retry', commit=False, push=False)
            self.assertEqual(len(r_write['written_files']), 2)
            self.assertIsNone(r_write['commit_sha'])
            self.assertFalse(r_write['pushed'])

            # Archived report inside data_repo uses exact repo-relative path 'forecasts/issued-analyses'
            archived_json = json.loads((repo / r_write['json_file']).read_text(encoding='utf-8'))
            archived_md = (repo / r_write['markdown_file']).read_text(encoding='utf-8')
            self.assertEqual(archived_json['freeze_root'], 'forecasts/issued-analyses')
            self.assertIn('`forecasts/issued-analyses`', archived_md)
            for text in ((repo / r_write['json_file']).read_text(encoding='utf-8'), archived_md):
                self.assertNotRegex(text, r'(?<![A-Za-z])[A-Za-z]:[\\/]')
                self.assertNotIn('/Users/', text)
                self.assertNotIn('C:\\Users\\', text)

            # Step 2: Point origin to an invalid path so commit succeeds locally but push fails with CalledProcessError
            subprocess.run(['git', 'remote', 'set-url', 'origin', str(tmp_path / 'missing-origin.git')], cwd=repo, check=True)
            with self.assertRaises(subprocess.CalledProcessError):
                far.archive_review_report(report, repo, review_id='2026-12-01-retry', commit=True, push=True)

            # Even though files were already on disk (written=[]), Step 2 must have committed ONLY the 2 review files!
            committed = subprocess.check_output(
                ['git', '-C', str(repo), 'show', '--name-only', '--format=', 'HEAD'],
                text=True,
            ).strip().splitlines()
            self.assertEqual(
                sorted(committed),
                ['forecasts/reviews/2026-12-01-retry.json', 'forecasts/reviews/2026-12-01-retry.md'],
            )
            self.assertNotIn('staged-unrelated.txt', committed)
            local_head = subprocess.check_output(['git', '-C', str(repo), 'rev-parse', 'HEAD'], text=True).strip()

            # The same CLI report stays retryable while origin is unreachable.
            result_file = tmp_path / 'results.json'
            result_file.write_text(json.dumps([_ft('espn:6002', 1, 1)]), encoding='utf-8')
            cli_proc = subprocess.run(
                [
                    sys.executable,
                    str(ROOT / 'scripts' / 'archive_and_review.py'),
                    'review',
                    '--freeze-root', str(freezes),
                    '--results', str(result_file),
                    '--archive-data-repo', str(repo),
                    '--review-id', '2026-12-01-retry',
                ],
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(cli_proc.returncode, 0)
            self.assertIn('ls-remote', cli_proc.stderr)

            # Step 3: Restore valid origin and retry -> even with written=[] and already committed, push must complete!
            subprocess.run(['git', 'remote', 'set-url', 'origin', str(origin)], cwd=repo, check=True)
            r_retry_push = far.archive_review_report(report, repo, review_id='2026-12-01-retry', commit=True, push=True)
            self.assertEqual(r_retry_push['written_files'], [])
            self.assertTrue(r_retry_push['pushed'])
            remote_head = subprocess.check_output(
                ['git', '--git-dir', str(origin), 'rev-parse', 'HEAD'],
                text=True,
            ).strip()
            self.assertEqual(
                remote_head,
                subprocess.check_output(['git', '-C', str(repo), 'rev-parse', 'HEAD'], text=True).strip(),
            )
            # Confirm earlier local commit is now on origin too
            is_anc = subprocess.run(
                ['git', '--git-dir', str(origin), 'merge-base', '--is-ancestor', local_head, remote_head],
            )
            self.assertEqual(is_anc.returncode, 0)

    def test_sanitize_freeze_root_strips_windows_and_posix_host_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / 'data-repo'
            repo.mkdir()
            cases = [
                (r'C:\Users\10844\repos\Football-Analysis-Data\forecasts\issued-analyses', 'forecasts/issued-analyses'),
                ('/Users/alice/work/Football-Analysis-Data/forecasts/issued-analyses', 'forecasts/issued-analyses'),
                (r'D:\temp\custom-freezes', 'custom-freezes'),
                ('/Users/bob/custom-freezes', 'custom-freezes'),
                (str(repo / 'forecasts' / 'issued-analyses'), 'forecasts/issued-analyses'),
            ]
            for raw, expected in cases:
                sanitized = far._sanitize_freeze_root(raw, repo)
                self.assertEqual(sanitized, expected)
                self.assertNotRegex(sanitized, r'[A-Za-z]:[\\/]')
                self.assertNotIn('/Users/', sanitized)
                self.assertNotIn('C:\\Users\\', sanitized)

    def test_archived_batch_manifest_vetoes_only_its_members_in_both_clis(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source, repo = root / 'source', root / 'data-repo'
            repo.mkdir()
            ids = ['espn:8101', 'espn:8102', 'espn:8103']
            refs = [af.save(_make_payload(), _make_fixture(mid, 'ita.1', 'Home', 'Away'),
                            stage='prematch', track='sharp-consensus-kernel', root=source) for mid in ids]
            slate = root / 'slate.json'
            slate.write_text(json.dumps({'formal_kpi_eligible': False, 'matches': [
                {'match_id': ids[0]}, {'freeze_id': refs[1]['freeze_id']},
            ]}), encoding='utf-8')
            far.archive_freezes(source, repo, slate_summary_path=slate)
            freezes = repo / far.DEFAULT_ISSUED_SUBDIR
            results = root / 'results.json'
            results.write_text(json.dumps([_ft(mid, 2, 1) for mid in ids]), encoding='utf-8')
            processed = root / 'processed.json'
            for script in ([ROOT / 'scripts/archive_and_review.py', 'review'], [RUNTIME / 'single_model_review.py']):
                with self.subTest(script=script):
                    cmd = [sys.executable, *map(str, script), '--mode', 'batch', '--freeze-root', str(freezes),
                           '--results', str(results), '--out', str(processed)]
                    process = subprocess.run(cmd, capture_output=True, text=True)
                    self.assertEqual(process.returncode, 0, process.stderr)
                    report = json.loads(processed.read_bytes())
                    self.assertEqual(report['overall']['settled_batch_count'], 3)
                    self.assertEqual(report['overall']['eligible_settled_count'], 1)
                    self.assertEqual([r['match_id'] for r in report['matches'] if r['formal_kpi_eligible']], ids[2:])
                    self.assertTrue(all('BATCH_FORMAL_KPI_VETOED' in row['formal_kpi_ineligible_reasons']
                                        for row in report['matches'] if row['match_id'] in ids[:2]))

            (freezes / 'batch-manifest.json').write_text('{"formal_kpi_eligible":null}', encoding='utf-8')
            report = far.evaluate_freezes(freezes, far.load_results(results))
            self.assertEqual(report['overall']['eligible_settled_count'], 0)

    def test_both_review_clis_retry_across_seconds_without_rewriting_or_duplicating(self):
        entries = (([ROOT / 'scripts/archive_and_review.py', 'review'], 'fixed-id', 'pre-commit'),
                   ([RUNTIME / 'single_model_review.py'], None, 'pre-receive'))
        for script, review_id, hook_name in entries:
            with self.subTest(hook=hook_name), tempfile.TemporaryDirectory() as tmp, \
                    tempfile.TemporaryDirectory(dir=ROOT, prefix='.wcpp-hooks-') as hooks:
                root = Path(tmp)
                repo, origin = _git_repo_with_origin(root)
                initial = far._git(repo, 'rev-parse', 'HEAD').stdout.strip()
                source = root / 'freezes'
                fx = _make_fixture('espn:8201', 'ita.1', 'Home', 'Away')
                af.save(_make_payload(), fx, stage='prematch', track='sharp-consensus-kernel', root=source)
                marker = 'SIMULATED_PRE_COMMIT_REJECT' if hook_name == 'pre-commit' else 'SIMULATED_PUSH_REJECT'
                hook = _rejecting_hook(hooks, hook_name, marker)
                far._git(repo if hook_name == 'pre-commit' else origin, 'config', 'core.hooksPath', hooks)
                report = root / 'local-report.json'
                cmd = [sys.executable, *map(str, script), '--mode', 'batch', '--freeze-root', str(source),
                       '--archive-data-repo', str(repo), '--out', str(report)]
                if review_id:
                    cmd.extend(['--review-id', review_id])
                failure = subprocess.run(cmd, capture_output=True, text=True)
                self.assertNotEqual(failure.returncode, 0)
                self.assertIn(marker, failure.stderr)
                files = {p.name: p.read_bytes() for p in (repo / far.DEFAULT_REVIEWS_SUBDIR).iterdir()}
                self.assertEqual(len(files), 2)
                first_stamp = json.loads(report.read_bytes())['generated_at']
                pending_head = far._git(repo, 'rev-parse', 'HEAD').stdout.strip()
                self.assertEqual(initial == pending_head, hook_name == 'pre-commit')
                self.assertEqual(far._git(origin, 'rev-parse', 'HEAD').stdout.strip(), initial)

                hook.unlink()
                time.sleep(1.05)
                success = subprocess.run(cmd, capture_output=True, text=True)
                self.assertEqual(success.returncode, 0, success.stderr)
                self.assertNotEqual(first_stamp[:19], json.loads(report.read_bytes())['generated_at'][:19])
                self.assertEqual(files, {p.name: p.read_bytes() for p in (repo / far.DEFAULT_REVIEWS_SUBDIR).iterdir()})
                receipt = json.loads(success.stdout)['archive_receipt']
                self.assertEqual(receipt['written_files'], [])
                self.assertTrue(receipt['pushed'])
                head = far._git(repo, 'rev-parse', 'HEAD').stdout.strip()
                self.assertEqual(head, far._git(origin, 'rev-parse', 'HEAD').stdout.strip())
                self.assertEqual(receipt['commit_sha'], head if hook_name == 'pre-commit' else None)
                self.assertEqual(far._git(repo, 'rev-list', '--count', f'{initial}..HEAD').stdout.strip(), '1')

    def test_automatic_push_refuses_unrelated_unpushed_history_for_both_archives(self):
        for action in ('freeze', 'review'):
            with self.subTest(action=action), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                repo, origin = _git_repo_with_origin(root)
                remote = far._git(origin, 'rev-parse', 'HEAD').stdout.strip()
                (repo / 'local-only.md').write_text('unrelated local edit', encoding='utf-8')
                far._git(repo, 'add', '--', 'local-only.md')
                far._git(repo, 'commit', '-m', 'unrelated local edit')
                source = root / 'freezes'
                fix = _make_fixture('espn:8301', 'ita.1', 'Milan', 'Roma')
                af.save(_make_payload(), fix, stage='prematch', track='sharp-consensus-kernel', root=source)
                with self.assertRaisesRegex(RuntimeError, 'automatic archive push refused.*unrelated local commits'):
                    if action == 'freeze':
                        far.archive_freezes(source, repo, commit=True, push=True)
                    else:
                        far.archive_review_report(far.evaluate_freezes(source, {}), repo, commit=True, push=True)
                self.assertEqual(far._git(origin, 'rev-parse', 'HEAD').stdout.strip(), remote)
                self.assertNotIn('local-only.md', far._git(origin, 'ls-tree', '--name-only', 'HEAD').stdout)

    def test_automatic_push_refuses_a_destination_other_than_the_verified_origin(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, origin = _git_repo_with_origin(root)
            mirror = root / 'other.git'
            subprocess.run(['git', 'clone', '--bare', str(origin), str(mirror)], check=True, capture_output=True)
            far._git(repo, 'remote', 'set-url', '--push', 'origin', str(mirror))
            source = root / 'freezes'
            fix = _make_fixture('espn:8302', 'ita.1', 'Milan', 'Roma')
            af.save(_make_payload(), fix, stage='prematch', track='sharp-consensus-kernel', root=source)
            with self.assertRaisesRegex(RuntimeError, 'origin must push only to the verified upstream'):
                far.archive_freezes(source, repo, push=True)
            self.assertEqual(far._git(origin, 'rev-parse', 'HEAD').stdout, far._git(mirror, 'rev-parse', 'HEAD').stdout)

    def test_archive_freezes_commit_retry_after_failure_advances_head_and_returns_commit_sha(self):
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory(dir=ROOT, prefix='.wcpp-hooks-') as hooks:
            tmp_path = Path(tmp)
            src = tmp_path / 'src-freezes'
            repo = tmp_path / 'data-repo'
            repo.mkdir()
            subprocess.run(['git', 'init'], cwd=repo, check=True, capture_output=True)
            subprocess.run(['git', 'config', 'user.name', 'Test'], cwd=repo, check=True)
            subprocess.run(['git', 'config', 'user.email', 'test@example.com'], cwd=repo, check=True)
            (repo / 'README.md').write_text('init\n', encoding='utf-8')
            subprocess.run(['git', 'add', 'README.md'], cwd=repo, check=True)
            subprocess.run(['git', 'commit', '-m', 'init'], cwd=repo, check=True, capture_output=True)
            initial_head = subprocess.check_output(['git', '-C', str(repo), 'rev-parse', 'HEAD'], text=True).strip()

            # Pre-stage an unrelated file that must stay untouched across failed commit and retry
            (repo / 'unrelated-pre-staged.txt').write_text('keep me staged\n', encoding='utf-8')
            subprocess.run(['git', 'add', 'unrelated-pre-staged.txt'], cwd=repo, check=True)

            fix = _make_fixture('espn:7001', 'ita.1', 'Inter', 'Milan')
            af.save(_make_payload(comp='ita.1'), fix, stage='prematch', track='sharp-consensus-kernel', root=src)

            # Keep hooks outside TMPDIR so they can still execute when /tmp is mounted noexec.
            hook_file = _rejecting_hook(hooks, 'pre-commit', 'SIMULATED_PRE_COMMIT_REJECT')
            subprocess.run(['git', 'config', 'core.hooksPath', hooks], cwd=repo, check=True)

            # CLI must exit non-zero when --commit fails!
            fail_cli = subprocess.run(
                [
                    sys.executable,
                    str(ROOT / 'scripts' / 'archive_and_review.py'),
                    'archive',
                    '--source-root', str(src),
                    '--data-repo', str(repo),
                    '--commit',
                ],
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(fail_cli.returncode, 0)
            self.assertIn('SIMULATED_PRE_COMMIT_REJECT', fail_cli.stderr)
            # Target file IS now written on disk, yet HEAD has NOT advanced!
            archived_on_disk = list((repo / far.DEFAULT_ISSUED_SUBDIR).glob('*/*.json'))
            self.assertEqual(len(archived_on_disk), 1)
            self.assertEqual(
                subprocess.check_output(['git', '-C', str(repo), 'rev-parse', 'HEAD'], text=True).strip(),
                initial_head,
            )

            # Step 2: Remove failing hook and retry exact same --commit command -> MUST advance HEAD & return commit_sha!
            hook_file.unlink()
            subprocess.run(['git', 'config', '--unset', 'core.hooksPath'], cwd=repo, check=True)
            retry_cli = subprocess.run(
                [
                    sys.executable,
                    str(ROOT / 'scripts' / 'archive_and_review.py'),
                    'archive',
                    '--source-root', str(src),
                    '--data-repo', str(repo),
                    '--commit',
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(retry_cli.returncode, 0, retry_cli.stderr)
            receipt = json.loads(retry_cli.stdout)
            self.assertEqual(receipt['copied_count'], 0)
            self.assertEqual(receipt['skipped_existing_count'], 1)
            self.assertIsNotNone(receipt['commit_sha'])
            self.assertNotEqual(receipt['commit_sha'], initial_head)
            new_head = subprocess.check_output(['git', '-C', str(repo), 'rev-parse', 'HEAD'], text=True).strip()
            self.assertEqual(receipt['commit_sha'], new_head)
            committed = subprocess.check_output(
                ['git', '-C', str(repo), 'show', '--name-only', '--format=', 'HEAD'],
                text=True,
            ).strip().splitlines()
            self.assertEqual(committed, receipt['skipped_files'])
            self.assertNotIn('unrelated-pre-staged.txt', committed)
            status_after = subprocess.check_output(['git', '-C', str(repo), 'status', '--short'], text=True)
            self.assertIn('A  unrelated-pre-staged.txt', status_after)

    def test_unified_90_minute_result_certification_all_five_classes_and_idempotency(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            freezes = root / 'freezes'
            # Save 8 frozen fixtures to test every result certification class in one unified batch
            fixtures = [
                ('espn:8501', 'ita.1', 'Inter', 'Roma', '2-1', ('2-1', '1-1', '2-0'), 'home'),        # 1. Certified FT
                ('espn:8502', 'ger.dfb_pokal', 'Bayern', 'Hertha', '1-1', ('1-1', '2-1', '1-0'), 'draw'),  # 2a. AET w/ period_scores -> 90m 1-1
                ('espn:8503', 'ger.dfb_pokal', 'Kiel', 'Cologne', '2-2', ('2-2', '2-1', '1-1'), 'draw'),   # 2b. PEN w/ scoring_events -> 90m 2-2
                ('espn:8504', 'eng.1', 'Arsenal', 'Chelsea', '2-0', ('2-0', '1-0', '2-1'), 'home'),  # 3. Generic final score only
                ('espn:8505', 'esp.1', 'Sevilla', 'Betis', '1-0', ('1-0', '1-1', '2-0'), 'home'),    # 4a. Missing score_basis
                ('espn:8506', 'fra.1', 'Lyon', 'Nice', '1-0', ('1-0', '1-1', '2-0'), 'home'),        # 4b. Missing status / missing source
                ('espn:8507', 'ita.1', 'Milan', 'Lazio', '2-1', ('2-1', '1-1', '2-0'), 'home'),      # 5a. Postponed
                ('espn:8508', 'esp.1', 'Getafe', 'Valencia', '1-0', ('1-0', '1-1', '2-0'), 'home'),  # 5b. Conflicting results
            ]
            for mid, comp, h, a, pri, t3, wdl in fixtures:
                af.save(
                    _make_payload(comp=comp, primary=pri, top3=t3, wdl=wdl),
                    _make_fixture(mid, comp, h, a),
                    stage='prematch',
                    track='sharp-consensus-kernel',
                    root=freezes,
                )

            raw_entries = [
                # Class 1: Certified regular-time FT -> settles
                _ft('espn:8501', 2, 1, competition='ita.1', home='Inter', away='Roma'),
                # Class 2a: AET final 3-1, independent period_scores proves 90m = 1-1 -> settles on 1-1!
                {
                    'match_id': 'espn:8502',
                    'home_goals': 3,
                    'away_goals': 1,
                    'status': 'STATUS_FINAL_AET',
                    'source': 'https://site.api.espn.com/apis/site/v2/sports/soccer/ger.dfb_pokal/summary?event=8502',
                    'period_scores': {
                        'p1': {'home': 1, 'away': 0},
                        'p2': {'home': 0, 'away': 1},
                        'et': {'home': 2, 'away': 0},
                    },
                },
                # Class 2b: Penalties final 2-2 (shootout 7-8), independent scoring_events proves 90m = 2-2 -> settles on 2-2!
                {
                    'match_id': 'espn:8503',
                    'home_goals': 2,
                    'away_goals': 2,
                    'status': 'STATUS_FINAL_PEN',
                    'shootout_score': '7-8',
                    'source': 'https://site.api.espn.com/apis/site/v2/sports/soccer/ger.dfb_pokal/summary?event=8503',
                    'scoring_events': [
                        {'period': 1, 'side': 'home', 'scoringPlay': True},
                        {'period': 2, 'side': 'away', 'scoringPlay': True},
                        {'period': 2, 'side': 'home', 'scoringPlay': True},
                        {'period': 2, 'side': 'away', 'scoringPlay': True},
                    ],
                },
                # Class 3: Generic final score only -> MUST NOT enter settled denominator
                {
                    'match_id': 'espn:8504',
                    'home_goals': 2,
                    'away_goals': 0,
                    'status': 'final',
                    'source': 'https://example.org/generic-final',
                },
                # Class 4a: Missing/blank score_basis -> MUST NOT default to regulation_90!
                {
                    'match_id': 'espn:8505',
                    'home_goals': 1,
                    'away_goals': 0,
                    'score_basis': '   ',
                    'status': 'STATUS_FULL_TIME',
                    'source': 'https://site.api.espn.com/test',
                },
                # Class 4b: Missing status and missing source -> stays unsettled / INSUFFICIENT_RESULT_EVIDENCE
                {
                    'match_id': 'espn:8506',
                    'home_goals': 1,
                    'away_goals': 0,
                    'score_basis': 'regulation_90',
                },
                # Class 5a: Postponed -> explicitly classified, never scored as normal W/L
                {
                    'match_id': 'espn:8507',
                    'status': 'STATUS_POSTPONED',
                    'source': 'https://site.api.espn.com/test',
                },
                # Class 5b: Conflicting results for the exact same match_id -> CONFLICTING_RESULTS
                _ft('espn:8508', 1, 0),
                _ft('espn:8508', 2, 1),
            ]

            # Verify idempotency on certified FT and extracted AET/PEN results (must never lose regulation_90_evidence!)
            for entry in raw_entries[:3]:
                once = far.normalize_result(entry)
                self.assertIsNotNone(once)
                self.assertIsNotNone(once['regulation_90_evidence'])
                twice = far.normalize_result(once)
                self.assertEqual(twice, once)
                thrice = far.certify_result(twice)
                self.assertEqual(thrice, once)

            # Verify JSON, JSONL, and direct evaluate_records() all enforce the exact same certification rules!
            json_path = root / 'results.json'
            jsonl_path = root / 'results.jsonl'
            json_path.write_text(json.dumps(raw_entries), encoding='utf-8')
            jsonl_path.write_text('\n'.join(json.dumps(e) for e in raw_entries) + '\n', encoding='utf-8')

            for label, loaded in (
                ('json', far.load_results(json_path)),
                ('jsonl', far.load_results(jsonl_path)),
            ):
                with self.subTest(fmt=label):
                    self.assertEqual(sorted(loaded.keys()), ['espn:8501', 'espn:8502', 'espn:8503'])
                    report = far.evaluate_freezes(freezes, loaded)
                    ov = report['overall']
                    # ALL 8 matches remain in full-batch coverage!
                    self.assertEqual(ov['total_batch_count'], 8)
                    # ONLY the 3 certified 90-minute matches enter settled counts!
                    self.assertEqual(ov['settled_batch_count'], 3)
                    self.assertEqual(ov['eligible_settled_count'], 3)
                    self.assertEqual(ov['unsettled_count'], 5)
                    self.assertEqual(ov['top1_hits'], 3)
                    by_id = {m['match_id']: m for m in report['matches']}
                    self.assertEqual(by_id['espn:8501']['result_status'], 'CERTIFIED_REGULATION_90')
                    self.assertEqual(by_id['espn:8502']['actual_score'], '1-1')
                    self.assertEqual(by_id['espn:8502']['result_status'], 'CERTIFIED_REGULATION_90_EXTRACTED')
                    self.assertEqual(by_id['espn:8502']['regulation_90_evidence']['method'], 'period_scores')
                    self.assertEqual(by_id['espn:8503']['actual_score'], '2-2')
                    self.assertEqual(by_id['espn:8503']['result_status'], 'CERTIFIED_REGULATION_90_EXTRACTED')
                    self.assertEqual(by_id['espn:8503']['regulation_90_evidence']['method'], 'scoring_events')
                    self.assertEqual(by_id['espn:8504']['result_status'], 'UNVERIFIED_GENERIC_FINAL_SCORE')
                    self.assertFalse(by_id['espn:8504']['settled'])
                    self.assertEqual(by_id['espn:8505']['result_status'], 'INSUFFICIENT_RESULT_EVIDENCE')
                    self.assertIn('MISSING_SCORE_BASIS', by_id['espn:8505']['result_reasons'])
                    self.assertEqual(by_id['espn:8506']['result_status'], 'INSUFFICIENT_RESULT_EVIDENCE')
                    self.assertIn('MISSING_COMPLETION_STATUS', by_id['espn:8506']['result_reasons'])
                    self.assertIn('MISSING_RESULT_SOURCE', by_id['espn:8506']['result_reasons'])
                    self.assertEqual(by_id['espn:8507']['result_status'], 'POSTPONED')
                    self.assertFalse(by_id['espn:8507']['settled'])
                    self.assertEqual(by_id['espn:8508']['result_status'], 'CONFLICTING_RESULTS')
                    self.assertFalse(by_id['espn:8508']['settled'])

            # Direct evaluate_freezes() with raw un-normalized dict MUST reject missing score_basis & swapped identity!
            direct_raw = {
                'espn:8501': {'match_id': 'espn:8501', 'home_goals': 2, 'away_goals': 1, 'status': 'STATUS_FULL_TIME',
                              'score_basis': 'regulation_90', 'source': 'https://site.api.espn.com/test',
                              'home': 'Roma', 'away': 'Inter'},  # swapped home/away!
                'espn:8505': {'match_id': 'espn:8505', 'home_goals': 1, 'away_goals': 0},  # missing basis/status/source
                'espn:8507': {'match_id': 'espn:8507', 'status': 'abandoned', 'source': 'https://site.api.espn.com/test'},
                'espn:8508': {'match_id': 'espn:8508', 'status': 'cancelled', 'source': 'https://site.api.espn.com/test'},
            }
            direct_rep = far.evaluate_freezes(freezes, direct_raw)
            self.assertEqual(direct_rep['overall']['settled_batch_count'], 0)
            self.assertEqual(direct_rep['overall']['total_batch_count'], 8)
            direct_by_id = {m['match_id']: m for m in direct_rep['matches']}
            self.assertEqual(direct_by_id['espn:8501']['result_status'], 'RESULT_FIXTURE_IDENTITY_MISMATCH')
            self.assertIn('RESULT_TEAMS_SWAPPED', direct_by_id['espn:8501']['result_reasons'])
            self.assertEqual(direct_by_id['espn:8505']['result_status'], 'INSUFFICIENT_RESULT_EVIDENCE')
            self.assertEqual(direct_by_id['espn:8507']['result_status'], 'ABANDONED')
            self.assertEqual(direct_by_id['espn:8508']['result_status'], 'CANCELLED')

            # ESPN adapter fetch_espn_results() extracts 90-min score from summary keyEvents for STATUS_FINAL_PEN!
            class _FakeResp:
                def __init__(self, obj):
                    self._body = json.dumps(obj).encode('utf-8')
                def read(self):
                    return self._body
                def __enter__(self):
                    return self
                def __exit__(self, *a):
                    return False

            def fake_espn(req, timeout=15):
                url = req.full_url
                if '/summary?event=8503' in url:
                    return _FakeResp({
                        'header': {'competitions': [{
                            'status': {'type': {'name': 'STATUS_FINAL_PEN'}},
                            'competitors': [
                                {'homeAway': 'home', 'score': '2', 'shootoutScore': '7', 'team': {'id': '101', 'displayName': 'Kiel'}},
                                {'homeAway': 'away', 'score': '2', 'shootoutScore': '8', 'team': {'id': '202', 'displayName': 'Cologne'}},
                            ],
                        }]},
                        'keyEvents': [
                            {'scoringPlay': True, 'period': {'number': 1}, 'team': {'id': '101'}},
                            {'scoringPlay': True, 'period': {'number': 2}, 'team': {'id': '202'}},
                            {'scoringPlay': True, 'period': {'number': 2}, 'team': {'id': '101'}},
                            {'scoringPlay': True, 'period': {'number': 2}, 'team': {'id': '202'}},
                        ],
                    })
                return _FakeResp({
                    'events': [{
                        'id': '8503',
                        'competitions': [{
                            'status': {'type': {'name': 'STATUS_FINAL_PEN'}},
                            'competitors': [
                                {'homeAway': 'home', 'score': '2', 'team': {'id': '101', 'displayName': 'Kiel'}},
                                {'homeAway': 'away', 'score': '2', 'team': {'id': '202', 'displayName': 'Cologne'}},
                            ],
                        }],
                    }],
                })

            recs = [item['record'] for item in far.iter_freeze_records(freezes) if item['record']['match_id'] == 'espn:8503']
            with patch('urllib.request.urlopen', side_effect=fake_espn):
                fetched = far.fetch_espn_results(recs)
            self.assertIn('espn:8503', fetched)
            self.assertEqual(fetched['espn:8503']['score'], '2-2')
            self.assertEqual(fetched['espn:8503']['certification_status'], 'CERTIFIED_REGULATION_90_EXTRACTED')
            self.assertEqual(fetched['espn:8503']['regulation_90_evidence']['method'], 'espn_summary_events')
            # Re-normalizing fetched result is strictly idempotent and retains evidence!
            self.assertEqual(far.normalize_result(fetched['espn:8503']), fetched['espn:8503'])

    def test_adversarial_result_identity_shootout_self_asserted_evidence_merge_and_reasons_stability(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 1. P1-1: Swapped home_team/away_team MUST be rejected consistently across direct, load_results, and BOTH CLIs!
            f_swap_root = root / 'swap-freezes'
            fix_dl = _make_fixture('espn:8601', 'ger.1', 'Dortmund', 'Leipzig')
            af.save(_make_payload(comp='ger.1', primary='2-1', top3=('2-1', '1-1', '2-0'), wdl='home'),
                    fix_dl, stage='prematch', track='sharp-consensus-kernel', root=f_swap_root)
            swapped_entry = {
                'match_id': 'espn:8601',
                'home_team': 'Leipzig',
                'away_team': 'Dortmund',
                'score': '2-1',
                'status': 'STATUS_FULL_TIME',
                'score_basis': 'regulation_90',
                'source': 'https://site.api.espn.com/apis/site/v2/sports/soccer/ger.1/scoreboard',
            }
            direct_cert = far.certify_result(swapped_entry, expected_fixture=fix_dl)
            self.assertFalse(direct_cert['settleable'])
            self.assertIn('RESULT_TEAMS_SWAPPED', direct_cert['reasons'])

            swap_json = root / 'swap.json'
            swap_jsonl = root / 'swap.jsonl'
            swap_json.write_text(json.dumps([swapped_entry]), encoding='utf-8')
            swap_jsonl.write_text(json.dumps(swapped_entry) + '\n', encoding='utf-8')
            for fmt, path in (('json', swap_json), ('jsonl', swap_jsonl)):
                loaded = far.load_results(path)
                rep = far.evaluate_freezes(f_swap_root, loaded)
                self.assertEqual(rep['overall']['settled_batch_count'], 0, fmt)
                self.assertEqual(rep['matches'][0]['result_status'], 'RESULT_FIXTURE_IDENTITY_MISMATCH', fmt)
                self.assertIn('RESULT_TEAMS_SWAPPED', rep['matches'][0]['result_reasons'], fmt)

            out_cli = root / 'cli-out.json'
            for cli_cmd in (
                [sys.executable, str(ROOT / 'scripts/archive_and_review.py'), 'review', '--mode', 'batch'],
                [sys.executable, str(RUNTIME / 'single_model_review.py'), '--mode', 'batch'],
            ):
                proc = subprocess.run(
                    [*cli_cmd, '--freeze-root', str(f_swap_root), '--results', str(swap_json), '--out', str(out_cli)],
                    capture_output=True, text=True,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                cli_rep = json.loads(out_cli.read_bytes())
                self.assertEqual(cli_rep['overall']['settled_batch_count'], 0)
                self.assertIn('RESULT_TEAMS_SWAPPED', cli_rep['matches'][0]['result_reasons'])

            # Positive control with matching home_team/away_team settles cleanly
            ok_entry = dict(swapped_entry, home_team='Dortmund', away_team='Leipzig')
            ok_json = root / 'ok-swap.json'
            ok_json.write_text(json.dumps([ok_entry]), encoding='utf-8')
            rep_ok = far.evaluate_freezes(f_swap_root, far.load_results(ok_json))
            self.assertEqual(rep_ok['overall']['settled_batch_count'], 1)
            self.assertEqual(rep_ok['matches'][0]['result_status'], 'CERTIFIED_REGULATION_90')

            # 2. P1-2: Shootout-only period 5 events without final score MUST NOT certify as 0-0!
            f_pen_root = root / 'pen-freezes'
            fix_pen = _make_fixture('espn:8602', 'ger.dfb_pokal', 'Kiel', 'Hertha')
            af.save(_make_payload(comp='ger.dfb_pokal', primary='0-0', top3=('0-0', '1-1', '1-0'), wdl='draw', total_dir='under'),
                    fix_pen, stage='prematch', track='sharp-consensus-kernel', root=f_pen_root)
            shootout_only = {
                'match_id': 'espn:8602',
                'status': 'STATUS_FINAL_PEN',
                'source': 'https://site.api.espn.com/apis/site/v2/sports/soccer/ger.dfb_pokal/summary?event=8602',
                'scoring_events': [{'period': 5, 'side': 'home', 'scoringPlay': True}],
            }
            pen_json = root / 'shootout-only.json'
            pen_json.write_text(json.dumps([shootout_only]), encoding='utf-8')
            for cli_cmd in (
                [sys.executable, str(ROOT / 'scripts/archive_and_review.py'), 'review', '--mode', 'batch'],
                [sys.executable, str(RUNTIME / 'single_model_review.py'), '--mode', 'batch'],
            ):
                proc = subprocess.run(
                    [*cli_cmd, '--freeze-root', str(f_pen_root), '--results', str(pen_json), '--out', str(out_cli)],
                    capture_output=True, text=True,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                pen_rep = json.loads(out_cli.read_bytes())
                self.assertEqual(pen_rep['overall']['settled_batch_count'], 0)
                self.assertEqual(pen_rep['overall']['top1_hits'], 0)
                self.assertEqual(pen_rep['overall']['wdl_hits'], 0)
                self.assertEqual(pen_rep['overall']['asian_total']['win'], 0)
                self.assertEqual(pen_rep['matches'][0]['result_status'], 'AET_OR_PEN_MISSING_REG90_PROOF')

            # 3. P1-3: Self-asserted regulation_90_evidence CANNOT override real period_scores or certify alone!
            f_ev_root = root / 'ev-freezes'
            fix_ev = _make_fixture('espn:8603', 'ger.dfb_pokal', 'Bayern', 'Stuttgart')
            af.save(_make_payload(comp='ger.dfb_pokal', primary='2-1', top3=('2-1', '1-1', '2-0'), wdl='home'),
                    fix_ev, stage='prematch', track='sharp-consensus-kernel', root=f_ev_root)
            real_aet = {
                'match_id': 'espn:8603',
                'score': '2-1',
                'status': 'STATUS_FINAL_AET',
                'source': 'https://site.api.espn.com/test',
                'period_scores': {
                    'p1': {'home': 1, 'away': 0},
                    'p2': {'home': 0, 'away': 1},
                    'et': {'home': 1, 'away': 0},
                },
            }
            honest_cert = far.certify_result(real_aet)
            self.assertTrue(honest_cert['settleable'])
            self.assertEqual(honest_cert['score'], '1-1')

            forged_override = dict(real_aet, regulation_90_evidence={
                'method': 'period_scores',
                'regulation_90_score': '2-1',
            })
            forged_json = root / 'forged-ev.json'
            forged_json.write_text(json.dumps([forged_override]), encoding='utf-8')
            for cli_cmd in (
                [sys.executable, str(ROOT / 'scripts/archive_and_review.py'), 'review', '--mode', 'batch'],
                [sys.executable, str(RUNTIME / 'single_model_review.py'), '--mode', 'batch'],
            ):
                proc = subprocess.run(
                    [*cli_cmd, '--freeze-root', str(f_ev_root), '--results', str(forged_json), '--out', str(out_cli)],
                    capture_output=True, text=True,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                forged_rep = json.loads(out_cli.read_bytes())
                self.assertEqual(forged_rep['overall']['settled_batch_count'], 0)
                self.assertEqual(forged_rep['matches'][0]['result_status'], 'CONFLICTING_RESULTS')
                self.assertIn('CONFLICTING_REGULATION_90_EVIDENCE', forged_rep['matches'][0]['result_reasons'])

            summary_only_no_periods = {
                'match_id': 'espn:8603',
                'score': '2-1',
                'status': 'STATUS_FINAL_AET',
                'source': 'https://site.api.espn.com/test',
                'regulation_90_evidence': {'method': 'period_scores', 'regulation_90_score': '2-1'},
            }
            self.assertFalse(far.certify_result(summary_only_no_periods)['settleable'])

            # 4. P2-1: Same 90-minute score (1-1) from direct FT and AET period_scores merges cleanly!
            ft_11 = _ft('espn:8603', 1, 1, competition='ger.dfb_pokal', home='Bayern', away='Stuttgart')
            merged_map = far.collect_certified_results([ft_11, real_aet])
            self.assertIn('espn:8603', merged_map)
            self.assertNotIn('espn:8603', merged_map.non_settleable)
            self.assertEqual(merged_map['espn:8603']['score'], '1-1')
            rep_merged = far.evaluate_freezes(f_ev_root, merged_map)
            self.assertEqual(rep_merged['overall']['settled_batch_count'], 1)
            self.assertEqual(rep_merged['matches'][0]['actual_score'], '1-1')

            # Reverse order (AET extracted first, FT second) also merges cleanly!
            merged_rev = far.collect_certified_results([real_aet, ft_11])
            self.assertIn('espn:8603', merged_rev)
            self.assertEqual(merged_rev['espn:8603']['score'], '1-1')

            # 5. P3: Repeated certify_result() on non-settleable records has zero reasons drift!
            for raw_bad in (
                {'match_id': 'espn:8699', 'score': '1-0', 'status': 'STATUS_FULL_TIME', 'score_basis': 'regulation_90'},  # missing source
                {'match_id': 'espn:8699', 'score': '1-0', 'status': 'STATUS_FULL_TIME', 'source': 'https://site.api.espn.com/test'},  # missing score_basis
            ):
                c1 = far.certify_result(raw_bad)
                c2 = far.certify_result(c1)
                self.assertFalse(c1['settleable'])
                self.assertEqual(c1['certification_status'], c2['certification_status'])
                self.assertEqual(c1['reasons'], c2['reasons'])

    def test_quarter_line_flip_review_preserves_legacy_strict_and_uses_new_selected_direction(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            legacy_mid = 'espn:8701'
            new_mid = 'espn:8702'
            legacy_fix = _make_fixture(legacy_mid, 'eng.1', 'Arsenal', 'Chelsea', line=2.75)
            new_fix = _make_fixture(new_mid, 'eng.1', 'Liverpool', 'Everton', line=2.75)

            legacy_payload = _make_payload(comp='eng.1', total_line=2.75, total_dir='under')
            legacy_payload['full_win_total'] = {
                'line': 2.75,
                'strict_full_win_direction': 'under',
                'legacy_net_direction': 'over',
                'quarter_line_asymmetry_flip': True,
            }
            new_payload = _make_payload(comp='eng.1', total_line=2.75, total_dir='under')
            new_payload['full_win_total'] = {
                'line': 2.75,
                'strict_full_win_direction': 'under',
                'legacy_net_direction': 'over',
                'quarter_line_asymmetry_flip': True,
                'selected_direction': 'over',
                'direction_objective': 'legacy_net_balance',
            }

            af.save(legacy_payload, legacy_fix, stage='prematch', track='sharp-consensus-kernel', root=root)
            af.save(new_payload, new_fix, stage='prematch', track='sharp-consensus-kernel', root=root)

            # Both matches finish 3-1 (4 goals -> Over wins, Under loses).
            results = far.collect_certified_results([_ft(legacy_mid, 3, 1), _ft(new_mid, 3, 1)])
            report = far.evaluate_freezes(root, results)
            by_id = {row['match_id']: row for row in report['matches']}

            legacy_row = by_id[legacy_mid]
            self.assertEqual(legacy_row['predicted_total_direction'], 'under')
            self.assertEqual(legacy_row['asian_total_outcome'], 'loss')
            self.assertNotIn('selected_direction', legacy_row['model_full_win_total'])
            self.assertNotIn('direction_objective', legacy_row['model_full_win_total'])

            new_row = by_id[new_mid]
            self.assertEqual(new_row['predicted_total_direction'], 'over')
            self.assertEqual(new_row['asian_total_outcome'], 'win')
            self.assertEqual(new_row['model_full_win_total']['selected_direction'], 'over')
            self.assertEqual(new_row['model_full_win_total']['direction_objective'], 'legacy_net_balance')

            self.assertEqual(report['overall']['asian_total']['win'], 1)
            self.assertEqual(report['overall']['asian_total']['loss'], 1)

            flip_diag = report['market_diagnostics']['quarter_line_asymmetry_flip']
            self.assertEqual(flip_diag['all']['flag_counts']['true'], 2)
            self.assertEqual(flip_diag['all']['paired_count'], 2)
            self.assertEqual(flip_diag['all']['strict']['win'], 0)
            self.assertEqual(flip_diag['all']['legacy']['win'], 2)

    def test_total_line_types_and_strict_probability_boundaries(self):
        for line, expected in ((0, 'whole'), (3.0, 'whole'), (2.25, 'quarter'),
                               (2.5, 'half'), (3.75, 'quarter'), (2.50001, 'unknown')):
            with self.subTest(line=line):
                self.assertEqual(far._total_line_type(line), expected)
        for bad in (None, '2.5', True, False, float('nan'), float('inf'), float('-inf')):
            with self.subTest(bad=bad):
                self.assertEqual(far._total_line_type(bad), 'unknown')
                self.assertEqual(far._total_confidence_tier('AVAILABLE', 'half', bad), 'unknown')

        for line_type, prob, tier in (
            ('half', 0.55, 'high_conf_half_line'),
            ('half', 0.549999, 'medium_conf_half_line'),
            ('half', 0.50, 'medium_conf_half_line'),
            ('half', 0.499999, 'low_conf_quarter_or_whole'),
            ('whole', 0.70, 'low_conf_quarter_or_whole'),
            ('quarter', 0.70, 'low_conf_quarter_or_whole'),
            ('unknown', 0.70, 'unknown'),
        ):
            with self.subTest(line_type=line_type, prob=prob):
                self.assertEqual(far._total_confidence_tier('AVAILABLE', line_type, prob), tier)
        self.assertEqual(far._total_confidence_tier('ABSTAIN', 'half', 0.70), 'unknown')

    def test_strict_total_probability_requires_frozen_side_and_valid_win_mass(self):
        total = {'selected_direction': 'over', 'settlements': {'over': {'win': 0.6}}}
        self.assertIsNone(far._strict_full_win_probability('AVAILABLE', total))
        total['strict_full_win_direction'] = 'under'
        self.assertIsNone(far._strict_full_win_probability('AVAILABLE', total))
        for bad in (None, '0.60', True, -0.01, 1.01, float('nan'), float('inf')):
            with self.subTest(bad=bad):
                total['settlements']['under'] = {'win': bad}
                self.assertIsNone(far._strict_full_win_probability('AVAILABLE', total))
        total['settlements']['under'] = {'win': 0.0, 'half_win': 0.6}
        self.assertEqual(far._strict_full_win_probability('AVAILABLE', total), 0.0)
        self.assertIsNone(far._strict_full_win_probability('ABSTAIN', total))

    def test_total_buckets_preserve_picks_settlement_and_existing_buckets(self):
        cases = (
            # Strict probability describes under, but the actual selected pick is over.
            (2.5, 0.55, 'half', 'high_conf_half_line', 'win'),
            (2.5, 0.50, 'half', 'medium_conf_half_line', 'win'),
            (2.75, 0.60, 'quarter', 'low_conf_quarter_or_whole', 'half_win'),
            (3, 0.60, 'whole', 'low_conf_quarter_or_whole', 'push'),
            (2.5, None, 'half', 'unknown', 'win'),  # legacy, no settlements
            (None, None, 'unknown', 'unknown', None),  # abstained
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            results, originals = [], {}
            for i, (line, prob, *_) in enumerate(cases):
                mid = f'espn:{8900 + i}'
                fixture = _make_fixture(mid, 'ita.1', 'Inter', 'Roma', line=line)
                payload = _make_payload(status='AVAILABLE' if line is not None else 'ABSTAIN', total_line=line)
                if prob is not None:
                    payload['full_win_total'].update(
                        selected_direction='over', strict_full_win_direction='under',
                        settlements={'under': {'win': prob}, 'over': {'win': 0.40}},
                    )
                receipt = af.save(payload, fixture, stage='prematch', track='sharp-consensus-kernel', root=root)
                path = Path(receipt['path'])
                originals[path] = path.read_bytes()
                results.append(_ft(mid, 2, 1))

            certified = far.collect_certified_results(results)
            report = far.evaluate_freezes(root, certified)
            by_id = {row['match_id']: row for row in report['matches']}
            for i, (line, prob, kind, tier, result) in enumerate(cases):
                row = by_id[f'espn:{8900 + i}']
                self.assertEqual(row['total_line_type'], kind)
                self.assertEqual(row['strict_full_win_prob'], prob)
                self.assertEqual(row['total_confidence_tier'], tier)
                self.assertEqual(row['predicted_total_line'], line)
                self.assertEqual(row['predicted_total_direction'], 'over' if line is not None else None)
                self.assertEqual(row['asian_total_outcome'], result)

            buckets = report['buckets']
            types = buckets['total_line_type']
            tiers = buckets['total_confidence_tier']
            self.assertEqual({k: v['total_batch_count'] for k, v in types.items()},
                             {'half': 3, 'quarter': 1, 'whole': 1, 'unknown': 1})
            self.assertEqual(tiers['high_conf_half_line']['asian_total']['strict_full_win_rate'], 1.0)
            low = tiers['low_conf_quarter_or_whole']['asian_total']
            self.assertEqual((low['half_win'], low['push'], low['non_push_count'], low['strict_full_win']), (1, 1, 1, 0))
            self.assertEqual(tiers['unknown']['abstained_count'], 1)
            self.assertEqual(tiers['unknown']['total_batch_count'], 2)
            md = far.render_markdown(report)
            for key, groups in [('total_line_type', types), ('total_confidence_tier', tiers)]:
                table = md.split(f'(`{key}`)', 1)[1].split('\n#', 1)[0]
                for name in groups:
                    self.assertIn(f'| `{name}` |', table)

            with patch.object(far, '_strict_full_win_probability', return_value=None):
                without_probs = far.evaluate_freezes(root, certified)
            self.assertEqual(report['overall'], without_probs['overall'])
            for key in buckets.keys() - {'total_confidence_tier'}:
                self.assertEqual(buckets[key], without_probs['buckets'][key], key)
            self.assertEqual(originals, {path: path.read_bytes() for path in originals})

    def test_wdl_confidence_tier_buckets_boundaries_and_markdown_rendering(self):
        # Unit boundary checks for non-finite / malformed probabilities and exact 0.55 threshold.
        for bad in (None, float('nan'), float('inf'), float('-inf'), '0.60', True, False, -0.01, 1.01):
            with self.subTest(bad_prob=bad):
                prob = far._predicted_wdl_probability('AVAILABLE', 'home', {'home': bad, 'draw': 0.2, 'away': 0.2})
                self.assertIsNone(prob)
                self.assertEqual(far._wdl_confidence_tier('AVAILABLE', prob, 'none'), 'unknown')
        self.assertEqual(far._wdl_confidence_tier('AVAILABLE', 0.55, 'none'), 'high_conf_clean')
        self.assertEqual(far._wdl_confidence_tier('AVAILABLE', 0.55, 'watch'), 'high_conf_clean')
        self.assertEqual(far._wdl_confidence_tier('AVAILABLE', 0.55, 'unavailable'), 'high_conf_clean')
        self.assertEqual(far._wdl_confidence_tier('AVAILABLE', 0.55, 'high'), 'high_conf_upset_alert')
        self.assertEqual(far._wdl_confidence_tier('AVAILABLE', 0.549999, 'none'), 'low_conf_tossup')
        self.assertEqual(far._wdl_confidence_tier('AVAILABLE', 0.549999, 'high'), 'low_conf_tossup')
        self.assertEqual(far._wdl_confidence_tier('ABSTAIN', 0.80, 'none'), 'unknown')

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cases = (
                # 1. Exact 0.55 boundary with UP=none -> high_conf_clean (WDL hit)
                ('espn:8801', _make_payload(
                    comp='eng.1', wdl='home', wdl_probs={'home': 0.55, 'draw': 0.25, 'away': 0.20}, up_level='none',
                ), (2, 1), 0.55, 'high_conf_clean'),
                # 2. High conf (>=0.55) with UP=watch -> still high_conf_clean (WDL hit)
                ('espn:8802', _make_payload(
                    comp='eng.1', wdl='away', wdl_probs={'home': 0.18, 'draw': 0.22, 'away': 0.60},
                    up_level='watch', fav_side='away', primary='1-2', top3=('1-2', '0-1', '1-1'),
                ), (0, 2), 0.60, 'high_conf_clean'),
                # 3. High conf (>=0.55) with UP=high -> isolated in high_conf_upset_alert (WDL miss)
                ('espn:8803', _make_payload(
                    comp='eng.1', wdl='home', wdl_probs={'home': 0.62, 'draw': 0.21, 'away': 0.17}, up_level='high',
                ), (1, 1), 0.62, 'high_conf_upset_alert'),
                # 4. Just below 0.55 (0.5499) -> low_conf_tossup (even if UP=high)
                ('espn:8804', _make_payload(
                    comp='eng.1', wdl='home', wdl_probs={'home': 0.5499, 'draw': 0.2501, 'away': 0.20}, up_level='high',
                ), (1, 0), 0.5499, 'low_conf_tossup'),
                # 5. Missing wdl_probabilities -> unknown
                ('espn:8805', None, (2, 0), None, 'unknown'),
                # 6. ABSTAIN -> unknown
                ('espn:8806', _make_payload(status='ABSTAIN', comp='eng.1'), (0, 0), None, 'unknown'),
            )
            results = []
            for mid, payload, score, _exp_prob, _exp_tier in cases:
                fix = _make_fixture(mid, 'eng.1', 'Arsenal', 'Chelsea')
                if payload is None:
                    payload = _make_payload(comp='eng.1', wdl='home', up_level='none')
                    payload.pop('wdl_probabilities')
                af.save(payload, fix, stage='prematch', track='sharp-consensus-kernel', root=root)
                results.append(_ft(mid, *score))

            report = far.evaluate_freezes(root, far.collect_certified_results(results))
            by_id = {row['match_id']: row for row in report['matches']}
            for mid, _payload, _score, exp_prob, exp_tier in cases:
                self.assertEqual(by_id[mid]['predicted_wdl_probability'], exp_prob, mid)
                self.assertEqual(by_id[mid]['wdl_confidence_tier'], exp_tier, mid)

            buckets = report['buckets']['wdl_confidence_tier']
            self.assertEqual(set(buckets.keys()), {'high_conf_clean', 'high_conf_upset_alert', 'low_conf_tossup', 'unknown'})
            self.assertEqual(buckets['high_conf_clean']['total_batch_count'], 2)
            self.assertEqual(buckets['high_conf_clean']['wdl_hits'], 2)
            self.assertEqual(buckets['high_conf_clean']['wdl_rate'], 1.0)
            self.assertEqual(buckets['high_conf_upset_alert']['total_batch_count'], 1)
            self.assertEqual(buckets['high_conf_upset_alert']['wdl_hits'], 0)
            self.assertEqual(buckets['high_conf_upset_alert']['wdl_rate'], 0.0)
            self.assertEqual(buckets['low_conf_tossup']['total_batch_count'], 1)
            self.assertEqual(buckets['low_conf_tossup']['wdl_hits'], 1)
            self.assertEqual(buckets['unknown']['total_batch_count'], 2)
            self.assertEqual(buckets['unknown']['eligible_settled_count'], 1)
            self.assertEqual(buckets['unknown']['abstained_count'], 1)

            # Original alert buckets remain intact alongside wdl_confidence_tier.
            self.assertIn('high_scoring_alert', report['buckets'])
            self.assertIn('upset_alert', report['buckets'])

            md = far.render_markdown(report)
            self.assertIn('### 胜平负置信度×冷门预警分层 (`wdl_confidence_tier`)', md)
            for tier_name in ('high_conf_clean', 'high_conf_upset_alert', 'low_conf_tossup', 'unknown'):
                self.assertIn(f'| `{tier_name}` |', md)


if __name__ == '__main__':
    unittest.main()
