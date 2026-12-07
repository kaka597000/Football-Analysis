#!/usr/bin/env python3
"""Assemble and independently replay the pinned PR #151 evidence pack."""

import argparse
from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import monotonic
from urllib.request import urlopen


KIT = Path(__file__).resolve().parent
BEIJING = timezone(timedelta(hours=8))
SHA1 = re.compile(r'[0-9a-f]{40}')
KIT_ITEMS = ('README.md', 'pins.json', 'run_qa.py', 'run-offline.sh', 'tools', 'bridge', 'public', 'auxiliary',
             'archived-quotes', 'replay', 'objects', 'vendor')
SOURCE_REVISIONS = ('baseline', 'pre_quote_fix', 'parent', 'product')
GATES = ('repository', 'portfolio', 'all', 'portable')
AUXILIARY_EXPECTED = {
    'provider_event_missing': (False, False),
    'provider_event_clock_only': (True, True),
    'provider_event_valid_payload': (True, True),
    'provider_event_invalid_payload': (True, False),
}
FAVORITE_DRIFT = -0.18106019022144249


def require(condition, message):
    if not condition:
        raise ValueError(message)


def beijing():
    return datetime.now(BEIJING).isoformat(timespec='seconds')


def read(path):
    return json.loads(path.read_bytes())


def write(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')


def sha256(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def load_pins():
    pins = read(KIT / 'pins.json')
    sources = [pins[f'{label}_commit'] for label in SOURCE_REVISIONS]
    require(pins['schema'] == 'wcpp-pr151-aux-identity-qa-v1' and len(set(sources)) == len(sources)
            and all(SHA1.fullmatch(sha) for sha in [*sources, pins['data_commit'], pins['data_tree']]),
            'invalid QA Git pins')
    require(pins['data_inputs'] == 251, 'unexpected fixed data input count')
    return pins


def clean_env():
    system_keys = ('PATH', 'HOME', 'LANG', 'LC_ALL', 'TZ', 'LD_LIBRARY_PATH', 'TMPDIR', 'TMP', 'TEMP')
    env = {key: os.environ[key] for key in system_keys if key in os.environ}
    env['PATH'] = os.pathsep.join([str(Path(sys.executable).parent), *os.get_exec_path(env)])
    return dict(env, PYTHONDONTWRITEBYTECODE='1', PYTHONNOUSERSITE='1', PIP_NO_INDEX='1',
                OPENBLAS_NUM_THREADS='1', OMP_NUM_THREADS='1', GIT_CONFIG_NOSYSTEM='1',
                GIT_CONFIG_GLOBAL=os.devnull, GIT_ALLOW_PROTOCOL='file', GIT_TERMINAL_PROMPT='0',
                GIT_NO_REPLACE_OBJECTS='1', GIT_NO_LAZY_FETCH='1')


def git(repo, *args, data=None, output=subprocess.PIPE):
    return subprocess.run(['git', '-C', str(repo), *args], env=clean_env(), input=data,
                          stdout=output, check=True).stdout


def source_pack(checkout, target, pins):
    head = pins['product_commit']
    actual = git(checkout, 'rev-parse', 'HEAD').decode().strip()
    require(actual == head and not git(checkout, 'status', '--porcelain', '--untracked-files=all'),
            'independent product checkout must be clean and at the pinned commit')
    require(git(checkout, 'rev-parse', '--is-shallow-repository').strip() == b'false',
            'source export requires the pinned commit ancestry')
    require(git(checkout, 'rev-parse', f'{head}^1').decode().strip() == pins['parent_commit'],
            'checkout does not have the pinned first parent')
    require(git(checkout, 'rev-parse', f"{pins['parent_commit']}^1").decode().strip() == pins['pre_quote_fix_commit'],
            'the pinned quote control must precede the direct parent')
    git(checkout, 'merge-base', '--is-ancestor', pins['baseline_commit'], pins['pre_quote_fix_commit'])
    revisions = {}
    for name in SOURCE_REVISIONS:
        commit = pins[f'{name}_commit']
        paths = git(checkout, 'ls-tree', '--full-tree', '-r', '-z', commit).split(b'\0')
        revisions[name] = {
            'commit': commit,
            'tree': git(checkout, 'rev-parse', f'{commit}^{{tree}}').decode().strip(),
            'files': sum(path.split(b' ', 2)[1] == b'blob' for path in paths if path),
        }
    with target.open('wb') as stream:
        git(checkout, 'pack-objects', '--stdout', '--revs', data=f'{head}\n'.encode('ascii'), output=stream)
    with target.open('rb') as stream:
        magic, version, count = struct.unpack('>4sII', stream.read(12))
    require(magic == b'PACK' and version == 2 and count > 0, 'invalid source pack header')
    return {'pack': {'file': target.name, 'bytes': target.stat().st_size, 'sha256': sha256(target), 'objects': count},
            'revisions': revisions}


def sha_manifest(root):
    target = root / 'SHA256SUMS'
    lines = [f'{sha256(path)}  {path.relative_to(root).as_posix()}'
             for path in sorted(root.rglob('*')) if path.is_file() and path != target and not path.name.endswith('.lock')]
    target.write_text('\n'.join(lines) + '\n', encoding='utf-8')


def vendor_files(target, cache):
    for item in read(target / 'sources.json'):
        name = item['name']
        require(Path(name).name == name and item['url'].startswith('https://'), 'invalid runtime asset metadata')
        path = target / name
        print(f'Verifying pinned runtime asset {name}', flush=True)
        if cache is not None:
            shutil.copyfile(cache / name, path)
        else:
            with urlopen(item['url'], timeout=60) as response, path.open('wb') as stream:
                shutil.copyfileobj(response, stream)
        require(path.stat().st_size == item['bytes'] and sha256(path) == item['sha256'], f'asset mismatched: {name}')


def assemble(checkout, target, cache, github_summary):
    pins = load_pins()
    require(not target.is_relative_to(KIT) and not target.is_relative_to(checkout),
            'evidence output must be outside both checkouts')
    target.mkdir(parents=True, exist_ok=False)
    archive = target / 'kit'
    archive.mkdir()
    status = {'status': 'FAIL', 'started_at_beijing': beijing(), 'product_commit': pins['product_commit']}
    try:
        for name in KIT_ITEMS:
            origin = KIT / name
            destination = archive / name
            if origin.is_dir():
                shutil.copytree(origin, destination, ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
            else:
                shutil.copyfile(origin, destination)
        manifest_path = archive / 'objects' / 'manifest.json'
        manifest = read(manifest_path)
        data = manifest['data']
        require((data['commit'], data['tree'], len(set(data['required_paths']))) ==
                (pins['data_commit'], pins['data_tree'], pins['data_inputs']), 'wrong pinned data manifest')
        source = source_pack(checkout, manifest_path.with_name('source.pack'), pins)
        manifest['source'] = source
        write(manifest_path, manifest)
        write(target / 'source-checkout.json', {
            'source_commit': pins['product_commit'], 'source_tree': source['revisions']['product']['tree'],
            'first_parent': pins['parent_commit'], 'baseline': pins['baseline_commit'],
            'pre_quote_fix_control': pins['pre_quote_fix_commit'], 'clean': True,
            'qa_commit': os.environ.get('GITHUB_SHA'), 'actions_run_id': os.environ.get('GITHUB_RUN_ID'),
            'actions_run_attempt': os.environ.get('GITHUB_RUN_ATTEMPT'), 'source_pack': source['pack'],
        })
        vendor_files(archive / 'vendor', cache)
        sha_manifest(archive)
        command = ['sh', str(archive / 'run-offline.sh'), str(target / 'results')]
        if github_summary is not None:
            command.extend(['--github-summary', str(github_summary.resolve())])
        log = target / 'bootstrap.log'
        with log.open('wb') as stream, subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                                         env=clean_env()) as proc:
            for line in proc.stdout:
                stream.write(line)
                sys.stdout.buffer.write(line)
                sys.stdout.buffer.flush()
            status['exit_code'] = proc.wait()
        require(status['exit_code'] == 0, 'offline acceptance failed; inspect results and bootstrap.log')
        status['status'] = 'PASS'
    except Exception as error:
        status['failure'] = str(error)
        raise
    finally:
        status['finished_at_beijing'] = beijing()
        write(target / 'assembly.json', status)
        sha_manifest(target)


def run_command(name, command, target):
    log = target / 'logs' / f'{name}.log'
    started = beijing()
    start = monotonic()
    print(f'{started} {name}', flush=True)
    with log.open('wb') as stream:
        result = subprocess.run(command, cwd=target, env=clean_env(), stdout=stream, stderr=subprocess.STDOUT)
    if result.returncode:
        print(log.read_text(encoding='utf-8', errors='replace')[-5000:], file=sys.stderr)
    return {'name': name, 'exit_code': result.returncode, 'command': command, 'started_at_beijing': started,
            'elapsed_seconds': round(monotonic() - start, 2), 'log': log.relative_to(target).as_posix()}


def gate_receipt(path, commit):
    report = read(path / 'verification.json')
    checks = report['checks']
    static = (path / 'gate-repository.log').read_text()
    count = re.search(r'Checked (\d+) source files; findings: 0\.', static)
    portfolio = read(path / 'gate-portfolio.log')
    require(report['commit'] == commit and set(checks) == set(GATES) and count and not portfolio['errors'] and
            all(check['exit_code'] == 0 and check['clean_after'] for check in checks.values()) and
            all(checks[key]['tests_run'] > 0 for key in ('all', 'portable')), 'repository gate receipts differ')
    return {'files': int(count[1]), 'findings': 0, 'module_groups': portfolio['module_groups'],
            'all_tests': checks['all']['tests_run'], 'portable_tests': checks['portable']['tests_run']}


def verify_auxiliary_receipts(target, summary, parent, head):
    commits = {'parent': parent, 'fix': head}
    require(summary['status'] == 'PASS' and summary['input_kind'] == 'RECONSTRUCTED_SYNTHETIC'
            and summary['commits'] == commits and set(summary['core_provider_event_cases']) == AUXILIARY_EXPECTED.keys()
            and (summary['core_provider_event_case_count'], summary['supplemental_case_count']) == (4, 8)
            and (summary['verified_core_first_prematch'], summary['verified_delivered_first_prematch']) == (8, 24),
            'auxiliary identity controls or publication receipts differ')
    comparison = read(target / 'comparison.json')
    require(comparison['matched_pairs'] == 12, 'auxiliary identity comparisons lack cases')
    for case, expectation in AUXILIARY_EXPECTED.items():
        runs = comparison['cases'][case]['runs']
        require(runs.keys() == commits.keys(), f'auxiliary identity comparison lacks a revision: {case}')
        for (label, commit), high in zip(commits.items(), expectation, strict=True):
            row = runs[label]
            freeze_path = (target / row['freeze_path']).resolve()
            require(freeze_path.is_relative_to(target / label / case) and freeze_path.is_file()
                    and row['source_commit'] == commit and row['freeze_hash_verified'] is True
                    and row['publication_status'] == 'DELIVERED' and row['evaluation_slot'] == 'FIRST_PREMATCH'
                    and read(freeze_path)['record_sha256'] == row['record_sha256'],
                    f'auxiliary identity first freeze is missing or differs: {label}/{case}')
            drift = row['drift']
            expected = (row['upset_level'] == 'high' and isinstance(drift, float)
                        and math.isclose(drift, FAVORITE_DRIFT, abs_tol=1e-12, rel_tol=0)) if high else (
                            row['upset_level'] == 'none' and drift is None)
            require(expected, f'auxiliary identity alert or drift is incorrect: {label}/{case}')


def acceptance_receipts(target, pins):
    bridge, public, auxiliary, replay = [read(target / label / 'summary.json')
                                         for label in ('bridge', 'public', 'auxiliary', 'replay')]
    head, parent, pre_quote_fix = (pins[f'{label}_commit'] for label in ('product', 'parent', 'pre_quote_fix'))
    fixed_donor_counts = {'valid_hedges': 14, 'invalid_donors_accepted': 0,
                          'invalid_blocked_at_timed_quote_proof': 12, 'invalid_blocked_at_bridge': 2}
    counts = bridge['donor_cases']['counts']
    require(bridge['status'] == 'PASS' and bridge['bridge_path_checks'] == 144
            and bridge['donor_cases']['cases_per_revision'] == 28 and bridge['donor_cases']['total_cases'] == 84
            and bridge['commits'] == {'pre_quote_fix': pre_quote_fix, 'parent': parent, 'candidate': head}
            and counts == {'pre_quote_fix': dict(fixed_donor_counts, invalid_donors_accepted=12,
                                                invalid_blocked_at_timed_quote_proof=0),
                           'parent': fixed_donor_counts, 'candidate': fixed_donor_counts},
            'bridge donor classifications disagree with the expected regression and fix')
    fixed_high = {'valid_both_originals', 'valid_cached_donor', 'bound_receipt_valid'}
    old_high = fixed_high | {'invalid_secondary_file', 'invalid_cached_donor'}
    require(public['status'] == 'PASS' and public['input_kind'] == 'RECONSTRUCTED_SYNTHETIC' and
            public['commits'] == {'pre_quote_fix': pre_quote_fix, 'parent': parent, 'fix': head} and
            (public['core_donor_cases'], public['bound_receipt_cases'], public['verified_delivered_first_prematch']) ==
            (7, 2, 27) and {label: set(cases) for label, cases in public['high_cases'].items()} ==
            {'pre_quote_fix': old_high, 'parent': fixed_high, 'fix': fixed_high},
            'public quote-donor classifications or publication receipts differ')
    verify_auxiliary_receipts(target / 'auxiliary', auxiliary, parent, head)
    retained_quotes = read(target / 'archived-quotes' / 'summary.json')
    require(retained_quotes['status'] == 'PASS' and
            retained_quotes['source_kind'] == 'LAST_ENGINEERING_ACTIONS_EXACT_SYNTHETIC_BYTES' and
            (retained_quotes['parent'], retained_quotes['head']) == (parent, head) and
            (retained_quotes['input_count'], retained_quotes['verified_predictions'], retained_quotes['native_verified_predictions'],
             retained_quotes['original_published_and_freeze_pairs_verified'], retained_quotes['new_freezes']) == (9, 18, 18, 9, 0),
            'published quote-donor input replay receipts differ')
    inputs = read(target / 'replay' / 'inputs' / 'fixed-input-verification.json')
    execution = replay['execution']
    expected_sources = {'baseline': pins['baseline_commit'], 'parent': parent, 'head': head}
    require(replay['status'] == 'PASS' and replay['sources'] == expected_sources and
            replay['data_commit'] == pins['data_commit'] and
            inputs['pinned_git_blob_and_sha256_match_count'] == pins['data_inputs'] and
            inputs['prematch_fixture_count'] == 127 and inputs['slots'] ==
            {'FIRST_PREMATCH': 123, 'SEPARATE_REVISION_OR_STAGE': 4} and
            execution['predictions_computed_in_this_run'] is True and execution['prior_outputs_used'] is False and
            execution['prediction_calls'] == {**dict.fromkeys(expected_sources, 127), 'total': 381} and
            execution['review_cli_calls'] == {**dict.fromkeys(expected_sources, 8), 'total': 24},
            'fixed data replay verification receipt differs')
    return {'gates': gate_receipt(target / 'gates', head), 'bridge': 'bridge/summary.json',
            'bridge_path_checks': bridge['bridge_path_checks'], 'bridge_donor_checks': bridge['donor_cases']['total_cases'],
            'public': 'public/summary.json', 'public_quote_first_prematch': public['verified_delivered_first_prematch'],
            'retained_quote_predictions': retained_quotes['verified_predictions'],
            'retained_quote_native_predictions': retained_quotes['native_verified_predictions'],
            'retained_quote_dispatch': retained_quotes['dispatch'],
            'auxiliary': 'auxiliary/summary.json', 'auxiliary_first_prematch': auxiliary['verified_delivered_first_prematch'],
            'replay': 'replay/summary.json', 'replay_execution': execution,
            'pinned_data_paths_verified': inputs['pinned_git_blob_and_sha256_match_count'],
            'archive_matrix_cells_equal': replay['core']['matrix_cells_exact'],
            'archive_parent_head_outputs_equal': replay['core']['parent_head_exact_counts']['entire_stable_payload'],
            'archived_review_rows_equal': replay['review']['original_views']['exact_rows']}


def summary_markdown(receipt, *, github_actions=False):
    lines = ['## PR #151 辅助赛事身份回执复验', '', f"执行状态 `{receipt['status']}`", '',
             f"产品 `{receipt['product_commit']}`，直接父版 `{receipt['parent_commit']}`。", '',
             f"开发基线 `{receipt['baseline_commit']}`，报价反控 `{receipt['pre_quote_fix_commit']}`。", '',
             f"固定数据 `{receipt['data_commit']}`。", '',
             '| 检查 | 退出码 | 用时（秒） | 原始日志 |', '| --- | ---: | ---: | --- |']
    for step in receipt['steps']:
        log = step['log']
        link = f'`results/{log}`' if github_actions else f'[{log}]({log})'
        lines.append(f"| {step['name']} | {step['exit_code']} | {step['elapsed_seconds']:.1f} | {link} |")
    if 'verified' in receipt:
        verified = receipt['verified']
        gates = verified['gates']
        execution = verified['replay_execution']
        lines.extend(['', f"四仓库检查扫描 {gates['files']} 文件、0 项发现，核查 {gates['module_groups']} 个模块组，"
                            f"全量 {gates['all_tests']} 项、Portable {gates['portable_tests']} 项测试通过。", '',
                      f"两家提供商三条读取路径完成 {verified['bridge_path_checks']} 条一般回归和"
                      f" {verified['bridge_donor_checks']} 条供体专项。报价公开入口按三版核对"
                      f" {verified['public_quote_first_prematch']} 份首冻。两份非法报价原文只在报价修复前触发。", '',
                      '上一轮研发 Actions 工件内 9 份原始发布和 9 份首冻逐字节验真。相同的九份历史输入在固定和'
                      '本机 NumPy 指令配置下分别完成 18 次只读复算，父版和修复版的完整稳定输出均精确匹配各自预登记的哈希。', '',
                      f"辅助身份公开入口核对 {verified['auxiliary_first_prematch']} 份首冻，"
                      '其中原审描述的四组场景完成 8 次。缺独立早期凭证始终为 `none`，两组合法输入始终为 `high`，'
                      '错误完整原文由父版的 `high`／−18.106 个百分点转为 `none`／`null`。', '',
                      f"固定归档核对 {verified['pinned_data_paths_verified']} 个输入，实跑"
                      f" {execution['prediction_calls']['total']} 次预测、{execution['review_cli_calls']['total']} 次公开复盘，"
                      f"逐格校验 {verified['archive_matrix_cells_equal']:,} 个概率、"
                      f"父版与新版的 {verified['archive_parent_head_outputs_equal']} 份稳定载荷及"
                      f" {verified['archived_review_rows_equal']} 行归档复盘视图。"])
        if not github_actions:
            lines.extend(['', '- [两家三路径证据](bridge/summary.json)', '- [报价公开预测及首冻](public/casebook.html)',
                          '- [上轮公开工件的报价输入复算](archived-quotes/summary.json)',
                          '- [辅助身份回执逐例证据](auxiliary/README.md)', '- [127 份归档复跑](replay/REPLAY.md)'])
    lines.extend(['', '专项正反控依照公开审核描述重建。独立审核人原始 QA 包暂未取得。'
                  '历史重放使用固定数据提交内的真实冻结记录。'])
    return '\n'.join(lines) + '\n'


def run(target, github_summary):
    pins = load_pins()
    require(not target.is_relative_to(KIT), 'result directory must be outside the offline kit')
    target.mkdir(parents=True, exist_ok=True)
    (target / 'logs').mkdir(exist_ok=False)
    receipt = {'status': 'FAIL', 'started_at_beijing': beijing(), 'product_commit': pins['product_commit'],
               'parent_commit': pins['parent_commit'], 'baseline_commit': pins['baseline_commit'],
               'pre_quote_fix_commit': pins['pre_quote_fix_commit'],
               'data_commit': pins['data_commit'], 'qa_inputs': 'RECONSTRUCTED_SYNTHETIC', 'steps': []}

    def call(name, script, *args):
        command = [sys.executable, '-B', str(KIT / script), *map(str, args)]
        result = run_command(name, command, target)
        receipt['steps'].append(result)
        write(target / 'summary.json', receipt)
        return result['exit_code']

    try:
        import numpy
        import scipy

        versions = (sys.version_info[:3], numpy.__version__, scipy.__version__)
        require(versions == ((3, 12, 14), '2.3.5', '1.17.0') and __debug__, 'unexpected QA runtime')
        receipt['runtime'] = {'python': sys.version.split()[0], 'numpy': versions[1], 'scipy': versions[2]}
        with TemporaryDirectory(prefix='pr151-replay-repos-') as directory:
            repos = Path(directory) / 'objects'
            require(call('restore-git', 'tools/restore_git.py', '--out', repos) == 0, 'pinned Git restore failed')
            proof = read(repos / 'git-verification.json')
            require(proof['data']['replay_required_paths_verified'] == pins['data_inputs'], 'wrong restored data count')
            write(target / 'git-verification.json', proof)
            source, data = repos / 'source.git', repos / 'data.git'
            head, parent, pre_quote_fix = (pins[f'{label}_commit'] for label in ('product', 'parent', 'pre_quote_fix'))
            commands = [
                ('gates', 'tools/run_gates.py', '--source', source, '--ref', head, '--out', target / 'gates'),
                ('bridge', 'bridge/run_bridge_replay.py', '--source-git', source, '--pre-quote-fix-sha', pre_quote_fix,
                 '--parent-sha', parent, '--product-sha', head, '--out', target / 'bridge'),
                ('public', 'public/run_public_donors.py', '--source-git', source, '--pre-quote-fix-sha', pre_quote_fix,
                 '--parent-sha', parent, '--fix-sha', head, '--out', target / 'public'),
                ('auxiliary', 'auxiliary/run_public_identity_receipts.py', '--source-git', source, '--parent-sha', parent,
                 '--fix-sha', head, '--out', target / 'auxiliary'),
                ('archived-quotes', 'archived-quotes/replay_retained.py', '--source-git', source, '--parent-sha', parent,
                 '--fix-sha', head, '--out', target / 'archived-quotes'),
                ('replay', 'replay/run_replay.py', '--source-git', source, '--data-git', data,
                 '--baseline-ref', pins['baseline_commit'], '--parent-ref', parent, '--head-ref', head,
                 '--out', target / 'replay'),
            ]
            codes = [call(*command) for command in commands]
            if (snapshot := target / 'replay' / 'inputs' / 'snapshot').is_dir():
                # The equivalent Git blobs and tree are already included in the packed inputs.
                shutil.rmtree(snapshot)
            require(not any(codes), 'one or more acceptance commands returned a failure')
        receipt['verified'] = acceptance_receipts(target, pins)
        receipt['status'] = 'PASS'
    except Exception as error:
        receipt['failure'] = str(error)
        raise
    finally:
        receipt['finished_at_beijing'] = beijing()
        write(target / 'summary.json', receipt)
        rendered = summary_markdown(receipt)
        (target / 'SUMMARY.md').write_text(rendered, encoding='utf-8')
        if github_summary is not None:
            with github_summary.open('a', encoding='utf-8') as stream:
                stream.write(summary_markdown(receipt, github_actions=True))
        print(rendered, flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    subcommands = parser.add_subparsers(dest='operation', required=True)
    subcommands.add_parser('pin', help='Expose the fixed product identity to GitHub Actions')
    assembly = subcommands.add_parser('assemble', help='Build and exercise a self-contained offline artifact')
    assembly.add_argument('--product-checkout', type=Path, required=True)
    assembly.add_argument('--out', type=Path, required=True)
    assembly.add_argument('--vendor-cache', type=Path, help='Verify previously obtained copies of public runtime assets')
    assembly.add_argument('--github-summary', type=Path)
    local = subcommands.add_parser('run', help='Execute the checked offline inputs with the pinned runtime')
    local.add_argument('--out', type=Path, required=True)
    local.add_argument('--github-summary', type=Path)
    args = parser.parse_args()
    if args.operation == 'pin':
        print(f"product_sha={load_pins()['product_commit']}")
    elif args.operation == 'assemble':
        assemble(args.product_checkout.resolve(), args.out.resolve(), args.vendor_cache, args.github_summary)
    else:
        run(args.out.resolve(), args.github_summary)


if __name__ == '__main__':
    main()
