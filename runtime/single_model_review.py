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
    from runtime.research.analysis_freeze import DEFAULT_TRACK, LEGACY_ARCHIVE_TAG, aware, verify
    from runtime.research.freeze_archive_review import (
        ABSTAIN_MARKERS,
        CertifiedResultMap,
        _canonical_score,
        _select_records,
        archive_review_report,
        certify_result,
        collect_certified_results,
        evaluate_freezes,
        evaluate_records,
        extract_explicit_top3,
        fetch_espn_results,
        iter_freeze_records,
        load_results,
        normalize_and_validate_top3,
        normalize_result,
        render_markdown,
        resolve_authoritative_score_picks,
        settle_asian_total,
    )
    from runtime.research.score_distribution_audit import resolve_top3_item_references, validate_displayed_top3
except ModuleNotFoundError:
    from research.analysis_freeze import DEFAULT_TRACK, LEGACY_ARCHIVE_TAG, aware, verify
    from research.freeze_archive_review import (
        ABSTAIN_MARKERS,
        CertifiedResultMap,
        _canonical_score,
        _select_records,
        archive_review_report,
        certify_result,
        collect_certified_results,
        evaluate_freezes,
        evaluate_records,
        extract_explicit_top3,
        fetch_espn_results,
        iter_freeze_records,
        load_results,
        normalize_and_validate_top3,
        normalize_result,
        render_markdown,
        resolve_authoritative_score_picks,
        settle_asian_total,
    )
    from research.score_distribution_audit import resolve_top3_item_references, validate_displayed_top3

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
    if isinstance(results, CertifiedResultMap):
        return CertifiedResultMap(results, non_settleable=results.non_settleable)
    if isinstance(results, (str, Path)):
        return load_results(results)
    if isinstance(results, list):
        return collect_certified_results(results)
    if isinstance(results, dict):
        entries = []
        for key, val in results.items():
            if isinstance(val, dict):
                item = dict(val)
                item.setdefault('match_id', key)
                entries.append(item)
        return collect_certified_results(entries)
    raise ValueError('results must be a path, list, or match_id mapping')


def _is_non_recommendation(value):
    if value is None:
        return True
    if isinstance(value, str) and value.strip().casefold() in ABSTAIN_MARKERS:
        return True
    return False


def _resolve_displayed_field(pick, comp_payload, key):
    """Return (present, value) checking pick first, then comprehensive payload."""
    if key in pick:
        return True, pick[key]
    if key in comp_payload:
        return True, comp_payload[key]
    return False, None


def _has_explicit_formal_veto(obj):
    return isinstance(obj, dict) and 'formal_kpi_eligible' in obj and obj.get('formal_kpi_eligible') is not True


def _extract_container_displayed_top3(container, *, context, require_explicit_display_key=False):
    """Extract displayed top3 from a container (supporting displayed_output, top3, displayed_top3).

    When ``require_explicit_display_key=True`` (used for underlying model payloads), ONLY
    explicit display metadata (``displayed_output`` or ``displayed_top3``) counts as display
    evidence — raw model ``top3`` / ``decoupled_top3`` never backfills a primary-only selection.
    """
    if not isinstance(container, dict):
        return False, None
    disp = container.get('displayed_output')
    if isinstance(disp, dict):
        present, raw = extract_explicit_top3(disp, context=f'{context}.displayed_output')
        if present:
            return True, raw
    if require_explicit_display_key:
        if 'displayed_top3' in container:
            return True, container['displayed_top3']
        return False, None
    return extract_explicit_top3(container, context=context)


def _resolve_displayed_primary(pick, comp_payload):
    for container in (pick, comp_payload):
        if not isinstance(container, dict):
            continue
        disp = container.get('displayed_output')
        if isinstance(disp, dict) and 'primary' in disp:
            return True, disp['primary']
        if 'primary' in container:
            return True, container['primary']
    return False, None


def _build_top3_eval_record(pick, model_rec, *, selection_rec, comp_rec=None):
    """Build an in-memory evaluation record honoring the actual displayed TOP3 pick.

    Strictly separates underlying model output from actual displayed output:
    - Reuses centralized displayed-top3 extraction (including comprehensive ``displayed_top3`` alias).
    - Never lets a stale ``displayed_top3`` copied from the underlying model shadow new picks.
    - Explicit non-recommendation markers (观望 / 弃权 / abstain / observe / pass / null)
      strictly clear that market and NEVER fall back to the underlying model.
    - When only ``primary`` is displayed without two-backup display evidence, scores ``primary``
      independently without fabricating backups from the model — regardless of whether
      ``displayed_primary`` happens to equal the underlying model's primary — and preserves
      independent WDL / totals.
    - Enforces valid-top3 invariants (3 mutually distinct valid scores containing primary).
    - Batch/selection-level ``formal_kpi_eligible != True`` cascades down to veto all child items.
    """
    eval_rec = copy.deepcopy(model_rec)
    model_payload = copy.deepcopy(model_rec.get('payload') or {})
    payload = eval_rec.setdefault('payload', {})
    model_picks = resolve_authoritative_score_picks(model_payload)
    underlying_primary = model_picks['primary']
    payload['underlying_model_primary'] = underlying_primary
    payload['model_output'] = {
        'primary': underlying_primary,
        'top3': list(model_picks['top3']),
        'consensus_top3': list(model_picks['consensus_top3']),
        'wdl': model_payload.get('wdl'),
        'full_win_total': copy.deepcopy(model_payload.get('full_win_total')),
    }

    comp_payload = (comp_rec or {}).get('payload') or {}
    for submitted in (pick, comp_payload, model_payload):
        validate_displayed_top3(submitted)

    # Clear stale copied score fields so legacy model fields can NEVER shadow displayed picks.
    for stale_key in ('displayed_output', 'displayed_top3', 'top3', 'decoupled_top3', 'consensus_top3'):
        payload.pop(stale_key, None)

    # 1. Resolve displayed primary and displayed top3 centrally
    primary_present, raw_primary = _resolve_displayed_primary(pick, comp_payload)
    if primary_present:
        displayed_primary = None if _is_non_recommendation(raw_primary) else _canonical_score(raw_primary, context='displayed.primary')
    elif comp_rec is None:
        displayed_primary = underlying_primary
    else:
        displayed_primary = None

    pick_top3_present, pick_raw_top3 = _extract_container_displayed_top3(pick, context='TOP3 pick')
    comp_top3_present, comp_raw_top3 = _extract_container_displayed_top3(comp_payload, context='comprehensive payload')
    model_disp_present, model_disp_raw_top3 = _extract_container_displayed_top3(
        model_payload, context='model payload', require_explicit_display_key=True,
    )

    if pick_top3_present:
        displayed_top3 = normalize_and_validate_top3(
            pick_raw_top3, primary=displayed_primary, context='TOP3 pick',
        )
        displayed_cons_top3 = list(displayed_top3)
    elif comp_top3_present:
        displayed_top3 = normalize_and_validate_top3(
            comp_raw_top3, primary=displayed_primary, context='comprehensive payload',
        )
        displayed_cons_top3 = list(displayed_top3)
    elif displayed_primary is None:
        displayed_top3 = []
        displayed_cons_top3 = []
    elif comp_rec is None and model_disp_present:
        displayed_top3 = normalize_and_validate_top3(
            model_disp_raw_top3, primary=displayed_primary, context='model displayed metadata',
        )
        displayed_cons_top3 = list(displayed_top3)
    else:
        # Primary-only selection without two-backup display evidence in the selection,
        # comprehensive record, or explicit model display metadata:
        # score primary independently, NEVER backfill backups from the underlying model
        # (even when displayed_primary happens to equal underlying_primary).
        displayed_top3 = []
        displayed_cons_top3 = []

    payload['displayed_output'] = {
        'primary': displayed_primary,
        'top3': list(displayed_top3),
        'consensus_top3': list(displayed_cons_top3),
    }
    payload['primary'] = displayed_primary
    payload['top3'] = list(displayed_top3)
    payload['decoupled_top3'] = list(displayed_top3)
    payload['consensus_top3'] = list(displayed_cons_top3)

    # 2. WDL — explicit 观望/abstain/null strictly clears WDL (never falls back to underlying model)
    wdl_present, raw_wdl = _resolve_displayed_field(pick, comp_payload, 'wdl')
    if wdl_present:
        if _is_non_recommendation(raw_wdl):
            payload['wdl'] = None
        else:
            payload['wdl'] = _normalize_wdl(raw_wdl)

    # 3. Asian Total — explicit 观望/abstain/null strictly clears total direction (never inherits underlying)
    line_present, raw_line = _resolve_displayed_field(pick, comp_payload, 'total_line')
    dir_present, raw_dir = _resolve_displayed_field(pick, comp_payload, 'total_direction')
    if line_present or dir_present:
        fwt = dict(payload.get('full_win_total') or {})
        if line_present:
            if _is_non_recommendation(raw_line):
                fwt['line'] = None
                fwt['strict_full_win_direction'] = None
            else:
                fwt['line'] = raw_line
        if dir_present:
            if _is_non_recommendation(raw_dir):
                fwt['strict_full_win_direction'] = None
            else:
                fwt['strict_full_win_direction'] = _normalize_total_dir(raw_dir)
        payload['full_win_total'] = fwt

    # 4. Cascade batch/selection-level formal_kpi_eligible veto down to every child item
    sel_payload = selection_rec.get('payload') or {}
    sel_audit = selection_rec.get('selection_audit') or {}
    comp_audit = (comp_rec or {}).get('selection_audit') or {}
    batch_vetoed = any(
        _has_explicit_formal_veto(obj)
        for obj in (selection_rec, sel_payload, sel_audit, pick, comp_rec, comp_payload, comp_audit)
    )
    if batch_vetoed or payload.get('formal_kpi_eligible') is not True:
        payload['formal_kpi_eligible'] = False
        if batch_vetoed:
            reasons = list(payload.get('formal_kpi_ineligible_reasons') or [])
            if 'BATCH_OR_SELECTION_FORMAL_KPI_VETOED' not in reasons:
                reasons.append('BATCH_OR_SELECTION_FORMAL_KPI_VETOED')
            payload['formal_kpi_ineligible_reasons'] = reasons

    return eval_rec


def resolve_top3_eval_records(freeze_root, *, revision_policy='first'):
    """Resolve active TOP3 picks per revision policy, honoring revocations and displayed picks."""
    issued_items = iter_freeze_records(freeze_root, stage='prematch')
    reference_index = {item['record']['record_sha256']: item['record'] for item in issued_items}
    selection_items = [item for item in issued_items if item['record']['track'] == 'top3-selection']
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
        if chosen is None or rec.get('revision', 0) < chosen.get('revision', 0):
            for pick in (rec.get('payload') or {}).get('top3') or []:
                mid = pick.get('match_id') if isinstance(pick, dict) else None
                if mid and mid not in selected_pick_ids:
                    revoked_ids.add(mid)

    resolved_records = []
    seen_match_ids = set()
    for rec in selected_slates:
        selection = rec.get('payload') or {}
        validate_displayed_top3(selection)
        for pick in selection.get('top3') or []:
            resolved = resolve_top3_item_references(
                pick,
                verify_record=verify,
                match_id=pick.get('match_id') if isinstance(pick, dict) else None,
                cutoff=aware(rec['fixture']['cutoff_at']),
                require_single_model_inner=True,
                reference_index=reference_index,
            )
            comp_rec = resolved['comp_rec']
            model_rec = resolved['model_rec']
            if model_rec['match_id'] in seen_match_ids:
                continue
            seen_match_ids.add(model_rec['match_id'])
            resolved_records.append(
                _build_top3_eval_record(pick, model_rec, selection_rec=rec, comp_rec=comp_rec)
            )
    return resolved_records, sorted(revoked_ids)


def review_records(records, results, *, stage='prematch', track=DEFAULT_TRACK, batch_formal_kpi_eligible=None):
    """Evaluate an in-memory list of verified single-model freeze records."""
    normalized = _normalize_results_input(results)
    report = evaluate_records(
        records,
        normalized,
        stage=stage,
        track=track,
        batch_formal_kpi_eligible=batch_formal_kpi_eligible,
    )
    report['review_version'] = VERSION
    return report


def review_batch(
    freeze_root,
    results,
    *,
    stage='prematch',
    track=DEFAULT_TRACK,
    revision_policy='first',
    batch_formal_kpi_eligible=None,
):
    """Evaluate all verified single-model freezes under freeze_root with bucketed KPIs."""
    normalized = _normalize_results_input(results)
    report = evaluate_freezes(
        freeze_root,
        normalized,
        stage=stage,
        track=track,
        revision_policy=revision_policy,
        batch_formal_kpi_eligible=batch_formal_kpi_eligible,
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

    results = CertifiedResultMap()
    if args.mode == 'top3':
        if args.fetch_espn:
            resolved, _ = resolve_top3_eval_records(
                args.freeze_root,
                revision_policy=args.revision_policy,
            )
            results.merge(fetch_espn_results(resolved))
        if args.results:
            results.merge(load_results(args.results))
        report = review_top3_selections(
            args.freeze_root,
            results,
            revision_policy=args.revision_policy,
        )
    else:
        if args.fetch_espn:
            verified = iter_freeze_records(args.freeze_root, stage=args.stage, track=args.track)
            selected = _select_records(verified, revision_policy=args.revision_policy)
            results.merge(fetch_espn_results(selected))
        if args.results:
            results.merge(load_results(args.results))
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
