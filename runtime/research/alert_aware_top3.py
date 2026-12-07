"""Build read-only Top3 research arms from the Sharp kernel's frozen D1 picks."""
import math

import numpy as np

from .score_distribution_audit import canonical_score, parse_score


VERSION = 'WCPP-ALERT-TOP3-1'
ARM_NAMES = ('baseline_d1', 'upset_hedge_top3', 'diversified_top3')
SHARP_MODEL_VERSION = 'WCPP-SHARP-KERNEL-1'
MATRIX_MASS_TOLERANCE = 1e-6


def _is_canonical_score(score):
    if not isinstance(score, str):
        return False
    try:
        return score == canonical_score(score)
    except ValueError:
        return False


def _cell_within(cell, shape):
    return cell[0] < shape[0] and cell[1] < shape[1]


def valid_top3(scores, *, primary, matrix_shape=None):
    """Validate a primary-first canonical Top3 and optional matrix bounds."""
    if not (
        isinstance(primary, str)
        and isinstance(scores, (list, tuple))
        and len(scores) == 3
        and all(_is_canonical_score(score) for score in scores)
        and scores[0] == primary
        and len(set(scores)) == 3
    ):
        return False
    if matrix_shape is None:
        return True
    if (not isinstance(matrix_shape, (list, tuple)) or len(matrix_shape) != 2
            or any(type(size) is not int or size <= 0 for size in matrix_shape)):
        return False
    return all(_cell_within(parse_score(score), matrix_shape) for score in scores)


def _unavailable(reason):
    return {'version': VERSION, 'status': 'UNAVAILABLE', 'reason': reason,
            **{arm: [] for arm in ARM_NAMES}}


def validate_score_matrix(raw_matrix):
    """Return the finite, normalized score matrix when valid."""
    try:
        matrix = np.asarray(raw_matrix)
    except (TypeError, ValueError, OverflowError):
        return None
    if matrix.ndim != 2 or not matrix.size or matrix.dtype.kind not in 'fiu':
        return None
    if not ((0 <= matrix) & (matrix <= 1.0 + MATRIX_MASS_TOLERANCE)).all():
        return None
    if not math.isclose(float(matrix.sum(dtype=float)), 1.0, rel_tol=0, abs_tol=MATRIX_MASS_TOLERANCE):
        return None
    return matrix


def _ranked_wdl(wdl_probs):
    try:
        from runtime.sharp_consensus_kernel import SIDES
    except ModuleNotFoundError:
        from sharp_consensus_kernel import SIDES

    if not isinstance(wdl_probs, dict) or wdl_probs.keys() != set(SIDES):
        return None
    if any(type(prob) not in (int, float) or not 0.0 <= prob <= 1.0 for prob in wdl_probs.values()):
        return None
    if not math.isclose(sum(wdl_probs.values()), 1.0, rel_tol=0, abs_tol=1e-4):
        return None
    return sorted(SIDES, key=wdl_probs.__getitem__, reverse=True)


def _outcome(home, away):
    if home == away:
        return 'draw'
    return 'home' if home > away else 'away'


def _highest_probability_score(matrix, cells):
    supported = (cell for cell in cells if _cell_within(cell, matrix.shape) and matrix[cell] > 0)
    best = min(supported, key=lambda cell: (-float(matrix[cell]), cell), default=None)
    return f'{best[0]}-{best[1]}' if best is not None else None


def _hedge_score(matrix, upset, favorite, retained):
    level = upset.get('level')
    scores = upset.get('top_upset_scores')
    if not isinstance(level, str) or level not in ('watch', 'high') or not isinstance(scores, (list, tuple)):
        return None
    cells = (parse_score(score) for score in scores if _is_canonical_score(score) and score not in retained)
    return _highest_probability_score(matrix, (cell for cell in cells if _outcome(*cell) != favorite))


def build_shadow_top3_arms(prediction, matrix, wdl_probs, upset):
    """Keep the D1 primary and first backup in both counterfactual arms.

    Rank WDL ties by Sharp's home/draw/away order and score ties by ascending
    home and away goals. Conditioning on one outcome preserves cell ranks.
    """
    if not isinstance(prediction, dict):
        return _unavailable('INVALID_PREDICTION')
    status = prediction.get('status')
    if isinstance(status, str) and status.upper().startswith('ABSTAIN'):
        return _unavailable('MODEL_ABSTAIN')
    if not isinstance(status, str) or status != 'AVAILABLE':
        return _unavailable('PREDICTION_UNAVAILABLE')

    for key in ('version', 'model_version'):
        version = prediction.get(key, SHARP_MODEL_VERSION)
        if not isinstance(version, str) or version != SHARP_MODEL_VERSION:
            return _unavailable('UNSUPPORTED_MODEL_VERSION')
    if matrix is None and prediction.get('matrix') is None:
        return _unavailable('MISSING_SCORE_MATRIX')
    matrix = validate_score_matrix(matrix)
    if matrix is None:
        return _unavailable('INVALID_SCORE_MATRIX')

    d1 = prediction.get('decoupled_top3')
    if d1 is None:
        return _unavailable('MISSING_DECOUPLED_TOP3')
    if not valid_top3(d1, primary=prediction.get('primary'), matrix_shape=matrix.shape):
        return _unavailable('INVALID_DECOUPLED_TOP3')
    ranked_wdl = _ranked_wdl(wdl_probs)
    if ranked_wdl is None:
        return _unavailable('INVALID_WDL_PROBABILITIES')

    baseline = list(d1)
    hedge = None
    diversified = None
    upset_status = upset.get('status') if isinstance(upset, dict) else None
    if isinstance(upset_status, str) and upset_status == 'AVAILABLE':
        favorite = upset.get('favorite_side')
        if isinstance(favorite, str) and favorite in ('home', 'away') and favorite == ranked_wdl[0]:
            hedge = _hedge_score(matrix, upset, favorite, baseline[:2])
            if all(_outcome(*parse_score(score)) == favorite for score in baseline):
                second_side = ranked_wdl[1]
                cells = (cell for cell in np.ndindex(matrix.shape) if _outcome(*cell) == second_side)
                diversified = _highest_probability_score(matrix, cells)

    return {
        'version': VERSION,
        'status': 'AVAILABLE',
        'baseline_d1': baseline,
        'upset_hedge_top3': [*baseline[:2], hedge or baseline[2]],
        'diversified_top3': [*baseline[:2], diversified or baseline[2]],
    }
