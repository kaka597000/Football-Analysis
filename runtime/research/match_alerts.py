"""Read-only high-scoring/blowout and upset risk alerts for WCPP-SHARP-KERNEL-1.

Strictly observational diagnostics derived from an unchanged score matrix,
verified pre-match market snapshots, and same-line market movement. Never
modifies primary, top3, wdl, full_win_total, or matrix values.
"""
from dataclasses import dataclass
from datetime import timedelta
import math
import sys
from pathlib import Path

import numpy as np

RUNTIME_DIR = Path(__file__).resolve().parents[1]
if str(RUNTIME_DIR) not in sys.path:
    sys.path.insert(0, str(RUNTIME_DIR))

try:
    from runtime.competition_scope import BIG5_CODES, competition_code, permitted
    from runtime.quote_contract import aware
    from runtime.research.alert_aware_top3 import build_shadow_top3_arms
    from runtime.research.market_movement import analyze as analyze_market
    from runtime.research.score_selectivity import (
        evaluate_score_selectivity,
        unavailable_score_selectivity,
    )
    from runtime.research.verified_favorite_drift import evaluate as evaluate_favorite_drift
    from runtime.sharp_consensus_kernel import (
        MAXIMUM_QUOTE_AGE,
        SHARP_BOOK_WEIGHTS,
        SIDES,
        power_devig,
        probabilities,
        resolve_total_direction,
        resolve_valid_1x2_book_quotes,
    )
except ModuleNotFoundError:
    from competition_scope import BIG5_CODES, competition_code, permitted
    from quote_contract import aware
    from research.alert_aware_top3 import build_shadow_top3_arms
    from research.market_movement import analyze as analyze_market
    from research.score_selectivity import (
        evaluate_score_selectivity,
        unavailable_score_selectivity,
    )
    from research.verified_favorite_drift import evaluate as evaluate_favorite_drift
    from sharp_consensus_kernel import (
        MAXIMUM_QUOTE_AGE,
        SHARP_BOOK_WEIGHTS,
        SIDES,
        power_devig,
        probabilities,
        resolve_total_direction,
        resolve_valid_1x2_book_quotes,
    )

VERSION = 'WCPP-MATCH-ALERTS-2'
NORMALIZATION_TOLERANCE = 1e-6
MAX_MOVEMENT_LOOKBACK = timedelta(hours=24)
WDL_STRONG_CORE_THRESHOLD = 0.65
WDL_CORE_THRESHOLD = 0.55


@dataclass(frozen=True)
class UpsetThresholds:
    profile: str
    divergence_watch: float
    divergence_high: float
    drift_watch: float
    drift_high: float
    favorite_min: float
    favorite_max: float
    total_mean_max: float
    upset_probability_min: float


BIG5_REGULAR_THRESHOLDS = UpsetThresholds(
    profile='big5_regular_v2', divergence_watch=-0.012, divergence_high=-0.025,
    drift_watch=-0.02, drift_high=-0.04, favorite_min=0.52, favorite_max=0.66,
    total_mean_max=2.65, upset_probability_min=0.34,
)
UCL_TIER1_THRESHOLDS = UpsetThresholds(
    profile='ucl_tier1_v2', divergence_watch=-0.012, divergence_high=-0.025,
    drift_watch=-0.02, drift_high=-0.04, favorite_min=0.52, favorite_max=0.66,
    total_mean_max=2.65, upset_probability_min=0.34,
)
UCL_V2_UPSET_EFFECTIVE_AT = '2026-12-09T15:54:00+08:00'
LEGACY_THRESHOLDS = UpsetThresholds(
    profile='legacy_v1', divergence_watch=-0.03, divergence_high=-0.05,
    drift_watch=-0.03, drift_high=-0.05, favorite_min=0.55, favorite_max=0.68,
    total_mean_max=2.35, upset_probability_min=0.38,
)


def upset_thresholds(fixture, prediction=None):
    """Use calibrated v2 profiles for Big Five regular-season and forward UCL Tier-1 fixtures."""
    if not permitted(fixture):
        return LEGACY_THRESHOLDS
    code = competition_code(fixture)
    if code in BIG5_CODES:
        stages = [fixture[key] for key in ('stage', 'phase') if fixture.get(key) is not None]
        regular = {'regular', 'regular_season', 'regular-season', 'regular season'}
        if stages and all(isinstance(stage, str) and stage.strip().casefold() in regular for stage in stages):
            return BIG5_REGULAR_THRESHOLDS
        return LEGACY_THRESHOLDS
    if code == 'uefa.champions':
        if not isinstance(prediction, dict) or prediction.get('market_quality_tier') != 'tier1_sharp_consensus':
            return LEGACY_THRESHOLDS
        cutoff_raw = fixture.get('cutoff_at') if isinstance(fixture, dict) else None
        if not isinstance(cutoff_raw, str) or not cutoff_raw.strip():
            return LEGACY_THRESHOLDS
        try:
            if aware(cutoff_raw) >= aware(UCL_V2_UPSET_EFFECTIVE_AT):
                return UCL_TIER1_THRESHOLDS
        except (TypeError, ValueError):
            return LEGACY_THRESHOLDS
    return LEGACY_THRESHOLDS


def classify_upset_signals(thresholds, *, favorite_probability, total_mean, divergence, drift):
    """Grade the three pre-match signals for a match with a clear favorite."""
    triggered = []
    if divergence is not None and divergence <= thresholds.divergence_watch:
        triggered.append('SHARP_SOFT_DIVERGENCE')
    if drift is not None and drift <= thresholds.drift_watch:
        triggered.append('FAVORITE_DRIFT_MOVEMENT')
    # Account for the rounding of 1 - 0.66 at the inclusive 0.34 boundary.
    if (thresholds.favorite_min <= favorite_probability <= thresholds.favorite_max
            and total_mean is not None and total_mean <= thresholds.total_mean_max
            and 1.0 - favorite_probability >= math.nextafter(thresholds.upset_probability_min, -math.inf)):
        triggered.append('LOW_TOTAL_FRAGILE_FAVORITE')
    strong = ((divergence is not None and divergence <= thresholds.divergence_high)
              or (drift is not None and drift <= thresholds.drift_high))
    if strong or len(triggered) >= 2:
        return 'high', triggered
    return ('watch' if triggered else 'none'), triggered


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


def _movement_within_window(row, fixture):
    """Ensure same-bookmaker movement endpoints respect pre-match cutoff and lookback bounds."""
    if not isinstance(fixture, dict) or not fixture.get('cutoff_at') or not fixture.get('kickoff_at'):
        return True
    try:
        cutoff = aware(fixture['cutoff_at'])
        kickoff = aware(fixture['kickoff_at'])
        first_ts = aware(row['first_quoted_at'])
        last_ts = aware(row['last_quoted_at'])
    except (KeyError, TypeError, ValueError):
        return False
    if not (first_ts < last_ts <= cutoff < kickoff):
        return False
    if cutoff - last_ts > MAXIMUM_QUOTE_AGE:
        return False
    if cutoff - first_ts > MAX_MOVEMENT_LOOKBACK:
        return False
    return True


def _over_odds_shortening_shift(market_movement, target_line, fixture=None):
    if not isinstance(market_movement, dict):
        return None
    comparisons = market_movement.get('comparisons')
    if not isinstance(comparisons, list):
        return None
    shifts = []
    for row in comparisons:
        if not isinstance(row, dict) or row.get('market') != 'totals':
            continue
        if not _movement_within_window(row, fixture):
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


def _effective_1x2_quotes(prediction, fixture):
    """Reuse core-engine validated 1X2 quotes; never scan unvalidated raw market_snapshots."""
    prevalidated = prediction.get('effective_h2h_quotes') if isinstance(prediction, dict) else None
    if isinstance(prevalidated, dict):
        cleaned = {}
        for bk, entry in sorted(prevalidated.items()):
            if not isinstance(bk, str) or not bk.strip() or not isinstance(entry, dict):
                continue
            odds = entry.get('decimal_odds')
            if _valid_odds(odds, set(SIDES)):
                cleaned[bk.strip().casefold()] = entry
        return cleaned
    return resolve_valid_1x2_book_quotes(fixture, max_age=MAXIMUM_QUOTE_AGE)


def _sharp_soft_divergence(prediction, fixture, favorite_side):
    valid_quotes = _effective_1x2_quotes(prediction, fixture)
    if not valid_quotes:
        return None, None, None, [], []
    fav_idx = 0 if favorite_side == 'home' else 2
    sharp_probs = []
    soft_probs = []
    sharp_books = []
    soft_books = []
    for bk, entry in sorted(valid_quotes.items()):
        chosen_odds = entry.get('decimal_odds')
        if not _valid_odds(chosen_odds, set(SIDES)):
            continue
        try:
            fav_prob = float(power_devig(chosen_odds, SIDES)[fav_idx])
        except ValueError:
            continue
        if bk in SHARP_BOOK_WEIGHTS:
            sharp_probs.append(fav_prob)
            sharp_books.append(bk)
        else:
            soft_probs.append(fav_prob)
            soft_books.append(bk)

    sharp_mean = float(np.mean(sharp_probs)) if sharp_probs else None
    soft_mean = float(np.mean(soft_probs)) if soft_probs else None
    divergence = (sharp_mean - soft_mean) if (sharp_mean is not None and soft_mean is not None) else None
    return sharp_mean, soft_mean, divergence, sharp_books, soft_books


def _build_high_scoring_alert(prediction, matrix, wdl_probs, fixture, market_movement):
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
    selected_dir = resolve_total_direction(fw_total)

    favorite_win_prob = max(wdl_probs['home'], wdl_probs['away'])
    over_prob_shift = _over_odds_shortening_shift(market_movement, line, fixture=fixture)

    triggered = []
    triggered_dimensions = []
    strong_total = p_total_ge_4 >= 0.48 or p_total_ge_5 >= 0.25
    if p_total_ge_4 >= 0.40 or strong_total:
        triggered.append('HIGH_TOTAL_MASS')
    if line is not None and line >= 3.0 and selected_dir == 'over':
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
            'selected_direction': selected_dir,
            'strict_full_win_direction': strict_dir,
            'favorite_win_probability': favorite_win_prob,
            'over_implied_prob_shift': over_prob_shift,
        },
    }


def _build_upset_alert(prediction, matrix, wdl_probs, total_mean, fixture):
    thresholds = upset_thresholds(fixture, prediction)
    h_p, d_p, a_p = wdl_probs['home'], wdl_probs['draw'], wdl_probs['away']
    max_side_p = max(h_p, a_p)
    if d_p >= max_side_p or max_side_p < 0.50 or abs(h_p - a_p) <= 1e-12:
        return {
            'status': 'NO_CLEAR_FAVORITE',
            'threshold_profile': thresholds.profile,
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
                'divergence_basis': 'cross_book_effective_1x2_quotes',
                'effective_sharp_books': [],
                'effective_soft_books': [],
                'favorite_drift_change': None,
                'favorite_drift_evidence': None,
                'movement_basis': 'same_book_same_market_time_series',
                'total_mean': total_mean,
            },
        }

    favorite_side = 'home' if h_p > a_p else 'away'
    favorite_win_prob = h_p if favorite_side == 'home' else a_p
    upset_probability = float(1.0 - favorite_win_prob)

    home_idx, away_idx = np.indices(matrix.shape)
    upset_mask = (home_idx <= away_idx) if favorite_side == 'home' else (away_idx <= home_idx)
    # Three candidates leave a distinct counter-score even if both retained seats hedge.
    top_upset_scores = _top_scores(matrix, upset_mask, limit=3)

    sharp_prob, soft_prob, sharp_soft_diff, sharp_books, soft_books = _sharp_soft_divergence(
        prediction, fixture, favorite_side,
    )
    fav_drift, drift_evidence = evaluate_favorite_drift(prediction, fixture, favorite_side)

    level, triggered = classify_upset_signals(
        thresholds, favorite_probability=favorite_win_prob, total_mean=total_mean,
        divergence=sharp_soft_diff, drift=fav_drift,
    )

    return {
        'status': 'AVAILABLE',
        'level': level,
        'threshold_profile': thresholds.profile,
        'favorite_side': favorite_side,
        'favorite_win_probability': favorite_win_prob,
        'upset_probability': upset_probability,
        'top_upset_scores': top_upset_scores,
        'triggered_signals': triggered,
        'signals_detail': {
            'sharp_favorite_prob': sharp_prob,
            'soft_favorite_prob': soft_prob,
            'sharp_soft_divergence': sharp_soft_diff,
            'divergence_basis': 'cross_book_effective_1x2_quotes',
            'effective_sharp_books': sharp_books,
            'effective_soft_books': soft_books,
            'favorite_drift_change': fav_drift,
            'favorite_drift_evidence': drift_evidence,
            'movement_basis': 'same_book_same_market_time_series',
            'total_mean': total_mean,
        },
    }


def _build_selection_focus(prediction, wdl_probs, high_scoring, upset):
    """Derive read-only daily selection focus tags from calibrated WDL and alert tiers."""
    raw_wdl = prediction.get('wdl') if 'wdl' in prediction else max(SIDES, key=lambda s: wdl_probs[s])
    pred_wdl = raw_wdl if raw_wdl in SIDES else None
    pred_wdl_prob = float(wdl_probs[pred_wdl]) if pred_wdl is not None and pred_wdl in wdl_probs else None

    up_level = upset.get('level') if isinstance(upset, dict) else None
    hs_level = high_scoring.get('level') if isinstance(high_scoring, dict) else None

    if pred_wdl_prob is None or pred_wdl_prob < WDL_CORE_THRESHOLD:
        wdl_focus = 'skip_tossup'
    elif up_level == 'high':
        wdl_focus = 'caution_upset'
    elif pred_wdl_prob >= WDL_STRONG_CORE_THRESHOLD:
        wdl_focus = 'strong_core'
    else:
        wdl_focus = 'core'

    if hs_level in ('none', 'watch'):
        exact_score_focus = 'core_top3'
    elif hs_level == 'high':
        exact_score_focus = 'caution_high_scoring'
    else:
        exact_score_focus = 'unknown'

    recommended_dimensions = []
    if wdl_focus in ('strong_core', 'core'):
        recommended_dimensions.append('wdl')
    if exact_score_focus == 'core_top3':
        recommended_dimensions.append('top3')
    if wdl_focus == 'skip_tossup' or not recommended_dimensions:
        recommended_dimensions.append('total')

    return {
        'status': 'AVAILABLE',
        'wdl_focus': wdl_focus,
        'exact_score_focus': exact_score_focus,
        'recommended_dimensions': recommended_dimensions,
        'predicted_wdl': pred_wdl,
        'predicted_wdl_probability': pred_wdl_prob,
    }


def analyze(prediction, fixture=None, market_movement=None):
    """Build read-only high-scoring and upset alerts without altering predictions."""
    if not isinstance(prediction, dict):
        reason = 'INVALID_PREDICTION'
    elif str(prediction.get('status', '')).upper().startswith('ABSTAIN'):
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
            'selection_focus': {'status': 'UNAVAILABLE', 'reason': reason, 'recommended_dimensions': []},
            'score_selectivity': unavailable_score_selectivity(reason),
            'shadow_top3_arms': build_shadow_top3_arms(prediction, None, {}, {}),
        }

    source_fixture = fixture if isinstance(fixture, dict) else (
        prediction.get('input') if isinstance(prediction.get('input'), dict) else {}
    )
    effective_movement = market_movement
    if isinstance(source_fixture, dict) and source_fixture.get('market_snapshots'):
        has_out_of_window = (
            isinstance(market_movement, dict)
            and isinstance(market_movement.get('comparisons'), list)
            and any(
                isinstance(row, dict) and not _movement_within_window(row, source_fixture)
                for row in market_movement['comparisons']
            )
        )
        if effective_movement is None or has_out_of_window:
            effective_movement = analyze_market(source_fixture, max_lookback=MAX_MOVEMENT_LOOKBACK)
    wdl_probs = _extract_wdl_probs(prediction, matrix)
    high_scoring = _build_high_scoring_alert(prediction, matrix, wdl_probs, source_fixture, effective_movement)
    upset = _build_upset_alert(prediction, matrix, wdl_probs, high_scoring['total_mean'], source_fixture)
    selection_focus = _build_selection_focus(prediction, wdl_probs, high_scoring, upset)
    score_selectivity = evaluate_score_selectivity(
        prediction, matrix=matrix, fixture=source_fixture, high_scoring_alert=high_scoring,
    )

    return {
        'version': VERSION,
        'status': 'AVAILABLE',
        'prediction_modified': False,
        'high_scoring_alert': high_scoring,
        'upset_alert': upset,
        'selection_focus': selection_focus,
        'score_selectivity': score_selectivity,
        'shadow_top3_arms': build_shadow_top3_arms(prediction, matrix, wdl_probs, upset),
    }
