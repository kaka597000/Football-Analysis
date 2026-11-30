"""Single-model freeze readback, TOP3-selection verification, and bucketed review CLI.

Evaluates verified WCPP-SHARP-KERNEL-1 prematch freezes against settled 90-minute
regulation results on the full denominator without mixing bucket populations:
- Core KPIs: Top1 exact score, Top3 score, WDL, and actual-line Asian total strict
  full-win rate ``win / (total - push)`` with full 5-way settlement counts.
- Buckets: ``in_primary_scope``, ``calibration_domain``, ``market_quality_tier``,
  ``match_alerts`` (``high_scoring_alert`` and ``upset_alert``), and ``competition``.

Legacy dual-model freezes (``current-test-pair`` / ``current_model`` / ``test_model``)
are explicitly refused on main with a pointer to git tag ``archive/pre-single-model-cleanup``.
"""
import argparse
import json
from pathlib import Path
import sys

RUNTIME_DIR = Path(__file__).resolve().parent
ROOT_DIR = RUNTIME_DIR.parent
for _p in (str(ROOT_DIR), str(RUNTIME_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

try:
    from runtime.research.analysis_freeze import DEFAULT_TRACK, LEGACY_ARCHIVE_TAG, verify
    from runtime.research.freeze_archive_review import (
        evaluate_freezes,
        evaluate_records,
        fetch_espn_results,
        iter_freeze_records,
        load_results,
        normalize_result,
        render_markdown,
        settle_asian_total,
    )
except ModuleNotFoundError:
    from research.analysis_freeze import DEFAULT_TRACK, LEGACY_ARCHIVE_TAG, verify
    from research.freeze_archive_review import (
        evaluate_freezes,
        evaluate_records,
        fetch_espn_results,
        iter_freeze_records,
        load_results,
        normalize_result,
        render_markdown,
        settle_asian_total,
    )

VERSION = 'WCPP-SINGLE-MODEL-REVIEW-1'


def _normalize_results_input(results):
    if isinstance(results, (str, Path)):
        return load_results(results)
    if isinstance(results, list):
        out = {}
        for entry in results:
            norm = normalize_result(entry)
            if norm is not None:
                out[norm['match_id']] = norm
        return out
    if isinstance(results, dict):
        out = {}
        for key, val in results.items():
            if isinstance(val, dict):
                item = dict(val)
                item.setdefault('match_id', key)
                norm = normalize_result(item)
                if norm is not None:
                    out[norm['match_id']] = norm
        return out
    raise ValueError('results must be a path, list, or match_id mapping')


def _resolve_single_model_reference(ref):
    if not isinstance(ref, dict) or not ref.get('path') or not ref.get('sha256'):
        raise ValueError('complete freeze reference (path, sha256) required')
    record = verify(json.loads(Path(ref['path']).read_text(encoding='utf-8')))
    if record['record_sha256'] != ref['sha256']:
        raise ValueError('referenced freeze checksum mismatch')
    if record.get('track') == 'current-test-pair':
        raise ValueError(
            'Legacy dual-model freeze cannot be reviewed on main; '
            f'checkout git tag {LEGACY_ARCHIVE_TAG} to replay historical dual-model freezes.'
        )
    return record


def review_records(records, results, *, stage='prematch', track=DEFAULT_TRACK):
    """Evaluate an in-memory list of verified single-model freeze records."""
    normalized = _normalize_results_input(results)
    report = evaluate_records(records, normalized, stage=stage, track=track)
    report['review_version'] = VERSION
    return report


def review_batch(
    freeze_root,
    results,
    *,
    stage='prematch',
    track=DEFAULT_TRACK,
    revision_policy='first',
):
    """Evaluate all verified single-model freezes under freeze_root with bucketed KPIs."""
    normalized = _normalize_results_input(results)
    report = evaluate_freezes(
        freeze_root,
        normalized,
        stage=stage,
        track=track,
        revision_policy=revision_policy,
    )
    report['review_version'] = VERSION
    report['mode'] = 'batch'
    return report


def review_top3_selections(freeze_root, results, *, revision_policy='first'):
    """Evaluate verified single-model top3-selection freezes by resolving referenced kernel freezes."""
    normalized = _normalize_results_input(results)
    selection_items = iter_freeze_records(freeze_root, stage='prematch', track='top3-selection')
    resolved_records = []
    seen_match_ids = set()

    for item in selection_items:
        rec = item['record']
        if revision_policy == 'first' and rec.get('evaluation_slot') != 'FIRST_PREMATCH':
            continue
        for pick in (rec.get('payload') or {}).get('top3') or []:
            single_ref = pick.get('single_model_reference') or pick.get('model_reference')
            if single_ref is not None:
                model_rec = _resolve_single_model_reference(single_ref)
            elif pick.get('comprehensive_reference') is not None:
                comp_rec = _resolve_single_model_reference(pick['comprehensive_reference'])
                comp_payload = comp_rec.get('payload') or {}
                inner_ref = comp_payload.get('single_model_reference') or comp_payload.get('model_reference')
                if inner_ref is None:
                    raise ValueError(
                        'TOP3 selection references legacy dual-model comprehensive freeze; '
                        f'checkout git tag {LEGACY_ARCHIVE_TAG} for legacy dual-model replay.'
                    )
                model_rec = _resolve_single_model_reference(inner_ref)
            else:
                raise ValueError('TOP3 item missing single_model_reference or comprehensive_reference')
            if model_rec['match_id'] in seen_match_ids:
                continue
            seen_match_ids.add(model_rec['match_id'])
            resolved_records.append(model_rec)

    report = evaluate_records(
        resolved_records,
        normalized,
        freeze_root=freeze_root,
        stage='prematch',
        track='top3-selection',
        revision_policy=revision_policy,
    )
    report['review_version'] = VERSION
    report['mode'] = 'top3'
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--freeze-root', required=True, help='Issued-analyses freeze root directory')
    parser.add_argument('--mode', choices=['batch', 'top3'], default='batch')
    parser.add_argument('--track', default=DEFAULT_TRACK)
    parser.add_argument('--stage', default='prematch')
    parser.add_argument('--revision-policy', choices=['first', 'latest'], default='first')
    parser.add_argument('--results', default=None, help='Settled regulation-90 results JSON or JSONL file')
    parser.add_argument('--fetch-espn', action='store_true', help='Fetch settled regulation-90 scores from ESPN')
    parser.add_argument('--out', default=None, help='Optional output JSON report path')
    parser.add_argument('--markdown-out', default=None, help='Optional output Markdown report path')
    args = parser.parse_args(argv)

    results = {}
    if args.fetch_espn:
        target_track = 'top3-selection' if args.mode == 'top3' else args.track
        verified = iter_freeze_records(args.freeze_root, stage=args.stage, track=target_track)
        results.update(fetch_espn_results(verified))
    if args.results:
        results.update(load_results(args.results))

    if args.mode == 'top3':
        report = review_top3_selections(
            args.freeze_root,
            results,
            revision_policy=args.revision_policy,
        )
    else:
        report = review_batch(
            args.freeze_root,
            results,
            stage=args.stage,
            track=args.track,
            revision_policy=args.revision_policy,
        )

    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    if args.markdown_out:
        md_path = Path(args.markdown_out)
        md_path.parent.mkdir(parents=True, exist_ok=True)
        md_path.write_text(render_markdown(report), encoding='utf-8')
    print(json.dumps(report['overall'], ensure_ascii=False, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
