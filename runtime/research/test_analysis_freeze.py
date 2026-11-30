import copy
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
import unittest
import sys
from unittest.mock import patch

from analysis_freeze import save, verify


class FreezeTests(unittest.TestCase):
    def fixture(self):
        now = datetime.now(timezone.utc)
        return {'match_id': 'synthetic-test-only',
                'kickoff_at': (now + timedelta(hours=1)).isoformat(),
                'cutoff_at': (now - timedelta(minutes=1)).isoformat()}

    def test_revisions_preserve_original_and_separate_stages(self):
        with tempfile.TemporaryDirectory() as root:
            fixture = self.fixture()
            first = save({'primary': '1-0'}, fixture, stage='prematch', track='comprehensive', root=root)
            original = Path(first['path']).read_bytes()
            second = save({'primary': '1-1'}, fixture, stage='prematch', track='comprehensive', root=root)
            self.assertEqual(Path(first['path']).read_bytes(), original)
            self.assertNotEqual(first['freeze_id'], second['freeze_id'])
            self.assertEqual(first['evaluation_slot'], 'FIRST_PREMATCH')
            self.assertNotEqual(second['evaluation_slot'], 'FIRST_PREMATCH')
            row = verify(json.loads(Path(second['path']).read_text()))
            self.assertEqual(row['previous_sha256'], first['sha256'])
            third = save({'status': 'ABSTAIN'}, fixture, stage='prematch', track='current-test-pair', root=root)
            self.assertEqual(third['evaluation_slot'], 'FIRST_PREMATCH')

    def test_timing_and_credentials_rejected(self):
        with tempfile.TemporaryDirectory() as root:
            fixture = self.fixture()
            late = copy.deepcopy(fixture)
            late['kickoff_at'] = (datetime.now(timezone.utc)-timedelta(hours=1)).isoformat()
            for item, stage, payload in [(late, 'prematch', {}), (fixture, 'live', {}),
                                         (fixture, 'prematch', {'api_key': 'synthetic'})]:
                with self.assertRaises(ValueError):
                    save(payload, item, stage=stage, track='test', root=root)
            saved = save({}, late, stage='live', track='test', root=root)
            self.assertNotEqual(saved['evaluation_slot'], 'FIRST_PREMATCH')

    def test_tamper_blocks_next_revision(self):
        with tempfile.TemporaryDirectory() as root:
            fixture = self.fixture()
            receipt = save({}, fixture, stage='prematch', track='test', root=root)
            path = Path(receipt['path'])
            row = json.loads(path.read_text()); row['payload'] = {'primary': '9-9'}
            path.write_text(json.dumps(row))
            with self.assertRaises(ValueError):
                save({}, fixture, stage='prematch', track='test', root=root)

    def test_waiting_or_serialization_past_kickoff_cannot_freeze(self):
        fixture = self.fixture()
        kickoff = datetime.fromisoformat(fixture['kickoff_at'])
        early, late = kickoff-timedelta(seconds=1), kickoff+timedelta(seconds=1)
        for times in ([early, late], [early, early, late]):
            with self.subTest(times=times), tempfile.TemporaryDirectory() as root:
                with patch('analysis_freeze.datetime') as clock:
                    clock.now.side_effect = times
                    clock.fromisoformat.side_effect = datetime.fromisoformat
                    with self.assertRaisesRegex(ValueError, 'late prematch'):
                        save({}, fixture, stage='prematch', track='test', root=root)
                self.assertEqual(list(Path(root).glob('*/*.json')), [])
                self.assertEqual(list(Path(root).glob('*/.pending-*')), [])

    def test_existing_idempotent_freeze_can_resume_after_kickoff(self):
        with tempfile.TemporaryDirectory() as root:
            fixture = self.fixture()
            first = save({}, fixture, stage='prematch', track='test', root=root, idempotency_key='same')
            with patch('analysis_freeze.datetime') as clock:
                clock.now.return_value = datetime.fromisoformat(fixture['kickoff_at'])+timedelta(hours=1)
                clock.fromisoformat.side_effect = datetime.fromisoformat
                resumed = save({}, fixture, stage='prematch', track='test', root=root, idempotency_key='same')
            self.assertEqual(resumed, first)
            self.assertEqual(len(list(Path(root).glob('*/*.json'))), 1)

    def test_default_cli_saves_exact_single_model_before_output(self):
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        import predict_active
        from prediction_diagnostics import attach as attach_diagnostics
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            fixture = self.fixture()
            source = folder / 'fixture.json'; source.write_text(json.dumps(fixture))
            target = folder / 'output.json'
            single = attach_diagnostics({
                'match_id': fixture['match_id'],
                'model_version': 'WCPP-SHARP-KERNEL-1',
                'status': 'AVAILABLE',
                'primary': '1-0',
                'top3': ['1-0', '2-0', '1-1'],
                'matrix': [[0.0, 0.0], [1.0, 0.0]],
                'input': copy.deepcopy(fixture),
            }, fixture)
            arguments = ['predict_active.py', str(source), '--out', str(target),
                         '--freeze-root', str(folder / 'freezes')]
            with patch.object(predict_active, 'run', return_value=copy.deepcopy(single)), \
                 patch.object(sys, 'argv', arguments), patch('builtins.print'):
                predict_active.main()
            output = json.loads(target.read_text(encoding='utf-8'))
            frozen = verify(json.loads(Path(output['freeze_receipt']['path']).read_text(encoding='utf-8')))
            issued = {key: value for key, value in output.items() if key != 'freeze_receipt'}
            self.assertEqual(frozen['payload'], issued)
            self.assertEqual(output['team_goal_analysis']['status'], 'AVAILABLE')
            self.assertEqual(output['score_distribution_audit']['status'], 'AVAILABLE')
            self.assertEqual(output['team_goal_analysis']['home']['mean'], 1)
            self.assertEqual(output['team_goal_analysis'], frozen['payload']['team_goal_analysis'])
            with patch.object(predict_active, 'run') as mocked, \
                 patch.object(sys, 'argv', arguments):
                with self.assertRaises(FileExistsError):
                    predict_active.main()
                mocked.assert_not_called()


if __name__ == '__main__':
    unittest.main()
