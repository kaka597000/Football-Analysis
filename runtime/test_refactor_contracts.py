"""Behavioral contracts for publication recovery, append chains, and as-of checks."""
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import publication
from research.analysis_freeze import save, verify
from runtime_config import registry_path


class PublicationTests(unittest.TestCase):
    def fixture(self):
        now = datetime.now(timezone.utc)
        return {
            'match_id': 'synthetic-recovery',
            'kickoff_at': (now + timedelta(days=1)).isoformat(),
            'cutoff_at': (now - timedelta(minutes=1)).isoformat(),
        }

    def test_interrupted_delivery_reuses_original_freeze_and_payload(self):
        with tempfile.TemporaryDirectory() as d:
            out = Path(d) / 'out.json'
            root = Path(d) / 'freezes'
            fixture = self.fixture()
            with patch('publication.deliver', side_effect=OSError('synthetic disk failure')):
                with self.assertRaises(OSError):
                    publication.publish({'value': 1}, fixture, out=out, freeze_root=root)
            records = list(root.glob('*/*.json'))
            self.assertEqual(len(records), 1)
            result = publication.publish(None, None, out=out, freeze_root=root, resume=True)
            self.assertEqual(len(list(root.glob('*/*.json'))), 1)
            self.assertEqual(result['value'], 1)
            self.assertEqual(json.loads(out.read_text(encoding='utf-8')), result)
            self.assertEqual(verify(json.loads(records[0].read_text(encoding='utf-8')))['payload'], {'value': 1})
            publication.publish(None, None, out=out, freeze_root=root, resume=True)
            self.assertEqual(len(list(root.glob('*/*.json'))), 1)

    def test_parallel_freezes_keep_one_valid_append_chain(self):
        with tempfile.TemporaryDirectory() as d:
            f = self.fixture()
            script = (
                "import json,sys;from research.analysis_freeze import save;"
                "save({'synthetic':True},json.loads(sys.argv[1]),stage='prematch',track='concurrent',root=sys.argv[2])"
            )
            env = dict(os.environ, PYTHONPATH=str(Path(__file__).parent))
            workers = [
                subprocess.Popen([sys.executable, '-c', script, json.dumps(f), d], env=env)
                for _ in range(8)
            ]
            statuses = [worker.wait(timeout=60) for worker in workers]
            self.assertEqual(statuses, [0] * len(workers))
            records = sorted(Path(d).glob('*/*.json'))
            self.assertEqual(len(records), len(workers))
            previous = None
            for path in records:
                record = verify(json.loads(path.read_text(encoding='utf-8')))
                self.assertEqual(record['previous_sha256'], previous)
                previous = record['record_sha256']

    def test_conflicting_idempotency_payload_is_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            f = self.fixture()
            save({'value': 1}, f, stage='prematch', track='synthetic', root=d, idempotency_key='id')
            with self.assertRaises(ValueError):
                save({'value': 2}, f, stage='prematch', track='synthetic', root=d, idempotency_key='id')

    def test_explicit_registry_wins_over_environment(self):
        with tempfile.TemporaryDirectory() as d:
            base = Path(d).resolve()
            explicit = base / 'explicit.json'
            env = base / 'env.json'
            with patch.dict('os.environ', {'WCPP_RUNTIME_ROOT': str(base), 'WCPP_ACTIVE_MODEL': str(env)}):
                self.assertEqual(registry_path(str(explicit)), explicit)
                self.assertEqual(registry_path(), env)


class AsOfTests(unittest.TestCase):
    def test_collection_timestamp_cannot_replace_first_known(self):
        from asof_contract import require_historical_replay
        rows = [{
            'feature_available_by': '2026-01-01T00:00:00Z',
            'xg_evidence': {'query_time': '2026-01-01T00:00:00Z'},
        }]
        with self.assertRaises(ValueError):
            require_historical_replay(rows)
        rows[0]['xg_evidence']['first_known_at'] = '2026-01-02T00:00:00Z'
        with self.assertRaises(ValueError):
            require_historical_replay(rows)
        rows[0]['xg_evidence']['first_known_at'] = '2025-12-31T00:00:00Z'
        self.assertEqual(require_historical_replay(rows)['late_blocks'], 0)


if __name__ == '__main__':
    unittest.main()
