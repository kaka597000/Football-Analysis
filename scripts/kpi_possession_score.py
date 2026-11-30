"""Review sealed paired possession forecasts against their registered panel labels."""

import argparse
from collections import Counter
from datetime import date
import gzip
from hashlib import sha256
import json
from math import fsum, isfinite
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'runtime'), str(ROOT)]

from publication import deliver
from research_program.future_validation import write_new
from research_program.kpi_local_market_shape import LEAGUES
from research_program.kpi_stage1_scorecard import _paired, build_scorecard
from research_program.kpi_targets import ORIGINAL_TARGETS


PANELS = ('selection', 'supplementary', '2025-26', '2026-27', 'certified_archive')
ARMS = ('sum', 'pos')
CONTROLS = ('B0', 'sharp')
MODELS = (*ARMS, *CONTROLS)
METRIC_FIELDS = {'score_top1': 'primary', 'score_top3': 'top3', 'wdl': 'wdl', 'actual_ou': 'total_direction'}
LABELS = ('home_goals', 'away_goals', 'actual', 'result')
TOTAL = 'actual_ou'
EVALUATED = 'EVALUATED'
ZERO_TRIGGER = 'REJECTED_NO_FEATURE_TRIGGER'
EMPTY_GROUP = 'NOT_EVALUATED_EMPTY_POPULATION'
PARTIAL_REJECTION = 'PARTIALLY_REJECTED_NO_FEATURE_TRIGGER'
# Original #135 input manifests for the byte-for-byte review replay.
LEGACY_MANIFEST_SHAS = {
    'panel_manifest_sha256': 'c5308d094cb059fe4a25d89972c84e5bce57d2b02eb0542fd88875708e63b5c1',
    'sealed_manifest_sha256': '69f56b0abee1db073bc5b122c061ae5e92e9c4e824d00ce1a6d4246b841d8ff4',
}


def _json(path):
    content = path.read_bytes()
    return json.loads(content), sha256(content).hexdigest()


def _verified_rows(root, filenames, name):
    content = (root / name).read_bytes()
    if filenames.get(name) != sha256(content).hexdigest():
        raise ValueError(f'checksum mismatch for {name}')
    return [json.loads(line) for line in gzip.decompress(content).splitlines()]


def _by_id(rows, name, expected):
    indexed = {}
    for row in rows:
        match_id = row.get('match_id') if isinstance(row, dict) else None
        if not isinstance(match_id, str) or not match_id.strip() or match_id in indexed:
            raise ValueError(f'distinct fixture IDs required in {name}')
        indexed[match_id] = row
    if len(indexed) != expected:
        raise ValueError(f'{name} differs from the registered row count')
    return indexed


def _recorded_team_sides(prediction):
    history = prediction.get('history')
    if not isinstance(history, dict):
        return
    for side in ('home', 'away'):
        record = history.get(side)
        if isinstance(record, dict) and type(record.get('uses_shots')) is bool:
            yield record


def _has_native_window(record, match_id):
    source, prior_ids = record.get('source'), record.get('match_ids')
    return (isinstance(source, str) and bool(source.strip()) and isinstance(prior_ids, list)
            and len(prior_ids) == 6 and all(isinstance(mid, str) and mid.strip() for mid in prior_ids)
            and len(set(prior_ids)) == 6 and match_id not in prior_ids)


def _validate_forecast(market, prediction, *, legacy_replay):
    match_id = market['match_id']
    cohort, day = market.get('cohort'), market.get('game_date')
    if (not isinstance(cohort, str) or not cohort.strip() or not isinstance(day, str)
            or date.fromisoformat(day).isoformat() != day
            or (cohort, day) != (prediction.get('cohort'), prediction.get('game_date'))):
        raise ValueError(f'sealed forecast identity differs from the panel for {match_id}')
    if any(key in market or key in prediction for key in LABELS):
        raise ValueError(f'target labels must be separate from the sealed inputs for {match_id}')
    for model in MODELS:
        if (model not in prediction or prediction[model] is not None
                and (not isinstance(prediction[model], dict) or any(key in prediction[model] for key in LABELS))):
            raise ValueError(f'invalid sealed {model} forecast for {match_id}')
    active, route = prediction.get('active_sides'), prediction.get('route')
    if type(active) is not int or active not in (0, 1, 2) or not isinstance(route, str) or not route.strip():
        raise ValueError(f'active sides and fallback route required for {match_id}')
    for field in ('aggregate_total_direction', 'lambda_delta'):
        if prediction.get(field) is not None and not isinstance(prediction[field], dict):
            raise ValueError(f'invalid sealed {field} record for {match_id}')
    if legacy_replay:
        return
    sides = list(_recorded_team_sides(prediction))
    native = [record for record in sides if record['uses_shots']]
    if len(native) != active or active and len(sides) != 2:
        raise ValueError(f'sealed history contradicts active sides for {match_id}')
    if active and (cohort not in LEAGUES or any(prediction[arm] is None for arm in ARMS)
                   or not all(_has_native_window(record, match_id) for record in native)):
        raise ValueError(f'active sides require native source, six distinct prior IDs and both arms for {match_id}')
    aggregate = prediction.get('aggregate_total_direction') or {}
    if not active and (prediction['sum'] != prediction['pos'] or aggregate.get('sum') != aggregate.get('pos')):
        raise ValueError(f'zero active sides require common fallback predictions for {match_id}')


def _preflight(panels, forecasts, panel_names, *, legacy_replay):
    panel_manifest, panel_sha = _json(panels / 'manifest.json')
    sealed, forecast_sha = _json(forecasts / 'manifest.json')
    policy = sealed.get('label_policy')
    if (sealed.get('target_labels_used_for_scoring') is not False
            or sealed.get('labels_opened_for_scoring') is not False or not isinstance(policy, str) or not policy.strip()
            or not isinstance(sealed.get('files'), dict)):
        raise ValueError('sealed forecasts must record the target-label separation policy')
    manifests = {'panel_manifest_sha256': panel_sha, 'sealed_manifest_sha256': forecast_sha}
    if legacy_replay and manifests != LEGACY_MANIFEST_SHAS:
        raise ValueError('legacy replay requires the exact original published panel and forecast manifests')

    checked = {}
    for name in panel_names:
        plan = panel_manifest['panels'][name]
        files, expected = plan['files'], plan['n']
        if type(expected) is not int or expected < 1:
            raise ValueError(f'positive registered row count required for {name}')
        inputs_name, forecast_name = f'{name}-inputs.jsonl.gz', f'{name}.jsonl.gz'
        inputs = _by_id(_verified_rows(panels, files, inputs_name), inputs_name, expected)
        picks = _by_id(_verified_rows(forecasts, sealed['files'], forecast_name), forecast_name, expected)
        if inputs.keys() != picks.keys():
            raise ValueError(f'forecast fixture universe differs for {name}')
        for mid, market in inputs.items():
            _validate_forecast(market, picks[mid], legacy_replay=legacy_replay)
        if 'by_cohort' in plan and Counter(row['cohort'] for row in inputs.values()) != plan['by_cohort']:
            raise ValueError(f'league populations differ from the panel manifest for {name}')
        checked[name] = (inputs, picks)
    return checked, panel_manifest['panels'], {**manifests, 'label_policy': policy}


def _read_labels(panels, panel_specs, checked):
    labels = {}
    for name, (inputs, _) in checked.items():
        filename = f'{name}-labels.jsonl.gz'
        rows = _by_id(_verified_rows(panels, panel_specs[name]['files'], filename), filename, len(inputs))
        if rows.keys() != inputs.keys():
            raise ValueError(f'label fixture universe differs for {name}')
        labels[name] = rows
    return labels


def _named_line(row):
    if row.get('market_available', True) is not True:
        return None
    return row.get('line')


def _aggregate_line(row):
    prices = row.get('aggregate_total_prices')
    if (row.get('aggregate_line') == 2.5 and isinstance(prices, dict) and set(prices) == {'over', 'under'}
            and all(type(value) in (float, int) and isfinite(value) and value > 1 for value in prices.values())):
        return 2.5
    return None


def _result_row(market, label):
    basis = market.get('score_basis', 'regulation_90')
    if basis == 'regulation_90':
        basis = label.get('score_basis', basis)
    return {**{key: market[key] for key in ('match_id', 'cohort', 'game_date')},
            'home_goals': label.get('home_goals'), 'away_goals': label.get('away_goals'),
            'score_basis': basis, 'line': _named_line(market)}


def _is_quarter(line):
    return (type(line) in (float, int) and isfinite(line) and line >= 0
            and (4 * float(line)).is_integer() and not (2 * float(line)).is_integer())


def _candidate_evaluation(rows, forecasts):
    triggered = inactive_sides = 0
    routes, reasons = Counter(), Counter()
    for row in rows:
        frozen = forecasts[row['match_id']]
        active = frozen['active_sides']
        triggered += active > 0
        inactive_sides += 2 - active
        if not active:
            routes[frozen['route']] += 1
        for record in _recorded_team_sides(frozen):
            reason = record.get('fallback_reason')
            if not record['uses_shots'] and isinstance(reason, str) and reason.strip():
                reasons[reason] += 1

    status = EVALUATED if triggered else ZERO_TRIGGER
    return {'status': status if rows else EMPTY_GROUP, 'feature_triggered_matches': triggered,
            'total_matches': len(rows), 'feature_trigger_rate_pct': 100 * triggered / len(rows) if rows else None,
            'fallback_routes': dict(sorted(routes.items())),
            'fallback_route_pct_of_all_matches': {route: 100 * count / len(rows)
                                                 for route, count in sorted(routes.items())},
            'fallback_reason': {'recorded_team_sides': dict(sorted(reasons.items())),
                                'unrecorded_team_sides': inactive_sides - sum(reasons.values())},
            'out_of_scope_matches': sum(row['cohort'] not in LEAGUES for row in rows)}


def _decision_changes(audit, forecasts):
    changes = {metric: {'common_n': 0, 'changed': 0} for metric in ORIGINAL_TARGETS}
    lambdas = {'home': [], 'away': []}
    routes = Counter()
    activation = dict.fromkeys(('0', '1', '2'), 0)
    for row in audit:
        frozen = forecasts[row['match_id']]
        routes[frozen['route']] += 1
        activation[str(frozen['active_sides'])] += 1
        for metric, field in METRIC_FIELDS.items():
            if all(metric in row['tracks'][arm]['issued'] for arm in ARMS):
                changes[metric]['common_n'] += 1
                changes[metric]['changed'] += frozen['pos'][field] != frozen['sum'][field]
        delta = frozen.get('lambda_delta') or {}
        for side, values in lambdas.items():
            value = delta.get(side)
            if type(value) in (int, float) and isfinite(value):
                values.append(value)
    return {'pos_vs_sum': changes, 'by_route': dict(sorted(routes.items())), 'active_sides': activation,
            'lambda_pos_minus_sum': {side: {'n': len(values), 'mean': fsum(values) / len(values) if values else None}
                                     for side, values in lambdas.items()}}


def _score_group(rows, forecasts, *, legacy_replay):
    evaluation = None if legacy_replay else _candidate_evaluation(rows, forecasts)
    compare_candidate = evaluation is None or evaluation['status'] == EVALUATED
    candidate, baselines = ('pos', ('sum', *CONTROLS)) if compare_candidate else ('B0', ('sharp',))
    predictions = {model: {row['match_id']: forecasts[row['match_id']][model] for row in rows}
                   for model in (candidate, *baselines)}
    card = build_scorecard(rows, predictions, candidate=candidate, baselines=baselines)
    audit = card.pop('rows')
    pairs = card.pop('paired')
    card.pop('candidate')
    if compare_candidate:
        sum_pairs = {control: {metric: _paired(audit, 'sum', control, metric) for metric in ORIGINAL_TARGETS}
                     for control in CONTROLS}
        card['paired'] = {'pos': pairs, 'sum': sum_pairs}
        card['decision_audit'] = _decision_changes(audit, forecasts)
    if evaluation is not None:
        card['candidate_evaluation'] = evaluation
    return card


def _score_aggregate(rows, markets, forecasts, resolved, *, legacy_replay):
    aggregate = [dict(row, line=_aggregate_line(markets[row['match_id']])) for row in rows]
    line_available = [row for row in aggregate if row['line'] is not None]
    result = {'basis': 'LEGACY_TWO_SIDED_MARKET_AVERAGE_2_5', 'planned': len(rows), 'resolved': resolved,
              'line_available': len(line_available)}
    if not legacy_replay:
        evaluation = _candidate_evaluation(line_available, forecasts)
        result['candidate_evaluation'] = evaluation
        if evaluation['status'] != EVALUATED:
            return result
    picks = {arm: {mid: {'line': frozen.get('aggregate_line'),
                         'total_direction': (frozen.get('aggregate_total_direction') or {}).get(arm)}
                   for mid, frozen in forecasts.items()} for arm in ARMS}
    card = build_scorecard(aggregate, picks, candidate='pos', baselines=('sum',))
    result['tracks'] = {arm: {'metrics': {TOTAL: track['metrics'][TOTAL]}, 'total_settlements': track['total_settlements']}
                        for arm, track in card['tracks'].items()}
    result['paired'] = {'pos': {'sum': {TOTAL: card['paired']['sum'][TOTAL]}}}
    return result


def _score_panel(name, markets, labels, forecasts, *, legacy_replay):
    rows = [_result_row(market, labels[mid]) for mid, market in markets.items()]

    def score_group(group):
        return _score_group(group, forecasts, legacy_replay=legacy_replay)

    by_cohort = {cohort: score_group([r for r in rows if r['cohort'] == cohort])
                 for cohort in sorted({r['cohort'] for r in rows})}
    levels = {str(n): [r for r in rows if forecasts[r['match_id']]['active_sides'] == n] for n in (0, 1, 2)}
    levels['any'] = [*levels['1'], *levels['2']]
    result = {'all': score_group(rows), 'by_cohort': by_cohort,
              'by_active_sides': {level: score_group(group) for level, group in levels.items()},
              'subsets': {}}
    if name == 'certified_archive':
        big_five = [r for r in rows if r['cohort'] in LEAGUES]
        quarters = [r for r in rows if _is_quarter(r['line'])]
        result['subsets'] = {'big_five': score_group(big_five), 'quarter_lines': score_group(quarters),
                             'big_five_quarter_lines': score_group([r for r in quarters if r['cohort'] in LEAGUES])}
    if name == 'supplementary':
        result['aggregate_2_5'] = _score_aggregate(rows, markets, forecasts, result['all']['resolved'],
                                                 legacy_replay=legacy_replay)
    return result


def _rate_cell(metric):
    rate = metric['rate_pct']
    percent = '—' if rate is None else f'{rate:.1f}%'
    return f"{metric['hits']}/{metric['effective_n']} ({percent})"


def _paired_cell(metric):
    n = metric['common_n']
    if not n:
        return '0 场'
    ci = metric['date_block_ci_95_pp']
    interval = f'，95% [{ci[0]:+.1f}, {ci[1]:+.1f}]' if ci else ''
    return (f"改对 {metric['corrected']}，改错 {metric['lost']}，净 {metric['net']:+d}/{n}"
            f"，{metric['delta_pp']:+.1f} 个百分点{interval}")


def _lambda_cell(summary):
    value = summary['mean']
    return '—' if value is None else f"{value:+.4f} ({summary['n']} 场)"


def _counts_cell(counts):
    return '、'.join(f'`{name}` {count}' for name, count in counts.items()) or '—'


def _activation_summary(panels):
    lines = ['', '## 候选触发诊断', '',
             '触发场次取至少一队使用原生射门与控球数据的比赛。整场回退以比赛计，球队原因以未触发的球队侧计。', '',
             '| 窗口 | 分组 | 状态 | 触发 / 总场次 | 触发率 | 整场回退 | 封存球队侧原因 | 未记录原因的球队侧 | 范围外场次 |',
             '| --- | --- | --- | ---: | ---: | --- | --- | ---: | ---: |']
    for name, panel in panels.items():
        groups = [('all', panel['all'])]
        for field in ('by_cohort', 'by_active_sides', 'subsets'):
            groups.extend((f'{field} · {group}', card) for group, card in panel[field].items())
        if 'aggregate_2_5' in panel:
            groups.append(('aggregate_2_5', panel['aggregate_2_5']))
        for group, card in groups:
            evaluation = card['candidate_evaluation']
            rate = evaluation['feature_trigger_rate_pct']
            rate_cell = '—' if rate is None else f'{rate:.2f}%'
            routes = _counts_cell(evaluation['fallback_routes'])
            reasons = _counts_cell(evaluation['fallback_reason']['recorded_team_sides'])
            unknown = evaluation['fallback_reason']['unrecorded_team_sides']
            lines.append(f"| {name} | {group} | `{evaluation['status']}` | {evaluation['feature_triggered_matches']} / "
                         f"{evaluation['total_matches']} | {rate_cell} | {routes} | {reasons} | {unknown} | "
                         f"{evaluation['out_of_scope_matches']} |")
    return lines


def _summary(result):
    lines = ['# 控球回合非点球 xG 复盘', '',
             '四项指标的首阶段目标依次为 20%、40%、65% 和 70%。命中率按各项有效分母计算。'
             '大小球按同一实盘线严格计全赢，走盘从有效分母剔除。胜平负使用封存方向。', '',
             '## 全批结果', '', '| 样本 | 轨道 | 计划 | 核定赛果 | 第一比分 | 展示三比分 | 胜平负 | 实盘大小球 |',
             '| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |']
    panels = result['panels']
    groups = [(name, value['all']) for name, value in panels.items()]
    if 'certified_archive' in panels:
        groups += [(f'certified_archive · {group}', card)
                   for group, card in panels['certified_archive']['subsets'].items()]
    for name, card in groups:
        for model in MODELS:
            if model in card['tracks']:
                cells = [_rate_cell(card['tracks'][model]['metrics'][metric]) for metric in ORIGINAL_TARGETS]
                lines.append(f"| {name} | {model} | {card['planned']} | {card['resolved']} | {' | '.join(cells)} |")

    if 'status' in result:
        lines += ['', f"评估状态 `{result['status']}`。"]
        lines += _activation_summary(panels)

    paired_groups = [(name, card) for name, card in groups if 'paired' in card]
    if paired_groups:
        lines += ['', '## 同场配对', '',
                  '改对、改错和净增基于两轨均可结算的比赛。95% 区间按完整比赛日期整组重采样，单位为百分点。', '',
                  '| 样本 | 对照 | 第一比分 | 展示三比分 | 胜平负 | 实盘大小球 |',
                  '| --- | --- | --- | --- | --- | --- |']
        for name, card in paired_groups:
            for arm in ARMS:
                for control, pair in card['paired'][arm].items():
                    cells = [_paired_cell(pair[metric]) for metric in ORIGINAL_TARGETS]
                    lines.append(f"| {name} | {arm} − {control} | {' | '.join(cells)} |")

    detailed = [(name, group, card) for name, panel in panels.items()
                for field in ('by_active_sides', 'by_cohort') for group, card in panel[field].items()
                if 'decision_audit' in card]
    if detailed:
        lines += ['', '## 射门覆盖分组与联赛', '',
                  '| 样本 | 活跃球队数或联赛 | 计划 | 首选 POS − SUM | 三比分 POS − SUM | 主队均值变化 | 客队均值变化 |',
                  '| --- | --- | ---: | --- | --- | --- | --- |']
        for name, group, card in detailed:
            audit = card['decision_audit']['lambda_pos_minus_sum']
            pair = card['paired']['pos']['sum']
            cells = [_paired_cell(pair[metric]) for metric in ('score_top1', 'score_top3')]
            cells.extend(_lambda_cell(audit[side]) for side in ('home', 'away'))
            lines.append(f"| {name} | {group} | {card['planned']} | {' | '.join(cells)} |")

    if 'supplementary' in panels:
        aggregate = panels['supplementary']['aggregate_2_5']
        lines += ['', '## 补充样本 2.5 球均价', '',
                  f"{aggregate['line_available']}/{aggregate['planned']} 场有来源支持的两侧均价。此项单独列示。"]
        if 'paired' in aggregate:
            lines += ['', '| 轨道 | 全赢 / 有效样本 |', '| --- | --- |']
            for arm in ARMS:
                lines.append(f"| {arm} | {_rate_cell(aggregate['tracks'][arm]['metrics'][TOTAL])} |")
            cell = _paired_cell(aggregate['paired']['pos']['sum'][TOTAL])
            lines += ['', f'同场 POS − SUM，{cell}。']
    lines += ['', '完整覆盖、大小球五类结算及分组结果见 `results.json`。', '']
    return '\n'.join(lines)


def score_review(panels, forecasts, out, *, panel_names=PANELS, legacy_replay=False):
    """Verify every requested sealed population before opening its target labels."""
    panels, forecasts, out = map(Path, (panels, forecasts, out))
    requested = set(panel_names)
    if not requested or requested.difference(PANELS):
        raise ValueError('one or more registered panels are required')
    if legacy_replay and requested != set(PANELS):
        raise ValueError('legacy replay requires all originally published panels')
    selected = [name for name in PANELS if name in requested]
    checked, specs, provenance = _preflight(panels, forecasts, selected, legacy_replay=legacy_replay)
    labels = _read_labels(panels, specs, checked)
    version = 1 if legacy_replay else 2
    result = {'schema': f'WCPP-POSSESSION-NPXG-REVIEW-{version}', 'provenance': provenance,
              'targets_pct': {metric: value * 100 for metric, value in ORIGINAL_TARGETS.items()},
              'panels': {name: _score_panel(name, markets, labels[name], picks, legacy_replay=legacy_replay)
                         for name, (markets, picks) in checked.items()}}
    if not legacy_replay:
        rejected = [name for name, panel in result['panels'].items()
                    if panel['all']['candidate_evaluation']['status'] == ZERO_TRIGGER]
        if rejected:
            status = ZERO_TRIGGER if len(rejected) == len(selected) else PARTIAL_REJECTION
        else:
            status = EVALUATED
        result.update(status=status, rejected_panels=rejected)
    out.mkdir(parents=True, exist_ok=True)
    write_new(out / 'results.json', result)
    deliver(out / 'summary.md', _summary(result).encode())
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for option in ('panels', 'forecasts', 'out'):
        parser.add_argument(f'--{option}', type=Path, required=True)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--panel', choices=PANELS, action='append', help='Score the selected registered window (repeatable).')
    mode.add_argument('--legacy-replay', action='store_true', help='Reproduce the original published review bytes.')
    args = parser.parse_args()
    review = score_review(args.panels, args.forecasts, args.out, panel_names=args.panel or PANELS,
                          legacy_replay=args.legacy_replay)
    result = {'results': str(args.out / 'results.json'), 'summary': str(args.out / 'summary.md')}
    if args.legacy_replay:
        result.update(status='LEGACY_REPLAY', panels={name: panel['all']['planned']
                                                     for name, panel in review['panels'].items()})
    else:
        result.update(status=review['status'], rejected_panels=review['rejected_panels'],
                      panels={name: panel['all']['candidate_evaluation'] for name, panel in review['panels'].items()})
    print(json.dumps(result, ensure_ascii=False))
    return int(result['status'] in (ZERO_TRIGGER, PARTIAL_REJECTION))


if __name__ == '__main__':
    raise SystemExit(main())
