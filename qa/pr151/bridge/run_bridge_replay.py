#!/usr/bin/env python3
"""Replay both providers and three bridge paths before and after both PR #151 fixes."""

import argparse
import hashlib
from io import BytesIO
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory


ORIGINAL_FIXTURES = Path('runtime/automation/test_market_bridge.py')
PROVIDERS = ('the-odds-api', 'infersports')
PATHS = ('directory', 'json_reuse', 'json_1x2_row_reuse')
VALID = {'valid', 'legacy_valid'}
POSITIVE_DRIFT = -0.18106019022144249
DONOR_KINDS = ('secondary_file', 'cached_response')
D1 = ['1-1', '2-2', '2-1']
HEDGE = ['1-1', '2-2', '1-2']


def environment():
    env = {key: value for key, value in os.environ.items() if not key.startswith('GIT_')}
    return dict(env, GIT_ALLOW_PROTOCOL='', GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull,
                GIT_NO_LAZY_FETCH='1', GIT_NO_REPLACE_OBJECTS='1', PYTHONDONTWRITEBYTECODE='1')


def git(source, *args):
    return subprocess.check_output(['git', '-C', str(source), *args], env=environment())


def unpack(source_git, commit, root):
    if git(source_git, 'rev-parse', '--verify', f'{commit}^{{commit}}').decode().strip() != commit:
        raise ValueError(f'Git commit does not resolve to the full requested SHA: {commit}')
    root.mkdir()
    with tarfile.open(fileobj=BytesIO(git(source_git, 'archive', commit))) as archive:
        archive.extractall(root, filter='data')


def verify(rows):
    if (len(rows) != 16 or len({(row['provider'], row['case']) for row in rows}) != 16
            or any(sum(row['provider'] == provider for row in rows) != 8 for provider in PROVIDERS)):
        raise ValueError('expected 16 distinct bridge cases, eight per provider')
    counts = {path: {'eligible_with_drift': 0, 'ineligible_without_drift': 0} for path in PATHS}
    for row in rows:
        identity = f"{row['provider']}/{row['case']}"
        if row['early_formal'] is not True:
            raise ValueError(f'formal KPI changed at the earlier cutoff: {identity}')
        for path in PATHS:
            result = row[path]
            if any(result[field] is not True for field in ('formal_kpi_eligible', 'numeric_output_equal', 'high_scoring_equal')):
                raise ValueError(f'core or high-scoring regression on {identity}/{path}')
            drift = result['drift']
            if row['case'] in VALID:
                if isinstance(drift, bool) or not isinstance(drift, (int, float)) or not math.isclose(
                    drift, POSITIVE_DRIFT, abs_tol=1e-12, rel_tol=0,
                ):
                    raise ValueError(f'authentic historical drift not reproduced on {identity}/{path}')
                counts[path]['eligible_with_drift'] += 1
            else:
                if drift is not None:
                    raise ValueError(f'negative control produced drift on {identity}/{path}')
                counts[path]['ineligible_without_drift'] += 1
    if any(count != {'eligible_with_drift': 4, 'ineligible_without_drift': 12} for count in counts.values()):
        raise ValueError('unexpected bridge case counts')
    return counts


def donor_identity(row):
    return (row['provider'], row['path'], row['donor'], row['valid_bytes'])


def verify_donors(rows, *, candidate):
    expected = {(provider, path, donor, valid) for provider in PROVIDERS for path in PATHS
                for donor in DONOR_KINDS for valid in (False, True)}
    expected |= {(provider, 'directory', 'archive_source', valid) for provider in PROVIDERS for valid in (False, True)}
    if len(rows) != len(expected) or {donor_identity(row) for row in rows} != expected:
        raise ValueError('incomplete bridge donor matrix')
    counts = {'valid_hedges': 0, 'invalid_donors_accepted': 0, 'invalid_blocked_at_timed_quote_proof': 0,
              'invalid_blocked_at_bridge': 0}
    for row in rows:
        identity = donor_identity(row)
        _, path, donor, valid = identity
        archive_source = donor == 'archive_source'
        expected_stage = ('unmodified_archive' if valid else 'archive_source_bytes_before_attachment') if archive_source else (
            'normalized_directory_output_json_boundary' if path == 'directory' else 'prior_bridge_output_before_json_reload'
        )
        if (row['native_carrier'] is not (archive_source or path != 'directory')
                or row['injection_stage'] != expected_stage):
            raise ValueError(f'donor injection stage is mislabeled: {identity}')
        if ((row['earlier_quote_sha256'] == row['donor_bytes_sha256']) is not valid
                or any(row[field] is not True for field in ('formal_kpi_eligible', 'numeric_output_equal', 'high_scoring_equal'))
                or row['d1'] != D1):
            raise ValueError(f'donor fixture altered unaffected output or source identity: {identity}')
        fires = valid or (not candidate and not archive_source)
        if fires:
            drift = row['drift']
            if (not isinstance(drift, (int, float)) or not math.isclose(drift, POSITIVE_DRIFT, abs_tol=1e-12, rel_tol=0)
                    or row['hedge'] != HEDGE or row['upset_level'] != 'high' or row['blocking_stage'] != 'not_blocked'
                    or row['timed_quote_proof_calls'] != [{'accepted': True}]):
                raise ValueError(f'expected drift and third seat were not observed: {identity}')
            counts['valid_hedges' if valid else 'invalid_donors_accepted'] += 1
        else:
            if row['drift'] is not None or row['hedge'] != D1 or row['upset_level'] != 'none':
                raise ValueError(f'negative donor affected drift or third seat: {identity}')
            if archive_source:
                if (row['blocking_stage'] != 'attach_market_bundle' or row['timed_quote_proof_calls']
                        or not row['bridge_excluded'].get('INVALID_SNAPSHOT_OR_SOURCE_EVIDENCE')):
                    raise ValueError(f'bad native archive was not rejected by the bridge: {identity}')
                counts['invalid_blocked_at_bridge'] += 1
            else:
                if (row['blocking_stage'] != '_timed_quote_proof' or row['timed_quote_proof_calls'] != [
                    {'accepted': False, 'error': 'raw quote source checksum mismatch'},
                ]):
                    raise ValueError(f'bad clock donor did not fail in _timed_quote_proof: {identity}')
                counts['invalid_blocked_at_timed_quote_proof'] += 1
    return counts


def verify_stable_donor_projections(baseline, candidate):
    fields = ('earlier_quote_sha256', 'donor_bytes_sha256', 'numeric_output_sha256', 'high_scoring_sha256', 'd1')
    old = {donor_identity(row): [row[key] for key in fields] for row in baseline}
    new = {donor_identity(row): [row[key] for key in fields] for row in candidate}
    if old != new:
        raise ValueError('donor inputs or protected output differ across revisions')


def run(source_git, pre_quote_fix_sha, parent_sha, product_sha, output):
    commits = {'pre_quote_fix': pre_quote_fix_sha, 'parent': parent_sha, 'candidate': product_sha}
    if len(set(commits.values())) != 3 or not all(re.fullmatch(r'[0-9a-f]{40}', sha) for sha in commits.values()):
        raise ValueError('the bridge comparison needs three distinct full commit SHAs')
    if output.exists() or output.is_symlink():
        raise ValueError(f'output already exists: {output}')
    harness = Path(__file__).resolve().with_name('reproduce.py')
    with TemporaryDirectory(prefix='pr151-donor-bridge-') as temp:
        root = Path(temp)
        sources = {label: root / label for label in commits}
        for label, tree in sources.items():
            unpack(source_git, commits[label], tree)
        fixtures = sources['pre_quote_fix'] / ORIGINAL_FIXTURES
        reports = {}
        donor_reports = {}
        for label, tree in sources.items():
            command = [sys.executable, '-B', str(harness), '--source', str(tree), '--fixtures', str(fixtures)]
            reports[label] = subprocess.check_output(command, env=environment(), cwd=tree)
            donor_reports[label] = subprocess.check_output([*command, '--donor-proofs'], env=environment(), cwd=tree)
        fixture_sha = hashlib.sha256(fixtures.read_bytes()).hexdigest()

    output.mkdir(parents=True)
    summary = {'status': 'FAIL', 'fixture_kind': 'synthetic_bridge_protocol_cases', 'commits': commits,
               'fixture_helper_sha256': fixture_sha, 'total_cases_per_revision': 16, 'paths_per_case': list(PATHS),
               'reports_sha256': {label: hashlib.sha256(report).hexdigest() for label, report in reports.items()}}
    for label, report in reports.items():
        (output / f'{label}.json').write_bytes(report)
        (output / f'donor_{label}.json').write_bytes(donor_reports[label])
    try:
        summary['counts'] = {label: verify(json.loads(report)) for label, report in reports.items()}
        if len(set(reports.values())) != 1:
            raise ValueError('the projected bridge outputs differ between revisions')
        summary['bridge_path_checks'] = sum(len(json.loads(report)) * len(PATHS) for report in reports.values())
        donors = {label: json.loads(report) for label, report in donor_reports.items()}
        summary['donor_cases'] = {
            'cases_per_revision': len(donors['pre_quote_fix']),
            'total_cases': sum(map(len, donors.values())),
            'counts': {label: verify_donors(rows, candidate=label != 'pre_quote_fix') for label, rows in donors.items()},
            'reports_sha256': {label: hashlib.sha256(report).hexdigest() for label, report in donor_reports.items()},
        }
        for label in ('parent', 'candidate'):
            verify_stable_donor_projections(donors['pre_quote_fix'], donors[label])
        summary['donor_cases']['protected_outputs_and_input_bytes_equal'] = True
        summary.update(status='PASS', protected_core_and_high_scoring_equal=True, projected_reports_byte_identical=True)
    except ValueError as error:
        summary['error'] = str(error)
    (output / 'summary.json').write_text(json.dumps(summary, ensure_ascii=False, indent=2, sort_keys=True) + '\n',
                                        encoding='utf-8')
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source-git', required=True, type=Path)
    parser.add_argument('--pre-quote-fix-sha', required=True)
    parser.add_argument('--parent-sha', required=True)
    parser.add_argument('--product-sha', required=True)
    parser.add_argument('--out', required=True, type=Path)
    args = parser.parse_args()
    summary = run(args.source_git.resolve(), args.pre_quote_fix_sha, args.parent_sha, args.product_sha, args.out)
    print(json.dumps(summary, ensure_ascii=False, indent=2, sort_keys=True))
    raise SystemExit(0 if summary['status'] == 'PASS' else 1)


if __name__ == '__main__':
    main()
