"""Contextual joint-score prior and constrained information projection for Phase 1.

A cell parameter changes the prior only. The published posterior preserves each
of the 21 total masses and the feasible W/D/L vector. A two-sided handicap is
the fair share of winning stakes, including half-stake outcomes and pushes.
"""

from dataclasses import dataclass
from datetime import date
from functools import lru_cache

import numpy as np
from scipy.optimize import minimize
from scipy.special import expit, gammaln, xlogy


VERSION = 'WCPP-CONTEXT-SCORE-KERNEL-2'
SIZE = 21
GOALS = np.arange(SIZE)
START = GOALS * (GOALS + 1) // 2
TOTAL = np.repeat(GOALS, GOALS + 1)
HOME = np.concatenate([np.arange(g + 1) for g in GOALS])
AWAY = TOTAL - HOME
CELL = HOME * SIZE + AWAY
WIN = HOME > AWAY
DRAW = HOME == AWAY
MARGIN = HOME - AWAY
LOG_COMB = gammaln(TOTAL + 1) - gammaln(HOME + 1) - gammaln(AWAY + 1)
LEAGUES = ('eng.1', 'esp.1', 'ger.1', 'ita.1', 'fra.1')
TERMS = ('low_score', 'low_score_strength', 'low_score_total', 'one_goal_win',
         'two_one', 'directional_one_goal', 'two_pace_regimes', 'pace_volatility',
         'one_goal_xg_luck', *('low_score_' + league for league in LEAGUES))
RIDGE = .04
GROUP_LOSS_WEIGHT = .15
C_THRESHOLDS = (.30, .40, .50)
C_COSTS = (.80, .95)
EPS = 1e-12
BATCH = 192


def neutral_kernel():
    return {'version': VERSION, 'terms': list(TERMS), 'coefficients': [0.] * len(TERMS),
            'strategy': {'name': 'A'}, 'fit_matches': 0, 'fit_through': None}


def _numeric(value, default=0.):
    try:
        val = float(value)
    except (ValueError, TypeError):
        return default
    return val if np.isfinite(val) else default


def _probabilities(raw, keys, shape):
    values = [raw[k] for k in keys] if isinstance(raw, dict) else raw
    array = np.asarray(values, dtype=float)
    if array.shape != (shape,) or not np.isfinite(array).all() or array.min() < 0 or array.sum() <= 0:
        raise ValueError(f'require {shape} finite nonnegative probability masses')
    return array / array.sum()


@lru_cache(maxsize=256)
def _net_handicap(line):
    legs = (line,) if (2 * line).is_integer() else (line - .25, line + .25)
    return sum(np.sign(MARGIN + leg) for leg in legs) / len(legs)


def _has_history(context):
    return bool(_numeric(context.get('has_history'), 0.))


def _design(marginal, context):
    if marginal.get('match_id') and context.get('match_id') and marginal['match_id'] != context['match_id']:
        raise ValueError('marginal and context match identities differ')
    history = _has_history(context)
    through = context.get('history_through') or context.get('history_max_date')
    if history and through is not None and context.get('game_date') is not None:
        if date.fromisoformat(str(through)) >= date.fromisoformat(str(context['game_date'])):
            raise ValueError('historical feature date must be strictly before its target game date')
    wdl = _probabilities(marginal['wdl_probs'], ('home', 'draw', 'away'), 3)
    totals = _probabilities(marginal['total_probs'], GOALS, SIZE)
    expected = float(totals @ GOALS)
    lh = max(_numeric(marginal.get('expected_home_goals'), expected / 2.), 0.)
    la = max(_numeric(marginal.get('expected_away_goals'), expected / 2.), 0.)
    share = np.clip(lh / (lh + la) if lh + la > EPS else .5, 1e-7, 1. - 1e-7)
    log_base = LOG_COMB + HOME * np.log(share) + AWAY * np.log1p(-share)
    # Low-score interaction uses the first-order Dixon-Coles cell effects in
    # log probability. Its exponential link stays positive for every strength.
    low = np.zeros(len(CELL))
    low[(HOME == 0) & (AWAY == 0)] = -min(lh * la, 3.)
    low[(HOME == 1) & (AWAY == 0)] = min(la, 3.)
    low[(HOME == 0) & (AWAY == 1)] = min(lh, 3.)
    low[(HOME == 1) & (AWAY == 1)] = -1.
    # When both intensities scale identically, conditioning on total removes
    # the entire shared pace factor. Allow the two pace regimes to differ in
    # goal share. Their posterior mixture weight depends on observed total.
    logit_share = np.log(share / (1. - share))
    shift = .34 + .30 * np.tanh(abs(lh - la))
    fast_share, slow_share = expit(logit_share + shift), expit(logit_share - shift)
    logit_fast = TOTAL * np.log(1.25 / .8) - .45 * expected
    fast = -np.logaddexp(0., -logit_fast) + HOME * np.log(fast_share) + AWAY * np.log1p(-fast_share)
    slow = -np.logaddexp(0., logit_fast) + HOME * np.log(slow_share) + AWAY * np.log1p(-slow_share)
    pace = np.clip(LOG_COMB + np.logaddexp(fast, slow) - log_base, -4., 4.)
    luck = np.tanh(_numeric(context.get('xg_luck_diff'))) if history else 0.
    vol = np.tanh(_numeric(context.get('attack_volatility'))) if history else 0.
    league = context.get('cohort') or context.get('league')
    one = (abs(MARGIN) == 1) & (TOTAL <= 3)
    design = np.column_stack([low, low * np.tanh(abs(lh - la)), low * np.tanh(expected - 2.7),
                              one, (abs(MARGIN) == 1) & (TOTAL == 3), one * np.sign(MARGIN),
                              pace, pace * vol, one * np.sign(MARGIN) * luck,
                              *(low * (league == item) for item in LEAGUES)])
    line = _numeric(marginal.get('line'), np.nan)
    if not np.isfinite(line) or line < 0 or not (4 * line).is_integer():
        raise ValueError('a valid quarter-goal total line is required')
    ah_line = _numeric(marginal.get('ah_line'), np.nan)
    price = marginal.get('ah_probs')
    ah_share, ah_net = np.nan, np.zeros(len(CELL))
    if (marginal.get('has_ah', 1) and context.get('has_ah', 1) and price is not None and np.isfinite(ah_line)
            and (4 * ah_line).is_integer()):
        ah_share = _probabilities(price, ('home', 'away'), 2)[0]
        ah_net = _net_handicap(ah_line)
    return wdl, totals, log_base, design, line, ah_line, ah_share, ah_net


@dataclass
class _Panel:
    requested: np.ndarray
    wdl: np.ndarray
    totals: np.ndarray
    base: np.ndarray
    design: np.ndarray
    line: np.ndarray
    ah_line: np.ndarray
    ah_share: np.ndarray
    net: np.ndarray
    constraint: np.ndarray
    support: np.ndarray
    informative: np.ndarray


def _prepare(marginals, contexts):
    rows = [_design(m, c) for m, c in zip(marginals, contexts, strict=True)]
    if not rows:
        raise ValueError('empty prediction block')
    requested, totals, base, design, line, ah_line, ah_share, net = map(np.stack, zip(*rows))
    # For any joint table, T=0 forces a draw and all draws have even T.
    minimum, maximum = totals[:, 0], totals[:, ::2].sum(axis=1)
    d = np.clip(requested[:, 1], minimum, maximum)
    decisive = requested[:, 0] + requested[:, 2]
    h_share = np.divide(requested[:, 0], decisive, out=np.full(len(d), .5), where=decisive > 0)
    wdl = np.column_stack(((1 - d) * h_share, d, (1 - d) * (1 - h_share)))
    support = (totals[:, TOTAL] > 0)
    support &= ~((d <= minimum + 1e-14)[:, None] & DRAW & (TOTAL > 0))
    support &= ~((d >= maximum - 1e-14)[:, None] & ~DRAW & (TOTAL % 2 == 0))
    support &= ~((wdl[:, 0] == 0)[:, None] & WIN)
    support &= ~((wdl[:, 2] == 0)[:, None] & (MARGIN < 0))
    informative = np.isfinite(ah_share) & (np.abs(ah_line) > .5)
    constraint = np.maximum(net, 0.) - np.nan_to_num(ah_share)[:, None] * np.abs(net)
    constraint[~informative] = 0.
    return _Panel(requested, wdl, totals, base, design, line, ah_line, ah_share, net,
                  constraint, support, informative)


def _sums(values):
    return np.add.reduceat(values, START, axis=1)


def _moments(panel, logs, dual, slack):
    z = logs + dual[:, 0:1] * WIN + dual[:, 1:2] * DRAW + dual[:, 2:3] * panel.constraint
    z = np.where(panel.support, z, -np.inf)
    peak = np.maximum.reduceat(z, START, axis=1)
    peak[~np.isfinite(peak)] = 0.
    weight = np.exp(z - peak[:, TOTAL])
    sums = _sums(weight)
    cond = weight / np.maximum(sums[:, TOTAL], EPS)
    h, d, spread = _sums(cond * WIN), _sums(cond * DRAW), _sums(cond * panel.constraint)
    mass = panel.totals
    posterior = mass[:, TOTAL] * cond
    residual = np.stack([(mass * h).sum(1) - panel.wdl[:, 0],
                         (mass * d).sum(1) - panel.wdl[:, 1],
                         (mass * spread).sum(1) + slack * dual[:, 2]], axis=1)
    hd = -(mass * h * d).sum(1)
    hc = (posterior * WIN * panel.constraint).sum(1) - (mass * h * spread).sum(1)
    dc = (posterior * DRAW * panel.constraint).sum(1) - (mass * d * spread).sum(1)
    hh = (mass * h * (1 - h)).sum(1)
    dd = (mass * d * (1 - d)).sum(1)
    cc = (posterior * panel.constraint ** 2).sum(1) - (mass * spread ** 2).sum(1) + slack
    hessian = np.stack([hh, hd, hc, hd, dd, dc, hc, dc, cc], axis=1).reshape(-1, 3, 3)
    hessian[:, range(3), range(3)] += 1e-13
    return posterior, residual, hessian, (cond, h, d, spread)


def _solve(panel, logs, dual, slack):
    for _ in range(85):
        p, residual, hessian, moments = _moments(panel, logs, dual, slack)
        moving = np.max(np.abs(residual), axis=1) > 2e-12
        # An unbounded spread multiplier signals incompatible fair prices or a
        # support boundary. Refit those rows with an explicit soft constraint.
        moving &= ~((np.abs(dual[:, 2]) > 23.) & (slack == 0))
        if not moving.any():
            break
        step = np.linalg.solve(hessian[moving], residual[moving, :, None])[:, :, 0]
        largest = np.max(np.abs(step), axis=1, keepdims=True)
        dual[moving] -= step / np.maximum(1., largest / 2.5)
    return _moments(panel, logs, dual, slack)


def _project(panel, theta, initial=None):
    logs = panel.base + np.einsum('nck,k->nc', panel.design, theta)
    dual = np.zeros((len(logs), 3)) if initial is None else initial.copy()
    slack = np.where(panel.informative, 0., 1.)
    p, residual, jac, moments = _solve(panel, logs, dual, slack)
    soft = panel.informative & (np.max(abs(residual), axis=1) > 1e-9)
    if soft.any():
        slack[soft] = .025
        dual[soft] = 0.
        p, residual, jac, moments = _solve(panel, logs, dual, slack)
    if np.max(abs(residual)) > 1e-8:
        raise ArithmeticError('joint projection failed to reproduce its feasible W/D/L or spread constraint')
    return p, jac, moments, dual, soft


def _score_pair(raw):
    if isinstance(raw, str):
        raw = tuple(int(n) for n in raw.split('-'))
    if isinstance(raw, dict):
        raw = (raw['home_goals'], raw['away_goals'])
    if (len(raw) != 2 or any(isinstance(v, (bool, np.bool_)) or not isinstance(v, (int, np.integer))
                             or v < 0 for v in raw)):
        raise ValueError('two nonnegative integer goals are required')
    return tuple(map(int, raw))


def _rank(p):
    # Stable row-major tie break, identical to top_three_scores on a square.
    return np.lexsort((CELL, -p))


def _days(contexts):
    dates = [row.get('game_date') for row in contexts]
    if any(value is not None for value in dates):
        if any(value is None for value in dates):
            raise ValueError('mixed dated and undated contexts')
        return [date.fromisoformat(value) for value in dates]
    return []


def _partition(contexts, stage, after=None):
    """Bound dated research panels to the registered data roles; undated inputs are numerical fixtures."""
    days = _days(contexts)
    if not days:
        return None
    ids = [row.get('match_id') for row in contexts]
    if any(ids) and (not all(ids) or len(set(ids)) != len(ids)):
        raise ValueError('duplicate or missing match identity in research panel')
    if any((row.get('cohort') or row.get('league')) not in LEAGUES for row in contexts):
        raise ValueError('fit/select contexts must belong to the registered five leagues')
    first, last = min(days), max(days)
    if stage == 'fit' and (first < date(2019, 7, 1) or last > date(2024, 6, 30)):
        raise ValueError('kernel fitting requires the 2019/20 through 2023/24 partition')
    if stage == 'select' and (first < date(2024, 7, 1) or last > date(2025, 6, 30)
                              or after and first <= date.fromisoformat(after)):
        raise ValueError('reserve selection requires the disjoint 2024/25 partition')
    return last.isoformat()


def _fit_parts(marginals, contexts, scores):
    if len(marginals) != len(contexts) or len(scores) != len(marginals) or not len(scores):
        raise ValueError('nonempty equal length training inputs required')
    for start in range(0, len(scores), BATCH):
        stop = start + BATCH
        panel = _prepare(marginals[start:stop], contexts[start:stop])
        pairs = [_score_pair(x) for x in scores[start:stop]]
        in_grid = np.array([h + a < SIZE for h, a in pairs])
        target = np.array([START[h + a] + h if h + a < SIZE else 0 for h, a in pairs])
        p, _, _, dual, _ = _project(panel, np.zeros(len(TERMS)))
        supported = in_grid & (p[np.arange(len(p)), target] > 0)
        group = np.zeros_like(p, dtype=bool)
        for i, mass in enumerate(p):
            group[i, _rank(mass)[:3]] = True
        yield panel, target, group, dual, supported


def _loss_gradient(part, theta):
    panel, target, group, start, supported = part
    p, jac, moments, dual, _ = _project(panel, theta, start)
    start[:] = dual
    rows = np.arange(len(p))
    # Impossible labels remain in the fit denominator with a finite log-score
    # floor. A structurally zero cell has no score-shape derivative.
    losses = -np.log(np.maximum(np.where(supported, p[rows, target], 0.), 1e-300))
    group_mass = np.clip((p * group).sum(1), EPS, 1. - EPS)
    hit = group[rows, target] & supported
    # Binomial proper score for mass assigned to the prefit top three cells.
    # This group is fixed before optimization so changing a rank cannot game it.
    losses -= GROUP_LOSS_WEIGHT * (xlogy(hit, group_mass) + xlogy(~hit, 1. - group_mass))
    group_derivative = GROUP_LOSS_WEIGHT * (group_mass - hit) / (group_mass * (1 - group_mass))
    weights = group_derivative[:, None] * (p * group)
    weights[rows, target] -= supported
    cond, home, draw, spread = moments
    # Differentiate the dual optimum implicitly. Centering within each total
    # enforces exact total mass, then the 3x3 system removes the remaining
    # margin components. The spread slack is already present in its Hessian.
    centered = weights - _sums(weights)[:, TOTAL] * cond
    rhs = np.stack([(centered * WIN).sum(1), (centered * DRAW).sum(1),
                    (centered * panel.constraint).sum(1)], axis=1)
    correction = np.linalg.solve(jac, rhs[:, :, None])[:, :, 0]
    centered -= p * (correction[:, 0:1] * (WIN - home[:, TOTAL])
                     + correction[:, 1:2] * (DRAW - draw[:, TOTAL])
                     + correction[:, 2:3] * (panel.constraint - spread[:, TOTAL]))
    grad = np.einsum('nc,nck->k', centered, panel.design)
    return losses.sum(), grad


def fit_kernel(marginals, contexts, scores):
    """Fit structural coefficients on training rows with marginals held fixed."""
    through = _partition(contexts, 'fit')
    parts = list(_fit_parts(marginals, contexts, scores))
    n = len(scores)

    def objective(theta):
        loss, grad = 0., np.zeros(len(TERMS))
        for part in parts:
            value, delta = _loss_gradient(part, theta)
            loss += value
            grad += delta
        return loss / n + .5 * RIDGE * (theta @ theta), grad / n + RIDGE * theta

    zero = np.zeros(len(TERMS))
    fitted = minimize(objective, zero, jac=True, method='L-BFGS-B', bounds=[(-1., 1.)] * len(TERMS),
                      options={'maxiter': 28, 'ftol': 2e-9, 'gtol': 1e-6, 'maxls': 12})
    if not np.isfinite(fitted.fun) or not np.isfinite(fitted.x).all():
        raise ArithmeticError('nonfinite score-kernel fit')
    artifact = neutral_kernel()
    artifact.update(coefficients=fitted.x.tolist(), fit_matches=n, fit_through=through,
                    fit_objective='projected joint NLL + prefit Top3 group log loss + ridge',
                    group_loss_weight=GROUP_LOSS_WEIGHT, ridge=RIDGE, fit_loss=float(fitted.fun),
                    fit_zero_support_targets=sum(int((~part[-1]).sum()) for part in parts),
                    fit_iterations=int(fitted.nit), fit_converged=bool(fitted.success))
    return artifact


def _total_direction(totals, line):
    legs = (line,) if (2 * line).is_integer() else (line - .25, line + .25)
    net = sum(np.sign(GOALS - leg) for leg in legs) / len(legs)
    nonpush = totals[net != 0].sum()
    full_over = float(totals[net == 1].sum())
    full_under = float(totals[net == -1].sum())
    difference = (full_over - full_under) / nonpush if nonpush > EPS else 0.
    if abs(difference) <= EPS:
        difference = 2 * float(totals @ net)
    return ('under' if difference < -EPS else 'over'), full_over, full_under


def _strategy_config(value):
    if value is None:
        return {'name': 'A'}
    config = {'name': value} if isinstance(value, str) else dict(value)
    if config.get('name') not in ('A', 'B', 'C'):
        raise ValueError('score selection strategy must be A, B or C')
    if config['name'] == 'C':
        config.setdefault('tail_threshold', C_THRESHOLDS[1])
        config.setdefault('minimum_probability_ratio', C_COSTS[0])
    return config


def _display(p, ranked, tail, config):
    first = ranked[0]
    if config['name'] == 'B':
        # The tail-aware head only nominates reserves. Reported probabilities
        # always come from the constrained posterior returned to the caller.
        tail_score = p * (1. + .5 * tail * np.clip(TOTAL - 2, 0, 2))
        backups = [cell for cell in _rank(tail_score)[:4] if cell != first]
        return [first, *backups[:2]]
    chosen = list(ranked[:3])
    if config['name'] == 'C' and tail >= config['tail_threshold']:
        totals = TOTAL[chosen]
        if totals[2] in totals[:2]:
            eligible = (TOTAL >= 4) & (TOTAL > max(totals[:2]))
            if eligible.any():
                options = ranked[eligible[ranked]]
                candidate = options[0]
                if p[candidate] > 0 and p[candidate] >= config['minimum_probability_ratio'] * p[chosen[2]]:
                    chosen[2] = candidate
    return chosen


def _name(cell):
    return f'{HOME[cell]}-{AWAY[cell]}'


def _coefficients(artifact):
    if artifact.get('version') != VERSION or list(artifact.get('terms', ())) != list(TERMS):
        raise ValueError('unrecognized score-kernel artifact')
    theta = np.asarray(artifact['coefficients'], dtype=float)
    if theta.shape != (len(TERMS),) or not np.isfinite(theta).all() or np.max(abs(theta)) > 1. + EPS:
        raise ValueError('invalid score-kernel coefficients')
    return theta


def _predicted_blocks(marginals, contexts, artifact):
    if len(marginals) != len(contexts):
        raise ValueError('forecast contexts and marginals are not aligned')
    theta = _coefficients(artifact)
    after = artifact.get('fit_through')
    if after and any(day <= date.fromisoformat(after) for day in _days(contexts)):
        raise ValueError('prediction date must follow the kernel fit')
    for start in range(0, len(marginals), BATCH):
        panel = _prepare(marginals[start:start + BATCH], contexts[start:start + BATCH])
        p, _, _, _, soft = _project(panel, theta)
        yield panel, p, soft


def forecast_many(marginals, contexts, artifact, *, strategy=None):
    config = _strategy_config(artifact.get('strategy') if strategy is None else strategy)
    out = []
    for panel, probabilities, soft in _predicted_blocks(marginals, contexts, artifact):
        for i, p in enumerate(probabilities):
            tail = float(panel.totals[i, 4:].sum())
            chosen = _display(p, _rank(p), tail, config)
            top3 = [_name(cell) for cell in chosen]
            matrix = np.zeros((SIZE, SIZE))
            matrix[HOME, AWAY] = p
            line = float(panel.line[i])
            direction, over, under = _total_direction(panel.totals[i], line)
            share, net = panel.ah_share[i], panel.net[i]
            settled = float(p @ abs(net))
            ah_implied = float(p @ np.maximum(net, 0.) / settled) if settled > EPS else None
            ah_status = 'not_supplied'
            if np.isfinite(share):
                ah_status = 'redundant_with_wdl' if not panel.informative[i] else ('soft' if soft[i] else 'hard')
            wdl = panel.wdl[i].tolist()
            wdl_names = ('home', 'draw', 'away')
            observed_wdl = np.array([p[WIN].sum(), p[DRAW].sum(), p[MARGIN < 0].sum()])
            total_error = np.max(abs(np.add.reduceat(p, START) - panel.totals[i]))
            out.append({'version': VERSION, 'score_matrix': matrix, 'primary': top3[0], 'top3': top3,
                        'wdl': wdl_names[int(np.argmax(wdl))], 'wdl_probabilities': dict(zip(wdl_names, wdl)),
                        'total_direction': direction, 'strict_full_win_direction': direction,
                        'line': line, 'total_line': line, 'full_win_over': over, 'full_win_under': under,
                        'primary_probability': float(p[chosen[0]]), 'top3_probability': float(sum(p[chosen])),
                        'entropy': float(-xlogy(p, p).sum()), 'tail_probability': tail,
                        'projection': {'ah_mode': ah_status, 'ah_home_share': float(share) if np.isfinite(share) else None,
                                       'ah_projected_home_share': ah_implied,
                                       'max_wdl_error': float(np.max(abs(observed_wdl - wdl))),
                                       'max_total_mass_error': float(total_error),
                                       'wdl_feasibility_displacement': float(np.max(abs(panel.wdl[i] - panel.requested[i])))},
                        'strategy': config['name']})
    return out


def forecast(marginal, context, artifact, *, strategy=None):
    return forecast_many([marginal], [context], artifact, strategy=strategy)[0]


def select_strategy(marginals, contexts, scores, artifact):
    """Fix a reserve rule on select only. Ties retain MAP and never move the primary."""
    if len(scores) != len(marginals) or not len(scores):
        raise ValueError('nonempty aligned selection scores are required')
    through = _partition(contexts, 'select', after=artifact.get('fit_through'))
    configs = [{'name': 'A'}, {'name': 'B'}] + [
        {'name': 'C', 'tail_threshold': threshold, 'minimum_probability_ratio': cost}
        for threshold in C_THRESHOLDS for cost in C_COSTS]
    audits = [dict(config=config, matches=len(scores), top1_hits=0, top3_hits=0, altered_top3=0,
                   top3_misses=0, miss_outside_min_max_total=0, miss_total_not_represented=0,
                   wins_against_map=0, losses_against_map=0) for config in configs]
    j = 0
    for panel, probabilities, _ in _predicted_blocks(marginals, contexts, artifact):
        for i, p in enumerate(probabilities):
            h, a = _score_pair(scores[j])
            j += 1
            cell = START[h + a] + h if h + a < SIZE else -1
            tail = float(panel.totals[i, 4:].sum())
            ranked = _rank(p)
            map_hits = cell in ranked[:3]
            for config, audit in zip(configs, audits):
                chosen = _display(p, ranked, tail, config)
                hit = cell in chosen
                audit['top1_hits'] += int(chosen[0] == cell)
                audit['top3_hits'] += int(hit)
                audit['altered_top3'] += int(set(chosen) != set(ranked[:3]))
                audit['wins_against_map'] += int(hit and not map_hits)
                audit['losses_against_map'] += int(map_hits and not hit)
                if not hit:
                    covered = TOTAL[chosen]
                    audit['top3_misses'] += 1
                    audit['miss_outside_min_max_total'] += int(h + a < min(covered) or h + a > max(covered))
                    audit['miss_total_not_represented'] += int(h + a not in covered)
    best = max(range(len(audits)), key=lambda k: audits[k]['top3_hits'])
    for audit in audits:
        audit['net_against_map'] = audit['wins_against_map'] - audit['losses_against_map']
    return {**artifact, 'strategy': configs[best], 'selection': {'matches': len(scores), 'through': through,
            'rule': 'strict Top3 gain over A with identical primary; ties use first registered rule',
            'strategies': audits}}
