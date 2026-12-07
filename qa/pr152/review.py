#!/usr/bin/env python3
"""Certify 77 ESPN finals from the pinned archive and run both public review CLIs."""

from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import gzip
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

from replay import (
    ARCHIVE, ARCHIVE_TREE, COMMITS, TRACK, checkout_options, child_environment, cli_parser, digest, encoded,
    git, git_blobs, instant, read_blob, require, sha256, stage_archive, verify_inputs, write_json,
)


ENTRIES = {
    'archive': ('scripts/archive_and_review.py', 'review'),
    'single_model': ('runtime/single_model_review.py',),
}
POLICIES = ('first', 'latest')
IDENTITY = ('match_id', 'competition', 'cohort', 'stage', 'home', 'away', 'kickoff_at')
MARKET_SECTIONS = {'high_scoring_alert', 'primary_probability', 'quarter_line_asymmetry_flip', 'shadow_top3_arms'}
REPORT_FIELDS = {
    'version', 'model_version', 'freeze_root', 'stage', 'track', 'revision_policy', 'revoked_match_ids',
    'quarantined_records', 'legacy_dual_model_archive_tag', 'overall', 'formal_kpis', 'market_diagnostics',
    'informal_research', 'buckets', 'matches',
}
EXPECTED_RESULTS = 77
EXPECTED_REVIEW_ROWS = 123


def stage_slates(data, freezes):
    """Preserve the sibling slate inputs discovered by the public KPI gate."""
    directory = 'forecasts/slates'
    blobs = git_blobs(data, COMMITS['data'], directory)
    require(len(blobs) == 14, 'expected 14 sibling slate inputs in the pinned data tree')
    destination = freezes.parent / 'slates'
    destination.mkdir()
    files = {}
    for path, oid in sorted(blobs.items()):
        name = Path(path).name
        require(path == f'{directory}/{name}' and name.endswith('.json'), f'invalid slate path: {path}')
        raw = read_blob(data, path, oid)
        (destination / name).write_bytes(raw)
        files[path] = {'git_blob': oid, 'sha256': sha256(raw)}
    return files


def jsonl(raw):
    for number, line in enumerate(raw.splitlines(keepends=True), start=1):
        if line.strip():
            yield number, sha256(line), json.loads(line)


def score(value):
    if type(value) is float and value.is_integer():
        value = int(value)
    if isinstance(value, str) and value.isascii() and value.isdecimal():
        value = int(value)
    require(type(value) is int and 0 <= value <= 30, 'unexpected ESPN goals value')
    return value


def raw_result(row, receipt, body, freeze, data_cutoff):
    """Recreate a replay result from the ESPN original and cross-check the normalization."""
    ref = row['raw_reference']
    mid, league = row['match_id'], row['competition']
    event_id = mid.removeprefix('espn:')
    url = f'https://site.api.espn.com/apis/site/v2/sports/soccer/{league}/summary?event={event_id}'
    require(re.fullmatch(r'espn:[0-9]+', mid) and freeze['match_id'] == mid,
            f'{mid}: invalid provider event identity')
    require(ref['source_url'] == row['source_url'] == receipt['source_url'] == url
            and receipt['status'] == 'OK' and receipt['raw'] == ref,
            f'{mid}: ESPN response is missing its matching successful request')
    require(sha256(body) == ref['sha256'], f'{mid}: ESPN response SHA-256 mismatch')
    captured = instant(ref['captured_at'])
    kickoff = instant(row['kickoff_at'])
    require(row['score_basis'] == 'regulation_90'
            and row['known_at_policy'] == 'ACTUAL_CAPTURE_NOT_HISTORICAL_FIRST_KNOWN'
            and instant(row['known_at']) == instant(receipt['captured_at']) == captured
            and instant(receipt['started_at']) <= captured <= data_cutoff
            and kickoff + timedelta(minutes=90) <= captured,
            f'{mid}: invalid final score capture timing or basis')

    response = json.loads(body)
    header = response['header']
    event, = header['competitions']
    fixture = freeze['fixture']
    require(str(header['id']) == str(event['id']) == event_id
            and header['league']['slug'] == league == fixture['competition']
            and instant(event['date']) == kickoff, f'{mid}: incorrect ESPN event, competition or kickoff')
    status = event['status']
    require(status['type']['completed'] is True and status['type']['state'] == 'post'
            and status['type']['name'] == 'STATUS_FULL_TIME' and status.get('period') in (None, 2)
            and response['format']['regulation']['periods'] == 2,
            f'{mid}: response does not certify regulation full time')

    sides = {team['homeAway']: team for team in event['competitors']}
    require(len(event['competitors']) == 2 and sides.keys() == {'home', 'away'}, f'{mid}: ambiguous ESPN teams')
    periods = [{'period': 1}, {'period': 2}]
    for side, info in sides.items():
        team = info['team']
        team_id = f"espn:{team['id']}"
        fixture_id = fixture.get(f'{side}_id')
        names = {team.get(key) for key in ('name', 'displayName', 'shortDisplayName', 'location')} - {None}
        fixture_matches = fixture_id == team_id if fixture_id else fixture[side] in names | {team_id}
        require(row[side] == team_id and fixture_matches, f'{mid}: {side} team does not match the original fixture')
        half1, half2 = info['linescores']
        for period, half in zip(periods, (half1, half2)):
            require(half.get('period', period['period']) == period['period'], f'{mid}: wrong half order')
            period[side] = score(half.get('value', half.get('displayValue')))
        require(type(row[f'{side}_goals']) is int
                and row[f'{side}_goals'] == sum(period[side] for period in periods) == score(info['score']),
                f'{mid}: normalized, ESPN final and ESPN half scores disagree for {side}')
    return {
        **{key: row[key] for key in IDENTITY},
        'score_basis': row['score_basis'], 'status': status['type']['name'], 'source': url,
        'home_goals': row['home_goals'], 'away_goals': row['away_goals'], 'period_scores': periods,
    }


def prepare_results(data, first, out):
    revision = COMMITS['data']
    cutoff = instant(git(data, 'show', '-s', '--format=%cI', revision).decode('ascii').strip())
    ledgers = git_blobs(data, revision, 'normalized-results.jsonl', 'requests.jsonl')
    require(set(ledgers) == {'normalized-results.jsonl', 'requests.jsonl'}, 'missing result or request ledger')
    inputs = {name: read_blob(data, name, oid) for name, oid in ledgers.items()}
    cohort = [entry for entry in jsonl(inputs['normalized-results.jsonl']) if entry[2]['match_id'] in first]
    paths = {row['raw_reference']['path'] for _, _, row in cohort}
    require(len(cohort) == len(paths) == len({row['match_id'] for _, _, row in cohort}) == EXPECTED_RESULTS,
            'expected 77 distinct normalized results and source responses for the frozen cohort')
    for path in paths:
        require(re.fullmatch(r'raw/[0-9a-f]{64}\.json\.gz', path), f'invalid raw ESPN response path: {path}')
    blobs = git_blobs(data, revision, *sorted(paths))
    require(blobs.keys() == paths, 'some ESPN source responses are missing from the fixed Git tree')

    references = {digest(row['raw_reference']) for _, _, row in cohort}
    requests = defaultdict(list)
    for entry in jsonl(inputs['requests.jsonl']):
        key = digest(entry[2].get('raw'))
        if key in references:
            requests[key].append(entry)

    results, provenance = {}, {}
    for line, line_sha, row in cohort:
        mid = row['match_id']
        freeze = first[mid]
        ref = row['raw_reference']
        path = ref['path']
        require(path == f"raw/{ref['sha256']}.json.gz", f'{mid}: source path does not bind response SHA-256')
        (request_line, request_sha, receipt), = requests[digest(ref)]
        compressed = read_blob(data, path, blobs[path])
        result = raw_result(row, receipt, gzip.decompress(compressed), freeze, cutoff)
        results[mid] = result
        provenance[mid] = {
            'freeze_id': freeze['freeze_id'], 'record_sha256': freeze['record_sha256'],
            'normalized_results_line': line, 'normalized_results_line_sha256': line_sha,
            'requests_line': request_line, 'requests_line_sha256': request_sha,
            'source_reference': ref, 'raw_git_blob': blobs[path], 'raw_gzip_sha256': sha256(compressed),
            'verified_result_sha256': digest(result),
            'frozen_stage': freeze['fixture']['stage'], 'normalized_stage': row['stage'],
            'frozen_kickoff_at': freeze['fixture']['kickoff_at'], 'observed_kickoff_at': row['kickoff_at'],
            'kickoff_delta_seconds': int(
                (instant(row['kickoff_at']) - instant(freeze['fixture']['kickoff_at'])).total_seconds()
            ),
        }
    files = {
        'result_provenance': {'path': 'result-provenance.json', 'sha256': write_json(
            out / 'result-provenance.json', {
                'data_commit': revision, 'data_cutoff': cutoff.isoformat(),
                'ledgers': {name: {'git_blob': oid, 'sha256': sha256(inputs[name])} for name, oid in ledgers.items()},
                'matches': provenance,
            },
        )},
        'results_for_review': {'path': 'results-for-review.json', 'sha256': write_json(
            out / 'results-for-review.json', [results[mid] for mid in sorted(results)],
        )},
    }
    return results, files


def run_review(repo, freezes, results, raw, label, entry, policy, bytecode_dir, receipt):
    report = raw / f'{label}.json'
    markdown = raw / f'{label}.md'
    log = raw / f'{label}.log'
    command = [
        sys.executable, '-B', '-P', str(repo / entry[0]), *entry[1:], '--mode', 'batch',
        '--revision-policy', policy, '--stage', 'prematch', '--track', TRACK,
        '--freeze-root', str(freezes), '--results', str(results),
        '--out', str(report), '--markdown-out', str(markdown),
    ]
    run = subprocess.run(command, cwd=repo, env=child_environment(repo, bytecode_dir),
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT, check=False)
    log.write_bytes(run.stdout)
    receipt.update(argv=command, exit_code=run.returncode, log=f'raw/{log.name}')
    require(run.returncode == 0, f'{label}: public review CLI failed, see {log}')
    raw_report = report.read_bytes()
    receipt.update(json=f'raw/{report.name}', json_sha256=sha256(raw_report),
                   markdown=f'raw/{markdown.name}', markdown_sha256=sha256(markdown.read_bytes()))
    return json.loads(raw_report)


def replay_reviews(repos, freezes, results, raw, bytecode_dir, results_sha, receipts):
    with ThreadPoolExecutor(max_workers=min(4, os.cpu_count() or 1)) as pending:
        jobs = {}
        for role in ('base', 'head'):
            for policy in POLICIES:
                for cli, entry in ENTRIES.items():
                    label = f'{role}-{policy}-{cli}'
                    print(f'Starting {label}', flush=True)
                    receipt = {'source_commit': COMMITS[role], 'results_sha256': results_sha}
                    receipts[label] = receipt
                    jobs[label] = pending.submit(
                        run_review, repos[role], freezes, results, raw, label, entry, policy, bytecode_dir, receipt,
                    )
        return {label: job.result() for label, job in jobs.items()}


def expected_members(manifest, policy):
    rows = sorted(manifest.items(), key=lambda item: item[1]['archive_path'])
    return {
        row['match_id']: (fid, row['record_sha256']) for fid, row in rows
        if policy == 'latest' or row['evaluation_slot'] == 'FIRST_PREMATCH'
    }


def project_report(report, members, results, policy, role, cli, freezes):
    require(report['version'] == 'WCPP-FREEZE-ARCHIVE-REVIEW-1'
            and report['revision_policy'] == policy and report['track'] == TRACK and report['stage'] == 'prematch'
            and Path(report['freeze_root']).resolve() == freezes
            and set(report['formal_kpis']) == {'model', 'publication'},
            f'{role}/{cli}/{policy}: review reported a different contract or input directory')
    fields = set(report) - {'generated_at'}
    wrappers = {'mode', 'review_version'} if cli == 'single_model' else set()
    require(fields == REPORT_FIELDS | wrappers, f'{role}/{cli}/{policy}: unexpected review fields')
    matches = report['matches']
    require(len(matches) == len(members) == EXPECTED_REVIEW_ROWS and {
        row['match_id']: (row['freeze_id'], row['record_sha256']) for row in matches
    } == members, f'{role}/{cli}/{policy}: different archived freeze membership')
    for row in matches:
        mid = row['match_id']
        if mid not in results:
            require(row['result_status'] == 'UNSETTLED' and row['settled'] is False,
                    f'{role}/{cli}/{policy}/{mid}: CLI settled a match with no certified result input')
        elif row['settled'] is True:
            result = results[mid]
            require(row['result_status'] == 'CERTIFIED_REGULATION_90'
                    and row['actual_score'] == f"{result['home_goals']}-{result['away_goals']}",
                    f'{role}/{cli}/{policy}/{mid}: CLI settled a different score')
        else:
            require(row['result_status'] != 'UNSETTLED' and row['result_reasons'],
                    f'{role}/{cli}/{policy}/{mid}: missing reason for excluding a source-certified final')

    market = report['market_diagnostics']
    extension = {'candidate_arms'} if role == 'head' else set()
    require(set(market) == MARKET_SECTIONS | extension, f'{role}/{cli}/{policy}: market diagnostics schema differs')
    stable = {key: report[key] for key in REPORT_FIELDS}
    stable['freeze_root'] = ARCHIVE
    stable['market_diagnostics'] = {key: market[key] for key in MARKET_SECTIONS}
    candidate = market.get('candidate_arms')
    if role == 'head':
        require(candidate['batch_count'] == EXPECTED_REVIEW_ROWS
                and len(candidate['matches']) == EXPECTED_REVIEW_ROWS
                and {row['match_id'] for row in candidate['matches']} == members.keys(),
                f'{role}/{cli}/{policy}: candidate review cohort does not match the frozen cohort')
    return stable, candidate


def compare_reports(reports, manifest, results, freezes):
    comparisons = {}
    for policy in POLICIES:
        members = expected_members(manifest, policy)
        projected, candidates = {}, {}
        for role in ('base', 'head'):
            for cli in ENTRIES:
                label = f'{role}-{policy}-{cli}'
                projected[label], candidates[label] = project_report(
                    reports[label], members, results, policy, role, cli, freezes,
                )
        baseline = projected[f'base-{policy}-archive']
        differences = {
            label: sorted(field for field in REPORT_FIELDS if encoded(report[field]) != encoded(baseline[field]))
            for label, report in projected.items()
        }
        archive, single_model = (candidates[f'head-{policy}-{cli}'] for cli in ENTRIES)
        comparisons[policy] = {
            'legacy_fields': sorted(REPORT_FIELDS),
            'legacy_market_diagnostics': sorted(MARKET_SECTIONS),
            'differences': differences,
            'legacy_report_sha256': {label: digest(report) for label, report in projected.items()},
            'candidate_arms_equal_across_head_clis': encoded(archive) == encoded(single_model),
            'candidate_arms_sha256': {key: digest(val) for key, val in candidates.items() if val is not None},
            'candidate_full_batch_paired_counts': {
                name: {metric: stats['paired_count'] for metric, stats in arm['metrics'].items()}
                for name, arm in archive['cohorts']['full_batch']['arms'].items()
            },
            'cli_result_status': dict(Counter(row['result_status'] for row in baseline['matches'])),
            'cli_unsettled_reasons': dict(Counter(
                reason for row in baseline['matches'] if not row['settled'] for reason in row['result_reasons']
            )),
            'batch_manifest_vetoed_rows': sum(
                'BATCH_FORMAL_KPI_VETOED' in row['formal_kpi_ineligible_reasons'] for row in baseline['matches']
            ),
            'rows': len(baseline['matches']),
            'overall': baseline['overall'],
            'informal_research': baseline['informal_research'],
            'formal_kpis': {
                key: {'overall': val['overall'], 'dimension_counts': val['dimension_counts']}
                for key, val in baseline['formal_kpis'].items()
            },
        }
    return comparisons


def main(argv=None):
    args = cli_parser(__doc__).parse_args(argv)
    summary = {'schema': 'WCPP-PR152-REVIEW-REPLAY-1', 'status': 'FAIL', 'commits': COMMITS, 'runs': {}}
    created = False
    try:
        repos, out = checkout_options(args)
        out.mkdir(parents=True)
        created = True
        raw = out / 'raw'
        raw.mkdir()
        verify_inputs(repos)
        with tempfile.TemporaryDirectory(prefix='wcpp-pr152-review-') as tmp:
            scratch = Path(tmp)
            freezes = scratch / ARCHIVE
            manifest, first = stage_archive(repos['data'], freezes)
            summary['archive'] = {
                'tree_sha1': ARCHIVE_TREE, 'manifest_sha256': digest(manifest),
                'slates': stage_slates(repos['data'], freezes),
            }
            result_index, files = prepare_results(repos['data'], first, out)
            summary.update(files, raw_verified_finals=len(result_index))
            result_file = files['results_for_review']
            results = out / result_file['path']
            reports = replay_reviews(
                repos, freezes, results, raw, scratch / 'bytecode', result_file['sha256'], summary['runs'],
            )
            require(sha256(results.read_bytes()) == result_file['sha256'], 'public CLI modified the shared results input')
            comparisons = compare_reports(reports, manifest, result_index, freezes)
            summary['comparisons'] = comparisons
            require(all(not any(view['differences'].values()) and view['candidate_arms_equal_across_head_clis']
                        for view in comparisons.values()), 'public review reports differ')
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
    raise SystemExit(main())
