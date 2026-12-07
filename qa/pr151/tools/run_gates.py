"""Run the four repository checks at one immutable revision in independent clean checkouts."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import monotonic


CHECKS = {
    'repository': ['scripts/check_repository.py'],
    'portfolio': ['-m', 'scripts.check_module_portfolio'],
    'all': ['scripts/run_tests.py', '--layer', 'all'],
    'portable': ['scripts/run_tests.py', '--layer', 'portable'],
}


def run_checks(source, ref, dest):
    dest.mkdir(parents=True, exist_ok=True)
    commit = subprocess.check_output(['git', '-C', str(source), 'rev-parse', ref + '^{commit}'], text=True).strip()
    stamp = datetime.now(timezone(timedelta(hours=8))).isoformat()

    def check(item):
        name, args = item
        with TemporaryDirectory(prefix='pr-b-' + name + '-') as directory:
            root = Path(directory)
            checkout = root / 'src'
            subprocess.run(['git', 'clone', '-q', '--no-checkout', '--shared', str(source), str(checkout)], check=True)
            subprocess.run(['git', 'checkout', '-q', '--detach', commit], cwd=checkout, check=True)
            scratch = root / 'scratch'
            scratch.mkdir()
            env = dict(os.environ, TMPDIR=str(scratch), PYTHONDONTWRITEBYTECODE='1', OPENBLAS_NUM_THREADS='1',
                       OMP_NUM_THREADS='1')
            command = [sys.executable, '-B', *args]
            start = monotonic()
            log = dest / ('gate-' + name + '.log')
            with log.open('wb') as stream:
                proc = subprocess.run(command, cwd=checkout, env=env, stdout=stream, stderr=subprocess.STDOUT)
            status = subprocess.check_output(['git', 'status', '--porcelain'], cwd=checkout, text=True)
            output = log.read_text(errors='replace')
            sizes = [int(n) for n in re.findall(r'^Ran (\d+) tests? in', output, re.MULTILINE)]
            record = {
                'command': ['python', '-B', *args], 'exit_code': proc.returncode,
                'elapsed_seconds': round(monotonic() - start, 2), 'clean_after': status == '',
                'suites': len(sizes), 'tests_run': sum(sizes), 'log': log.name,
            }
            print(name, json.dumps(record), flush=True)
            return name, record

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = dict(pool.map(check, CHECKS.items()))
    verification = {'commit': commit, 'started_at_beijing': stamp, 'python': sys.version.split()[0], 'checks': results}
    (dest / 'verification.json').write_text(json.dumps(verification, ensure_ascii=False, indent=2) + '\n')
    return all(item['exit_code'] == 0 and item['clean_after'] for item in results.values())


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', required=True, type=Path)
    parser.add_argument('--ref', required=True)
    parser.add_argument('--out', required=True, type=Path)
    args = parser.parse_args()
    sys.exit(0 if run_checks(args.source.resolve(), args.ref, args.out.resolve()) else 1)
