"""Read-only review diagnostics for frozen alerts, score probabilities and total directions."""
from bisect import bisect_right
from collections import Counter


PRIMARY_PROBABILITY_CUTS = (0.10, 0.15, 0.20)
PRIMARY_PROBABILITY_BUCKETS = ('lt_10_pct', '10_to_15_pct', '15_to_20_pct', 'gte_20_pct', 'unknown')
HS_BUCKETS = {
    'none': 'low_mid',
    'watch': 'low_mid',
    'high': 'high',
}
TOTAL_OUTCOMES = ('win', 'half_win', 'push', 'half_loss', 'loss')
MISSING_PAIR_LABELS = {
    'MODEL_UNAVAILABLE': '原模型未出预测',
    'MISSING_OR_INVALID_MODEL_LINE': '原模型盘线缺失或无效',
    'MISSING_OR_INCONSISTENT_FROZEN_DIRECTIONS': '冻结方向缺失或冲突',
    'MISSING_VERIFIED_MODEL_QUOTE': '原模型报价缺少核验证据',
    'MODEL_QUOTE_LINE_MISMATCH': '原模型盘线与报价不一致',
    'NO_CERTIFIED_REGULATION_RESULT': '缺少经核验的 90 分钟赛果',
}


def _valid_line(line):
    return type(line) in (int, float) and 0 <= line <= 20 and float(line * 4).is_integer()


def _model_quote(row):
    quote = row.get('model_total_quote')
    if (isinstance(quote, dict) and quote.get('verified') is True
            and row.get('match_id') and quote.get('match_id') == row['match_id']
            and _valid_line(quote.get('line'))
            and all(isinstance(quote.get(key), str) and quote[key].strip()
                    for key in ('bookmaker', 'source_url'))):
        return quote
    return None


def _primary_probability_bucket(row):
    probability = row.get('primary_probability')
    if (row['status'] != 'AVAILABLE' or not row.get('predicted_primary')
            or row.get('predicted_primary') != row.get('underlying_model_primary')
            or type(probability) not in (int, float) or not 0 <= probability <= 1):
        return 'unknown'
    return PRIMARY_PROBABILITY_BUCKETS[bisect_right(PRIMARY_PROBABILITY_CUTS, probability)]


def _cohort_kpis(summary, batch_count, safe_rate):
    cohort_count = summary['total_batch_count']

    def coverage(evaluated_count):
        return {
            'cohort_coverage': safe_rate(evaluated_count, cohort_count),
            'batch_coverage': safe_rate(evaluated_count, batch_count),
        }

    scores = {}
    for metric in ('top1', 'top3', 'wdl'):
        evaluated = summary[f'{metric}_evaluated_count']
        scores[metric] = {
            'hits': summary[f'{metric}_hits'],
            'evaluated_count': evaluated,
            'rate': summary[f'{metric}_rate'],
            **coverage(evaluated),
        }
    totals = summary['asian_total']
    scores['asian_total'] = {
        'evaluated_count': totals['evaluated_count'],
        'non_push_count': totals['non_push_count'],
        'strict_full_win_rate': totals['strict_full_win_rate'],
        **{outcome: totals[outcome] for outcome in TOTAL_OUTCOMES},
        **coverage(totals['evaluated_count']),
    }
    return scores


def _cohort_summary(rows, batch_count, summarize_rows, safe_rate):
    all_available = summarize_rows(rows, require_formal_kpi=False)
    formal = summarize_rows(rows, require_formal_kpi=True)
    return {
        'batch_count': len(rows),
        'population_count': batch_count,
        'batch_coverage': safe_rate(len(rows), batch_count),
        'settled_count': all_available['settled_batch_count'],
        'formal_eligible_count': formal['eligible_count'],
        'model_quote_count': sum(r['diagnostic_model_quote_available'] for r in rows),
        'all': _cohort_kpis(all_available, batch_count, safe_rate),
        'formal': _cohort_kpis(formal, batch_count, safe_rate),
    }


def _settle_flip_match(row, model_total, quote, settle):
    line = model_total.get('line')
    strict = model_total.get('strict_full_win_direction')
    legacy = model_total.get('legacy_net_direction')
    goals = row.get('actual_total_goals')
    match = {
        'match_id': row['match_id'],
        'freeze_id': row.get('freeze_id'),
        'line': line if _valid_line(line) else None,
        'quote': (
            {key: quote.get(key) for key in ('line', 'bookmaker', 'source_url', 'quoted_at', 'source_sha256')}
            if quote is not None else None
        ),
        'strict_direction': strict if strict in ('over', 'under') else None,
        'legacy_direction': legacy if legacy in ('over', 'under') else None,
        'formal_kpi_eligible': row['formal_kpi_eligible'] is True and row['status'] == 'AVAILABLE',
        'actual_total_goals': goals if row['settled'] is True else None,
        'status': 'paired',
        'strict_outcome': None,
        'legacy_outcome': None,
    }
    if row['status'] != 'AVAILABLE':
        match['status'] = 'MODEL_UNAVAILABLE'
    elif match['line'] is None:
        match['status'] = 'MISSING_OR_INVALID_MODEL_LINE'
    elif not match['strict_direction'] or not match['legacy_direction'] or strict == legacy:
        match['status'] = 'MISSING_OR_INCONSISTENT_FROZEN_DIRECTIONS'
    elif quote is None:
        match['status'] = 'MISSING_VERIFIED_MODEL_QUOTE'
    elif quote['line'] != line:
        match['status'] = 'MODEL_QUOTE_LINE_MISMATCH'
    elif row['settled'] is not True or type(goals) is not int or goals < 0:
        match['status'] = 'NO_CERTIFIED_REGULATION_RESULT'
    else:
        match['strict_outcome'] = settle(goals, line, strict)
        match['legacy_outcome'] = settle(goals, line, legacy)
    return match


def _flip_summary(matches, flag_counts, safe_rate):
    paired = [m for m in matches if m['status'] == 'paired']
    missing = Counter(m['status'] for m in matches if m['status'] != 'paired')
    strict = Counter(m['strict_outcome'] for m in paired)
    legacy = Counter(m['legacy_outcome'] for m in paired)
    # A shared line and result imply either both sides push or neither does.
    effective_count = len(paired) - strict['push']
    delta = strict['win'] - legacy['win']
    return {
        'batch_count': sum(flag_counts.values()),
        'flag_counts': dict(flag_counts),
        'paired_count': len(paired),
        'non_push_count': effective_count,
        'paired_coverage': safe_rate(len(paired), flag_counts['true']),
        'missing_evidence_counts': dict(sorted(missing.items())),
        'strict': {outcome: strict[outcome] for outcome in TOTAL_OUTCOMES},
        'legacy': {outcome: legacy[outcome] for outcome in TOTAL_OUTCOMES},
        'strict_full_win_rate': safe_rate(strict['win'], effective_count),
        'legacy_full_win_rate': safe_rate(legacy['win'], effective_count),
        'net_full_wins': delta if effective_count else None,
        'full_win_rate_delta': safe_rate(delta, effective_count),
    }


def review_market_diagnostics(rows):
    """Summarize existing scored rows using only the frozen line, quote and flags."""
    # The archive evaluator imports this module to attach diagnostics to its report.
    from .freeze_archive_review import _safe_rate, _summarize_rows, settle_asian_total

    alert_groups = {key: [] for key in ('full_batch', 'low_mid', 'high', 'unknown')}
    probability_groups = {key: [] for key in PRIMARY_PROBABILITY_BUCKETS}
    flag_counts = dict.fromkeys(('true', 'false', 'unknown'), 0)
    formal_flag_counts = flag_counts.copy()
    flip_matches = []

    for row in rows:
        quote = _model_quote(row)
        diagnostic_row = dict(row, diagnostic_model_quote_available=quote is not None)
        display_line = row.get('predicted_total_line')
        if quote is None or not _valid_line(display_line) or quote['line'] != display_line:
            diagnostic_row['asian_total_outcome'] = None
        alert_groups['full_batch'].append(diagnostic_row)
        hs_level = row.get('high_scoring_alert_level')
        hs_bucket = HS_BUCKETS.get(hs_level, 'unknown') if isinstance(hs_level, str) else 'unknown'
        alert_groups[hs_bucket].append(diagnostic_row)
        probability_groups[_primary_probability_bucket(row)].append(diagnostic_row)

        model_total = row.get('model_full_win_total')
        flag = model_total.get('quarter_line_asymmetry_flip') if isinstance(model_total, dict) else None
        flag_key = str(flag).lower() if type(flag) is bool else 'unknown'
        flag_counts[flag_key] += 1
        if row['formal_kpi_eligible'] is True and row['status'] == 'AVAILABLE':
            formal_flag_counts[flag_key] += 1
        if flag is True:
            flip_matches.append(_settle_flip_match(row, model_total, quote, settle_asian_total))

    batch_count = len(alert_groups['full_batch'])

    def summarize(groups):
        return {
            key: _cohort_summary(cohort, batch_count, _summarize_rows, _safe_rate)
            for key, cohort in groups.items()
        }

    return {
        'high_scoring_alert': summarize(alert_groups),
        'primary_probability': {
            'thresholds': list(PRIMARY_PROBABILITY_CUTS),
            'buckets': summarize(probability_groups),
        },
        'quarter_line_asymmetry_flip': {
            'all': _flip_summary(flip_matches, flag_counts, _safe_rate),
            'formal': _flip_summary(
                [m for m in flip_matches if m['formal_kpi_eligible']], formal_flag_counts, _safe_rate,
            ),
            'matches': flip_matches,
        },
    }


def _cohort_table(groups, labels, fmt_pct):
    lines = [
        '| 分组 | 口径 | 全批覆盖 / 已完场 / 有原报价 | Top1 | Top3 | 胜平负 | 大小球全赢 |',
        '| --- | --- | --- | --- | --- | --- | --- |',
    ]
    for key, label in labels.items():
        group = groups[key]
        population_count = group['population_count']
        group_info = (
            f"{group['batch_count']}/{population_count}（{fmt_pct(group['batch_coverage'])}）"
            f" / {group['settled_count']} / {group['model_quote_count']}"
        )
        for scope, scope_label in (('all', '全部可评'), ('formal', '正式')):
            stats = group[scope]
            cells = []
            for metric in ('top1', 'top3', 'wdl'):
                score = stats[metric]
                cells.append(
                    f"{score['hits']}/{score['evaluated_count']}（{fmt_pct(score['rate'])}），"
                    f"覆盖 {fmt_pct(score['batch_coverage'])}"
                )
            totals = stats['asian_total']
            cells.append(
                f"{totals['win']}/{totals['non_push_count']}（{fmt_pct(totals['strict_full_win_rate'])}），"
                f"覆盖 {totals['evaluated_count']}/{population_count}（{fmt_pct(totals['batch_coverage'])}）"
            )
            lines.append(f"| {label} | {scope_label} | {group_info} | " + ' | '.join(cells) + ' |')
    return lines


def market_diagnostics_markdown(diagnostics):
    """Render HS, probability and same-quote total diagnostics in Chinese Markdown."""
    from .freeze_archive_review import _fmt_pct

    lines = [
        '',
        '## 冻结市场诊断',
        '',
        '### HS 低中预警与全批对照',
        '',
        '低中预警包含冻结的 `none` 与 `watch`。覆盖率以全批冻结数为分母，大小球覆盖包含走盘。',
        '',
    ]
    lines.extend(_cohort_table(
        diagnostics['high_scoring_alert'],
        {'full_batch': '全批', 'low_mid': 'HS 低中', 'high': 'HS 高', 'unknown': 'HS 未知'},
        _fmt_pct,
    ))
    lines.extend([
        '',
        '### 首选比分冻结概率分档',
        '',
        '分档使用实际展示首选对应的冻结单格概率。覆盖率以全批冻结数为分母。',
        '',
    ])
    lines.extend(_cohort_table(
        diagnostics['primary_probability']['buckets'],
        {'lt_10_pct': '<10%', '10_to_15_pct': '10%–<15%', '15_to_20_pct': '15%–<20%',
         'gte_20_pct': '≥20%', 'unknown': '未知'},
        _fmt_pct,
    ))
    lines.extend([
        '',
        '### 大小球改边同场对照',
        '',
        '同场配对使用原模型冻结的 `quarter_line_asymmetry_flip=True`、同一盘线和报价，以及经核验的 90 分钟赛果。',
        '',
        '| 口径 | 改边 / 未改边 / 未知 | 可配对 / 改边 | 非走盘 | 现行（全赢 / 半赢 / 走 / 半输 / 全输） | 旧方向（同序） | 全赢率（现行 / 旧） | 净增全赢与全赢率差 |',
        '| --- | --- | --- | --- | --- | --- | --- | --- |',
    ])
    flip = diagnostics['quarter_line_asymmetry_flip']
    missing_evidence = []
    for scope, label in (('all', '全批'), ('formal', '正式')):
        stats = flip[scope]
        flags = stats['flag_counts']
        strict, legacy = (' / '.join(str(stats[key][outcome]) for outcome in TOTAL_OUTCOMES)
                          for key in ('strict', 'legacy'))
        net = stats['net_full_wins']
        change = (
            f"{net:+d}（{stats['full_win_rate_delta'] * 100:+.1f} 个百分点）"
            if net is not None else '证据不足'
        )
        lines.append(
            f"| {label} | {flags['true']} / {flags['false']} / {flags['unknown']} "
            f"| {stats['paired_count']}/{flags['true']}（{_fmt_pct(stats['paired_coverage'])}） "
            f"| {stats['non_push_count']} | {strict} | {legacy} "
            f"| {_fmt_pct(stats['strict_full_win_rate'])} / {_fmt_pct(stats['legacy_full_win_rate'])} "
            f"| {change} |"
        )
        if stats['missing_evidence_counts']:
            reasons = '、'.join(
                f'{MISSING_PAIR_LABELS[reason]} {count} 场'
                for reason, count in stats['missing_evidence_counts'].items()
            )
            missing_evidence.append(f'- {label}未配对包括{reasons}。')
    if missing_evidence:
        lines.extend(['', *missing_evidence])
    return lines
