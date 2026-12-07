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


def read_cases(source, commit, mode):
    sys.path.insert(0, str(source))
    from numpy.lib.introspect import opt_func_info
    from runtime.prediction_service import run
    from runtime.research.analysis_freeze import verify

    source_bytes = (ROOT / 'source.json').read_bytes()
    manifest = json.loads(source_bytes)
    profile = json.loads((ROOT / 'numeric-profile.json').read_bytes())
    require(profile['source_commit'] == PARENT and profile['source_manifest_sha256'] == sha(source_bytes)
            and profile['cases'].keys() == manifest['cases'].keys(), 'wrong parent reference')
    dispatch = {name: implementation['dd']['current'] for name, implementation in
                opt_func_info(func_name='^exp$|^log$', signature='float64').items()}
    require(dispatch.keys() == {'exp', 'log'} and dispatch['exp'] == dispatch['log'], 'unexpected math dispatch')
    native_avx512 = dispatch['exp'].startswith('AVX512')
    if mode == 'portable':
        require(not native_avx512, 'the portable NumPy profile is not active')
    for name, expected_sha in manifest['files'].items():
        require(sha((ROOT / name).read_bytes()) == expected_sha, name)
    observations = {}
    for name, case in manifest['cases'].items():
        expected = profile['cases'][name]
        issued = ROOT / 'published' / name
        prediction_raw = (issued / 'prediction.json').read_bytes()
        freeze_raw = (issued / 'freeze.json').read_bytes()
        require(sha(prediction_raw) == case['original_published_sha256'] and
                sha(freeze_raw) == expected['original_freeze_file_sha256'], f'{name}: archived file bytes')
        issued_prediction = json.loads(prediction_raw)
        freeze = verify(json.loads(freeze_raw))
        require(freeze['record_sha256'] == case['original_freeze_sha256'] == issued_prediction['freeze_receipt']['sha256']
                and freeze['evaluation_slot'] == 'FIRST_PREMATCH' and freeze['previous_sha256'] is None
                and freeze['revision'] == 1, f'{name}: original first freeze')
        require(stable_digest(issued_prediction) == stable_digest(freeze['payload']) == case['stable_prediction_sha256'],
                f'{name}: original stable output')
        folder = ROOT / 'fix' / name
        os.chdir(folder)
        raw = (folder / 'fixture.json').read_bytes()
        result = run(json.loads(raw))
        require(result['execution_audit']['source_identity']['commit'] == commit, 'source identity')
        observed = stable_digest(result)
        expected_digest = case['stable_prediction_sha256'] if native_avx512 else expected['portable_stable_sha256']
        require(observed == expected_digest, f'{name}: full stable output differs from the fixed CPU reference')
        alert = result['match_alerts']['upset_alert']
        issued_alert = issued_prediction['match_alerts']['upset_alert']
        for field in ('primary', 'top3', 'decoupled_top3', 'wdl'):
            require(result[field] == issued_prediction[field], f'{name}: archived {field}')
        for field in ('level', 'triggered_signals'):
            require(alert[field] == issued_alert[field], f'{name}: archived alert {field}')
        for field in ('line', 'strict_full_win_direction', 'legacy_net_direction', 'quarter_line_asymmetry_flip'):
            require(result['full_win_total'][field] == issued_prediction['full_win_total'][field],
                    f'{name}: archived total {field}')
        require(alert['signals_detail']['favorite_drift_change'] == issued_alert['signals_detail']['favorite_drift_change']
                and result['match_alerts']['shadow_top3_arms'] == issued_prediction['match_alerts']['shadow_top3_arms'],
                f'{name}: archived drift or experimental scores')
        observations[name] = {
            'fixture_sha256': sha(raw), 'stable_prediction_sha256': observed,
            'level': alert['level'], 'drift': alert['signals_detail']['favorite_drift_change'],
            'd1': result['top3'], 'hedge': result['match_alerts']['shadow_top3_arms']['upset_hedge_top3'],
        }
    return {'profile': 'historical-AVX512' if native_avx512 else 'portable', 'dispatch': dispatch, 'cases': observations}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source-git', type=Path)
    parser.add_argument('--parent-sha', default=PARENT)
    parser.add_argument('--fix-sha', required=True)
    parser.add_argument('--out', type=Path)
    parser.add_argument('--worker-checkout', type=Path)
    parser.add_argument('--mode', choices=('portable', 'native'))
    args = parser.parse_args()
    if args.worker_checkout:
        print(json.dumps(read_cases(args.worker_checkout.resolve(), args.fix_sha, args.mode)))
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
            all_rows[label] = {}
            for mode in ('portable', 'native'):
                env = dict(os.environ, OPENBLAS_NUM_THREADS='1', OMP_NUM_THREADS='1')
                env.pop('NPY_DISABLE_CPU_FEATURES', None)
                if mode == 'portable':
                    env['NPY_DISABLE_CPU_FEATURES'] = 'AVX512F'
                worker = subprocess.check_output([sys.executable, '-B', str(Path(__file__).resolve()),
                                                  '--worker-checkout', str(checkout), '--fix-sha', commit, '--mode', mode],
                                                 env=env)
                all_rows[label][mode] = json.loads(worker)
    require(len(all_rows['parent']['portable']['cases']) == 9 and all_rows['parent'] == all_rows['fix'],
            'archived comparisons differ')
    summary = {'status': 'PASS', 'source_kind': 'LAST_ENGINEERING_ACTIONS_EXACT_SYNTHETIC_BYTES',
               'parent': args.parent_sha, 'head': args.fix_sha, 'input_count': 9, 'verified_predictions': 18,
               'native_verified_predictions': 18, 'native_profile': all_rows['fix']['native']['profile'],
               'dispatch': {mode: all_rows['fix'][mode]['dispatch'] for mode in ('native', 'portable')},
               'original_published_and_freeze_pairs_verified': 9, 'new_freezes': 0,
               'cases': all_rows['fix']['portable']['cases'], 'native_cases': all_rows['fix']['native']['cases']}
    (out / 'summary.json').write_text(json.dumps(summary, ensure_ascii=False, indent=2) + '\n')
    print('PASS | 9 published predictions and first freezes verified | 18 portable + 18 native exact predictions')


if __name__ == '__main__':
    main()
