"""Ordered first-version settlement for the prespecified three-match selection."""

from collections import Counter
from datetime import datetime
from zoneinfo import ZoneInfo


PLANNED_SLOTS = 3
SETTLED = 'SETTLED'
MISSING = 'MISSING'
PENDING = 'PENDING'
INELIGIBLE = 'INELIGIBLE_EVIDENCE'
HS_EXCLUDED = 'HS_HIGH_EXCLUDED'

SHANGHAI_TZ = ZoneInfo('Asia/Shanghai')
STATUS_LABELS = {
    SETTLED: '已结算',
    MISSING: '缺席或缺项',
    PENDING: '待结算',
    INELIGIBLE: '证据不合格',
    HS_EXCLUDED: 'HS high 排除',
}
PENDING_RESULTS = {'UNSETTLED', 'NOT_FINISHED', 'POSTPONED', 'SUSPENDED'}


def selection_batch_id(payload, fixture):
    """Use the explicit batch identity, or the existing synthetic fixture identity."""
    if not isinstance(payload, dict) or not isinstance(fixture, dict):
        raise ValueError('TOP3 selection requires a payload and fixture')
    ids = [obj['batch_id'] for obj in (payload, fixture) if 'batch_id' in obj]
    if not ids:
        ids = [fixture.get('match_id')]
    if any(not isinstance(mid, str) or not mid or mid != mid.strip() for mid in ids):
        raise ValueError('TOP3 batch_id must be a nonempty string')
    if len(set(ids)) != 1:
        raise ValueError('TOP3 batch_id conflicts between payload and fixture')
    return ids[0]


def _instant(value):
    if not isinstance(value, str):
        raise ValueError('TOP3 timestamps must be timezone-aware strings')
    result = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if result.tzinfo is None:
        raise ValueError('TOP3 timestamps must include a timezone')
    return result


def prematch_window(record):
    fixture = record.get('fixture')
    if not isinstance(fixture, dict):
        raise ValueError('TOP3 requires an original fixture')
    cutoff = _instant(fixture.get('cutoff_at'))
    recorded = _instant(record.get('recorded_at'))
    kickoff = _instant(fixture.get('kickoff_at'))
    if record.get('stage') != 'prematch' or not cutoff <= recorded < kickoff:
        raise ValueError('TOP3 requires an original freeze recorded before kickoff and at or after cutoff')
    return cutoff, kickoff


def reference_identity(record):
    if record is None:
        return None
    return {
        'freeze_id': record.get('freeze_id'),
        'record_sha256': record.get('record_sha256'),
        'track': record.get('track'),
        'revision': record.get('revision'),
        'recorded_at': _beijing_timestamp(record.get('recorded_at')),
    }


def _beijing_timestamp(value):
    try:
        return _instant(value).astimezone(SHANGHAI_TZ).isoformat()
    except ValueError:
        return None


def ordered_selections(items):
    """Preserve positions from the frozen array even when a historical item is invalid."""
    if not isinstance(items, list):
        return [(None, 'TOP3_SELECTION_LIST_MISSING')] * PLANNED_SLOTS
    if len(items) > PLANNED_SLOTS:
        return [(item, 'TOP3_SELECTION_LIST_TOO_LONG') for item in items[:PLANNED_SLOTS]]
    ids = Counter(item['match_id'] for item in items if _valid_match_item(item))
    ordered = []
    for rank, item in enumerate(items, 1):
        error = None
        if not _valid_match_item(item):
            error = 'TOP3_MATCH_ID_MISSING'
        elif type(item.get('rank')) is not int or item['rank'] != rank:
            error = 'TOP3_RANK_MISMATCH'
        elif ids[item['match_id']] != 1:
            error = 'TOP3_DUPLICATE_MATCH_IN_BATCH'
        ordered.append((item, error))
    ordered.extend([(None, None)] * (PLANNED_SLOTS - len(items)))
    return ordered


def _valid_match_item(item):
    if not isinstance(item, dict):
        return False
    mid = item.get('match_id')
    return isinstance(mid, str) and bool(mid) and mid == mid.strip()


def display_dimension_for_slot(display, target, batch_kickoff):
    """Check the referenced match version's first display evidence."""
    empty = {'status': 'UNKNOWN', 'reasons': ['FIRST_DISPLAY_EVIDENCE_NOT_AVAILABLE'], 'evidence': {}}
    if not display:
        return empty
    dimension = display['dimension']
    if dimension['status'] != 'PASS':
        return dimension
    reason = None
    if display.get('record_sha256') != target.get('record_sha256'):
        reason = 'FIRST_DISPLAY_FREEZE_DIFFERS_FROM_LOCKED_SELECTION'
    else:
        try:
            if _instant(dimension['evidence'].get('sent_at')) >= _instant(batch_kickoff):
                reason = 'FIRST_DISPLAY_AT_OR_AFTER_BATCH_KICKOFF'
        except ValueError:
            reason = 'FIRST_DISPLAY_TIME_UNVERIFIED'
    if reason:
        return {'status': 'FAIL', 'reasons': [reason], 'evidence': dimension['evidence']}
    return dimension


def batch_display_deadline(selection, displays):
    """Use the declared batch deadline and any earlier verified kickoff."""
    fixture = selection.get('fixture')
    if not isinstance(fixture, dict):
        return None
    try:
        deadline = _instant(fixture.get('kickoff_at'))
    except ValueError:
        return None
    for display in displays:
        if not display or display['dimension']['status'] != 'PASS':
            continue
        actual = display['dimension']['evidence'].get('actual_kickoff_at')
        if actual:
            try:
                deadline = min(deadline, _instant(actual))
            except ValueError:
                return None
    return deadline


def batch_delivery_for_slot(display, *, target, selection, rank, row, frozen, deadline):
    """Prove that the first visible match block delivered this exact selection seat."""
    fixture = selection.get('fixture') if selection else None
    kickoff = fixture.get('kickoff_at') if isinstance(fixture, dict) else None
    dimension = display_dimension_for_slot(display, target, kickoff)
    if dimension['status'] != 'PASS':
        return dimension
    evidence = dict(dimension['evidence'])
    if not frozen:
        return {'status': 'FAIL', 'reasons': ['SELECTED_SLOT_FREEZE_UNVERIFIED'], 'evidence': evidence}
    binding = (display or {}).get('selection_binding')
    if binding is None:
        return {'status': 'UNKNOWN', 'reasons': ['FIRST_DISPLAY_SELECTION_BINDING_MISSING'], 'evidence': evidence}
    evidence['selection_binding'] = binding
    expected = {'batch_id': selection['match_id'], 'freeze_id': selection.get('freeze_id'),
                'record_sha256': selection.get('record_sha256'), 'rank': rank}
    if binding != expected or type(binding.get('rank')) is not int:
        reason = 'FIRST_DISPLAY_SELECTION_BINDING_MISMATCH'
    else:
        sent = _instant(evidence.get('sent_at'))
        recorded = _instant(selection.get('recorded_at'))
        if sent <= recorded:
            reason = 'FIRST_DISPLAY_AT_OR_BEFORE_SELECTION_FREEZE'
        elif deadline is None:
            reason = 'FIRST_BATCH_KICKOFF_TIME_UNVERIFIED'
        elif sent >= deadline:
            reason = 'FIRST_DISPLAY_AT_OR_AFTER_BATCH_KICKOFF'
        else:
            line = row['predicted_total_line']
            direction = row['predicted_total_direction']
            if line is None or direction is None:
                line = direction = None
            picks = {
                'primary': row['predicted_primary'], 'top3': row['predicted_top3'], 'wdl': row['predicted_wdl'],
                'total_line': line, 'total_direction': direction,
            }
            reason = ('FIRST_DISPLAY_SELECTION_PICKS_MISMATCH'
                      if row['display_contract_error'] or display.get('picks') != picks else None)
    return {'status': 'FAIL', 'reasons': [reason], 'evidence': evidence} if reason else {
        'status': 'PASS', 'reasons': ['SELECTION_FIRST_DELIVERY_CONFIRMED'], 'evidence': evidence,
    }


def settle_slot(rank, item, *, target=None, original=None, row=None, error=None, match_display=None,
                batch_display=None, selection=None, delivery_deadline=None):
    """Score a slot using the certified result and the actual frozen selection values."""
    mid = item.get('match_id') if _valid_match_item(item) else None
    match_display = match_display or display_dimension_for_slot(None, None, None)
    frozen = mid is not None and not error and row is not None and row['qualification']['F']['status'] == 'PASS'
    batch_delivery = batch_delivery_for_slot(batch_display, target=target, selection=selection, rank=rank,
                                             row=row, frozen=frozen, deadline=delivery_deadline)
    slot = {
        'rank': rank,
        'match_id': mid,
        'reference': reference_identity(target),
        'model_reference': reference_identity(original),
        'frozen_seat_verified': frozen,
        'match_display': match_display,
        'delivery': match_display,
        'batch_delivery': batch_delivery,
        'qualification': row['qualification'] if row else None,
        'high_scoring_alert_level': row.get('high_scoring_alert_level') if row else None,
        'result_status': row.get('result_status') if row else None,
        'result_reasons': row.get('result_reasons', []) if row else [],
        'actual_score': row.get('actual_score') if row else None,
        'predicted_primary': row.get('predicted_primary') if row else None,
        'predicted_top3': row.get('predicted_top3', []) if row else [],
        'predicted_wdl': row.get('predicted_wdl') if row else None,
        'predicted_total_line': row.get('predicted_total_line') if row else None,
        'predicted_total_direction': row.get('predicted_total_direction') if row else None,
        'exact_primary_hit': None,
        'top3_hit': None,
        'wdl_hit': None,
        'asian_total_outcome': None,
        'reasons': [],
    }
    if row and row.get('total_exclusion_reason'):
        slot['total_exclusion_reason'] = row['total_exclusion_reason']
    if error:
        slot['status'] = slot['top3_status'] = INELIGIBLE
        slot['reasons'] = [error]
        return slot
    if item is None:
        slot['status'] = slot['top3_status'] = MISSING
        slot['reasons'] = ['SELECTION_SLOT_ABSENT']
        return slot
    qualification = row['qualification']
    rejected = [dimension for key, dimension in qualification.items() if key in ('Q', 'F') and dimension['status'] != 'PASS']
    if rejected:
        slot['status'] = slot['top3_status'] = INELIGIBLE
        slot['reasons'] = list(dict.fromkeys(reason for dimension in rejected for reason in dimension['reasons']))
        return slot

    if qualification['R']['status'] == 'PASS':
        result_state = SETTLED
    elif row['result_status'] in PENDING_RESULTS:
        result_state = PENDING
    else:
        result_state = INELIGIBLE
    if result_state != SETTLED:
        slot['reasons'].extend(qualification['R']['reasons'])
    slot['status'] = result_state if row['predicted_primary'] else MISSING
    slot['top3_status'] = result_state if row['predicted_top3'] and row['predicted_primary'] else MISSING
    if row['display_contract_error']:
        slot['reasons'].append(row['display_contract_error'])
        slot['top3_status'] = INELIGIBLE
        if not row['predicted_primary']:
            slot['status'] = INELIGIBLE
    if slot['status'] == MISSING:
        slot['reasons'].append('SELECTION_PRIMARY_ABSENT_OR_ABSTAINED')
    if slot['top3_status'] == MISSING:
        slot['reasons'].append('SELECTION_DISPLAYED_TOP3_ABSENT')
    for field in ('exact_primary_hit', 'top3_hit', 'wdl_hit', 'asian_total_outcome'):
        slot[field] = row[field]
    return slot


def _rate(num, den):
    return round(num / den, 6) if den else None


def _batch_outcomes(slots):
    states = {slot['status'] for slot in slots}
    complete = states == {SETTLED}
    displayed_top3_complete = all(slot['top3_status'] == SETTLED for slot in slots)
    frozen_three = len(slots) == PLANNED_SLOTS and all(
        slot['frozen_seat_verified'] and slot['status'] != HS_EXCLUDED for slot in slots
    )
    status = next(s for s in (INELIGIBLE, MISSING, PENDING, HS_EXCLUDED, SETTLED) if s in states)
    return {
        'status': status,
        'primary_complete': complete,
        'primary_3_of_3': all(slot['exact_primary_hit'] is True for slot in slots) if complete else None,
        'frozen_three_complete': frozen_three,
        'actual_three_delivered': frozen_three and all(slot['batch_delivery']['status'] == 'PASS' for slot in slots),
        'displayed_top3_complete': displayed_top3_complete,
        'displayed_top3_3_of_3': all(slot['top3_hit'] is True for slot in slots) if displayed_top3_complete else None,
    }


def _exclude_high_scoring(slots):
    return [
        dict(slot, status=HS_EXCLUDED, top3_status=HS_EXCLUDED, exact_primary_hit=None,
             top3_hit=None, wdl_hit=None, asian_total_outcome=None)
        if slot['high_scoring_alert_level'] == 'high' else slot for slot in slots
    ]


def summarize_batches(batches):
    """Keep both batch and slot denominators, including the fixed-slot HS comparison."""
    summary = _summarize_slots([batch['slots'] for batch in batches])
    summary['hs_high_exclusion'] = _summarize_slots([_exclude_high_scoring(batch['slots']) for batch in batches])
    summary['hs_high_exclusion']['excluded_slots'] = summary['hs_high_exclusion']['slot_status_counts'][HS_EXCLUDED]
    return summary


def build_batch(first_selection, slots, *, batch_id, revision_history, delivery_deadline):
    fixture = first_selection.get('fixture')
    kickoff = fixture.get('kickoff_at') if isinstance(fixture, dict) else None
    excluded_ranks = [slot['rank'] for slot in slots if slot['high_scoring_alert_level'] == 'high']
    return {
        'batch_id': batch_id,
        'first_selection': reference_identity(first_selection),
        'batch_kickoff_at': _beijing_timestamp(kickoff),
        'batch_delivery_deadline_at': delivery_deadline.astimezone(SHANGHAI_TZ).isoformat() if delivery_deadline else None,
        'subsequent_selections': revision_history,
        'slots': slots,
        **_batch_outcomes(slots),
        'hs_high_exclusion': {
            'excluded_ranks': excluded_ranks,
            **_batch_outcomes(_exclude_high_scoring(slots)),
        },
    }


def _summarize_slots(batches):
    outcomes = [_batch_outcomes(slots) for slots in batches]
    slots = [slot for group in batches for slot in group]
    n_batches, n_slots = len(batches), len(slots)
    primary_complete = sum(item['primary_complete'] for item in outcomes)
    primary_sweeps = sum(item['primary_3_of_3'] is True for item in outcomes)
    top3_complete = sum(item['displayed_top3_complete'] for item in outcomes)
    top3_sweeps = sum(item['displayed_top3_3_of_3'] is True for item in outcomes)
    match_displays = sum(slot['match_display']['status'] == 'PASS' and slot['status'] != HS_EXCLUDED for slot in slots)
    batch_displays = sum(slot['batch_delivery']['status'] == 'PASS' and slot['status'] != HS_EXCLUDED for slot in slots)
    frozen_three = sum(item['frozen_three_complete'] for item in outcomes)
    actual_three = sum(item['actual_three_delivered'] for item in outcomes)
    selected = sum(slot['match_id'] is not None and slot['status'] != HS_EXCLUDED for slot in slots)
    metrics = {}
    for name, field in (('primary', 'exact_primary_hit'), ('displayed_top3', 'top3_hit'), ('wdl', 'wdl_hit')):
        evaluated = sum(slot[field] is not None for slot in slots)
        hits = sum(slot[field] is True for slot in slots)
        metrics[name] = {'hits': hits, 'evaluated_slots': evaluated, 'rate': _rate(hits, evaluated),
                         'coverage': _rate(evaluated, n_slots)}
    totals = Counter(slot['asian_total_outcome'] for slot in slots if slot['asian_total_outcome'] is not None)
    totals_evaluated = sum(totals.values())
    non_push = totals_evaluated - totals['push']
    metrics['asian_total'] = {
        'evaluated_slots': totals_evaluated,
        'non_push_count': non_push,
        'strict_full_win_rate': _rate(totals['win'], non_push),
        'coverage': _rate(totals_evaluated, n_slots),
        **{name: totals[name] for name in ('win', 'half_win', 'push', 'half_loss', 'loss')},
    }
    batch_counts = Counter(outcome['status'] for outcome in outcomes)
    slot_counts = Counter(slot['status'] for slot in slots)
    return {
        'registered_batches': n_batches,
        'planned_slots': n_slots,
        'selected_slots': selected,
        'selection_coverage': _rate(selected, n_slots),
        'match_display_confirmed_slots': match_displays,
        'match_display_coverage': _rate(match_displays, n_slots),
        'delivery_confirmed_slots': match_displays,
        'delivery_coverage': _rate(match_displays, n_slots),
        'batch_delivery_confirmed_slots': batch_displays,
        'batch_delivery_coverage': _rate(batch_displays, n_slots),
        'frozen_three_complete_batches': frozen_three,
        'frozen_three_coverage': _rate(frozen_three, n_batches),
        'actual_three_delivered_batches': actual_three,
        'actual_three_delivery_coverage': _rate(actual_three, n_batches),
        'primary_complete_batches': primary_complete,
        'primary_3_of_3_batches': primary_sweeps,
        'primary_3_of_3_rate_complete': _rate(primary_sweeps, primary_complete),
        'primary_3_of_3_rate_registered': _rate(primary_sweeps, n_batches),
        'displayed_top3_complete_batches': top3_complete,
        'displayed_top3_3_of_3_batches': top3_sweeps,
        'displayed_top3_3_of_3_rate_complete': _rate(top3_sweeps, top3_complete),
        'batch_status_counts': {state: batch_counts[state] for state in STATUS_LABELS},
        'slot_status_counts': {state: slot_counts[state] for state in STATUS_LABELS},
        'batches_with_slot_status': {
            state: sum(any(slot['status'] == state for slot in group) for group in batches)
            for state in STATUS_LABELS
        },
        'metrics': metrics,
    }


def _fmt_rate(num, den):
    return f'{num}/{den}（{num / den:.1%}）' if den else f'{num}/{den}（—）'


def selected_three_markdown(report):
    summary = report.get('selected_three_summary')
    if summary is None:
        return []
    lines = [
        '## 首次精选三场账本',
        '',
        '| 口径 | 登记批次 | 首选完整批次 | 首选三场全中 / 完整批次 | 首选三场全中 / 全部登记 | 三选三场全中 / 三选完整批次 |',
        '| --- | ---: | ---: | ---: | ---: | ---: |',
    ]
    for label, stats in (('原首次精选', summary), ('排除 HS high（原席留空）', summary['hs_high_exclusion'])):
        wins, complete, registered = (stats[key] for key in (
            'primary_3_of_3_batches', 'primary_complete_batches', 'registered_batches',
        ))
        top3 = _fmt_rate(stats['displayed_top3_3_of_3_batches'], stats['displayed_top3_complete_batches'])
        lines.append(f'| {label} | {registered} | {complete} | {_fmt_rate(wins, complete)} | '
                     f'{_fmt_rate(wins, registered)} | {top3} |')
    lines += [
        '',
        '| 口径 | 入选席位 / 计划席位 | 单场首展确认席位 / 计划席位 | 精选选席实发 / 计划席位 | 三席冻结批次 / 登记批次 | 三席实发批次 / 登记批次 |',
        '| --- | ---: | ---: | ---: | ---: | ---: |',
    ]
    for label, stats in (('原首次精选', summary), ('排除 HS high', summary['hs_high_exclusion'])):
        slots, batches = stats['planned_slots'], stats['registered_batches']
        cells = [_fmt_rate(stats[key], slots) for key in ('selected_slots', 'match_display_confirmed_slots',
                                                         'batch_delivery_confirmed_slots')]
        cells += [_fmt_rate(stats[key], batches) for key in ('frozen_three_complete_batches', 'actual_three_delivered_batches')]
        lines.append(f'| {label} | ' + ' | '.join(cells) + ' |')
    counts = summary['batches_with_slot_status']
    lines += [
        '',
        '单场首展核验比赛引用版本的首次可见内容。精选选席实发还要求原文绑定本批首版及席位，'
        '且展示内容与原选席一致，发送时间严格介于首版冻结和首场开球之间。',
        '',
        f"含缺席或缺项的批次 {counts[MISSING]}，含待结算席位的批次 {counts[PENDING]}，"
        f"含证据不合格席位的批次 {counts[INELIGIBLE]}。同一批次可有多种席位状态。",
        '',
        '| 口径 | 第一比分 | 三选比分 | 胜平负 | 实盘大小球全赢 |',
        '| --- | ---: | ---: | ---: | ---: |',
    ]
    for label, stats in (('原首次精选', summary), ('排除 HS high', summary['hs_high_exclusion'])):
        metrics = stats['metrics']
        cells = [f"{_fmt_rate(metrics[key]['hits'], metrics[key]['evaluated_slots'])} / "
                 f"覆盖 {_fmt_rate(metrics[key]['evaluated_slots'], stats['planned_slots'])}"
                 for key in ('primary', 'displayed_top3', 'wdl')]
        total = metrics['asian_total']
        cells.append(f"{_fmt_rate(total['win'], total['non_push_count'])} / "
                     f"覆盖 {_fmt_rate(total['evaluated_slots'], stats['planned_slots'])}")
        lines.append(f'| {label} | ' + ' | '.join(cells) + ' |')
    if report['selected_three_batches']:
        lines += ['', '| 批次 | 首次精选冻结 | 第一席 | 第二席 | 第三席 |',
                  '| --- | --- | --- | --- | --- |']
        for batch in report['selected_three_batches']:
            cells = []
            for slot in batch['slots']:
                cell = f"{slot['match_id'] or '—'}（{STATUS_LABELS[slot['status']]}）"
                if slot.get('total_exclusion_reason'):
                    cell += f" 大小球缺原盘凭证 `{slot['total_exclusion_reason']}`"
                cells.append(cell)
            lines.append(f"| {batch['batch_id']} | {batch['first_selection']['freeze_id']} | "
                         + ' | '.join(cells) + ' |')
    return [*lines, '']
