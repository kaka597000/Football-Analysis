"""Exercise native comparisons against verified archive records and public review outputs."""
import copy
from datetime import datetime, timedelta
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import numpy as np

from runtime import prediction_service
from runtime.sharp_consensus_kernel import SHAPE, score_picks, top_three_scores
from runtime.research import analysis_freeze, freeze_archive_review
from runtime.research.candidate_arms import (
    ARM_IDS, BASELINE_ARM, DRAW_AWARE_ARM, RETIRED_SHADOW_ARMS, VERSION, build_candidate_arms,
)
from runtime.research.test_candidate_elo import event, scoreboard
from runtime.research.test_candidate_market_features import _book, _capture, _market, _team_outcomes
from runtime.research.test_first_display_evidence import make_display_receipts
from runtime.research.test_freeze_archive_review import _ft, _make_fixture
from runtime.research.test_match_alerts import _retain_drift_capture, _snapshot


ROOT = Path(__file__).resolve().parents[2]
TRACK = freeze_archive_review.DEFAULT_SINGLE_MODEL_TRACK
HOME = 'Arsenal'
AWAY = 'Chelsea'
SOURCE = {'status': 'GIT_IDENTIFIED', 'commit': '1' * 40, 'worktree_dirty': False}


def _fixture(match_id, line=3.25, *, quote_age=8, native=False, past=False, h2h=None):
    fixture = _make_fixture(match_id, 'eng.1', HOME, AWAY, include_certified_quote=False)
    fixture['stage'] = 'regular'
    if past:
        for key in ('cutoff_at', 'kickoff_at'):
            fixture[key] = (datetime.fromisoformat(fixture[key]) - timedelta(days=1)).isoformat()
    quoted = (datetime.fromisoformat(fixture['cutoff_at']) - timedelta(minutes=quote_age)).isoformat()
    rows = [
        dict(_snapshot('Pinnacle', market, prices, line=market_line, quoted_at=quoted, query_time=fixture['cutoff_at']),
             match_id=match_id, provider_match_id=f"retained-{match_id.replace(':', '-')}")
        for market, prices, market_line in (
            ('1x2', h2h or {'home': 1.72, 'draw': 4.10, 'away': 4.60}, None),
            ('totals', {'over': 1.85, 'under': 2.02}, line),
        )
    ]
    _retain_drift_capture(fixture, *rows)
    fixture['market_snapshots'] = rows
    fixture['total_quote'] = dict(rows[1], market='asian_total', verified=True, over_odds=1.85, under_odds=2.02)
    if native:
        event_id = rows[0]['provider_match_id']
        url = f'https://api.the-odds-api.com/v4/sports/soccer_epl/events/{event_id}/odds?markets=team_totals'
        event = {'id': event_id, 'sport_key': 'soccer_epl', 'commence_time': fixture['kickoff_at'],
                 'home_team': HOME, 'away_team': AWAY,
                 'bookmakers': [_book(_market(outcomes=_team_outcomes(HOME, 1.5) + _team_outcomes(AWAY, .5),
                                              stamp=quoted), key='pinnacle')]}
        fixture['candidate_market_captures'] = [_capture(event, stamp=fixture['cutoff_at'], url=url)]
    return fixture


def _prediction(fixture, *, source=SOURCE):
    with patch.object(prediction_service, 'source_identity', return_value=source):
        return prediction_service.run(fixture)


def _arm(payload, name):
    return payload['candidate_arms']['arms'][name]


def _native_team_total(payload, scores):
    # Give the scoring fixture a deterministic alternative matrix with known outcomes.
    candidate = _arm(payload, 'C_TT')
    matrix = np.zeros(SHAPE)
    for score, probability in zip(scores, (.5, .3, .2)):
        home, away = map(int, score.split('-'))
        matrix[home, away] = probability
    picks = score_picks(matrix, line=candidate['line'])
    checksum = analysis_freeze.digest(matrix.tolist())
    candidate.update(matrix=matrix.tolist(), matrix_sha256=checksum, direction_matrix_sha256=checksum,
                     primary=picks['primary'], top3=top_three_scores(matrix), wdl=picks['wdl'],
                     wdl_probabilities=picks['wdl_probabilities'], total_direction=picks['total']['direction'],
                     total_settlements=picks['total']['settlements'])


class CandidateArmReviewTests(unittest.TestCase):
    def setUp(self):
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.temp = Path(workspace.name)
        self.root = self.temp / 'archive'

    def freeze(self, fixture, payload, *, track=TRACK, root=None):
        cutoff = datetime.fromisoformat(fixture['cutoff_at'])

        class RecordedAt(datetime):
            @classmethod
            def now(cls, tz=None):
                return (cutoff + timedelta(minutes=2)).astimezone(tz)

        with patch.object(analysis_freeze, 'datetime', RecordedAt):
            receipt = analysis_freeze.save(payload, fixture, stage='prematch', track=track, root=root or self.root)
        return json.loads(Path(receipt['path']).read_bytes())

    def review(self, results, **kwargs):
        report = freeze_archive_review.evaluate_freezes(self.root, results, **kwargs)
        return report['market_diagnostics']['candidate_arms']

    def test_native_pairs_have_shared_denominators_without_fallback_or_asian_push(self):
        cases = (
            ('espn:6101', 3.25, ('AVAILABLE', 'none'), (2, 1), ['2-1', '1-1', '1-0']),
            ('espn:6102', 3.25, ('AVAILABLE', 'high'), (1, 1), ['0-0', '0-1', '1-0']),
            ('espn:6103', 3.25, ('AVAILABLE', 'watch'), (1, 1), None),
            ('espn:6104', 3, ('UNAVAILABLE', 'none'), (2, 1), ['2-1', '2-0', '0-1']),
        )
        results = {}
        for match_id, line, hs, score, picks in cases:
            fixture = _fixture(match_id, line, native=picks is not None)
            payload = _prediction(fixture)
            status, level = hs
            payload['match_alerts']['high_scoring_alert'].update(status=status, level=level)
            if picks:
                self.assertEqual(_arm(payload, 'C_TT')['status'], 'AVAILABLE')
                _native_team_total(payload, picks)
            self.freeze(fixture, payload)
            results[match_id] = _ft(match_id, *score)

        section = self.review(results)
        self.assertEqual(section['version'], VERSION)
        groups = section['cohorts']
        self.assertEqual([groups[key]['match_count'] for key in ('full_batch', 'low_mid', 'high', 'unknown')], [4, 2, 1, 1])
        arm = groups['full_batch']['arms']['C_TT']
        self.assertEqual((arm['available_count'], arm['settled_count'], arm['fallback_count'], arm['fallback_settled_count']),
                         (3, 3, 1, 1))
        top1, top3, wdl, total = (arm['metrics'][key] for key in ('top1', 'top3', 'wdl', 'asian_total'))
        self.assertEqual((top1['paired_count'], top3['paired_count'], wdl['paired_count'], total['paired_count']), (3, 3, 3, 2))
        self.assertEqual((top1['baseline_hits'], top1['candidate_hits'], top1['gained_count'], top1['lost_count'],
                          top1['net_gain'], top1['batch_coverage']), (1, 2, 2, 1, 1, .75))
        self.assertEqual(top1['baseline_wilson_95'], [0.061492, 0.79234])
        self.assertEqual(top1['candidate_wilson_95'], [0.20766, 0.938508])
        self.assertEqual((total['quote_settled_count'], total['push_count'], total['baseline_hits'],
                          total['candidate_hits'], total['net_gain']), (3, 1, 0, 1, 1))
        self.assertEqual(total['baseline_outcomes']['half_loss'], 1)
        self.assertEqual(total['candidate_outcomes']['half_win'], 1)
        self.assertEqual(total['candidate_outcomes']['push'], 1)
        low_mid = groups['low_mid']['arms']['C_TT']
        self.assertEqual((low_mid['metrics']['top1']['baseline_hits'], low_mid['metrics']['top1']['candidate_hits']), (0, 1))
        for key in ('top1', 'top3'):
            metric = low_mid['metrics'][key]
            self.assertEqual((metric['paired_count'], metric['cohort_coverage'], metric['batch_coverage']), (1, .5, .25))

    def test_both_cli_outputs_use_first_qualified_model_and_historical_arms_stay_missing(self):
        fixture = _fixture('espn:6201', past=True)
        output = _prediction(fixture)
        self.freeze(fixture, dict(output, formal_kpi_eligible=False))
        first = self.freeze(fixture, output)
        last = self.freeze(fixture, {key: value for key, value in output.items() if key != 'candidate_arms'})

        historical = _fixture('espn:6202', past=True)
        new = _prediction(historical)
        old = self.freeze(historical, {key: value for key, value in new.items() if key != 'candidate_arms'})
        self.freeze(historical, new)
        results = self.temp / 'results.json'
        receipts = self.temp / 'receipts.json'
        results.write_text(json.dumps([_ft(fixture['match_id'], 2, 1), _ft(historical['match_id'], 2, 1)]))
        receipts.write_text(json.dumps(make_display_receipts(last, primary='2-1', wdl='主胜', total='小 3.25')))
        for cli in ((ROOT / 'scripts/archive_and_review.py', 'review'), (ROOT / 'runtime/single_model_review.py',)):
            with self.subTest(cli=cli):
                out, markdown = self.temp / 'report.json', self.temp / 'report.md'
                completed = subprocess.run(
                    [sys.executable, *cli, '--freeze-root', self.root, '--revision-policy', 'latest', '--results',
                     results, '--display-receipts', receipts, '--out', out, '--markdown-out', markdown],
                    text=True, capture_output=True, timeout=30,
                )
                self.assertEqual(completed.returncode, 0, completed.stderr)
                report = json.loads(out.read_bytes())
                model_row = report['formal_kpis']['model']['matches'][0]
                pub_row = report['formal_kpis']['publication']['matches'][0]
                self.assertEqual(model_row['record_sha256'], first['record_sha256'])
                self.assertEqual(pub_row['record_sha256'], last['record_sha256'])
                section = report['market_diagnostics']['candidate_arms']
                present, absent = section['matches']
                self.assertEqual(present['record_sha256'], first['record_sha256'])
                self.assertEqual(absent['record_sha256'], old['record_sha256'])
                self.assertEqual(absent['reason'], 'NO_FROZEN_CANDIDATE_ARMS')
                comparison = section['cohorts']['full_batch']['arms']['B_c2b_primary']['metrics']['top1']
                self.assertEqual((comparison['paired_count'], comparison['gained_count']), (1, 1))
                text = markdown.read_text(encoding='utf-8')
                self.assertIn('首次模型冻结候选臂同场复盘', text)
                self.assertIn('Wilson 95%', text)
                self.assertIn('实盘大小球全赢', text)

    def test_forged_candidate_binding_stays_out_of_the_pair(self):
        fixture = _fixture('espn:6301', native=True)
        output = _prediction(fixture)
        cases = (
            ('source', BASELINE_ARM, lambda data: data['candidate_arms'].update(source_commit='2' * 40)),
            ('match', BASELINE_ARM, lambda data: data['candidate_arms'].update(match_id='espn:9999')),
            ('fixture', BASELINE_ARM, lambda data: data['candidate_arms'].update(input_sha256='2' * 64)),
            ('matrix', BASELINE_ARM, lambda data: data['candidate_arms'].update(matrix_hash='2' * 64)),
            ('line', BASELINE_ARM, lambda data: data['candidate_arms'].update(line=3.5)),
            ('baseline', BASELINE_ARM, lambda data: _arm(data, BASELINE_ARM).update(wdl='away')),
            ('c2b', 'B_c2b_primary', lambda data: _arm(data, 'B_c2b_primary').update(matrix_sha256='2' * 64)),
            ('fallback', 'C_AH', lambda data: _arm(data, 'C_AH').update(wdl='away')),
            ('feature_hash', 'C_TT', lambda data: _arm(data, 'C_TT').update(matrix_sha256='2' * 64)),
            ('feature_picks', 'C_TT', lambda data: _arm(data, 'C_TT').update(top3=['1-1', '3-0', '0-1'])),
            ('feature_proof', 'C_TT', lambda data: _arm(data, 'C_TT').update(evidence={'quotes': []})),
            ('feature_source', 'C_TT', lambda data: _arm(data, 'C_TT')['evidence'].update(source={})),
            ('concentrated', 'D_top3_concentrated',
             lambda data: _arm(data, 'D_top3_concentrated').update(top3=['1-1', '0-0', '0-1'])),
            ('draw_aware_wdl', DRAW_AWARE_ARM, lambda data: _arm(data, DRAW_AWARE_ARM).update(wdl='draw')),
            ('draw_aware_flag', DRAW_AWARE_ARM,
             lambda data: _arm(data, DRAW_AWARE_ARM).update(draw_override_applied=True)),
            ('draw_aware_top3', DRAW_AWARE_ARM,
             lambda data: _arm(data, DRAW_AWARE_ARM).update(top3=['1-1', '0-0', '0-1'])),
            ('draw_aware_probs', DRAW_AWARE_ARM,
             lambda data: _arm(data, DRAW_AWARE_ARM)['wdl_probabilities'].update(draw=0.30)),
            ('draw_aware_basis', DRAW_AWARE_ARM,
             lambda data: _arm(data, DRAW_AWARE_ARM).update(matrix_basis='C2b')),
        )
        for label, name, tamper in cases:
            with self.subTest(label=label):
                payload = copy.deepcopy(output)
                tamper(payload)
                root = self.root / label
                self.freeze(fixture, payload, root=root)
                report = freeze_archive_review.evaluate_freezes(root, {fixture['match_id']: _ft(fixture['match_id'], 2, 1)})
                section = report['market_diagnostics']['candidate_arms']
                match = section['matches'][0]
                self.assertTrue(match['qualified_model'])
                self.assertEqual(match['arms'][name]['status'], 'INVALID')
                stats = section['cohorts']['full_batch']['arms'][name]['metrics']['top1']
                self.assertEqual(stats['paired_count'], 0)
                self.assertIsNone(stats['candidate_wilson_95'])

    def test_stale_quoted_line_with_otherwise_valid_source_cannot_pair(self):
        fixture = _fixture('espn:6401')
        payload = _prediction(fixture)
        stale = _fixture(fixture['match_id'], quote_age=90)
        checksum = analysis_freeze.digest(stale)
        payload.update(input=stale)
        payload['model']['input'] = stale
        payload['execution_audit']['fixture_sha256'] = checksum
        payload['candidate_arms'].update(input_sha256=checksum, cutoff_at=stale['cutoff_at'], kickoff_at=stale['kickoff_at'])
        self.freeze(stale, payload)
        section = self.review({stale['match_id']: _ft(stale['match_id'], 2, 1)})
        match = section['matches'][0]
        self.assertTrue(match['qualified_model'])
        self.assertEqual(match['reason'], 'CANDIDATE_TOTAL_QUOTE_BINDING_MISMATCH')
        self.assertEqual(match['arms'][BASELINE_ARM]['metrics'], {})

    def test_population_keeps_pending_abstained_missing_and_other_track_registrations(self):
        pending = _fixture('espn:6501')
        output = _prediction(pending)
        sharp = self.freeze(pending, output)
        self.freeze(pending, output, track='auxiliary')

        abstain = _make_fixture('espn:6502', 'eng.1', HOME, AWAY, include_certified_quote=False)
        self.freeze(abstain, _prediction(abstain))
        other_track = _fixture('espn:6503')
        self.freeze(other_track, _prediction(other_track), track='auxiliary')
        missing_id = 'espn:6504'
        results = {
            pending['match_id']: _ft(pending['match_id'], 0, 0, status='STATUS_IN_PROGRESS'),
            abstain['match_id']: _ft(abstain['match_id'], 1, 1),
            other_track['match_id']: _ft(other_track['match_id'], 2, 1),
        }
        section = self.review(results, match_ids=[*results, missing_id])
        full = section['cohorts']['full_batch']
        self.assertEqual((full['match_count'], full['settled_count'], full['pending_count'], full['abstain_count'],
                          full['missing_model_count']), (4, 2, 2, 1, 2))
        present, abstained, auxiliary, missing = section['matches']
        self.assertEqual(present['record_sha256'], sharp['record_sha256'])
        self.assertEqual((present['result']['state'], present['arms'][BASELINE_ARM]['status']), ('PENDING', 'AVAILABLE'))
        self.assertEqual(abstained['reason'], 'MODEL_ABSTAIN')
        self.assertEqual((auxiliary['reason'], missing['reason']), ('NO_ARCHIVED_SHARP_MODEL', 'NO_ARCHIVED_SHARP_MODEL'))
        baseline = full['arms'][BASELINE_ARM]
        self.assertEqual((baseline['available_count'], baseline['unavailable_count'], baseline['missing_count'],
                          baseline['pending_count'], baseline['metrics']['top1']['paired_count']), (1, 1, 2, 1, 0))

    def test_dirty_source_counts_frozen_native_arms_without_forward_pairing(self):
        fixture = _fixture('espn:6601')
        payload = _prediction(fixture, source=dict(SOURCE, worktree_dirty=True))
        record = self.freeze(fixture, payload)
        results = {fixture['match_id']: _ft(fixture['match_id'], 2, 1)}
        section = self.review(results)
        match = section['matches'][0]
        self.assertFalse(match['forward_pairable'])
        self.assertEqual(match['anchors']['forward_pairability_reason'], 'SOURCE_WORKTREE_DIRTY')
        arm = section['cohorts']['full_batch']['arms'][BASELINE_ARM]
        self.assertEqual((arm['available_count'], arm['settled_count'], arm['source_blocked_count'], arm['forward_pairable_count']),
                         (1, 1, 1, 0))
        self.assertEqual(arm['metrics']['top1']['paired_count'], 0)

        without_archive = freeze_archive_review.evaluate_records([record], results)
        absent = without_archive['market_diagnostics']['candidate_arms']['matches'][0]
        self.assertEqual(absent['reason'], 'NO_VERIFIED_PREMATCH_FREEZE')

    def test_invalid_regulation_result_cannot_pair_even_with_a_qualified_freeze(self):
        fixture = _fixture('espn:6701')
        self.freeze(fixture, _prediction(fixture))
        result = _ft(fixture['match_id'], 2, 1, home=AWAY, away=HOME)
        section = self.review({fixture['match_id']: result})
        self.assertEqual(section['matches'][0]['result']['state'], 'REJECTED')
        self.assertEqual(section['cohorts']['full_batch']['arms'][BASELINE_ARM]['rejected_result_count'], 1)
        self.assertEqual(section['cohorts']['full_batch']['arms'][BASELINE_ARM]['metrics']['top1']['paired_count'], 0)

    def test_frozen_elo_pairs_only_with_verified_history_at_its_original_cutoff(self):
        fixture = _fixture('espn:6801')
        cutoff = datetime.fromisoformat(fixture['cutoff_at'])
        fixture.update(home_id='espn:1', away_id='espn:2', elo_history=[
            scoreboard([event('6802', (cutoff - timedelta(days=2, hours=3)).isoformat(), 1, 3, (2, 0))],
                       (cutoff - timedelta(days=2)).isoformat()),
            scoreboard([event('6803', (cutoff - timedelta(days=1, hours=3)).isoformat(), 2, 4, (0, 1))],
                       (cutoff - timedelta(days=1)).isoformat()),
        ])
        prediction = _prediction(fixture)
        self.assertEqual(_arm(prediction, 'C_Elo')['status'], 'AVAILABLE')
        results = {fixture['match_id']: _ft(fixture['match_id'], 2, 1)}
        self.freeze(fixture, prediction)
        section = self.review(results)
        self.assertEqual(section['cohorts']['full_batch']['arms']['C_Elo']['metrics']['top1']['paired_count'], 1)

        forged = copy.deepcopy(prediction)
        _arm(forged, 'C_Elo')['evidence']['as_of'] = fixture['cutoff_at']
        alternate_root = self.temp / 'forged'
        self.freeze(fixture, forged, root=alternate_root)
        report = freeze_archive_review.evaluate_freezes(alternate_root, results)
        arm = report['market_diagnostics']['candidate_arms']['matches'][0]['arms']['C_Elo']
        self.assertEqual((arm['status'], arm['reason']), ('INVALID', 'CANDIDATE_FEATURE_EVIDENCE_MISMATCH'))

    def test_legacy_six_arm_freezes_mark_draw_aware_arm_missing_without_regression(self):
        results = {}
        for match_id, score in (('espn:6901', (2, 1)), ('espn:6902', (1, 1))):
            fixture = _fixture(match_id, native=True)
            payload = _prediction(fixture)
            payload['candidate_arms']['arms'].pop(DRAW_AWARE_ARM)
            self.freeze(fixture, payload)
            results[match_id] = _ft(match_id, *score)

        report = freeze_archive_review.evaluate_freezes(self.root, results)
        self.assertEqual(report['formal_kpis']['model']['overall']['eligible_settled_count'], 2)
        section = report['market_diagnostics']['candidate_arms']
        self.assertEqual(len(section['matches']), 2)
        for match in section['matches']:
            self.assertEqual(match['status'], 'AVAILABLE')
            self.assertTrue(match['forward_pairable'])
            self.assertEqual(match['arms'][DRAW_AWARE_ARM],
                             {'status': 'MISSING', 'reason': 'MISSING_FROZEN_ARM', 'picks': None, 'metrics': {}})
            for legacy in (BASELINE_ARM, 'B_c2b_primary', 'C_TT', 'D_top3_concentrated'):
                self.assertEqual(match['arms'][legacy]['status'], 'AVAILABLE', legacy)
        full_arms = section['cohorts']['full_batch']['arms']
        draw_arm = full_arms[DRAW_AWARE_ARM]
        self.assertEqual((draw_arm['available_count'], draw_arm['missing_count'], draw_arm['invalid_count']),
                         (0, 2, 0))
        self.assertEqual(draw_arm['reason_counts'], {'MISSING_FROZEN_ARM': 2})
        self.assertEqual(draw_arm['metrics']['wdl']['paired_count'], 0)
        self.assertIsNone(draw_arm['metrics']['wdl']['net_gain'])
        self.assertIsNone(draw_arm['metrics']['wdl']['candidate_wilson_95'])
        for legacy in (BASELINE_ARM, 'B_c2b_primary', 'C_TT', 'D_top3_concentrated'):
            self.assertEqual(full_arms[legacy]['available_count'], 2, legacy)
            self.assertEqual(full_arms[legacy]['metrics']['wdl']['paired_count'], 2, legacy)
        markdown = freeze_archive_review.render_markdown(report)
        self.assertIn(f'| 全批 | `{DRAW_AWARE_ARM}` | 0 / 0 / 0 / 2 / 0 |', markdown)
        self.assertIn(f'| 全批 | `{DRAW_AWARE_ARM}` | 胜平负 | 0/2（0.0%） / 0/2（0.0%） | 0/0（-） | 0/0（-） | 0 / 0 / 待累积 |',
                      markdown)

    def test_draw_aware_wdl_forward_pairing_gained_lost_and_net_gain(self):
        balanced = {'home': 2.55, 'draw': 3.30, 'away': 2.85}
        unbalanced = {'home': 1.72, 'draw': 4.10, 'away': 4.60}
        cases = (
            ('espn:7001', balanced, (1, 1), True, False),
            ('espn:7002', balanced, (2, 2), True, False),
            ('espn:7003', balanced, (2, 1), True, False),
            ('espn:7004', unbalanced, (2, 0), False, False),
            ('espn:7005', balanced, (1, 1), True, True),
        )
        results = {}
        for match_id, h2h, score, expected_override, legacy_six_arm in cases:
            fixture = _fixture(match_id, h2h=h2h)
            payload = _prediction(fixture)
            draw_arm = _arm(payload, DRAW_AWARE_ARM)
            self.assertIs(draw_arm['draw_override_applied'], expected_override)
            self.assertEqual(draw_arm['wdl'], 'draw' if expected_override else 'home')
            if legacy_six_arm:
                payload['candidate_arms']['arms'].pop(DRAW_AWARE_ARM)
            self.freeze(fixture, payload)
            results[match_id] = _ft(match_id, *score)

        report = freeze_archive_review.evaluate_freezes(self.root, results)
        full_arms = report['market_diagnostics']['candidate_arms']['cohorts']['full_batch']['arms']
        arm = full_arms[DRAW_AWARE_ARM]
        self.assertEqual((arm['available_count'], arm['settled_count'], arm['missing_count']), (4, 4, 1))
        wdl = arm['metrics']['wdl']
        self.assertEqual(
            (wdl['paired_count'], wdl['baseline_hits'], wdl['candidate_hits'],
             wdl['gained_count'], wdl['lost_count'], wdl['net_gain']),
            (4, 2, 3, 2, 1, 1),
        )
        self.assertAlmostEqual(wdl['cohort_coverage'], 0.8)
        self.assertAlmostEqual(wdl['batch_coverage'], 0.8)
        self.assertEqual(wdl['baseline_wilson_95'], [0.150039, 0.849961])
        self.assertEqual(wdl['candidate_wilson_95'], [0.300642, 0.954413])
        for unchanged in ('top1', 'top3', 'asian_total'):
            stats = arm['metrics'][unchanged]
            self.assertEqual((stats['gained_count'], stats['lost_count'], stats['net_gain']), (0, 0, 0), unchanged)
        markdown = freeze_archive_review.render_markdown(report)
        self.assertIn(f'| 全批 | `{DRAW_AWARE_ARM}` | 胜平负 | 4/5（80.0%） / 4/5（80.0%） |', markdown)
        self.assertIn('| 2 / 1 / +1 |', markdown)

    def test_quarter_line_flip_legacy_and_new_freezes_review_without_mismatch(self):
        # Quarter line 2.75 with over 1.83 / under 1.95 triggers quarter_line_asymmetry_flip=True
        # (strict_full_win_direction='under' vs legacy_net_direction='over').
        def flip_fixture(match_id):
            fx = _fixture(match_id, line=2.75, native=True, h2h={'home': 1.60, 'draw': 4.00, 'away': 5.00})
            for row in fx['market_snapshots']:
                if row['market'] == 'totals':
                    row['decimal_odds'] = {'over': 1.83, 'under': 1.95}
            fx['quote_source_evidence'] = {}
            _retain_drift_capture(fx, *fx['market_snapshots'])
            fx['total_quote'] = dict(
                fx['market_snapshots'][1], market='asian_total', verified=True, over_odds=1.83, under_odds=1.95,
            )
            return fx

        # 1. Legacy freeze (pre-rollback: no selected_direction, no direction_objective).
        legacy_fx = flip_fixture('espn:7101')
        legacy_payload = _prediction(legacy_fx)
        self.assertTrue(legacy_payload['full_win_total']['quarter_line_asymmetry_flip'])
        self.assertEqual(legacy_payload['full_win_total']['strict_full_win_direction'], 'under')
        self.assertEqual(legacy_payload['full_win_total']['legacy_net_direction'], 'over')
        for holder in (legacy_payload, legacy_payload['model']):
            holder['full_win_total'].pop('selected_direction', None)
            holder['full_win_total'].pop('direction_objective', None)
        legacy_payload['candidate_arms'] = build_candidate_arms(legacy_payload, legacy_fx)
        self.assertEqual(legacy_payload['candidate_arms']['arms'][BASELINE_ARM]['total_direction'], 'under')
        self.assertEqual(legacy_payload['candidate_arms']['arms']['C_TT']['status'], 'AVAILABLE')
        self.freeze(legacy_fx, legacy_payload)

        # 2. New freeze (post-rollback: selected_direction='over', direction_objective='legacy_net_balance').
        new_fx = flip_fixture('espn:7102')
        new_payload = _prediction(new_fx)
        self.assertEqual(new_payload['full_win_total']['selected_direction'], 'over')
        self.assertEqual(new_payload['full_win_total']['direction_objective'], 'legacy_net_balance')
        self.assertEqual(new_payload['candidate_arms']['arms'][BASELINE_ARM]['total_direction'], 'over')
        self.assertEqual(new_payload['candidate_arms']['arms']['C_TT']['status'], 'AVAILABLE')
        self.freeze(new_fx, new_payload)

        # Legacy wins Under on 1-0; new wins Over on 3-1.
        results = {'espn:7101': _ft('espn:7101', 1, 0), 'espn:7102': _ft('espn:7102', 3, 1)}
        report = freeze_archive_review.evaluate_freezes(self.root, results)
        self.assertEqual(report['formal_kpis']['model']['overall']['eligible_settled_count'], 2)
        self.assertEqual(report['formal_kpis']['model']['overall']['asian_total']['win'], 2)

        section = report['market_diagnostics']['candidate_arms']
        by_id = {row['match_id']: row for row in section['matches']}
        self.assertEqual(by_id['espn:7101']['status'], 'AVAILABLE')
        self.assertIsNone(by_id['espn:7101']['reason'])
        self.assertEqual(by_id['espn:7101']['arms'][BASELINE_ARM]['status'], 'AVAILABLE')
        self.assertEqual(by_id['espn:7101']['arms'][BASELINE_ARM]['picks']['total_direction'], 'under')
        self.assertEqual(by_id['espn:7101']['arms']['C_TT']['status'], 'AVAILABLE')

        self.assertEqual(by_id['espn:7102']['status'], 'AVAILABLE')
        self.assertIsNone(by_id['espn:7102']['reason'])
        self.assertEqual(by_id['espn:7102']['arms'][BASELINE_ARM]['status'], 'AVAILABLE')
        self.assertEqual(by_id['espn:7102']['arms'][BASELINE_ARM]['picks']['total_direction'], 'over')
        self.assertEqual(by_id['espn:7102']['arms']['C_TT']['status'], 'AVAILABLE')

        ct_total = section['cohorts']['full_batch']['arms']['C_TT']['metrics']['asian_total']
        self.assertEqual(ct_total['paired_count'], 2)
        self.assertEqual(ct_total['baseline_hits'], 2)

        # Tampering a legacy freeze's A_baseline total_direction from 'under' to 'over' must fail closed.
        forged = copy.deepcopy(legacy_payload)
        forged['candidate_arms']['arms'][BASELINE_ARM]['total_direction'] = 'over'
        forged_root = self.root / 'forged-legacy-flip'
        self.freeze(legacy_fx, forged, root=forged_root)
        forged_report = freeze_archive_review.evaluate_freezes(forged_root, {'espn:7101': _ft('espn:7101', 1, 0)})
        forged_arm = forged_report['market_diagnostics']['candidate_arms']['matches'][0]['arms'][BASELINE_ARM]
        self.assertEqual(forged_arm['status'], 'INVALID')

    def test_retired_shadow_arms_keep_historical_compatibility_and_markdown_ordering(self):
        self.assertEqual(RETIRED_SHADOW_ARMS, frozenset({'B_c2b_primary', 'C_AH'}))
        for retired in RETIRED_SHADOW_ARMS:
            self.assertIn(retired, ARM_IDS)

        # Mix a modern 7-arm freeze and a legacy 6-arm freeze (no E_draw_aware_wdl, no selected_direction).
        modern_fx = _fixture('espn:7201', line=2.5, native=True)
        modern_payload = _prediction(modern_fx)
        self.freeze(modern_fx, modern_payload)

        legacy_fx = _fixture('espn:7202', line=2.5, native=True)
        legacy_payload = _prediction(legacy_fx)
        for holder in (legacy_payload, legacy_payload['model']):
            holder['full_win_total'].pop('selected_direction', None)
            holder['full_win_total'].pop('direction_objective', None)
        legacy_payload['candidate_arms'] = build_candidate_arms(legacy_payload, legacy_fx)
        legacy_payload['candidate_arms']['arms'].pop(DRAW_AWARE_ARM)
        self.freeze(legacy_fx, legacy_payload)

        results = {'espn:7201': _ft('espn:7201', 2, 1), 'espn:7202': _ft('espn:7202', 1, 1)}
        report = freeze_archive_review.evaluate_freezes(self.root, results)
        section = report['market_diagnostics']['candidate_arms']

        # Both historical and new freezes remain fully validated (zero regression for retired arms).
        for match in section['matches']:
            self.assertEqual(match['status'], 'AVAILABLE')
            self.assertEqual(match['arms']['B_c2b_primary']['status'], 'AVAILABLE')
            self.assertEqual(match['arms']['C_AH']['status'], 'FALLBACK')

        expected_active = (BASELINE_ARM, 'C_TT', 'C_Elo', 'D_top3_concentrated', DRAW_AWARE_ARM)
        expected_retired = ('B_c2b_primary', 'C_AH')
        for cohort in section['cohorts'].values():
            arms = cohort['arms']
            self.assertEqual(tuple(arms.keys()), ARM_IDS)
            for name in expected_active:
                self.assertEqual(arms[name]['lifecycle_status'], 'ACTIVE', name)
            for name in expected_retired:
                self.assertEqual(arms[name]['lifecycle_status'], 'RETIRED', name)

        full_arms = section['cohorts']['full_batch']['arms']
        self.assertEqual(full_arms['B_c2b_primary']['available_count'], 2)
        self.assertEqual(full_arms['B_c2b_primary']['metrics']['top1']['paired_count'], 2)
        self.assertEqual(full_arms['C_AH']['fallback_count'], 2)

        markdown = freeze_archive_review.render_markdown(report)
        section_start = markdown.index('### 首次模型冻结候选臂同场复盘')
        cand_md = markdown[section_start:]

        # Extract the three candidate-arm tables (status, paired metrics, Asian total outcomes)
        # and verify ACTIVE arms appear before RETIRED arms with explicit （已退役） labels.
        status_header = '| 分组 | 冻结臂 | 可用 / 回退 / 不可用 / 缺失 / 无效 | 可用中已结算 / 待结算 / 赛果未通过 | 回退中已结算 / 待结算 / 赛果未通过 |'
        status_block = cand_md.split(status_header, 1)[1].split('\n\n', 1)[0].splitlines()[2:]
        status_rows = [
            line.split('|')[2].strip()
            for line in status_block
            if line.startswith('| 全批 | ')
        ]
        expected_labels = [
            *(f'`{name}`' for name in expected_active),
            *(f'`{name}`（已退役）' for name in expected_retired),
        ]
        self.assertEqual(status_rows, expected_labels)

        top1_metric_rows = [
            line.split('|')[2].strip()
            for line in cand_md.splitlines()
            if line.startswith('| 全批 | ') and ' | Top1 | ' in line
        ]
        self.assertEqual(top1_metric_rows, expected_labels)

        total_header = '| 全批实盘配对 | 有效结算 / 非走盘 | A（全赢 / 半赢 / 走盘 / 半输 / 全输） | 候选（同序） |'
        total_block = cand_md.split(total_header, 1)[1].splitlines()[2:]
        total_rows = [line.split('|')[1].strip() for line in total_block if line.startswith('| ')]
        self.assertEqual(total_rows[:len(expected_labels)], expected_labels)


if __name__ == '__main__':
    unittest.main()
