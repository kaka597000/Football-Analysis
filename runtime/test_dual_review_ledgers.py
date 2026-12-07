"""Exercise qualification and first delivery through both public review commands."""
import json
from datetime import datetime, timezone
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

from runtime.research import analysis_freeze as freezes
from runtime.research import freeze_archive_review as review
from runtime.research import test_freeze_archive_review as fixtures
from runtime.research.test_first_display_evidence import make_display_receipts
from runtime.research.test_published_freeze_reference import make_published_freezes


TRACK = review.DEFAULT_SINGLE_MODEL_TRACK
MID = 'espn:10489'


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
        with patch.object(freezes, 'datetime', Yesterday):
            receipt = freezes.save(payload, self.fixture, stage='prematch', track=TRACK, root=self.root)
        return json.loads(Path(receipt['path']).read_bytes())

    def run_public(self, receipts):
        result = self.tmp / 'result.json'
        channel = self.tmp / 'channel.json'
        out, md = self.tmp / 'report.json', self.tmp / 'report.md'
        result.write_text(json.dumps(list(self.results.values())), encoding='utf-8')
        channel.write_text(json.dumps(receipts), encoding='utf-8')
        for entry in ([ROOT / 'scripts/archive_and_review.py', 'review'], [ROOT / 'runtime/single_model_review.py']):
            cli = subprocess.run([sys.executable, *entry, '--mode', 'batch', '--freeze-root', self.root,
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


if __name__ == '__main__':
    unittest.main()
