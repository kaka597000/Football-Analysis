"""Exercise qualification and first delivery through both public review commands."""
from contextlib import redirect_stdout
import io
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
for path in (str(ROOT), str(ROOT / 'runtime')):
    if path not in sys.path:
        sys.path.insert(0, path)

from runtime import single_model_review
from runtime.research import analysis_freeze as freezes
from runtime.research import freeze_archive_review as review
from runtime.research import test_freeze_archive_review as fixtures
from runtime.research.test_first_display_evidence import make_display_receipts, make_selection_display_receipts
from runtime.research.test_published_freeze_reference import make_published_freezes


TRACK = review.DEFAULT_SINGLE_MODEL_TRACK
MID = 'espn:10489'


def _add_shadow_arms(payload, *, hedge, diversified):
    payload['version'] = 'WCPP-SHARP-KERNEL-1'
    payload['matrix'] = [[1 / 16] * 4 for _ in range(4)]
    d1 = payload['decoupled_top3']
    payload['match_alerts']['shadow_top3_arms'] = {
        'version': 'WCPP-ALERT-TOP3-1',
        'status': 'AVAILABLE',
        'baseline_d1': list(d1),
        'upset_hedge_top3': [*d1[:2], hedge],
        'diversified_top3': [*d1[:2], diversified],
    }
    return payload


class Yesterday(datetime):
    @classmethod
    def now(cls, tz=None):
        return datetime(2026, 1, 21, 10, tzinfo=timezone.utc).astimezone(tz)


class DualReviewLedgerTests(unittest.TestCase):
    def setUp(self):
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.tmp = Path(workspace.name)
        self.root = self.tmp / 'freezes'
        with patch.object(fixtures, 'datetime', Yesterday):
            self.fixture = fixtures._make_fixture(MID, 'ita.1', 'Inter', 'Roma')
        self.results = {MID: fixtures._ft(MID, 2, 1)}

    def freeze(self, primary, *, eligible=True, displayed=None):
        top3 = [primary, '1-0', '0-1']
        payload = fixtures._make_payload(primary=primary, top3=top3, wdl='away',
                                         total_dir='under', formal_kpi_eligible=eligible)
        if displayed:
            payload['displayed_output'] = displayed
        return self.freeze_payload(payload)

    def freeze_payload(self, payload):
        with patch.object(freezes, 'datetime', Yesterday):
            receipt = freezes.save(payload, self.fixture, stage='prematch', track=TRACK, root=self.root)
        return json.loads(Path(receipt['path']).read_bytes())

    def run_public(self, receipts, *, mode='batch', revision_policy='first'):
        result = self.tmp / 'result.json'
        channel = self.tmp / 'channel.json'
        out, md = self.tmp / 'report.json', self.tmp / 'report.md'
        result.write_text(json.dumps(list(self.results.values())), encoding='utf-8')
        channel.write_text(json.dumps(receipts), encoding='utf-8')
        for entry in ([ROOT / 'scripts/archive_and_review.py', 'review'], [ROOT / 'runtime/single_model_review.py']):
            cli = subprocess.run([sys.executable, *entry, '--mode', mode, '--freeze-root', self.root,
                                  '--revision-policy', revision_policy,
                                  '--results', result, '--display-receipts', channel, '--out', out, '--markdown-out', md],
                                 text=True, capture_output=True)
            self.assertEqual(cli.returncode, 0, cli.stderr)
            self.assertIn('formal_kpis', json.loads(cli.stdout))
            self.assertIn('发布正式', md.read_text(encoding='utf-8'))
            yield json.loads(out.read_bytes())

    def test_first_model_and_first_visible_revision_are_scored_independently_in_both_clis(self):
        first = self.freeze('1-1', displayed={'primary': '4-0', 'top3': ['4-0', '3-0', '2-0']})
        second = self.freeze('0-0')
        bundle = make_display_receipts(second, primary='2-1', wdl='主胜', total='大 2.5')
        for report in self.run_public(bundle):
            model, publication = (report['formal_kpis'][k] for k in ('model', 'publication'))
            for scope, sha, primary, hits in ((model, first['record_sha256'], '1-1', 0),
                                              (publication, second['record_sha256'], '2-1', 1)):
                stats, row = scope['overall'], scope['matches'][0]
                self.assertEqual((row['record_sha256'], row['predicted_primary']), (sha, primary))
                self.assertEqual((stats['total_batch_count'], stats['eligible_settled_count']), (1, 1))
                for metric in ('top1', 'top3', 'wdl'):
                    self.assertEqual((stats[metric + '_hits'], stats[metric + '_evaluated_count']), (hits, 1))
                self.assertEqual((stats['asian_total']['win'], stats['asian_total']['non_push_count']), (hits, 1))
                for key in scope['criteria']:
                    self.assertEqual(row['qualification'][key]['status'], 'PASS')
                    self.assertTrue(row['qualification'][key]['evidence'])
            self.assertEqual(model['dimension_counts']['D']['FAIL'], 1)
            self.assertEqual(publication['dimension_counts']['D']['PASS'], 1)

    def test_shadow_diagnostics_pair_first_qualified_kernel_d1_in_both_clis(self):
        first_ineligible = fixtures._make_payload(primary='1-1', top3=('1-1', '1-0', '0-1'),
                                                  formal_kpi_eligible=False)
        self.freeze_payload(_add_shadow_arms(first_ineligible, hedge='0-1', diversified='0-1'))
        original = fixtures._make_payload(primary='1-1', top3=('1-1', '1-0', '0-1'), hs_level='watch')
        _add_shadow_arms(original, hedge='2-1', diversified='3-1')
        alerts = original.pop('match_alerts')
        envelope = dict(original, model=original, match_alerts=alerts, decoupled_top3=['1-1', '1-0', '2-1'])
        envelope.pop('version')
        first_qualified = self.freeze_payload(envelope)
        later = fixtures._make_payload(primary='0-0', top3=('0-0', '1-0', '2-1'))
        newest = self.freeze_payload(_add_shadow_arms(later, hedge='3-1', diversified='3-0'))
        for report in self.run_public(make_display_receipts(newest), revision_policy='latest'):
            self.assertEqual(report['matches'][0]['record_sha256'], newest['record_sha256'])
            model, publication = (report['formal_kpis'][k] for k in ('model', 'publication'))
            self.assertEqual((model['overall']['top3_hits'], publication['overall']['top3_hits']), (0, 1))
            shadow = report['market_diagnostics']['shadow_top3_arms']
            paired = shadow['matches'][0]
            self.assertEqual(paired['record_sha256'], first_qualified['record_sha256'])
            self.assertEqual(paired['baseline_d1'], ['1-1', '1-0', '0-1'])
            stats = shadow['cohorts']['low_mid']['formal']['upset_hedge_top3']
            self.assertEqual((stats['paired_count'], stats['baseline_hits'], stats['arm_hits'], stats['net_hits']),
                             (1, 0, 1, 1))
            markdown = (self.tmp / 'report.md').read_text(encoding='utf-8')
            self.assertIn('冻结影子三比分同场对照', markdown)
            self.assertIn('+1（+100.0 个百分点）', markdown)

    def test_shadow_arms_from_later_revision_cannot_backfill_historical_coverage(self):
        original = self.freeze('1-1')
        later = fixtures._make_payload(primary='1-1', top3=('1-1', '1-0', '0-1'))
        self.freeze_payload(_add_shadow_arms(later, hedge='2-1', diversified='3-1'))
        report = review.evaluate_freezes(self.root, self.results, revision_policy='latest')
        shadow = report['market_diagnostics']['shadow_top3_arms']
        self.assertEqual(shadow['matches'][0]['record_sha256'], original['record_sha256'])
        stats = shadow['cohorts']['full_batch']['formal']['upset_hedge_top3']
        self.assertEqual((stats['batch_count'], stats['paired_count']), (1, 0))
        self.assertEqual(stats['missing_evidence_counts'], {'NO_FROZEN_SHADOW_ARMS': 1})
        self.assertIsNone(stats['arm_rate'])

    def test_shadow_arms_require_a_verified_chain_and_prematch_recording_time(self):
        payload = fixtures._make_payload(primary='1-1', top3=('1-1', '1-0', '0-1'))
        original = self.freeze_payload(_add_shadow_arms(payload, hedge='2-1', diversified='3-1'))
        unverified = review.evaluate_records([original], self.results)
        late = {**original, 'recorded_at': self.fixture['kickoff_at']}
        late.pop('record_sha256')
        late['record_sha256'] = freezes.digest(late)
        path = next(self.root.glob('*/000001.json'))
        path.write_bytes(freezes.encoded(late))
        late_report = review.evaluate_freezes(self.root, self.results)
        for report, freeze_status in ((unverified, 'UNKNOWN'), (late_report, 'FAIL')):
            row = report['formal_kpis']['model']['matches'][0]
            self.assertEqual(row['qualification']['F']['status'], freeze_status)
            self.assertEqual(row['qualification']['R']['status'], 'PASS')
            stats = report['market_diagnostics']['shadow_top3_arms']['cohorts']['full_batch']['all']['upset_hedge_top3']
            self.assertEqual((stats['batch_count'], stats['paired_count']), (1, 0))
            self.assertEqual(stats['missing_evidence_counts'], {'NO_VERIFIED_PREMATCH_FREEZE': 1})

    def test_shadow_all_scope_preserves_quote_ineligible_freeze_and_pending_result(self):
        payload = fixtures._make_payload(primary='1-1', top3=('1-1', '1-0', '0-1'), formal_kpi_eligible=False)
        self.freeze_payload(_add_shadow_arms(payload, hedge='2-1', diversified='3-1'))
        first = review.evaluate_freezes(self.root, {})
        settled = review.evaluate_freezes(self.root, self.results)
        before, after = (report['market_diagnostics']['shadow_top3_arms']['cohorts']['full_batch']
                         for report in (first, settled))
        stats = before['all']['upset_hedge_top3']
        self.assertEqual((stats['batch_count'], stats['frozen_arm_count'], stats['paired_count']), (1, 1, 0))
        self.assertEqual(stats['missing_evidence_counts'], {'NO_CERTIFIED_REGULATION_RESULT': 1})
        self.assertEqual(after['all']['upset_hedge_top3']['net_hits'], 1)
        self.assertEqual(after['formal']['upset_hedge_top3']['paired_count'], 0)

    def test_malformed_alert_objects_stay_unknown_and_preserve_frozen_shadow_pairs(self):
        payload = fixtures._make_payload(primary='1-1', top3=('1-1', '1-0', '0-1'))
        _add_shadow_arms(payload, hedge='2-1', diversified='3-1')
        payload['match_alerts'].update(high_scoring_alert='none', upset_alert=['watch'])
        self.freeze_payload(payload)
        report = review.evaluate_freezes(self.root, self.results)
        row = report['formal_kpis']['model']['matches'][0]
        self.assertEqual((row['high_scoring_alert_level'], row['upset_alert_level']), ('unavailable', 'unavailable'))
        self.assertEqual(row['actual_score'], '2-1')
        cohorts = report['market_diagnostics']['shadow_top3_arms']['cohorts']
        full = cohorts['full_batch']['formal']['upset_hedge_top3']
        low_mid = cohorts['low_mid']['formal']['upset_hedge_top3']
        self.assertEqual(full['paired_count'], 1)
        self.assertEqual((low_mid['cohort_count'], low_mid['paired_count']), (0, 0))

    def test_published_comprehensive_version_must_link_its_original_archived_model(self):
        with patch.object(freezes, 'datetime', Yesterday):
            model, target = make_published_freezes(self.root, self.fixture)
        for report in self.run_public(make_display_receipts(target)):
            published = report['formal_kpis']['publication']
            row = published['matches'][0]
            self.assertEqual(row['freeze_id'], target['freeze_id'])
            self.assertEqual(row['model_record_sha256'], model['record_sha256'])
            self.assertEqual((published['overall']['top1_hits'], published['overall']['top1_evaluated_count']), (1, 1))
            self.assertEqual({ref['sha256'] for ref in row['qualification']['F']['evidence']},
                             {model['record_sha256'], target['record_sha256']})

    def freeze_three(self, *, comprehensive_abstention=False, shadow=False):
        records, picks = [], []
        self.results = {}
        with patch.object(fixtures, 'datetime', Yesterday), patch.object(freezes, 'datetime', Yesterday):
            for rank in (1, 2, 3):
                mid = f'espn:1080{rank}'
                fixture = fixtures._make_fixture(mid, 'ita.1', 'Inter', 'Roma')
                payload = fixtures._make_payload(primary='2-1', wdl='home', total_dir='over')
                if shadow and rank == 2:
                    _add_shadow_arms(payload, hedge='3-1', diversified='0-0')
                if comprehensive_abstention and rank == 1:
                    payload['matrix'] = [[.1, .1, .1], [.1, .1, .1], [.1, .2, .1]]
                ref = freezes.save(payload, fixture, stage='prematch', track=TRACK, root=self.root)
                records.append(json.loads(Path(ref['path']).read_bytes()))
                picks.append(dict(rank=rank, match_id=mid, single_model_reference=ref, primary='2-1',
                                  top3=payload['top3'], wdl='home', total_line=2.5, total_direction='over'))
                if comprehensive_abstention and rank == 1:
                    comp = {'primary': '2-1', 'displayed_output': {'primary': '观望'},
                            'wdl': 'home', 'total_line': 2.5, 'total_direction': 'over',
                            'single_model_reference': ref,
                            'selection_evidence': {'compared_scores': ['2-1', '1-1']}}
                    target = freezes.save(comp, dict(fixture, cutoff_at=ref['recorded_at']),
                                          stage='prematch', track='comprehensive', root=self.root)
                    records[-1] = json.loads(Path(target['path']).read_bytes())
                    picks[-1].pop('single_model_reference')
                    picks[-1]['comprehensive_reference'] = target
                self.results[mid] = fixtures._ft(mid, 2, 1)
            batch = freezes.save({'batch_id': 'night', 'top3': picks},
                                 {'match_id': 'night', 'cutoff_at': ref['recorded_at'], 'kickoff_at': fixture['kickoff_at']},
                                 stage='prematch', track='top3-selection', root=self.root)
        return records, json.loads(Path(batch['path']).read_bytes())

    @staticmethod
    def selection_message(record, selection, rank, *, batch_id='night', independent=False):
        from runtime.research.first_display_evidence import selection_display_slot
        sample = make_display_receipts(record, total='大 2.5')
        body = sample['receipts'][0]['message_readback']['raw']['message']['content']['text']
        binding = dict(batch_id=batch_id, freeze_id=selection['freeze_id'], record_sha256=selection['record_sha256'], rank=rank)
        marker = f"精选批次 {batch_id} / {binding['freeze_id']} / {binding['record_sha256']} / 席位 {rank}"
        entry = make_display_receipts(record, body=body + '\n' + marker, message_id=f'selected-{rank}')['receipts'][0]
        if independent:
            entry['selection_binding'] = binding
            first = entry['first_delivery']
            first['raw']['slot'] = selection_display_slot(selection, rank)
            first['raw']['selection_binding'] = binding
            first['sha256'] = freezes.digest(first['raw'])
        return entry

    def test_three_actual_slots_require_the_same_frozen_batch_in_both_clis(self):
        records, selection = self.freeze_three()
        bundle = make_display_receipts(records[0])
        for last_batch, expected in (('night', 1), ('different-batch', 0)):
            entries = [self.selection_message(record, selection, rank, batch_id=last_batch if rank == 3 else 'night')
                       for rank, record in enumerate(records, 1)]
            for report in self.run_public({**bundle, 'receipts': entries}, mode='top3'):
                summary = report['selected_three_summary']
                self.assertEqual(summary['registered_batches'], 1)
                self.assertEqual(summary['frozen_three_complete_batches'], 1)
                self.assertEqual(summary['actual_three_delivered_batches'], expected)
                self.assertEqual(summary['primary_3_of_3_batches'], 1)
                self.assertEqual(report['formal_kpis']['publication']['overall']['top1_hits'], 3)

    def test_selected_mode_keeps_shadow_diagnostics_on_original_model_in_both_clis(self):
        records, _ = self.freeze_three(shadow=True)
        for report in self.run_public(make_display_receipts(records[0]), mode='top3'):
            self.assertEqual(report['selected_three_summary']['primary_3_of_3_batches'], 1)
            stats = report['market_diagnostics']['shadow_top3_arms']['cohorts']['full_batch']['formal']['diversified_top3']
            self.assertEqual((stats['batch_count'], stats['paired_count'], stats['net_hits']), (3, 1, 0))
            self.assertEqual(stats['missing_evidence_counts'], {'NO_FROZEN_SHADOW_ARMS': 2})
            self.assertIn('冻结影子三比分同场对照', (self.tmp / 'report.md').read_text(encoding='utf-8'))

    def test_later_batch_delivery_preserves_the_earlier_single_match_in_both_clis(self):
        records, selection = self.freeze_three()
        singles, selected = [], []
        for rank, record in enumerate(records, 1):
            early = freezes.aware(record['recorded_at']) + timedelta(minutes=1)
            bundle = make_display_receipts(record, primary='1-1', alternatives=('0-0', '1-0'), sent_at=early)
            singles += bundle['receipts']
            selected.append(self.selection_message(record, selection, rank, independent=True))
        for report in self.run_public({**bundle, 'receipts': singles, 'selection_receipts': selected}, mode='top3'):
            self.assertEqual(report['selected_three_summary']['actual_three_delivered_batches'], 1)
            self.assertEqual(report['formal_kpis']['publication']['overall']['top1_hits'], 0)
            self.assertEqual(report['formal_kpis']['publication']['overall']['top1_evaluated_count'], 3)

    def test_selected_abstention_preserves_other_markets_and_independent_publication(self):
        for legacy in (False, True):
            self.root = self.tmp / ('legacy-abstention' if legacy else 'comprehensive-abstention')
            records, selection = self.freeze_three(comprehensive_abstention=not legacy)
            if legacy:
                selection['payload']['top3'][0]['displayed_output'] = {'primary': '观望'}
                selection['payload'].pop('batch_id')
                selection['selection_audit'].pop('slots')
                selection['selection_audit'].pop('batch_id')
                selection.pop('record_sha256')
                selection['record_sha256'] = freezes.digest(selection)
                scope = {key: selection[key] for key in ('match_id', 'stage', 'track')}
                (self.root / freezes.digest(scope) / '000001.json').write_bytes(freezes.encoded(selection))

            bundle = make_display_receipts(records[0], total='大 2.5')
            bundle['receipts'] = [make_display_receipts(record, total='大 2.5')['receipts'][0]
                                  for record in records]
            for first_score in ('观望', '2-1'):
                with self.subTest(legacy=legacy, first_score=first_score):
                    faithful = first_score == '观望'
                    selected = []
                    for rank, record in enumerate(records, 1):
                        abstention = rank == 1 and faithful
                        options = {'primary': '观望', 'alternatives': ()} if abstention else {}
                        receipt = make_selection_display_receipts(record, selection, rank, total='大 2.5', **options)
                        selected.extend(receipt['selection_receipts'])
                    for report in self.run_public({**bundle, 'selection_receipts': selected}, mode='top3'):
                        summary = report['selected_three_summary']
                        slot = report['selected_three_batches'][0]['slots'][0]
                        self.assertIsNone(slot['predicted_primary'])
                        self.assertEqual(slot['predicted_top3'], [])
                        self.assertEqual(slot['status'], 'MISSING')
                        self.assertEqual(slot['qualification']['F']['status'], 'PASS')
                        self.assertEqual(slot['batch_delivery']['status'], 'PASS' if faithful else 'FAIL')
                        if not faithful:
                            self.assertEqual(slot['batch_delivery']['reasons'], ['FIRST_DISPLAY_SELECTION_PICKS_MISMATCH'])
                        self.assertEqual((summary['primary_complete_batches'], summary['primary_3_of_3_batches']), (0, 0))
                        self.assertEqual(summary['actual_three_delivered_batches'], int(faithful))
                        for metric, hits, evaluated in (('primary', 2, 2), ('wdl', 3, 3)):
                            stats = summary['metrics'][metric]
                            self.assertEqual((stats['hits'], stats['evaluated_slots']), (hits, evaluated))
                        totals = summary['metrics']['asian_total']
                        self.assertEqual((totals['win'], totals['evaluated_slots']), (3, 3))
                        for scope in ('model', 'publication'):
                            stats = report['formal_kpis'][scope]['overall']
                            self.assertEqual((stats['top1_hits'], stats['top1_evaluated_count']), (3, 3))

    def test_latest_result_fetch_still_settles_the_first_qualifying_model(self):
        self.freeze('2-1')
        with patch.object(freezes, 'datetime', Yesterday):
            freezes.save({'status': 'REVOKED', 'revoked': True}, self.fixture, stage='prematch', track=TRACK, root=self.root)
        for module, args in ((review, ['review']), (single_model_review, [])):
            output = self.tmp / 'fetched.json'
            def fetch(records):
                self.assertIn(MID, {r['match_id'] for r in records})
                return self.results
            with patch.object(module, 'fetch_espn_results', side_effect=fetch), redirect_stdout(io.StringIO()):
                self.assertEqual(module.main([*args, '--mode', 'batch', '--revision-policy', 'latest', '--fetch-espn',
                                              '--freeze-root', str(self.root), '--out', str(output)]), 0)
            report = json.loads(output.read_bytes())
            self.assertEqual(report['overall']['total_batch_count'], 0)
            self.assertEqual(report['formal_kpis']['model']['overall']['top1_hits'], 1)

    def test_first_qualified_revision_is_fixed_before_results_or_revision_option(self):
        self.freeze('1-1', eligible=False)
        first_qualified = self.freeze('0-0')
        self.freeze('2-1')
        for policy, results in (('first', self.results), ('latest', self.results), ('latest', {})):
            report = review.evaluate_freezes(self.root, results, track=TRACK, revision_policy=policy)
            scopes = report['formal_kpis']
            model = scopes['model']['matches'][0]
            self.assertEqual(model['freeze_id'], first_qualified['freeze_id'])
            self.assertEqual(model['exact_primary_hit'], False if results else None)
            self.assertEqual(scopes['publication']['overall']['top1_evaluated_count'], 0)
            self.assertEqual(scopes['publication']['overall']['total_batch_count'], 1)
            self.assertEqual(model['qualification']['D']['status'], 'UNKNOWN')

    def test_unbound_or_unsigned_inputs_cannot_promote_either_scope(self):
        record = self.freeze('2-1')
        report = review.evaluate_records([record], self.results)
        row = report['formal_kpis']['model']['matches'][0]
        self.assertEqual(row['qualification']['F']['status'], 'UNKNOWN')
        self.assertEqual(report['formal_kpis']['model']['overall']['eligible_settled_count'], 0)
        archived = review.evaluate_records([record], self.results, freeze_root=self.root)
        self.assertEqual(archived['formal_kpis']['model']['overall']['top1_hits'], 1)
        edited = {**record, 'payload': {**record['payload'], 'primary': '0-0'}}
        tampered = review.evaluate_records([edited], self.results, freeze_root=self.root)
        self.assertEqual(tampered['matches'][0]['qualification']['F']['status'], 'FAIL')
        self.assertEqual(tampered['formal_kpis']['model']['matches'][0]['predicted_primary'], '2-1')
        root_manifest = self.root / 'slates'
        root_manifest.mkdir()
        (root_manifest / 'batch.json').write_text(json.dumps({'formal_kpi_eligible': False, 'matches': [{'match_id': MID}]}))
        report = review.evaluate_freezes(self.root, self.results, display_receipts=make_display_receipts(record))
        for scope in report['formal_kpis'].values():
            self.assertEqual(scope['matches'][0]['qualification']['Q']['status'], 'FAIL')
            self.assertEqual(scope['overall']['top1_evaluated_count'], 0)
            self.assertEqual(scope['overall']['total_batch_count'], 1)

    def test_only_displayed_markets_and_bound_actual_line_can_settle(self):
        record = self.freeze('2-1')
        for total in ('观望', '小 7.5'):
            receipt = make_display_receipts(record, wdl='观望', total=total)
            scope = review.evaluate_freezes(self.root, self.results, display_receipts=receipt)['formal_kpis']['publication']
            stats = scope['overall']
            self.assertEqual((stats['top1_hits'], stats['eligible_settled_count']), (1, 1))
            self.assertEqual(stats['wdl_evaluated_count'], 0)
            self.assertEqual(stats['asian_total']['evaluated_count'], 0)

    def test_selection_and_publication_require_the_original_total_line_in_both_clis(self):
        self.results = {MID: fixtures._ft(MID, 2, 0)}
        model = fixtures._make_payload(primary='2-1', wdl='home', total_line=2.5, total_dir='over')
        model['matrix'] = [[.1, .1, .1], [.1, .1, .1], [.1, .2, .1]]
        for line, expected_count in ((1.5, 0), (2.5, 1)):
            with self.subTest(line=line), patch.object(freezes, 'datetime', Yesterday):
                self.root = self.tmp / str(line)
                picks = dict(primary='2-1', top3=model['top3'], wdl='home', total_line=line, total_direction='over')
                _, target = make_published_freezes(
                    self.root, self.fixture, model_payload=model, published_payload={
                        **picks, 'selection_evidence': {'compared_scores': ['2-1', '2-0'], 'three_plus_path': 'synthetic'},
                    },
                )
                scope = {key: target[key] for key in ('match_id', 'stage', 'track')}
                reference = {'freeze_id': target['freeze_id'], 'sha256': target['record_sha256'],
                             'path': str(self.root / freezes.digest(scope) / '000001.json')}
                freezes.save({'top3': [dict(picks, match_id=MID, rank=1, comprehensive_reference=reference)]},
                             {'match_id': 'quoted-line', 'cutoff_at': target['recorded_at'],
                              'kickoff_at': self.fixture['kickoff_at']}, stage='prematch', track='top3-selection',
                             root=self.root)
                for report in self.run_public(make_display_receipts(target, total=f'大 {line}'), mode='top3'):
                    slot = report['selected_three_batches'][0]['slots'][0]
                    metrics = report['selected_three_summary']['metrics']
                    self.assertEqual(metrics['asian_total']['evaluated_slots'], expected_count)
                    self.assertEqual(metrics['asian_total']['win'], 0)
                    self.assertEqual((metrics['primary']['evaluated_slots'], metrics['displayed_top3']['hits'],
                                      metrics['wdl']['hits']), (1, 1, 1))
                    self.assertEqual(report['overall']['asian_total']['evaluated_count'], expected_count)
                    publication = report['formal_kpis']['publication']['overall']['asian_total']
                    self.assertEqual((publication['evaluated_count'], publication['win']), (expected_count, 0))
                    for row in (slot, report['matches'][0]):
                        self.assertEqual(row['predicted_total_line'], line)
                        self.assertEqual(row['qualification']['Q']['status'], 'PASS')
                        self.assertEqual(row['asian_total_outcome'], 'loss' if expected_count else None)
                        self.assertEqual(row.get('total_exclusion_reason'),
                                         None if expected_count else 'SELECTED_TOTAL_LINE_NOT_IN_BOUND_QUOTE')


if __name__ == '__main__':
    unittest.main()
