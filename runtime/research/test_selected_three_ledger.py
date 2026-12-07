"""Exercise first-selection batch identity and ordered seats through the public review entry point."""

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from runtime.test_single_model_review import _ft_result, _make_live_fixture
from runtime.prediction_service import run as run_prediction
from runtime.research.analysis_freeze import DEFAULT_TRACK, digest, save
from runtime.research.selected_three_ledger import INELIGIBLE, MISSING, PENDING, SETTLED, selected_three_markdown
from runtime.single_model_review import resolve_top3_eval_records, review_top3_selections


class SelectedThreeLedgerTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name) / 'freezes'
        self.kickoff = (datetime.now(timezone.utc) + timedelta(hours=3)).isoformat()

    def _issue_model(self, index, *, hs_high=False):
        pair = (('Arsenal', 'Everton'), ('Chelsea', 'Fulham'), ('Liverpool', 'Tottenham Hotspur'),
                ('Manchester United', 'Manchester City'), ('Newcastle United', 'Leeds United'),
                ('Aston Villa', 'Burnley'))[index - 1]
        fixture = _make_live_fixture(
            f'espn:{8700 + index}', 'eng.1', *pair, kickoff_at=self.kickoff, over_odds=1.96, under_odds=1.94,
            books=[
                ('Pinnacle', {'home': 1.90, 'draw': 3.45, 'away': 4.50}, {'over': 1.96, 'under': 1.94}),
                ('Bet365', {'home': 1.91, 'draw': 3.50, 'away': 4.40}, {'over': 1.95, 'under': 1.95}),
            ],
        )
        prediction = run_prediction(fixture)
        self.assertEqual(prediction['status'], 'AVAILABLE')
        if hs_high:
            prediction['match_alerts']['high_scoring_alert'] = {'status': 'AVAILABLE', 'level': 'high'}
        ref = save(prediction, fixture, stage='prematch', track=DEFAULT_TRACK, root=self.root)
        pick = self._pick(fixture, prediction, ref)
        final = _ft_result(fixture['match_id'], *map(int, prediction['primary'].split('-')))
        return fixture, prediction, pick, final

    @staticmethod
    def _pick(fixture, prediction, ref):
        return {
            'match_id': fixture['match_id'], 'single_model_reference': ref,
            'primary': prediction['primary'], 'top3': prediction['top3'], 'wdl': prediction['wdl'],
            'total_line': prediction['full_win_total']['line'],
            'total_direction': prediction['full_win_total']['strict_full_win_direction'],
        }

    def _issue_selection(self, batch_id, picks, *, label=None, revoked=False, legacy_id=False):
        payload = {'top3': [dict(item, rank=i) for i, item in enumerate(picks, 1)]}
        if not legacy_id:
            payload['batch_id'] = batch_id
        if revoked:
            payload['revoked'] = True
        fixture = {'match_id': label or batch_id, 'kickoff_at': self.kickoff,
                   'cutoff_at': datetime.now(timezone.utc).isoformat()}
        return save(payload, fixture, stage='prematch', track='top3-selection', root=self.root)

    def test_stable_first_version_keeps_same_match_in_different_batches(self):
        issued = [self._issue_model(index, hs_high=index == 1) for index in range(1, 4)]
        picks = [item[2] for item in issued]
        results = [item[3] for item in issued]
        batch_a = self._issue_selection('batch-a', picks, label='original-synthetic-fixture')

        fixture, model, _, _ = issued[0]
        alternate = next(score for score in model['top3'] if score != model['primary'])
        revised = dict(model, primary=alternate)
        revised_ref = save(revised, fixture, stage='prematch', track=DEFAULT_TRACK, root=self.root)
        other_picks = [picks[2], self._pick(fixture, revised, revised_ref), picks[1]]
        self._issue_selection('batch-b', other_picks)
        withdrawn = self._issue_selection('batch-a', [], label='new-synthetic-fixture', revoked=True)

        saved_first = json.loads(Path(batch_a['path']).read_bytes())
        saved_withdrawn = json.loads(Path(withdrawn['path']).read_bytes())
        self.assertEqual(saved_first['match_id'], 'batch-a')
        self.assertEqual(saved_first['selection_audit']['batch_id'], 'batch-a')
        self.assertEqual([slot['rank'] for slot in saved_first['selection_audit']['slots']], [1, 2, 3])
        self.assertEqual(saved_withdrawn['previous_sha256'], batch_a['sha256'])
        self.assertEqual(saved_withdrawn['revision'], 2)

        first = review_top3_selections(self.root, results)
        a, b = first['selected_three_batches']
        self.assertEqual([row['match_id'] for row in first['matches']], [p['match_id'] for p in picks + other_picks])
        self.assertEqual([slot['rank'] for slot in a['slots']], [1, 2, 3])
        self.assertEqual({slot['status'] for slot in a['slots']}, {SETTLED})
        self.assertEqual(a['first_selection']['record_sha256'], batch_a['sha256'])
        self.assertTrue(a['primary_3_of_3'])
        self.assertFalse(b['primary_3_of_3'])
        self.assertTrue(a['displayed_top3_3_of_3'])
        self.assertTrue(b['displayed_top3_3_of_3'])
        self.assertEqual(b['slots'][1]['model_reference']['record_sha256'], revised_ref['sha256'])
        self.assertEqual(a['hs_high_exclusion']['excluded_ranks'], [1])
        self.assertEqual(b['hs_high_exclusion']['excluded_ranks'], [2])
        self.assertEqual(a['slots'][0]['delivery']['status'], 'UNKNOWN')
        self.assertEqual(a['slots'][0]['qualification']['F']['status'], 'PASS')
        self.assertEqual(first['matches'][0]['qualification']['F']['status'], 'PASS')
        self.assertIsNone(first['matches'][0]['record_sha256'])

        summary = first['selected_three_summary']
        self.assertEqual(summary['registered_batches'], 2)
        self.assertEqual(summary['primary_complete_batches'], 2)
        self.assertEqual(summary['primary_3_of_3_batches'], 1)
        self.assertEqual(summary['primary_3_of_3_rate_complete'], 0.5)
        self.assertEqual(summary['delivery_confirmed_slots'], 0)
        self.assertEqual(summary['metrics']['primary']['hits'], 5)
        self.assertEqual(summary['metrics']['displayed_top3']['hits'], 6)
        self.assertEqual(summary['metrics']['wdl']['evaluated_slots'], 6)
        self.assertEqual(summary['metrics']['asian_total']['evaluated_slots'], 6)
        filtered = summary['hs_high_exclusion']
        self.assertEqual((filtered['registered_batches'], filtered['planned_slots'], filtered['excluded_slots']), (2, 6, 2))
        self.assertEqual((filtered['primary_complete_batches'], filtered['metrics']['primary']['evaluated_slots']), (0, 4))

        latest = review_top3_selections(self.root, results, revision_policy='latest')
        self.assertEqual(latest['selected_three_batches'], first['selected_three_batches'])
        self.assertEqual({row['batch_id'] for row in latest['matches']}, {'batch-b'})
        # Fetch can still obtain the immutable first selection while showing a later view.
        for_fetch, _ = resolve_top3_eval_records(self.root, revision_policy='latest', include_first_for_fetch=True)
        self.assertEqual(len(for_fetch), 6)
        self.assertIn('首次精选三场账本', '\n'.join(selected_three_markdown(first)))

    def test_absent_postponed_and_invalid_references_remain_in_denominator(self):
        _, _, pick, _ = self._issue_model(4)
        _, _, other, result = self._issue_model(5)
        sparse = self._issue_selection('sparse', [])
        self._issue_selection('postponed', [pick, other])
        old = self._issue_selection('historical', [other, pick])
        path = Path(old['path'])
        record = json.loads(path.read_bytes())
        record['payload']['top3'][1]['single_model_reference']['sha256'] = 'a' * 12
        record.pop('record_sha256')
        record['record_sha256'] = digest(record)
        path.write_text(json.dumps(record), encoding='utf-8')

        prior = json.loads(Path(sparse['path']).read_bytes())
        self.assertEqual(prior['selection_audit']['slots'], [{'rank': i, 'match_id': None, 'reference': None} for i in range(1, 4)])
        postponed = {'match_id': pick['match_id'], 'status': 'STATUS_POSTPONED', 'source': 'https://example.org/scoreboard'}
        report = review_top3_selections(self.root, [postponed, result])
        batches = {batch['batch_id']: batch for batch in report['selected_three_batches']}
        self.assertEqual([slot['status'] for slot in batches['sparse']['slots']], [MISSING, MISSING, MISSING])
        self.assertEqual([slot['status'] for slot in batches['postponed']['slots']], [PENDING, SETTLED, MISSING])
        self.assertEqual([slot['status'] for slot in batches['historical']['slots']], [SETTLED, INELIGIBLE, MISSING])
        summary = report['selected_three_summary']
        self.assertEqual((summary['registered_batches'], summary['planned_slots']), (3, 9))
        self.assertEqual(summary['slot_status_counts'], {SETTLED: 2, MISSING: 5, PENDING: 1, INELIGIBLE: 1, 'HS_HIGH_EXCLUDED': 0})
        self.assertEqual(summary['metrics']['primary']['evaluated_slots'], 2)
        self.assertIsNone(summary['primary_3_of_3_rate_complete'])
        self.assertEqual(summary['primary_3_of_3_rate_registered'], 0.0)

    def test_display_evidence_must_bind_the_version_and_precede_batch_kickoff(self):
        _, _, pick, result = self._issue_model(6)
        self._issue_selection('delivery', [pick])
        ref_sha = pick['single_model_reference']['sha256']
        sent = (datetime.fromisoformat(self.kickoff) - timedelta(seconds=1)).isoformat()

        for digest_value, sent_at, expected in ((ref_sha, sent, 'PASS'), (ref_sha, self.kickoff, 'FAIL'), ('b' * 64, sent, 'FAIL')):
            with self.subTest(expected=expected, sent_at=sent_at):
                receipt = {
                    'record_sha256': digest_value,
                    'dimension': {'status': 'PASS', 'evidence': {'sent_at': sent_at}, 'reasons': []},
                }
                with patch('runtime.single_model_review.resolve_first_display', return_value={pick['match_id']: receipt}):
                    report = review_top3_selections(self.root, [result])
                slot = report['selected_three_batches'][0]['slots'][0]
                self.assertEqual(slot['status'], SETTLED)
                self.assertEqual(slot['delivery']['status'], expected)
                self.assertEqual(report['selected_three_summary']['delivery_confirmed_slots'], int(expected == 'PASS'))

    def test_manifest_veto_reaches_both_original_slot_and_legacy_formal_score(self):
        _, _, pick, result = self._issue_model(1)
        self._issue_selection('manifest-veto', [pick])
        manifest = {'formal_kpi_eligible': False, 'match_ids': ['manifest-veto']}
        (self.root / 'manifest.json').write_text(json.dumps(manifest), encoding='utf-8')
        report = review_top3_selections(self.root, [result])
        slot = report['selected_three_batches'][0]['slots'][0]
        self.assertEqual(slot['status'], INELIGIBLE)
        self.assertEqual(slot['qualification']['Q']['status'], 'FAIL')
        self.assertFalse(report['matches'][0]['formal_kpi_eligible'])
        self.assertEqual(report['overall']['top1_evaluated_count'], 0)
        self.assertEqual(report['overall']['total_batch_count'], 1)

    def test_frozen_slot_refuses_a_replacement_with_another_valid_model_freeze(self):
        fixture, prediction, pick, result = self._issue_model(1)
        next_ref = save(prediction, fixture, stage='prematch', track=DEFAULT_TRACK, root=self.root)
        original = self._issue_selection('wrong-version', [pick])
        path = Path(original['path'])
        record = json.loads(path.read_bytes())
        record['payload']['top3'][0]['single_model_reference'] = next_ref
        record.pop('record_sha256')
        record['record_sha256'] = digest(record)
        path.write_text(json.dumps(record), encoding='utf-8')

        reviewed = review_top3_selections(self.root, [result])
        slot = reviewed['selected_three_batches'][0]['slots'][0]
        self.assertEqual(slot['status'], INELIGIBLE)
        self.assertIn('TOP3_FROZEN_SLOT_REFERENCE_MISMATCH', slot['reasons'])
        self.assertEqual(reviewed['overall']['top1_evaluated_count'], 0)
        self.assertIsNone(reviewed['matches'][0]['exact_primary_hit'])

    def test_implicit_historical_complete_batch_fetches_first_after_withdrawal(self):
        picks = [self._issue_model(index)[2] for index in (1, 2, 3)]
        self._issue_selection('old-slate-id', picks, legacy_id=True)
        self._issue_selection('old-slate-id', picks[:2], legacy_id=True)
        latest, removed = resolve_top3_eval_records(self.root, revision_policy='latest')
        first_plus_latest, _ = resolve_top3_eval_records(self.root, revision_policy='latest', include_first_for_fetch=True)
        self.assertEqual([rec['match_id'] for rec in latest], [p['match_id'] for p in picks[:2]])
        self.assertEqual(removed, [picks[2]['match_id']])
        self.assertEqual([rec['match_id'] for rec in first_plus_latest], [p['match_id'] for p in picks[:2] + picks])

    def test_revision_cannot_extend_the_original_batch_deadline(self):
        self._issue_selection('deadline', [])
        original_kickoff = datetime.fromisoformat(self.kickoff)
        self.kickoff = (original_kickoff + timedelta(hours=1)).isoformat()
        with patch('runtime.research.analysis_freeze.datetime') as clock:
            clock.fromisoformat.side_effect = datetime.fromisoformat
            clock.now.return_value = original_kickoff + timedelta(minutes=1)
            with self.assertRaisesRegex(ValueError, 'late prematch freeze'):
                self._issue_selection('deadline', [], label='rescheduled-batch-container')


if __name__ == '__main__':
    unittest.main()
