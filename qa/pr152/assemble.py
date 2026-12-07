"""Build the reviewer's portable inputs and seal the receipts of an offline run."""

import argparse
from datetime import datetime, timezone, timedelta
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys


HERE = Path(__file__).resolve().parent
KIT_FILES = ('README.md', 'pins.json', 'verify.py', 'git_assets.py', 'cases.py', 'replay.py', 'review.py',
             'vendor_assets.py', 'vendor-lock.json', 'run-offline.sh')


def write(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')


def checksum(path):
    with path.open('rb') as handle:
        return hashlib.file_digest(handle, 'sha256').hexdigest()


def manifest(root):
    target = root / 'SHA256SUMS'
    with target.open('x', encoding='utf-8', newline='\n') as summary:
        for path in sorted(root.rglob('*')):
            if path.is_symlink():
                raise ValueError(f'unexpected symlink in delivery: {path}')
            if path == target or path.is_dir():
                continue
            if not path.is_file():
                raise ValueError(f'not a regular output file: {path}')
            summary.write(f'{checksum(path)}  {path.relative_to(root).as_posix()}\n')


def fetch(out):
    """Only this acquisition step and the vendor download need an external service."""
    out.mkdir()
    for name, source in json.loads((HERE / 'pins.json').read_bytes()).items():
        repo = out / f'{name}.git'
        subprocess.run(['git', 'init', '-q', '--bare', repo], check=True)
        refs = [f'{sha}:refs/heads/{label}' for label, sha in source['revisions'].items()]
        subprocess.run(['git', '-C', repo, '-c', 'gc.auto=0', 'fetch', '--quiet', '--no-tags', '--depth=1',
                        '--no-recurse-submodules', f'https://github.com/{source["repository"]}.git', *refs], check=True)


def build(args):
    root = args.out.resolve()
    root.mkdir()
    kit = root / 'kit'
    kit.mkdir()
    for name in KIT_FILES:
        shutil.copyfile(HERE / name, kit / name)
    shutil.copyfile(HERE / 'README.md', root / 'README.md')
    if args.local_objects is None:
        subprocess.run([sys.executable, '-B', kit / 'git_assets.py', 'build',
                        '--source', args.source, '--data', args.data, '--out', kit / 'objects'], check=True)
    else:
        # Optional local cache for rehearsing the same bundle. The offline
        # restorer verifies its pinned commit, tree, object set and hashes.
        (kit / 'objects').mkdir()
        for name in ('manifest.json', 'source.pack', 'data.pack'):
            src, dst = args.local_objects / name, kit / 'objects' / name
            try:
                os.link(src, dst)
            except OSError:
                shutil.copyfile(src, dst)
    vendor = [sys.executable, '-B', kit / 'vendor_assets.py', '--out', kit / 'vendor']
    if args.vendor_cache:
        vendor.extend(['--cache', args.vendor_cache])
    subprocess.run(vendor, check=True)
    manifest(kit)


def seal(args):
    root, result = args.out.resolve(), args.results.resolve()
    proof = json.loads((result / 'evidence/verification.json').read_bytes())
    pins = json.loads((HERE / 'pins.json').read_bytes())
    if (proof['status'] != 'PASS' or proof['pins'] != pins or proof['network_interfaces'] != ['lo']
            or proof['role'] != 'engineering' or proof['merge_approval'] is not None):
        raise ValueError('sealed receipts require a successful loopback-only run at the pinned revisions')
    receipts = root / 'receipts'
    shutil.copytree(result / 'evidence', receipts, symlinks=True)
    shutil.copyfile(result / 'runtime-install.log', receipts / 'runtime-install.log')
    shutil.copyfile(result / 'repos/git-verification.json', receipts / 'git-verification.json')
    files = json.loads((root / 'kit/objects/manifest.json').read_bytes())
    write(root / 'artifact.json', {
        'schema': 'wcpp-pr152-offline-artifact-v1', 'sealed_at_beijing': datetime.now(
            timezone(timedelta(hours=8))).isoformat(timespec='seconds'),
        'qa_source': args.qa_sha, 'actions_run': args.run_url, 'pins': pins,
        'source_and_data_completeness': 'All tracked blobs and trees of every pinned revision',
        'git_packs': {k: v['pack'] for k, v in files['repositories'].items()},
        'kit_manifest_sha256': checksum(root / 'kit/SHA256SUMS'), 'execution_receipt': 'receipts/verification.json',
        'offline_network_interfaces': proof['network_interfaces'], 'reviewer_merge_approval': None,
    })
    manifest(root)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='action', required=True)
    download = commands.add_parser('fetch')
    download.add_argument('--out', type=Path, required=True)
    package = commands.add_parser('build')
    package.add_argument('--source', type=Path)
    package.add_argument('--data', type=Path)
    package.add_argument('--local-objects', type=Path)
    package.add_argument('--vendor-cache', type=Path)
    package.add_argument('--out', type=Path, required=True)
    archive = commands.add_parser('seal')
    archive.add_argument('--out', type=Path, required=True)
    archive.add_argument('--results', type=Path, required=True)
    archive.add_argument('--qa-sha', required=True)
    archive.add_argument('--run-url', required=True)
    args = parser.parse_args()
    if args.action == 'fetch':
        fetch(args.out)
    elif args.action == 'build':
        if not args.local_objects and not (args.source and args.data):
            parser.error('build requires --source and --data, or --local-objects')
        build(args)
    else:
        seal(args)


if __name__ == '__main__':
    main()
