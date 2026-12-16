"""Single-model active prediction and durable publication CLI (WCPP-SHARP-KERNEL-1)."""
import argparse
import json
import math
import sys
from pathlib import Path

try:
    from runtime.prediction_engine import (
        ROOT,
        file_sha256,
        object_sha256,
        predict,
        predict_match,
        source_identity,
    )
    from runtime.prediction_service import run
    from runtime.publication import publish
    from runtime.research.candidate_arms import (
        ARM_IDS, DRAW_AWARE_ARM, RETIRED_SHADOW_ARMS, TOP1_RERANK_ARM, TOP3_EXPANSION_ARM,
    )
except ModuleNotFoundError:
    from prediction_engine import (
        ROOT,
        file_sha256,
        object_sha256,
        predict,
        predict_match,
        source_identity,
    )
    from prediction_service import run
    from publication import publish
    from research.candidate_arms import (
        ARM_IDS, DRAW_AWARE_ARM, RETIRED_SHADOW_ARMS, TOP1_RERANK_ARM, TOP3_EXPANSION_ARM,
    )


_CHANGE_FLAGS = {
    TOP1_RERANK_ARM: 'changed_primary',
    TOP3_EXPANSION_ARM: 'changed_alternates',
    DRAW_AWARE_ARM: 'draw_override_applied',
}


def build_shadow_arm_summary(output, *, candidate_data_root_provided=None):
    """Extract terminal diagnostics only. Historical publications lack CLI flag provenance."""
    panel = output.get('candidate_arms') or {}
    arms = panel.get('arms') or {}
    rows = {}
    for name in ARM_IDS:
        if name in RETIRED_SHADOW_ARMS:
            continue
        arm = arms.get(name) or {}
        row = {'status': arm.get('status') or 'UNAVAILABLE'}
        if arm.get('signals_used'):
            row['signals_used'] = list(arm['signals_used'])
        if row['status'] != 'AVAILABLE':
            row['reason'] = arm.get('reason') or panel.get('reason') or 'MISSING_ARM_RESULT'
        # On fallback the per-market reasons survive only in the evidence.
        skipped = arm.get('skipped_signals') or (arm.get('evidence') or {}).get('skipped_signals')
        if skipped:
            row['skipped_signals'] = dict(skipped)
        if name in _CHANGE_FLAGS:
            flag = _CHANGE_FLAGS[name]
            row[flag] = arm.get(flag)
        rows[name] = row
    alerts = output.get('match_alerts') if isinstance(output.get('match_alerts'), dict) else {}
    ss = alerts.get('score_selectivity') if isinstance(alerts.get('score_selectivity'), dict) else {}
    if ss.get('status') == 'AVAILABLE':
        selectivity_summary = {
            'status': 'AVAILABLE',
            'tier': ss.get('selective_score_tier') or 'UNAVAILABLE',
            'entropy': ss.get('matrix_shannon_entropy'),
            'top3_cum_prob': ss.get('top3_cumulative_prob'),
            'total_goals_std': ss.get('total_goals_std'),
            'regime': ss.get('score_regime'),
            'reasons': list(ss.get('reasons') or ()),
        }
    else:
        selectivity_summary = {
            'status': 'UNAVAILABLE',
            'tier': 'UNAVAILABLE',
            'reason': ss.get('reason') or 'MISSING_SCORE_SELECTIVITY',
            'reasons': list(ss.get('reasons') or ()),
        }
    return {
        'match_id': output.get('match_id'),
        'market_quality_tier': output.get('market_quality_tier'),
        'candidate_data_root_provided': candidate_data_root_provided,
        'arms': rows,
        'score_selectivity': selectivity_summary,
    }


def format_shadow_arm_summary(summary):
    """Format only the selected fields, never raw captures or archive paths."""
    provided = summary['candidate_data_root_provided']
    lines = [
        f"[shadow arms] match_id={summary['match_id']} market_quality_tier={summary['market_quality_tier']}",
        f"candidate_data_root_provided={'unknown' if provided is None else provided}",
    ]
    if provided is False:
        lines.append('[WARN] --candidate-data-root not provided; archived score_market_captures '
                     'and C_Elo history were not attached')
    for name, row in summary['arms'].items():
        fields = [name, f"status={row['status']}"]
        if 'signals_used' in row:
            fields.append('signals_used=' + ','.join(row['signals_used']))
        if 'reason' in row:
            fields.append(f"reason={row['reason']}")
        if 'skipped_signals' in row:
            fields.append('skipped_signals=' + ','.join(
                f'{key}:{value}' for key, value in sorted(row['skipped_signals'].items())))
        flag = _CHANGE_FLAGS.get(name)
        if flag:
            fields.append(f"{flag}={row[flag] if row[flag] is not None else 'N/A'}")
        lines.append(' '.join(fields))
    sel = summary.get('score_selectivity') or {}
    if sel.get('status') == 'AVAILABLE':
        def _fmt_num(val):
            return f'{val:.4f}' if type(val) in (int, float) and math.isfinite(val) else 'N/A'

        ent = _fmt_num(sel.get('entropy'))
        top3p = _fmt_num(sel.get('top3_cum_prob'))
        std = _fmt_num(sel.get('total_goals_std'))
        reasons = ','.join(sel.get('reasons') or ()) or 'none'
        lines.append(
            f"[score selectivity] tier={sel.get('tier', 'UNAVAILABLE')} entropy={ent} "
            f"top3_cum_prob={top3p} total_goals_std={std} regime={sel.get('regime') or 'N/A'} reasons={reasons}"
        )
    else:
        reason = sel.get('reason') or 'MISSING_SCORE_SELECTIVITY'
        lines.append(f"[score selectivity] tier=UNAVAILABLE reason={reason}")
    return '\n'.join(lines)


def main():
    p = argparse.ArgumentParser(description='Run WCPP-SHARP-KERNEL-1 prediction and append-only freeze.')
    p.add_argument('fixture', nargs='?')
    p.add_argument('--out', required=True)
    p.add_argument('--freeze-root', default='/workspace/WCPP/forecasts/issued-analyses')
    p.add_argument('--candidate-data-root', type=Path,
                   help='Read optional shadow market and Elo receipts from this local data archive at the fixture cutoff')
    p.add_argument('--stage', choices=['prematch', 'live'], default='prematch')
    p.add_argument(
        '--resume-publication',
        action='store_true',
        help='Resume OUT.publication.json without re-running inference or creating another freeze',
    )
    a = p.parse_args()
    if a.resume_publication:
        # publish returns the verified content delivered to a.out, including on resume.
        published = publish(None, None, out=a.out, freeze_root=a.freeze_root, resume=True)
        print(format_shadow_arm_summary(build_shadow_arm_summary(published)), file=sys.stderr)
        print(a.out)
        return
    if a.stage != 'prematch':
        p.error('live numerical inference is not supported; prematch quotes are required')
    if not a.fixture:
        p.error('fixture is required unless resuming publication')
    fixture = json.loads(Path(a.fixture).read_text(encoding='utf-8'))
    if Path(a.out).exists():
        raise FileExistsError(a.out)
    if a.candidate_data_root is not None:
        if not a.candidate_data_root.is_dir():
            p.error('--candidate-data-root must be a local directory')
        try:
            from runtime.research.candidate_archive_inputs import prepare_candidate_fixture
        except ModuleNotFoundError:
            from research.candidate_archive_inputs import prepare_candidate_fixture
        fixture = prepare_candidate_fixture(fixture, a.candidate_data_root)
    output = run(fixture)
    publish(output, fixture, out=a.out, freeze_root=a.freeze_root, stage=a.stage)
    summary = build_shadow_arm_summary(output, candidate_data_root_provided=a.candidate_data_root is not None)
    print(format_shadow_arm_summary(summary), file=sys.stderr)
    print(a.out)


if __name__ == '__main__':
    main()
