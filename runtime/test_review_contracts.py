"""Regressions for UTF-8 Chinese freeze resume/append and standalone kernel CLI import."""
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent


class ReviewContracts(unittest.TestCase):
    def test_chinese_freeze_resume_and_append_under_cp1252_default(self):
        from publication import DEFAULT_TRACK, publish
        from research.analysis_freeze import save, verify
        now = datetime.now(timezone.utc)
        fixture = {
            'match_id': 'synthetic-中文',
            'cutoff_at': (now - timedelta(minutes=1)).isoformat(),
            'kickoff_at': (now + timedelta(days=1)).isoformat(),
        }
        payload = {'model_version': 'WCPP-SHARP-KERNEL-1', 'reason': '中文预测，比分与大小球独立判断'}
        original = Path.read_text

        def cp1252_default(path, encoding=None, errors=None, **kwargs):
            return original(path, encoding=encoding or 'cp1252', errors=errors, **kwargs)

        with tempfile.TemporaryDirectory() as d, patch.object(Path, 'read_text', cp1252_default):
            root = Path(d) / '冻结'
            out = Path(d) / '结果.json'
            with patch('publication.deliver', side_effect=OSError('synthetic interruption')):
                with self.assertRaises(OSError):
                    publish(payload, fixture, out=out, freeze_root=root)
            result = publish(None, None, out=out, freeze_root=root, resume=True)
            self.assertEqual(result['model_version'], 'WCPP-SHARP-KERNEL-1')
            again = publish(None, None, out=out, freeze_root=root, resume=True)
            self.assertEqual(result['freeze_receipt'], again['freeze_receipt'])
            save(dict(payload, reason='中文追加'), fixture, stage='prematch', track=DEFAULT_TRACK, root=root)
            records = sorted(root.glob('*/*.json'))
            self.assertEqual(len(records), 2)
            first = verify(json.loads(records[0].read_text(encoding='utf-8')))
            second = verify(json.loads(records[1].read_text(encoding='utf-8')))
            self.assertEqual(second['previous_sha256'], first['record_sha256'])

    def test_predict_active_cli_help_without_pythonpath(self):
        env = dict(os.environ)
        env.pop('PYTHONPATH', None)
        with tempfile.TemporaryDirectory() as d:
            result = subprocess.run(
                [sys.executable, str(ROOT / 'predict_active.py'), '--help'],
                cwd=d,
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn('WCPP-SHARP-KERNEL-1', result.stdout)


if __name__ == '__main__':
    unittest.main()
