"""Execute the offline engineering checks using only the restored PR #152 inputs."""

import argparse
from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
from pathlib import Path
import re
import subprocess
import sys
from time import monotonic


KIT = Path(__file__).resolve().parent
BEIJING = timezone(timedelta(hours=8))
GATES = {
    'repository': ('scripts/check_repository.py',),
    'portfolio': ('-m', 'scripts.check_module_portfolio'),
    'all': ('scripts/run_tests.py', '--layer', 'all'),
    'portable': ('scripts/run_tests.py', '--layer', 'portable'),
}


def read(path):
    return json.loads(path.read_bytes())


def write(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')


def require(condition, message):
    if not condition:
        raise ValueError(message)


def beijing():
    return datetime.now(BEIJING).isoformat(timespec='seconds')


def run_logged(name, arguments, cwd, evidence, steps, *, stdout_path=None):
    stdout_path = stdout_path or evidence / 'logs' / f'{name}.log'
    stderr_path = evidence / 'logs' / f'{name}.stderr'
    started = monotonic()
    print(f'{beijing()}  {name}', flush=True)
    with stdout_path.open('xb') as output, stderr_path.open('xb') as errors:
        result = subprocess.run([sys.executable, '-B', *arguments], cwd=cwd, stdout=output, stderr=errors)
    steps[name] = {
        'exit_code': result.returncode, 'elapsed_seconds': round(monotonic() - started, 2),
        'stdout': stdout_path.relative_to(evidence).as_posix(), 'stderr': stderr_path.relative_to(evidence).as_posix(),
    }
    if result.returncode:
        for path in (stdout_path, stderr_path):
            with path.open('rb') as stream:
                stream.seek(max(0, path.stat().st_size - 3500))
                print(stream.read().decode(errors='replace'), file=sys.stderr)
        raise ValueError(f'{name} failed with exit code {result.returncode}')
    return stdout_path, stderr_path


def check_gates(head, evidence, steps):
    counts = {}
    for name, args in GATES.items():
        out, err = run_logged(name, args, head, evidence, steps)
        if name == 'portfolio':
            value = read(out)
            require(value['errors'] == [] and value['module_groups'] == 18, 'module portfolio mismatch')
            counts[name] = {key: value[key] for key in ('module_groups', 'runtime_sources', 'errors')}
            continue
        log = out.read_text(encoding='utf-8', errors='replace') + '\n' + err.read_text(encoding='utf-8', errors='replace')
        if name == 'repository':
            scan = re.search(r'Checked (\d+) source files; findings: (\d+)\.', log)
            require(scan is not None and scan.groups() == ('314', '0'), 'repository scan mismatch')
            counts[name] = {'source_files': int(scan[1]), 'findings': int(scan[2])}
        else:
            suites = [int(n) for n in re.findall(r'^Ran (\d+) tests? in', log, re.MULTILINE)]
            expected = 556 if name == 'all' else 279
            require(sum(suites) == expected and 'Failed suites: none' in log, f'{name} suite count mismatch')
            counts[name] = {'suites': suites, 'passed': expected}
    return counts


HISTORY_ARMS = ('B0', 'C1', 'C2b', 'D1')
SYMMETRIC_FIXTURE = 'football-data:9b11b16c9b8a7a6c11f221be'
REFERENCE_SETTLEMENTS = '1d83eb233d278c1d83b50143b5aa480204f74bdce1dc7bb28e109fe17a698d1f'


def check_history_rows(path):
    """Compare every same-host prediction and every cross-host settlement."""
    raw_digest, settlement_digest = hashlib.sha256(), hashlib.sha256()
    boundary = {}
    count = 0
    with path.open('rb') as rows:
        for line in rows:
            raw_digest.update(line)
            row = json.loads(line)
            count += 1
            require(row['base'] == row['current'], f"same-input predictions differ for {row['match_id']}")
            symmetric = row['match_id'] == SYMMETRIC_FIXTURE
            if symmetric:
                books = row['market']['books_wdl']
                require(not boundary and len(books) == 8 and all(p['home'] == p['away'] for p in books.values())
                        and [row['home_goals'], row['away_goals']] == [1, 2], 'symmetric fixture evidence differs')
            outcomes = []
            for arm in HISTORY_ARMS:
                forecast = row['current'][arm]
                prediction = forecast['prediction']
                hits = dict(forecast.get('hits') or {})
                if symmetric:
                    probs, pick = prediction['wdl_probabilities'], prediction['wdl']
                    peak = max(probs.values())
                    require(pick in ('home', 'away') and probs[pick] == peak and peak > probs['draw']
                            and abs(probs['home'] - probs['away']) <= 4 * math.ulp(peak)
                            and hits['wdl'] is (pick == 'away'), f'{arm}: invalid native symmetric-market result')
                    boundary[arm] = {'probabilities': probs, 'pick': pick, 'hit': hits['wdl']}
                    # Only the *comparison fingerprint* uses a marker. The row,
                    # native prediction, settlement and published denominator stay intact.
                    hits['wdl'] = 'ROUNDING_BOUNDARY'
                outcomes.append([prediction['status'], forecast.get('settlement'), hits])
            settlement = [row['match_id'], row['source_sha256'], row['source_line'],
                          row['home_goals'], row['away_goals'], outcomes]
            settlement_digest.update((json.dumps(settlement, ensure_ascii=False, sort_keys=True,
                                                 separators=(',', ':'), allow_nan=False) + '\n').encode('utf-8'))
    require(count == 4004 and set(boundary) == set(HISTORY_ARMS)
            and settlement_digest.hexdigest() == REFERENCE_SETTLEMENTS, 'historical fixture settlements differ')
    return raw_digest.hexdigest(), boundary


def check_history(path, rows_path, pins):
    result = read(path)
    panel = result['total']
    expected = {'B0': (4004, 529, 1333, 2177, 2373), 'C1': (4001, 541, 1358, 2176, 2378),
                'C2b': (4001, 525, 1377, 2176, 2378), 'D1': (4001, 541, 1378, 2176, 2378)}
    require(result['models']['current']['commit'] == pins['source']['revisions']['head']
            and result['models']['base']['commit'] == pins['source']['revisions']['base']
            and result['models']['B0']['commit'] == pins['source']['revisions']['b0'], 'historical source mismatch')
    require(result['status'] == 'COMPLETE_WITH_ABSTENTIONS'
            and panel['expected_fixtures'] == panel['loaded_rows'] == panel['valid_market_inputs'] == 4004,
            'historical population mismatch')
    digest, boundary = check_history_rows(rows_path)
    for arm, (count, *hits) in expected.items():
        require(panel['comparison'][arm]['rows_with_different_predictions'] == 0, f'history changed for {arm}')
        actual = panel['by_source']['current']['tracks'][arm]['metrics']
        for name, matched in zip(('top1', 'top3', 'wdl', 'total_full_win'), hits):
            if name == 'wdl':
                # All four reference picks were home on this single 1-2 final.
                matched += int(boundary[arm]['hit'])
            require(actual[name] == {'hits': matched, 'n': count}, f'{arm} {name} denominator or hits mismatch')
    require(digest == result['fixture_rows_sha256'], 'historical output checksum mismatch')
    return {'fixtures': 4004, 'per_fixture_sha256': digest, 'base_head_prediction_differences': 0,
            'fixture_settlements_reference_sha256': REFERENCE_SETTLEMENTS,
            'symmetric_wdl': {'match_id': SYMMETRIC_FIXTURE, 'native': boundary}}


def verify(out):
    import numpy
    import scipy

    env_pin = (sys.version.split()[0], numpy.__version__, scipy.__version__)
    require(env_pin == ('3.12.14', '2.3.5', '1.17.0'), 'use the bundled Python, NumPy and SciPy')
    pins = read(KIT / 'pins.json')
    evidence = out / 'evidence'
    evidence.mkdir()
    (evidence / 'logs').mkdir()
    repos = out / 'repos'
    head, base, data = (repos / name for name in ('head', 'base', 'data'))
    data_sha = pins['data']['revisions']['historical_splits']
    base_sha = pins['source']['revisions']['base']
    steps = {}
    network = Path('/proc/net/dev')
    interfaces = sorted(line.split(':', 1)[0].strip() for line in network.read_text().splitlines()[2:]) if network.is_file() else None
    report = {'schema': 'wcpp-pr152-offline-execution-v1', 'role': 'engineering',
              'merge_approval': None, 'started_at_beijing': beijing(), 'pins': pins,
              'python_numpy_scipy': env_pin, 'network_interfaces': interfaces, 'steps': steps, 'status': 'RUNNING'}
    try:
        run_logged('restore', [KIT / 'git_assets.py', 'restore', '--objects', KIT / 'objects', '--out', repos],
                   out, evidence, steps)
        report['gates'] = check_gates(head, evidence, steps)
        run_logged('cases', [KIT / 'cases.py', '--head', head, '--out', evidence / 'cases'], out, evidence, steps)
        require(read(evidence / 'cases/summary.json')['status'] == 'PASS', 'functional cases did not all pass')
        for label in ('replay', 'review'):
            run_logged(label, [KIT / f'{label}.py', '--base', base, '--head', head, '--data', data,
                               '--out', evidence / label], out, evidence, steps)
        coverage_path = evidence / 'coverage.json'
        run_logged('coverage', ['scripts/audit_candidate_feature_coverage.py', '--data-root', data, '--details'],
                   head, evidence, steps, stdout_path=coverage_path)
        coverage = read(coverage_path)
        first = coverage['cohorts']['first_frozen']
        features = first['modes']['retained_at_cutoff']['all']['features']
        available = {k: v['usable'] for k, v in features.items()}
        require(coverage['status'] == 'OK' and not coverage['input_problems'] and first['denominator'] == 123
                and available == {'elo': 89, 'redundant_spreads': 0, 'spreads': 0, 'team_totals': 0}
                and features['team_totals']['complete_at_cutoff_without_max_age'] == 6, 'feature coverage mismatch')
        report['coverage'] = {'first_freezes': 123, 'usable': available, 'stale_team_totals': 6}
        history_path, rows_path = evidence / 'history.json', evidence / 'history-rows.jsonl'
        run_logged('history', ['scripts/replay_candidate_history.py', '--source-root', head, '--base-ref', base_sha,
                               '--data-root', data, '--data-ref', data_sha, '--out', history_path, '--rows-out', rows_path],
                   head, evidence, steps)
        report['history'] = check_history(history_path, rows_path, pins)
        for tree in (head, base, data):
            status = subprocess.check_output(['git', '-C', tree, 'status', '--porcelain', '--untracked-files=all'])
            require(not status, f'worktree changed during verification: {tree.name}')
        report['status'] = 'PASS'
    except Exception as error:
        report.update(status='FAIL', error=str(error))
        raise
    finally:
        report['finished_at_beijing'] = beijing()
        write(evidence / 'verification.json', report)
    print(json.dumps({'status': report['status'], 'head': pins['source']['revisions']['head'],
                      'evidence': 'evidence/verification.json'}, ensure_ascii=False), flush=True)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('command', choices=('run',))
    p.add_argument('--out', type=Path, required=True)
    args = p.parse_args()
    verify(args.out.resolve())


if __name__ == '__main__':
    main()
