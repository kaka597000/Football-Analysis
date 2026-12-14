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
    from runtime.research.analysis_freeze import DEFAULT_TRACK, verify
    from runtime.research.freeze_archive_review import (
        ABSTAIN_MARKERS,
        CertifiedResultMap,
        REVOKED_STATUSES,
        _batch_manifest_vetoes,
        _score_record,
        _batch_result_targets,
        archive_review_report,
        collect_certified_results,
        evaluate_freezes,
        evaluate_records,
        fetch_espn_results,
        iter_freeze_records,
        load_results,
        render_markdown,
        review_console_summary,
    )
    from runtime.research.first_display_evidence import DisplayReceiptResolver, load_display_receipts
    from runtime.research.score_distribution_audit import (
        resolve_selection_primary, resolve_selection_score_picks, resolve_top3_item_references,
        validate_top3_recommendation_reference, validate_top3_reference_window,
    )
    from runtime.research.selected_three_ledger import (
        PLANNED_SLOTS, batch_display_deadline, build_batch, display_dimension_for_slot, ordered_selections, prematch_window,
        reference_identity, selection_batch_id, settle_slot, summarize_batches,
    )
except ModuleNotFoundError:
    from research.analysis_freeze import DEFAULT_TRACK, verify
    from research.freeze_archive_review import (
        ABSTAIN_MARKERS,
        CertifiedResultMap,
        REVOKED_STATUSES,
        _batch_manifest_vetoes,
        _score_record,
        _batch_result_targets,
        archive_review_report,
        collect_certified_results,
        evaluate_freezes,
        evaluate_records,
        fetch_espn_results,
        iter_freeze_records,
        load_results,
        render_markdown,
        review_console_summary,
    )
    from research.first_display_evidence import DisplayReceiptResolver, load_display_receipts
    from research.score_distribution_audit import (
        resolve_selection_primary, resolve_selection_score_picks, resolve_top3_item_references,
        validate_top3_recommendation_reference, validate_top3_reference_window,
    )
    from research.selected_three_ledger import (
        PLANNED_SLOTS, batch_display_deadline, build_batch, display_dimension_for_slot, ordered_selections, prematch_window,
        reference_identity, selection_batch_id, settle_slot, summarize_batches,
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
    if isinstance(results, CertifiedResultMap):
        return results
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
    # A projected recommendation is not the original freeze. Carry the raw SHA in
    # the selection provenance, never in the envelope of the score projection.
    eval_rec = {key: copy.deepcopy(model_rec[key]) for key in (
        'fixture', 'freeze_id', 'match_id', 'recorded_at', 'stage', 'track', 'formal_kpi_eligible', 'selection_audit',
    ) if key in model_rec}
    model_payload = model_rec.get('payload') or {}
    payload = copy.deepcopy(model_payload)
    eval_rec['payload'] = payload
    comp_payload = comp_rec['payload'] if comp_rec is not None else None
    try:
        displayed_primary, displayed_top3, model_picks = resolve_selection_score_picks(
            pick, model_payload, comprehensive_payload=comp_payload,
        )
    except ValueError as exc:
        eval_rec['display_contract_error'] = str(exc)
        displayed_top3 = []
        model_picks = {'primary': None, 'top3': [], 'consensus_top3': []}
        try:
            displayed_primary = resolve_selection_primary(pick, model_payload, comprehensive_payload=comp_payload)
        except ValueError:
            displayed_primary = None
    comp_payload = comp_payload or {}
    underlying_primary = model_picks['primary']
    payload['underlying_model_primary'] = underlying_primary
    payload['model_output'] = {
        'primary': underlying_primary,
        'top3': list(model_picks['top3']),
        'consensus_top3': list(model_picks['consensus_top3']),
        'wdl': model_payload.get('wdl'),
        'full_win_total': copy.deepcopy(model_payload.get('full_win_total')),
    }

    # Clear shadowed fields from the copied model before publishing the effective display.
    for key in ('displayed_output', 'displayed_top3', 'top3', 'decoupled_top3', 'consensus_top3'):
        payload.pop(key, None)

    payload['displayed_output'] = {
        'primary': displayed_primary,
        'top3': list(displayed_top3),
        'consensus_top3': list(displayed_top3),
    }
    payload['primary'] = displayed_primary
    payload['top3'] = list(displayed_top3)
    payload['decoupled_top3'] = list(displayed_top3)
    payload['consensus_top3'] = list(displayed_top3)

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
                if 'selected_direction' in fwt:
                    fwt['selected_direction'] = None
            else:
                fwt['line'] = raw_line
        if dir_present:
            if _is_non_recommendation(raw_dir):
                fwt['strict_full_win_direction'] = None
                if 'selected_direction' in fwt:
                    fwt['selected_direction'] = None
            else:
                norm_dir = _normalize_total_dir(raw_dir)
                fwt['strict_full_win_direction'] = norm_dir
                if 'selected_direction' in fwt:
                    fwt['selected_direction'] = norm_dir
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


def _selection_payload(record):
    payload = record.get('payload')
    return payload if isinstance(payload, dict) else {}


def _selection_fixture(record):
    fixture = record.get('fixture')
    return fixture if isinstance(fixture, dict) else {}


def _slate_picks(record):
    picks = _selection_payload(record).get('top3')
    return picks if isinstance(picks, list) else None


def _selection_revoked(record):
    payload = _selection_payload(record)
    return payload.get('revoked') is True or str(payload.get('status', '')).upper() in REVOKED_STATUSES


def _invalid_selection_record(selection, pick, error, model=None):
    match_id = pick.get('match_id') if isinstance(pick, dict) else None
    if not isinstance(match_id, str) or not match_id.strip():
        match_id = selection['match_id']
    return {
        'match_id': match_id,
        'freeze_id': selection.get('freeze_id'),
        'fixture': _selection_fixture(model) if model is not None else {'match_id': match_id},
        'payload': {},
        'display_contract_error': error,
    }


def _top3_inputs(freeze_root):
    issued_items = iter_freeze_records(freeze_root, stage='prematch')
    reference_index = {}
    batches = {}
    for item in issued_items:
        rec = item['record']
        reference_index[rec['record_sha256']] = rec
        if rec['track'] == 'top3-selection':
            batches.setdefault(rec['match_id'], []).append(rec)
    for revisions in batches.values():
        revisions.sort(key=lambda record: record['revision'])
    return reference_index, batches


def _choose_selections(batches, revision_policy):
    if revision_policy not in ('first', 'latest'):
        raise ValueError(f'unsupported revision_policy: {revision_policy}')
    chosen = []
    revoked_candidates = set()
    active_ids = set()
    for revisions in batches.values():
        latest = revisions[-1]
        current = revisions[0] if revision_policy == 'first' else latest
        if revision_policy == 'first' or not _selection_revoked(latest):
            chosen.append(current)
            active_ids.update(_slate_match_ids(current))
        if revision_policy == 'latest':
            removed = revisions if _selection_revoked(latest) else revisions[:-1]
            for record in removed:
                revoked_candidates.update(_slate_match_ids(record))
    chosen.sort(key=lambda rec: (str(_selection_fixture(rec).get('kickoff_at', '')), rec['match_id']))
    return chosen, sorted(revoked_candidates - active_ids)


def _slate_match_ids(record):
    match_ids = set()
    for pick in (_slate_picks(record) or [])[:PLANNED_SLOTS]:
        match_id = pick.get('match_id') if isinstance(pick, dict) else None
        if isinstance(match_id, str) and match_id and match_id == match_id.strip():
            match_ids.add(match_id)
    return match_ids


def _recorded_slot_error(selection, rank, item, target):
    audit = selection.get('selection_audit')
    if not isinstance(audit, dict) or 'slots' not in audit:
        return None
    slots = audit['slots']
    if audit.get('batch_id') != selection['match_id'] or not isinstance(slots, list) or len(slots) != PLANNED_SLOTS:
        return 'TOP3_FROZEN_SLOT_LEDGER_INVALID'
    expected = {'rank': rank, 'match_id': item['match_id'] if item else None, 'reference': reference_identity(target)}
    if slots[rank - 1] != expected:
        return 'TOP3_FROZEN_SLOT_REFERENCE_MISMATCH'
    return None


def _resolve_selection(selection, index):
    ordered = ordered_selections(_slate_picks(selection))
    batch_error = None
    try:
        cutoff, kickoff = prematch_window(selection)
        if selection_batch_id(selection.get('payload'), selection.get('fixture')) != selection['match_id']:
            raise ValueError('TOP3 batch_id does not match the original freeze scope')
    except (ValueError, TypeError, AttributeError) as exc:
        batch_error = str(exc)

    views = []
    picks = _slate_picks(selection)
    for rank, (item, error) in enumerate(ordered, 1):
        model = target = projection = None
        if picks is None or len(picks) > PLANNED_SLOTS:
            if rank == 1:
                projection = _invalid_selection_record(selection, None, 'TOP3 requires a list of at most three issued selections')
        elif item is not None or error is not None:
            try:
                if batch_error:
                    raise ValueError(batch_error)
                if not isinstance(item, dict) or not isinstance(item.get('match_id'), str) or not item['match_id'].strip():
                    raise ValueError('TOP3 selection requires an explicit match identity')
                resolved = resolve_top3_item_references(
                    item, verify_record=verify, match_id=item['match_id'], cutoff=cutoff,
                    require_single_model_inner=True, reference_index=index,
                )
                model, target = resolved['model_rec'], resolved['target_rec']
                validate_top3_reference_window(resolved, kickoff)
                validate_top3_recommendation_reference(item, resolved)
                comp = resolved['comp_rec']
                if comp is not None and (comp.get('selection_audit') or {}).get('top3_ready') is not True:
                    raise ValueError('TOP3 comprehensive reference lacks original eligible comparisons')
                projection = _build_top3_eval_record(item, model, selection_rec=selection, comp_rec=resolved['comp_rec'])
            except (ValueError, TypeError, KeyError, AttributeError, OSError) as exc:
                reason = 'referenced issued freeze file is missing' if isinstance(exc, FileNotFoundError) else str(exc)
                error = error or reason
                projection = _invalid_selection_record(selection, item, reason, model=model)
        if error is None:
            error = _recorded_slot_error(selection, rank, item, target)
            if error is not None and projection is not None:
                projection = _invalid_selection_record(selection, item, error, model=model)
        if _selection_revoked(selection) and item is not None:
            error = error or 'FIRST_SELECTION_ALREADY_WITHDRAWN'
        views.append({'rank': rank, 'item': item, 'error': error or batch_error, 'model': model,
                      'target': target, 'projection': projection})
    return views


def resolve_top3_eval_records(freeze_root, *, revision_policy='first', include_first_for_fetch=False):
    """Resolve selection projections or fixture records for the result fetch."""
    index, batches = _top3_inputs(freeze_root)
    chosen, revoked_ids = _choose_selections(batches, revision_policy)
    if include_first_for_fetch and revision_policy == 'latest':
        first, _ = _choose_selections(batches, 'first')
        chosen_sha = {record['record_sha256'] for record in chosen}
        chosen.extend(record for record in first if record['record_sha256'] not in chosen_sha)

    views = [view for record in chosen for view in _resolve_selection(record, index)]
    if not include_first_for_fetch:
        return [view['projection'] for view in views if view['projection'] is not None], revoked_ids

    # A failed selection reference can still have an independently archived fixture.
    targets = [view['model'] for view in views if view['model'] is not None]
    wanted_ids = {match_id for record in chosen for match_id in _slate_match_ids(record)}
    missing_ids = wanted_ids.difference(record['match_id'] for record in targets)
    targets.extend(record for record in index.values()
                   if record['match_id'] in missing_ids and record['track'] in (DEFAULT_TRACK, 'comprehensive'))
    return targets, revoked_ids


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
    display_receipts=None,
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
        display_receipts=display_receipts,
    )
    report['review_version'] = VERSION
    report['mode'] = 'batch'
    return report


def _score_selection_view(selection, view, normalized_results, *, index, displays, manifest_veto):
    model, target, projection = (view[key] for key in ('model', 'target', 'projection'))
    if model is None or target is None or projection is None or not isinstance(model.get('payload'), dict):
        return None, None
    match_display = display_dimension_for_slot(displays.get(model['match_id']), target,
                                               _selection_fixture(selection).get('kickoff_at'))
    veto_all, vetoed_ids = manifest_veto
    payload = projection['payload']
    selection_veto = 'BATCH_OR_SELECTION_FORMAL_KPI_VETOED' in (payload.get('formal_kpi_ineligible_reasons') or [])
    vetoed = veto_all or selection_veto or any(
        rec.get(key) in vetoed_ids for rec in (selection, model, target) for key in ('match_id', 'freeze_id')
    )
    row = _score_record(
        model, normalized_results, track='top3-selection', picks_payload=payload,
        batch_formal_kpi_eligible=False if vetoed else None,
        verified_chain=index.get(model['record_sha256']) == model,
        display_dimension=match_display,
    )
    row['display_contract_error'] = projection.get('display_contract_error') or row['display_contract_error']
    if view['error'] is not None:
        row['qualification']['F'] = {'status': 'FAIL', 'reasons': [view['error']],
                                     'evidence': row['qualification']['F']['evidence']}
    elif index.get(target['record_sha256']) != target:
        row['qualification']['F'] = {'status': 'UNKNOWN', 'reasons': ['TOP3_REFERENCE_CHAIN_UNVERIFIED'],
                                     'evidence': row['qualification']['F']['evidence']}
    return row, match_display


def review_top3_selections(freeze_root, results, *, revision_policy='first', display_receipts=None):
    """Retain the requested revision view and settle the first registered selection of every batch."""
    normalized = _normalize_results_input(results)
    index, batches = _top3_inputs(freeze_root)
    chosen, revoked_ids = _choose_selections(batches, revision_policy)
    first, _ = _choose_selections(batches, 'first')
    all_slates = {rec['record_sha256']: rec for rec in [*chosen, *first]}
    views = {sha: _resolve_selection(rec, index) for sha, rec in all_slates.items()}
    effective = [(rec, view) for rec in chosen for view in views[rec['record_sha256']] if view['projection'] is not None]
    receipts = load_display_receipts(display_receipts) if isinstance(display_receipts, (str, Path)) else display_receipts
    all_members = {view['model']['match_id'] for group in views.values() for view in group if view['model'] is not None}
    display_resolver = DisplayReceiptResolver(index.values(), receipts)
    displays = display_resolver.first_display(match_ids=sorted(all_members))
    manifest_veto = _batch_manifest_vetoes(freeze_root)
    scores = {
        (sha, view['rank']): _score_selection_view(rec, view, normalized, index=index, displays=displays,
                                                   manifest_veto=manifest_veto)
        for sha, rec in all_slates.items() for view in views[sha]
    }
    for rec, view in effective:
        original_score, _ = scores[rec['record_sha256'], view['rank']]
        if original_score is not None and any(original_score['qualification'][key]['status'] != 'PASS' for key in ('Q', 'F')):
            view['projection']['payload']['formal_kpi_eligible'] = False
    report = evaluate_records(
        [view['projection'] for _, view in effective],
        normalized,
        freeze_root=freeze_root,
        stage='prematch',
        track='top3-selection',
        revision_policy=revision_policy,
        revoked_match_ids=revoked_ids,
    )
    for row, (rec, view) in zip(report['matches'], effective):
        original_score, _ = scores[rec['record_sha256'], view['rank']]
        row.update(batch_id=rec['match_id'], selection_rank=view['rank'], selection_freeze=reference_identity(rec),
                   selection_reference=reference_identity(view['target']), model_reference=reference_identity(view['model']))
        if original_score is not None:
            row['qualification'] = original_score['qualification']
            if not row['formal_kpi_eligible']:
                reasons = [reason for key in ('Q', 'F') if row['qualification'][key]['status'] != 'PASS'
                           for reason in row['qualification'][key]['reasons']]
                row['formal_kpi_ineligible_reasons'] = list(dict.fromkeys([*row['formal_kpi_ineligible_reasons'], *reasons]))
    ledger = []
    for rec in first:
        sha = rec['record_sha256']
        batch_views = views[sha]
        match_ids = {view['rank']: view['model']['match_id'] for view in batch_views
                     if view['model'] is not None and view['error'] is None}
        batch_displays = {}
        for rank, mid in match_ids.items():
            batch_displays[rank] = displays.get(mid)
            independent = display_resolver.selection_display(selection=rec, rank=rank, match_id=mid)
            if independent is not None:
                batch_displays[rank] = independent
        match_displays = [displays.get(mid) for mid in match_ids.values()]
        deadline = batch_display_deadline(rec, [*batch_displays.values(), *match_displays])
        slots = []
        for view in batch_views:
            rank = view['rank']
            original_score, match_display = scores[sha, rank]
            slots.append(settle_slot(rank, view['item'], target=view['target'], original=view['model'],
                                     row=original_score, error=view['error'], match_display=match_display,
                                     batch_display=batch_displays.get(rank), selection=rec, delivery_deadline=deadline))
        history = [dict(reference_identity(rev), revoked=_selection_revoked(rev),
                        ordered_match_ids=[p.get('match_id') if isinstance(p, dict) else None
                                           for p in _slate_picks(rev) or []])
                   for rev in batches[rec['match_id']][1:]]
        ledger.append(build_batch(rec, slots, batch_id=rec['match_id'], revision_history=history,
                                  delivery_deadline=deadline))

    # Each formal ledger chooses its own version for each match registered on a first slate.
    model_matches = {match_id for rec in first for match_id in _slate_match_ids(rec)}
    model_report = evaluate_freezes(freeze_root, normalized, track=DEFAULT_TRACK, revision_policy=revision_policy,
                                    match_ids=model_matches, display_receipts=display_resolver)
    report['formal_kpis'] = model_report['formal_kpis']
    report['market_diagnostics'] = model_report['market_diagnostics']
    report['selected_three_batches'] = ledger
    report['selected_three_summary'] = summarize_batches(ledger)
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
    parser.add_argument('--display-receipts', default=None, help='Optional saved first-display receipt evidence JSON')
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
                include_first_for_fetch=True,
            )
            results.merge(fetch_espn_results(resolved))
        if args.results:
            results.merge(load_results(args.results))
        report = review_top3_selections(
            args.freeze_root,
            results,
            revision_policy=args.revision_policy,
            display_receipts=args.display_receipts,
        )
    else:
        if args.fetch_espn:
            verified = iter_freeze_records(args.freeze_root, stage=args.stage, track=args.track)
            selected = _batch_result_targets(verified, revision_policy=args.revision_policy)
            results.merge(fetch_espn_results(selected))
        if args.results:
            results.merge(load_results(args.results))
        report = review_batch(
            args.freeze_root,
            results,
            stage=args.stage,
            track=args.track,
            revision_policy=args.revision_policy,
            display_receipts=args.display_receipts,
        )

    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    if args.markdown_out:
        md_path = Path(args.markdown_out)
        md_path.parent.mkdir(parents=True, exist_ok=True)
        md_path.write_text(render_markdown(report), encoding='utf-8')
    summary = review_console_summary(report)
    if args.archive_data_repo:
        receipt = archive_review_report(
            report,
            args.archive_data_repo,
            review_id=args.review_id,
            commit=True,
            push=not args.no_push,
        )
        print(json.dumps({'overall': summary, 'archive_receipt': receipt}, ensure_ascii=False, indent=2))
        return 0
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
