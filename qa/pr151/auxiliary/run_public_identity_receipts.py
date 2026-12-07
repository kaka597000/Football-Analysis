#!/usr/bin/env python3
"""Rebuild the PR #151 auxiliary identity receipt cases and verify real CLI publication."""

import argparse
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from importlib.util import module_from_spec, spec_from_file_location
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory


BEIJING = timezone(timedelta(hours=8))
CASE_VARIANTS = ('missing', 'clock_only', 'valid_payload', 'invalid_payload', 'valid_file', 'invalid_file')
CORE_CASES = tuple(f'provider_event_{name}' for name in CASE_VARIANTS[:4])
D1 = ['1-1', '2-1', '2-2']
INPUT_KIND = 'RECONSTRUCTED_SYNTHETIC'
REVIEW_TEXT_SHA256 = '7abe18654988f6d591e046b50a7b530da00806c0936832408925902dedff4d71'
CHECKSUM_ERROR = 'raw quote source checksum mismatch'
PROTECTED_FIELDS = (
    'core_sha256', 'kernel_sha256', 'matrix_hash', 'high_scoring_alert_sha256', 'd1', 'shadow_picks',
)


def require(condition, message):
    if not condition:
        raise ValueError(message)


def load_donor_driver(path):
    location = Path(__file__).resolve().parent
    if path is None:
        packaged = location.parent / 'public' / 'run_public_donors.py'
        path = packaged if packaged.is_file() else location / 'run_public_donors.py'
    require(path.is_file(), 'pass --donor-driver or include public/run_public_donors.py in the evidence kit')
    spec = spec_from_file_location('public_donor_evidence', path)
    donor = module_from_spec(spec)
    spec.loader.exec_module(donor)
    return donor


def reconstruct(source, parent_commit, output, donor):
    sys.path.insert(0, str(source))
    try:
        from runtime.automation.market_bridge import attach_market_bundle
        from runtime.automation.test_market_bridge import MarketBridgeTests
        from runtime.quote_contract import _retained_quote_response
    finally:
        sys.path.pop(0)

    inputs = output / 'reconstructed-inputs'
    inputs.mkdir()
    anchor = datetime.now(timezone.utc).replace(microsecond=0)
    late_quote_at = anchor - timedelta(minutes=5)
    early_quote_at = late_quote_at - timedelta(hours=9, minutes=55)
    fixture = {
        'match_id': 'espn:1', 'cohort': 'uefa.nations:A:league-phase', 'competition': 'uefa.nations',
        'stage': 'league-phase', 'home': 'espn:10', 'away': 'espn:20', 'score_basis': 'regulation_90',
        'kickoff_at': (anchor + timedelta(hours=2)).isoformat(),
        'cutoff_at': (anchor - timedelta(minutes=1)).isoformat(),
    }
    earlier, later = inputs / 'earlier', inputs / 'later'
    build = MarketBridgeTests().certified_infer_channel
    build(earlier, fixture, early_quote_at, {'home': 1.36, 'draw': 5.30, 'away': 9.50}, total_line=3.0)
    build(later, fixture, late_quote_at, {'home': 1.80, 'draw': 3.75, 'away': 4.80}, total_line=3.5)
    attached, _ = attach_market_bundle(fixture, inputs, now=anchor)
    history, = attached['source_evidence']['alert_history_1x2']
    malformed = inputs / 'invalid_auxiliary_response.json'
    malformed.write_bytes(b'{"data":[]}')

    provenance = {
        'input_kind': INPUT_KIND,
        'reconstruction_basis': 'REVIEW_DESCRIPTION_AND_PINNED_NATIVE_INFERSPORTS_FIXTURE',
        'reviewer_original_files_available': False,
        'reference_review': {
            'pasted_review_sha256': REVIEW_TEXT_SHA256, 'reviewed_source_commit': parent_commit,
            'claimed_early_capture_beijing': '2026-12-07T12:00:05+08:00',
            'cached_late_capture_beijing': '2026-12-07T21:55:05+08:00',
        },
        'fixture_producer': {
            'path': 'runtime/automation/test_market_bridge.py',
            'name': 'MarketBridgeTests.certified_infer_channel', 'source_commit': parent_commit,
            'source_file_sha256': donor.sha((source / 'runtime/automation/test_market_bridge.py').read_bytes()),
            'bridge': 'runtime/automation/market_bridge.py:attach_market_bundle',
        },
        'clock_reconstruction': {
            'anchor_beijing': anchor.astimezone(BEIJING).isoformat(),
            'prematch_cutoff': fixture['cutoff_at'], 'prematch_kickoff': fixture['kickoff_at'],
            'early_to_late_capture_seconds': 35700, 'clocks_rebased_at_run': True,
        },
        'reconstructed_market': {
            'earlier_1x2': history['decimal_odds'], 'current_total_line': attached['total_quote']['line'],
            'current_1x2': next(row['decimal_odds'] for row in attached['market_snapshots'] if row['market'] == '1x2'),
        },
        'cases': {},
    }
    fixture_bytes = {}
    for name, filename in (('provider_event', 'events.json'), ('identity', 'identity.json')):
        receipt_key, evidence_key = f'{name}_receipt', f'{name}_evidence'
        early_receipt = history[receipt_key]
        checksum = early_receipt['sha256']
        cache = attached['quote_source_evidence'][checksum]
        good_file = earlier / filename
        good_raw = good_file.read_bytes()
        early_capture = donor.utc(early_receipt['captured_at'])
        late_capture = donor.utc(cache['captured_at'])
        require(not {'file', 'payload'} & early_receipt.keys(), f'{name}: source receipt must carry clocks only')
        require(good_raw == cache['payload'].encode() == (later / filename).read_bytes(), f'{name}: retained bytes differ')
        require(donor.sha(good_raw) == checksum == cache['sha256'], f'{name}: retained hash differs')
        require(cache['url'] == early_receipt['url'], f'{name}: retained URL differs')
        require(early_capture <= donor.utc(history['origin_cutoff_at']) < late_capture,
                f'{name}: cache must appear after the earlier cutoff')
        require((late_capture - early_capture).total_seconds() == 35700, f'{name}: reference clock gap differs')
        for variant in CASE_VARIANTS:
            case = f'{name}_{variant}'
            scenario = deepcopy(attached)
            row, = scenario['source_evidence']['alert_history_1x2']
            del row[evidence_key]
            receipt = row.pop(receipt_key)
            raw_path = malformed if variant.startswith('invalid_') else good_file
            own_sha, error = None, None
            if variant.endswith(('payload', 'file')):
                own_sha = donor.sha(raw_path.read_bytes())
                standalone = dict(receipt)
                if variant.endswith('payload'):
                    receipt['payload'] = standalone['payload'] = raw_path.read_text(encoding='utf-8')
                else:
                    receipt['file'] = '../../' + raw_path.relative_to(output).as_posix()
                    standalone['file'] = str(raw_path)
                try:
                    _retained_quote_response(standalone, checksum)
                except ValueError as exc:
                    error = f'{type(exc).__name__}: {exc}'
                expected_error = f'ValueError: {CHECKSUM_ERROR}' if variant.startswith('invalid_') else None
                require(error == expected_error, f'{case}: unexpected standalone receipt verification {error!r}')
            if variant != 'missing':
                row[receipt_key] = receipt
            fixture_bytes[case] = donor.readable_json(scenario)
            provenance['cases'][case] = {
                'scope': 'review_core' if case in CORE_CASES else 'supplemental',
                'removed_field': f'/source_evidence/alert_history_1x2/0/{evidence_key}',
                'receipt_field': f'/source_evidence/alert_history_1x2/0/{receipt_key}',
                'receipt_variant': variant, 'fixture_file_sha256': donor.sha(fixture_bytes[case]),
                'reference_earlier_capture_beijing': early_capture.astimezone(BEIJING).isoformat(),
                'actual_cached_capture_beijing': late_capture.astimezone(BEIJING).isoformat(),
                'cached_response_sha256': checksum, 'receipt_declared_sha256': checksum if variant != 'missing' else None,
                'receipt_response_sha256': own_sha, 'standalone_receipt_error': error,
                'receipt_response_file': raw_path.relative_to(output).as_posix() if own_sha else None,
            }
    donor.write_json(inputs / 'provenance.json', provenance)
    return fixture_bytes, provenance


def run_case(source, commit, case_dir, fixture_bytes, stage, donor):
    case_dir.mkdir()
    fixture_path, output_path = case_dir / 'fixture.json', case_dir / 'prediction.json'
    freeze_root = case_dir / 'freezes'
    journal_path = case_dir / 'prediction.json.publication.json'
    fixture_path.write_bytes(fixture_bytes)
    fixture = json.loads(fixture_bytes)
    command = [sys.executable, '-B', str(source / 'runtime/predict_active.py'), str(fixture_path),
               '--out', str(output_path), '--freeze-root', str(freeze_root), '--stage', 'prematch']
    env = {key: os.environ[key] for key in ('PATH', 'LANG', 'LC_ALL', 'LD_LIBRARY_PATH', 'TMPDIR', 'TMP', 'TEMP')
           if key in os.environ}
    env.update(PYTHONPATH=str(source), PYTHONDONTWRITEBYTECODE='1', PYTHONNOUSERSITE='1',
               OPENBLAS_NUM_THREADS='1', OMP_NUM_THREADS='1', GIT_ALLOW_PROTOCOL='file',
               GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull, GIT_NO_LAZY_FETCH='1')
    start = datetime.now(timezone.utc)
    run = subprocess.run(command, cwd=case_dir, env=env, capture_output=True, text=True, timeout=60)
    stop = datetime.now(timezone.utc)
    (case_dir / 'stdout.txt').write_text(run.stdout, encoding='utf-8')
    (case_dir / 'stderr.txt').write_text(run.stderr, encoding='utf-8')
    donor.write_json(case_dir / 'command.json', {
        'argv': command, 'cwd': str(case_dir), 'exit_code': run.returncode,
        'started_beijing': start.astimezone(BEIJING).isoformat(), 'finished_beijing': stop.astimezone(BEIJING).isoformat(),
    })
    run.check_returncode()

    case = case_dir.name
    hash_json = lambda value: donor.sha(donor.encoded(value))
    published_bytes = output_path.read_bytes()
    published = json.loads(published_bytes)
    receipt = published.pop('freeze_receipt')
    freeze_path = Path(receipt['path'])
    require(list(freeze_root.rglob('[0-9]*.json')) == [freeze_path], f'{stage}/{case}: expected exactly one freeze')
    record_bytes = freeze_path.read_bytes()
    record = json.loads(record_bytes)
    checksum = record.pop('record_sha256')
    require(hash_json(record) == checksum == receipt['sha256'], f'{stage}/{case}: freeze SHA-256 differs')
    require(fixture_path.read_bytes() == fixture_bytes and record['fixture'] == fixture and record['payload'] == published,
            f'{stage}/{case}: fixture or frozen prediction differs from actual CLI files')
    require(record['previous_sha256'] is None and record['revision'] == 1 and record['stage'] == 'prematch'
            and record['track'] == 'sharp-consensus-kernel' and record['match_id'] == fixture['match_id'],
            f'{stage}/{case}: first-freeze chain or scope differs')
    require(record['evaluation_slot'] == receipt['evaluation_slot'] == 'FIRST_PREMATCH'
            and record['freeze_id'] == receipt['freeze_id'] and record['recorded_at'] == receipt['recorded_at'],
            f'{stage}/{case}: freeze receipt differs')
    journal = json.loads(journal_path.read_bytes())
    request = {key: journal[key] for key in ('id', 'out', 'fixture', 'output', 'stage', 'track', 'freeze_root')}
    require(journal['status'] == 'DELIVERED' and journal['receipt'] == receipt and journal['output'] == published
            and journal['fixture'] == fixture and journal['id'] == record['idempotency_key']
            and journal['stage'] == record['stage'] and journal['track'] == record['track']
            and Path(journal['out']) == output_path and Path(journal['freeze_root']) == freeze_root
            and hash_json(request) == journal['request_sha256'], f'{stage}/{case}: publication journal differs')
    generated, recorded = donor.utc(published['generated_at']), donor.utc(record['recorded_at'])
    require(start <= generated <= recorded <= stop and donor.utc(fixture['cutoff_at']) <= recorded < donor.utc(fixture['kickoff_at']),
            f'{stage}/{case}: observed publication time is outside the expected prematch window')
    audit = published['execution_audit']
    require(audit['source_identity'] == {'commit': commit, 'worktree_dirty': False, 'status': 'GIT_IDENTIFIED'}
            and audit['fixture_sha256'] == hash_json(fixture)
            and audit['entrypoint_sha256'] == donor.sha((source / 'runtime/predict_active.py').read_bytes())
            and audit['engine_sha256'] == donor.sha((source / 'runtime/sharp_consensus_kernel.py').read_bytes()),
            f'{stage}/{case}: CLI did not report the expected Git source, engine and fixture')
    require(published['status'] == 'AVAILABLE' and published['formal_kpi_eligible'] is True
            and published['model_version'] == 'WCPP-SHARP-KERNEL-1', f'{stage}/{case}: Sharp was unavailable')
    matrix = published['matrix']
    require(len(matrix) == 21 and all(len(row) == 21 for row in matrix) and hash_json(matrix) == published['matrix_hash'],
            f'{stage}/{case}: 21×21 matrix or matrix hash differs')
    alerts = published['match_alerts']
    arms = alerts['shadow_top3_arms']
    picks = {key: arms[key] for key in ('baseline_d1', 'upset_hedge_top3', 'diversified_top3')}
    require(published['top3'] == published['decoupled_top3'] == D1 and published['primary'] == D1[0]
            and alerts['prediction_modified'] is False and arms['status'] == 'AVAILABLE'
            and all(scores == D1 for scores in picks.values()), f'{stage}/{case}: official or experiment scores differ')

    upset = alerts['upset_alert']
    detail = upset['signals_detail']
    drift, evidence = detail['favorite_drift_change'], detail['favorite_drift_evidence']
    should_fire = not case.endswith('_missing') and (stage == 'parent' or '_invalid_' not in case)
    if should_fire:
        history, = fixture['source_evidence']['alert_history_1x2']
        live = next(row for row in fixture['market_snapshots'] if row['market'] == '1x2')
        require(upset['level'] == 'high' and upset['triggered_signals'] == ['FAVORITE_DRIFT_MOVEMENT']
                and drift is not None and math.isclose(drift, donor.EXPECTED_DRIFT, abs_tol=1e-12, rel_tol=0)
                and evidence is not None and evidence['provider_host'] == 'api.infersports.dev'
                and evidence['first_source_sha256'] == history['source_sha256']
                and evidence['last_source_sha256'] == live['source_sha256']
                and donor.utc(evidence['first_query_time']) == donor.utc(history['query_time'])
                and donor.utc(evidence['last_query_time']) == donor.utc(live['query_time']),
                f'{stage}/{case}: expected the verified high alert and reference drift, observed {upset["level"]}/{drift}')
    else:
        require(upset['level'] == 'none' and not upset['triggered_signals'] and drift is None and evidence is None,
                f'{stage}/{case}: expected none/null, observed {upset["level"]}/{drift}')
    high_scoring = alerts['high_scoring_alert']
    return {
        'fixture_file_sha256': donor.sha(fixture_bytes), 'published_file_sha256': donor.sha(published_bytes),
        'core_sha256': hash_json({key: published[key] for key in donor.CORE_FIELDS}),
        'kernel_sha256': hash_json({key: value for key, value in published['model'].items()
                                    if key not in ('input', 'generated_at')}),
        'matrix_hash': published['matrix_hash'], 'matrix_cells': sum(map(len, matrix)),
        'high_scoring_alert_sha256': hash_json(high_scoring), 'high_scoring_alert_level': high_scoring['level'],
        'd1': published['top3'], 'wdl': published['wdl'], 'full_win_total': published['full_win_total'],
        'shadow_picks': picks, 'upset_level': upset['level'], 'drift': drift, 'favorite_drift_evidence': evidence,
        'freeze_id': record['freeze_id'], 'freeze_path': freeze_path.relative_to(case_dir).as_posix(),
        'record_sha256': checksum, 'freeze_file_sha256': donor.sha(record_bytes), 'freeze_hash_verified': True,
        'publication_request_sha256': journal['request_sha256'], 'publication_status': journal['status'],
        'evaluation_slot': record['evaluation_slot'], 'recorded_beijing': recorded.astimezone(BEIJING).isoformat(),
    }


def execute_stage(source, commit, output, raw, donor):
    output.mkdir()
    stage = output.name
    rows = {case: run_case(source, commit, output / case, fixture, stage, donor) for case, fixture in raw.items()}
    baseline = rows[CORE_CASES[0]]
    for case, row in rows.items():
        for key in PROTECTED_FIELDS:
            require(row[key] == baseline[key], f'{stage}/{case}: protected {key} differs from the missing control')
    require(len({row['record_sha256'] for row in rows.values()}) == len(raw), f'{stage}: freeze hashes must be unique')
    result = {'source_commit': commit, 'verified_first_prematch': len(rows), 'cases': rows}
    donor.write_json(output / 'summary.json', result)
    return result


def compare(stages, provenance):
    source_rows = {stage: entry['cases'] for stage, entry in stages.items()}
    fields = (*PROTECTED_FIELDS, 'fixture_file_sha256', 'freeze_id')
    rows = {}
    for case, origin in provenance['cases'].items():
        rows[case] = {'input': origin, 'runs': {}}
        old = source_rows['parent'][case]
        if 'fix' in source_rows:
            for key in fields:
                require(old[key] == source_rows['fix'][case][key], f'{case}: protected {key} differs across commits')
        for stage, runs in source_rows.items():
            row = runs[case]
            prefix = f'{stage}/{case}/'
            require(row['fixture_file_sha256'] == origin['fixture_file_sha256'], f'{stage}/{case}: supplied bytes differ')
            rows[case]['runs'][stage] = {
                'source_commit': stages[stage]['source_commit'], 'fixture_path': prefix + 'fixture.json',
                'prediction_path': prefix + 'prediction.json', 'publication_path': prefix + 'prediction.json.publication.json',
                **{key: row[key] for key in ('upset_level', 'drift', 'd1', 'shadow_picks', 'record_sha256',
                                            'publication_status', 'evaluation_slot', 'freeze_hash_verified')},
                'freeze_path': prefix + row['freeze_path'],
            }
    return {'matched_pairs': len(rows) if 'fix' in stages else 0, 'core_provider_event_cases': CORE_CASES,
            'invariants_equal': fields, 'cases': rows}


def write_readme(output, summary, comparison, provenance):
    lines = [
        '# PR #151 辅助身份回执公开 CLI 复验', '',
        f"父版 `{summary['commits']['parent']}`。",
    ]
    if 'fix' in summary['commits']:
        lines.append(f"修复版 `{summary['commits']['fix']}`。")
    lines.extend([
        '', '输入依据审核正文与父版原生 InferSports 测试归档重建，原始审核 JSON 当前未取得。'
        '审核正文描述的早晚北京时间为 `12:00:05` 和 `21:55:05`。每次复跑按执行日期平移时钟，'
        '保留 9 小时 55 分钟差，父版和修复版读取同一组输入字节。两种主控采用同一套 1X2 价格，'
        '本次重建选择当前总球 3.5，使三种实验比分列表均为 `1-1 / 2-1 / 2-2`。'
        ' [输入来源、归档与实际哈希](reconstructed-inputs/provenance.json)', '',
        f"已逐份核验 {summary['verified_core_first_prematch']} 份审核主控和 "
        f"{summary['verified_delivered_first_prematch'] - summary['verified_core_first_prematch']} 份补充对照的 "
        '`DELIVERED`、`FIRST_PREMATCH`、冻结记录 SHA-256 与发布请求 SHA-256。'
        '本组 441 格 Sharp 矩阵、D1、胜平负、大小球、大比分预警与实验第三席均逐项对照一致。'
        '每例写入单独的 QA 冻结目录。 [机器可读结果](summary.json) · [对照与原件](comparison.json) · [SHA-256 清单](SHA256SUMS)', '',
    ])
    columns = ['用例', '父版实际结果'] + (['修复版实际结果'] if 'fix' in summary['commits'] else [])
    for scope, title in (('review_core', '审核主控'), ('supplemental', '补充对照')):
        lines.extend([f'## {title}', '', '| ' + ' | '.join(columns) + ' |', '| ' + ' | '.join(['---'] * len(columns)) + ' |'])
        for case, entry in comparison['cases'].items():
            if entry['input']['scope'] != scope:
                continue
            cells = [f'`{case}`']
            for row in entry['runs'].values():
                drift = 'null' if row['drift'] is None else f"{100 * row['drift']:.3f} 个百分点"
                links = '、'.join(f'[{label}]({row[key]})' for label, key in (
                    ('输入', 'fixture_path'), ('预测', 'prediction_path'), ('发布', 'publication_path'), ('首冻', 'freeze_path'),
                ))
                cells.append(f"`{row['upset_level']}` / {drift} · {links}")
            lines.append('| ' + ' | '.join(cells) + ' |')
        lines.append('')
    error = provenance['cases']['provider_event_invalid_payload']['standalone_receipt_error']
    lines.extend([f'错误原文单独验核返回 `{error}`。 [错误原文字节](reconstructed-inputs/invalid_auxiliary_response.json)', ''])
    (output / 'README.md').write_text('\n'.join(lines), encoding='utf-8')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source-git', type=Path, required=True, help='Local Git repository with both pinned commits')
    parser.add_argument('--parent-sha', required=True)
    parser.add_argument('--fix-sha', help='Omit to reproduce only the parent behavior')
    parser.add_argument('--out', type=Path, required=True, help='New directory outside the source repository')
    parser.add_argument('--donor-driver', type=Path, help='Override the packaged public/run_public_donors.py path')
    args = parser.parse_args()
    source, output = args.source_git.resolve(), args.out.resolve()
    if not __debug__ or not source.is_dir() or output.exists() or output.is_relative_to(source):
        parser.error('Use assertions, an existing local Git repository and an unused output directory outside it')
    commits = {'parent': args.parent_sha}
    if args.fix_sha is not None:
        commits['fix'] = args.fix_sha
    if any(re.fullmatch(r'[0-9a-f]{40}', sha) is None for sha in commits.values()) or args.parent_sha == args.fix_sha:
        parser.error('Pass distinct full lowercase commit SHAs')
    sys.dont_write_bytecode = True
    donor = load_donor_driver(args.donor_driver)
    for sha in commits.values():
        require(donor.git(source, 'rev-parse', '--verify', f'{sha}^{{commit}}') == sha, f'Git commit unavailable: {sha}')
    output.mkdir(parents=True)
    stages = {}
    with TemporaryDirectory(prefix='qa-checkouts-', dir=output) as temporary:
        parent = donor.checkout(source, Path(temporary) / 'parent', commits['parent'])
        raw, provenance = reconstruct(parent, commits['parent'], output, donor)
        for stage, commit in commits.items():
            checkout = parent if stage == 'parent' else donor.checkout(source, Path(temporary) / stage, commit)
            stages[stage] = execute_stage(checkout, commit, output / stage, raw, donor)
            require(donor.git(checkout, 'status', '--porcelain') == '', f'{stage}: source checkout became dirty')
    comparison = compare(stages, provenance)
    summary = {
        'status': 'PASS' if 'fix' in stages else 'PARENT_BEHAVIOR_REPRODUCED', 'input_kind': INPUT_KIND,
        'commits': commits, 'core_provider_event_case_count': len(CORE_CASES), 'supplemental_case_count': len(raw) - len(CORE_CASES),
        'core_provider_event_cases': CORE_CASES,
        'verified_delivered_first_prematch': sum(stage['verified_first_prematch'] for stage in stages.values()),
        'verified_core_first_prematch': len(CORE_CASES) * len(stages),
        'invariants_equal': PROTECTED_FIELDS, 'matrix_cells_per_case': 441,
        'stage_summaries': {stage: f'{stage}/summary.json' for stage in stages}, 'comparison': 'comparison.json',
        'input_provenance': 'reconstructed-inputs/provenance.json',
    }
    donor.write_json(output / 'summary.json', summary)
    donor.write_json(output / 'comparison.json', comparison)
    write_readme(output, summary, comparison, provenance)
    donor.hash_manifest(output)
    print(json.dumps(summary, ensure_ascii=False))


if __name__ == '__main__':
    main()
