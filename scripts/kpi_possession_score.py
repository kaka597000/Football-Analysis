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


def _validate_forecast(market, prediction):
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


def _preflight(panels, forecasts):
    panel_manifest, panel_sha = _json(panels / 'manifest.json')
    sealed, forecast_sha = _json(forecasts / 'manifest.json')
    policy = sealed.get('label_policy')
    if (sealed.get('target_labels_used_for_scoring') is not False
            or sealed.get('labels_opened_for_scoring') is not False or not isinstance(policy, str) or not policy.strip()
            or not isinstance(sealed.get('files'), dict)):
        raise ValueError('sealed forecasts must record the target-label separation policy')

    checked = {}
    for name in PANELS:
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
            _validate_forecast(market, picks[mid])
        if 'by_cohort' in plan and Counter(row['cohort'] for row in inputs.values()) != plan['by_cohort']:
            raise ValueError(f'league populations differ from the panel manifest for {name}')
        checked[name] = (inputs, picks)
    return checked, panel_manifest['panels'], {'panel_manifest_sha256': panel_sha, 'sealed_manifest_sha256': forecast_sha,
                                               'label_policy': policy}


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


def _score_group(rows, forecasts):
    predictions = {model: {row['match_id']: forecasts[row['match_id']][model] for row in rows} for model in MODELS}
    card = build_scorecard(rows, predictions, candidate='pos', baselines=('sum', *CONTROLS))
    audit = card.pop('rows')
    pos_pairs = card.pop('paired')
    sum_pairs = {control: {metric: _paired(audit, 'sum', control, metric) for metric in ORIGINAL_TARGETS}
                 for control in CONTROLS}
    card.pop('candidate')
    card['paired'] = {'pos': pos_pairs, 'sum': sum_pairs}
    card['decision_audit'] = _decision_changes(audit, forecasts)
    return card


def _score_aggregate(rows, markets, forecasts):
    aggregate = [dict(row, line=_aggregate_line(markets[row['match_id']])) for row in rows]
    picks = {arm: {mid: {'line': frozen.get('aggregate_line'),
                         'total_direction': (frozen.get('aggregate_total_direction') or {}).get(arm)}
                   for mid, frozen in forecasts.items()} for arm in ARMS}
    card = build_scorecard(aggregate, picks, candidate='pos', baselines=('sum',))
    return {'basis': 'LEGACY_TWO_SIDED_MARKET_AVERAGE_2_5', 'planned': card['planned'],
            'resolved': card['resolved'], 'line_available': sum(row['line'] is not None for row in aggregate),
            'tracks': {arm: {'metrics': {TOTAL: track['metrics'][TOTAL]}, 'total_settlements': track['total_settlements']}
                       for arm, track in card['tracks'].items()},
            'paired': {'pos': {'sum': {TOTAL: card['paired']['sum'][TOTAL]}}}}


def _score_panel(name, markets, labels, forecasts):
    rows = [_result_row(market, labels[mid]) for mid, market in markets.items()]
    by_cohort = {cohort: _score_group([r for r in rows if r['cohort'] == cohort], forecasts)
                 for cohort in sorted({r['cohort'] for r in rows})}
    levels = {str(n): [r for r in rows if forecasts[r['match_id']]['active_sides'] == n] for n in (0, 1, 2)}
    levels['any'] = [*levels['1'], *levels['2']]
    result = {'all': _score_group(rows, forecasts), 'by_cohort': by_cohort,
              'by_active_sides': {level: _score_group(group, forecasts) for level, group in levels.items()},
              'subsets': {}}
    if name == 'certified_archive':
        big_five = [r for r in rows if r['cohort'] in LEAGUES]
        quarters = [r for r in rows if _is_quarter(r['line'])]
        result['subsets'] = {'big_five': _score_group(big_five, forecasts),
                             'quarter_lines': _score_group(quarters, forecasts),
                             'big_five_quarter_lines': _score_group([r for r in quarters if r['cohort'] in LEAGUES], forecasts)}
    if name == 'supplementary':
        result['aggregate_2_5'] = _score_aggregate(rows, markets, forecasts)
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


def _summary(result):
    lines = ['# 控球回合非点球 xG 复盘', '',
             '四项指标的首阶段目标依次为 20%、40%、65% 和 70%。命中率按各项有效分母计算。'
             '大小球按同一实盘线严格计全赢，走盘从有效分母剔除。胜平负使用封存方向。', '',
             '## 全批结果', '', '| 样本 | 轨道 | 计划 | 核定赛果 | 第一比分 | 展示三比分 | 胜平负 | 实盘大小球 |',
             '| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |']
    panels = result['panels']
    groups = [(name, value['all']) for name, value in panels.items()]
    groups += [(f'certified_archive · {group}', card) for group, card in panels['certified_archive']['subsets'].items()]
    for name, card in groups:
        for model in MODELS:
            cells = [_rate_cell(card['tracks'][model]['metrics'][metric]) for metric in ORIGINAL_TARGETS]
            lines.append(f"| {name} | {model} | {card['planned']} | {card['resolved']} | {' | '.join(cells)} |")

    lines += ['', '## 同场配对', '',
              '改对、改错和净增基于两轨均可结算的比赛。95% 区间按完整比赛日期整组重采样，单位为百分点。', '',
              '| 样本 | 对照 | 第一比分 | 展示三比分 | 胜平负 | 实盘大小球 |',
              '| --- | --- | --- | --- | --- | --- |']
    for name, card in groups:
        for arm in ARMS:
            for control, pair in card['paired'][arm].items():
                cells = [_paired_cell(pair[metric]) for metric in ORIGINAL_TARGETS]
                lines.append(f"| {name} | {arm} − {control} | {' | '.join(cells)} |")

    lines += ['', '## 射门覆盖分组与联赛', '',
              '| 样本 | 活跃球队数或联赛 | 计划 | 首选 POS − SUM | 三比分 POS − SUM | 主队均值变化 | 客队均值变化 |',
              '| --- | --- | ---: | --- | --- | --- | --- |']
    for name, panel in panels.items():
        for group, card in (*panel['by_active_sides'].items(), *panel['by_cohort'].items()):
            audit = card['decision_audit']['lambda_pos_minus_sum']
            pair = card['paired']['pos']['sum']
            cells = [_paired_cell(pair[metric]) for metric in ('score_top1', 'score_top3')]
            cells.extend(_lambda_cell(audit[side]) for side in ('home', 'away'))
            lines.append(f"| {name} | {group} | {card['planned']} | {' | '.join(cells)} |")

    aggregate = panels['supplementary']['aggregate_2_5']
    lines += ['', '## 补充样本 2.5 球均价', '',
              f"{aggregate['line_available']}/{aggregate['planned']} 场有来源支持的两侧均价。此项单独列示。", '',
              '| 轨道 | 全赢 / 有效样本 |', '| --- | --- |']
    for arm in ARMS:
        lines.append(f"| {arm} | {_rate_cell(aggregate['tracks'][arm]['metrics'][TOTAL])} |")
    cell = _paired_cell(aggregate['paired']['pos']['sum'][TOTAL])
    lines.extend(['', f'同场 POS − SUM，{cell}。', '', '完整覆盖、大小球五类结算及分组结果见 `results.json`。', ''])
    return '\n'.join(lines)


def score_review(panels, forecasts, out):
    """Verify the entire sealed population before opening any target-label file."""
    panels, forecasts, out = map(Path, (panels, forecasts, out))
    checked, specs, provenance = _preflight(panels, forecasts)
    labels = _read_labels(panels, specs, checked)
    result = {'schema': 'WCPP-POSSESSION-NPXG-REVIEW-1', 'provenance': provenance,
              'targets_pct': {metric: value * 100 for metric, value in ORIGINAL_TARGETS.items()},
              'panels': {name: _score_panel(name, markets, labels[name], picks)
                         for name, (markets, picks) in checked.items()}}
    out.mkdir(parents=True, exist_ok=True)
    write_new(out / 'results.json', result)
    deliver(out / 'summary.md', _summary(result).encode())
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for option in ('panels', 'forecasts', 'out'):
        parser.add_argument(f'--{option}', type=Path, required=True)
    args = parser.parse_args()
    review = score_review(args.panels, args.forecasts, args.out)
    print(json.dumps({'results': str(args.out / 'results.json'), 'summary': str(args.out / 'summary.md'),
                      'panels': {name: panel['all']['planned'] for name, panel in review['panels'].items()}},
                     ensure_ascii=False))


if __name__ == '__main__':
    main()
