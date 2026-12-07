#!/usr/bin/env python3
"""Run both read-only public review CLIs with the pinned validated result input."""

import gzip
import os
import subprocess
import sys

from replay_predictions import sha256, write_json


ENTRIES = {
    'single_model_review': ('-m', 'runtime.single_model_review'),
    'freeze_archive_review': ('-m', 'runtime.research.freeze_archive_review', 'review'),
}


def invoke(checkout, results, freeze_root, target, temporary, name, mode, policy):
    label = f'{mode}-{policy}-{name}'
    raw_out = temporary / f'{label}.json'
    markdown = target / f'{label}.md'
    cmd = [sys.executable, '-B', *ENTRIES[name], '--mode', mode, '--revision-policy', policy,
           '--freeze-root', str(freeze_root), '--track', 'sharp-consensus-kernel',
           '--results', str(results), '--out', str(raw_out), '--markdown-out', str(markdown)]
    environment = os.environ | {'PYTHONPATH': str(checkout / 'runtime'), 'OPENBLAS_NUM_THREADS': '1',
                                'OMP_NUM_THREADS': '1'}
    run = subprocess.run(cmd, cwd=checkout, env=environment, capture_output=True)
    (target / f'{label}.log').write_bytes(run.stdout + run.stderr)
    receipt = {'argv': cmd, 'working_directory': str(checkout), 'exit_code': run.returncode,
               'environment': {'PYTHONPATH': 'runtime', 'OPENBLAS_NUM_THREADS': '1', 'OMP_NUM_THREADS': '1'}}
    if run.returncode == 0:
        raw = raw_out.read_bytes()
        (target / f'{label}.json.gz').write_bytes(gzip.compress(raw, mtime=0))
        receipt['json_sha256'] = sha256(raw)
        receipt['markdown_sha256'] = sha256(markdown.read_bytes())
    write_json(target / f'{label}.receipt.json', receipt)
    run.check_returncode()
    print(label, flush=True)


