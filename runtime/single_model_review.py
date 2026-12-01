"""Single-model freeze readback, TOP3-selection verification, and bucketed review CLI.

Evaluates verified WCPP-SHARP-KERNEL-1 prematch freezes against settled 90-minute
regulation results with strict formal KPI gating and dual denominators:
- Strict formal KPI gate: only ``formal_kpi_eligible is True`` with authentic
  bookmaker quote timestamps enter formal KPI numerators/denominators; non-formal
  and ESPN capture-time proxy records are isolated in ``informal_research``.
- TOP3 mode scores the actual displayed recommendation (never substituting the
  underlying model's primary when they differ), resolves underlying ESPN fixture IDs
  for ``--fetch-espn``, and respects latest-revision revocations cleanly.
- Core KPIs: Top1 exact score, Top3 score, WDL, and actual-line Asian total strict
  full-win rate ``win / (total - push)`` with full 5-way settlement counts.
- Buckets: ``in_primary_scope``, ``calibration_domain``, ``market_quality_tier``,
  ``match_alerts`` (``high_scoring_alert`` and ``upset_alert``), ``competition``,
  and ``formal_kpi_eligibility``.

Legacy dual-model freezes (``current-test-pair`` / ``current_model`` / ``test_model``)
are explicitly refused on main with a pointer to git tag ``archive/pre-single-model-cleanup``.
"""
import argparse
import copy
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
        _select_records,
        archive_review_report,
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
        _select_records,
        archive_review_report,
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
WDL_ALIASES = {
    'home': 'home',
    'draw': 'draw',
    'away': 'away',
    '主胜': 'home',
    '平局': 'draw',
    '客胜': 'away',
}
TOTAL_DIR_ALIASES = {
    'over': 'over',
    'under': 'under',
    '大': 'over',
    '小': 'under',
}


def _normalize_wdl(value):
    if not isinstance(value, str):
        return None
    return WDL_ALIASES.get(value.strip().casefold(), WDL_ALIASES.get(value.strip()))


def _normalize_total_dir(value):
    if not isinstance(value, str):
        return None
    return TOTAL_DIR_ALIASES.get(value.strip().casefold(), TOTAL_DIR_ALIASES.get(value.strip()))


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


def _build_top3_eval_record(pick, model_rec, *, selection_rec, comp_rec=None):
    """Build an in-memory evaluation record honoring the actual displayed TOP3 pick."""
    eval_rec = copy.deepcopy(model_rec)
    payload = eval_rec.setdefault('payload', {})
    underlying_primary = payload.get('primary')
    payload['underlying_model_primary'] = underlying_primary

    comp_payload = (comp_rec or {}).get('payload') or {}
    displayed_primary = pick.get('primary') if pick.get('primary') is not None else comp_payload.get('primary')
    if displayed_primary is not None:
        payload['primary'] = displayed_primary

    displayed_top3 = pick.get('top3') or pick.get('displayed_top3') or comp_payload.get('top3')
    if isinstance(displayed_top3, list) and displayed_top3:
        payload['top3'] = list(displayed_top3)
        payload['decoupled_top3'] = list(displayed_top3)
    elif displayed_primary is not None and displayed_primary != underlying_primary:
        existing_top3 = list(payload.get('decoupled_top3') or payload.get('top3') or [])
        rebuilt = [displayed_primary, *[s for s in existing_top3 if s != displayed_primary][:2]]
        payload['top3'] = rebuilt
        payload['decoupled_top3'] = rebuilt

    displayed_wdl = _normalize_wdl(pick.get('wdl')) or _normalize_wdl(comp_payload.get('wdl'))
    if displayed_wdl is not None:
        payload['wdl'] = displayed_wdl

    displayed_line = pick.get('total_line') if pick.get('total_line') is not None else comp_payload.get('total_line')
    displayed_dir = (
        _normalize_total_dir(pick.get('total_direction'))
        or _normalize_total_dir(comp_payload.get('total_direction'))
    )
    if displayed_line is not None or displayed_dir is not None:
        fwt = dict(payload.get('full_win_total') or {})
        if displayed_line is not None:
            fwt['line'] = displayed_line
        if displayed_dir is not None:
            fwt['strict_full_win_direction'] = displayed_dir
        payload['full_win_total'] = fwt

    # Propagate formal_kpi_eligible conservatively across selection, comprehensive, and model freezes.
    sel_audit = selection_rec.get('selection_audit') or {}
    comp_audit = (comp_rec or {}).get('selection_audit') or {}
    if (sel_audit.get('formal_kpi_eligible') is False
            or comp_audit.get('formal_kpi_eligible') is False
            or comp_payload.get('formal_kpi_eligible') is False
            or payload.get('formal_kpi_eligible') is not True):
        payload['formal_kpi_eligible'] = False

    return eval_rec


def resolve_top3_eval_records(freeze_root, *, revision_policy='first'):
    """Resolve active TOP3 picks per revision policy, honoring revocations and displayed picks."""
    selection_items = iter_freeze_records(freeze_root, stage='prematch', track='top3-selection')
    selected_slates = _select_records(selection_items, revision_policy=revision_policy)

    # Identify matches present in earlier revisions of a slate that were revoked in the chosen latest revision.
    selected_by_slate = {rec['match_id']: rec for rec in selected_slates}
    selected_pick_ids = {
        pick['match_id']
        for rec in selected_slates
        for pick in ((rec.get('payload') or {}).get('top3') or [])
        if isinstance(pick, dict) and pick.get('match_id')
    }
    revoked_ids = set()
    for item in selection_items:
        rec = item['record']
        slate_id = rec['match_id']
        chosen = selected_by_slate.get(slate_id)
        if chosen is not None and rec.get('revision', 0) < chosen.get('revision', 0):
            for pick in (rec.get('payload') or {}).get('top3') or []:
                mid = pick.get('match_id') if isinstance(pick, dict) else None
                if mid and mid not in selected_pick_ids:
                    revoked_ids.add(mid)

    resolved_records = []
    seen_match_ids = set()
    for rec in selected_slates:
        for pick in (rec.get('payload') or {}).get('top3') or []:
            comp_rec = None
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
            resolved_records.append(
                _build_top3_eval_record(pick, model_rec, selection_rec=rec, comp_rec=comp_rec)
            )
    return resolved_records, sorted(revoked_ids)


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
    """Evaluate verified single-model top3-selection freezes using actual displayed picks."""
    normalized = _normalize_results_input(results)
    resolved_records, revoked_ids = resolve_top3_eval_records(
        freeze_root,
        revision_policy=revision_policy,
    )
    report = evaluate_records(
        resolved_records,
        normalized,
        freeze_root=freeze_root,
        stage='prematch',
        track='top3-selection',
        revision_policy=revision_policy,
        revoked_match_ids=revoked_ids,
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
    parser.add_argument('--archive-data-repo', default=None,
                        help='Auto-archive review JSON+MD to Football-Analysis-Data, commit --only, and push')
    parser.add_argument('--review-id', default=None, help='Filename stem when archiving review to data repo')
    parser.add_argument('--no-push', action='store_true', help='Commit archived review locally without git push')
    args = parser.parse_args(argv)

    results = {}
    if args.mode == 'top3':
        if args.fetch_espn:
            resolved, _ = resolve_top3_eval_records(
                args.freeze_root,
                revision_policy=args.revision_policy,
            )
            results.update(fetch_espn_results(resolved))
        if args.results:
            results.update(load_results(args.results))
        report = review_top3_selections(
            args.freeze_root,
            results,
            revision_policy=args.revision_policy,
        )
    else:
        if args.fetch_espn:
            verified = iter_freeze_records(args.freeze_root, stage=args.stage, track=args.track)
            selected = _select_records(verified, revision_policy=args.revision_policy)
            results.update(fetch_espn_results(selected))
        if args.results:
            results.update(load_results(args.results))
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
    if args.archive_data_repo:
        receipt = archive_review_report(
            report,
            args.archive_data_repo,
            review_id=args.review_id,
            commit=True,
            push=not args.no_push,
        )
        print(json.dumps({'overall': report['overall'], 'archive_receipt': receipt}, ensure_ascii=False, indent=2))
        return 0
    print(json.dumps(report['overall'], ensure_ascii=False, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
