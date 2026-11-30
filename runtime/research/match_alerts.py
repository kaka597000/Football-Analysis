"""Read-only high-scoring/blowout and upset risk alerts for WCPP-SHARP-KERNEL-1.

Strictly observational diagnostics derived from an unchanged score matrix,
verified pre-match market snapshots, and same-line market movement. Never
modifies primary, top3, wdl, full_win_total, or matrix values.
"""
import math
import sys
from pathlib import Path

import numpy as np

RUNTIME_DIR = Path(__file__).resolve().parents[1]
if str(RUNTIME_DIR) not in sys.path:
    sys.path.insert(0, str(RUNTIME_DIR))

try:
    from runtime.quote_contract import aware
    from runtime.sharp_consensus_kernel import (
        SHARP_BOOK_WEIGHTS,
        SIDES,
        power_devig,
        probabilities,
    )
except ModuleNotFoundError:
    from quote_contract import aware
    from sharp_consensus_kernel import (
        SHARP_BOOK_WEIGHTS,
        SIDES,
        power_devig,
        probabilities,
    )

VERSION = 'WCPP-MATCH-ALERTS-1'
NORMALIZATION_TOLERANCE = 1e-6


def _validate_matrix(raw_matrix):
    try:
        arr = np.asarray(raw_matrix, dtype=float)
    except (TypeError, ValueError):
        return None
    if arr.ndim != 2 or not arr.size or not np.isfinite(arr).all() or (arr < 0.0).any():
        return None
    mass = float(arr.sum())
    if not math.isfinite(mass) or abs(mass - 1.0) > NORMALIZATION_TOLERANCE:
        return None
    return arr


def _top_scores(matrix, mask, limit=2):
    masked = np.where(mask, matrix, -1.0)
    flat = masked.ravel()
    order = np.argsort(-flat, kind='stable')
    scores = []
    for idx in order:
        if flat[idx] <= 0.0:
            break
        h, a = np.unravel_index(idx, matrix.shape)
        scores.append(f'{int(h)}-{int(a)}')
        if len(scores) >= limit:
            break
    return scores


def _valid_odds(odds, expected_keys):
    return (
        isinstance(odds, dict)
        and set(odds) == expected_keys
        and all(type(v) in (int, float) and math.isfinite(v) and v > 1.0 for v in odds.values())
    )


def _extract_wdl_probs(prediction, matrix):
    provided = prediction.get('wdl_probabilities')
    if (isinstance(provided, dict)
            and set(provided) == set(SIDES)
            and all(type(provided[k]) in (int, float) and math.isfinite(provided[k]) and provided[k] >= 0.0 for k in SIDES)):
        total = sum(float(provided[k]) for k in SIDES)
        if abs(total - 1.0) <= 1e-4:
            return {k: float(provided[k]) for k in SIDES}
    arr = probabilities(matrix)
    return {side: float(val) for side, val in zip(SIDES, arr)}


def _over_odds_shortening_shift(market_movement, target_line):
    if not isinstance(market_movement, dict):
        return None
    comparisons = market_movement.get('comparisons')
    if not isinstance(comparisons, list):
        return None
    shifts = []
    for row in comparisons:
        if not isinstance(row, dict) or row.get('market') != 'totals':
            continue
        row_line = row.get('line')
        if target_line is not None:
            if type(row_line) not in (int, float) or not math.isfinite(row_line):
                continue
            if abs(float(row_line) - float(target_line)) > 1e-9:
                continue
        first_odds = row.get('first_decimal_odds')
        last_odds = row.get('last_decimal_odds')
        if not (_valid_odds(first_odds, {'over', 'under'}) and _valid_odds(last_odds, {'over', 'under'})):
            continue
        try:
            first_over = float(power_devig(first_odds, ('over', 'under'))[0])
            last_over = float(power_devig(last_odds, ('over', 'under'))[0])
        except ValueError:
            continue
        shifts.append(last_over - first_over)
    return max(shifts) if shifts else None


def _sharp_soft_divergence(fixture, favorite_side):
    snapshots = (fixture or {}).get('market_snapshots')
    if not isinstance(snapshots, list):
        return None, None, None
    fav_idx = 0 if favorite_side == 'home' else 2
    match_id = (fixture or {}).get('match_id')
    by_book = {}
    for row in snapshots:
        if not isinstance(row, dict) or row.get('market') != '1x2':
            continue
        if match_id is not None and row.get('match_id') is not None and row.get('match_id') != match_id:
            continue
        if row.get('period') not in (None, 'regulation_90'):
            continue
        book = row.get('bookmaker')
        if not isinstance(book, str) or not book.strip():
            continue
        odds = row.get('decimal_odds')
        if not _valid_odds(odds, set(SIDES)):
            continue
        stamp = None
        if row.get('quoted_at') is not None:
            try:
                stamp = aware(row['quoted_at'])
            except ValueError:
                continue
        by_book.setdefault(book.strip().casefold(), []).append((stamp, odds))

    sharp_probs = []
    soft_probs = []
    for bk, entries in sorted(by_book.items()):
        timed = [e for e in entries if e[0] is not None]
        selected_group = entries
        if timed:
            latest_ts = max(e[0] for e in timed)
            selected_group = [e for e in timed if e[0] == latest_ts]
        unique_odds = {tuple(sorted(e[1].items())) for e in selected_group}
        if len(unique_odds) != 1:
            continue
        chosen_odds = selected_group[0][1]
        try:
            fav_prob = float(power_devig(chosen_odds, SIDES)[fav_idx])
        except ValueError:
            continue
        if bk in SHARP_BOOK_WEIGHTS:
            sharp_probs.append(fav_prob)
        else:
            soft_probs.append(fav_prob)

    sharp_mean = float(np.mean(sharp_probs)) if sharp_probs else None
    soft_mean = float(np.mean(soft_probs)) if soft_probs else None
    divergence = (sharp_mean - soft_mean) if (sharp_mean is not None and soft_mean is not None) else None
    return sharp_mean, soft_mean, divergence


def _favorite_drift_change(market_movement, favorite_side):
    if not isinstance(market_movement, dict):
        return None
    comparisons = market_movement.get('comparisons')
    if not isinstance(comparisons, list):
        return None
    fav_idx = 0 if favorite_side == 'home' else 2
    changes = []
    for row in comparisons:
        if not isinstance(row, dict) or row.get('market') != '1x2':
            continue
        first_odds = row.get('first_decimal_odds')
        last_odds = row.get('last_decimal_odds')
        if not (_valid_odds(first_odds, set(SIDES)) and _valid_odds(last_odds, set(SIDES))):
            continue
        try:
            first_fav = float(power_devig(first_odds, SIDES)[fav_idx])
            last_fav = float(power_devig(last_odds, SIDES)[fav_idx])
        except ValueError:
            continue
        changes.append(last_fav - first_fav)
    return min(changes) if changes else None


def _build_high_scoring_alert(prediction, matrix, wdl_probs, market_movement):
    home_idx, away_idx = np.indices(matrix.shape)
    totals = home_idx + away_idx
    margins = np.abs(home_idx - away_idx)

    p_total_ge_4 = float(matrix[totals >= 4].sum())
    p_total_ge_5 = float(matrix[totals >= 5].sum())
    p_margin_ge_3 = float(matrix[margins >= 3].sum())
    total_mean = float(np.sum(totals * matrix))
    top_high_scores = _top_scores(matrix, totals >= 4, limit=2)
    top_blowout_scores = _top_scores(matrix, margins >= 3, limit=2)

    fw_total = prediction.get('full_win_total') if isinstance(prediction.get('full_win_total'), dict) else {}
    line = fw_total.get('line')
    if type(line) not in (int, float) or not math.isfinite(line):
        line = None
    strict_dir = fw_total.get('strict_full_win_direction')

    favorite_win_prob = max(wdl_probs['home'], wdl_probs['away'])
    over_prob_shift = _over_odds_shortening_shift(market_movement, line)

    triggered = []
    triggered_dimensions = []
    strong_total = p_total_ge_4 >= 0.48 or p_total_ge_5 >= 0.25
    if p_total_ge_4 >= 0.40 or strong_total:
        triggered.append('HIGH_TOTAL_MASS')
    if line is not None and line >= 3.0 and strict_dir == 'over':
        triggered.append('HIGH_LINE_OVER_FAVORED')
    if 'HIGH_TOTAL_MASS' in triggered or 'HIGH_LINE_OVER_FAVORED' in triggered:
        triggered_dimensions.append('total_goal_dimension')
    if favorite_win_prob >= 0.72 and p_margin_ge_3 >= 0.25:
        triggered.append('BLOWOUT_RISK')
        triggered_dimensions.append('blowout_dimension')
    if over_prob_shift is not None and over_prob_shift >= 0.03:
        triggered.append('OVER_ODDS_SHORTENING')
        triggered_dimensions.append('odds_movement_dimension')

    if not triggered_dimensions:
        level = 'none'
    elif strong_total or len(triggered_dimensions) >= 2:
        level = 'high'
    else:
        level = 'watch'

    return {
        'status': 'AVAILABLE',
        'level': level,
        'p_total_ge_4': p_total_ge_4,
        'p_total_ge_5': p_total_ge_5,
        'p_margin_ge_3': p_margin_ge_3,
        'total_mean': total_mean,
        'top_high_scores': top_high_scores,
        'top_blowout_scores': top_blowout_scores,
        'triggered_signals': triggered,
        'triggered_dimensions': triggered_dimensions,
        'signals_detail': {
            'strong_total_mass': strong_total,
            'total_line': line,
            'strict_full_win_direction': strict_dir,
            'favorite_win_probability': favorite_win_prob,
            'over_implied_prob_shift': over_prob_shift,
        },
    }


def _build_upset_alert(matrix, wdl_probs, total_mean, fixture, market_movement):
    h_p, d_p, a_p = wdl_probs['home'], wdl_probs['draw'], wdl_probs['away']
    max_side_p = max(h_p, a_p)
    if d_p >= max_side_p or max_side_p < 0.50 or abs(h_p - a_p) <= 1e-12:
        return {
            'status': 'NO_CLEAR_FAVORITE',
            'level': 'none',
            'favorite_side': None,
            'favorite_win_probability': None,
            'upset_probability': None,
            'top_upset_scores': [],
            'triggered_signals': [],
            'signals_detail': {
                'sharp_favorite_prob': None,
                'soft_favorite_prob': None,
                'sharp_soft_divergence': None,
                'favorite_drift_change': None,
                'total_mean': total_mean,
            },
        }

    favorite_side = 'home' if h_p > a_p else 'away'
    favorite_win_prob = h_p if favorite_side == 'home' else a_p
    upset_probability = float(1.0 - favorite_win_prob)

    home_idx, away_idx = np.indices(matrix.shape)
    upset_mask = (home_idx <= away_idx) if favorite_side == 'home' else (away_idx <= home_idx)
    top_upset_scores = _top_scores(matrix, upset_mask, limit=2)

    sharp_prob, soft_prob, sharp_soft_diff = _sharp_soft_divergence(fixture, favorite_side)
    fav_drift = _favorite_drift_change(market_movement, favorite_side)

    triggered = []
    if sharp_soft_diff is not None and sharp_soft_diff <= -0.03:
        triggered.append('SHARP_SOFT_DIVERGENCE')
    if fav_drift is not None and fav_drift <= -0.03:
        triggered.append('FAVORITE_DRIFT_MOVEMENT')
    if 0.55 <= favorite_win_prob <= 0.68 and total_mean <= 2.35 and upset_probability >= 0.38:
        triggered.append('LOW_TOTAL_FRAGILE_FAVORITE')

    strong_shift = (
        (sharp_soft_diff is not None and sharp_soft_diff <= -0.05)
        or (fav_drift is not None and fav_drift <= -0.05)
    )
    if not triggered:
        level = 'none'
    elif len(triggered) >= 2 or strong_shift:
        level = 'high'
    else:
        level = 'watch'

    return {
        'status': 'AVAILABLE',
        'level': level,
        'favorite_side': favorite_side,
        'favorite_win_probability': favorite_win_prob,
        'upset_probability': upset_probability,
        'top_upset_scores': top_upset_scores,
        'triggered_signals': triggered,
        'signals_detail': {
            'sharp_favorite_prob': sharp_prob,
            'soft_favorite_prob': soft_prob,
            'sharp_soft_divergence': sharp_soft_diff,
            'favorite_drift_change': fav_drift,
            'total_mean': total_mean,
        },
    }


def analyze(prediction, fixture=None, market_movement=None):
    """Build read-only high-scoring and upset alerts without altering predictions."""
    if not isinstance(prediction, dict):
        reason = 'INVALID_PREDICTION'
        return {
            'version': VERSION,
            'status': 'UNAVAILABLE',
            'reason': reason,
            'prediction_modified': False,
            'high_scoring_alert': {'status': 'UNAVAILABLE', 'level': 'none', 'reason': reason, 'triggered_signals': []},
            'upset_alert': {'status': 'UNAVAILABLE', 'level': 'none', 'reason': reason, 'triggered_signals': []},
        }

    status = str(prediction.get('status', ''))
    if status.upper().startswith('ABSTAIN'):
        reason = 'MODEL_ABSTAIN'
    elif prediction.get('matrix') is None:
        reason = 'MISSING_SCORE_MATRIX'
    else:
        reason = None

    matrix = None if reason else _validate_matrix(prediction.get('matrix'))
    if reason is None and matrix is None:
        reason = 'INVALID_SCORE_MATRIX'

    if reason is not None:
        return {
            'version': VERSION,
            'status': 'UNAVAILABLE',
            'reason': reason,
            'prediction_modified': False,
            'high_scoring_alert': {'status': 'UNAVAILABLE', 'level': 'none', 'reason': reason, 'triggered_signals': []},
            'upset_alert': {'status': 'UNAVAILABLE', 'level': 'none', 'reason': reason, 'triggered_signals': []},
        }

    source_fixture = fixture if isinstance(fixture, dict) else (
        prediction.get('input') if isinstance(prediction.get('input'), dict) else {}
    )
    wdl_probs = _extract_wdl_probs(prediction, matrix)
    high_scoring = _build_high_scoring_alert(prediction, matrix, wdl_probs, market_movement)
    upset = _build_upset_alert(matrix, wdl_probs, high_scoring['total_mean'], source_fixture, market_movement)

    return {
        'version': VERSION,
        'status': 'AVAILABLE',
        'prediction_modified': False,
        'high_scoring_alert': high_scoring,
        'upset_alert': upset,
    }
