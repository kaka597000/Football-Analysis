"""Read-only service replay of the nine exact synthetic inputs previously frozen by GitHub Actions."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile


ROOT = Path(__file__).resolve().parent
PARENT = 'a643f36456105d2dcc616b89f0b53f4637568424'


def sha(data):
    return hashlib.sha256(data).hexdigest()


def stable_digest(prediction):
    stable = dict(prediction)
    stable.pop('freeze_receipt', None)
    stable.pop('generated_at', None)
    stable['model'] = {k: v for k, v in prediction['model'].items() if k != 'generated_at'}
    stable['execution_audit'] = {k: v for k, v in prediction['execution_audit'].items()
                                 if k not in ('source_identity', 'entrypoint')}
    return sha(json.dumps(stable, sort_keys=True, separators=(',', ':'), ensure_ascii=False, allow_nan=False).encode())


def require(condition, message):
    if not condition:
        raise ValueError(message)


def read_cases(source, commit):
    sys.path.insert(0, str(source))
    from runtime.prediction_service import run

    manifest = json.loads((ROOT / 'source.json').read_bytes())
    for name, expected_sha in manifest['files'].items():
        require(sha((ROOT / name).read_bytes()) == expected_sha, name)
    observations = {}
    for name, case in manifest['cases'].items():
        folder = ROOT / 'fix' / name
        os.chdir(folder)
        raw = (folder / 'fixture.json').read_bytes()
        result = run(json.loads(raw))
        require(result['execution_audit']['source_identity']['commit'] == commit, 'source identity')
        observed = stable_digest(result)
        require(observed == case['stable_prediction_sha256'], f'{name} stable projection disagrees with published record')
        alert = result['match_alerts']['upset_alert']
        observations[name] = {
            'fixture_sha256': sha(raw), 'stable_prediction_sha256': observed,
            'level': alert['level'], 'drift': alert['signals_detail']['favorite_drift_change'],
            'd1': result['top3'], 'hedge': result['match_alerts']['shadow_top3_arms']['upset_hedge_top3'],
        }
    return observations


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source-git', type=Path)
    parser.add_argument('--parent-sha', default=PARENT)
    parser.add_argument('--fix-sha', required=True)
    parser.add_argument('--out', type=Path)
    parser.add_argument('--worker-checkout', type=Path)
    args = parser.parse_args()
    if args.worker_checkout:
        print(json.dumps(read_cases(args.worker_checkout.resolve(), args.fix_sha)))
        return
    require(args.parent_sha == PARENT and args.parent_sha != args.fix_sha, 'expected distinct review revisions')
    out = args.out.resolve()
    out.mkdir(parents=True, exist_ok=False)
    all_rows = {}
    with tempfile.TemporaryDirectory() as directory:
        checkout = Path(directory) / 'source'
        subprocess.run(['git', 'clone', '--quiet', '--shared', '--no-checkout', str(args.source_git.resolve()),
                        str(checkout)], check=True)
        for label, commit in [('parent', args.parent_sha), ('fix', args.fix_sha)]:
            subprocess.run(['git', '-C', str(checkout), 'checkout', '--quiet', '--detach', commit], check=True)
            worker = subprocess.check_output([sys.executable, '-B', str(Path(__file__).resolve()),
                                               '--worker-checkout', str(checkout), '--fix-sha', commit])
            all_rows[label] = json.loads(worker)
    require(len(all_rows['parent']) == 9 and all_rows['parent'] == all_rows['fix'], 'archived comparisons differ')
    summary = {'status': 'PASS', 'source_kind': 'LAST_ENGINEERING_ACTIONS_EXACT_SYNTHETIC_BYTES',
               'parent': args.parent_sha, 'head': args.fix_sha, 'input_count': 9, 'verified_predictions': 18,
               'new_freezes': 0, 'cases': all_rows['fix']}
    (out / 'summary.json').write_text(json.dumps(summary, ensure_ascii=False, indent=2) + '\n')
    print('PASS | 9 retained fixtures | 18 exact stable predictions | read-only, 0 new freezes')


if __name__ == '__main__':
    main()
