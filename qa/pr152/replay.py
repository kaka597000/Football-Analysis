#!/usr/bin/env python3
"""Replay PR #152's locked prematch fixtures through both public prediction services."""

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import hashlib
import json
import math
import os
from pathlib import Path
import platform
import subprocess
import sys
import tempfile


COMMITS = {
    'base': '52de4105bca9da0eb77e8b868a26224c0f6bbb10',
    'head': 'fae4ed37c2a6d1eb07059c8f983100b840827a8c',
    'data': 'd03d64d30c98002d3fe5ebe1655d52848a561485',
}
ARCHIVE = 'forecasts/issued-analyses'
ARCHIVE_TREE = '1cd0c3e4df150894cbf55b365b23d254687341a6'
TRACK = 'sharp-consensus-kernel'
REFERENCE = 'febcd247fbc5af28285c01158fae3096c5e252dfdedb44f71ca6a1c2b51611f1'
PROTECTED = (
    'status', 'primary', 'primary_probability', 'top3', 'decoupled_top3', 'kernel_top3',
    'consensus_top3', 'wdl', 'wdl_probabilities', 'full_win_total', 'matrix', 'matrix_hash',
    'kernel_matrix_sha256', 'consensus_matrix_sha256', 'formal_kpi_eligible', 'reasons',
    'match_alerts', 'market_movement', 'team_goal_analysis', 'score_distribution_audit',
)
EXPECTED = {
    'records': 127, 'distinct_matches': 123, 'first_prematch': 123, 'revisions': 4,
    'available': 100, 'abstain': 27, 'matrix_cells': 44_100,
}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def sha256(raw):
    return hashlib.sha256(raw).hexdigest()


def encoded(value):
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False,
    ).encode('utf-8')


def digest(value):
    return sha256(encoded(value))


def write_json(path, value, *, compact=False):
    raw = (encoded(value) if compact else json.dumps(
        value, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False,
    ).encode('utf-8')) + b'\n'
    path.write_bytes(raw)
    return sha256(raw)


def instant(value):
    result = datetime.fromisoformat(value.replace('Z', '+00:00'))
    require(result.utcoffset() is not None, f'missing timezone: {value}')
    return result


def git_environment():
    env = {key: val for key, val in os.environ.items() if not key.upper().startswith('GIT_')}
    return env | {
        'GIT_ALLOW_PROTOCOL': 'file', 'GIT_NO_LAZY_FETCH': '1', 'GIT_NO_REPLACE_OBJECTS': '1',
        'GIT_OPTIONAL_LOCKS': '0', 'GIT_TERMINAL_PROMPT': '0',
        'GIT_CONFIG_NOSYSTEM': '1', 'GIT_CONFIG_GLOBAL': os.devnull,
        'GIT_CONFIG_COUNT': '1', 'GIT_CONFIG_KEY_0': 'core.fsmonitor', 'GIT_CONFIG_VALUE_0': 'false',
    }


def git(repo, *args):
    return subprocess.check_output(
        ['git', '-C', str(repo), *args], env=git_environment(),
    )


def git_object_id(kind, raw):
    return hashlib.sha1(f'{kind} {len(raw)}\0'.encode('ascii') + raw).hexdigest()


def verify_worktree(repo, expected):
    top = Path(git(repo, 'rev-parse', '--show-toplevel').decode('utf-8').strip()).resolve()
    actual = git(repo, 'rev-parse', 'HEAD').decode('ascii').strip()
    require(repo == top and actual == expected, f'{repo}: expected worktree at {expected}, found {actual} at {top}')
    require(git_object_id('commit', git(repo, 'cat-file', 'commit', expected)) == expected,
            f'{repo}: commit bytes differ from {expected}')
    require(not git(repo, 'status', '--porcelain=v1', '--untracked-files=all', '--ignore-submodules=none'),
            f'{repo}: worktree must be clean')


def git_blobs(repo, revision, *paths):
    """Read path, type, and blob identity from an immutable Git tree."""
    objects = {}
    for entry in git(repo, 'ls-tree', '-r', '-z', revision, '--', *paths).split(b'\0'):
        if not entry:
            continue
        metadata, name = entry.split(b'\t', 1)
        mode, kind, oid = metadata.decode('ascii').split()
        path = name.decode('utf-8')
        require(kind == 'blob' and mode in ('100644', '100755') and path not in objects,
                f'expected a unique regular Git blob: {path}')
        objects[path] = oid
    return objects


def verify_source_files(repo, revision):
    entries = git_blobs(
        repo, revision, 'runtime', 'configs', 'models', 'manifests', 'requirements.txt',
        'scripts/archive_and_review.py',
    )
    require('runtime/prediction_service.py' in entries, f'{repo}: missing prediction service')
    for path, oid in entries.items():
        file = repo / path
        require(file.resolve() == file and file.is_file() and git_object_id('blob', file.read_bytes()) == oid,
                f'{repo}: checkout bytes differ from the source blob {path}')
    extra_modules = [
        path.relative_to(repo).as_posix() for path in (repo / 'runtime').rglob('*.py')
        if path.relative_to(repo).as_posix() not in entries
    ]
    require(not extra_modules, f'{repo}: extra runtime Python modules {extra_modules}')


def read_blob(repo, path, oid):
    """Return committed bytes only after checking the corresponding checkout file."""
    raw = git(repo, 'cat-file', 'blob', oid)
    file = repo / path
    require(git_object_id('blob', raw) == oid and file.resolve() == file and file.is_file()
            and file.read_bytes() == raw, f'{repo}: checkout bytes differ from the data blob {path}')
    return raw


def stage_archive(data, freezes):
    """Stage the entire pinned forecast subtree for the public archive readers."""
    tree = git(data, 'rev-parse', f"{COMMITS['data']}:{ARCHIVE}").decode('ascii').strip()
    require(tree == ARCHIVE_TREE, f'forecast archive tree differs: {tree}')
    objects = git_blobs(data, COMMITS['data'], ARCHIVE)
    require(len(objects) == len(set(objects.values())) == EXPECTED['records'],
            'expected 127 distinct freeze blobs in the pinned archive')
    manifest, first = {}, {}
    for path, oid in sorted(objects.items()):
        raw = read_blob(data, path, oid)
        record = json.loads(raw)
        mid, fid, rev = (record[key] for key in ('match_id', 'freeze_id', 'revision'))
        scope = {'match_id': mid, 'stage': 'prematch', 'track': TRACK}
        folder = digest(scope)
        target = freezes / folder / f'{rev:06d}.json'
        slot = 'FIRST_PREMATCH' if rev == 1 else 'SEPARATE_REVISION_OR_STAGE'
        fixture = record['fixture']
        require(path == f'{ARCHIVE}/{folder}/{target.name}' and fid == f'{folder[:16]}-v{rev:06d}'
                and fid not in manifest and record['schema'] == 'WCPP-ISSUED-FREEZE-1'
                and record['evaluation_slot'] == slot and fixture['match_id'] == mid
                and all(record[key] == value for key, value in scope.items()),
                f'invalid freeze identity or duplicate freeze: {path}')
        require(instant(fixture['cutoff_at']) <= instant(record['recorded_at']) < instant(fixture['kickoff_at']),
                f'invalid prematch time boundary: {fid}')
        manifest[fid] = {
            'match_id': mid, 'archive_path': path, 'archive_git_blob': oid, 'archive_file_sha256': sha256(raw),
            'record_sha256': record['record_sha256'], 'fixture_sha256': digest(fixture), 'evaluation_slot': slot,
        }
        if rev == 1:
            require(mid not in first, f'duplicate first prematch record: {mid}')
            first[mid] = record
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(raw)
    require({row['match_id'] for row in manifest.values()} == set(first)
            and len(first) == EXPECTED['first_prematch'], 'first prematch archive membership differs')
    return manifest, first


def child_environment(repo, bytecode_dir):
    env = {key: val for key, val in git_environment().items() if not key.upper().startswith('PYTHON')}
    env.update({
        'PYTHONPATH': os.pathsep.join((str(repo), str(repo / 'runtime'))),
        'PYTHONPYCACHEPREFIX': str(bytecode_dir), 'PYTHONHASHSEED': '0', 'PYTHONNOUSERSITE': '1',
        'OPENBLAS_NUM_THREADS': '1', 'OMP_NUM_THREADS': '1', 'MKL_NUM_THREADS': '1',
        'BLIS_NUM_THREADS': '1', 'VECLIB_MAXIMUM_THREADS': '1',
        'NPY_DISABLE_CPU_FEATURES': (
            'AVX512F' if platform.machine().lower() in ('x86_64', 'amd64', 'i386', 'i686', 'x86') else ''
        ),
    })
    return env


def replay_environment():
    import numpy
    import scipy
    from numpy.lib import introspect

    require(numpy.__version__ == '2.3.5' and scipy.__version__ == '1.17.0',
            'install the pinned NumPy and SciPy versions in requirements.txt')
    return {
        'python': sys.version,
        'system': platform.system(),
        'machine': platform.machine(),
        'numpy': numpy.__version__,
        'scipy': scipy.__version__,
        'numpy_simd': introspect.opt_func_info(func_name='add'),
        'settings': {key: os.environ[key] for key in (
            'PYTHONHASHSEED', 'OPENBLAS_NUM_THREADS', 'OMP_NUM_THREADS', 'MKL_NUM_THREADS',
            'BLIS_NUM_THREADS', 'VECLIB_MAXIMUM_THREADS', 'NPY_DISABLE_CPU_FEATURES',
        )},
    }


def matrix_size(prediction):
    matrix = prediction['matrix']
    if prediction['status'] == 'ABSTAIN':
        require(matrix is None and bool(prediction['reasons']), 'abstention must have a reason and no matrix')
        return 0
    require(prediction['status'] == 'AVAILABLE' and isinstance(matrix, list) and len(matrix) == 21
            and all(isinstance(row, list) and len(row) == 21 for row in matrix),
            'available predictions must have a 21 by 21 matrix')
    require(all(type(cell) is float and math.isfinite(cell) and cell >= 0 for row in matrix for cell in row),
            'matrix contains an invalid probability')
    require(digest(matrix) == prediction['matrix_hash'] == prediction['consensus_matrix_sha256'],
            'reported consensus matrix hashes do not match the complete replayed matrix')
    return sum(map(len, matrix))


def run_worker(role, repo, freezes, destination):
    from runtime import prediction_service
    from runtime.research import analysis_freeze

    require(Path(prediction_service.__file__).resolve() == repo / 'runtime/prediction_service.py'
            and Path(analysis_freeze.__file__).resolve() == repo / 'runtime/research/analysis_freeze.py',
            f'{role}: the public prediction service or freeze verifier loaded from another checkout')
    environment = replay_environment()
    revision = COMMITS[role]
    records = analysis_freeze.load_verified(freezes, stage='prematch', track=TRACK)
    require(len(records) == EXPECTED['records'], f'{role}: public loader must verify all 127 freezes')
    cli = repo / 'runtime/predict_active.py'
    cli_sha = sha256(cli.read_bytes())
    engine_sha = sha256((repo / 'runtime/sharp_consensus_kernel.py').read_bytes())
    rows = {}
    for record in records:
        fid = record['freeze_id']
        require(fid not in rows, f'{role}: duplicate replay of freeze {fid}')
        fixture = record['fixture']
        fixture_sha = digest(fixture)
        forecast = prediction_service.run(fixture)
        audit = forecast['execution_audit']
        require(digest(fixture) == fixture_sha == audit['fixture_sha256']
                and forecast['match_id'] == fixture['match_id'] == record['match_id'],
                f'{role}/{fid}: execution audit does not bind the original fixture')
        require(audit['source_identity'] == {
            'commit': revision, 'worktree_dirty': False, 'status': 'GIT_IDENTIFIED',
        } and Path(audit['entrypoint']).resolve() == cli and audit['entrypoint_sha256'] == cli_sha
                and audit['engine_sha256'] == engine_sha and forecast['model_version'] == 'WCPP-SHARP-KERNEL-1',
                f'{role}/{fid}: execution source or model identity differs')
        missing = [key for key in PROTECTED if key not in forecast]
        require(not set(missing).difference(('reasons',)) and type(forecast['formal_kpi_eligible']) is bool,
                f'{role}/{fid}: protected field missing: {missing}')
        rows[fid] = {
            'match_id': record['match_id'], 'evaluation_slot': record['evaluation_slot'],
            'record_sha256': record['record_sha256'], 'fixture_sha256': fixture_sha,
            'matrix_cells': matrix_size(forecast), 'forecast': forecast,
        }
    write_json(destination, {
        'commit': revision, 'environment': environment, 'public_entrypoint': 'runtime.prediction_service.run',
        'prediction_service_sha256': sha256(Path(prediction_service.__file__).read_bytes()), 'rows': rows,
    }, compact=True)


def project_run(run, manifest, role):
    rows = run['rows']
    require(run['commit'] == COMMITS[role] and rows.keys() == manifest.keys(), f'{role}: wrong replay membership')
    counts = Counter(row['forecast']['status'] for row in rows.values())
    counts.update(row['evaluation_slot'] for row in rows.values())
    for fid, row in rows.items():
        require(all(row[key] == manifest[fid][key] for key in (
            'match_id', 'fixture_sha256', 'record_sha256', 'evaluation_slot',
        )), f'{role}/{fid}: worker replayed different input bytes')
    projection = {
        fid: {
            'fixture_sha256': row['fixture_sha256'], 'record_sha256': row['record_sha256'],
            'value_sha256': {key: digest(row['forecast'].get(key)) for key in PROTECTED},
        } for fid, row in rows.items()
    }
    return projection, {
        'records': len(rows), 'distinct_matches': len({row['match_id'] for row in rows.values()}),
        'first_prematch': counts['FIRST_PREMATCH'], 'revisions': counts['SEPARATE_REVISION_OR_STAGE'],
        'available': counts['AVAILABLE'], 'abstain': counts['ABSTAIN'],
        'matrix_cells': sum(row['matrix_cells'] for row in rows.values()),
    }


def compare(runs, manifest, out, summary, require_reference):
    require(runs['base']['environment'] == runs['head']['environment'], 'worker numerical environments differ')
    summary['execution_environment'] = runs['base']['environment']
    projections = {}
    summary['counts'] = {'expected': EXPECTED}
    for role, run in runs.items():
        projections[role], summary['counts'][role] = project_run(run, manifest, role)
    observed = {role: digest(rows) for role, rows in projections.items()}
    reference_matches = all(value == REFERENCE for value in observed.values())
    summary['reference_fingerprint'] = {
        'expected_sha256': REFERENCE, 'observed_sha256': observed, 'matches': reference_matches,
        'required': require_reference,
    }
    by_freeze = {}
    for fid, entry in manifest.items():
        base = runs['base']['rows'][fid]['forecast']
        head = runs['head']['rows'][fid]['forecast']
        differences = [
            key for key in PROTECTED
            if (key in base) != (key in head) or encoded(base.get(key)) != encoded(head.get(key))
        ]
        outcome = {**entry, 'differing_fields': differences}
        for role, run in runs.items():
            row = run['rows'][fid]
            outcome[role] = {
                'status': row['forecast']['status'], 'matrix_cells': row['matrix_cells'],
                'missing_fields': [key for key in PROTECTED if key not in row['forecast']],
                'value_sha256': projections[role][fid]['value_sha256'],
            }
        by_freeze[fid] = outcome
    summary['protected_values_compared'] = len(by_freeze) * len(PROTECTED)
    summary['difference_count'] = sum(len(row['differing_fields']) for row in by_freeze.values())
    summary['differing_freezes'] = sum(bool(row['differing_fields']) for row in by_freeze.values())
    summary['by_freeze'] = {'path': 'by-freeze.json', 'sha256': write_json(out / 'by-freeze.json', by_freeze)}
    require(all(counts == EXPECTED for counts in summary['counts'].values()), 'fixed replay counts differ')
    require(summary['difference_count'] == 0, f"{summary['difference_count']} protected field values differ")
    require(not require_reference or reference_matches, 'published Linux reference fingerprint differs')


def run_version(role, repo, freezes, raw, bytecode_dir, receipt):
    path, log = raw / f'{role}.json', raw / f'{role}.log'
    command = [
        sys.executable, '-B', '-P', str(Path(__file__).resolve()), '--worker',
        role, str(repo), str(freezes), str(path),
    ]
    completed = subprocess.run(command, cwd=repo, env=child_environment(repo, bytecode_dir),
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT, check=False)
    log.write_bytes(completed.stdout)
    receipt.update(path=f'raw/{path.name}', log=f'raw/{log.name}', exit_code=completed.returncode)
    require(completed.returncode == 0, f'{role}: public prediction replay failed, see {log}')
    content = path.read_bytes()
    receipt['sha256'] = sha256(content)
    return json.loads(content)


def cli_parser(description):
    parser = argparse.ArgumentParser(description=description)
    for role in COMMITS:
        parser.add_argument(f'--{role}', type=Path, required=True, help=f'Clean worktree at {COMMITS[role]}')
    parser.add_argument('--out', type=Path, required=True, help='New output directory')
    return parser


def checkout_options(args):
    repos = {role: getattr(args, role).resolve() for role in COMMITS}
    out = args.out.resolve()
    require(not any(out.is_relative_to(repo) for repo in repos.values()),
            'output directory must be outside the input worktrees')
    return repos, out


def verify_inputs(repos):
    for role, repo in repos.items():
        verify_worktree(repo, COMMITS[role])
        if role != 'data':
            verify_source_files(repo, COMMITS[role])


def main(argv=None):
    parser = cli_parser(__doc__)
    parser.add_argument('--require-reference', action='store_true',
                        help='Also require the published Linux fingerprint for both runs')
    args = parser.parse_args(argv)
    summary = {'schema': 'WCPP-PR152-PREDICTION-REPLAY-1', 'status': 'FAIL',
               'commits': COMMITS, 'protected_fields': PROTECTED, 'runs': {}}
    created = False
    try:
        repos, out = checkout_options(args)
        out.mkdir(parents=True)
        created = True
        raw = out / 'raw'
        raw.mkdir()
        verify_inputs(repos)
        with tempfile.TemporaryDirectory(prefix='wcpp-pr152-prediction-') as tmp:
            scratch = Path(tmp)
            freezes = scratch / 'issued-analyses'
            manifest, _ = stage_archive(repos['data'], freezes)
            summary['archive'] = {'tree_sha1': ARCHIVE_TREE, 'manifest_sha256': digest(manifest)}
            with ThreadPoolExecutor(max_workers=2) as pending:
                jobs = {}
                for role in ('base', 'head'):
                    print(f'Replaying {role} {COMMITS[role]}', flush=True)
                    receipt = {'source_commit': COMMITS[role]}
                    summary['runs'][role] = receipt
                    jobs[role] = pending.submit(run_version, role, repos[role], freezes, raw, scratch / 'bytecode', receipt)
                runs = {role: job.result() for role, job in jobs.items()}
            compare(runs, manifest, out, summary, args.require_reference)
        verify_inputs(repos)
        summary['status'] = 'PASS'
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        summary['failure'] = str(exc)
        print(str(exc), file=sys.stderr)
    if created:
        write_json(out / 'summary.json', summary)
        print(out / 'summary.json')
    return 0 if summary['status'] == 'PASS' else 1


if __name__ == '__main__':
    if len(sys.argv) == 6 and sys.argv[1] == '--worker':
        run_worker(sys.argv[2], *(Path(value) for value in sys.argv[3:]))
    else:
        raise SystemExit(main())
