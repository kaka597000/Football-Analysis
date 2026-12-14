"""Assemble the fixed, read-only Sharp candidate-arm experiment.

A uses C1's primary and directions with the issued D1 score list. B takes
Sharp's original C2b primary and Top3 with C1's directions. D retains A's
primary and directions and maximizes the ordered Top3's C1 probability mass.
E retains A's primary, Top3, total direction, and probabilities, overriding
WDL to draw when |P_home - P_away| <= 0.12 and P_draw >= 0.26.

All feature arms start from C1. The market tilts multiply each cell by
exp(clipped share discrepancy * signed settled stake). The discrepancy is the
quoted no-vig price share minus the corresponding C1 probability-weighted
share of decided stake. Quarter lines split the stake equally across both
legs. Average contributions across quotes per team or handicap market before
adding the log weights. Elo uses an outcome tilt capped at 0.12 log weight.
Both rules are fixed research heuristics. Each adjusted matrix is normalized
and scored independently by Sharp at the original match total line.
"""
from copy import deepcopy
import json
import math
import re

import numpy as np

try:
    from runtime.quote_contract import aware, digest
    from runtime.sharp_consensus_kernel import (
        DEFAULT_TOTAL_OBJECTIVE, SHAPE, TOTAL_DIRECTION_OBJECTIVES, VERSION as SHARP_VERSION,
        resolve_total_direction, score_picks, top_three_scores,
    )
except ModuleNotFoundError:
    from quote_contract import aware, digest
    from sharp_consensus_kernel import (
        DEFAULT_TOTAL_OBJECTIVE, SHAPE, TOTAL_DIRECTION_OBJECTIVES, VERSION as SHARP_VERSION,
        resolve_total_direction, score_picks, top_three_scores,
    )

from .alert_aware_top3 import valid_top3, validate_score_matrix
from .candidate_context import core_fixture
from .candidate_elo import prematch_elo
from .candidate_market_features import market_features
from .score_distribution_audit import parse_score
from .score_market_features import score_market_features
from .top1_rerank import (
    MIN_RERANK_LOG_MARGIN,
    TOP1_RERANK_ARM,
    build_top1_rerank_arm,
)
from .top3_matrix_expansion import (
    MATRIX_BASIS as TOP3_EXPANSION_MATRIX_BASIS,
    TOP3_EXPANSION_ARM,
    build_top3_expansion_arm,
)


VERSION = 'WCPP-CANDIDATE-ARMS-1'
BASELINE_ARM = 'A_baseline'
DRAW_AWARE_ARM = 'E_draw_aware_wdl'
ARM_IDS = (
    BASELINE_ARM, 'B_c2b_primary', 'C_TT', 'C_AH', 'C_Elo',
    'D_top3_concentrated', DRAW_AWARE_ARM, TOP1_RERANK_ARM, TOP3_EXPANSION_ARM,
)
RETIRED_SHADOW_ARMS = frozenset({'B_c2b_primary', 'C_AH'})
MARKET_LOG_WEIGHT_CAP = 0.25
ELO_LOG_WEIGHT_CAP = 0.12
ELO_SCALE = 400.0
DRAW_AWARE_MAX_SIDE_GAP = 0.12
DRAW_AWARE_MIN_PROB = 0.26
PROBABILITY_TOLERANCE = 1e-12


def _hash(value):
    try:
        return digest(value)
    except (TypeError, ValueError, OverflowError):
        return None


def _finite(value):
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


def _quarter_line(value, *, signed=False):
    max_goals = sum(SHAPE) - 2
    return (_finite(value) and (-max_goals if signed else 0) <= value <= max_goals
            and (4.0 * value).is_integer())


def _unavailable(reason, line=None):
    return {
        'status': 'UNAVAILABLE', 'reason': reason, 'line': line,
        'primary': None, 'top3': None, 'wdl': None, 'total_direction': None,
        'matrix_sha256': None, 'matrix_basis': None, 'direction_matrix_sha256': None,
        'wdl_probabilities': None, 'total_settlements': None,
    }


def _matrix_arm(picks, top3, line, matrix_sha256, matrix_basis):
    return {
        'status': 'AVAILABLE', 'reason': None, 'line': line,
        'primary': picks['primary'], 'top3': list(top3), 'wdl': picks['wdl'],
        'total_direction': picks['total']['direction'],
        'matrix_sha256': matrix_sha256, 'matrix_basis': matrix_basis,
        'direction_matrix_sha256': matrix_sha256,
        'wdl_probabilities': picks['wdl_probabilities'],
        'total_settlements': picks['total']['settlements'],
    }


def _probabilities_match(recorded, expected):
    return isinstance(recorded, dict) and recorded.keys() == expected.keys() and all(
        _finite(recorded[key]) and 0.0 <= recorded[key] <= 1.0 + PROBABILITY_TOLERANCE
        and math.isclose(recorded[key], value, rel_tol=0, abs_tol=PROBABILITY_TOLERANCE)
        for key, value in expected.items()
    )


def _directions_match(arm, picks):
    recorded_wdl = arm.get('wdl_probabilities')
    expected_wdl = picks['wdl_probabilities']
    if not _probabilities_match(recorded_wdl, expected_wdl) or arm.get('wdl') != max(
        expected_wdl, key=recorded_wdl.__getitem__
    ):
        return False
    recorded_total = arm.get('total_settlements')
    expected_total = picks['total']['settlements']
    return (
        arm.get('total_direction') == picks['total']['direction']
        and isinstance(recorded_total, dict) and recorded_total.keys() == expected_total.keys()
        and all(_probabilities_match(recorded_total[side], expected) for side, expected in expected_total.items())
    )


def frozen_total_objective(total):
    """Return the recorded total objective for a freeze, falling back to legacy strict_full_win."""
    if isinstance(total, dict) and 'direction_objective' in total:
        objective = total.get('direction_objective')
        if isinstance(objective, str) and objective in TOTAL_DIRECTION_OBJECTIVES:
            return objective
        raise ValueError('INVALID_TOTAL_DIRECTION_OBJECTIVE')
    return 'strict_full_win'


def _verified_baseline(output, fixture, model, envelope, audit):
    if model.get('status') == 'ABSTAIN':
        raise ValueError('MODEL_ABSTAIN')
    if output.get('status') != 'AVAILABLE' or model.get('status') != 'AVAILABLE':
        raise ValueError('PREDICTION_UNAVAILABLE')
    if output.get('model_version') != SHARP_VERSION or model.get('version') != SHARP_VERSION:
        raise ValueError('UNSUPPORTED_MODEL_VERSION')
    if not envelope['match_id'] or not envelope['match_id'].strip() or envelope['match_id'] != model.get('match_id') or (
        envelope['match_id'] != output.get('match_id')
    ):
        raise ValueError('FIXTURE_IDENTITY_MISMATCH')
    try:
        prematch = aware(envelope['cutoff_at']) < aware(envelope['kickoff_at'])
    except ValueError:
        prematch = False
    if not prematch:
        raise ValueError('INVALID_PREMATCH_CLOCK')
    input_sha = envelope['input_sha256']
    if not input_sha or input_sha != audit.get('fixture_sha256'):
        raise ValueError('FIXTURE_INPUT_HASH_MISMATCH')
    core = core_fixture(fixture)
    core_sha = input_sha if core is fixture else _hash(core)
    model_input = model.get('input')
    output_input = output.get('input')
    if not core_sha or core_sha != _hash(model_input) or (
        output_input is not model_input and core_sha != _hash(output_input)
    ):
        raise ValueError('CORE_FIXTURE_INPUT_HASH_MISMATCH')

    raw_matrix = model.get('matrix')
    output_matrix = output.get('matrix')
    matrix = validate_score_matrix(raw_matrix)
    checksum = envelope['matrix_hash']
    if matrix is None or matrix.shape != SHAPE:
        raise ValueError('INVALID_C1_MATRIX')
    if not checksum or not (
        checksum == model.get('matrix_hash') == model.get('consensus_matrix_sha256') == output.get('matrix_hash')
        == output.get('consensus_matrix_sha256') == _hash(raw_matrix)
    ) or (output_matrix is not raw_matrix and checksum != _hash(output_matrix)):
        raise ValueError('C1_MATRIX_HASH_MISMATCH')

    line = envelope['line']
    quote = fixture.get('total_quote')
    total = model.get('full_win_total')
    if (not _quarter_line(line) or not isinstance(quote, dict) or not _quarter_line(quote.get('line'))
            or not isinstance(total, dict) or not _quarter_line(total.get('line'))
            or not line == quote['line'] == total['line']):
        raise ValueError('ACTUAL_TOTAL_LINE_MISMATCH')
    total_objective = frozen_total_objective(total)
    try:
        picks = score_picks(matrix, line=float(line), total_objective=total_objective)
    except (ValueError, TypeError, OverflowError):
        raise ValueError('INVALID_C1_MATRIX') from None
    for key in ('primary', 'primary_probability'):
        if not picks[key] == model.get(key) == output.get(key):
            raise ValueError('C1_PICKS_MISMATCH')
    if any(model.get(key) != output.get(key) for key in ('wdl', 'wdl_probabilities')) or (
        total != output.get('full_win_total')
    ):
        raise ValueError('C1_DIRECTION_FIELDS_MISMATCH')
    d1 = model.get('decoupled_top3')
    if not valid_top3(d1, primary=picks['primary'], matrix_shape=matrix.shape) or not (
        d1 == model.get('top3') == output.get('decoupled_top3') == output.get('top3')
    ) or not all(matrix[parse_score(score)] > 0 for score in d1):
        raise ValueError('INVALID_D1_TOP3')
    arm = _matrix_arm(picks, d1, line, checksum, 'C1')
    arm.update(wdl=model.get('wdl'), wdl_probabilities=deepcopy(model.get('wdl_probabilities')),
               total_direction=resolve_total_direction(total), total_settlements=deepcopy(total.get('settlements')))
    if not _directions_match(arm, picks):
        raise ValueError('C1_DIRECTION_MATRIX_MISMATCH')
    return matrix, arm


def validate_candidate_baseline(output, fixture, envelope):
    """Validate an archived candidate's C1 baseline using its existing matrix."""
    if not all(isinstance(value, dict) for value in (output, fixture, envelope)):
        raise ValueError('INVALID_CANDIDATE_CONTEXT')
    model = output.get('model')
    audit = output.get('execution_audit')
    if not isinstance(model, dict) or not isinstance(audit, dict):
        raise ValueError('INVALID_CANDIDATE_CONTEXT')
    if any(envelope.get(key) != fixture.get(key) or not isinstance(envelope.get(key), str)
           for key in ('match_id', 'cutoff_at', 'kickoff_at')):
        raise ValueError('FIXTURE_IDENTITY_OR_CLOCK_MISMATCH')
    if _hash(fixture) != envelope.get('input_sha256'):
        raise ValueError('FIXTURE_INPUT_HASH_MISMATCH')
    if not all(key in envelope for key in ('input_sha256', 'matrix_hash', 'line')):
        raise ValueError('INVALID_CANDIDATE_CONTEXT')
    return _verified_baseline(output, fixture, model, envelope, audit)


def validate_candidate_feature_matrix(arm, *, total_objective=DEFAULT_TOTAL_OBJECTIVE):
    """Check a frozen feature arm against its own normalized score matrix."""
    if not isinstance(arm, dict) or not _quarter_line(arm.get('line')):
        raise ValueError('INVALID_CANDIDATE_FEATURE_MATRIX')
    raw_matrix = arm.get('matrix')
    matrix = validate_score_matrix(raw_matrix)
    if matrix is None or matrix.shape != SHAPE or np.count_nonzero(matrix) < 3:
        raise ValueError('INVALID_CANDIDATE_FEATURE_MATRIX')
    checksum = _hash(raw_matrix)
    if not checksum or checksum != arm.get('matrix_sha256') or checksum != arm.get('direction_matrix_sha256'):
        raise ValueError('CANDIDATE_FEATURE_MATRIX_HASH_MISMATCH')
    picks = score_picks(matrix, line=float(arm['line']), total_objective=total_objective)
    if (arm.get('primary') != picks['primary'] or arm.get('top3') != top_three_scores(matrix)
            or not _directions_match(arm, picks)):
        raise ValueError('CANDIDATE_FEATURE_PICKS_MISMATCH')
    return matrix


def _kernel_arm(output, model, baseline):
    # Sharp emits C2b's ranked cells and matrix digest together. Its C2b matrix
    # payload is internal to the engine and the directions for this arm use C1.
    checksum = model.get('kernel_matrix_sha256')
    top3 = model.get('kernel_top3')
    if not isinstance(checksum, str) or not re.fullmatch(r'[a-f0-9]{64}', checksum) or (
        checksum != output.get('kernel_matrix_sha256')
    ):
        return _unavailable('C2B_MATRIX_HASH_UNAVAILABLE', baseline['line'])
    if not isinstance(top3, list) or not top3 or not valid_top3(top3, primary=top3[0], matrix_shape=SHAPE) or (
        top3 != output.get('kernel_top3')
    ):
        return _unavailable('INVALID_C2B_TOP3', baseline['line'])
    if baseline['top3'][1:] != [score for score in top3 if score != baseline['primary']][:2]:
        return _unavailable('C2B_D1_TOP3_MISMATCH', baseline['line'])
    arm = deepcopy(baseline)
    arm.update(primary=top3[0], top3=list(top3), matrix_sha256=checksum, matrix_basis='C2b')
    return arm


def _draw_aware_arm(baseline):
    wdl, applied = draw_aware_wdl(baseline['wdl_probabilities'], baseline['wdl'])
    arm = deepcopy(baseline)
    arm['wdl'] = wdl
    arm['draw_override_applied'] = applied
    return arm


def draw_aware_wdl(wdl_probabilities, baseline_wdl):
    """Return (wdl, draw_override_applied) for the balanced-match draw-aware rule."""
    if not isinstance(wdl_probabilities, dict) or not all(
        key in wdl_probabilities and _finite(wdl_probabilities[key]) for key in ('home', 'draw', 'away')
    ):
        raise ValueError('INVALID_WDL_PROBABILITIES')
    side_gap = abs(float(wdl_probabilities['home']) - float(wdl_probabilities['away']))
    draw_prob = float(wdl_probabilities['draw'])
    applied = (
        side_gap <= DRAW_AWARE_MAX_SIDE_GAP + PROBABILITY_TOLERANCE
        and draw_prob + PROBABILITY_TOLERANCE >= DRAW_AWARE_MIN_PROB
    )
    return ('draw' if applied else baseline_wdl), applied


def _fallback(baseline, reason, feature_evidence):
    arm = deepcopy(baseline)
    arm.update(status='FALLBACK', reason=reason, fallback_arm=BASELINE_ARM, evidence=feature_evidence)
    return arm


def _quote_log_weights(matrix, metric, line, share):
    legs = (line,) if (line * 2).is_integer() else (line - 0.25, line + 0.25)
    net_stake = sum(np.sign(metric - leg) for leg in legs) / len(legs)
    winning_stake = float(np.sum(matrix * np.maximum(net_stake, 0.0)))
    losing_stake = float(np.sum(matrix * np.maximum(-net_stake, 0.0)))
    if winning_stake <= 0.0 or losing_stake <= 0.0:
        raise ValueError('quote line has no two-sided support')
    c1_share = winning_stake / (winning_stake + losing_stake)
    tilt = max(-MARKET_LOG_WEIGHT_CAP, min(MARKET_LOG_WEIGHT_CAP, share - c1_share))
    return tilt * net_stake


def _market_log_weights(matrix, coordinates, quotes, *, spreads):
    home, away = coordinates
    if not isinstance(quotes, list) or not quotes:
        raise ValueError('feature requires quote evidence')
    if spreads:
        metrics = {'home_handicap': home - away}
        terms = [('home_handicap', quote['home_line'], quote['home_share']) for quote in quotes]
    else:
        metrics = {'home': home, 'away': away}
        terms = [(quote['team'], quote['line'], quote['over_share']) for quote in quotes]
    for group, line, share in terms:
        if (not isinstance(group, str) or group not in metrics or not _quarter_line(line, signed=spreads)
                or not _finite(share) or not 0.0 < share < 1.0):
            raise ValueError('invalid market feature quote')
    by_market = {}
    for group, line, share in sorted(terms):
        # Handicap adds the signed line to the home goal margin.
        weights = _quote_log_weights(matrix, metrics[group], float(-line if spreads else line), share)
        by_market.setdefault(group, []).append(weights)
    return sum(np.mean(weights, axis=0) for weights in by_market.values())


def _elo_log_weights(coordinates, elo, cutoff_at):
    home_rating, away_rating = elo.get('home_rating'), elo.get('away_rating')
    if not _finite(home_rating) or not _finite(away_rating) or aware(elo.get('as_of')) >= aware(cutoff_at):
        raise ValueError('invalid prematch Elo ratings')
    gap = home_rating - away_rating
    if not _finite(gap):
        raise ValueError('invalid Elo rating gap')
    home, away = coordinates
    return ELO_LOG_WEIGHT_CAP * math.tanh(gap / ELO_SCALE) * np.sign(home - away)


def _feature_arm(arm_id, baseline, matrix, coordinates, feature, cutoff_at, *,
                 total_objective=DEFAULT_TOTAL_OBJECTIVE):
    if not isinstance(feature, dict):
        return _fallback(baseline, 'FEATURE_UNAVAILABLE', None)
    keys = ('home_rating', 'away_rating', 'as_of') if arm_id == 'C_Elo' else ('quotes',)
    evidence = {'source': feature.get('evidence'), **{key: feature[key] for key in keys if key in feature}}
    try:
        evidence = json.loads(json.dumps(evidence, allow_nan=False))
    except (TypeError, ValueError, OverflowError):
        return _fallback(baseline, 'INVALID_FEATURE_EVIDENCE', None)
    if feature.get('status') != 'AVAILABLE':
        reason = feature.get('reason')
        return _fallback(baseline, reason if isinstance(reason, str) and reason else 'FEATURE_UNAVAILABLE', evidence)

    try:
        if arm_id == 'C_Elo':
            weights = _elo_log_weights(coordinates, feature, cutoff_at)
        else:
            weights = _market_log_weights(matrix, coordinates, feature.get('quotes'), spreads=arm_id == 'C_AH')
        if np.all(weights == weights.flat[0]):
            adjusted = matrix
        else:
            adjusted = matrix * np.exp(weights)
            adjusted /= adjusted.sum()
        raw_matrix = adjusted.tolist()
        matrix_sha256 = digest(raw_matrix)
        picks = score_picks(adjusted, line=baseline['line'], total_objective=total_objective)
        arm = _matrix_arm(picks, top_three_scores(adjusted), baseline['line'], matrix_sha256, arm_id)
    except (KeyError, TypeError, ValueError, OverflowError):
        return _fallback(baseline, 'INVALID_OR_UNSUPPORTED_FEATURE', evidence)
    arm['evidence'] = evidence
    arm['matrix'] = raw_matrix
    return arm


def source_provenance(audit):
    """Return the auditable checkout identity and its forward-pair eligibility."""
    source = audit.get('source_identity') if isinstance(audit, dict) else None
    source = source if isinstance(source, dict) else {}
    commit = source.get('commit')
    source_dirty = source.get('worktree_dirty')
    source_status = source.get('status')
    source_reason = None
    if not isinstance(commit, str) or not re.fullmatch(r'(?:[a-f0-9]{40}|[a-f0-9]{64})', commit):
        commit = None
        source_reason = 'SOURCE_COMMIT_UNAVAILABLE'
    elif source_dirty is True:
        source_reason = 'SOURCE_WORKTREE_DIRTY'
    elif source_status != 'GIT_IDENTIFIED' or source_dirty is not False:
        source_reason = 'SOURCE_IDENTITY_UNVERIFIED'
    return {
        'source_commit': commit,
        'source_worktree_dirty': source_dirty if isinstance(source_dirty, bool) else None,
        'source_identity_status': source_status if isinstance(source_status, str) else None,
        'forward_pairable': source_reason is None,
        'forward_pairability_reason': source_reason,
    }


def build_candidate_arms(output, fixture):
    """Return JSON-native arm results bound to the untouched Sharp service output."""
    output = output if isinstance(output, dict) else {}
    fixture = fixture if isinstance(fixture, dict) else {}
    model = output.get('model')
    model = model if isinstance(model, dict) else {}
    audit = output.get('execution_audit')
    audit = audit if isinstance(audit, dict) else {}
    total = model.get('full_win_total')
    line = total.get('line') if isinstance(total, dict) else None
    matrix_hash = model.get('matrix_hash')
    envelope = {
        'version': VERSION,
        'match_id': fixture.get('match_id') if isinstance(fixture.get('match_id'), str) else None,
        'cutoff_at': fixture.get('cutoff_at') if isinstance(fixture.get('cutoff_at'), str) else None,
        'kickoff_at': fixture.get('kickoff_at') if isinstance(fixture.get('kickoff_at'), str) else None,
        **source_provenance(audit),
        'input_sha256': _hash(fixture),
        'matrix_hash': matrix_hash if isinstance(matrix_hash, str) else None,
        'line': float(line) if _quarter_line(line) else None,
    }
    try:
        matrix, baseline = _verified_baseline(output, fixture, model, envelope, audit)
    except ValueError as exc:
        reason = str(exc)
        return dict(envelope, status='UNAVAILABLE', reason=reason,
                    arms={name: _unavailable(reason, envelope['line']) for name in ARM_IDS})

    # Optional feature collectors are independent. A collector failure never
    # changes Sharp's active output or takes down the other experiment arms.
    try:
        market = market_features(fixture)
    except (TypeError, ValueError, KeyError, AttributeError, OSError, OverflowError, RuntimeError):
        market = {'team_totals': {'reason': 'MARKET_FEATURE_READ_FAILED'},
                  'spreads': {'reason': 'MARKET_FEATURE_READ_FAILED'}}
    market = market if isinstance(market, dict) else {}
    try:
        elo = prematch_elo(fixture)
    except (TypeError, ValueError, KeyError, AttributeError, OSError, OverflowError, RuntimeError):
        elo = {'reason': 'ELO_FEATURE_READ_FAILED'}
    try:
        score_markets = score_market_features(fixture)
    except (TypeError, ValueError, KeyError, AttributeError, OSError, OverflowError, RuntimeError):
        score_markets = {
            'btts': {'status': 'UNAVAILABLE', 'reason': 'SCORE_MARKET_READ_FAILED'},
            'alternate_totals': {'status': 'UNAVAILABLE', 'reason': 'SCORE_MARKET_READ_FAILED'},
            'correct_score': {'status': 'UNAVAILABLE', 'reason': 'SCORE_MARKET_READ_FAILED'},
        }
    score_markets = score_markets if isinstance(score_markets, dict) else {}

    total_objective = frozen_total_objective(total)
    coordinates = np.indices(matrix.shape)
    concentrated = deepcopy(baseline)
    concentrated['top3'] = top_three_scores(matrix)
    arms = {
        BASELINE_ARM: baseline,
        'B_c2b_primary': _kernel_arm(output, model, baseline),
        'C_TT': _feature_arm('C_TT', baseline, matrix, coordinates, market.get('team_totals'),
                             envelope['cutoff_at'], total_objective=total_objective),
        'C_AH': _feature_arm('C_AH', baseline, matrix, coordinates, market.get('spreads'),
                             envelope['cutoff_at'], total_objective=total_objective),
        'C_Elo': _feature_arm('C_Elo', baseline, matrix, coordinates, elo,
                              envelope['cutoff_at'], total_objective=total_objective),
        'D_top3_concentrated': concentrated,
        DRAW_AWARE_ARM: _draw_aware_arm(baseline),
        TOP1_RERANK_ARM: build_top1_rerank_arm(baseline, matrix, score_markets, fallback_fn=_fallback),
        TOP3_EXPANSION_ARM: build_top3_expansion_arm(
            baseline,
            matrix,
            score_markets,
            team_totals=market.get('team_totals'),
            total_objective=total_objective,
            fallback_fn=_fallback,
        ),
    }
    return dict(envelope, status='AVAILABLE', reason=None, arms=arms)
