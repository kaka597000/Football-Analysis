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
    ARM_IDS, BASELINE_ARM, DRAW_AWARE_ARM, RETIRED_SHADOW_ARMS, TOP1_RERANK_ARM,
    TOP3_EXPANSION_ARM, VERSION, build_candidate_arms,
)
from runtime.research.score_market_features import score_market_features
from runtime.research.top1_rerank import rerank_top1_candidates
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
        self.assertIn(f'| 全批 | `{DRAW_AWARE_ARM}` | 胜平负 | 0/2（0.0%） / 0/2（0.0%） | 0/0（-） | 0/0（-） | 0/0（-） | 0 / 0 / 待累积 |',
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

        expected_active = (
            BASELINE_ARM, 'C_TT', 'C_Elo', 'D_top3_concentrated',
            DRAW_AWARE_ARM, TOP1_RERANK_ARM, TOP3_EXPANSION_ARM,
        )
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

    def test_top1_rerank_forward_pairing_tamper_rejection_and_legacy_missing_compatibility(self):
        def _with_dual_score_markets(fx, *, yes_odd, no_odd, over_odd, under_odd):
            ev_id = fx['market_snapshots'][0]['provider_match_id']
            quoted = fx['market_snapshots'][0]['quoted_at']
            url = (
                f'https://api.the-odds-api.com/v4/sports/soccer_epl/events/{ev_id}/odds'
                '?bookmakers=pinnacle,betfair_ex_uk&markets=btts,alternate_totals&oddsFormat=decimal'
            )
            ev = {
                'id': ev_id, 'sport_key': 'soccer_epl', 'commence_time': fx['kickoff_at'],
                'home_team': HOME, 'away_team': AWAY,
                'bookmakers': [
                    {
                        'key': 'pinnacle',
                        'markets': [
                            {'key': 'btts', 'last_update': quoted, 'outcomes': [
                                {'name': 'Yes', 'price': yes_odd}, {'name': 'No', 'price': no_odd},
                            ]},
                            {'key': 'alternate_totals', 'last_update': quoted, 'outcomes': [
                                {'name': 'Over', 'point': 1.5, 'price': over_odd},
                                {'name': 'Under', 'point': 1.5, 'price': under_odd},
                                {'name': 'Over', 'point': 2.5, 'price': over_odd},
                                {'name': 'Under', 'point': 2.5, 'price': under_odd},
                            ]},
                        ],
                    },
                    {
                        'key': 'betfair_ex_uk',
                        'markets': [
                            {'key': 'btts', 'last_update': quoted, 'outcomes': [
                                {'name': 'Yes', 'price': yes_odd + 0.02}, {'name': 'No', 'price': no_odd + 0.02},
                            ]},
                            {'key': 'alternate_totals', 'last_update': quoted, 'outcomes': [
                                {'name': 'Over', 'point': 1.5, 'price': over_odd + 0.02},
                                {'name': 'Under', 'point': 1.5, 'price': under_odd + 0.02},
                                {'name': 'Over', 'point': 2.5, 'price': over_odd + 0.02},
                                {'name': 'Under', 'point': 2.5, 'price': under_odd + 0.02},
                            ]},
                        ],
                    },
                ],
            }
            fx = copy.deepcopy(fx)
            fx['candidate_market_captures'] = [_capture(ev, stamp=fx['cutoff_at'], url=url)]
            return fx

        # Build 3 forward matches + 1 legacy pre-PR-E 7-arm freeze (missing F_top1_rerank)
        # Match 1 (espn:7301): F_top1_rerank promotes an alt score and the promoted score HITS -> gained_count=1
        # Match 2 (espn:7302): F_top1_rerank promotes an alt score, baseline score HITS -> lost_count=1
        # Match 3 (espn:7303): F_top1_rerank is AVAILABLE with mild signal (keeps baseline primary, changed_primary=False)
        # Match 4 (espn:7304): Pre-PR-E 7-arm legacy freeze (no F_top1_rerank key) -> gracefully marked MISSING
        base_h2h = {'home': 1.92, 'draw': 3.55, 'away': 4.15}
        probe_fx = _fixture('espn:7300', line=2.5, h2h=base_h2h)
        probe_out = _prediction(probe_fx)
        s0 = probe_out['primary']
        h0, a0 = map(int, s0.split('-'))
        s0_btts = (h0 >= 1 and a0 >= 1)
        strong_yes, strong_no = (3.40, 1.32) if s0_btts else (1.30, 3.60)
        strong_over, strong_under = (3.30, 1.34) if (h0 + a0) >= 2 else (1.32, 3.45)

        fx1 = _with_dual_score_markets(
            _fixture('espn:7301', line=2.5, h2h=base_h2h),
            yes_odd=strong_yes, no_odd=strong_no, over_odd=strong_over, under_odd=strong_under,
        )
        p1 = _prediction(fx1)
        f1_arm = _arm(p1, TOP1_RERANK_ARM)
        self.assertEqual(f1_arm['status'], 'AVAILABLE')
        self.assertTrue(f1_arm['changed_primary'])
        self.assertNotEqual(f1_arm['primary'], p1['primary'])
        self.assertEqual(set(f1_arm['top3']), set(p1['top3']))

        fx2 = _with_dual_score_markets(
            _fixture('espn:7302', line=2.5, h2h=base_h2h),
            yes_odd=strong_yes, no_odd=strong_no, over_odd=strong_over, under_odd=strong_under,
        )
        p2 = _prediction(fx2)
        self.assertTrue(_arm(p2, TOP1_RERANK_ARM)['changed_primary'])

        # Match 3: a historical F freeze. Replaying with today's defaults would change its primary.
        c1_mat = np.array(probe_out['model']['matrix'])
        h_idx, a_idx = np.indices(c1_mat.shape)
        c1_yes = float(np.sum(c1_mat[(h_idx >= 1) & (a_idx >= 1)]))
        neutral_yes = round(1.0 / (c1_yes * 1.02), 3)
        neutral_no = round(1.0 / ((1.0 - c1_yes) * 1.02), 3)
        fx3 = _with_dual_score_markets(
            _fixture('espn:7303', line=2.5, h2h=base_h2h),
            yes_odd=neutral_yes, no_odd=neutral_no, over_odd=1.90, under_odd=1.96,
        )
        p3 = _prediction(fx3)
        f3_arm = _arm(p3, TOP1_RERANK_ARM)
        self.assertEqual(f3_arm['status'], 'AVAILABLE')
        self.assertTrue(f3_arm['changed_primary'])
        legacy_params = dict(signal_weight=0.50, min_rerank_log_margin=0.05, signal_tilt_cap=0.25)
        legacy = rerank_top1_candidates(
            np.array(p3['model']['matrix']), p3['top3'], score_market_features(fx3), **legacy_params,
        )
        f3_arm.update(legacy_params)
        for key in ('primary', 'top3', 'rerank_applied', 'changed_primary', 'candidate_scores'):
            f3_arm[key] = legacy[key]
        self.assertFalse(f3_arm['changed_primary'])

        # Match 4: pre-PR-E legacy 7-arm freeze without F_top1_rerank
        fx4 = _fixture('espn:7304', line=2.5, native=True)
        p4 = _prediction(fx4)
        p4['candidate_arms']['arms'].pop(TOP1_RERANK_ARM)

        self.freeze(fx1, p1)
        self.freeze(fx2, p2)
        self.freeze(fx3, p3)
        self.freeze(fx4, p4)

        promoted_h, promoted_a = map(int, f1_arm['primary'].split('-'))
        results = {
            'espn:7301': _ft('espn:7301', promoted_h, promoted_a),  # F_top1_rerank hits, A misses -> gained
            'espn:7302': _ft('espn:7302', h0, a0),                  # A hits, F_top1_rerank misses -> lost
            'espn:7303': _ft('espn:7303', h0, a0),                  # Both hit (unchanged)
            'espn:7304': _ft('espn:7304', 2, 1),                    # Legacy freeze without F_top1_rerank
        }
        report = freeze_archive_review.evaluate_freezes(self.root, results)
        section = report['market_diagnostics']['candidate_arms']
        by_id = {row['match_id']: row for row in section['matches']}

        historical = by_id['espn:7303']['arms'][TOP1_RERANK_ARM]
        self.assertEqual(historical['status'], 'AVAILABLE')
        self.assertEqual(historical['picks']['top3'], p3['top3'])

        # Legacy freeze gracefully marks F_top1_rerank MISSING while preserving A-E
        self.assertEqual(by_id['espn:7304']['status'], 'AVAILABLE')
        self.assertEqual(
            by_id['espn:7304']['arms'][TOP1_RERANK_ARM],
            {'status': 'MISSING', 'reason': 'MISSING_FROZEN_ARM', 'picks': None, 'metrics': {}},
        )
        self.assertEqual(by_id['espn:7304']['arms'][BASELINE_ARM]['status'], 'AVAILABLE')
        self.assertEqual(by_id['espn:7304']['arms'][DRAW_AWARE_ARM]['status'], 'AVAILABLE')

        # Forward-paired stats for F_top1_rerank
        full_f = section['cohorts']['full_batch']['arms'][TOP1_RERANK_ARM]
        self.assertEqual(full_f['lifecycle_status'], 'ACTIVE')
        self.assertEqual((full_f['available_count'], full_f['missing_count'], full_f['invalid_count']), (3, 1, 0))
        self.assertEqual(full_f['changed_primary_count'], 2)
        self.assertEqual(full_f['changed_primary_settled_count'], 2)
        self.assertAlmostEqual(full_f['changed_primary_rate'], 2 / 3, places=6)
        top1 = full_f['metrics']['top1']
        self.assertEqual(
            (top1['paired_count'], top1['baseline_hits'], top1['candidate_hits'],
             top1['gained_count'], top1['lost_count'], top1['net_gain']),
            (3, 2, 2, 1, 1, 0),
        )
        # Top3, WDL, Asian total MUST have zero gain/loss vs A_baseline
        for unchanged in ('top3', 'wdl', 'asian_total'):
            m = full_f['metrics'][unchanged]
            self.assertEqual((m['gained_count'], m['lost_count'], m['net_gain']), (0, 0, 0), unchanged)

        # Tamper rejection on frozen F_top1_rerank
        tamper_cases = (
            ('unapproved_weight', lambda d: _arm(d, TOP1_RERANK_ARM).update(signal_weight=9.9)),
            ('negative_margin', lambda d: _arm(d, TOP1_RERANK_ARM).update(min_rerank_log_margin=-0.5)),
            ('mixed_profile', lambda d: _arm(d, TOP1_RERANK_ARM).update(min_rerank_log_margin=0.05)),
            ('wrong_cap', lambda d: _arm(d, TOP1_RERANK_ARM).update(signal_tilt_cap=0.24)),
            ('missing_cap', lambda d: _arm(d, TOP1_RERANK_ARM).pop('signal_tilt_cap')),
            ('bool_weight', lambda d: _arm(d, TOP1_RERANK_ARM).update(signal_weight=True)),
            ('bool_margin', lambda d: _arm(d, TOP1_RERANK_ARM).update(min_rerank_log_margin=False)),
            ('malformed_cap', lambda d: _arm(d, TOP1_RERANK_ARM).update(signal_tilt_cap=[])),
            ('relabelled_as_legacy', lambda d: _arm(d, TOP1_RERANK_ARM).update(legacy_params)),
            ('altered_top3_set', lambda d: _arm(d, TOP1_RERANK_ARM).update(top3=[f1_arm['primary'], '4-4', '3-3'])),
            ('altered_wdl', lambda d: _arm(d, TOP1_RERANK_ARM).update(wdl='away' if f1_arm['wdl'] != 'away' else 'home')),
            ('altered_total_dir', lambda d: _arm(d, TOP1_RERANK_ARM).update(
                total_direction='under' if f1_arm['total_direction'] == 'over' else 'over')),
            ('forged_rerank_flag', lambda d: _arm(d, TOP1_RERANK_ARM).update(rerank_applied=False)),
            ('forged_primary_against_replay', lambda d: _arm(d, TOP1_RERANK_ARM).update(
                primary=p1['primary'], top3=list(p1['top3']), rerank_applied=False, changed_primary=False)),
        )
        for label, mutate in tamper_cases:
            with self.subTest(tamper=label):
                forged = copy.deepcopy(p1)
                mutate(forged)
                troot = self.root / f'tamper-{label}'
                self.freeze(fx1, forged, root=troot)
                trep = freeze_archive_review.evaluate_freezes(troot, {'espn:7301': _ft('espn:7301', promoted_h, promoted_a)})
                tarm = trep['market_diagnostics']['candidate_arms']['matches'][0]['arms'][TOP1_RERANK_ARM]
                self.assertEqual(tarm['status'], 'INVALID')

    def test_top3_matrix_expansion_forward_pairing_tamper_rejection_and_legacy_missing_compatibility(self):
        def _with_dual_score_markets(fx, *, yes_odd, no_odd, alt_odds):
            ev_id = fx['market_snapshots'][0]['provider_match_id']
            quoted = fx['market_snapshots'][0]['quoted_at']
            url = (
                f'https://api.the-odds-api.com/v4/sports/soccer_epl/events/{ev_id}/odds'
                '?bookmakers=pinnacle,betfair_ex_uk&markets=btts,alternate_totals&oddsFormat=decimal'
            )
            pin_alt = []
            bf_alt = []
            for pt, ov, un in alt_odds:
                pin_alt.extend([
                    {'name': 'Over', 'point': pt, 'price': ov},
                    {'name': 'Under', 'point': pt, 'price': un},
                ])
                bf_alt.extend([
                    {'name': 'Over', 'point': pt, 'price': round(ov + 0.02, 3)},
                    {'name': 'Under', 'point': pt, 'price': round(un + 0.02, 3)},
                ])
            ev = {
                'id': ev_id, 'sport_key': 'soccer_epl', 'commence_time': fx['kickoff_at'],
                'home_team': HOME, 'away_team': AWAY,
                'bookmakers': [
                    {
                        'key': 'pinnacle',
                        'markets': [
                            {'key': 'btts', 'last_update': quoted, 'outcomes': [
                                {'name': 'Yes', 'price': yes_odd}, {'name': 'No', 'price': no_odd},
                            ]},
                            {'key': 'alternate_totals', 'last_update': quoted, 'outcomes': pin_alt},
                        ],
                    },
                    {
                        'key': 'betfair_ex_uk',
                        'markets': [
                            {'key': 'btts', 'last_update': quoted, 'outcomes': [
                                {'name': 'Yes', 'price': round(yes_odd + 0.02, 3)},
                                {'name': 'No', 'price': round(no_odd + 0.02, 3)},
                            ]},
                            {'key': 'alternate_totals', 'last_update': quoted, 'outcomes': bf_alt},
                        ],
                    },
                ],
            }
            fx = copy.deepcopy(fx)
            fx['candidate_market_captures'] = [_capture(ev, stamp=fx['cutoff_at'], url=url)]
            return fx

        # Match 1 (espn:7401): G_top3_matrix_expansion adds an alternate score that HITS -> Top3 gained=1
        # Match 2 (espn:7402): G_top3_matrix_expansion removes a baseline alternate that HITS -> Top3 lost=1
        # Match 3 (espn:7403): G_top3_matrix_expansion AVAILABLE with unchanged alternates -> settled, both hit
        # Match 4 (espn:7404): Pre-PR-F legacy 8-arm freeze (missing G_top3_matrix_expansion) -> MISSING
        base_h2h = {'home': 2.25, 'draw': 3.45, 'away': 3.30}
        strong_alt = [(0.5, 1.38, 3.45), (1.5, 1.92, 1.96), (2.5, 2.15, 1.75)]
        fx1 = _with_dual_score_markets(
            _fixture('espn:7401', line=2.5, h2h=base_h2h),
            yes_odd=3.85, no_odd=1.28, alt_odds=strong_alt,
        )
        p1 = _prediction(fx1)
        g1 = _arm(p1, TOP3_EXPANSION_ARM)
        self.assertEqual(g1['status'], 'AVAILABLE')
        self.assertEqual(g1['signals_used'], ['alternate_totals', 'btts'])
        self.assertEqual(g1['primary'], p1['primary'])
        self.assertEqual(g1['top3'][0], p1['primary'])
        self.assertTrue(g1['changed_alternates'])
        self.assertTrue(g1['added_scores'])
        self.assertTrue(g1['removed_scores'])

        fx2 = _with_dual_score_markets(
            _fixture('espn:7402', line=2.5, h2h=base_h2h),
            yes_odd=3.85, no_odd=1.28, alt_odds=strong_alt,
        )
        p2 = _prediction(fx2)
        g2 = _arm(p2, TOP3_EXPANSION_ARM)
        self.assertTrue(g2['changed_alternates'])

        # Match 3: fixture where D1 alternates match C1 top2 alternates closely so G keeps alternates unchanged
        probe_fx3 = _fixture('espn:7403', line=2.5, h2h={'home': 1.55, 'draw': 4.20, 'away': 6.00})
        probe_out3 = _prediction(probe_fx3)
        c1_mat3 = np.array(probe_out3['model']['matrix'])
        h_idx, a_idx = np.indices(c1_mat3.shape)
        c1_yes3 = float(np.sum(c1_mat3[(h_idx >= 1) & (a_idx >= 1)]))
        c1_ov25 = float(np.sum(c1_mat3[(h_idx + a_idx) >= 3]))
        fx3 = _with_dual_score_markets(
            probe_fx3,
            yes_odd=round(1.0 / (c1_yes3 * 1.02), 3),
            no_odd=round(1.0 / ((1.0 - c1_yes3) * 1.02), 3),
            alt_odds=[(2.5, round(1.0 / (c1_ov25 * 1.02), 3), round(1.0 / ((1.0 - c1_ov25) * 1.02), 3))],
        )
        p3 = _prediction(fx3)
        g3 = _arm(p3, TOP3_EXPANSION_ARM)
        self.assertEqual(g3['status'], 'AVAILABLE')
        self.assertFalse(g3['changed_alternates'])
        self.assertEqual(g3['added_scores'], [])
        self.assertEqual(g3['removed_scores'], [])

        # Match 4: Pre-PR-F 8-arm legacy freeze omitting G_top3_matrix_expansion
        fx4 = _fixture('espn:7404', line=2.5, native=True)
        p4 = _prediction(fx4)
        p4['candidate_arms']['arms'].pop(TOP3_EXPANSION_ARM)

        self.freeze(fx1, p1)
        self.freeze(fx2, p2)
        self.freeze(fx3, p3)
        self.freeze(fx4, p4)

        added_h, added_a = map(int, g1['added_scores'][0].split('-'))
        removed_h, removed_a = map(int, g2['removed_scores'][0].split('-'))
        p3_h, p3_a = map(int, p3['primary'].split('-'))
        results = {
            'espn:7401': _ft('espn:7401', added_h, added_a),      # G Top3 hits, A misses -> gained
            'espn:7402': _ft('espn:7402', removed_h, removed_a),  # A Top3 hits, G misses -> lost
            'espn:7403': _ft('espn:7403', p3_h, p3_a),            # Both hit (unchanged)
            'espn:7404': _ft('espn:7404', 2, 1),                  # Legacy 8-arm freeze
        }
        report = freeze_archive_review.evaluate_freezes(self.root, results)
        section = report['market_diagnostics']['candidate_arms']
        by_id = {row['match_id']: row for row in section['matches']}

        # Legacy 8-arm freeze gracefully marks G_top3_matrix_expansion MISSING with zero regression on A-F
        self.assertEqual(by_id['espn:7404']['status'], 'AVAILABLE')
        self.assertEqual(
            by_id['espn:7404']['arms'][TOP3_EXPANSION_ARM],
            {'status': 'MISSING', 'reason': 'MISSING_FROZEN_ARM', 'picks': None, 'metrics': {}},
        )
        self.assertEqual(by_id['espn:7404']['arms'][BASELINE_ARM]['status'], 'AVAILABLE')
        self.assertEqual(by_id['espn:7404']['arms'][DRAW_AWARE_ARM]['status'], 'AVAILABLE')
        self.assertEqual(by_id['espn:7404']['arms'][TOP1_RERANK_ARM]['status'], 'FALLBACK')

        # Forward-paired stats for G_top3_matrix_expansion
        full_g = section['cohorts']['full_batch']['arms'][TOP3_EXPANSION_ARM]
        self.assertEqual(full_g['lifecycle_status'], 'ACTIVE')
        self.assertEqual((full_g['available_count'], full_g['missing_count'], full_g['invalid_count']), (3, 1, 0))
        self.assertEqual(full_g['changed_primary_count'], 0)
        self.assertEqual(full_g['changed_alternates_count'], 2)
        self.assertEqual(full_g['changed_alternates_settled_count'], 2)
        self.assertAlmostEqual(full_g['changed_alternates_rate'], 2 / 3, places=6)
        top3_m = full_g['metrics']['top3']
        self.assertEqual(
            (top3_m['paired_count'], top3_m['baseline_hits'], top3_m['candidate_hits'],
             top3_m['gained_count'], top3_m['lost_count'], top3_m['net_gain']),
            (3, 2, 2, 1, 1, 0),
        )
        # Top1, WDL, Asian total MUST have zero gain/loss vs A_baseline
        for unchanged in ('top1', 'wdl', 'asian_total'):
            m = full_g['metrics'][unchanged]
            self.assertEqual((m['gained_count'], m['lost_count'], m['net_gain']), (0, 0, 0), unchanged)

        # Fail-closed tamper rejection on frozen G_top3_matrix_expansion
        tamper_cases = (
            ('altered_primary', lambda d: _arm(d, TOP3_EXPANSION_ARM).update(
                primary=g1['top3'][1], top3=[g1['top3'][1], g1['primary'], g1['top3'][2]])),
            ('altered_top3_alts', lambda d: _arm(d, TOP3_EXPANSION_ARM).update(
                top3=[g1['primary'], '4-4', '3-3'])),
            ('altered_wdl', lambda d: _arm(d, TOP3_EXPANSION_ARM).update(
                wdl='away' if g1['wdl'] != 'away' else 'home')),
            ('altered_total_dir', lambda d: _arm(d, TOP3_EXPANSION_ARM).update(
                total_direction='under' if g1['total_direction'] == 'over' else 'over')),
            ('altered_matrix_sha', lambda d: _arm(d, TOP3_EXPANSION_ARM).update(
                matrix_sha256='f' * 64, direction_matrix_sha256='f' * 64)),
            ('altered_direction_sha', lambda d: _arm(d, TOP3_EXPANSION_ARM).update(
                direction_matrix_sha256=p1['matrix_hash'])),
            ('altered_matrix_basis', lambda d: _arm(d, TOP3_EXPANSION_ARM).update(matrix_basis='C1')),
            ('forged_changed_flag', lambda d: _arm(d, TOP3_EXPANSION_ARM).update(changed_alternates=False)),
            ('forged_added_scores', lambda d: _arm(d, TOP3_EXPANSION_ARM).update(added_scores=[])),
            ('forged_total_goals_dist', lambda d: _arm(d, TOP3_EXPANSION_ARM)['total_goals_before_after']['after'].update({'0': 0.99})),
        )
        for label, mutate in tamper_cases:
            with self.subTest(tamper=label):
                forged = copy.deepcopy(p1)
                mutate(forged)
                troot = self.root / f'tamper-g-{label}'
                self.freeze(fx1, forged, root=troot)
                trep = freeze_archive_review.evaluate_freezes(troot, {'espn:7401': _ft('espn:7401', added_h, added_a)})
                tarm = trep['market_diagnostics']['candidate_arms']['matches'][0]['arms'][TOP3_EXPANSION_ARM]
                self.assertEqual(tarm['status'], 'INVALID', label)

        # Forged AVAILABLE G_top3_matrix_expansion on a fixture without eligible score markets -> INVALID on replay
        no_score_fx = _fixture('espn:7405', line=2.5, h2h=base_h2h)
        no_score_p = _prediction(no_score_fx)
        self.assertEqual(_arm(no_score_p, TOP3_EXPANSION_ARM)['status'], 'FALLBACK')
        forged_avail = copy.deepcopy(no_score_p)
        forged_avail['candidate_arms']['arms'][TOP3_EXPANSION_ARM] = copy.deepcopy(g1)
        froot = self.root / 'tamper-g-forged-available'
        self.freeze(no_score_fx, forged_avail, root=froot)
        frep = freeze_archive_review.evaluate_freezes(froot, {'espn:7405': _ft('espn:7405', added_h, added_a)})
        self.assertEqual(
            frep['market_diagnostics']['candidate_arms']['matches'][0]['arms'][TOP3_EXPANSION_ARM]['status'],
            'INVALID',
        )


if __name__ == '__main__':
    unittest.main()
