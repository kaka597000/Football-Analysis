"""Score fixed stage-one cohorts from supplied results and displayed predictions."""

from collections import Counter, defaultdict
from collections.abc import Mapping
from datetime import date
from numbers import Integral, Real

from optimization.evaluate import settle_ou

from .kpi_targets import ORIGINAL_SCHEMA, ORIGINAL_TARGETS
from .kpi_validation import OUTCOMES
from .paired_kpi_inference import SCORE, _bootstrap


TOTAL_METRIC = 'actual_ou'
BOOTSTRAP_DRAWS = 5000
BOOTSTRAP_SEED = 20261123
CONFIDENCE = .95


def _pct(count, denominator):
    return 100 * count / denominator if denominator else None


def _day(value):
    try:
        if isinstance(value, str) and date.fromisoformat(value).isoformat() == value:
            return value
    except ValueError:
        pass
    raise ValueError('game_date must use YYYY-MM-DD')


def _result(row):
    home, away = row.get('home_goals'), row.get('away_goals')
    if home is None or away is None:
        return None, 'missing_result'
    if any(isinstance(v, bool) or not isinstance(v, Integral) or v < 0 for v in (home, away)):
        return None, 'invalid_result'
    if row.get('score_basis', 'regulation_90') != 'regulation_90':
        return None, 'non_regulation_result'
    return [int(home), int(away)], None


def _quarter_line(value):
    if isinstance(value, bool) or not isinstance(value, Real):
        return None
    try:
        line = float(value)
    except OverflowError:
        return None
    if line >= 0 and (line * 4).is_integer():
        return line
    return None


def _valid_score(value):
    return isinstance(value, str) and SCORE.fullmatch(value) is not None


def _pick_issue(value, key, valid):
    if value is None:
        return f'missing_{key}'
    if not valid:
        return f'invalid_{key}'
    return None


def _top3_issue(top3, primary):
    if top3 is None:
        return 'missing_top3'
    if (not isinstance(top3, (list, tuple)) or len(top3) != 3
            or not all(_valid_score(score) for score in top3) or len(set(top3)) != 3):
        return 'invalid_top3'
    if top3[0] != primary:
        return 'top3_primary_mismatch'
    return None


def _total_issue(direction, predicted_line, actual_line, actual_line_issue):
    if actual_line_issue:
        return actual_line_issue
    if direction is None:
        return 'missing_total_direction'
    if direction not in ('over', 'under'):
        return 'invalid_total_direction'
    if predicted_line is None:
        return 'missing_prediction_line'
    line = _quarter_line(predicted_line)
    if line is None:
        return 'invalid_prediction_line'
    if line != actual_line:
        return 'wrong_prediction_line'
    return None


def _model_row(prediction, result, result_issue, line, line_issue):
    outcomes = dict.fromkeys(ORIGINAL_TARGETS)
    if not isinstance(prediction, Mapping):
        reason = 'missing_prediction' if prediction is None else 'invalid_prediction'
        return {'issued': [], 'outcomes': outcomes,
                'unscorable_reasons': dict.fromkeys(ORIGINAL_TARGETS, reason), 'total_settlement': None}

    primary, top3, wdl, direction = (prediction.get(k) for k in ('primary', 'top3', 'wdl', 'total_direction'))
    issues = {
        'score_top1': _pick_issue(primary, 'primary', _valid_score(primary)),
        'score_top3': _top3_issue(top3, primary),
        'wdl': _pick_issue(wdl, 'wdl', wdl in ('home', 'draw', 'away')),
        TOTAL_METRIC: _total_issue(direction, prediction.get('line'), line, line_issue),
    }
    issued = [metric for metric, issue in issues.items() if issue is None]
    settlement = None
    if result_issue is None:
        home, away = result
        actual_score = f'{home}-{away}'
        actual_wdl = 'draw'
        if home != away:
            actual_wdl = 'home' if home > away else 'away'
        if 'score_top1' in issued:
            outcomes['score_top1'] = primary == actual_score
        if 'score_top3' in issued:
            outcomes['score_top3'] = actual_score in top3
        if 'wdl' in issued:
            outcomes['wdl'] = wdl == actual_wdl
        if TOTAL_METRIC in issued:
            settlement = settle_ou(home + away, line, direction)
            if settlement != 'PUSH':
                outcomes[TOTAL_METRIC] = settlement == 'FULL_WIN'
    else:
        issues.update(dict.fromkeys(issued, result_issue))
    return {'issued': issued, 'outcomes': outcomes,
            'unscorable_reasons': {metric: issue for metric, issue in issues.items() if issue},
            'total_settlement': settlement}


def _model_summary(audit, name, resolved, common_pushes):
    model_rows = [row['tracks'][name] for row in audit]
    settlements = Counter(row['total_settlement'] for row in model_rows)
    metrics = {}
    for metric, target in ORIGINAL_TARGETS.items():
        results = [row['outcomes'][metric] for row in model_rows]
        reasons = Counter(row['unscorable_reasons'][metric] for row in model_rows
                          if metric in row['unscorable_reasons'])
        hits = sum(result is True for result in results)
        n = sum(result is not None for result in results)
        issued = sum(metric in row['issued'] for row in model_rows)
        rate = _pct(hits, n)
        target_pct = 100 * target
        is_total = metric == TOTAL_METRIC
        gate_n = resolved - common_pushes if is_total else resolved
        gate_rate = _pct(hits, gate_n)
        metrics[metric] = {
            'hits': hits, 'effective_n': n, 'rate_pct': rate,
            'target_pct': target_pct, 'delta_target_pp': None if rate is None else rate - target_pct,
            'issued': issued, 'issued_coverage_pct': _pct(issued, len(audit)),
            'coverage_pct': _pct(n, len(audit)), 'unscorable': sum(reasons.values()),
            'unscorable_reasons': dict(reasons), 'whole_pushes': settlements['PUSH'] if is_total else 0,
            'resolved_gate_n': gate_n, 'resolved_gate_rate_pct': gate_rate,
            'delta_resolved_gate_target_pp': None if gate_rate is None else gate_rate - target_pct,
        }
    return {'metrics': metrics, 'total_settlements': {state: settlements[state] for state in OUTCOMES}}


def _paired(audit, candidate, baseline, metric):
    blocks = defaultdict(lambda: [0, 0])
    corrected = lost = candidate_hits = baseline_hits = n = 0
    for row in audit:
        candidate_hit, baseline_hit = (row['tracks'][name]['outcomes'][metric] for name in (candidate, baseline))
        if candidate_hit is None or baseline_hit is None:
            continue
        change = int(candidate_hit) - int(baseline_hit)
        corrected += change == 1
        lost += change == -1
        n += 1
        candidate_hits += candidate_hit
        baseline_hits += baseline_hit
        block = blocks[row['game_date']]
        block[0] += change
        block[1] += 1
    net = corrected - lost
    ci = _bootstrap(blocks, BOOTSTRAP_DRAWS, BOOTSTRAP_SEED, CONFIDENCE)
    return {'common_n': n, 'common_coverage_pct': _pct(n, len(audit)),
            'candidate_hits': candidate_hits, 'baseline_hits': baseline_hits,
            'corrected': corrected, 'lost': lost, 'tied': n - corrected - lost, 'net': net,
            'delta_pp': _pct(net, n), 'match_dates': len(blocks),
            'date_block_ci_95_pp': None if ci is None else [100 * v for v in ci]}


def build_scorecard(rows, predictions, candidate='candidate', baselines=('B0', 'sharp')):
    """Evaluate an independently defined cohort using only the supplied inputs.

    Distinct rows give match_id, game_date (YYYY-MM-DD), the 90-minute goals,
    and the actual line when available. The caller supplies the verified line
    and forecasts from the intended evaluation version. Predictions are keyed
    by model then match_id and may omit any decision. An issued totals decision
    requires a direction and the same actual line. Valid fallback outputs count
    as the model's decisions regardless of their recipe metadata.

    Effective rates use only scorable decisions. Coverage uses all planned rows.
    The resolved gate keeps missing decisions and removes verified whole pushes
    for totals. Paired deltas use the intersection of each pair's effective rows.
    """
    if isinstance(baselines, str):
        raise ValueError('baselines must be a sequence of model names')
    names = (candidate, *baselines)
    if any(not isinstance(name, str) or not name.strip() for name in names) or len(set(names)) != len(names):
        raise ValueError('distinct nonempty model names are required')
    model_predictions = {name: predictions.get(name, {}) for name in names}
    if any(not isinstance(forecasts, Mapping) for forecasts in model_predictions.values()):
        raise ValueError('model predictions must map match_id to forecasts')

    seen, audit = set(), []
    for row in rows:
        match_id = row.get('match_id')
        if not isinstance(match_id, str) or not match_id.strip() or match_id in seen:
            raise ValueError('distinct nonempty match IDs are required')
        seen.add(match_id)
        game_date = _day(row.get('game_date'))
        result, result_issue = _result(row)
        line = _quarter_line(row.get('line'))
        line_issue = None
        if line is None:
            line_issue = 'missing_actual_line' if row.get('line') is None else 'invalid_actual_line'
        common_push = result is not None and line is not None and settle_ou(sum(result), line, 'over') == 'PUSH'
        audit.append({'match_id': match_id, 'game_date': game_date, 'result': result,
                      'result_issue': result_issue, 'line': line, 'line_issue': line_issue,
                      'common_total_push': common_push,
                      'tracks': {name: _model_row(forecasts.get(match_id), result, result_issue, line, line_issue)
                                 for name, forecasts in model_predictions.items()}})

    resolved = sum(row['result'] is not None for row in audit)
    common_pushes = sum(row['common_total_push'] for row in audit)
    return {
        'schema': 'WCPP-KPI-STAGE1-SCORECARD-1', 'target_protocol': ORIGINAL_SCHEMA,
        'planned': len(audit), 'resolved': resolved, 'unresolved': len(audit) - resolved,
        'common_total_pushes': common_pushes,
        'result_issues': dict(Counter(row['result_issue'] for row in audit if row['result_issue'])),
        'actual_line_issues': dict(Counter(row['line_issue'] for row in audit if row['line_issue'])),
        'candidate': candidate,
        'tracks': {name: _model_summary(audit, name, resolved, common_pushes) for name in names},
        'paired': {name: {metric: _paired(audit, candidate, name, metric) for metric in ORIGINAL_TARGETS}
                   for name in names[1:]},
        'bootstrap': {'unit': 'game_date', 'method': 'percentile', 'confidence': CONFIDENCE,
                      'draws': BOOTSTRAP_DRAWS, 'seed': BOOTSTRAP_SEED},
        'rows': audit,
    }
