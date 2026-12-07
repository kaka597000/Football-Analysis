"""Acquire one verified byte range or generate the Actions artifact index."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import time


HERE = Path(__file__).resolve().parent
MANIFEST = json.loads((HERE / 'manifest.json').read_bytes())
SOURCE = MANIFEST['source']
LIMIT = 512 * 1024 ** 2


def artifact_name(number):
    return f'pr152-fae4ed3-part-{number:02}-of-{len(MANIFEST["parts"]):02}'


def gh_json(endpoint):
    return json.loads(subprocess.check_output(['gh', 'api', endpoint], timeout=60))


def file_sha256(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def get_volume(number, out):
    if not 1 <= number <= len(MANIFEST['parts']):
        raise ValueError('invalid part number')
    part = MANIFEST['parts'][number - 1]
    endpoint = f'repos/{SOURCE["repository"]}/actions/artifacts/{SOURCE["id"]}'
    meta = gh_json(endpoint)
    if (meta['id'] != SOURCE['id'] or meta['workflow_run']['id'] != SOURCE['run_id']
            or meta['expired'] or meta['size_in_bytes'] != SOURCE['bytes']
            or meta['digest'] != 'sha256:' + SOURCE['sha256']):
        raise ValueError('original GitHub artifact differs from the pinned source')
    first = (number - 1) * MANIFEST['part_size']
    last = first + part['bytes'] - 1
    out.mkdir()
    path = out / part['filename']
    for attempt in range(1, 4):
        try:
            with path.open('wb') as stream:
                subprocess.run(['gh', 'api', '-H', f'Range: bytes={first}-{last}', endpoint + '/zip'],
                               stdout=stream, check=True, timeout=240)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
            if attempt == 3:
                raise
            time.sleep(2 * attempt)
            continue
        if path.stat().st_size != part['bytes'] or file_sha256(path) != part['sha256']:
            raise ValueError(f'{path.name}: source range size or SHA-256 mismatch')
        print(f'{path.name}  {part["bytes"]} bytes  sha256={part["sha256"]}')
        return


def write_index(out):
    repo, run = os.environ['GITHUB_REPOSITORY'], int(os.environ['GITHUB_RUN_ID'])
    run_url = f'https://github.com/{repo}/actions/runs/{run}'
    page = gh_json(f'repos/{repo}/actions/runs/{run}/artifacts?per_page=100')
    artifacts = {entry['name']: entry for entry in page['artifacts']}
    out.mkdir()
    for name in ('README.md', 'restore.py', 'manifest.json'):
        shutil.copyfile(HERE / name, out / name)
    lines = ['# PR #152 离线工件分卷', '',
             '审核提交 `fae4ed37c2a6d1eb07059c8f983100b840827a8c`。共 15 卷，可逐项交给连接器。'
             '解压索引工件后，按 README 在断网环境还原。', '',
             '原 ZIP 共 ' + f'{SOURCE["bytes"]:,}' + ' 字节，SHA-256 为 `' + SOURCE['sha256'] + '`。', '',
             '| 卷号 | 原始分卷字节数 | GitHub 下载字节数 | 获取分卷 |',
             '| ---: | ---: | ---: | --- |']
    locations = []
    checksums = []
    for part in MANIFEST['parts']:
        entry = artifacts[artifact_name(part['number'])]
        wrapped_bytes = entry['size_in_bytes']
        if (entry['expired'] or not 0 < wrapped_bytes < LIMIT
                or entry['workflow_run']['id'] != run
                or entry['workflow_run']['head_sha'] != os.environ['GITHUB_SHA']
                or not re.fullmatch(r'sha256:[0-9a-f]{64}', entry['digest'])):
            raise ValueError(f'invalid GitHub artifact metadata for {entry["name"]}')
        url = f'{run_url}/artifacts/{entry["id"]}'
        lines.append(f'| {part["number"]:02} | {part["bytes"]:,} | {wrapped_bytes:,} | [GitHub]({url}) |')
        locations.append(dict(number=part['number'], filename=part['filename'], artifact_id=entry['id'],
                              name=entry['name'], zip_bytes=wrapped_bytes, zip_digest=entry['digest'],
                              url=url, archive_download_url=entry['archive_download_url']))
        checksums.append(f'{part["sha256"]}  {part["filename"]}')
    (out / 'parts.sha256').write_text('\n'.join(checksums) + '\n', encoding='ascii')
    (out / 'artifacts.json').write_text(json.dumps(locations, indent=2) + '\n', encoding='utf-8')
    content = '\n'.join(lines) + '\n'
    (out / 'index.md').write_text(content, encoding='utf-8')
    with Path(os.environ['GITHUB_STEP_SUMMARY']).open('a', encoding='utf-8') as summary:
        summary.write(content)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    part = sub.add_parser('part')
    part.add_argument('--number', type=int, required=True)
    part.add_argument('--out', type=Path, required=True)
    index = sub.add_parser('index')
    index.add_argument('--out', type=Path, required=True)
    args = parser.parse_args()
    if args.command == 'part':
        get_volume(args.number, args.out)
    else:
        write_index(args.out)


if __name__ == '__main__':
    main()
