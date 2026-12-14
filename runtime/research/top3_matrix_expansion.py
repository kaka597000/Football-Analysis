"""Read-only 21x21 joint-matrix Top3 alternates expansion shadow arm (G_top3_matrix_expansion).

Strictly orthogonal to F_top1_rerank (PR-E):
- Always preserves A_baseline's primary score:
  ``arm['primary'] == baseline['primary']`` and ``arm['top3'][0] == baseline['primary']``.
- Adjusts the full 21x21 C1 score matrix via a two-stage
  ``P(total goals) * P(home goals | total goals)`` decomposition driven by
  PR-D score-market features (``alternate_totals``, ``btts``, and optionally
  dual-family ``team_totals``), then I-projects back onto A_baseline's exact
  match constraints ``(wdl_probabilities, primary_line, total_settlements / over_share)``.
- Selects the top 2 distinct scores other than ``baseline['primary']`` from the
  projected 21x21 matrix (allowing scores outside C1/D1 Top6 such as 0-0, 3-1,
  4-0, or upset scores to enter naturally without fixed slots).
- Enforces >= 2 independent bookmaker families (via ``top1_rerank._bookmaker_family``)
  and PR-D 60-minute freshness on every participating signal; fails closed to
  A_baseline via ``_fallback`` whenever no signal qualifies or projection fails.
"""
from collections import defaultdict
from copy import deepcopy
import json
import math
import statistics

import numpy as np

try:
    from runtime.quote_contract import digest
    from runtime.sharp_consensus_kernel import (
        DEFAULT_TOTAL_OBJECTIVE,
        SHAPE,
        SIDES,
        TOTAL_DIRECTION_OBJECTIVES,
        score_picks,
    )
except ModuleNotFoundError:
    from quote_contract import digest
    from sharp_consensus_kernel import (
        DEFAULT_TOTAL_OBJECTIVE,
        SHAPE,
        SIDES,
        TOTAL_DIRECTION_OBJECTIVES,
        score_picks,
    )

from .alert_aware_top3 import valid_top3
from .score_distribution_audit import parse_score
from .top1_rerank import (
    MIN_BOOKMAKER_COUNT,
    PROBABILITY_FLOOR,
    SIGNAL_TILT_CAP,
    SIGNAL_WEIGHT,
    _bookmaker_family,
)


TOP3_EXPANSION_ARM = 'G_top3_matrix_expansion'
MATRIX_BASIS = 'C1_SCORE_MARKET_EXPANDED'
IPF_MAX_ITERATIONS = 500
IPF_TOLERANCE = 1e-14
PROJECTION_TOLERANCE = 1e-12
_SETTLEMENT_KEYS = ('loss', 'half_loss', 'push', 'half_win', 'win')


def _finite(value):
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


def _clip(value, cap=SIGNAL_TILT_CAP):
    return max(-cap, min(cap, float(value)))


def _valid_quarter_line(value):
    max_goals = sum(SHAPE) - 2
    return _finite(value) and 0.0 <= float(value) <= max_goals and (4.0 * float(value)).is_integer()


def _total_goals_distribution(matrix):
    home_idx, away_idx = np.indices(matrix.shape)
    goals = home_idx + away_idx
    dist = {str(g): round(float(np.sum(matrix[goals == g])), 6) for g in range(5)}
    dist['5+'] = round(float(np.sum(matrix[goals >= 5])), 6)
    return dist


def _expansion_evidence_summary(score_features, *, skipped_signals=None, signal_details=None, projection_meta=None):
    """Build a compact, JSON-native evidence summary scoped to score-market expansion inputs."""
    sf = score_features if isinstance(score_features, dict) else {}
    markets = {}
    for key in ('alternate_totals', 'btts'):
        sec = sf.get(key) if isinstance(sf.get(key), dict) else {}
        status = sec.get('status') if isinstance(sec.get('status'), str) else 'UNAVAILABLE'
        reason = sec.get('reason') if isinstance(sec.get('reason'), str) else (
            None if status == 'AVAILABLE' else 'NOT_REQUESTED'
        )
        book_count = sec.get('qualified_book_count', sec.get('book_count', 0))
        entry = {
            'status': status,
            'reason': reason,
            'source_provider': sec.get('source_provider'),
            'bookmaker_count': int(book_count) if isinstance(book_count, int) and not isinstance(book_count, bool) else 0,
            'sharp_book_count': int(sec.get('sharp_book_count', 0))
            if isinstance(sec.get('sharp_book_count'), int) and not isinstance(sec.get('sharp_book_count'), bool) else 0,
            'lag_minutes': sec.get('lag_minutes'),
        }
        if key == 'alternate_totals' and status == 'AVAILABLE':
            entry['monotonicity_ok'] = sec.get('monotonicity_ok')
            entry['bilateral_line_count'] = sec.get('bilateral_line_count', 0)
        quotes = sec.get('quotes')
        if isinstance(quotes, list) and quotes:
            shas = sorted({q['source_sha256'] for q in quotes if isinstance(q, dict) and isinstance(q.get('source_sha256'), str)})
            if shas:
                entry['source_sha256s'] = shas
        markets[key] = entry
    summary = {'markets': markets}
    if skipped_signals:
        summary['skipped_signals'] = skipped_signals
    if signal_details:
        summary['signal_details'] = signal_details
    if projection_meta:
        summary['projection'] = projection_meta
    return json.loads(json.dumps(summary, allow_nan=False))


def _stage1_alternate_totals_tilts(matrix, coords, alt):
    """Compute bounded diagonal log tilts ``tilt[g]`` for Stage 1 P(total goals = g)."""
    if not isinstance(alt, dict):
        return None, 'NOT_REQUESTED', None
    if alt.get('status') != 'AVAILABLE':
        reason = alt.get('reason')
        return None, reason if isinstance(reason, str) and reason else 'FEATURE_UNAVAILABLE', None
    book_count = alt.get('qualified_book_count')
    if not isinstance(book_count, int) or isinstance(book_count, bool) or book_count < MIN_BOOKMAKER_COUNT:
        return None, 'INSUFFICIENT_BOOKMAKERS', {'bookmaker_family_count': 0}
    if alt.get('monotonicity_ok') is not True:
        return None, 'MONOTONICITY_VIOLATION', None

    lines = alt.get('lines')
    if not isinstance(lines, list) or not lines:
        return None, 'NO_VALID_LINES', None

    quotes_by_line = defaultdict(lambda: defaultdict(list))
    market_families = set()
    raw_quotes = alt.get('quotes')
    if isinstance(raw_quotes, list):
        for q in raw_quotes:
            if not isinstance(q, dict):
                continue
            fam = _bookmaker_family(q.get('bookmaker'))
            lv = q.get('line')
            if fam is None:
                continue
            market_families.add(fam)
            if _finite(lv) and lv > 0 and (4.0 * float(lv)).is_integer():
                p_ov = q.get('p_over')
                quotes_by_line[float(lv)][fam].append(
                    float(p_ov) if _finite(p_ov) and 0.0 < p_ov < 1.0 else None
                )
    for entry in lines:
        if isinstance(entry, dict) and isinstance(entry.get('books'), list):
            for bk in entry['books']:
                fam = _bookmaker_family(bk)
                if fam is not None:
                    market_families.add(fam)

    if len(market_families) < MIN_BOOKMAKER_COUNT:
        return None, 'INSUFFICIENT_BOOKMAKERS', {
            'bookmaker_family_count': len(market_families),
            'bookmaker_families': sorted(market_families),
        }

    home_idx, away_idx = coords
    total_goals = home_idx + away_idx
    dual_lines = []
    skipped_single_family_lines = []
    for entry in lines:
        if not isinstance(entry, dict):
            continue
        line_val = entry.get('line')
        p_over = entry.get('p_over')
        p_under = entry.get('p_under')
        if (not _finite(line_val) or line_val <= 0 or not (4.0 * float(line_val)).is_integer()
                or not _finite(p_over) or not _finite(p_under)
                or not (0.0 < p_over < 1.0) or not (0.0 < p_under < 1.0)):
            continue
        lv = float(line_val)

        fam_map = quotes_by_line.get(lv)
        line_families = set(fam_map.keys()) if fam_map else set()
        if isinstance(entry.get('books'), list):
            for bk in entry['books']:
                fam = _bookmaker_family(bk)
                if fam is not None:
                    line_families.add(fam)
        if len(line_families) < MIN_BOOKMAKER_COUNT:
            skipped_single_family_lines.append(lv)
            continue

        if fam_map and len(fam_map) >= MIN_BOOKMAKER_COUNT:
            fam_overs = []
            for _fam, vals in sorted(fam_map.items()):
                valid_vals = [v for v in vals if v is not None]
                if valid_vals:
                    fam_overs.append(float(statistics.median(valid_vals)))
            if len(fam_overs) == len(fam_map):
                p_mkt_over = float(statistics.median(fam_overs))
                p_mkt_under = 1.0 - p_mkt_over
            else:
                p_mkt_over, p_mkt_under = float(p_over), float(p_under)
        else:
            p_mkt_over, p_mkt_under = float(p_over), float(p_under)

        legs = (lv,) if (lv * 2.0).is_integer() else (lv - 0.25, lv + 0.25)
        net_stake = sum(np.sign(total_goals - leg) for leg in legs) / len(legs)
        win_stake = float(np.sum(matrix * np.maximum(net_stake, 0.0)))
        lose_stake = float(np.sum(matrix * np.maximum(-net_stake, 0.0)))
        if win_stake <= PROBABILITY_FLOOR or lose_stake <= PROBABILITY_FLOOR:
            continue
        p_c1_over = win_stake / (win_stake + lose_stake)
        p_c1_under = 1.0 - p_c1_over
        if p_c1_over <= PROBABILITY_FLOOR or p_c1_under <= PROBABILITY_FLOOR:
            continue
        dual_lines.append((lv, legs, p_mkt_over, p_mkt_under, p_c1_over, p_c1_under, sorted(line_families)))

    if not dual_lines:
        return None, 'INSUFFICIENT_DUAL_BOOK_LINES', {
            'total_lines': len(lines),
            'bookmaker_family_count': len(market_families),
            'skipped_single_family_lines': skipped_single_family_lines,
        }

    max_goals = matrix.shape[0] + matrix.shape[1] - 2
    g_tilts = np.zeros(max_goals + 1, dtype=float)
    for g_val in range(max_goals + 1):
        contribs = []
        for _lv, legs, p_mkt_over, p_mkt_under, p_c1_over, p_c1_under, _fams in dual_lines:
            cell_stake = sum(math.copysign(1.0, g_val - leg) if g_val != leg else 0.0 for leg in legs) / len(legs)
            if cell_stake > 0.0:
                contribs.append(cell_stake * math.log(p_mkt_over / p_c1_over))
            elif cell_stake < 0.0:
                contribs.append((-cell_stake) * math.log(p_mkt_under / p_c1_under))
            else:
                contribs.append(0.0)
        g_tilts[g_val] = _clip(sum(contribs) / len(contribs))

    detail = {
        'bookmaker_count': len(market_families),
        'bookmaker_family_count': len(market_families),
        'bookmaker_families': sorted(market_families),
        'dual_book_lines': [item[0] for item in dual_lines],
        'dual_book_line_count': len(dual_lines),
        'skipped_single_family_lines': skipped_single_family_lines,
    }
    return g_tilts, None, detail


def _stage2_btts_tilts(matrix, coords, btts):
    """Compute bounded 21x21 BTTS log-tilt matrix for Stage 2 P(home | total goals = g)."""
    if not isinstance(btts, dict):
        return None, 'NOT_REQUESTED', None
    if btts.get('status') != 'AVAILABLE':
        reason = btts.get('reason')
        return None, reason if isinstance(reason, str) and reason else 'FEATURE_UNAVAILABLE', None
    book_count = btts.get('qualified_book_count')
    quotes = btts.get('quotes')
    by_family = defaultdict(list)
    if isinstance(quotes, list):
        for q in quotes:
            if not isinstance(q, dict):
                continue
            fam = _bookmaker_family(q.get('bookmaker'))
            if fam is None:
                continue
            p_y = q.get('p_yes')
            by_family[fam].append(float(p_y) if _finite(p_y) and 0.0 < p_y < 1.0 else None)
    if (not isinstance(book_count, int) or isinstance(book_count, bool)
            or book_count < MIN_BOOKMAKER_COUNT or len(by_family) < MIN_BOOKMAKER_COUNT):
        return None, 'INSUFFICIENT_BOOKMAKERS', {
            'bookmaker_family_count': len(by_family),
            'bookmaker_families': sorted(by_family),
        }

    fam_p_yes = []
    for _fam, vals in sorted(by_family.items()):
        valid_vals = [v for v in vals if v is not None]
        if valid_vals:
            fam_p_yes.append(float(statistics.median(valid_vals)))
    if len(fam_p_yes) == len(by_family):
        p_mkt_yes = float(statistics.median(fam_p_yes))
        p_mkt_no = 1.0 - p_mkt_yes
    else:
        p_mkt_yes = btts.get('p_yes')
        p_mkt_no = btts.get('p_no')
    if not (_finite(p_mkt_yes) and _finite(p_mkt_no) and 0.0 < p_mkt_yes < 1.0 and 0.0 < p_mkt_no < 1.0):
        return None, 'INVALID_SIGNAL_VALUES', None

    home_idx, away_idx = coords
    is_btts = (home_idx >= 1) & (away_idx >= 1)
    p_c1_yes = float(np.sum(matrix[is_btts]))
    p_c1_no = float(np.sum(matrix[~is_btts]))
    if p_c1_yes <= PROBABILITY_FLOOR or p_c1_no <= PROBABILITY_FLOOR:
        return None, 'DEGENERATE_C1_BTTS_SUPPORT', None

    tilt_yes = _clip(math.log(p_mkt_yes / p_c1_yes))
    tilt_no = _clip(math.log(p_mkt_no / p_c1_no))
    tilt_matrix = np.where(is_btts, tilt_yes, tilt_no)
    detail = {
        'bookmaker_count': len(by_family),
        'bookmaker_family_count': len(by_family),
        'bookmaker_families': sorted(by_family),
        'p_mkt_yes': round(float(p_mkt_yes), 6),
        'p_c1_yes': round(p_c1_yes, 6),
    }
    return tilt_matrix, None, detail


def _stage2_team_totals_tilts(matrix, coords, team_totals):
    """Optionally compute bounded 21x21 Stage 2 tilt from dual-family team_totals quotes."""
    if not isinstance(team_totals, dict) or team_totals.get('status') != 'AVAILABLE':
        return None, None
    quotes = team_totals.get('quotes')
    if not isinstance(quotes, list) or not quotes:
        return None, None

    grouped = defaultdict(lambda: defaultdict(list))
    shas = set()
    for q in quotes:
        if not isinstance(q, dict):
            continue
        team = q.get('team')
        line_val = q.get('line')
        share = q.get('over_share')
        fam = _bookmaker_family(q.get('bookmaker'))
        if (team not in ('home', 'away') or fam is None or not _valid_quarter_line(line_val)
                or float(line_val) <= 0.0 or not _finite(share) or not (0.0 < float(share) < 1.0)):
            continue
        grouped[(team, float(line_val))][fam].append(float(share))
        if isinstance(q.get('source_sha256'), str):
            shas.add(q['source_sha256'])

    home_idx, away_idx = coords
    metrics = {'home': home_idx, 'away': away_idx}
    team_contribs = defaultdict(list)
    used_families = set()
    used_lines = []
    for (team, lv), fam_map in sorted(grouped.items()):
        if len(fam_map) < MIN_BOOKMAKER_COUNT:
            continue
        fam_shares = [float(statistics.median(vals)) for _fam, vals in sorted(fam_map.items())]
        p_mkt_over = float(statistics.median(fam_shares))
        p_mkt_under = 1.0 - p_mkt_over
        if not (0.0 < p_mkt_over < 1.0 and 0.0 < p_mkt_under < 1.0):
            continue
        legs = (lv,) if (lv * 2.0).is_integer() else (lv - 0.25, lv + 0.25)
        net_stake = sum(np.sign(metrics[team] - leg) for leg in legs) / len(legs)
        win_stake = float(np.sum(matrix * np.maximum(net_stake, 0.0)))
        lose_stake = float(np.sum(matrix * np.maximum(-net_stake, 0.0)))
        if win_stake <= PROBABILITY_FLOOR or lose_stake <= PROBABILITY_FLOOR:
            continue
        p_c1_over = win_stake / (win_stake + lose_stake)
        p_c1_under = 1.0 - p_c1_over
        if p_c1_over <= PROBABILITY_FLOOR or p_c1_under <= PROBABILITY_FLOOR:
            continue
        raw_tilt = np.where(
            net_stake > 0.0,
            net_stake * math.log(p_mkt_over / p_c1_over),
            np.where(net_stake < 0.0, (-net_stake) * math.log(p_mkt_under / p_c1_under), 0.0),
        )
        team_contribs[team].append(raw_tilt)
        used_families.update(fam_map.keys())
        used_lines.append({'team': team, 'line': lv, 'bookmaker_families': sorted(fam_map)})

    if not team_contribs or len(used_families) < MIN_BOOKMAKER_COUNT:
        return None, None

    combined = np.zeros_like(matrix, dtype=float)
    for _team, arrays in sorted(team_contribs.items()):
        combined += np.clip(np.mean(arrays, axis=0), -SIGNAL_TILT_CAP, SIGNAL_TILT_CAP)
    tilt_matrix = np.clip(combined, -SIGNAL_TILT_CAP, SIGNAL_TILT_CAP)
    detail = {
        'bookmaker_count': len(used_families),
        'bookmaker_family_count': len(used_families),
        'bookmaker_families': sorted(used_families),
        'dual_book_lines': used_lines,
    }
    if shas:
        detail['source_sha256s'] = sorted(shas)
    return tilt_matrix, detail


def _select_fallback_reason(skipped_signals):
    reasons = set(skipped_signals.values())
    priority = (
        'STALE_OVER_60M',
        'INSUFFICIENT_BOOKMAKERS',
        'INSUFFICIENT_DUAL_BOOK_LINES',
        'MONOTONICITY_VIOLATION',
        'ONE_SIDED_ONLY',
        'IDENTITY_CONFLICT',
        'MISSING_RECEIPT',
        'MARKET_NOT_OPEN',
    )
    for code in priority:
        if code in reasons:
            if code == 'INSUFFICIENT_DUAL_BOOK_LINES':
                return 'INSUFFICIENT_BOOKMAKERS'
            return code
    return 'NO_ELIGIBLE_SCORE_MARKET_SIGNALS'


def _project_to_market_constraints(m2, coords, baseline, *, total_objective=DEFAULT_TOTAL_OBJECTIVE):
    """Exact KL I-projection of m2 onto A_baseline's (WDL, 5-way Asian total settlements)."""
    if not isinstance(total_objective, str) or total_objective not in TOTAL_DIRECTION_OBJECTIVES:
        raise ValueError('INVALID_TOTAL_DIRECTION_OBJECTIVE')
    line = baseline.get('line')
    if not _valid_quarter_line(line):
        raise ValueError('INVALID_BASELINE_LINE')
    line = float(line)

    wdl_probs = baseline.get('wdl_probabilities')
    if not isinstance(wdl_probs, dict) or not all(
        k in wdl_probs and _finite(wdl_probs[k]) and wdl_probs[k] >= 0.0 for k in SIDES
    ):
        raise ValueError('INVALID_BASELINE_WDL')
    target_wdl = np.array([float(wdl_probs[k]) for k in SIDES], dtype=float)
    if not math.isclose(float(target_wdl.sum()), 1.0, rel_tol=0.0, abs_tol=1e-8):
        raise ValueError('INVALID_BASELINE_WDL')

    settlements = baseline.get('total_settlements')
    if not isinstance(settlements, dict) or set(settlements.keys()) != {'over', 'under'}:
        raise ValueError('INVALID_BASELINE_SETTLEMENTS')
    over_s = settlements['over']
    under_s = settlements['under']
    if not (isinstance(over_s, dict) and isinstance(under_s, dict)
            and all(k in over_s and _finite(over_s[k]) and over_s[k] >= 0.0 for k in _SETTLEMENT_KEYS)
            and all(k in under_s and _finite(under_s[k]) and under_s[k] >= 0.0 for k in _SETTLEMENT_KEYS)):
        raise ValueError('INVALID_BASELINE_SETTLEMENTS')
    target_cat = np.array([float(over_s[k]) for k in _SETTLEMENT_KEYS], dtype=float)
    if not math.isclose(float(target_cat.sum()), 1.0, rel_tol=0.0, abs_tol=1e-8):
        raise ValueError('INVALID_BASELINE_SETTLEMENTS')

    base_win_stake = float(over_s['win']) + 0.5 * float(over_s['half_win'])
    base_lose_stake = float(over_s['loss']) + 0.5 * float(over_s['half_loss'])
    if base_win_stake + base_lose_stake <= PROBABILITY_FLOOR:
        raise ValueError('PROJECTION_DEGENERATE_TOTAL_SUPPORT')
    baseline_over_share = base_win_stake / (base_win_stake + base_lose_stake)

    home_idx, away_idx = coords
    goals = home_idx + away_idx
    sides = np.where(home_idx > away_idx, 0, np.where(home_idx == away_idx, 1, 2))
    legs = (line,) if (line * 2.0).is_integer() else (line - 0.25, line + 0.25)
    net = sum(np.sign(goals - leg) for leg in legs) / len(legs)
    category = np.rint(net * 2.0 + 2.0).astype(int)
    groups = sides * 5 + category
    masses = np.bincount(groups.ravel(), weights=m2.ravel(), minlength=15).reshape(3, 5)

    if np.any((target_wdl > PROBABILITY_FLOOR) & (masses.sum(axis=1) <= 0.0)):
        raise ValueError('PROJECTION_MISSING_WDL_SUPPORT')
    if np.any((target_cat > PROBABILITY_FLOOR) & (masses.sum(axis=0) <= 0.0)):
        raise ValueError('PROJECTION_MISSING_TOTAL_SUPPORT')

    # Exact 3x5 Iterative Proportional Fitting (unique KL I-projection onto row/col marginals).
    p = masses.copy()
    converged = False
    iterations = 0
    for iterations in range(1, IPF_MAX_ITERATIONS + 1):
        row_sums = p.sum(axis=1)
        if np.any((target_wdl > 0.0) & (row_sums <= 0.0)):
            raise ValueError('PROJECTION_ZERO_ROW_SUPPORT')
        p = p * np.divide(target_wdl, row_sums, out=np.zeros_like(target_wdl), where=row_sums > 0.0)[:, None]
        col_sums = p.sum(axis=0)
        if np.any((target_cat > 0.0) & (col_sums <= 0.0)):
            raise ValueError('PROJECTION_ZERO_COL_SUPPORT')
        p = p * np.divide(target_cat, col_sums, out=np.zeros_like(target_cat), where=col_sums > 0.0)[None, :]
        if not np.isfinite(p).all():
            raise ValueError('PROJECTION_NON_FINITE')
        r_err = float(np.max(np.abs(p.sum(axis=1) - target_wdl)))
        c_err = float(np.max(np.abs(p.sum(axis=0) - target_cat)))
        if r_err <= IPF_TOLERANCE and c_err <= IPF_TOLERANCE:
            converged = True
            break

    if not converged:
        raise ValueError('PROJECTION_NOT_CONVERGED')

    scale = np.divide(p, masses, out=np.zeros_like(masses), where=masses > 0.0)
    projected = m2 * scale[sides, category]
    if not np.isfinite(projected).all() or (projected < 0.0).any():
        raise ValueError('PROJECTION_NON_FINITE')
    total_mass = float(projected.sum())
    if not math.isfinite(total_mass) or total_mass <= 0.0:
        raise ValueError('PROJECTION_NON_FINITE')
    projected = projected / total_mass

    proj_picks = score_picks(projected, line=line, total_objective=total_objective)
    max_wdl_error = max(
        abs(float(proj_picks['wdl_probabilities'][k]) - float(wdl_probs[k]))
        for k in SIDES
    )
    proj_over = proj_picks['total']['settlements']['over']
    proj_under = proj_picks['total']['settlements']['under']
    max_settlement_error = max(
        max(abs(float(proj_over[k]) - float(over_s[k])) for k in _SETTLEMENT_KEYS),
        max(abs(float(proj_under[k]) - float(under_s[k])) for k in _SETTLEMENT_KEYS),
    )
    proj_win_stake = float(proj_over['win']) + 0.5 * float(proj_over['half_win'])
    proj_lose_stake = float(proj_over['loss']) + 0.5 * float(proj_over['half_loss'])
    if proj_win_stake + proj_lose_stake <= PROBABILITY_FLOOR:
        raise ValueError('PROJECTION_CONSTRAINT_DRIFT')
    proj_over_share = proj_win_stake / (proj_win_stake + proj_lose_stake)
    over_share_error = abs(proj_over_share - baseline_over_share)

    if (max_wdl_error > PROJECTION_TOLERANCE
            or max_settlement_error > PROJECTION_TOLERANCE
            or over_share_error > PROJECTION_TOLERANCE
            or proj_picks['wdl'] != baseline.get('wdl')
            or proj_picks['total']['direction'] != baseline.get('total_direction')):
        raise ValueError('PROJECTION_CONSTRAINT_DRIFT')

    meta = {
        'iterations': iterations,
        'max_wdl_error': max_wdl_error,
        'max_settlement_error': max_settlement_error,
        'max_over_share_error': over_share_error,
    }
    return projected, proj_picks, meta


def _select_top3_preserving_primary(projected, primary):
    """Select [primary, alt1, alt2] from full 21x21 projected matrix with deterministic tie-breaking."""
    h0, a0 = parse_score(primary)
    if not (0 <= h0 < projected.shape[0] and 0 <= a0 < projected.shape[1]):
        raise ValueError('INVALID_BASELINE_PRIMARY')
    if float(projected[h0, a0]) <= 0.0:
        raise ValueError('DEGENERATE_PRIMARY_SUPPORT')
    candidates = [
        (-float(projected[h, a]), h, a)
        for h in range(projected.shape[0])
        for a in range(projected.shape[1])
        if (h, a) != (h0, a0) and float(projected[h, a]) > 0.0
    ]
    if len(candidates) < 2:
        raise ValueError('INSUFFICIENT_ALTERNATE_SUPPORT')
    candidates.sort()
    alts = [f'{h}-{a}' for _neg_p, h, a in candidates[:2]]
    top3 = [primary, *alts]
    if not valid_top3(top3, primary=primary, matrix_shape=projected.shape):
        raise ValueError('INVALID_EXPANDED_TOP3')
    return top3


def expand_top3_matrix(
    matrix,
    baseline,
    score_features,
    *,
    team_totals=None,
    total_objective=DEFAULT_TOTAL_OBJECTIVE,
):
    """Deterministically build the expanded 21x21 projected Top3 alternates for A_baseline."""
    if not isinstance(matrix, np.ndarray) or matrix.ndim != 2 or matrix.shape != SHAPE:
        raise ValueError('INVALID_C1_MATRIX')
    if not np.isfinite(matrix).all() or (matrix < 0.0).any() or not math.isclose(float(matrix.sum()), 1.0, rel_tol=0.0, abs_tol=1e-8):
        raise ValueError('INVALID_C1_MATRIX')
    if not isinstance(baseline, dict):
        raise ValueError('INVALID_BASELINE')
    primary = baseline.get('primary')
    base_top3 = baseline.get('top3')
    if (not isinstance(primary, str) or not isinstance(base_top3, list) or len(base_top3) != 3
            or not valid_top3(base_top3, primary=primary, matrix_shape=matrix.shape)):
        raise ValueError('INVALID_BASELINE_TOP3')

    sf = score_features if isinstance(score_features, dict) else {}
    coords = np.indices(matrix.shape)
    home_idx, away_idx = coords
    goals = home_idx + away_idx

    skipped_signals = {}
    signal_details = {}
    signals_used = []

    g_tilts, alt_skip, alt_detail = _stage1_alternate_totals_tilts(matrix, coords, sf.get('alternate_totals'))
    if g_tilts is not None:
        signals_used.append('alternate_totals')
        if alt_detail is not None:
            signal_details['alternate_totals'] = alt_detail
    else:
        skipped_signals['alternate_totals'] = alt_skip or 'NOT_REQUESTED'
        if alt_detail is not None:
            signal_details['alternate_totals'] = alt_detail

    btts_tilts, btts_skip, btts_detail = _stage2_btts_tilts(matrix, coords, sf.get('btts'))
    if btts_tilts is not None:
        signals_used.append('btts')
        if btts_detail is not None:
            signal_details['btts'] = btts_detail
    else:
        skipped_signals['btts'] = btts_skip or 'NOT_REQUESTED'
        if btts_detail is not None:
            signal_details['btts'] = btts_detail

    tt_tilts, tt_detail = _stage2_team_totals_tilts(matrix, coords, team_totals)
    if tt_tilts is not None:
        signals_used.append('team_totals')
        if tt_detail is not None:
            signal_details['team_totals'] = tt_detail

    signals_used.sort()
    if not signals_used:
        evidence = _expansion_evidence_summary(sf, skipped_signals=skipped_signals, signal_details=signal_details)
        return {
            'eligible': False,
            'reason': _select_fallback_reason(skipped_signals),
            'signals_used': [],
            'skipped_signals': skipped_signals,
            'evidence': evidence,
        }

    # Stage 1: Adjust P(total goals = g) uniformly along each diagonal h + a = g.
    if g_tilts is not None:
        m1 = matrix * np.exp(SIGNAL_WEIGHT * g_tilts[goals])
        m1_sum = float(m1.sum())
        if not math.isfinite(m1_sum) or m1_sum <= 0.0:
            raise ValueError('STAGE1_DEGENERATE_MATRIX')
        m1 = m1 / m1_sum
    else:
        m1 = matrix.copy()

    # Stage 2: Adjust conditional split P(home | total goals = g) while preserving Stage 1 P(G = g).
    stage2_log = np.zeros_like(matrix, dtype=float)
    has_stage2 = False
    if btts_tilts is not None:
        stage2_log += SIGNAL_WEIGHT * btts_tilts
        has_stage2 = True
    if tt_tilts is not None:
        stage2_log += SIGNAL_WEIGHT * tt_tilts
        has_stage2 = True

    if has_stage2:
        m2_raw = m1 * np.exp(stage2_log)
        m2 = np.zeros_like(m1)
        max_goals = matrix.shape[0] + matrix.shape[1] - 2
        for g_val in range(max_goals + 1):
            mask = goals == g_val
            diag_before = float(np.sum(m1[mask]))
            if diag_before <= 0.0:
                continue
            diag_after = float(np.sum(m2_raw[mask]))
            if not math.isfinite(diag_after) or diag_after <= 0.0:
                raise ValueError('STAGE2_DEGENERATE_DIAGONAL')
            m2[mask] = m2_raw[mask] * (diag_before / diag_after)
        m2_sum = float(m2.sum())
        if not math.isfinite(m2_sum) or m2_sum <= 0.0:
            raise ValueError('STAGE2_DEGENERATE_MATRIX')
        m2 = m2 / m2_sum
    else:
        m2 = m1

    # Stage 3: Exact I-Projection back to match market constraints.
    projected, proj_picks, proj_meta = _project_to_market_constraints(
        m2, coords, baseline, total_objective=total_objective,
    )
    new_top3 = _select_top3_preserving_primary(projected, primary)
    matrix_sha256 = digest(projected.tolist())

    base_alts = list(base_top3[1:])
    new_alts = list(new_top3[1:])
    added_scores = [s for s in new_alts if s not in base_alts]
    removed_scores = [s for s in base_alts if s not in new_alts]
    changed_alternates = set(new_alts) != set(base_alts)

    total_goals_before_after = {
        'before': _total_goals_distribution(matrix),
        'after': _total_goals_distribution(projected),
    }
    evidence = _expansion_evidence_summary(
        sf,
        skipped_signals=skipped_signals,
        signal_details=signal_details,
        projection_meta=proj_meta,
    )

    return {
        'eligible': True,
        'reason': None,
        'primary': primary,
        'top3': new_top3,
        'wdl': proj_picks['wdl'],
        'wdl_probabilities': proj_picks['wdl_probabilities'],
        'total_direction': proj_picks['total']['direction'],
        'total_settlements': proj_picks['total']['settlements'],
        'matrix_sha256': matrix_sha256,
        'matrix_basis': MATRIX_BASIS,
        'changed_alternates': changed_alternates,
        'added_scores': added_scores,
        'removed_scores': removed_scores,
        'signals_used': signals_used,
        'skipped_signals': skipped_signals,
        'total_goals_before_after': total_goals_before_after,
        'projection_meta': proj_meta,
        'evidence': evidence,
    }


def build_top3_expansion_arm(
    baseline,
    matrix,
    score_features,
    *,
    team_totals=None,
    total_objective=DEFAULT_TOTAL_OBJECTIVE,
    fallback_fn,
):
    """Build the G_top3_matrix_expansion arm dict from A_baseline, C1 matrix, and PR-D score features."""
    try:
        res = expand_top3_matrix(
            matrix,
            baseline,
            score_features,
            team_totals=team_totals,
            total_objective=total_objective,
        )
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        reason = str(exc)
        fallback_reason = (
            reason if reason.startswith('PROJECTION_') else 'INVALID_SCORE_MARKET_FEATURES'
        )
        return fallback_fn(baseline, fallback_reason, None)
    if not res['eligible']:
        return fallback_fn(baseline, res['reason'], res['evidence'])

    arm = deepcopy(baseline)
    arm['primary'] = res['primary']
    arm['top3'] = list(res['top3'])
    arm['wdl'] = res['wdl']
    arm['wdl_probabilities'] = res['wdl_probabilities']
    arm['total_direction'] = res['total_direction']
    arm['total_settlements'] = res['total_settlements']
    arm['matrix_sha256'] = res['matrix_sha256']
    arm['direction_matrix_sha256'] = res['matrix_sha256']
    arm['matrix_basis'] = res['matrix_basis']
    arm['changed_alternates'] = res['changed_alternates']
    arm['added_scores'] = res['added_scores']
    arm['removed_scores'] = res['removed_scores']
    arm['signal_weight'] = SIGNAL_WEIGHT
    arm['signal_tilt_cap'] = SIGNAL_TILT_CAP
    arm['signals_used'] = res['signals_used']
    arm['skipped_signals'] = res['skipped_signals']
    arm['total_goals_before_after'] = res['total_goals_before_after']
    arm['evidence'] = res['evidence']
    return arm
