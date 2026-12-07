#!/usr/bin/env python3
"""Recompute baseline, parent and fix against the pinned archive from local Git objects."""

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory


sys.dont_write_bytecode = True
from prepare_results import prepare  # noqa: E402
from replay_predictions import BASE_COMMIT, DATA_COMMIT, FREEZE_ROOT, git, require, sha256, write_json  # noqa: E402
from replay_review_clis import ENTRIES, invoke  # noqa: E402
from report_replay import write_failure_report, write_reports  # noqa: E402
from verify_fixed_inputs import verify  # noqa: E402


PARENT_COMMIT = 'bdc802854b717eb0f07d732a08a4343c096f5084'


def local_environment():
    """Constrain Git operations to the expressly supplied local object stores."""
    for name in ('GIT_DIR', 'GIT_WORK_TREE', 'GIT_INDEX_FILE', 'GIT_COMMON_DIR', 'GIT_OBJECT_DIRECTORY',
                 'GIT_ALTERNATE_OBJECT_DIRECTORIES', 'GIT_CONFIG_PARAMETERS', 'GIT_NAMESPACE',
                 'GIT_SHALLOW_FILE', 'GIT_TEMPLATE_DIR', 'GIT_REPLACE_REF_BASE'):
        os.environ.pop(name, None)
    os.environ.update({
        'GIT_CONFIG_NOSYSTEM': '1', 'GIT_CONFIG_GLOBAL': os.devnull,
        'GIT_NO_LAZY_FETCH': '1', 'GIT_NO_REPLACE_OBJECTS': '1', 'GIT_TERMINAL_PROMPT': '0',
        'GIT_CONFIG_COUNT': '3', 'GIT_CONFIG_KEY_0': 'protocol.allow', 'GIT_CONFIG_VALUE_0': 'never',
        'GIT_CONFIG_KEY_1': 'protocol.file.allow', 'GIT_CONFIG_VALUE_1': 'always',
        'GIT_CONFIG_KEY_2': 'core.hooksPath', 'GIT_CONFIG_VALUE_2': os.devnull,
        'PYTHONDONTWRITEBYTECODE': '1', 'OPENBLAS_NUM_THREADS': '1', 'OMP_NUM_THREADS': '1',
    })


def checkout_version(repo, sandbox, commit):
    require(git(repo, 'rev-parse', f'{commit}^{{commit}}').decode().strip() == commit,
            f'pinned source revision is absent: {commit}')
    subprocess.run(['git', 'clone', '-q', '--shared', '--no-checkout', str(repo), str(sandbox)], check=True)
    git(sandbox, 'checkout', '-q', '--detach', commit)
    require(git(sandbox, 'rev-parse', 'HEAD').decode().strip() == commit
            and not git(sandbox, 'status', '--porcelain'), f'checkout is not clean: {commit}')


def resolve_sources(repo, references):
    sources = {label: git(repo, 'rev-parse', '--verify', '--end-of-options', f'{ref}^{{commit}}').decode().strip()
               for label, ref in references.items()}
    require(len(set(sources.values())) == 3
            and all(re.fullmatch(r'[0-9a-f]{40}', commit) for commit in sources.values()),
            'baseline, parent and head must resolve to three distinct SHA-1 commits')
    git(repo, 'merge-base', '--is-ancestor', sources['baseline'], sources['parent'])
    require(git(repo, 'rev-parse', f"{sources['head']}^").decode().strip() == sources['parent'],
            'the supplied parent is not the first parent of the replay head')
    return sources


def run_prediction_worker(checkout, commit, archive, target):
    prediction_path = target / 'predictions.json.gz'
    command = [sys.executable, '-B', str(Path(__file__).with_name('replay_predictions.py').resolve()),
               '--checkout', str(checkout), '--source-commit', commit, '--archive-evidence', str(archive),
               '--out', str(prediction_path)]
    child = subprocess.run(command, cwd=checkout, capture_output=True)
    (target / 'prediction.log').write_bytes(child.stdout + child.stderr)
    receipt = {'argv': command, 'checkout': str(checkout), 'exit_code': child.returncode, 'source_commit': commit}
    if child.returncode == 0:
        receipt['predictions_gzip_sha256'] = sha256(prediction_path.read_bytes())
    write_json(target / 'prediction-command.json', receipt)
    child.check_returncode()


def run_sources(source_repo, archive, out, proof, sources, jobs):
    with TemporaryDirectory(prefix='pr151-offline-replay-') as directory:
        scratch = Path(directory)
        checkouts = {name: scratch / f'source-{name}' for name in sources}
        targets = {name: out / 'runs' / name for name in sources}
        raw_reports = {name: scratch / f'review-{name}' for name in sources}
        for name, commit in sources.items():
            checkout_version(source_repo, checkouts[name], commit)
            (targets[name] / 'cli').mkdir(parents=True)
            raw_reports[name].mkdir()
        with ThreadPoolExecutor(max_workers=jobs) as work:
            tasks = {}
            for name, commit in sources.items():
                future = work.submit(run_prediction_worker, checkouts[name], commit, archive, targets[name])
                tasks[future] = f'{name} public predictions'
            for mode in ('batch', 'top3'):
                for policy in ('first', 'latest'):
                    for entry in ENTRIES:
                        for name in sources:
                            future = work.submit(invoke, checkouts[name], archive / 'results-for-review.json',
                                                 archive / 'snapshot' / FREEZE_ROOT, targets[name] / 'cli',
                                                 raw_reports[name], entry, mode, policy)
                            tasks[future] = f'{name} {mode} {policy} {entry}'
            for future in as_completed(tasks):
                future.result()
                print(f'{tasks[future]} complete', flush=True)
        for name, commit in sources.items():
            checkout = checkouts[name]
            require(git(checkout, 'rev-parse', 'HEAD').decode().strip() == commit
                    and not git(checkout, 'status', '--porcelain'), f'checkout changed during replay: {commit}')
            write_json(targets[name] / 'cli/review-run.json', {
                'source_commit': commit, 'data_commit': DATA_COMMIT, 'public_cli_calls': 8,
                'snapshot_file_hashes_sha256': proof['snapshot_file_hashes_sha256'],
                'result_input_sha256': proof['results_for_review_sha256'],
            })


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source-git', required=True, type=Path, help='Local full source Git repository')
    parser.add_argument('--data-git', required=True, type=Path, help='Local pinned data commit, tree and selected objects')
    parser.add_argument('--baseline-ref', default=BASE_COMMIT, help='Baseline source ref')
    parser.add_argument('--parent-ref', default=PARENT_COMMIT, help='Audited parent source ref')
    parser.add_argument('--head-ref', required=True, help='Exact local fix source ref')
    parser.add_argument('--out', required=True, type=Path, help='New result directory')
    parser.add_argument('--github-summary', type=Path, help='Optional GitHub Actions step summary filename')
    parser.add_argument('--jobs', type=int, default=4, help='Concurrent independent prediction and review subprocesses')
    args = parser.parse_args()
    require(args.jobs >= 1, '--jobs must be positive')
    source_repo, data_repo, out = (path.resolve() for path in (args.source_git, args.data_git, args.out))
    require(source_repo.is_dir() and data_repo.is_dir(), 'source and data Git arguments must be existing local directories')
    out.mkdir(parents=True)
    archive = out / 'inputs'
    local_environment()
    references = {'baseline': args.baseline_ref, 'parent': args.parent_ref, 'head': args.head_ref}
    sources = references
    try:
        sources = resolve_sources(source_repo, references)
        prepare(data_repo, archive)
        proof = verify(data_repo, archive)
        write_json(archive / 'fixed-input-verification.json', proof)
        print('251 pinned input files verified | 74 raw results independently certified | 127 freeze clocks verified', flush=True)
        run_sources(source_repo, archive, out, proof, sources, args.jobs)
        require(verify(data_repo, archive) == proof, 'archived input bytes changed during replay')
        from replay_summary import summarize
        report = summarize(out, archive, sources, proof)
        write_reports(out, report, args.github_summary)
        require(report['status'] == 'PASS', 'fixed replay differs from the pinned comparisons; inspect summary.json')
    except Exception as error:
        if not (out / 'summary.json').exists():
            write_failure_report(out, sources, error, args.github_summary)
        raise
    print('PASS | 381 fresh predictions | 24 public review CLI calls | 100 matrices / 44,100 cells | 15 archived views / 138 rows',
          flush=True)


if __name__ == '__main__':
    main()
