#!/usr/bin/env python3
"""Read-only prediction replay from a detached source commit and the pinned archive."""

import argparse
from collections import Counter
from copy import deepcopy
from dataclasses import asdict
from datetime import datetime
import gzip
import hashlib
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch


DATA_COMMIT = 'dc8b608b04aeb39006887517376de85feb4b1dae'
BASE_COMMIT = '0cb4ca68bebec683f5840d681832aa54af05ba21'
RESULT_SHA256 = '29744c8e21084491c57ac7ac7d67afd180f2612eb2d3650ba75d42968efd90e8'
FREEZE_ROOT = Path('forecasts/issued-analyses')
BIG5 = frozenset(('eng.1', 'esp.1', 'ger.1', 'ita.1', 'fra.1'))


def require(condition, message):
    if not condition:
        raise ValueError(message)


def git(repo, *args):
    return subprocess.check_output(['git', '-C', str(repo), *args])


def sha256(raw):
    return hashlib.sha256(raw).hexdigest()


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()


def read_json(path):
    raw = path.read_bytes()
    return json.loads(gzip.decompress(raw) if path.suffix == '.gz' else raw)


def write_json(path, value):
    raw = canonical(value) + b'\n'
    if path.suffix == '.gz':
        raw = gzip.compress(raw, mtime=0)
    else:
        raw = (json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False) + '\n').encode()
    path.write_bytes(raw)


def instant(text):
    stamp = datetime.fromisoformat(text)
    require(stamp.tzinfo is not None, 'naive timestamp in pinned evidence')
    return stamp


def stable(prediction):
    stable_output = dict(prediction)
    stable_output.pop('generated_at', None)
    stable_output['model'] = {key: value for key, value in prediction['model'].items() if key != 'generated_at'}
    stable_output['execution_audit'] = {
        key: value for key, value in prediction['execution_audit'].items() if key not in ('source_identity', 'entrypoint')
    }
    return stable_output


def run_issuance_cli(active, record, snapshot_target):
    with TemporaryDirectory(prefix='pr151-cli-route-') as directory:
        directory = Path(directory)
        fixture_path = directory / 'fixture.json'
        fixture_path.write_bytes(canonical(record['fixture']))
        out = directory / 'prediction.json'
        argv = ['predict_active.py', str(fixture_path), '--out', str(out), '--freeze-root', str(snapshot_target)]
        with patch.object(sys, 'argv', argv), patch.object(active, 'publish') as publish:
            active.main()
        args, kwargs = publish.call_args
        require(publish.call_count == 1 and kwargs == {'out': str(out), 'freeze_root': str(snapshot_target),
                                                       'stage': 'prematch'}, 'issuance did not route through publication')
        prediction, fixture = args
        require(canonical(fixture) == fixture_path.read_bytes() and not out.exists(), 'unexpected CLI input or publication')
        return prediction, {
            'freeze_id': record['freeze_id'],
            'argv_template': ['python', '-B', '-m', 'runtime.predict_active', 'fixture.json', '--out',
                              'prediction.json', '--freeze-root', 'snapshot/forecasts/issued-analyses'],
            'publication_boundary_intercepted': True,
            'canonical_prediction_sha256': sha256(canonical(stable(prediction))),
        }


def predict_from_checkout(checkout, commit, snapshot, proof):
    sys.path[:0] = [str(checkout), str(checkout / 'runtime')]
    import numpy
    import scipy
    from runtime import predict_active, prediction_service
    from runtime.research.freeze_archive_review import iter_freeze_records
    from runtime.research import match_alerts

    require(predict_active.run is prediction_service.run, 'public CLI and API prediction routes diverged')
    freeze_root = snapshot / FREEZE_ROOT
    items = iter_freeze_records(freeze_root, stage='prematch', track='sharp-consensus-kernel')
    require(len(items) == 127, 'public archive reader did not return 127 records')
    predictions = {}
    receipts = {}
    frozen_diagnostics = {}
    metadata = {}
    aps = Counter()
    for index, item in enumerate(items):
        record = item['record']
        freeze_id = record['freeze_id']
        fixture = deepcopy(record['fixture'])
        fixture_digest = sha256(canonical(fixture))
        clock = proof['fixture_clocks'][freeze_id]
        require(fixture_digest == clock['fixture_sha256'] and sha256(item['raw_bytes']) == clock['archive_file_sha256'],
                f'public reader changed original fixture or freeze bytes: {freeze_id}')
        if index == 0:
            prediction, cli_audit = run_issuance_cli(predict_active, record, freeze_root)
        else:
            prediction = prediction_service.run(fixture)
        audit = prediction['execution_audit']
        require(audit['source_identity'] == {'commit': commit, 'worktree_dirty': False, 'status': 'GIT_IDENTIFIED'}
                and audit['fixture_sha256'] == fixture_digest and sha256(canonical(fixture)) == fixture_digest,
                f'public predictor changed fixture or checkout identity: {freeze_id}')
        aps['available_matrices' if prediction['matrix'] is not None else 'without_matrix'] += 1
        aps['abstentions'] += int(prediction['status'].startswith('ABSTAIN'))
        for label, value in (('archive', record['payload']), ('public predictor', prediction)):
            matrix = value.get('matrix')
            if matrix is not None:
                require(len(matrix) == 21 and all(len(row) == 21 for row in matrix)
                        and sha256(canonical(matrix)) == value['matrix_hash'], f'incorrect {label} matrix: {freeze_id}')
        archive_alerts = record['payload'].get('match_alerts') or {}
        frozen_diagnostics[freeze_id] = {
            'version': archive_alerts.get('version'),
            'stored_shadow_top3_arms': archive_alerts.get('shadow_top3_arms'),
            'stored_payload_matrix_sha256': record['payload'].get('matrix_hash'),
            'stored_payload_status': record['payload'].get('status'),
        }
        predictions[freeze_id] = stable(prediction)
        receipts[freeze_id] = {'generated_at': prediction.get('generated_at'),
                               'model_generated_at': prediction['model'].get('generated_at'),
                               'source_identity': audit['source_identity'], 'entrypoint': audit['entrypoint'],
                               'fixture_sha256': fixture_digest}
        metadata[freeze_id] = {
            **clock, 'revision': record['revision'], 'competition': fixture['competition'],
            'home': fixture['home'], 'away': fixture['away'],
        }
    require(predictions.keys() == proof['fixture_clocks'].keys(), 'source did not replay exact freeze membership')
    require(aps == {'available_matrices': 100, 'without_matrix': 27, 'abstentions': 27}, f'coverage changed: {aps}')
    return {
        'source_commit': commit,
        'data_commit': DATA_COMMIT,
        'prediction_entrypoint': 'runtime.prediction_service.run',
        'publication_entrypoint_alias': 'runtime.predict_active.run',
        'publication_entrypoint_trace': cli_audit,
        'public_prediction_calls': len(predictions),
        'upset_threshold_profiles': [asdict(getattr(match_alerts, key)) for key in
                                     ('BIG5_REGULAR_THRESHOLDS', 'LEGACY_THRESHOLDS') if hasattr(match_alerts, key)],
        'runtime_versions': {'python': sys.version.split()[0], 'numpy': numpy.__version__, 'scipy': scipy.__version__},
        'coverage': dict(aps),
        'input_verification': {key: value for key, value in proof.items() if key != 'fixture_clocks'},
        'freeze_metadata': metadata,
        'archived_diagnostics_inventory': frozen_diagnostics,
        'predictions': predictions,
        'prediction_execution_receipts': receipts,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--checkout', required=True, type=Path)
    parser.add_argument('--source-commit', required=True)
    parser.add_argument('--archive-evidence', required=True, type=Path)
    parser.add_argument('--out', required=True, type=Path)
    args = parser.parse_args()
    require(git(args.checkout, 'rev-parse', 'HEAD').decode().strip() == args.source_commit
            and not git(args.checkout, 'status', '--porcelain'), 'prediction source is not the clean pinned checkout')
    proof = read_json(args.archive_evidence / 'fixed-input-verification.json')
    replay = predict_from_checkout(args.checkout, args.source_commit, args.archive_evidence / 'snapshot', proof)
    require(not git(args.checkout, 'status', '--porcelain'), 'prediction source changed during replay')
    write_json(args.out, replay)
    print(f'{args.source_commit} | {len(replay["predictions"])} predictions | {replay["coverage"]}', flush=True)


if __name__ == '__main__':
    sys.dont_write_bytecode = True
    main()
