"""Run each suite in a separate interpreter to avoid same-name module collisions."""
import argparse
import os
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
SUITES = sorted({
    p.parent.relative_to(ROOT).as_posix()
    for p in (ROOT / 'runtime').rglob('test_*.py')
})
PORTABLE_MODULES = [
    'test_sharp_consensus_kernel',
    'test_competition_scope',
    'test_market_alias_candidates',
    'test_publication_recovery',
    'test_refactor_contracts',
    'test_review_contracts',
    'test_dual_review_ledgers',
    'test_candidate_publication',
    'automation.test_extra_market_snapshot',
    'automation.test_market_bridge',
    'research.test_match_alerts',
    'research.test_alert_aware_top3',
    'research.test_candidate_arms',
    'research.test_candidate_arm_review',
    'research.test_candidate_elo',
    'research.test_candidate_market_features',
    'research.test_candidate_feature_coverage',
    'research.test_candidate_history',
    'research.test_score_market_features',
    'research.test_top1_rerank',
    'research.test_top3_matrix_expansion',
    'research.test_upset_alert_calibration',
    'research.test_review_evidence_dimensions',
    'research.test_published_freeze_reference',
    'research.test_first_display_evidence',
    'research.test_review_market_diagnostics',
    'research.test_selected_three_ledger',
    'test_single_model_review',
]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--layer', choices=['all', 'portable'], default='all')
    args = parser.parse_args()
    env = dict(
        os.environ,
        OPENBLAS_NUM_THREADS='1',
        OMP_NUM_THREADS='1',
        PYTHONPATH=os.pathsep.join((str(ROOT), str(ROOT / 'runtime'))),
    )
    failures = []
    suites = ['runtime'] if args.layer == 'portable' else SUITES
    for suite in suites:
        print('Testing ' + suite, flush=True)
        modules = (
            PORTABLE_MODULES
            if args.layer == 'portable'
            else sorted(p.stem for p in (ROOT / suite).glob('test_*.py'))
        )
        result = subprocess.run(
            [sys.executable, '-m', 'unittest', '-v', *modules],
            cwd=ROOT / suite,
            env=env,
        )
        if result.returncode:
            failures.append(suite)
    print('Failed suites: ' + (', '.join(failures) if failures else 'none'), flush=True)
    return bool(failures)


if __name__ == '__main__':
    raise SystemExit(main())
