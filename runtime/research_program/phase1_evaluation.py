"""Evaluate supplied phase-one forecasts on a common, date-clustered panel."""

from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from datetime import date, datetime, timedelta, timezone
from math import isfinite, sqrt
from numbers import Integral, Real
from statistics import NormalDist

import numpy as np

from optimization.evaluate import settle_ou

from .kpi_stage1_scorecard import _day, _model_row, _quarter_line, _result
from .kpi_targets import ORIGINAL_TARGETS
from .kpi_validation import OUTCOMES


SCHEMA = 'WCPP-PHASE1-EVALUATION-1'
TRACKS = ('candidate', 'B0', 'D1')
BASELINES = TRACKS[1:]
METRICS = tuple(ORIGINAL_TARGETS)
TOTAL = 'actual_ou'
TIERS = ('100', '50', '30', '20', 'selected_three')
BOOTSTRAP_DRAWS = 5000
BOOTSTRAP_SEED = 20261130
BEIJING = timezone(timedelta(hours=8), 'Asia/Shanghai')
BIG_FIVE = frozenset(('eng.1', 'esp.1', 'ger.1', 'ita.1', 'fra.1'))
CERTIFIED_COUNTS = {'full': 86, 'big_five': 45, 'nonpush_quarter': 47}
RECONSTRUCTED_CUTOFF = 'EARLIEST_KICKOFF_PROXY'
WILSON_Z = NormalDist().inv_cdf(.975)


def _pct(hits, n):
    return 100.0 * hits / n if n else None


def _wilson(hits, n):
    if not n:
        return None
    p = hits / n
    z2 = WILSON_Z ** 2
    center = (p + z2 / (2 * n)) / (1 + z2 / n)
    radius = WILSON_Z * sqrt(p * (1 - p) / n + z2 / (4 * n ** 2)) / (1 + z2 / n)
    return [0.0 if hits == 0 else 100 * max(0.0, center - radius),
            100.0 if hits == n else 100 * min(1.0, center + radius)]


def _rate(hits, n):
    return {'hits': hits, 'n': n, 'rate_pct': _pct(hits, n), 'wilson_ci_95_pct': _wilson(hits, n)}


def _date_intervals(changes, dates, draws, seed):
    days, day_index = np.unique(dates, return_inverse=True)
    if len(days) < 2:
        return None, None
    counts = np.bincount(day_index)
    nets = np.bincount(day_index, weights=changes).astype(np.int64)
    # Uniform date draws can be grouped by identical (net, size) blocks.
    blocks, frequency = np.unique(np.column_stack((nets, counts)), axis=0, return_counts=True)
    rng = np.random.default_rng(seed)
    sampled_nets = np.empty(draws, dtype=np.int64)
    sampled_rates = np.empty(draws)
    for start in range(0, draws, 256):
        stop = min(start + 256, draws)
        samples = rng.multinomial(len(days), frequency / len(days), size=stop - start)
        sampled_nets[start:stop] = samples @ blocks[:, 0]
        sampled_rates[start:stop] = 100.0 * sampled_nets[start:stop] / (samples @ blocks[:, 1])
    quantiles = (.025, .975)
    return np.quantile(sampled_rates, quantiles).tolist(), np.quantile(sampled_nets, quantiles).tolist()


def _paired_subset(pair, dates, planned, draws, seed):
    candidate = pair[:, 0] == 1
    baseline = pair[:, 1] == 1
    changes = candidate.astype(np.int8) - baseline
    corrected = int(np.count_nonzero(changes == 1))
    lost = int(np.count_nonzero(changes == -1))
    net = corrected - lost
    n = len(pair)
    ci_pp, ci_net = _date_intervals(changes, dates, draws, seed)
    return {'n': n, 'coverage_pct': _pct(n, planned), 'candidate_hits': int(candidate.sum()),
            'baseline_hits': int(baseline.sum()), 'corrected': corrected, 'lost': lost,
            'tied': n - corrected - lost, 'net': net, 'delta_pp': _pct(net, n),
            'match_dates': len(np.unique(dates)), 'date_block_ci_95_pp': ci_pp,
            'date_block_ci_95_net': ci_net}


def _paired(outcomes, dates, scope, draws, seed):
    paired = {}
    for index, name in enumerate(BASELINES, 1):
        pair = outcomes[:, [0, index]]
        common = scope & (pair >= 0).all(axis=1)
        subset = _paired_subset(pair[common], dates[common], len(scope), draws, seed)
        full = subset if np.array_equal(common, scope) else _paired_subset(
            pair[scope], dates[scope], len(scope), draws, seed)
        paired[name] = {**subset, 'common_n': subset['n'], 'common_coverage_pct': subset['coverage_pct'],
                        'full_denominator': full}
    return paired


def _aware(value):
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError('timestamps must include a timezone offset')
    return value


def _big_five(row):
    code = row.get('competition_id') or row.get('cohort')
    league = isinstance(code, str) and code.strip().casefold() in BIG_FIVE
    flag = row.get('big_five')
    if flag is None:
        return league
    if not isinstance(flag, bool) or league and not flag:
        raise ValueError('invalid big_five classification')
    return flag


def _audit_row(row, forecasts):
    match_day = _day(row.get('game_date'))
    kickoff = row.get('kickoff_at')
    if kickoff is not None and _aware(kickoff).astimezone(BEIJING).date().isoformat() != match_day:
        raise ValueError('game_date must match the Beijing date of kickoff_at')
    if not isinstance(forecasts, Mapping):
        raise ValueError('predictions must be a sequence of mappings keyed by track')
    if forecasts.get('match_id', row['match_id']) != row['match_id']:
        raise ValueError('prediction bundle does not match its row match_id')
    result, result_issue = _result(row)
    line = _quarter_line(row.get('line'))
    line_issue = None
    if line is None:
        line_issue = 'missing_actual_line' if row.get('line') is None else 'invalid_actual_line'
    push = result is not None and line is not None and settle_ou(sum(result), line, 'over') == 'PUSH'

    tracks = {}
    for name in TRACKS:
        forecast = forecasts.get(name)
        predicted_line = None
        conflict = False
        if isinstance(forecast, Mapping):
            if forecast.get('match_id', row['match_id']) != row['match_id']:
                raise ValueError('forecast does not match its row match_id')
            total_line, alias = forecast.get('total_line'), forecast.get('line')
            conflict = (total_line is not None and alias is not None
                        and (_quarter_line(total_line) is None
                             or _quarter_line(total_line) != _quarter_line(alias)))
            if not conflict:
                predicted_line = total_line if total_line is not None else alias
            forecast = {**forecast, 'line': predicted_line}
        scored = _model_row(forecast, result, result_issue, line, line_issue)
        if conflict and scored['unscorable_reasons'].get(TOTAL) == 'missing_prediction_line':
            scored['unscorable_reasons'][TOTAL] = 'conflicting_prediction_lines'
        miss = None
        if scored['outcomes']['score_top3'] is False:
            totals = [sum(map(int, score.split('-'))) for score in forecast['top3']]
            actual = sum(result)
            if actual < min(totals) or actual > max(totals):
                miss = 'beyond_envelope'
            elif actual not in totals:
                miss = 'missing_total_band'
            else:
                miss = 'same_total_wrong_split'
        tracks[name] = {**scored, 'prediction_line': _quarter_line(predicted_line), 'top3_miss': miss}

    return {'match_id': row['match_id'], 'game_date': match_day, 'result': result,
            'result_issue': result_issue, 'line': line, 'line_issue': line_issue,
            'big_five': _big_five(row), 'common_total_push': push,
            'nonpush_quarter': result is not None and line is not None and round(4 * line) % 2 == 1 and not push,
            'tracks': tracks}


def _summarize(rows, outcomes, dates, draws, seed):
    planned = len(rows)
    resolved = sum(row['result'] is not None for row in rows)
    pushes = np.asarray([row['common_total_push'] for row in rows], dtype=bool)
    push_n = int(pushes.sum())
    tracks = {}
    for track_index, name in enumerate(TRACKS):
        model_rows = [row['tracks'][name] for row in rows]
        settlements = Counter(row['total_settlement'] for row in model_rows)
        metrics = {}
        for metric_index, metric in enumerate(METRICS):
            values = outcomes[:, track_index, metric_index]
            hits = int(np.count_nonzero(values == 1))
            effective_n = int(np.count_nonzero(values >= 0))
            issued = sum(metric in row['issued'] for row in model_rows)
            reasons = Counter(row['unscorable_reasons'][metric] for row in model_rows
                              if metric in row['unscorable_reasons'])
            target = 100 * ORIGINAL_TARGETS[metric]
            full_n = planned - push_n if metric == TOTAL else planned
            full_rate, full_ci = _pct(hits, full_n), _wilson(hits, full_n)
            resolved_n = resolved - push_n if metric == TOTAL else resolved
            effective_rate = _pct(hits, effective_n)
            metrics[metric] = {
                'hits': hits, 'effective_n': effective_n, 'rate_pct': effective_rate,
                'wilson_ci_95_pct': _wilson(hits, effective_n), 'target_pct': target,
                'delta_target_pp': None if effective_rate is None else effective_rate - target,
                'issued': issued, 'issued_coverage_pct': _pct(issued, planned),
                'coverage_pct': _pct(effective_n, planned), 'unscorable_reasons': dict(reasons),
                'whole_pushes': settlements['PUSH'] if metric == TOTAL else 0,
                'resolved_gate_n': resolved_n, 'resolved_gate_rate_pct': _pct(hits, resolved_n),
                'full_n': full_n, 'full_rate_pct': full_rate, 'full_wilson_ci_95_pct': full_ci,
                'full_delta_target_pp': None if full_rate is None else full_rate - target,
                'full_target_met': None if full_rate is None else full_rate >= target,
                'stably_above_target': None if full_ci is None else full_ci[0] > target,
            }
        tracks[name] = {'metrics': metrics, 'total_settlements': {key: settlements[key] for key in OUTCOMES}}

    paired = {name: {} for name in BASELINES}
    for metric_index, metric in enumerate(METRICS):
        scope = ~pushes if metric == TOTAL else np.ones(planned, dtype=bool)
        comparisons = _paired(outcomes[:, :, metric_index], dates, scope, draws, seed)
        for name in BASELINES:
            paired[name][metric] = comparisons[name]

    return {'match_ids': [row['match_id'] for row in rows], 'planned': planned, 'resolved': resolved,
            'unresolved': planned - resolved, 'match_dates': len(np.unique(dates)),
            'common_total_pushes': push_n, 'valid_actual_lines': sum(row['line'] is not None for row in rows),
            'result_issues': dict(Counter(row['result_issue'] for row in rows if row['result_issue'])),
            'actual_line_issues': dict(Counter(row['line_issue'] for row in rows if row['line_issue'])),
            'tracks': tracks, 'paired': paired}


def _tier_key(value):
    return str(value).removeprefix('top_').removesuffix('%')


def _ids(values, scope, description):
    if not isinstance(values, Sequence) or isinstance(values, (str, bytes)):
        raise ValueError(f'{description} must be an ordered sequence of match IDs')
    if any(not isinstance(mid, str) or mid not in scope for mid in values) or len(set(values)) != len(values):
        raise ValueError(f'{description} must contain distinct in-scope match IDs')
    return list(values)


def _thresholds(thresholds):
    if thresholds is None:
        return {}
    if not isinstance(thresholds, Mapping):
        raise ValueError('tier_thresholds must be a threshold mapping')
    result = {}
    for key, value in thresholds.items():
        tier = _tier_key(key)
        if tier not in ('50', '30', '20') or tier in result:
            raise ValueError('unknown or duplicate threshold tier')
        if not isinstance(value, Mapping):
            raise ValueError('a threshold must supply score, match_id and selected_n')
        score, mid, n = value.get('score'), value.get('match_id'), value.get('selected_n')
        if (isinstance(n, bool) or not isinstance(n, Integral) or n < 0
                or score is not None and (isinstance(score, bool) or not isinstance(score, Real)
                                          or not isfinite(score))
                or mid is not None and (not isinstance(mid, str) or not mid)):
            raise ValueError('invalid tier threshold')
        result[tier] = {'score': None if score is None else float(score), 'match_id': mid, 'selected_n': int(n)}
    return result


def _selection_membership(ordered_rows, tiers, selection_rule, require_common_cutoff):
    if not isinstance(tiers, Mapping):
        raise ValueError('tiers must map a rank tier to ordered match IDs')
    originals = {row['match_id']: row for row in ordered_rows}
    by_day = defaultdict(list)
    for mid, row in originals.items():
        by_day[row['game_date']].append(mid)
    days = sorted(by_day)
    groups = {}
    for key, values in tiers.items():
        tier = _tier_key(key)
        if tier not in TIERS or tier in groups:
            raise ValueError('unknown or duplicate tier')
        groups[tier] = _ids(values, originals, f'tier {tier}')
    if '100' in groups and set(groups['100']) != originals.keys():
        raise ValueError('tier 100 must include the complete panel')
    explicit_full_order = '100' in groups
    groups.setdefault('100', list(originals))
    previous = set(groups['100'])
    for tier in ('50', '30', '20'):
        if tier in groups:
            current = set(groups[tier])
            if not current <= previous:
                raise ValueError('confidence tiers must be nested')
            previous = current

    rule_summary = {'structure_verified': selection_rule is not None, 'clock_modes': {},
                    'as_of_verified_days': 0, 'reconstructed_cutoff_days': 0,
                    'requires_common_cutoff': require_common_cutoff}
    ranks = {}
    unavailable_days = set()
    if selection_rule is not None:
        if not isinstance(selection_rule, Mapping) or selection_rule.keys() != by_day.keys():
            raise ValueError('selection_rule must cover every match day exactly once')
        modes = Counter()
        for day in days:
            rule = selection_rule[day]
            if not isinstance(rule, Mapping):
                raise ValueError('day selection rule must be a mapping')
            scope = set(by_day[day])
            candidates = _ids(rule.get('candidate_ids'), scope, f'{day} candidates')
            eligible = _ids(rule.get('eligible_ids'), scope, f'{day} eligible IDs')
            selected = _ids(rule.get('selected_ids'), scope, f'{day} selected IDs')
            if (set(candidates) != scope or selected != eligible[:3]
                    or rule.get('eligible_for_three') is not (len(eligible) >= 3)):
                raise ValueError('daily selection must take the first three eligible fixtures without backfill')
            mode = rule.get('clock_mode')
            if mode == 'AS_OF':
                cutoff = _aware(rule.get('cutoff_at'))
                kickoff = [originals[mid].get('kickoff_at') for mid in candidates]
                availability = [originals[mid].get('available_at') for mid in eligible]
                registered = [originals[mid].get('batch_cutoff_at') for mid in candidates]
                reconstructed = rule.get('cutoff_basis') == RECONSTRUCTED_CUTOFF
                if (any(value is not None and cutoff >= _aware(value) for value in kickoff)
                        or any(value is not None and cutoff < _aware(value) for value in availability)
                        or any(value is not None and cutoff != _aware(value) for value in registered)):
                    raise ValueError('daily selection cutoff is incompatible with kickoff or availability')
                clocks_complete = all(value is not None for value in (*kickoff, *availability))
                if reconstructed:
                    if not clocks_complete:
                        raise ValueError('reconstructed cutoff requires kickoff and eligible quote timestamps')
                    if cutoff != min(map(_aware, kickoff)) - timedelta(microseconds=1):
                        raise ValueError('reconstructed cutoff must be one microsecond before earliest kickoff')
                    rule_summary['reconstructed_cutoff_days'] += 1
                if clocks_complete:
                    rule_summary['as_of_verified_days'] += 1
            elif mode == 'NO_COMMON_CUTOFF':
                if eligible or rule.get('cutoff_at') is not None:
                    raise ValueError('a day without common cutoff cannot select fixtures')
                unavailable_days.add(day)
            elif mode != 'HISTORICAL_DATE_PROXY' or require_common_cutoff:
                raise ValueError('daily selection requires an explicit clock mode')
            modes[mode] += 1
            ranks[day] = eligible
        rule_summary['clock_modes'] = dict(modes)
    elif require_common_cutoff:
        unavailable_days.update(days)
        ranks = dict.fromkeys(days, ())
        if days:
            rule_summary['clock_modes']['NO_COMMON_CUTOFF'] = len(days)
    elif explicit_full_order:
        ranks = defaultdict(list)
        for mid in groups['100']:
            ranks[originals[mid]['game_date']].append(mid)

    daily = {}
    for tier, values in groups.items():
        scoped_days = defaultdict(list)
        for mid in values:
            scoped_days[originals[mid]['game_date']].append(mid)
        membership = set(values)
        picked = {}
        for day in days:
            if tier == 'selected_three':
                selected = scoped_days[day]
                if (len(selected) > 3 or day in unavailable_days and selected
                        or selection_rule is not None and selected != ranks[day][:3]):
                    raise ValueError('selected_three must match the frozen daily rule with at most three fixtures')
            elif day in ranks:
                rank = ranks[day]
                qualified = [mid for mid in rank if mid in membership]
                if (selection_rule is not None and tier != '100' and day not in unavailable_days
                        and qualified != rank[:len(qualified)]):
                    raise ValueError('confidence tier must be a prefix of the frozen daily rank')
                selected = qualified[:3]
            else:
                selected = scoped_days[day][:3] if tier != '100' else []
            picked[day] = selected
        daily[tier] = picked

    if 'selected_three' not in groups:
        daily['selected_three'] = daily['100']
        groups['selected_three'] = [mid for day in days for mid in daily['100'][day]]
    elif selection_rule is None and not explicit_full_order:
        daily['100'] = daily['selected_three']
    return groups, daily, rule_summary


def _daily_summary(selection, row_index, outcomes, summarize, draws, seed):
    dates = np.arange(len(selection))
    first, last = (min(selection), max(selection)) if selection else (None, None)
    calendar_days = (date.fromisoformat(last) - date.fromisoformat(first)).days + 1 if first else 0
    date_outcomes = np.full((len(dates), len(TRACKS), len(METRICS)), -1, dtype=np.int8)
    with_three = 0
    for index, ids in enumerate(selection.values()):
        if len(ids) == 3:
            with_three += 1
            selected = outcomes[[row_index[mid] for mid in ids]]
            date_outcomes[index] = np.where((selected < 0).any(axis=0), -1, (selected == 1).all(axis=0))
    tracks = {}
    for index, name in enumerate(TRACKS):
        metrics = {}
        for m, metric in enumerate(METRICS):
            values = date_outcomes[:, index, m]
            hits, n = int(np.count_nonzero(values == 1)), int(np.count_nonzero(values >= 0))
            metrics[metric] = {'all_days': _rate(hits, len(dates)), 'three_match_days': _rate(hits, with_three),
                               'scorable_days': _rate(hits, n), 'calendar_days': _rate(hits, calendar_days)}
        tracks[name] = {'metrics': metrics}
    paired = {name: {} for name in BASELINES}
    for m, metric in enumerate(METRICS):
        comparison = _paired(date_outcomes[:, :, m], dates, np.ones(len(dates), dtype=bool), draws, seed)
        for name in BASELINES:
            paired[name][metric] = comparison[name]
    return {'all_days': len(dates), 'days_with_three': with_three, 'days_with_fewer': len(dates) - with_three,
            'calendar_days': calendar_days, 'first_date': first, 'last_date': last,
            'days_without_selection': sum(not mids for mids in selection.values()), 'selected_ids_by_date': selection,
            'per_match': summarize([mid for ids in selection.values() for mid in ids]),
            'tracks': tracks, 'paired': paired}


def _miss_summary(rows):
    result = {}
    for name in TRACKS:
        counts = Counter(row['tracks'][name]['top3_miss'] for row in rows)
        misses = len(rows) - counts.pop(None, 0)
        beyond = counts['beyond_envelope']
        gap = counts['missing_total_band']
        result[name] = {
            'misses': misses,
            'beyond_envelope': _rate(beyond, misses),
            'missing_total_band': _rate(gap, misses),
            'absent_from_displayed_totals': _rate(beyond + gap, misses),
            'same_total_wrong_split': _rate(counts['same_total_wrong_split'], misses),
        }
    return result


def _certified_checks(groups):
    checks = {}
    for name, expected in CERTIFIED_COUNTS.items():
        group = groups[name]
        scoped = group['planned']
        metrics = {track: group['tracks'][track]['metrics'] for track in TRACKS}
        market = {track: {'aligned_n': m[TOTAL]['issued'], 'settled_n': m[TOTAL]['effective_n'],
                          'pushes': m[TOTAL]['whole_pushes'], 'coverage_pct': m[TOTAL]['issued_coverage_pct']}
                  for track, m in metrics.items()}
        strict = (scoped > 0 and group['valid_actual_lines'] == group['resolved'] == scoped
                  and all(item['aligned_n'] == scoped and item['pushes'] == group['common_total_pushes']
                          and item['settled_n'] == scoped - item['pushes'] for item in market.values()))
        complete = all(value['effective_n'] == value['full_n'] for m in metrics.values() for value in m.values())
        checks[name] = {'expected_n': expected, 'observed_n': scoped, 'count_matches': scoped == expected,
                        'resolved_n': group['resolved'], 'valid_actual_lines': group['valid_actual_lines'],
                        'pushes': group['common_total_pushes'], 'coverage_complete': scoped > 0 and complete,
                        'strict_settlement_aligned': strict, 'tracks': market,
                        'count_and_coverage_pass': scoped == expected and strict and complete}
    return checks


def score_panel(rows, predictions, tiers, *, draws=BOOTSTRAP_DRAWS, seed=BOOTSTRAP_SEED,
                selection_rule=None, tier_thresholds=None, require_common_cutoff=False):
    """Return a JSON-compatible scorecard for caller-supplied, aligned fixtures.

    Each row has a unique match_id, Beijing game_date, home_goals, away_goals,
    and the verified actual total line. A prediction mapping at the same index
    supplies candidate, B0 and D1. Missing results and decisions remain in the
    full denominators; verified whole pushes leave the totals denominator.

    Tier values list match IDs in frozen rank order. For a verifiable ranking
    pass the ranker's complete daily selection_rule and its tier_thresholds.
    A selected match is scored on the same day and IDs for all three tracks.
    Set require_common_cutoff for certified selections to require source clocks.
    """
    if (isinstance(draws, bool) or not isinstance(draws, Integral) or draws < 1
            or isinstance(seed, bool) or not isinstance(seed, Integral) or seed < 0):
        raise ValueError('draws must be positive and seed must be a nonnegative integer')
    draws, seed = int(draws), int(seed)
    rows, predictions = list(rows), list(predictions)
    if len(rows) != len(predictions):
        raise ValueError('predictions must align one-to-one with rows')
    row_index, audit = {}, []
    for index, (row, forecasts) in enumerate(zip(rows, predictions)):
        mid = row.get('match_id') if isinstance(row, Mapping) else None
        if not isinstance(mid, str) or not mid.strip() or mid in row_index:
            raise ValueError('distinct nonempty match IDs are required')
        row_index[mid] = index
        audit.append(_audit_row(row, forecasts))

    groups, daily, rule = _selection_membership(rows, tiers, selection_rule, require_common_cutoff)
    thresholds = _thresholds(tier_thresholds)
    date_codes = np.unique([row['game_date'] for row in audit], return_inverse=True)[1]
    outcomes = np.full((len(rows), len(TRACKS), len(METRICS)), -1, dtype=np.int8)
    for index, row in enumerate(audit):
        for t, name in enumerate(TRACKS):
            for m, metric in enumerate(METRICS):
                value = row['tracks'][name]['outcomes'][metric]
                if value is not None:
                    outcomes[index, t, m] = int(value)

    summaries = {}

    def summarize(ids):
        indices = tuple(sorted(row_index[mid] for mid in ids))
        if indices not in summaries:
            indices_array = np.asarray(indices, dtype=np.intp)
            summaries[indices] = _summarize([audit[index] for index in indices], outcomes[indices_array],
                                            date_codes[indices_array], draws, seed)
        return summaries[indices]

    full = summarize(groups['100'])
    tier_metrics = {}
    tier_selection = {}
    for key in TIERS:
        if key in groups:
            tier_metrics[key] = {**summarize(groups[key]), 'match_ids': groups[key],
                                 'nominal_pct': int(key) if key.isdigit() else None,
                                 'threshold': thresholds.get(key),
                                 'cohort_coverage_pct': _pct(len(groups[key]), len(rows))}
            if key == 'selected_three' and daily[key] == daily['100']:
                tier_selection[key] = tier_selection['100']
            else:
                tier_selection[key] = _daily_summary(daily[key], row_index, outcomes, summarize, draws, seed)

    cohorts = {name: summarize([row['match_id'] for row in audit if row[name]])
               for name in ('big_five', 'nonpush_quarter')}
    candidate_metrics = full['tracks']['candidate']['metrics']
    rollout = {
        'scope': 'all_planned_matches', 'denominator': 'planned_minus_verified_whole_pushes_for_totals',
        'all_point_targets_met': all(value['full_target_met'] is True for value in candidate_metrics.values()),
        'all_stably_above_target': all(value['stably_above_target'] is True for value in candidate_metrics.values()),
        'tiers': {key: {field: value[field] for field in ('nominal_pct', 'threshold', 'planned', 'cohort_coverage_pct')}
                  for key, value in tier_metrics.items()},
    }
    return {'schema': SCHEMA, 'full': full, 'tiers': tier_metrics, 'cohorts': cohorts,
            'selection': {'rule': rule, 'by_tier': tier_selection}, 'top3_misses': _miss_summary(audit),
            'certified_scope_checks': _certified_checks({'full': full, **cohorts}), 'rollout': rollout,
            'bootstrap': {'unit': 'game_date', 'method': 'paired_date_block_percentile',
                          'confidence': .95, 'draws': draws, 'seed': seed}, 'rows': audit}


PANEL_LABELS = {'select': '选择段（开发诊断）', 'known_holdout': '已知历史留出段', 'final': '封存终段',
                'certified': '认证回放', 'incremental': '增量样本', 'increment': '增量样本'}
METRIC_LABELS = dict(zip(METRICS, ('第一比分', '三选比分', '胜平负', '实盘大小球全赢')))
TIER_LABELS = {'100': '全量', '50': '名义前50%', '30': '名义前30%', '20': '名义前20%',
               'selected_three': '每日精选'}
COHORT_LABELS = {'full': '认证全量', 'big_five': '五大联赛', 'nonpush_quarter': '非走盘四分之一盘口'}
TRACK_LABELS = {'candidate': '候选', 'B0': 'B0', 'D1': 'D1'}


def _cell(value):
    return str(value).replace('|', r'\|').replace('\n', '<br>')


def _table(headers, rows):
    return ['| ' + ' | '.join(headers) + ' |', '| ' + ' | '.join('---' for _ in headers) + ' |',
            *['| ' + ' | '.join(_cell(value) for value in row) + ' |' for row in rows]]


def _percent(value):
    return '—' if value is None else f'{value:.1f}%'


def _ci(interval, unit='%'):
    return '—' if interval is None else f'[{interval[0]:.1f}, {interval[1]:.1f}]{unit}'


def _rate_text(hits, n, pct, interval):
    return f'{hits}/{n} {_percent(pct)} {_ci(interval)}'


def _rate_cell(rate):
    return _rate_text(rate['hits'], rate['n'], rate['rate_pct'], rate['wilson_ci_95_pct'])


def _target_cell(summary):
    fixed = _rate_text(summary['hits'], summary['full_n'], summary['full_rate_pct'],
                       summary['full_wilson_ci_95_pct'])
    effective = _rate_text(summary['hits'], summary['effective_n'], summary['rate_pct'],
                           summary['wilson_ci_95_pct'])
    delta = summary['full_delta_target_pp']
    coverage = _percent(summary['coverage_pct'])
    issue_coverage = _percent(summary['issued_coverage_pct'])
    if delta is None:
        target = '目标差 —'
    else:
        status = '稳定超标' if summary['stably_above_target'] else (
            '点估计达标' if summary['full_target_met'] else '未达目标')
        target = f'目标差 {delta:+.1f}百分点 · {status}'
    return f'{fixed}<br>可结算 {effective}<br>覆盖 {coverage} · 发布 {issue_coverage}<br>{target}'


def _paired_cell(pair, unit='场'):
    def text(value):
        delta = '—' if value['delta_pp'] is None else f"{value['delta_pp']:+.1f}"
        return (f"{value['n']}{unit}，净{value['net']:+d}{unit} {_ci(value['date_block_ci_95_net'], unit)}"
                f"<br>{delta}百分点 {_ci(value['date_block_ci_95_pp'], '百分点')}")

    full = pair['full_denominator']
    if pair['common_n'] == full['n']:
        return text(pair)
    return f'共同 {text(pair)}<br>全分母 {text(full)}'


def _score_table(scopes):
    rows = []
    for label, group in scopes:
        for metric in METRICS:
            target = group['tracks']['candidate']['metrics'][metric]['target_pct']
            ranges = [_target_cell(group['tracks'][track]['metrics'][metric]) for track in TRACKS]
            pairs = [_paired_cell(group['paired'][track][metric]) for track in BASELINES]
            rows.append((f"{label} {group['planned']}场", f'{METRIC_LABELS[metric]} · {target:g}%', *ranges, *pairs))
    return _table(('范围', '指标与目标', '候选', 'B0', 'D1', '候选 − B0', '候选 − D1'), rows)


def _selection_tables(selection):
    rule = selection['rule']
    modes = {'AS_OF': '有赛前截止', 'HISTORICAL_DATE_PROXY': '历史日期代理',
             'NO_COMMON_CUTOFF': '缺原始共同截止'}
    counts = '，'.join(f'{modes[key]} {count}日' for key, count in rule['clock_modes'].items())
    note = '名单结构已核验。' if rule['structure_verified'] else '名单按传入顺序统计。'
    if rule['requires_common_cutoff'] and not rule['structure_verified']:
        note = '按认证回放的共同截止规则保留各日的覆盖分母。'
    if counts:
        note += f"按日时钟为{counts}。逐场可用时间及开球均可复核 {rule['as_of_verified_days']}日。"
    if rule['reconstructed_cutoff_days']:
        note += (f"其中 {rule['reconstructed_cutoff_days']}日使用同日最早开球前 1 微秒为重建共同截止，"
                 '仅纳入已在该时点取得报价的比赛。')
    groups, rows = [], []
    for tier in TIERS:
        if tier not in selection['by_tier']:
            continue
        daily = selection['by_tier'][tier]
        label = TIER_LABELS[tier]
        groups.append((label, daily['per_match']['planned'], daily['days_with_three'], daily['days_with_fewer'],
                       daily['days_without_selection'], daily['all_days'], daily['calendar_days']))
        for metric in METRICS:
            cells = []
            match = daily['per_match']
            for track in TRACKS:
                day_rate = daily['tracks'][track]['metrics'][metric]
                per_match = match['tracks'][track]['metrics'][metric]
                cell = '<br>'.join(f'{name} {_rate_cell(day_rate[key])}' for name, key in (
                    ('足三场', 'three_match_days'), ('可结算三场', 'scorable_days'), ('有赛事', 'all_days'),
                    ('自然日', 'calendar_days')))
                cells.append(cell + '<br>逐场 ' + _rate_text(per_match['hits'], per_match['full_n'],
                                                            per_match['full_rate_pct'], per_match['full_wilson_ci_95_pct']))
            rows.append((label, METRIC_LABELS[metric], *cells))
    return [note, '', *_table(('分层', '精选场次', '足三场日', '不足三场日', '零入选日', '有赛事日', '自然日'), groups),
            '', *_table(('分层', '指标', '候选', 'B0', 'D1'), rows)]


def _certified_table(checks):
    rows = []
    for name in CERTIFIED_COUNTS:
        check = checks[name]
        states = [check['tracks'][track] for track in TRACKS]
        tracks = [f"{state['aligned_n']}同线 / {state['settled_n']}非走盘 · {_percent(state['coverage_pct'])}"
                  for state in states]
        rows.append((COHORT_LABELS[name], check['expected_n'], check['observed_n'], check['resolved_n'],
                     check['valid_actual_lines'], check['pushes'], *tracks,
                     '通过' if check['strict_settlement_aligned'] else '未通过',
                     '通过' if check['count_and_coverage_pass'] else '未通过'))
    return _table(('范围', '登记场次', '实际场次', '合格赛果', '实际线', '整盘走水', '候选', 'B0', 'D1',
                   '严格结算对齐', '场次及四项覆盖'), rows)


def render_report(panels, *, generated_at=None, metadata=None):
    """Render score_panel outputs keyed by phase into a Chinese Markdown report."""
    lines = ['# 第一阶段足球预测评估', '']
    if generated_at is not None:
        local = _aware(generated_at).astimezone(BEIJING)
        lines.extend([f"生成于北京时间 {local.strftime('%Y-%m-%d %H:%M:%S')}（UTC+8）。", ''])
    if metadata:
        lines.extend(f'- {_cell(key)} · {_cell(value)}' for key, value in metadata.items())
    if panels.get('schema') == SCHEMA:
        panels = {'评估样本': panels}
    phase_order = dict.fromkeys((*PANEL_LABELS, *panels))
    for key in phase_order:
        if key not in panels:
            continue
        panel = panels[key]
        lines.extend(['', f'## {PANEL_LABELS.get(key, _cell(key))}', ''])
        if panel is None:
            lines.append('本阶段暂无可结算输入。')
            continue
        full = panel['full']
        bootstrap = panel['bootstrap']
        rollout = panel['rollout']
        lines.extend([f"全量共 {full['planned']} 场，合格赛果 {full['resolved']} 场，整盘走水 {full['common_total_pushes']} 场。"
                      f"按比赛日配对重采样 {bootstrap['draws']} 次，种子 {bootstrap['seed']}。",
                      f"全量四项目标点估计{'均达标' if rollout['all_point_targets_met'] else '未全部达标'}，"
                      f"Wilson 下限{'均稳定超标' if rollout['all_stably_above_target'] else '未全部稳定超标'}。",
                      '', '### 全量逐场', '', *_score_table([('全量', full)])])
        tiers = panel['tiers']
        thresholds = []
        for tier in TIERS:
            if tier not in tiers:
                continue
            group = tiers[tier]
            gate = group['threshold']
            score = '—' if gate is None or gate['score'] is None else f"{gate['score']:.8g}"
            thresholds.append((TIER_LABELS[tier], score, (gate or {}).get('match_id') or '—',
                               (gate or {}).get('selected_n', '—'), group['planned'],
                               _percent(group['cohort_coverage_pct'])))
        lines.extend(['', '### 冻结置信分层', '', *_table(('范围', '冻结阈值', '阈值并列边界', '选择段入层',
                                                           '本段入层', '本段实际覆盖'), thresholds)])
        tier_scopes = [(TIER_LABELS[tier], tiers[tier]) for tier in ('50', '30', '20') if tier in tiers]
        if tier_scopes:
            lines.extend(['', *_score_table(tier_scopes)])
        lines.extend(['', '### 每日精选逐场及三场全中（3/3）', '', *_score_table([('每日精选', tiers['selected_three'])]),
                      '', *_selection_tables(panel['selection'])])
        if key == 'certified':
            lines.extend(['', '### 认证样本与盘口对齐', '', *_certified_table(panel['certified_scope_checks']),
                          '', *_score_table([(COHORT_LABELS[name], group) for name, group in panel['cohorts'].items()])])
        miss_rows = []
        for track in TRACKS:
            miss = panel['top3_misses'][track]
            miss_rows.append((TRACK_LABELS[track], miss['misses'], *[_rate_cell(miss[name]) for name in (
                'beyond_envelope', 'missing_total_band', 'absent_from_displayed_totals', 'same_total_wrong_split')]))
        settlement_rows = [(TRACK_LABELS[track], *[full['tracks'][track]['total_settlements'][state]
                                                   for state in OUTCOMES]) for track in TRACKS]
        lines.extend(['', '### 全量大小球结算', '', *_table(('模型', '全赢', '半赢', '走水', '半输', '全输'), settlement_rows),
                      '', '### 三选比分失误分解', '',
                      *_table(('模型', '未命中', '超出总球上下界', '上下界内缺总球档', '展示总球档未覆盖',
                               '总球档覆盖且主客拆分错'), miss_rows),
                      '', '用户提供的既往比例为 70.2%。上表以本段可结算且三选比分未命中的场次重算。'])

    lines.extend(['', '## 复算口径', '',
                  '- 全分母命中率为 `100 × 命中场次 / 全分母场次`。大小球全分母从计划场次扣除已核实的整盘走水。'
                  '可结算率使用已出有效预测且赛果可结算的场次。覆盖率为可结算场次除以计划场次。',
                  '- 亚洲四分之一盘口拆成相邻两条相差半球的盘口，各结算一半。两半都赢计全赢，半赢计入非走盘分母。'
                  '实盘方向必须使用该场同一条合格盘口。',
                  '- Wilson 95% 区间取 `[(p + z²/(2n)) ± z√(p(1−p)/n + z²/(4n²))] / (1+z²/n)`，'
                  '其中 `z=1.959964`。全分母点估计减目标得到目标差，区间下限严格高于目标记为稳定超标。',
                  '- 对每条基线计算 `净增场 = 候选独中 − 基线独中` 和 `净增百分点 = 100 × 净增场 / 配对分母`。'
                  '从同一分母内有记录的比赛日等概率有放回抽取同样多的整日，保留抽中日全部比赛。'
                  '各次重算净场和百分点并取各自的 2.5% 与 97.5% 分位。共同分母要求两轨均可结算。'
                  '全分母将缺项保留为零命中。',
                  '- 每日按冻结顺序取最多三场，所有模型使用同一名单。足三场日率为三场全中日除以足三场日，'
                  '有赛事日率用全量有比赛的日数，自然日率用首末比赛日之间含首尾的日数。'
                  '可结算三场日要求三场均有该项可结算结果。比赛日按北京时间（UTC+8）展示。',
                  '- 三选比分的实际总球低于展示最小值或高于最大值，计入超出总球上下界。'
                  '位于上下界内且未出现在三个展示总球值中，计入缺总球档。两类合计为展示总球档未覆盖。', ''])
    return '\n'.join(lines)
