#!/usr/bin/env python3
"""Restore and verify PR #151 Git objects from the local packs."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory


SCHEMA = 'wcpp-pr151-offline-git-v1'
DATA_COMMIT = 'dc8b608b04aeb39006887517376de85feb4b1dae'
DATA_TREE = '85272cf658e2ee51bb19c53502338d6fd5ea4d7c'
SHA1 = re.compile(r'^[0-9a-f]{40}$')


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def git_env():
    """Disable external Git configuration, object overrides, and every fetch protocol."""
    env = {key: value for key, value in os.environ.items() if not key.startswith('GIT_')}
    return dict(env, LC_ALL='C', GIT_ALLOW_PROTOCOL='', GIT_CONFIG_NOSYSTEM='1',
                GIT_CONFIG_GLOBAL=os.devnull, GIT_NO_LAZY_FETCH='1', GIT_NO_REPLACE_OBJECTS='1',
                GIT_TERMINAL_PROMPT='0')


def git(repo, *args, data=None, stdin=None, stdout=subprocess.PIPE, check=True):
    return subprocess.run(['git', '-C', str(repo), *args], env=git_env(), input=data,
                          stdin=stdin, stdout=stdout, stderr=subprocess.PIPE, check=check)


def git_text(repo, *args):
    return git(repo, *args).stdout.decode('utf-8').strip()


def file_metadata(path):
    with path.open('rb') as file:
        checksum = hashlib.file_digest(file, 'sha256').hexdigest()
    return {'file': path.name, 'bytes': path.stat().st_size, 'sha256': checksum}


def verified_file(root, expected, filename):
    path = root / filename
    require(not path.is_symlink() and path.is_file(), f'missing regular pack or inventory: {filename}')
    metadata = file_metadata(path)
    require(all(expected[key] == value for key, value in metadata.items()), f'checksum/size mismatch: {filename}')
    return path


def entries(repo, revision, *, sizes=False):
    args = ['ls-tree', '--full-tree', '-r', '-t', '-z']
    if sizes:
        args.append('-l')
    for row in git(repo, *args, revision).stdout.split(b'\0'):
        if row:
            header, path = row.split(b'\t', 1)
            mode, kind, oid, *length = header.decode('ascii').split()
            entry = {'path': path.decode('utf-8'), 'mode': mode, 'kind': kind, 'oid': oid}
            if sizes and kind == 'blob':
                entry['bytes'] = int(length[0])
            yield entry


def object_count(repo):
    return len(git(repo, 'cat-file', '--batch-all-objects', '--batch-check=%(objectname)').stdout.splitlines())


def import_pack(repo, path, expected_count):
    before = object_count(repo)
    with path.open('rb') as file:
        pack = git(repo, 'index-pack', '--stdin', stdin=file).stdout.decode('ascii').strip().split()
    require(len(pack) == 2 and pack[0] == 'pack' and SHA1.fullmatch(pack[1]), 'invalid Git pack index receipt')
    require(object_count(repo) - before == expected_count, f'unexpected object count in {path.name}')
    return pack[1]


def check_fsck(repo, omitted):
    result = git(repo, 'fsck', '--full', '--no-dangling', '--no-reflogs', check=False)
    if not omitted:
        require(result.returncode == 0, f'git fsck failed for {repo.name}: {result.stderr.decode(errors="replace")}')
        return result.returncode
    text = result.stdout.decode('ascii')
    missing = set(re.findall(r'^missing blob ([0-9a-f]{40})$', text, flags=re.MULTILINE))
    links = set(re.findall(r'^\s+to\s+blob ([0-9a-f]{40})$', text, flags=re.MULTILINE))
    known = re.compile(r'^(?:missing blob |broken link from\s+tree |\s+to\s+blob )[0-9a-f]{40}$')
    require(result.returncode == 2 and not result.stderr and missing == omitted and links == omitted
            and all(known.fullmatch(line) for line in text.splitlines()),
            'data git fsck found a discrepancy beyond the declared omitted blobs')
    return result.returncode


def verify_offline_repo(repo):
    require(not git_text(repo, 'remote') and not (repo / 'objects/info/alternates').exists(),
            f'offline repository unexpectedly depends on external Git storage: {repo.name}')


def restore_source(repo, manifest, pack, pins):
    git(repo.parent, 'init', '--bare', '--quiet', '--object-format=sha1', str(repo))
    pack_id = import_pack(repo, pack, manifest['pack']['objects'])
    revisions = {label: pins[f'{label}_commit'] for label in ('baseline', 'pre_quote_fix', 'parent', 'product')}
    require(set(manifest['revisions']) == revisions.keys(), 'unexpected source revision inventory')
    for label, commit in revisions.items():
        require(SHA1.fullmatch(commit), f'invalid pinned source revision: {label}')
        declared = manifest['revisions'][label]
        files = sum(entry['kind'] == 'blob' for entry in entries(repo, commit))
        require(declared == {'commit': commit, 'tree': git_text(repo, 'rev-parse', f'{commit}^{{tree}}'), 'files': files},
                f'source tree identity changed: {label}')
        git(repo, 'update-ref', f'refs/heads/{label}', commit)
    require(git_text(repo, 'rev-parse', f"{revisions['product']}^1") == revisions['parent'],
            'pinned product parent differs')
    require(git_text(repo, 'rev-parse', f"{revisions['parent']}^1") == revisions['pre_quote_fix'],
            'pinned pre-quote-fix control is not the parent of the already repaired quote-donor revision')
    git(repo, 'merge-base', '--is-ancestor', revisions['baseline'], revisions['pre_quote_fix'])
    git(repo, 'symbolic-ref', 'HEAD', 'refs/heads/product')
    verify_offline_repo(repo)
    return {'fsck_exit_code': check_fsck(repo, set()), 'pack_id': pack_id, 'pack_sha256': manifest['pack']['sha256'],
            'objects': manifest['pack']['objects'], 'revisions': manifest['revisions'], 'history': 'complete'}


def check_inventory(repo, inventory):
    tree = list(entries(repo, DATA_COMMIT))
    declared = [json.loads(line) for line in inventory.read_text(encoding='utf-8').splitlines()]
    expected = [{key: entry[key] for key in ('path', 'mode', 'kind', 'oid')} for entry in declared]
    require(tree == expected, 'fixed data tree differs from the path inventory')
    return [entry for entry in declared if entry['kind'] == 'blob']


def verify_blob_objects(repo, files, expected_missing):
    sizes = {entry['oid']: entry['bytes'] for entry in files}
    sha_list = sorted(sizes)
    receipt = git(repo, 'cat-file', '--batch-check=%(objectname) %(objecttype) %(objectsize)',
                  data=('\n'.join(sha_list) + '\n').encode('ascii')).stdout.decode('ascii').splitlines()
    require(len(receipt) == len(sha_list), 'incomplete Git blob verification')
    for sha, line in zip(sha_list, receipt):
        expected = f'{sha} missing' if sha in expected_missing else f'{sha} blob {sizes[sha]}'
        require(line == expected, f'wrong blob or coverage at object {sha}')


def restore_data(repo, manifest, pack, inventory, extra):
    require(manifest['commit'] == DATA_COMMIT and manifest['tree'] == DATA_TREE, 'wrong fixed data revision')
    require(manifest['history'] == 'shallow_at_fixed_commit', 'invalid data history boundary')
    git(repo.parent, 'init', '--bare', '--quiet', '--object-format=sha1', str(repo))
    pack_id = import_pack(repo, pack, manifest['pack']['objects'])
    (repo / 'shallow').write_text(DATA_COMMIT + '\n', encoding='ascii')
    git(repo, 'update-ref', 'refs/heads/fixed', DATA_COMMIT)
    git(repo, 'symbolic-ref', 'HEAD', 'refs/heads/fixed')
    require(git_text(repo, 'rev-parse', 'HEAD^{tree}') == DATA_TREE, 'data root tree SHA changed')
    verify_offline_repo(repo)

    files = check_inventory(repo, inventory)
    bundled = {entry['oid'] for entry in files if entry['bundled'] is True}
    tree_only = [entry for entry in files if entry['oid'] not in bundled]
    omitted = {entry['oid'] for entry in tree_only}
    required = set(manifest['required_paths'])
    included = {entry['path'] for entry in files if entry['oid'] in bundled}
    prefixes = tuple(manifest['included_prefixes'])
    extra_paths = set(manifest['additional_index_and_result_paths']) | set(manifest['git_control_paths'])
    prefix_paths = {entry['path'] for entry in files if entry['path'].startswith(prefixes)}
    require(required | extra_paths | prefix_paths <= included, 'a required replay or inventory path lacks its blob')
    require(verify_reported_counts(files, bundled, omitted, manifest['counts']), 'wrong data coverage totals')
    verify_blob_objects(repo, files, omitted)

    extra_pack_id = None
    if extra is not None:
        extra_manifest = json.loads((extra / 'manifest.json').read_text(encoding='utf-8'))
        require(extra_manifest['schema'] == SCHEMA and extra_manifest['commit'] == DATA_COMMIT
                and extra_manifest['tree'] == DATA_TREE and extra_manifest['base_pack_sha256'] == manifest['pack']['sha256']
                and extra_manifest['pack']['objects'] == len(omitted), 'the data supplement does not match this main pack')
        extra_pack = verified_file(extra, extra_manifest['pack'], 'data-extra.pack')
        extra_pack_id = import_pack(repo, extra_pack, len(omitted))
        omitted, tree_only = set(), []
        verify_blob_objects(repo, files, omitted)

    remaining = repo.parent / 'data-tree-only.jsonl'
    with remaining.open('w', encoding='utf-8') as file:
        for entry in tree_only:
            file.write(json.dumps(entry, ensure_ascii=False, sort_keys=True) + '\n')
    return {
        'commit': DATA_COMMIT, 'tree': DATA_TREE, 'history': manifest['history'],
        'pack_id': pack_id, 'pack_sha256': manifest['pack']['sha256'], 'supplement_pack_id': extra_pack_id,
        'fsck_exit_code': check_fsck(repo, omitted), 'all_tree_entries_verified': True,
        'checkout_complete': not omitted, 'expected_missing_blob_objects': len(omitted),
        'paths_with_blobs': len(files) - len(tree_only), 'paths_only_in_tree': len(tree_only),
        'replay_required_paths_verified': len(required), 'tree_only_inventory': file_metadata(remaining),
    }


def verify_reported_counts(files, bundled, omitted, counts):
    return counts == {
        'paths': len(files), 'paths_with_blobs': sum(entry['oid'] in bundled for entry in files),
        'paths_only_in_tree': sum(entry['oid'] in omitted for entry in files),
        'blob_objects': len(bundled) + len(omitted), 'bundled_blob_objects': len(bundled),
        'omitted_blob_objects': len(omitted), 'raw_path_bytes': sum(entry['bytes'] for entry in files),
        'raw_path_bytes_with_blobs': sum(entry['bytes'] for entry in files if entry['oid'] in bundled),
    }


def restore(out, extra):
    objects = Path(__file__).resolve().parent.parent / 'objects'
    manifest = json.loads((objects / 'manifest.json').read_text(encoding='utf-8'))
    pins = json.loads((objects.parent / 'pins.json').read_text(encoding='utf-8'))
    require(manifest['schema'] == SCHEMA and manifest['object_format'] == 'sha1', 'unsupported Git object package')
    source_pack = verified_file(objects, manifest['source']['pack'], 'source.pack')
    data_pack = verified_file(objects, manifest['data']['pack'], 'data.pack')
    data_tree = verified_file(objects, manifest['data']['tree_inventory'], 'data-tree.jsonl')
    require(not out.exists() and not out.is_symlink(), f'output already exists: {out}')
    out.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix='.restore-git-', dir=out.parent) as temp:
        stage = Path(temp)
        source = restore_source(stage / 'source.git', manifest['source'], source_pack, pins)
        data = restore_data(stage / 'data.git', manifest['data'], data_pack, data_tree, extra)
        report = {'schema': SCHEMA, 'source': source, 'data': data, 'external_transports_allowed': False}
        rendered = json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + '\n'
        (stage / 'git-verification.json').write_text(rendered, encoding='utf-8')
        out.mkdir()
        for name in ('source.git', 'data.git', 'data-tree-only.jsonl', 'git-verification.json'):
            (stage / name).rename(out / name)
    print(rendered, end='')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', type=Path, required=True, help='new directory for source.git and data.git')
    parser.add_argument('--extra-data', type=Path, help='directory containing the optional data supplement')
    args = parser.parse_args()
    try:
        restore(args.out.absolute(), args.extra_data)
    except subprocess.CalledProcessError as error:
        parser.exit(1, error.stderr.decode('utf-8', errors='replace') or f'Git command failed: {error}\n')
    except (OSError, KeyError, TypeError, ValueError) as error:
        parser.exit(1, f'{error}\n')


if __name__ == '__main__':
    main()
