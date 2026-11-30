"""基于仓内登记盘口基线重建的 M2 边际模型。此前未提交的原件未能在仓内复原。"""

from copy import deepcopy
from datetime import date, datetime
from functools import lru_cache

import numpy as np
from scipy.optimize import minimize, minimize_scalar
from scipy.special import betainc, expit, gammaln, logsumexp, softmax

from .kpi_sharp_replay import _market_input
from .sharp_consensus_kernel import pool_book_probabilities
from .three_arm_model import SIDES


VERSION = 'WCPP-MARGINAL-ADJUSTMENT-1'
GOALS = np.arange(21, dtype=float)
LOG_FACTORIAL = gammaln(GOALS + 1)
GROUPS = {
    'ah': (0, 1, 8, 9),
    'steam': (2, 3, 8, 9),
    'history': (4, 5, 6, 7),
    'combined': tuple(range(10)),
}
# For fitted shapes only the 2.5 line has training support. Smoothly turn off the
# adjustment at high implied goal means; other quoted lines use the Poisson limit.
BANDS = {'conditional_early': (2.55, 3.35), 'conditional_broad': (2.9, 3.6)}
TRAIN_LAST = date(2024, 6, 30)
SELECT_LAST = date(2025, 6, 30)
LEAGUES = frozenset(('eng.1', 'esp.1', 'ger.1', 'ita.1', 'fra.1'))


@lru_cache(maxsize=65536)
def _pooled(keys, signature):
    books = {name: dict(zip(keys, prices)) for name, prices in signature}
    probs = pool_book_probabilities(books, keys)
    if probs.min() < 1e-12:
        probs = np.maximum(probs, 1e-12)
        probs /= probs.sum()
    return tuple(probs)


def _market_probabilities(market, key, sides):
    quotes = market[key]
    signature = tuple((name, tuple(quotes[name][side] for side in sides)) for name in sorted(quotes))
    return _pooled(tuple(sides), signature)


def _number(x):
    if isinstance(x, (int, float, np.number)) and not isinstance(x, (bool, np.bool_)) and np.isfinite(x):
        return float(x)
    return 0.


def _available(context, key):
    value = context.get(key)
    return isinstance(value, (bool, int, float, np.number, np.bool_)) and value == 1


def _observed(context, key):
    mask = context.get('masks', {})
    return context.get(key) if mask.get(key, True) else None


def _ah(context):
    if not _available(context, 'has_ah'):
        return None, None
    line, probs = _observed(context, 'ah_line'), _observed(context, 'ah_probs')
    if isinstance(probs, dict):
        probs = [probs.get('home'), probs.get('away')]
    if not isinstance(line, (int, float)) or isinstance(line, bool) or not np.isfinite(line):
        return None, None
    if not float(4 * line).is_integer() or not isinstance(probs, (list, tuple, np.ndarray)) or len(probs) != 2:
        return None, None
    if any(not 0 < _number(p) < 1 for p in probs) or abs(sum(probs) - 1.) > 1e-6:
        return None, None
    return float(line), [float(p / sum(probs)) for p in probs]


def _signals(context, wdl, handicap, ah_probs):
    steam = _observed(context, 'wdl_steam')
    if isinstance(steam, (tuple, list, np.ndarray)) and len(steam) == 3:
        steam = _number(steam[0]) - _number(steam[2])
    history = np.zeros(4)
    if _available(context, 'has_history'):
        history[:] = [_number(_observed(context, key)) for key in
                      ('xg_luck_diff', 'attack_diff', 'shot_efficiency_diff', 'attack_volatility')]
    # Handicap and price together convey different information at -0.5 vs -1.25.
    # Subtract the market strength proxy so handicaps mostly explain a residual.
    ah_strength = 0. if ah_probs is None else -handicap - 1.75 * (wdl[0] - wdl[2])
    ah_price = 0. if ah_probs is None else 2 * ah_probs[0] - 1.
    ah_steam = 0. if ah_probs is None else _number(_observed(context, 'ah_steam'))
    ah_move = 0. if ah_probs is None else _number(_observed(context, 'ah_line_move'))
    return np.clip([ah_strength, ah_price, _number(steam), _number(_observed(context, 'total_steam')),
                    *history, ah_steam, ah_move], -4., 4.)


def _prepare(rows, contexts):
    if not rows or len(rows) != len(contexts):
        raise ValueError('market rows and contexts must be nonempty and aligned')
    base_wdl, over, lines, features, handicaps, ah_probs = [], [], [], [], [], []
    for row, context in zip(rows, contexts):
        if context.get('match_id', row['match_id']) != row['match_id']:
            raise ValueError('market context fixture identity mismatch')
        if row.get('game_date') != context.get('game_date', row.get('game_date')):
            raise ValueError('market context fixture date mismatch')
        if context.get('history_through') and _day(row) <= date.fromisoformat(context['history_through']):
            raise ValueError('history must precede the target match date')
        if row.get('quoted_at') and row.get('cutoff_at'):
            quoted = datetime.fromisoformat(row['quoted_at'])
            cutoff = datetime.fromisoformat(row['cutoff_at'])
            if quoted.tzinfo is None or cutoff.tzinfo is None or quoted > cutoff:
                raise ValueError('invalid or post-cutoff market clock')
        market = _market_input(row)
        wdl = _market_probabilities(market, 'books_wdl', SIDES)
        ou = _market_probabilities(market, 'books_total', ('over', 'under'))
        ah_line, ah = _ah(context)
        features.append(_signals(context, wdl, ah_line, ah))
        handicaps.append(ah_line)
        ah_probs.append(ah)
        lines.append(market['line'])
        base_wdl.append(wdl)
        over.append(ou[0])
    return {'wdl': np.array(base_wdl), 'over': np.array(over), 'lines': np.array(lines),
            'features': np.array(features), 'ah_line': handicaps, 'ah_probs': ah_probs}


def _net_legs(lines):
    quarter = np.mod(2 * lines, 1) != 0
    low = (lines - .25 * quarter)[:, None]
    high = (lines + .25 * quarter)[:, None]
    return (np.sign(GOALS - low) + np.sign(GOALS - high)) / 2.


def _cmp_probs(theta, nu):
    log_mass = theta[:, None] * GOALS - nu[:, None] * LOG_FACTORIAL
    weights = np.exp(log_mass - log_mass.max(axis=1, keepdims=True))
    return weights / weights.sum(axis=1, keepdims=True)


def _total_pmf(lines, over, nu):
    """Invert fair Asian stake shares in a finite CMP family, including split lines."""
    net = _net_legs(lines)
    nu = np.asarray(nu, dtype=float) + np.zeros(len(lines))
    if (not np.isfinite(nu).all() or np.any(nu <= 0) or not np.isfinite(over).all()
            or np.any(over <= 0) or np.any(over >= 1)):
        raise ValueError('invalid dispersion or Over probability')
    feasible = (net.min(axis=1) < 0) & (net.max(axis=1) > 0)
    contrast = np.maximum(net, 0) - over[:, None] * np.abs(net)
    # At lines outside the 0..20 support a two-sided price cannot identify the
    # distribution. Return a bounded goal-count prior with an explicit status.
    theta = nu * np.log(np.clip(lines + .25 + 2.5 * (over - .5), .12, 19.))
    lower, upper = np.full(len(lines), -60.), np.full(len(lines), 60.)
    for _ in range(64):
        prob = _cmp_probs(theta, nu)
        residual = (prob * contrast).sum(axis=1)
        pending = feasible & (np.abs(residual) > 1e-13)
        if not pending.any():
            break
        lower = np.where(pending & (residual < 0), theta, lower)
        upper = np.where(pending & (residual > 0), theta, upper)
        derivative = (prob * GOALS * contrast).sum(axis=1) - (prob * GOALS).sum(axis=1) * residual
        proposal = theta - residual / np.maximum(derivative, 1e-15)
        newton_ok = (lower < proposal) & (proposal < upper)
        theta = np.where(pending, np.where(newton_ok, proposal, (lower + upper) / 2), theta)
    prob = _cmp_probs(theta, nu)
    if np.any(feasible & (np.abs((prob * contrast).sum(axis=1)) > 1e-11)):
        raise RuntimeError('Asian stake-share inversion did not converge')
    return prob, feasible


def _exposure(lines, poisson_means, shape):
    if shape == 'global_reference':
        return np.ones(len(lines))
    if shape == 'poisson':
        return np.zeros(len(lines))
    start, end = BANDS[shape]
    t = np.clip((end - poisson_means) / (end - start), 0., 1.)
    return (lines == 2.5) * t ** 2 * (3. - 2. * t)


def _head_probs(prepared, head, spec, choice):
    raw = prepared['wdl'] if head == 'wdl' else prepared['over']
    group, weight = choice['group'], choice['weight']
    if group == 'none' or weight == 0.:
        return raw.copy()
    trained = spec[group]
    features = prepared['features'][:, GROUPS[group]] / np.array(trained['scale'])
    offset = weight * np.clip(features @ np.array(trained['coefficients']), -1.2, 1.2)
    if head == 'wdl':
        return np.where((offset == 0.).all(axis=1, keepdims=True), raw, softmax(np.log(raw) + offset, axis=1))
    # Unlike a 1x2 label, the Over settlement changes with the quoted line.
    # No fitted residual is transported to an unobserved line.
    offset = np.where(np.isin(prepared['lines'], trained['observed_lines']), offset, 0.)
    if not offset.any():
        return raw.copy()
    adjusted = expit(np.log(raw) - np.log1p(-raw) + offset)
    return np.where(offset == 0., raw, adjusted)


def _fit_head(x, market, y, weights, head):
    scale = np.maximum(np.sqrt(np.mean(x * x, axis=0)), .03)
    x = x / scale
    dim = (x.shape[1], 3) if head == 'wdl' else (x.shape[1],)
    n = max(1., weights.sum())
    log_market = np.log(market) if head == 'wdl' else np.log(market) - np.log1p(-market)
    ridge = .06

    def objective(flat):
        coef = np.reshape(flat, dim)
        logits = log_market + x @ coef
        if head == 'wdl':
            ll = logsumexp(logits, axis=1) - (y * logits).sum(axis=1)
            error = (softmax(logits, axis=1) - y) * weights[:, None]
        else:
            ll = np.logaddexp(0., logits) - y * logits
            error = (expit(logits) - y) * weights
        penalty = .5 * ridge * np.sum(coef * coef)
        return float(ll @ weights / n + penalty), (x.T @ error / n + ridge * coef).ravel()

    result = minimize(objective, np.zeros(np.prod(dim)), jac=True, method='L-BFGS-B',
                      options={'maxiter': 100, 'gtol': 1e-9, 'ftol': 1e-13})
    if not result.success or not np.isfinite(result.x).all():
        raise ValueError('market residual fit failed: ' + str(result.message))
    return {'scale': scale.tolist(), 'coefficients': result.x.reshape(dim).tolist()}


def _scores(rows):
    scores = []
    for row in rows:
        pair = [row.get(k) for k in ('home_goals', 'away_goals')]
        if (any(type(v) is not int or v < 0 for v in pair) or sum(pair) >= len(GOALS)
                or row.get('score_basis', 'regulation_90') != 'regulation_90'):
            raise ValueError('fit/selection needs supported regulation scores')
        scores.append(pair)
    scores = np.array(scores)
    goals = scores.sum(axis=1)
    outcome = np.sign(scores[:, 1] - scores[:, 0]) + 1
    return goals, outcome


def _day(row):
    return date.fromisoformat(row['game_date'])


def _validate_partition(rows, part, after=None):
    if not rows or len({r['match_id'] for r in rows}) != len(rows):
        raise ValueError('empty or duplicate fixture partition')
    if any(r.get('cohort') not in LEAGUES for r in rows):
        raise ValueError('training and selection are restricted to the five registered leagues')
    first, last = min(map(_day, rows)), max(map(_day, rows))
    if part == 'fit' and (first < date(2019, 7, 1) or last > TRAIN_LAST):
        raise ValueError('only 2019/20 through 2023/24 may fit marginal parameters')
    if part == 'select' and (first <= TRAIN_LAST or last > SELECT_LAST or after and first <= date.fromisoformat(after)):
        raise ValueError('model selection requires the later 2024/25 cohort')
    return last.isoformat()


def _ordered(rows, contexts):
    if len(rows) != len(contexts):
        raise ValueError('market rows and contexts must be aligned')
    order = sorted(range(len(rows)), key=lambda i: (rows[i]['game_date'], rows[i]['match_id']))
    return [rows[i] for i in order], [contexts[i] for i in order]


def neutral_marginals():
    return {'version': VERSION, 'fit_count': 0, 'fit_through': None, 'wdl': {}, 'ou': {},
            'shape_anchors': {'poisson': 1.}, 'choice_origin': 'market_only_initial_window',
            'choices': {'wdl': {'group': 'none', 'weight': 0.}, 'ou': {'group': 'none', 'weight': 0.},
                        'shape': 'poisson'}}


def fit_marginals(rows, contexts):
    through = _validate_partition(rows, 'fit')
    rows, contexts = _ordered(rows, contexts)
    market = _prepare(rows, contexts)
    goals, outcome = _scores(rows)
    lines, over = market['lines'], market['over']
    true_net = _net_legs(lines)[np.arange(len(goals)), goals]
    poisson, _ = _total_pmf(lines, over, 1.)
    means = (poisson * GOALS).sum(axis=1)
    art = neutral_marginals()
    for group, indices in GROUPS.items():
        x = market['features'][:, indices]
        art['wdl'][group] = _fit_head(x, market['wdl'], np.eye(3)[outcome], np.ones(len(x)), 'wdl')
        art['ou'][group] = _fit_head(x, over, (true_net > 0).astype(float), np.abs(true_net), 'ou')
        art['ou'][group]['observed_lines'] = np.unique(lines[np.abs(true_net) > 0]).tolist()
    for shape in ('global_reference', *BANDS):
        exposure = _exposure(lines, means, shape)
        active = exposure > 0
        if not active.any():
            art['shape_anchors'][shape] = 1.
            continue

        def nll(anchor):
            nu = 1. + (anchor - 1.) * exposure[active]
            prob, _ = _total_pmf(lines[active], over[active], nu)
            value = prob[np.arange(len(prob)), goals[active]]
            return float(-np.log(np.maximum(value, 1e-300)).mean())

        result = minimize_scalar(nll, bounds=(.75, 1.35), method='bounded', options={'xatol': 1e-6})
        if not result.success:
            raise ValueError('conditional dispersion fit failed')
        art['shape_anchors'][shape] = float(result.x)
    # Used by the chronological fit folds. No choice here depends on selection.
    art.update(fit_count=len(rows), fit_through=through, choice_origin='fixed_development_recipe')
    art['choices'] = {'wdl': {'group': 'combined', 'weight': .5},
                      'ou': {'group': 'combined', 'weight': .5}, 'shape': 'conditional_broad'}
    return art


def _components(market, art, wdl_choice, ou_choice, shape):
    wdl = _head_probs(market, 'wdl', art['wdl'], wdl_choice)
    over = _head_probs(market, 'ou', art['ou'], ou_choice)
    lines = market['lines']
    poisson, feasible = _total_pmf(lines, over, 1.)
    means = (poisson * GOALS).sum(axis=1)
    nu = 1. + (art['shape_anchors'][shape] - 1.) * _exposure(lines, means, shape)
    total = poisson.copy()
    changed = nu != 1.
    if changed.any():
        total[changed], _ = _total_pmf(lines[changed], over[changed], nu[changed])
    draw = wdl[:, 1]
    # 0-0 is compulsory on T=0. Only even totals can draw. Stay in the
    # representable interior on contradictory extreme quotes; disclose the repair.
    min_draw = total[:, 0]
    max_draw = total[:, ::2].sum(axis=1)
    slack = np.minimum(1e-9, (max_draw - min_draw) * .01)
    pooled_draw = np.clip(draw, min_draw + slack, max_draw - slack)
    projected = wdl.copy()
    # Do not numerically perturb compatible forecasts.
    modified = draw != pooled_draw
    if modified.any():
        others = wdl[modified][:, [0, 2]]
        others = others / others.sum(axis=1, keepdims=True) * (1 - pooled_draw[modified, None])
        projected[modified] = np.column_stack((others[:, 0], pooled_draw[modified], others[:, 1]))
    return projected, total, nu, feasible, modified, over


def _directions(total, lines):
    net = _net_legs(lines)
    fw = (total * (net == 1)).sum(axis=1) - (total * (net == -1)).sum(axis=1)
    nonpush = np.maximum(1. - (total * (net == 0)).sum(axis=1), 1e-300)
    diff = fw / nonpush
    settlement_diff = 2. * (total * net).sum(axis=1)
    return (diff > 1e-12) | ((np.abs(diff) <= 1e-12) & (settlement_diff >= -1e-12))


def _metrics(wdl, total, lines, goals, outcome):
    ix = np.arange(len(goals))
    net = _net_legs(lines)
    observed = net[ix, goals]
    classes = np.array([-1., -.5, 0., .5, 1.])
    settlement_probs = np.stack([(total * (net == cls)).sum(axis=1) for cls in classes], axis=1)
    categories = np.searchsorted(classes, observed)
    picks_over = _directions(total, lines)
    hits = (picks_over & (observed == 1)) | (~picks_over & (observed == -1))
    return {'n': len(ix), 'wdl_nll': float(-np.log(np.maximum(wdl[ix, outcome], 1e-300)).mean()),
            'wdl_brier': float(np.square(wdl - np.eye(3)[outcome]).sum(axis=1).mean()),
            'wdl_hits': int((wdl.argmax(axis=1) == outcome).sum()),
            'ou_nll': float(-np.log(np.maximum(settlement_probs[ix, categories], 1e-300)).mean()),
            'ou_brier': float(np.square(settlement_probs - np.eye(5)[categories]).sum(axis=1).mean()),
            'ou_full_hits': int(hits.sum()), 'ou_non_push': int((observed != 0.).sum()),
            'total_nll': float(-np.log(np.maximum(total[ix, goals], 1e-300)).mean())}


def _eligible(value, base, head):
    hit = 'wdl_hits' if head == 'wdl' else 'ou_full_hits'
    return (value[head + '_nll'] <= base[head + '_nll'] + 1e-12
            and value[head + '_brier'] <= base[head + '_brier'] + 1e-12 and value[hit] >= base[hit])


def select_marginals(artifact, rows, contexts):
    if artifact.get('version') != VERSION or not artifact['fit_count']:
        raise ValueError('selection requires a fitted marginal artifact')
    _validate_partition(rows, 'select', artifact['fit_through'])
    rows, contexts = _ordered(rows, contexts)
    market = _prepare(rows, contexts)
    goals, outcome = _scores(rows)
    lines = market['lines']
    neutral = {'group': 'none', 'weight': 0.}
    diagnostics = {}

    def evaluate(wdl_choice, ou_choice, shape):
        wdl, total, _, _, _, _ = _components(market, artifact, wdl_choice, ou_choice, shape)
        return _metrics(wdl, total, lines, goals, outcome)

    baseline = evaluate(neutral, neutral, 'poisson')
    diagnostics['baseline'] = baseline
    choices = {'wdl': neutral, 'ou': neutral}
    for head in ('wdl', 'ou'):
        table = {}
        best = baseline
        for group in GROUPS:
            for weight in (.25, .5, 1.):
                proposal = {'group': group, 'weight': weight}
                trial = dict(choices)
                trial[head] = proposal
                value = evaluate(trial['wdl'], trial['ou'], 'poisson')
                table[group + ':' + str(weight)] = value
                if _eligible(value, baseline, head) and value[head + '_nll'] < best[head + '_nll'] - 1e-12:
                    best = value
                    choices[head] = proposal
        diagnostics[head + '_ablations'] = table
    choices['shape'] = 'poisson'
    shape_base = evaluate(choices['wdl'], choices['ou'], 'poisson')
    diagnostics['dispersion'] = {'poisson': shape_base}
    best = shape_base
    for shape in ('global_reference', *BANDS):
        metrics = evaluate(choices['wdl'], choices['ou'], shape)
        diagnostics['dispersion'][shape] = metrics
        if (shape != 'global_reference' and metrics['total_nll'] < best['total_nll'] - 1e-12
                and _eligible(metrics, baseline, 'wdl') and _eligible(metrics, baseline, 'ou')):
            choices['shape'], best = shape, metrics
    selected = evaluate(choices['wdl'], choices['ou'], choices['shape'])
    # Interactions through the feasible draw interval are rechecked jointly.
    if not (_eligible(selected, baseline, 'wdl') and _eligible(selected, baseline, 'ou')):
        choices = {'wdl': neutral, 'ou': neutral, 'shape': 'poisson'}
        selected = baseline
    diagnostics['selected'] = selected
    diagnostics['context_coverage'] = {
        'matches': len(rows), 'has_history': int(sum(_available(c, 'has_history') for c in contexts)),
        'has_paired_ah': sum(probs is not None for probs in market['ah_probs']),
        **{key: sum(_observed(c, key) is not None for c in contexts)
           for key in ('wdl_steam', 'total_steam', 'ah_steam', 'ah_line_move',
                       'attack_diff', 'attack_volatility', 'xg_luck_diff', 'shot_efficiency_diff')}}
    # Compare the same calibrated market inputs across the two extrapolation
    # regimes, retaining empty unfamiliar-line bins as explicit zero evidence.
    _, poisson, _, _, _, _ = _components(market, artifact, choices['wdl'], choices['ou'], 'poisson')
    means = (poisson * GOALS).sum(axis=1)
    diagnostics['total_nll_by_regime'] = {}
    for name, mask in {'other_lines': lines != 2.5, 'high_mean': means >= 3.6,
                       'regular_2_5': (lines == 2.5) & (means < 3.6)}.items():
        segment = {'n': int(mask.sum())}
        for shape in dict.fromkeys(('poisson', 'global_reference', choices['shape'])):
            _, probs, _, _, _, _ = _components(market, artifact, choices['wdl'], choices['ou'], shape)
            true_mass = probs[np.arange(len(rows)), goals]
            segment[shape] = float(-np.log(np.maximum(true_mass[mask], 1e-300)).mean()) if mask.any() else None
        diagnostics['total_nll_by_regime'][name] = segment
    diagnostics['target_metrics'] = {
        'ou_nll_and_brier': 'five settlement probabilities for Over; symmetric under reversal',
        'ou_hits': 'strict full win, excluding whole pushes only',
        'selection_rule': 'require NLL, Brier and full-population hits non-degradation; order by NLL'}
    art = deepcopy(artifact)
    art.update(choices=choices, choice_origin='selection_locked', select_count=len(rows))
    return art, diagnostics


def _goal_allocation(total, wdl):
    # Conditional on total goals, find the binomial split that matches the
    # calibrated home/away ratio given a decisive result.
    goals = GOALS[1:]
    threshold = np.floor(goals / 2.) + 1.
    b = goals - threshold + 1.
    target = wdl[:, 0] / np.maximum(wdl[:, 0] + wdl[:, 2], 1e-300)
    lower, upper = np.zeros(len(total)), np.ones(len(total))
    for _ in range(32):
        frac = ((lower + upper) / 2.)[:, None]
        home = (total[:, 1:] * betainc(threshold, b, frac)).sum(axis=1)
        away = (total[:, 1:] * betainc(threshold, b, 1. - frac)).sum(axis=1)
        lo = home - target * (home + away) < 0.
        lower, upper = np.where(lo, frac[:, 0], lower), np.where(lo, upper, frac[:, 0])
    mu = (total * GOALS).sum(axis=1)
    home = mu * (lower + upper) / 2
    return home, mu - home


def forecast_marginals(rows, contexts, artifact):
    if artifact.get('version') != VERSION:
        raise ValueError('unexpected marginal artifact version')
    if artifact['fit_through'] and any(_day(r) <= date.fromisoformat(artifact['fit_through']) for r in rows):
        raise ValueError('prediction must be strictly later than fitted match dates')
    market = _prepare(rows, contexts)
    choice = artifact['choices']
    wdl, total, nu, feasible, repair, over = _components(
        market, artifact, choice['wdl'], choice['ou'], choice['shape'])
    home, away = _goal_allocation(total, wdl)
    directions = _directions(total, market['lines'])
    return [{'wdl_probs': w.tolist(), 'total_probs': t.tolist(), 'expected_home_goals': float(home[i]),
             'expected_away_goals': float(away[i]), 'ah_line': market['ah_line'][i], 'ah_probs': market['ah_probs'][i],
             'line': float(market['lines'][i]), 'total_direction': 'over' if directions[i] else 'under',
             'conditional_nu': float(nu[i]), 'calibrated_over_stake_share': float(over[i]),
             'total_quote_status': 'aligned' if feasible[i] else 'no_two_sided_stake_on_supported_totals',
             'draw_feasibility_adjusted': bool(repair[i])} for i, (w, t) in enumerate(zip(wdl, total))]


def forecast_marginal(row, context, artifact):
    return forecast_marginals([row], [context], artifact)[0]


def rolling_fit_forecasts(rows, contexts):
    """中性首个赛季，随后固定预设配方仅用此前完整赛季，输出保留输入行序。"""
    _validate_partition(rows, 'fit')
    if len(rows) != len(contexts):
        raise ValueError('market rows and contexts must be aligned')
    by_season = {}
    for i, row in enumerate(rows):
        day = _day(row)
        year = day.year - int(day.month < 7)
        # A delayed season can continue after 30 June, so use its registered
        # season rather than treating those fixtures as a new fit fold.
        season = str(row.get('season', ''))
        if len(season) == 4 and season.isdigit() and int(season[2:]) == (int(season[:2]) + 1) % 100:
            year = 2000 + int(season[:2])
        by_season.setdefault(year, []).append(i)
    out = [None] * len(rows)
    previous = []
    for year in sorted(by_season):
        target = by_season[year]
        first = min(_day(rows[i]) for i in target)
        available = [i for i in previous if _day(rows[i]) < first]
        model = fit_marginals([rows[i] for i in available], [contexts[i] for i in available]) if available else neutral_marginals()
        forecast = forecast_marginals([rows[i] for i in target], [contexts[i] for i in target], model)
        for i, result in zip(target, forecast):
            out[i] = result
        previous.extend(target)
    return out
