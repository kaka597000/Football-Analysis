"""Rebuild PR #151 donor controls and run the public prediction and freeze flow."""
import argparse
import copy
from datetime import datetime, timedelta, timezone
import hashlib
import html
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory


EXPECTED_HIGH = {
    'valid_payload_only': (False, False),
    'valid_both_originals': (True, True),
    'invalid_secondary_file': (True, False),
    'invalid_cached_donor': (True, False),
    'bad_primary': (False, False),
    'bad_primary_good_secondary': (False, False),
    'valid_cached_donor': (True, True),
    'bound_receipt_valid': (True, True),
    'bound_receipt_wrong_sha': (False, False),
}
D1 = ['1-1', '2-2', '2-1']
HEDGE = ['1-1', '2-2', '1-2']
EXPECTED_DRIFT = -0.18106019022144249
CORE_FIELDS = (
    'status', 'primary', 'primary_probability', 'top3', 'decoupled_top3', 'consensus_top3', 'kernel_top3',
    'wdl', 'wdl_probabilities', 'full_win_total', 'matrix', 'matrix_hash', 'consensus_matrix_sha256',
    'kernel_matrix_sha256', 'market_movement', 'team_goal_analysis', 'score_distribution_audit',
    'book_provenance', 'pooled_h2h_books', 'pooled_total_books', 'formal_kpi_eligible',
)


def encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()


def sha(data):
    return hashlib.sha256(data).hexdigest()


def readable_json(value):
    return (json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + '\n').encode()


def write_json(path, value):
    path.write_bytes(readable_json(value))


def utc(stamp):
    return datetime.fromisoformat(stamp).astimezone(timezone.utc)


def market_board(fixture, captured, odds, *, total=False):
    url = 'https://api.the-odds-api.com/v4/sports/soccer_epl/odds'
    quoted = (captured - timedelta(seconds=5)).isoformat()
    query = captured.isoformat()
    event = 'evt-pr151-donor-reconstruction'
    market = {'key': 'h2h', 'last_update': quoted, 'outcomes': [
        {'name': name, 'price': odds[side]}
        for side, name in (('home', fixture['home']), ('draw', 'Draw'), ('away', fixture['away']))
    ]}
    markets = [market]
    totals_odds = {'over': 1.82, 'under': 2.06}
    if total:
        markets.append({'key': 'totals', 'last_update': quoted, 'outcomes': [
            {'name': side.title(), 'price': price, 'point': 3.75} for side, price in totals_odds.items()
        ]})
    response = [{'id': event, 'sport_key': 'soccer_epl', 'commence_time': fixture['kickoff_at'],
                 'home_team': fixture['home'], 'away_team': fixture['away'],
                 'bookmakers': [{'key': 'pinnacle', 'markets': markets}]}]
    raw = readable_json(response).decode()
    checksum = sha(raw.encode())
    row = {'match_id': fixture['match_id'], 'provider_match_id': event, 'bookmaker': 'Pinnacle',
           'market': '1x2', 'period': 'regulation_90', 'line': None, 'decimal_odds': odds,
           'quoted_at': quoted, 'query_time': query, 'source_url': url, 'source_sha256': checksum,
           'quote_time_basis': 'provider_last_update'}
    capture_metadata = {'sha256': checksum, 'url': url, 'captured_at': query, 'query_time': query,
                        'requested_at': (captured - timedelta(seconds=2)).isoformat(),
                        'request_started_at': (captured - timedelta(seconds=1)).isoformat()}
    proof = dict(capture_metadata, payload=raw)
    snapshots = [row]
    if total:
        snapshots.append(dict(row, market='totals', line=3.75, decimal_odds=totals_odds))
    return snapshots, proof, capture_metadata


def reconstruct(anchor, inputs):
    live_at = anchor - timedelta(minutes=4)
    early_at = live_at - timedelta(hours=10)
    base = {'match_id': 'espn:777001', 'competition': 'eng.1', 'stage': 'regular',
            'home': 'Arsenal', 'away': 'Brentford', 'score_basis': 'regulation_90',
            'cutoff_at': (anchor - timedelta(minutes=1)).isoformat(),
            'kickoff_at': (anchor + timedelta(hours=2)).isoformat()}
    live, live_proof, _ = market_board(base, live_at, {'home': 1.80, 'draw': 3.75, 'away': 4.80}, total=True)
    base['market_snapshots'] = live
    base['total_quote'] = dict(live[1], verified=True, market='asian_total', over_odds=1.82, under_odds=2.06)
    base['quote_source_evidence'] = {live_proof['sha256']: live_proof}

    (history,), good, receipt = market_board(base, early_at, {'home': 1.36, 'draw': 5.30, 'away': 9.50})
    history.update(origin_cutoff_at=(early_at + timedelta(seconds=2)).isoformat(),
                   origin_created_at=(early_at + timedelta(seconds=3)).isoformat(), origin_market_max_age_seconds=3600)
    raw = good['payload']
    _, invalid, _ = market_board(base, early_at, {'home': 1.37, 'draw': 5.30, 'away': 9.50})
    invalid_raw = invalid['payload']
    checksum, wrong_checksum = receipt['sha256'], sha(invalid_raw.encode())
    assert checksum == sha(raw.encode()) and checksum != wrong_checksum
    inputs.mkdir()
    (inputs / 'valid_secondary.json').write_bytes(raw.encode())
    (inputs / 'invalid_secondary.json').write_bytes(invalid_raw.encode())

    payload_only = {'payload': raw}
    bad_primary = dict(receipt, payload=invalid_raw)
    valid_secondary = dict(receipt, file='../../reconstructed-inputs/valid_secondary.json')
    bad_secondary = dict(receipt, file='../../reconstructed-inputs/invalid_secondary.json')
    variations = {
        'valid_payload_only': ({'source_evidence': payload_only}, None),
        'valid_both_originals': ({'source_evidence': payload_only, 'evidence': valid_secondary}, None),
        'invalid_secondary_file': ({'source_evidence': payload_only, 'evidence': bad_secondary}, None),
        'invalid_cached_donor': ({'source_evidence': payload_only}, bad_primary),
        'bad_primary': ({'source_evidence': bad_primary}, None),
        'bad_primary_good_secondary': ({'source_evidence': bad_primary, 'evidence': valid_secondary}, None),
        'valid_cached_donor': ({'source_evidence': payload_only}, good),
        'bound_receipt_valid': ({'source_evidence': payload_only, 'capture_receipt': receipt}, None),
        'bound_receipt_wrong_sha': ({'source_evidence': payload_only,
                                     'capture_receipt': dict(receipt, sha256=wrong_checksum)}, None),
    }
    assert variations.keys() == EXPECTED_HIGH.keys()
    raw_fixtures = {}
    for case, (fields, cache) in variations.items():
        fixture = copy.deepcopy(base)
        fixture['source_evidence'] = {'alert_history_1x2': [dict(history, **fields)]}
        if cache is not None:
            fixture['quote_source_evidence'][checksum] = cache
        raw_fixtures[case] = readable_json(fixture)
    write_json(inputs / 'provenance.json', {'kind': 'RECONSTRUCTED_SYNTHETIC', 'source_response_sha256': checksum,
                                           'invalid_response_sha256': wrong_checksum, 'anchor_utc': anchor.isoformat()})
    return raw_fixtures


def git(root, *args):
    env = dict(os.environ, GIT_ALLOW_PROTOCOL='file', GIT_CONFIG_SYSTEM=os.devnull,
               GIT_CONFIG_GLOBAL=os.devnull)
    for key in ('GIT_DIR', 'GIT_WORK_TREE', 'GIT_INDEX_FILE', 'GIT_OBJECT_DIRECTORY'):
        env.pop(key, None)
    return subprocess.run(['git', '-C', str(root), *args], env=env, check=True,
                          capture_output=True, text=True).stdout.strip()


def checkout(source, target, commit):
    git(source, 'clone', '--quiet', '--shared', '--no-checkout', '--', str(source), str(target))
    git(target, 'checkout', '--quiet', '--detach', commit)
    assert git(target, 'rev-parse', 'HEAD') == commit
    assert git(target, 'status', '--porcelain') == ''
    return target


def run_case(source, commit, case_dir, fixture_bytes, should_fire):
    case_dir.mkdir()
    fixture_path, output_path = case_dir / 'fixture.json', case_dir / 'prediction.json'
    freeze_root = case_dir / 'freezes'
    fixture_path.write_bytes(fixture_bytes)
    fixture = json.loads(fixture_bytes)
    argv = [sys.executable, '-B', str(source / 'runtime/predict_active.py'), str(fixture_path),
            '--out', str(output_path), '--freeze-root', str(freeze_root)]
    env = dict(os.environ, PYTHONPATH=str(source), PYTHONDONTWRITEBYTECODE='1',
               OPENBLAS_NUM_THREADS='1', OMP_NUM_THREADS='1', GIT_ALLOW_PROTOCOL='file')
    env.pop('PYTHONOPTIMIZE', None)
    start = datetime.now(timezone.utc)
    execution = subprocess.run(argv, cwd=case_dir, env=env, capture_output=True, text=True, timeout=60)
    stop = datetime.now(timezone.utc)
    (case_dir / 'stdout.txt').write_text(execution.stdout, encoding='utf-8')
    (case_dir / 'stderr.txt').write_text(execution.stderr, encoding='utf-8')
    write_json(case_dir / 'command.json', {'argv': argv, 'cwd': str(case_dir), 'exit_code': execution.returncode,
                                           'started_utc': start.isoformat(), 'finished_utc': stop.isoformat()})
    execution.check_returncode()

    assert fixture_path.read_bytes() == fixture_bytes, case_dir
    published = json.loads(output_path.read_bytes())
    receipt = published.pop('freeze_receipt')
    path = Path(receipt['path'])
    assert list(freeze_root.rglob('[0-9]*.json')) == [path], case_dir
    record = json.loads(path.read_bytes())
    checksum = record.pop('record_sha256')
    assert sha(encoded(record)) == checksum == receipt['sha256'], case_dir
    assert record['fixture'] == fixture and record['payload'] == published, case_dir
    assert record['previous_sha256'] is None and record['revision'] == 1 and record['stage'] == 'prematch', case_dir
    assert record['evaluation_slot'] == receipt['evaluation_slot'] == 'FIRST_PREMATCH', case_dir
    assert record['freeze_id'] == receipt['freeze_id'] and record['recorded_at'] == receipt['recorded_at'], case_dir
    journal = json.loads(output_path.with_name('prediction.json.publication.json').read_bytes())
    assert journal['output'] == published and journal['fixture'] == fixture and journal['receipt'] == receipt, case_dir
    assert journal['id'] == record['idempotency_key'] and journal['status'] == 'DELIVERED', case_dir
    request = {key: journal[key] for key in ('id', 'out', 'fixture', 'output', 'stage', 'track', 'freeze_root')}
    assert sha(encoded(request)) == journal['request_sha256'], case_dir
    generated, recorded = utc(published['generated_at']), utc(record['recorded_at'])
    assert start <= generated <= recorded <= stop, case_dir
    assert utc(fixture['cutoff_at']) <= recorded < utc(fixture['kickoff_at']), case_dir
    assert published['execution_audit']['source_identity'] == {
        'commit': commit, 'worktree_dirty': False, 'status': 'GIT_IDENTIFIED',
    }, case_dir

    assert published['status'] == 'AVAILABLE' and published['formal_kpi_eligible'] is True, case_dir
    assert published['top3'] == published['decoupled_top3'] == D1 and published['primary'] == D1[0], case_dir
    assert len(published['matrix']) == 21 and all(len(row) == 21 for row in published['matrix']), case_dir
    assert sha(encoded(published['matrix'])) == published['matrix_hash'], case_dir
    alerts = published['match_alerts']
    assert alerts['prediction_modified'] is False, case_dir
    arms = alerts['shadow_top3_arms']
    assert arms['status'] == 'AVAILABLE' and arms['baseline_d1'] == arms['diversified_top3'] == D1, case_dir
    upset = alerts['upset_alert']
    detail = upset['signals_detail']
    drift = detail['favorite_drift_change']
    evidence = detail['favorite_drift_evidence']
    if should_fire:
        assert upset['level'] == 'high' and upset['triggered_signals'] == ['FAVORITE_DRIFT_MOVEMENT'], case_dir
        assert math.isclose(drift, EXPECTED_DRIFT, abs_tol=1e-12, rel_tol=0), case_dir
        assert arms['upset_hedge_top3'] == HEDGE, case_dir
        history, = fixture['source_evidence']['alert_history_1x2']
        assert evidence['first_source_sha256'] == history['source_sha256'], case_dir
        assert evidence['last_source_sha256'] == fixture['market_snapshots'][0]['source_sha256'], case_dir
        assert utc(evidence['first_query_time']) == utc(history['query_time']), case_dir
    else:
        assert upset['level'] == 'none' and upset['triggered_signals'] == [], case_dir
        assert drift is None and evidence is None and arms['upset_hedge_top3'] == D1, case_dir

    kernel = {key: value for key, value in published['model'].items() if key not in ('input', 'generated_at')}
    core = {key: published[key] for key in CORE_FIELDS}
    return {
        'fixture_file_sha256': sha(fixture_bytes), 'published_file_sha256': sha(output_path.read_bytes()),
        'core_sha256': sha(encoded(core)), 'kernel_sha256': sha(encoded(kernel)), 'matrix_hash': published['matrix_hash'],
        'high_scoring_alert_sha256': sha(encoded(alerts['high_scoring_alert'])),
        'freeze_id': record['freeze_id'], 'freeze_path': str(path.relative_to(case_dir)),
        'record_sha256': checksum, 'publication_request_sha256': journal['request_sha256'],
        'publication_status': journal['status'], 'evaluation_slot': record['evaluation_slot'],
        'generated_at_utc': generated.isoformat(), 'recorded_at_utc': recorded.isoformat(),
        'upset_level': upset['level'], 'drift': drift, 'favorite_drift_evidence': evidence,
        'd1': published['top3'], 'hedge': arms['upset_hedge_top3'],
    }


def execute_stage(source, commit, output, raw, *, stage):
    output.mkdir()
    version_index = 0 if stage == 'pre_quote_fix' else 1
    rows = {case: run_case(source, commit, output / case, fixture, EXPECTED_HIGH[case][version_index])
            for case, fixture in raw.items()}
    protected = ('core_sha256', 'kernel_sha256', 'matrix_hash', 'high_scoring_alert_sha256', 'd1')
    baseline = rows['valid_payload_only']
    for case, row in rows.items():
        for field in protected:
            assert row[field] == baseline[field], (stage, case, field)
    assert len({row['record_sha256'] for row in rows.values()}) == len(raw)
    evidence = {'source_commit': commit, 'protected_fields': protected, 'cases': rows,
                'verified_first_prematch': len(rows)}
    write_json(output / 'summary.json', evidence)
    return evidence


def compare(stages):
    invariant = (*stages['pre_quote_fix']['protected_fields'], 'fixture_file_sha256', 'freeze_id')
    rows = {}
    for case in EXPECTED_HIGH:
        observed = {label: report['cases'][case] for label, report in stages.items()}
        old = observed['pre_quote_fix']
        for field in invariant:
            assert all(row[field] == old[field] for row in observed.values()), (case, field)
        rows[case] = {label: {'upset': row['upset_level'], 'drift': row['drift'], 'hedge_third': row['hedge'][2],
                              'record_sha256': row['record_sha256']} for label, row in observed.items()}
        parent, fix = observed['parent'], observed['fix']
        for field in ('upset_level', 'drift', 'hedge'):
            assert parent[field] == fix[field], (case, field)
    return {'commits': {label: stage['source_commit'] for label, stage in stages.items()},
            'invariants_equal': invariant, 'matched_cases': len(rows), 'cases': rows}


def write_browser_exports(output, stages):
    folder = output / 'browser-exports'
    folder.mkdir(exist_ok=True)
    cases = {'invalid_secondary_file': 'invalid_secondary.json',
             'invalid_cached_donor': 'invalid_cached_response.json'}
    table = ['| 浏览导出 | 报价修复前输入 | 直接父版输入 | 新版输入 |', '| --- | --- | --- | --- |']
    for case, filename in cases.items():
        input_path = output / 'parent' / case / 'fixture.json'
        raw = input_path.read_bytes()
        fixture = json.loads(raw)
        history, = fixture['source_evidence']['alert_history_1x2']
        claimed = history['source_sha256']
        if case == 'invalid_secondary_file':
            pointer = '/source_evidence/alert_history_1x2/0/evidence'
            actual_file = (input_path.parent / history['evidence']['file']).resolve()
            donor_file = '../' + actual_file.relative_to(output).as_posix()
            donor_sha = sha(actual_file.read_bytes())
        else:
            pointer = f'/quote_source_evidence/{claimed}'
            donor_file = None
            donor_sha = sha(fixture['quote_source_evidence'][claimed]['payload'].encode())
        assert donor_sha != claimed, case
        runs = {}
        for stage, evidence in stages.items():
            row = evidence['cases'][case]
            prefix = f'../{stage}/{case}/'
            assert row['fixture_file_sha256'] == sha(raw), (stage, case)
            runs[stage] = {
                'source_commit': evidence['source_commit'], 'actual_fixture_file': prefix + 'fixture.json',
                'actual_public_output': prefix + 'prediction.json',
                'actual_publication_journal': prefix + 'prediction.json.publication.json',
                'actual_freeze_record': prefix + row['freeze_path'],
                'publication_status': row['publication_status'], 'evaluation_slot': row['evaluation_slot'],
                'record_sha256': row['record_sha256'], 'upset_level': row['upset_level'],
                'drift': row['drift'], 'hedge': row['hedge'],
            }
        write_json(folder / filename, {
            'artifact_kind': 'BROWSER_EXPORT', 'input_kind': 'RECONSTRUCTED_SYNTHETIC', 'case': case,
            'actual_cli_fixture_sha256': sha(raw), 'fixture': fixture,
            'clock_donor': {'fixture_json_pointer': pointer, 'claimed_source_sha256': claimed,
                            'actual_donor_sha256': donor_sha, 'actual_donor_file': donor_file},
            'runs': runs,
        })
        links = [f'[输入]({run["actual_fixture_file"]})' for run in runs.values()]
        table.append(f'| [{filename}]({filename}) | {" | ".join(links)} |')
    lines = [
        '# PR #151 两个报价回归反控', '',
        '以下 JSON 为合成重建用例的浏览导出。每份包含公开 CLI 实际读取的完整输入、输入字节哈希、'
        '供体字段指针、声明与实测哈希、各阶段发布和冻结原件的链接。原始审查附件尚未取得。', '',
        *table, '',
        '次级文件用例的实际重建供体是 CLI 读取的文件。缓存用例的实际供体在输入 `fixture.json` 的'
        '`quote_source_evidence` 内，导出中的 `fixture_json_pointer` 指向该记录。'
        '[实际次级供体文件](../reconstructed-inputs/invalid_secondary.json)', '',
        '每个阶段目录保留预测输出及发布流水。`runs` 指向实际冻结原件和可核验的记录哈希。'
        '[浏览索引](../casebook.html) · [复验摘要](../summary.json)', '',
    ]
    (folder / 'README.md').write_text('\n'.join(lines), encoding='utf-8')


def write_casebook(output, stages):
    sections = []
    headings = {'pre_quote_fix': '报价修复前', 'parent': '直接父版', 'fix': '辅助身份修复版'}
    for stage, evidence in stages.items():
        rows = []
        for case, row in evidence['cases'].items():
            prefix = f'{stage}/{case}/'
            files = (('输入', 'fixture.json'), ('公开输出', 'prediction.json'),
                     ('发布回执', 'prediction.json.publication.json'), ('冻结原件', row['freeze_path']))
            links = ' · '.join(f'<a href="{html.escape(prefix + name)}">{label}</a>' for label, name in files)
            drift = '—' if row['drift'] is None else f"{100 * row['drift']:.3f} 个百分点"
            rows.append(f'<tr><td><code>{html.escape(case)}</code></td><td>{row["upset_level"]}</td>'
                        f'<td>{drift}</td><td>{" / ".join(row["hedge"])}</td><td>{links}</td></tr>')
        sections.append(f'<h2>{headings[stage]} · <code>{evidence["source_commit"]}</code></h2><table>'
                        '<thead><tr><th>用例</th><th>冷门等级</th><th>漂移</th><th>对冲三比分</th><th>实际文件</th>'
                        f'</tr></thead><tbody>{"".join(rows)}</tbody></table>')
    parts = [
        '<!doctype html><html lang="zh-CN"><meta charset="UTF-8">',
        '<meta name="viewport" content="width=device-width, initial-scale=1">',
        '<title>PR #151 报价时钟供体复验</title>',
        '<style>body{font:16px system-ui,sans-serif;margin:2rem;line-height:1.5}'
        'table{border-collapse:collapse;margin-bottom:2rem}td,th{padding:.45rem .7rem;border:1px solid #aaa;'
        'text-align:left}a{color:#175ab2}</style><h1>PR #151 报价时钟供体复验</h1>',
        '<p>本页列出合成重建输入与公开入口实跑回执。所有行均已校验 DELIVERED、FIRST_PREMATCH 和冻结记录哈希。</p>',
        '<p><a href="reconstructed-inputs/valid_secondary.json">合法次级原文</a> · '
        '<a href="reconstructed-inputs/invalid_secondary.json">非法次级原文</a> · '
        '<a href="reconstructed-inputs/provenance.json">输入来源与 SHA-256</a> · '
        '<a href="summary.json">摘要</a> · <a href="SHA256SUMS">文件哈希</a></p>',
        '<p><a href="browser-exports/invalid_secondary.json">无效次级文件用例</a> · '
        '<a href="browser-exports/invalid_cached_response.json">无效缓存用例</a></p>',
        *sections, '</html>',
    ]
    (output / 'casebook.html').write_text('\n'.join(parts) + '\n', encoding='utf-8')


def hash_manifest(output):
    paths = sorted(path for path in output.rglob('*') if path.is_file()
                   and not path.name.endswith('.lock') and path.name != 'SHA256SUMS')
    with (output / 'SHA256SUMS').open('w', encoding='utf-8') as manifest:
        for path in paths:
            manifest.write(f'{sha(path.read_bytes())}  {path.relative_to(output).as_posix()}\n')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source-git', type=Path, required=True, help='A local Git repository containing the commits')
    parser.add_argument('--pre-quote-fix-sha', required=True)
    parser.add_argument('--parent-sha', required=True)
    parser.add_argument('--fix-sha', required=True)
    parser.add_argument('--out', type=Path, required=True, help='A new evidence directory outside the input repository')
    args = parser.parse_args()
    if not __debug__:
        parser.error('Run with Python assertions enabled')
    source, output = args.source_git.resolve(), args.out.resolve()
    if not source.is_dir() or output.exists() or output.is_relative_to(source):
        parser.error('Use an existing local Git source and an unused output path outside it')
    revisions = {'pre_quote_fix': args.pre_quote_fix_sha, 'parent': args.parent_sha, 'fix': args.fix_sha}
    if len(set(revisions.values())) != 3 or any(re.fullmatch(r'[0-9a-f]{40}', rev) is None for rev in revisions.values()):
        parser.error('Pass three distinct, full hexadecimal commit SHAs')
    commits = {stage: git(source, 'rev-parse', '--verify', f'{revision}^{{commit}}')
               for stage, revision in revisions.items()}
    output.mkdir(parents=True)
    anchor = datetime.now(timezone.utc)
    raw = reconstruct(anchor, output / 'reconstructed-inputs')
    with TemporaryDirectory(prefix='pr151-public-donor-') as temporary:
        stages = {}
        for stage, commit in commits.items():
            worktree = checkout(source, Path(temporary) / stage, commit)
            stages[stage] = execute_stage(worktree, commit, output / stage, raw, stage=stage)
            assert git(worktree, 'status', '--porcelain') == ''
    write_json(output / 'comparison.json', compare(stages))
    summary = {'status': 'PASS', 'input_kind': 'RECONSTRUCTED_SYNTHETIC', 'commits': commits,
               'core_donor_cases': 7, 'bound_receipt_cases': 2,
               'verified_delivered_first_prematch': sum(part['verified_first_prematch'] for part in stages.values()),
               'high_cases': {stage: [case for case, row in part['cases'].items() if row['upset_level'] == 'high']
                              for stage, part in stages.items()}}
    write_json(output / 'summary.json', summary)
    write_browser_exports(output, stages)
    write_casebook(output, stages)
    hash_manifest(output)
    print(json.dumps(summary, ensure_ascii=False))


if __name__ == '__main__':
    main()
