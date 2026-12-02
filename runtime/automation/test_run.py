import hashlib
import json
from pathlib import Path
import tempfile
import unittest
import sys
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[2]))
from runtime.automation.run import execute


class RunTests(unittest.TestCase):
    def state(self, folder):
        root=Path(folder);(root/'seed').mkdir();(root/'config').mkdir()
        (root/'seed/training.json.gz').write_bytes(b'SYNTHETIC_SEED_ONLY')
        (root/'seed/manifest.json').write_text(json.dumps({'seed_sha256':hashlib.sha256(b'SYNTHETIC_SEED_ONLY').hexdigest()}))
        (root/'config/scopes.json').write_text('[]')
        return root

    def test_cloud_collection_budget_reaches_collector_and_audit(self):
        with tempfile.TemporaryDirectory() as folder:
            root=self.state(folder)
            with patch('runtime.automation.collector.collect',return_value={'successful_requests':1}) as collect:
                result=execute(root,'collect',max_collection_seconds=150)
            self.assertEqual(collect.call_args.kwargs['max_seconds'],150)
            self.assertEqual(result['policy']['max_collection_seconds'],150)
            self.assertEqual(result['status'],'COMPLETED')
            self.assertEqual(len(list((root/'runs').glob('*.json'))),1)

    def test_no_response_is_not_success_and_error_body_is_not_saved(self):
        with tempfile.TemporaryDirectory() as folder:
            root=self.state(folder)
            with patch('runtime.automation.collector.collect',return_value={'successful_requests':0}):
                self.assertEqual(execute(root,'collect')['status'],'FAILED_NO_USABLE_RESPONSE')
        with tempfile.TemporaryDirectory() as folder:
            root=self.state(folder)
            with patch('runtime.automation.collector.collect',side_effect=RuntimeError('SENSITIVE_RESPONSE_BODY')):
                result=execute(root,'collect')
            self.assertEqual(result['status'],'FAILED')
            self.assertNotIn('SENSITIVE_RESPONSE_BODY',json.dumps(result))

    def test_workflow_module_launch_without_pythonpath(self):
        import os,subprocess
        with tempfile.TemporaryDirectory() as folder:
            root=self.state(folder)
            code="import runpy,sys;from unittest.mock import patch;sys.argv=['runtime.automation.run','collect','--state-dir',sys.argv[1]];\nwith patch('runtime.automation.collector.collect',return_value={'successful_requests':1}):runpy.run_module('runtime.automation.run',run_name='__main__')"
            env=dict(os.environ);env.pop('PYTHONPATH',None)
            result=subprocess.run([sys.executable,'-c',code,str(root)],cwd=Path(__file__).resolve().parents[2],env=env,capture_output=True,text=True,timeout=30)
            self.assertEqual(result.returncode,0,result.stderr)
            self.assertEqual(len(list((root/'runs').glob('*.json'))),1)

    def test_bad_seed_stops_before_network(self):
        with tempfile.TemporaryDirectory() as folder:
            root=self.state(folder);(root/'seed/training.json.gz').write_bytes(b'CHANGED')
            with patch('runtime.automation.collector.collect') as collect:
                with self.assertRaisesRegex(ValueError,'seed identity'):
                    execute(root,'collect')
            collect.assert_not_called()

    def test_invalid_budget_stops_before_side_effects(self):
        for value in (True,0,29,301,150.0):
            with self.assertRaises(ValueError):execute('/does-not-exist','collect',max_collection_seconds=value)

    def test_main_workflows_align_with_collect_only_run_entrypoint(self):
        repo = Path(__file__).resolve().parents[2]
        for rel in ('.github/workflows/unattended.yml', '.github/workflow-templates/unattended-private.yml'):
            text = (repo / rel).read_text(encoding='utf-8')
            self.assertIn('options: [collect]', text)
            self.assertNotIn('[collect, train]', text)
            self.assertNotIn('mode=train', text)
            self.assertNotIn('lightgbm', text)
            self.assertIn('python -m runtime.automation.run collect', text)
        doc_text = (repo / 'docs/unattended-operation.md').read_text(encoding='utf-8')
        self.assertIn('任务用途', doc_text)
        self.assertIn('6639867d502a2dfe53a9a235c8761f8ee6b91533', doc_text)
        self.assertIn('fbed25e9648e4ba4061042b7f97b6a2f23f1213c', doc_text)


if __name__=='__main__':unittest.main()
