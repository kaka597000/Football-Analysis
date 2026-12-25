"""Read-only exact-score selectivity scoring and post-match score error taxonomy.

This module is strictly observational: it reads the unmodified 21x21 probability
matrix and prematch context from WCPP-SHARP-KERNEL-1 and never alters primary,
top3, wdl, full_win_total, matrix, or matrix_hash.
"""
from collections import Counter
import math
import re
import numpy as np

try:
    from runtime.research.score_distribution_audit import parse_score
except ModuleNotFoundError:
    try:
        from research.score_distribution_audit import parse_score
    except ModuleNotFoundError:
        from score_distribution_audit import parse_score


VERSION = 'WCPP-SCORE-SELECTIVITY-1'
OBSERVATION_ROLE = 'READ_ONLY_RESEARCH_OBSERVATION'

SELECTIVE_TIER_POOL = 'SELECTIVE_SCORE_POOL'
SELECTIVE_TIER_STANDARD = 'STANDARD'
SELECTIVE_TIER_HIGH_ENTROPY_SKIP = 'HIGH_ENTROPY_SKIP'
SELECTIVE_TIER_UNAVAILABLE = 'UNAVAILABLE'
VALID_SELECTIVE_TIERS = frozenset({
    SELECTIVE_TIER_POOL,
    SELECTIVE_TIER_STANDARD,
    SELECTIVE_TIER_HIGH_ENTROPY_SKIP,
    SELECTIVE_TIER_UNAVAILABLE,
})

SELECTIVE_SUBTIER_S = 'TIER_S_CORE_POOL'
SELECTIVE_SUBTIER_A = 'TIER_A_STANDARD_POOL'
PREFERRED_SCORE_LEAGUES = frozenset({'esp.1', 'ita.1'})
EXCLUDED_CORE_SCORE_LEAGUES = frozenset({'ger.1'})

# Default concentration thresholds (retained alongside full continuous values for cross-season calibration).
SELECTIVE_MAX_ENTROPY = 2.95
SELECTIVE_MIN_TOP3_CUMULATIVE_PROB = 0.30
SELECTIVE_MAX_TOTAL_GOALS_STD = 1.65
HIGH_ENTROPY_SKIP_MIN_ENTROPY = 3.25
HIGH_ENTROPY_SKIP_MIN_TOTAL_GOALS_STD = 1.85

# Score-regime thresholds.
REGIME_LOW_TOTAL_MAX_EXPECTED_GOALS = 2.45
REGIME_CLEAN_SHEET_MIN_PROB = 0.55

# Post-match score error taxonomy constants.
EXTREME_TAIL_MIN_GOALS = 6
EXTREME_TAIL_MAX_CELL_PROB = 0.01
ERROR_CATEGORIES = (
    'HIT_TOP1',
    'RANKING_ERROR',
    'TOTAL_UNDERESTIMATED',
    'TOTAL_OVERESTIMATED',
    'CLEAN_SHEET_MISS',
    'SPLIT_MISS',
    'UNAVAILABLE',
)
EVALUATED_ERROR_CATEGORIES = tuple(c for c in ERROR_CATEGORIES if c != 'UNAVAILABLE')

MAJOR_DOMESTIC_CUP_COMPETITIONS = frozenset({
    'eng.fa',
    'eng.league_cup',
    'esp.copa_del_rey',
    'ger.dfb_pokal',
    'ita.coppa_italia',
    'fra.coupe_de_france',
})
LOW_LIQUIDITY_CUP_COMPETITIONS = frozenset({
    'ned.cup',
    'por.taca.portugal',
    'jpn.league_cup',
    'jpn.emperor',
    'kor.cup',
    'sco.tennents',
    'sco.cis',
    'bel.cup',
    'tur.cup',
    'gre.cup',
})
DOMESTIC_CUP_COMPETITIONS = MAJOR_DOMESTIC_CUP_COMPETITIONS | LOW_LIQUIDITY_CUP_COMPETITIONS
_NON_DOMESTIC_CUP_ALLOWLIST = frozenset({
    'uefa.champions',
    'uefa.europa',
    'uefa.europa.conf',
    'uefa.nations',
    'uefa.euro',
    'fifa.world',
    'conmebol.america',
    'conmebol.libertadores',
    'afc.asian',
    'caf.nations',
})
_CUP_SLUG_PATTERN = re.compile(
    r'(?:^|[._-])(?:cup|fa|pokal|coppa|copa|coupe|taca|trophy|shield|emperor|league_cup)(?:$|[._-])',
    re.IGNORECASE,
)


def _thresholds_snapshot():
    return {
        'selective_max_entropy': SELECTIVE_MAX_ENTROPY,
        'selective_min_top3_cumulative_prob': SELECTIVE_MIN_TOP3_CUMULATIVE_PROB,
        'selective_max_total_goals_std': SELECTIVE_MAX_TOTAL_GOALS_STD,
        'high_entropy_skip_min_entropy': HIGH_ENTROPY_SKIP_MIN_ENTROPY,
        'high_entropy_skip_min_total_goals_std': HIGH_ENTROPY_SKIP_MIN_TOTAL_GOALS_STD,
        'regime_low_total_max_expected_goals': REGIME_LOW_TOTAL_MAX_EXPECTED_GOALS,
        'regime_clean_sheet_min_prob': REGIME_CLEAN_SHEET_MIN_PROB,
    }


def _validate_matrix(matrix):
    if matrix is None:
        return None
    try:
        raw = np.asarray(matrix)
        if raw.dtype == bool:
            return None
        arr = raw.astype(float)
    except (TypeError, ValueError):
        return None
    if arr.ndim != 2 or arr.shape[0] < 2 or arr.shape[1] < 2:
        return None
    if not np.all(np.isfinite(arr)) or np.any(arr < 0.0):
        return None
    total = float(arr.sum())
    if not math.isfinite(total) or total <= 0.0 or abs(total - 1.0) > 1e-4:
        return None
    return arr / total


def _normalize_competition(competition):
    if not isinstance(competition, str):
        return ''
    return competition.strip().casefold()


def classify_cup_risk(competition):
    """Return ``(is_domestic_cup, is_low_liquidity_cup_always)`` for a competition code."""
    code = _normalize_competition(competition)
    if not code or code in _NON_DOMESTIC_CUP_ALLOWLIST:
        return False, False
    if code in LOW_LIQUIDITY_CUP_COMPETITIONS:
        return True, True
    if code in MAJOR_DOMESTIC_CUP_COMPETITIONS:
        return True, False
    if _CUP_SLUG_PATTERN.search(code):
        return True, True
    return False, False


def _parse_score_safe(score):
    if isinstance(score, tuple) and len(score) == 2 and all(type(v) is int and v >= 0 for v in score):
        return score
    if not isinstance(score, str):
        return None
    try:
        return parse_score(score)
    except ValueError:
        return None


def _extract_top3_coords(prediction, matrix_shape):
    rows, cols = matrix_shape
    raw = None
    if isinstance(prediction, dict):
        for candidate in (
            prediction.get('top3'),
            prediction.get('decoupled_top3'),
            (prediction.get('model') or {}).get('top3') if isinstance(prediction.get('model'), dict) else None,
        ):
            if isinstance(candidate, (list, tuple)) and len(candidate) == 3:
                raw = candidate
                break
    if raw is None:
        return None
    coords = []
    seen = set()
    for item in raw:
        parsed = _parse_score_safe(item)
        if parsed is None:
            return None
        h, a = parsed
        if not (0 <= h < rows and 0 <= a < cols) or parsed in seen:
            return None
        seen.add(parsed)
        coords.append(parsed)
    return coords if len(coords) == 3 else None


def _fallback_top3_coords(matrix):
    flat_order = np.argsort(-matrix.ravel(), kind='mergesort')
    cols = matrix.shape[1]
    coords = []
    for idx in flat_order[:3]:
        h, a = divmod(int(idx), cols)
        coords.append((h, a))
    return coords


def compute_matrix_selectivity_metrics(matrix, top3=None):
    """Compute pure concentration, dispersion, and clean-sheet metrics from a probability matrix."""
    arr = _validate_matrix(matrix)
    if arr is None:
        raise ValueError('INVALID_SCORE_MATRIX')

    pos = arr[arr > 0.0]
    entropy = max(0.0, float(-np.sum(pos * np.log(pos))))

    h_idx, a_idx = np.indices(arr.shape)
    totals = h_idx + a_idx
    expected_goals = float(np.sum(arr * totals))
    variance = max(0.0, float(np.sum(arr * ((totals - expected_goals) ** 2))))
    total_goals_std = float(math.sqrt(variance))

    clean_sheet_any_prob = min(1.0, max(0.0, float(np.sum(arr[(h_idx == 0) | (a_idx == 0)]))))
    btts_yes_prob = min(1.0, max(0.0, float(np.sum(arr[(h_idx >= 1) & (a_idx >= 1)]))))

    if top3 is not None:
        coords = []
        seen = set()
        for item in top3:
            parsed = _parse_score_safe(item)
            if parsed is None or parsed in seen:
                raise ValueError('INVALID_TOP3_SCORES')
            h, a = parsed
            if not (0 <= h < arr.shape[0] and 0 <= a < arr.shape[1]):
                raise ValueError('TOP3_SCORE_OUT_OF_BOUNDS')
            seen.add(parsed)
            coords.append(parsed)
        if len(coords) != 3:
            raise ValueError('INVALID_TOP3_SCORES')
    else:
        coords = _fallback_top3_coords(arr)
    top3_cumulative_prob = min(1.0, max(0.0, float(sum(float(arr[h, a]) for h, a in coords))))

    if expected_goals <= REGIME_LOW_TOTAL_MAX_EXPECTED_GOALS:
        regime = 'low_total'
    elif clean_sheet_any_prob >= REGIME_CLEAN_SHEET_MIN_PROB:
        regime = 'clean_sheet_favored'
    else:
        regime = 'btts_balanced'

    return {
        'matrix_shannon_entropy': entropy,
        'top3_cumulative_prob': top3_cumulative_prob,
        'total_goals_std': total_goals_std,
        'expected_goals': expected_goals,
        'clean_sheet_any_prob': clean_sheet_any_prob,
        'btts_yes_prob': btts_yes_prob,
        'score_regime': regime,
    }


def _competition(prediction, fixture):
    model = prediction.get('model') if isinstance(prediction.get('model'), dict) else {}
    source_fixture = fixture if isinstance(fixture, dict) else (
        prediction.get('input') if isinstance(prediction.get('input'), dict) else {}
    )
    return (
        prediction.get('competition')
        or model.get('competition')
        or source_fixture.get('competition')
        or ''
    )


def _subtier_fields(tier, primary, competition, matrix):
    if tier != SELECTIVE_TIER_POOL:
        return {'selective_score_subtier': None, 'subtier_reasons': []}

    league = _normalize_competition(competition)
    if league in EXCLUDED_CORE_SCORE_LEAGUES:
        return {
            'selective_score_subtier': SELECTIVE_SUBTIER_A,
            'subtier_reasons': ['high_variance_league_ger1'],
        }

    if isinstance(primary, str):
        primary = re.sub(r'\s*[-:]\s*', '-', primary.strip())
    try:
        score = parse_score(primary)
    except ValueError:
        arr = _validate_matrix(matrix)
        score = divmod(int(arr.argmax()), arr.shape[1]) if arr is not None else None

    reasons = []
    if score is not None and score != (1, 1):
        reasons.append('non_1_1_directional_primary')
    if league in PREFERRED_SCORE_LEAGUES:
        reasons.append('low_variance_preferred_league')
    if reasons:
        return {'selective_score_subtier': SELECTIVE_SUBTIER_S, 'subtier_reasons': reasons}

    # A legacy pool observation may lack both primary and a usable matrix.
    reason = 'draw_heavy_1_1_primary' if score is not None else 'primary_unavailable'
    return {'selective_score_subtier': SELECTIVE_SUBTIER_A, 'subtier_reasons': [reason]}


def unavailable_score_selectivity(reason='MODEL_ABSTAIN'):
    """Build a standardized UNAVAILABLE read-only selectivity payload."""
    code = str(reason or 'UNAVAILABLE')
    return {
        'version': VERSION,
        'status': 'UNAVAILABLE',
        'observation_role': OBSERVATION_ROLE,
        'prediction_modified': False,
        'reason': code,
        'selective_score_tier': SELECTIVE_TIER_UNAVAILABLE,
        'selective_score_subtier': None,
        'subtier_reasons': [],
        'matrix_shannon_entropy': None,
        'top3_cumulative_prob': None,
        'total_goals_std': None,
        'expected_goals': None,
        'clean_sheet_any_prob': None,
        'btts_yes_prob': None,
        'score_regime': None,
        'reasons': [code.lower()],
        'thresholds': _thresholds_snapshot(),
    }


def evaluate_score_selectivity(
    prediction,
    *,
    matrix=None,
    fixture=None,
    high_scoring_alert=None,
):
    """Evaluate read-only score selectivity tier and metrics from unmodified active outputs."""
    if not isinstance(prediction, dict):
        return unavailable_score_selectivity('INVALID_PREDICTION')
    if str(prediction.get('status', '')).upper().startswith('ABSTAIN'):
        return unavailable_score_selectivity('MODEL_ABSTAIN')

    model = prediction.get('model') if isinstance(prediction.get('model'), dict) else {}
    raw_matrix = matrix if matrix is not None else prediction.get('matrix')
    if raw_matrix is None:
        raw_matrix = model.get('matrix')
    arr = _validate_matrix(raw_matrix)
    if arr is None:
        return unavailable_score_selectivity('MISSING_OR_INVALID_SCORE_MATRIX')

    coords = _extract_top3_coords(prediction, arr.shape)
    if coords is None:
        coords = _fallback_top3_coords(arr)

    metrics = compute_matrix_selectivity_metrics(arr, top3=coords)

    competition = _competition(prediction, fixture)
    market_tier = (
        prediction.get('market_quality_tier')
        or model.get('market_quality_tier')
        or None
    )

    hs_obj = high_scoring_alert
    if not isinstance(hs_obj, dict):
        alerts = prediction.get('match_alerts')
        hs_obj = alerts.get('high_scoring_alert') if isinstance(alerts, dict) else None
    hs_level = hs_obj.get('level') if isinstance(hs_obj, dict) and hs_obj.get('status') == 'AVAILABLE' else None

    is_domestic_cup, is_always_low_liq_cup = classify_cup_risk(competition)
    is_low_liquidity_cup = is_always_low_liq_cup or (
        is_domestic_cup and market_tier != 'tier1_sharp_consensus'
    )

    entropy = metrics['matrix_shannon_entropy']
    top3_mass = metrics['top3_cumulative_prob']
    goals_std = metrics['total_goals_std']

    skip_reasons = []
    if hs_level == 'high':
        skip_reasons.append('high_scoring_alert')
    if entropy > HIGH_ENTROPY_SKIP_MIN_ENTROPY:
        skip_reasons.append('entropy_above_skip_cutoff')
    if goals_std > HIGH_ENTROPY_SKIP_MIN_TOTAL_GOALS_STD:
        skip_reasons.append('total_goals_std_above_skip_cutoff')
    if is_low_liquidity_cup:
        skip_reasons.append('low_liquidity_cup')

    pool_blockers = []
    if market_tier != 'tier1_sharp_consensus':
        pool_blockers.append('non_tier1_market')
    if is_domestic_cup:
        pool_blockers.append('domestic_cup_excluded')
    if hs_level == 'high':
        pool_blockers.append('high_scoring_alert')
    if entropy > SELECTIVE_MAX_ENTROPY:
        pool_blockers.append('entropy_above_cutoff')
    if top3_mass < SELECTIVE_MIN_TOP3_CUMULATIVE_PROB:
        pool_blockers.append('top3_mass_below_cutoff')
    if goals_std > SELECTIVE_MAX_TOTAL_GOALS_STD:
        pool_blockers.append('total_goals_std_above_cutoff')

    if skip_reasons:
        tier = SELECTIVE_TIER_HIGH_ENTROPY_SKIP
        reasons = list(dict.fromkeys([*skip_reasons, *pool_blockers]))
    elif not pool_blockers:
        tier = SELECTIVE_TIER_POOL
        reasons = [
            'tier1_sharp_consensus',
            'low_entropy',
            'high_top3_mass',
            'low_total_goals_std',
        ]
    else:
        tier = SELECTIVE_TIER_STANDARD
        reasons = list(dict.fromkeys(pool_blockers))

    return {
        'version': VERSION,
        'status': 'AVAILABLE',
        'observation_role': OBSERVATION_ROLE,
        'prediction_modified': False,
        'selective_score_tier': tier,
        **_subtier_fields(tier, prediction.get('primary'), competition, arr),
        **metrics,
        'reasons': reasons,
        'thresholds': _thresholds_snapshot(),
    }


def _resolve_frozen_subtier(frozen, payload, fixture):
    """Preserve signed observations and backfill only the new fields on a copy."""
    tier = frozen['selective_score_tier']
    if (tier == SELECTIVE_TIER_POOL
            and frozen.get('selective_score_subtier') in (SELECTIVE_SUBTIER_S, SELECTIVE_SUBTIER_A)
            and isinstance(frozen.get('subtier_reasons'), list)):
        return dict(frozen)

    matrix = payload.get('matrix')
    if matrix is None and isinstance(payload.get('model'), dict):
        matrix = payload['model'].get('matrix')
    fields = _subtier_fields(tier, payload.get('primary'), _competition(payload, fixture), matrix)
    return {**frozen, **fields}


def resolve_score_selectivity(payload, fixture=None):
    """Return frozen score_selectivity if valid, else recompute read-only from frozen matrix."""
    if not isinstance(payload, dict):
        return unavailable_score_selectivity('INVALID_PREDICTION')
    alerts = payload.get('match_alerts')
    if isinstance(alerts, dict):
        frozen = alerts.get('score_selectivity')
        if (isinstance(frozen, dict)
                and frozen.get('status') in ('AVAILABLE', 'UNAVAILABLE')
                and frozen.get('selective_score_tier') in VALID_SELECTIVE_TIERS
                and isinstance(frozen.get('reasons'), list)):
            if frozen.get('status') == 'UNAVAILABLE' and frozen.get('selective_score_tier') == SELECTIVE_TIER_UNAVAILABLE:
                return _resolve_frozen_subtier(frozen, payload, fixture)
            numeric_keys = (
                'matrix_shannon_entropy',
                'top3_cumulative_prob',
                'total_goals_std',
                'expected_goals',
                'clean_sheet_any_prob',
                'btts_yes_prob',
            )
            if (frozen.get('status') == 'AVAILABLE'
                    and frozen.get('selective_score_tier') != SELECTIVE_TIER_UNAVAILABLE
                    and all(type(frozen.get(k)) in (int, float) and math.isfinite(frozen[k]) for k in numeric_keys)):
                return _resolve_frozen_subtier(frozen, payload, fixture)
    hs_alert = alerts.get('high_scoring_alert') if isinstance(alerts, dict) else None
    return evaluate_score_selectivity(payload, fixture=fixture, high_scoring_alert=hs_alert)


def classify_score_error(payload, actual_score, *, primary=None, top3=None):
    """Classify post-match exact-score outcome into mutually exclusive error categories."""
    base_unavailable = {
        'error_category': 'UNAVAILABLE',
        'is_extreme_tail': None,
        'actual_score': None,
        'actual_total_goals': None,
        'actual_clean_sheet': None,
        'actual_cell_prob': None,
        'predicted_primary': None,
        'predicted_top3': None,
        'top3_min_total': None,
        'top3_max_total': None,
    }
    if not isinstance(payload, dict):
        return base_unavailable
    if str(payload.get('status', '')).upper().startswith('ABSTAIN'):
        return base_unavailable
    if payload.get('status') not in (None, 'AVAILABLE'):
        return base_unavailable

    actual = _parse_score_safe(actual_score)
    if actual is None:
        return base_unavailable
    ah, aa = actual
    actual_str = f'{ah}-{aa}'
    actual_total = ah + aa
    actual_cs = ah == 0 or aa == 0

    model = payload.get('model') if isinstance(payload.get('model'), dict) else {}
    raw_primary = primary if primary is not None else (
        payload.get('primary') if payload.get('primary') is not None else model.get('primary')
    )
    raw_top3 = top3 if top3 is not None else (
        payload.get('top3')
        or payload.get('decoupled_top3')
        or model.get('top3')
    )
    parsed_primary = _parse_score_safe(raw_primary)
    if parsed_primary is None or not isinstance(raw_top3, (list, tuple)) or not raw_top3:
        return base_unavailable
    parsed_top3 = []
    for item in raw_top3:
        coord = _parse_score_safe(item)
        if coord is None:
            return base_unavailable
        parsed_top3.append(coord)

    primary_str = f'{parsed_primary[0]}-{parsed_primary[1]}'
    top3_strs = [f'{h}-{a}' for h, a in parsed_top3]
    top3_totals = [h + a for h, a in parsed_top3]
    min_tot, max_tot = min(top3_totals), max(top3_totals)

    raw_matrix = payload.get('matrix') if payload.get('matrix') is not None else model.get('matrix')
    arr = _validate_matrix(raw_matrix)
    if arr is not None:
        actual_cell_prob = float(arr[ah, aa]) if (0 <= ah < arr.shape[0] and 0 <= aa < arr.shape[1]) else 0.0
    else:
        actual_cell_prob = None

    is_extreme_tail = bool(
        actual_total >= EXTREME_TAIL_MIN_GOALS
        or (actual_cell_prob is not None and actual_cell_prob < EXTREME_TAIL_MAX_CELL_PROB)
    )

    if actual_str == primary_str:
        category = 'HIT_TOP1'
    elif actual_str in top3_strs:
        category = 'RANKING_ERROR'
    elif actual_total > max_tot:
        category = 'TOTAL_UNDERESTIMATED'
    elif actual_total < min_tot:
        category = 'TOTAL_OVERESTIMATED'
    else:
        same_total = [(h, a) for h, a in parsed_top3 if h + a == actual_total]
        ref_scores = same_total if same_total else parsed_top3
        ref_cs_flags = {(h == 0 or a == 0) for h, a in ref_scores}
        if actual_cs not in ref_cs_flags:
            category = 'CLEAN_SHEET_MISS'
        else:
            category = 'SPLIT_MISS'

    return {
        'error_category': category,
        'is_extreme_tail': is_extreme_tail,
        'actual_score': actual_str,
        'actual_total_goals': actual_total,
        'actual_clean_sheet': actual_cs,
        'actual_cell_prob': actual_cell_prob,
        'predicted_primary': primary_str,
        'predicted_top3': top3_strs,
        'top3_min_total': min_tot,
        'top3_max_total': max_tot,
    }


def summarize_score_errors(rows):
    """Aggregate post-match score error taxonomy counts and shares across review rows."""
    total_count = len(rows)
    counts = Counter()
    extreme_tail_count = 0
    for row in rows:
        cat = row.get('score_error_category') or 'UNAVAILABLE'
        if cat not in ERROR_CATEGORIES:
            cat = 'UNAVAILABLE'
        counts[cat] += 1
        if cat != 'UNAVAILABLE' and row.get('score_error_is_extreme_tail') is True:
            extreme_tail_count += 1

    evaluated_count = sum(counts[cat] for cat in EVALUATED_ERROR_CATEGORIES)
    unavailable_count = counts['UNAVAILABLE']

    def _rate(num, den):
        return (num / den) if den else None

    categories = {}
    for cat in ERROR_CATEGORIES:
        den = total_count if cat == 'UNAVAILABLE' else evaluated_count
        categories[cat] = {
            'count': counts[cat],
            'rate': _rate(counts[cat], den),
            'batch_rate': _rate(counts[cat], total_count),
        }

    return {
        'total_count': total_count,
        'evaluated_count': evaluated_count,
        'unavailable_count': unavailable_count,
        'extreme_tail_count': extreme_tail_count,
        'extreme_tail_rate': _rate(extreme_tail_count, evaluated_count),
        'categories': categories,
    }
