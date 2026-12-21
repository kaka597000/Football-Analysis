"""Export WCPP freezes to separate blind_packet/ and math_packet/ directories.

Use --stage blind first. Give Astra only the blind files until its picks are recorded.
--freeze-dir selects revision 1 by default. A slate pins its own exact revisions.
"""
import argparse
import json
import math
from pathlib import Path
import sys

# analysis_freeze imports storage_lock from the runtime directory.
ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / 'runtime')]
from runtime.research.analysis_freeze import DEFAULT_TRACK, aware, digest, verify
from runtime.research.score_selectivity import SELECTIVE_TIER_POOL

ARMS = ('F_top1_rerank', 'G_top3_matrix_expansion', 'C_Elo', 'E_draw_aware_wdl')
ARM_FIELDS = ('status', 'reason', 'primary', 'top3', 'wdl', 'wdl_probabilities',
              'total_direction', 'signals_used', 'skipped_signals', 'evidence',
              'rerank_applied', 'changed_primary', 'added_scores', 'removed_scores',
              'draw_override_applied', 'changed_alternates')


def read_json(path):
    return json.loads(Path(path).read_text(encoding='utf-8-sig'))


def output_dir(path):
    folder = Path(path).resolve()
    if 'issued-analyses' in (part.casefold() for part in folder.parts):
        raise ValueError('issued-analyses is read-only')
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def load_wcpp(path, expected_sha=None, *, skip_other=False):
    record = verify(read_json(path))
    available = (record['stage'] == 'prematch' and record['track'] == DEFAULT_TRACK
                 and record['payload'].get('status') == 'AVAILABLE')
    if skip_other and not available:
        return None
    if expected_sha is not None and record['record_sha256'] != expected_sha:
        raise ValueError('WCPP reference checksum mismatch')
    scope = {key: record[key] for key in ('match_id', 'stage', 'track')}
    if (not available or record['schema'] != 'WCPP-ISSUED-FREEZE-1'
            or record['fixture']['match_id'] != record['match_id']
            or record['payload']['match_id'] != record['match_id']
            or record['freeze_id'] != f"{digest(scope)[:16]}-v{record['revision']:06d}"):
        raise ValueError('expected an available prematch WCPP freeze with consistent identity')
    return record


def selective_tier(payload):
    return payload.get('match_alerts', {}).get('score_selectivity', {}).get('selective_score_tier')


def blind_packet(record):
    """Construct from scalar identity fields only. Never redact a copy of the payload."""
    fixture = record['fixture']
    packet = {key: fixture[key] for key in ('match_id', 'competition', 'home', 'away', 'kickoff_at')}
    packet.update(wcpp_freeze_id=record['freeze_id'], wcpp_record_sha256=record['record_sha256'])
    if not all(isinstance(v, str) and v.strip() for v in packet.values()):
        raise ValueError('invalid blind identity')
    aware(packet['kickoff_at'])
    return packet


def _arm_summary(arm):
    summary = {k: v for k, v in arm.items() if k in ARM_FIELDS}
    evidence = arm.get('evidence') or {}
    source = evidence.get('source')
    if isinstance(source, dict) and 'results' in source:
        # Keep Elo ratings and sample counts without copying the entire match history.
        summary['evidence'] = dict(evidence, source={k: v for k, v in source.items() if k != 'results'})
    return summary


def math_packet(record):
    p = record['payload']
    matrix = p['matrix']
    if not matrix or not matrix[0] or any(len(row) != len(matrix[0]) for row in matrix):
        raise ValueError('empty or ragged score matrix')
    cells = [(h, a, prob) for h, row in enumerate(matrix) for a, prob in enumerate(row)]
    if (any(type(v) not in (int, float) or not 0 <= v <= 1 for _, _, v in cells)
            or not math.isclose(math.fsum(v for _, _, v in cells), 1, abs_tol=1e-8)):
        raise ValueError('invalid score probability mass')
    top = sorted(cells, key=lambda cell: -cell[2])[:10]
    totals = {str(i) if i < 7 else '7+': math.fsum(v for h, a, v in cells if min(h + a, 7) == i)
              for i in range(8)}
    alerts = p.get('match_alerts', {})
    arms = p.get('candidate_arms', {}).get('arms', {})
    return {
        **blind_packet(record),
        **{k: p.get(k) for k in ('primary', 'top3', 'wdl', 'wdl_probabilities', 'implied_means',
                                 'full_win_total', 'market_movement', 'market_quality_tier')},
        'top10': [{'score': f'{h}-{a}', 'probability': v} for h, a, v in top],
        'total_goals': totals,
        'match_alerts': {k: alerts.get(k) for k in ('score_selectivity', 'high_scoring_alert', 'upset_alert')},
        'candidate_arms': {name: _arm_summary(arms[name]) for name in ARMS if name in arms},
    }


def sources(args):
    if args.freeze_path:
        yield load_wcpp(args.freeze_path)
    elif args.slate:
        base = args.slate.resolve().parent
        if base.name == 'slates' and base.parent.name == 'forecasts':
            base = base.parent.parent
        for item in read_json(args.slate)['matches']:
            if item.get('status', 'AVAILABLE') != 'AVAILABLE':
                continue
            path = base / item['freeze_path']
            if args.freeze_dir:
                path = args.freeze_dir / path.parent.name / path.name
            record = load_wcpp(path, item['record_sha256'])
            if any(record[k] != item[k] for k in ('match_id', 'freeze_id', 'record_sha256')):
                raise ValueError('slate reference mismatch')
            yield record
    else:
        paths = sorted(args.freeze_dir.glob(f'*/{args.revision:06d}.json'))
        if not paths:
            raise ValueError('no freezes for the requested revision')
        for path in paths:
            record = load_wcpp(path, skip_other=True)
            if record is not None:
                if record['revision'] != args.revision:
                    raise ValueError('freeze revision mismatch')
                yield record


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--freeze-path', type=Path)
    parser.add_argument('--freeze-dir', type=Path)
    parser.add_argument('--slate', type=Path, help='forecasts/slates/*.json, optionally with --freeze-dir')
    parser.add_argument('--revision', type=int, help='directory only, default 1')
    parser.add_argument('--selective-only', action='store_true')
    parser.add_argument('--stage', choices=('blind', 'math', 'both'), default='both')
    parser.add_argument('--format', choices=('json', 'markdown', 'both'), default='json')
    parser.add_argument('--output-dir', type=Path, required=True)
    args = parser.parse_args(argv)
    if bool(args.freeze_path) == bool(args.freeze_dir or args.slate):
        parser.error('choose --freeze-path or --freeze-dir / --slate')
    if args.revision is not None and (args.revision < 1 or args.slate or args.freeze_path):
        parser.error('--revision requires --freeze-dir alone and a positive revision')
    args.revision = args.revision or 1
    for record in sources(args):
        if args.selective_only and selective_tier(record['payload']) != SELECTIVE_TIER_POOL:
            continue
        for stage, build in [('blind', blind_packet), ('math', math_packet)]:
            if args.stage not in (stage, 'both'):
                continue
            folder = output_dir(args.output_dir / f'{stage}_packet')
            if folder != args.output_dir.resolve() / f'{stage}_packet':
                raise ValueError('packet directory must not be redirected')
            body = json.dumps(build(record), ensure_ascii=False, indent=2, allow_nan=False)
            stem = folder / record['freeze_id']
            if args.format in ('json', 'both'):
                with stem.with_suffix('.json').open('x', encoding='utf-8') as handle:
                    handle.write(body + '\n')
            if args.format in ('markdown', 'both'):
                with stem.with_suffix('.md').open('x', encoding='utf-8') as handle:
                    handle.write(f'# {stage}_packet\n\n~~~json\n{body}\n~~~\n')


if __name__ == '__main__':
    main()
