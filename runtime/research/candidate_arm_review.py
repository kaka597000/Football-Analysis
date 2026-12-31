"""Compare native candidate arms from the first qualified, archived Sharp forecast."""
from collections import Counter
from math import sqrt
import re

from .alert_aware_top3 import valid_top3
from .analysis_freeze import DEFAULT_TRACK, digest
from .candidate_arms import (
    ARM_IDS, BASELINE_ARM, DRAW_AWARE_ARM, RETIRED_SHADOW_ARMS, TOP1_RERANK_ARM,
    TOP3_EXPANSION_ARM, TOP3_EXPANSION_MATRIX_BASIS, VERSION,
    _probabilities_match, draw_aware_wdl, frozen_total_objective, source_provenance,
    validate_candidate_baseline, validate_candidate_feature_matrix,
)
from .candidate_elo import validate_frozen_elo_evidence
from .candidate_market_features import market_features
from .score_distribution_audit import parse_score
from .score_market_features import score_market_features
from .top1_rerank import APPROVED_RERANK_PARAM_PROFILES, rerank_top1_candidates
from .top3_matrix_expansion import expand_top3_matrix

try:
    from runtime.sharp_consensus_kernel import top_three_scores
except ModuleNotFoundError:
    from sharp_consensus_kernel import top_three_scores


_SHA256 = re.compile(r'[0-9a-f]{64}')
_REASON = re.compile(r'[A-Z][A-Z0-9_]{0,95}')
_WDL = ('home', 'draw', 'away')
_DIRECTIONS = ('over', 'under')
_OUTCOMES = ('win', 'half_win', 'push', 'half_loss', 'loss')
_STATUSES = ('AVAILABLE', 'FALLBACK', 'UNAVAILABLE', 'MISSING', 'INVALID')
_PICK_FIELDS = ('primary', 'top3', 'wdl', 'total_direction', 'line', 'matrix_sha256')
_METRICS = {'top1': 'Top1', 'top3': 'Top3', 'wdl': '胜平负', 'asian_total': '实盘大小球全赢'}
_COHORTS = {'full_batch': '全批', 'low_mid': 'HS 已知低中', 'high': 'HS 高', 'unknown': 'HS 未知'}
_HS_LEVELS = {'none': 'low_mid', 'watch': 'low_mid', 'high': 'high'}
_MARKET_FEATURES = {'C_TT': 'team_totals', 'C_AH': 'spreads'}
_Z_95 = 1.959963984540054


def _object(value):
    return value if isinstance(value, dict) else {}


def _matches(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _reason(value, default):
    return value if _matches(_REASON, value) else default


def _dimension(row, name):
    return _object(_object(row.get('qualification')).get(name))


def _record_matches(row, record):
    return (
        _dimension(row, 'F').get('status') == 'PASS'
        and record.get('stage') == 'prematch'
        and record.get('track') == DEFAULT_TRACK
        and _matches(_SHA256, row.get('record_sha256'))
        and all(record.get(key) == row.get(key) for key in ('match_id', 'freeze_id', 'record_sha256', 'revision'))
    )


def _read_envelope(row, record, bound_total_matches):
    """Validate the frozen panel against independent anchors in the same archive record."""
    if row is None:
        return None, 'MISSING', 'NO_ARCHIVED_SHARP_MODEL'
    if not _record_matches(row, record):
        return None, 'MISSING', 'NO_VERIFIED_PREMATCH_FREEZE'
    if row.get('status') != 'AVAILABLE':
        return None, 'UNAVAILABLE', 'MODEL_ABSTAIN'
    payload = _object(record.get('payload'))
    if 'candidate_arms' not in payload:
        return None, 'MISSING', 'NO_FROZEN_CANDIDATE_ARMS'
    if _dimension(row, 'Q').get('status') != 'PASS':
        return None, 'UNAVAILABLE', 'NO_QUALIFIED_MODEL_FREEZE'

    envelope = payload['candidate_arms']
    if not isinstance(envelope, dict):
        return None, 'INVALID', 'INVALID_CANDIDATE_ARMS_ENVELOPE'
    if envelope.get('version') != VERSION:
        return None, 'INVALID', 'UNSUPPORTED_CANDIDATE_ARMS_VERSION'
    audit = _object(payload.get('execution_audit'))
    source = source_provenance(audit)
    if (audit.get('schema') != 'WCPP-SINGLE-MODEL-EXECUTION-AUDIT-1'
            or any(key not in envelope or type(envelope[key]) is not type(value) or envelope[key] != value
                   for key, value in source.items())):
        return None, 'INVALID', 'CANDIDATE_SOURCE_BINDING_MISMATCH'
    fixture = record['fixture']
    if (audit.get('fixture_sha256') != envelope.get('input_sha256')
            or any(envelope.get(key) != fixture[key] for key in ('match_id', 'cutoff_at', 'kickoff_at'))):
        return None, 'INVALID', 'CANDIDATE_FIXTURE_BINDING_MISMATCH'
    if envelope.get('status') == 'UNAVAILABLE':
        if digest(fixture) != envelope.get('input_sha256'):
            return None, 'INVALID', 'CANDIDATE_FIXTURE_BINDING_MISMATCH'
        return None, 'UNAVAILABLE', _reason(envelope.get('reason'), 'FROZEN_CANDIDATE_ARMS_UNAVAILABLE')
    if envelope.get('status') != 'AVAILABLE' or not isinstance(envelope.get('arms'), dict):
        return None, 'INVALID', 'INVALID_CANDIDATE_ARMS_ENVELOPE'

    try:
        matrix, expected_baseline = validate_candidate_baseline(payload, fixture, envelope)
    except ValueError as exc:
        return None, 'INVALID', _reason(str(exc), 'CANDIDATE_BASELINE_BINDING_MISMATCH')
    line = envelope.get('line')
    if (type(line) not in (int, float) or line != row.get('predicted_total_line')
            or not bound_total_matches(fixture, fixture, line)):
        return None, 'INVALID', 'CANDIDATE_TOTAL_QUOTE_BINDING_MISMATCH'
    baseline = {key: expected_baseline[key] for key in _PICK_FIELDS}
    if any(baseline[key] != row.get(f'predicted_{key}') for key in ('primary', 'top3', 'wdl', 'total_direction')):
        return None, 'INVALID', 'CANDIDATE_BASELINE_BINDING_MISMATCH'
    model = payload['model']
    kernel_hash = model.get('kernel_matrix_sha256')
    kernel_top3 = model.get('kernel_top3')
    quote = _object(row.get('model_total_quote'))
    return {
        'arms': envelope['arms'],
        'fixture': fixture,
        'matrix': matrix,
        'anchors': {
            **source, **{key: envelope[key] for key in ('input_sha256', 'matrix_hash', 'line')},
            'quote': {key: quote[key] for key in ('source_sha256', 'bookmaker', 'quoted_at', 'source_url') if key in quote},
        },
        'baseline': baseline,
        'total_objective': frozen_total_objective(model.get('full_win_total')),
        'wdl_probabilities': expected_baseline['wdl_probabilities'],
        'total_settlements': expected_baseline['total_settlements'],
        'kernel_hash': kernel_hash if kernel_hash == payload.get('kernel_matrix_sha256') else None,
        'kernel_top3': kernel_top3 if kernel_top3 == payload.get('kernel_top3') else None,
    }, 'AVAILABLE', None


def _arm(status, reason=None, picks=None):
    return {'status': status, 'reason': reason, 'picks': picks, 'metrics': {}}


def _bound_picks(name, data, picks, baseline, context):
    matrix_hash = context['anchors']['matrix_hash']
    if name == BASELINE_ARM:
        return picks == baseline
    if name == 'B_c2b_primary':
        return (
            picks['matrix_sha256'] == context['kernel_hash']
            and picks['top3'] == context['kernel_top3']
            and baseline['top3'][1:] == [score for score in picks['top3'] if score != baseline['primary']][:2]
            and all(picks[key] == baseline[key] for key in ('wdl', 'total_direction'))
        )
    if name == 'D_top3_concentrated':
        return (
            picks['matrix_sha256'] == matrix_hash
            and picks['top3'] == top_three_scores(context['matrix'])
            and all(picks[key] == baseline[key] for key in ('primary', 'wdl', 'total_direction'))
        )
    if name == DRAW_AWARE_ARM:
        expected_wdl, expected_applied = draw_aware_wdl(context['wdl_probabilities'], baseline['wdl'])
        settlements = data.get('total_settlements')
        expected_settlements = context['total_settlements']
        return (
            picks['matrix_sha256'] == matrix_hash
            and picks['wdl'] == expected_wdl
            and data.get('draw_override_applied') is expected_applied
            and data.get('matrix_basis') == 'C1'
            and _probabilities_match(data.get('wdl_probabilities'), context['wdl_probabilities'])
            and isinstance(settlements, dict) and settlements.keys() == expected_settlements.keys()
            and all(_probabilities_match(settlements[side], expected)
                    for side, expected in expected_settlements.items())
            and all(picks[key] == baseline[key] for key in ('primary', 'top3', 'total_direction'))
        )
    if name == TOP1_RERANK_ARM:
        profile = (data.get('signal_weight'), data.get('min_rerank_log_margin'), data.get('signal_tilt_cap'))
        # Validate the entire profile, excluding JSON booleans (True == 1, False == 0).
        if not all(type(v) in (int, float) for v in profile) or profile not in APPROVED_RERANK_PARAM_PROFILES:
            return False
        settlements = data.get('total_settlements')
        expected_settlements = context['total_settlements']
        if not (
            picks['matrix_sha256'] == matrix_hash
            and data.get('matrix_basis') == 'C1'
            and isinstance(picks['top3'], list) and len(picks['top3']) == 3
            and set(picks['top3']) == set(baseline['top3'])
            and picks['primary'] == picks['top3'][0]
            and picks['top3'][1:] == [s for s in baseline['top3'] if s != picks['primary']]
            and all(picks[key] == baseline[key] for key in ('wdl', 'total_direction'))
            and _probabilities_match(data.get('wdl_probabilities'), context['wdl_probabilities'])
            and isinstance(settlements, dict) and settlements.keys() == expected_settlements.keys()
            and all(_probabilities_match(settlements[side], expected)
                    for side, expected in expected_settlements.items())
            and isinstance(data.get('rerank_applied'), bool)
            and isinstance(data.get('changed_primary'), bool)
            and data['changed_primary'] == (picks['primary'] != baseline['primary'])
            and data['rerank_applied'] is data['changed_primary']
        ):
            return False
        if 'score_market_features' not in context:
            context['score_market_features'] = score_market_features(context['fixture'])
        try:
            replayed = rerank_top1_candidates(
                context['matrix'], baseline['top3'], context['score_market_features'],
                signal_weight=profile[0], min_rerank_log_margin=profile[1], signal_tilt_cap=profile[2],
            )
        except (KeyError, TypeError, ValueError, OverflowError):
            return False
        return (
            replayed.get('eligible') is True
            and replayed['primary'] == picks['primary']
            and replayed['top3'] == picks['top3']
            and replayed['rerank_applied'] is data['rerank_applied']
            and replayed['signals_used'] == data.get('signals_used')
            and replayed['candidate_scores'] == data.get('candidate_scores')
        )
    if name == TOP3_EXPANSION_ARM:
        settlements = data.get('total_settlements')
        expected_settlements = context['total_settlements']
        if not (
            data.get('matrix_basis') == TOP3_EXPANSION_MATRIX_BASIS
            and isinstance(picks['top3'], list) and len(picks['top3']) == 3
            and picks['primary'] == baseline['primary']
            and picks['top3'][0] == baseline['primary']
            and all(picks[key] == baseline[key] for key in ('wdl', 'total_direction'))
            and _probabilities_match(data.get('wdl_probabilities'), context['wdl_probabilities'])
            and isinstance(settlements, dict) and settlements.keys() == expected_settlements.keys()
            and all(_probabilities_match(settlements[side], expected)
                    for side, expected in expected_settlements.items())
            and isinstance(data.get('changed_alternates'), bool)
            and isinstance(data.get('added_scores'), list)
            and isinstance(data.get('removed_scores'), list)
            and data['changed_alternates'] == (set(picks['top3'][1:]) != set(baseline['top3'][1:]))
            and data['added_scores'] == [s for s in picks['top3'][1:] if s not in baseline['top3'][1:]]
            and data['removed_scores'] == [s for s in baseline['top3'][1:] if s not in picks['top3'][1:]]
        ):
            return False
        if 'score_market_features' not in context:
            context['score_market_features'] = score_market_features(context['fixture'])
        if 'market_features' not in context:
            context['market_features'] = market_features(context['fixture'])
        replay_baseline = dict(
            baseline,
            wdl_probabilities=context['wdl_probabilities'],
            total_settlements=context['total_settlements'],
        )
        try:
            replayed = expand_top3_matrix(
                context['matrix'],
                replay_baseline,
                context['score_market_features'],
                team_totals=context['market_features'].get('team_totals'),
                total_objective=context['total_objective'],
            )
        except (KeyError, TypeError, ValueError, OverflowError):
            return False
        return (
            replayed.get('eligible') is True
            and replayed['primary'] == picks['primary']
            and replayed['top3'] == picks['top3']
            and replayed['matrix_sha256'] == picks['matrix_sha256']
            and replayed['changed_alternates'] is data['changed_alternates']
            and replayed['added_scores'] == data['added_scores']
            and replayed['removed_scores'] == data['removed_scores']
            and replayed['signals_used'] == data.get('signals_used')
            and replayed['skipped_signals'] == data.get('skipped_signals')
            and replayed['total_goals_before_after'] == data.get('total_goals_before_after')
        )
    return False


def _feature_binding_reason(name, data, context):
    try:
        validate_candidate_feature_matrix(data, total_objective=context['total_objective'])
    except ValueError as exc:
        return _reason(str(exc), 'CANDIDATE_FEATURE_MATRIX_MISMATCH')
    evidence = _object(data.get('evidence'))
    if name == 'C_Elo':
        valid = validate_frozen_elo_evidence(context['fixture'], evidence)
    else:
        if 'market_features' not in context:
            context['market_features'] = market_features(context['fixture'])
        market = context['market_features'][_MARKET_FEATURES[name]]
        valid = (
            market['status'] == 'AVAILABLE'
            and evidence.get('quotes') == market['quotes']
            and evidence.get('source') == market['evidence']
        )
    return None if valid else 'CANDIDATE_FEATURE_EVIDENCE_MISMATCH'


def _read_arm(name, context, baseline):
    if name not in context['arms']:
        return _arm('MISSING', 'MISSING_FROZEN_ARM')
    data = _object(context['arms'][name])
    picks = {key: data.get(key) for key in _PICK_FIELDS}
    status = data.get('status')
    if status == 'UNAVAILABLE':
        if (any(picks[key] is not None for key in ('primary', 'wdl', 'total_direction', 'matrix_sha256'))
                or picks['top3'] not in (None, [])):
            return _arm('INVALID', 'INVALID_FROZEN_ARM')
        return _arm(status, _reason(data.get('reason'), 'FROZEN_ARM_UNAVAILABLE'))
    if (status not in ('AVAILABLE', 'FALLBACK')
            or not valid_top3(picks['top3'], primary=picks['primary'], matrix_shape=context['matrix'].shape)
            or picks['wdl'] not in _WDL or picks['total_direction'] not in _DIRECTIONS
            or type(picks['line']) not in (int, float) or picks['line'] != baseline['line']
            or not _matches(_SHA256, picks['matrix_sha256'])):
        return _arm('INVALID', 'INVALID_FROZEN_ARM')

    if status == 'FALLBACK':
        if name == BASELINE_ARM or data.get('fallback_arm') != BASELINE_ARM or picks != baseline:
            return _arm('INVALID', 'CANDIDATE_FALLBACK_MISMATCH')
    elif data.get('fallback_arm') is not None:
        return _arm('INVALID', 'CANDIDATE_ARM_BINDING_MISMATCH')
    elif name in _MARKET_FEATURES or name == 'C_Elo':
        if reason := _feature_binding_reason(name, data, context):
            return _arm('INVALID', reason)
    elif not _bound_picks(name, data, picks, baseline, context):
        return _arm('INVALID', 'CANDIDATE_ARM_BINDING_MISMATCH')
    direction_hash = baseline['matrix_sha256'] if name == 'B_c2b_primary' else picks['matrix_sha256']
    if data.get('direction_matrix_sha256') != direction_hash:
        return _arm('INVALID', 'CANDIDATE_ARM_BINDING_MISMATCH')
    return _arm(status, _reason(data.get('reason'), 'FROZEN_ARM_FALLBACK') if status == 'FALLBACK' else None, picks)


def _read_result(row):
    row = row or {}
    qualification = _dimension(row, 'R').get('status')
    result = {'state': 'PENDING', 'status': row.get('result_status', 'UNSETTLED'),
              'actual_score': None, 'actual_wdl': None, 'actual_total_goals': None}
    if qualification not in ('FAIL', 'PASS'):
        return result
    result['state'] = 'REJECTED'
    score, wdl, goals = (row.get(key) for key in ('actual_score', 'actual_wdl', 'actual_total_goals'))
    if qualification != 'PASS' or row.get('settled') is not True or not isinstance(score, str) or type(goals) is not int:
        return result
    try:
        home, away = parse_score(score)
    except ValueError:
        return result
    expected_wdl = 'home' if home > away else 'away' if home < away else 'draw'
    if goals == home + away and wdl == expected_wdl:
        result.update(state='SETTLED', actual_score=score, actual_wdl=wdl, actual_total_goals=goals)
    return result


def _settle_metrics(baseline, candidate, result, settle):
    actual_score, actual_wdl, goals = (result[key] for key in ('actual_score', 'actual_wdl', 'actual_total_goals'))
    hits = {
        'top1': (
            baseline['primary'] == actual_score,
            candidate['primary'] == actual_score,
            candidate['primary'] != baseline['primary'],
        ),
        'top3': (
            actual_score in baseline['top3'],
            actual_score in candidate['top3'],
            set(candidate['top3']) != set(baseline['top3']),
        ),
        'wdl': (
            baseline['wdl'] == actual_wdl,
            candidate['wdl'] == actual_wdl,
            candidate['wdl'] != baseline['wdl'],
        ),
    }
    metrics = {key: {'baseline_hit': a_hit, 'candidate_hit': arm_hit, 'changed': changed}
               for key, (a_hit, arm_hit, changed) in hits.items()}
    a_total, arm_total = (settle(goals, baseline['line'], picks['total_direction']) for picks in (baseline, candidate))
    metrics['asian_total'] = {
        'baseline_outcome': a_total,
        'candidate_outcome': arm_total,
        'baseline_hit': None if a_total == 'push' else a_total == 'win',
        'candidate_hit': None if arm_total == 'push' else arm_total == 'win',
        'changed': candidate['total_direction'] != baseline['total_direction'],
    }
    return metrics


def _review_match(match_id, row, batch_row, records, bound_total_matches, settle):
    row_fields = row or {}
    record = records.get(row_fields.get('record_sha256'), {})
    result = _read_result(row if row is not None else batch_row)
    verified = _record_matches(row_fields, record)
    alerts = _object(_object(record.get('payload')).get('match_alerts'))
    high_scoring = _object(alerts.get('high_scoring_alert'))
    level = high_scoring.get('level')
    hs_level = (
        level if verified and alerts.get('status') == high_scoring.get('status') == 'AVAILABLE'
        and isinstance(level, str) and level in _HS_LEVELS else 'unknown'
    )
    context, status, reason = _read_envelope(row, record, bound_total_matches)
    arms = {}
    if context is not None:
        baseline = context['baseline']
        arms[BASELINE_ARM] = _read_arm(BASELINE_ARM, context, baseline)
        if arms[BASELINE_ARM]['status'] != 'AVAILABLE':
            status, reason = 'INVALID', 'CANDIDATE_BASELINE_BINDING_MISMATCH'
        else:
            arms.update((name, _read_arm(name, context, baseline)) for name in ARM_IDS if name != BASELINE_ARM)
            if context['anchors']['forward_pairable'] and result['state'] == 'SETTLED':
                for arm in arms.values():
                    if arm['status'] == 'AVAILABLE':
                        arm['metrics'] = _settle_metrics(baseline, arm['picks'], result, settle)
    return {
        'match_id': match_id,
        'freeze_id': row_fields.get('freeze_id'),
        'record_sha256': row_fields.get('record_sha256'),
        'revision': row_fields.get('revision'),
        'model_status': row_fields.get('status', 'MISSING'),
        'qualified_model': verified and row_fields.get('status') == 'AVAILABLE'
        and _dimension(row_fields, 'Q').get('status') == 'PASS',
        'forward_pairable': status == 'AVAILABLE' and context['anchors']['forward_pairable'],
        'high_scoring_alert_level': hs_level,
        'status': status,
        'reason': reason,
        'anchors': context['anchors'] if status == 'AVAILABLE' else None,
        'result': result,
        'arms': arms if status == 'AVAILABLE' else {name: _arm(status, reason) for name in ARM_IDS},
    }


def _wilson(hits, count):
    if not count:
        return None
    rate = hits / count
    squared = _Z_95 ** 2
    scale = 1 + squared / count
    center = (rate + squared / (2 * count)) / scale
    half = _Z_95 * sqrt(rate * (1 - rate) / count + squared / (4 * count ** 2)) / scale
    return [round(max(0, center - half), 6), round(min(1, center + half), 6)]


def _paired_metric(pairs, metric, cohort_count, batch_count, rate):
    paired = [pair for pair in pairs if pair['baseline_hit'] is not None and pair['candidate_hit'] is not None]
    count = len(paired)
    changed_count = sum(1 for pair in paired if pair.get('changed'))
    baseline_hits = sum(pair['baseline_hit'] for pair in paired)
    candidate_hits = sum(pair['candidate_hit'] for pair in paired)
    gained_count = sum(pair['candidate_hit'] and not pair['baseline_hit'] for pair in paired)
    lost_count = sum(pair['baseline_hit'] and not pair['candidate_hit'] for pair in paired)
    stats = {
        'paired_count': count,
        'cohort_coverage': rate(count, cohort_count),
        'batch_coverage': rate(count, batch_count),
        'changed_count': changed_count,
        'changed_rate': rate(changed_count, count),
        'baseline_hits': baseline_hits,
        'baseline_rate': rate(baseline_hits, count),
        'baseline_wilson_95': _wilson(baseline_hits, count),
        'candidate_hits': candidate_hits,
        'candidate_rate': rate(candidate_hits, count),
        'candidate_wilson_95': _wilson(candidate_hits, count),
        'gained_count': gained_count,
        'lost_count': lost_count,
        'net_gain': gained_count - lost_count if count else None,
        'rate_delta': rate(gained_count - lost_count, count),
    }
    if metric == 'asian_total':
        stats['quote_settled_count'] = len(pairs)
        stats['push_count'] = len(pairs) - count
        for side in ('baseline', 'candidate'):
            outcomes = Counter(pair[f'{side}_outcome'] for pair in pairs)
            stats[f'{side}_outcomes'] = {key: outcomes[key] for key in _OUTCOMES}
    return stats


def _arm_summary(matches, name, batch_count, rate):
    arms = [match['arms'][name] for match in matches]
    statuses = Counter(arm['status'] for arm in arms)
    results = Counter((arm['status'], match['result']['state']) for arm, match in zip(arms, matches))
    forward_count = sum(match['forward_pairable'] and arm['status'] == 'AVAILABLE' for arm, match in zip(arms, matches))
    changed_primary_count = sum(
        1 for match in matches
        if match['arms'][name]['status'] == 'AVAILABLE'
        and match['arms'][BASELINE_ARM]['status'] == 'AVAILABLE'
        and match['arms'][name]['picks']['primary'] != match['arms'][BASELINE_ARM]['picks']['primary']
    )
    changed_primary_settled_count = sum(
        1 for match in matches
        if match['arms'][name]['status'] == 'AVAILABLE'
        and match['arms'][BASELINE_ARM]['status'] == 'AVAILABLE'
        and match['forward_pairable']
        and match['result']['state'] == 'SETTLED'
        and match['arms'][name]['picks']['primary'] != match['arms'][BASELINE_ARM]['picks']['primary']
    )
    changed_alternates_count = sum(
        1 for match in matches
        if match['arms'][name]['status'] == 'AVAILABLE'
        and match['arms'][BASELINE_ARM]['status'] == 'AVAILABLE'
        and set(match['arms'][name]['picks']['top3']) != set(match['arms'][BASELINE_ARM]['picks']['top3'])
    )
    changed_alternates_settled_count = sum(
        1 for match in matches
        if match['arms'][name]['status'] == 'AVAILABLE'
        and match['arms'][BASELINE_ARM]['status'] == 'AVAILABLE'
        and match['forward_pairable']
        and match['result']['state'] == 'SETTLED'
        and set(match['arms'][name]['picks']['top3']) != set(match['arms'][BASELINE_ARM]['picks']['top3'])
    )
    changed_wdl_count = sum(
        1 for match in matches
        if match['arms'][name]['status'] == 'AVAILABLE'
        and match['arms'][BASELINE_ARM]['status'] == 'AVAILABLE'
        and match['arms'][name]['picks']['wdl'] != match['arms'][BASELINE_ARM]['picks']['wdl']
    )
    changed_wdl_settled_count = sum(
        1 for match in matches
        if match['arms'][name]['status'] == 'AVAILABLE'
        and match['arms'][BASELINE_ARM]['status'] == 'AVAILABLE'
        and match['forward_pairable']
        and match['result']['state'] == 'SETTLED'
        and match['arms'][name]['picks']['wdl'] != match['arms'][BASELINE_ARM]['picks']['wdl']
    )
    changed_total_count = sum(
        1 for match in matches
        if match['arms'][name]['status'] == 'AVAILABLE'
        and match['arms'][BASELINE_ARM]['status'] == 'AVAILABLE'
        and match['arms'][name]['picks']['total_direction'] != match['arms'][BASELINE_ARM]['picks']['total_direction']
    )
    changed_total_settled_count = sum(
        1 for match in matches
        if match['arms'][name]['status'] == 'AVAILABLE'
        and match['arms'][BASELINE_ARM]['status'] == 'AVAILABLE'
        and match['forward_pairable']
        and match['result']['state'] == 'SETTLED'
        and match['arms'][name]['picks']['total_direction'] != match['arms'][BASELINE_ARM]['picks']['total_direction']
    )
    changed_any_count = sum(
        1 for match in matches
        if match['arms'][name]['status'] == 'AVAILABLE'
        and match['arms'][BASELINE_ARM]['status'] == 'AVAILABLE'
        and (
            match['arms'][name]['picks']['primary'] != match['arms'][BASELINE_ARM]['picks']['primary']
            or set(match['arms'][name]['picks']['top3']) != set(match['arms'][BASELINE_ARM]['picks']['top3'])
            or match['arms'][name]['picks']['wdl'] != match['arms'][BASELINE_ARM]['picks']['wdl']
            or match['arms'][name]['picks']['total_direction'] != match['arms'][BASELINE_ARM]['picks']['total_direction']
        )
    )
    return {
        'lifecycle_status': 'RETIRED' if name in RETIRED_SHADOW_ARMS else 'ACTIVE',
        **{f'{key.lower()}_count': statuses[key] for key in _STATUSES},
        'available_cohort_coverage': rate(statuses['AVAILABLE'], len(matches)),
        'available_batch_coverage': rate(statuses['AVAILABLE'], batch_count),
        'changed_count': changed_any_count,
        'changed_rate': rate(changed_any_count, statuses['AVAILABLE']),
        'changed_top1_count': changed_primary_count,
        'changed_top1_rate': rate(changed_primary_count, statuses['AVAILABLE']),
        'changed_primary_count': changed_primary_count,
        'changed_primary_settled_count': changed_primary_settled_count,
        'changed_primary_rate': rate(changed_primary_count, statuses['AVAILABLE']),
        'changed_top3_set_count': changed_alternates_count,
        'changed_top3_set_rate': rate(changed_alternates_count, statuses['AVAILABLE']),
        'changed_alternates_count': changed_alternates_count,
        'changed_alternates_settled_count': changed_alternates_settled_count,
        'changed_alternates_rate': rate(changed_alternates_count, statuses['AVAILABLE']),
        'changed_wdl_count': changed_wdl_count,
        'changed_wdl_settled_count': changed_wdl_settled_count,
        'changed_wdl_rate': rate(changed_wdl_count, statuses['AVAILABLE']),
        'changed_total_count': changed_total_count,
        'changed_total_settled_count': changed_total_settled_count,
        'changed_total_rate': rate(changed_total_count, statuses['AVAILABLE']),
        'forward_pairable_count': forward_count,
        'source_blocked_count': statuses['AVAILABLE'] - forward_count,
        'settled_count': results['AVAILABLE', 'SETTLED'],
        'pending_count': results['AVAILABLE', 'PENDING'],
        'rejected_result_count': results['AVAILABLE', 'REJECTED'],
        'fallback_settled_count': results['FALLBACK', 'SETTLED'],
        'fallback_pending_count': results['FALLBACK', 'PENDING'],
        'fallback_rejected_result_count': results['FALLBACK', 'REJECTED'],
        'reason_counts': dict(sorted(Counter(arm['reason'] for arm in arms if arm['reason']).items())),
        'metrics': {
            metric: _paired_metric([arm['metrics'][metric] for arm in arms if metric in arm['metrics']],
                                   metric, len(matches), batch_count, rate)
            for metric in _METRICS
        },
    }


def _cohort_summary(matches, batch_count, rate):
    results = Counter(match['result']['state'] for match in matches)
    return {
        'match_count': len(matches),
        'batch_coverage': rate(len(matches), batch_count),
        'qualified_model_count': sum(match['qualified_model'] for match in matches),
        'bound_candidate_count': sum(match['status'] == 'AVAILABLE' for match in matches),
        'forward_pairable_count': sum(match['forward_pairable'] for match in matches),
        'missing_model_count': sum(match['model_status'] == 'MISSING' for match in matches),
        'abstain_count': sum(match['model_status'] == 'ABSTAIN' for match in matches),
        'settled_count': results['SETTLED'],
        'pending_count': results['PENDING'],
        'rejected_result_count': results['REJECTED'],
        'arms': {name: _arm_summary(matches, name, batch_count, rate) for name in ARM_IDS},
    }


def review_candidate_arms(model_rows, records, *, batch_rows=None):
    """Use the formal model ledger's revision choice and preexisting result certification."""
    from .freeze_archive_review import _bound_total_matches, _safe_rate, settle_asian_total

    model_by_id = {row['match_id']: row for row in model_rows}
    population = dict.fromkeys(model_by_id) if batch_rows is None else batch_rows
    matches = [_review_match(mid, model_by_id.get(mid), population[mid], records, _bound_total_matches, settle_asian_total)
               for mid in sorted(population)]
    groups = {key: [] for key in _COHORTS}
    groups['full_batch'] = matches
    for match in matches:
        groups[_HS_LEVELS.get(match['high_scoring_alert_level'], 'unknown')].append(match)
    return {
        'version': VERSION,
        'baseline_arm': BASELINE_ARM,
        'batch_count': len(matches),
        'confidence_interval': {'method': 'Wilson', 'level': 0.95},
        'cohorts': {key: _cohort_summary(group, len(matches), _safe_rate) for key, group in groups.items()},
        'matches': matches,
    }


def _markdown_rate(stats, field, fmt_pct):
    count = stats['paired_count']
    interval = stats[f'{field}_wilson_95']
    ci_text = '' if interval is None else f" [{fmt_pct(interval[0])}–{fmt_pct(interval[1])}]"
    return f"{stats[f'{field}_hits']}/{count}（{fmt_pct(stats[f'{field}_rate'])}）{ci_text}"


def _is_retired(name, arm):
    if isinstance(arm, dict) and 'lifecycle_status' in arm:
        return arm['lifecycle_status'] == 'RETIRED'
    return name in RETIRED_SHADOW_ARMS


def _ordered_arm_items(arms):
    """Order ACTIVE arms first (preserving ARM_IDS order), followed by RETIRED arms."""
    return sorted(arms.items(), key=lambda pair: 1 if _is_retired(pair[0], pair[1]) else 0)


def _arm_label(name, arm):
    return f'`{name}`（已退役）' if _is_retired(name, arm) else f'`{name}`'


def candidate_arms_markdown(section, fmt_pct):
    """Render batch coverage and same-match rates for genuinely available arms."""
    if not section['batch_count']:
        return []
    cohorts = section['cohorts']
    lines = [
        '',
        '### 首次模型冻结候选臂同场复盘',
        '',
        '同场对照取首次通过赛前冻结及报价核验的 Sharp 模型，使用同一份认证的 90 分钟赛果。'
        '命中率和 Wilson 95% 区间使用来源版本核验通过的原生可用臂。'
        '实盘大小球全赢率以配对的非走盘场次为分母，半赢保留在分母内。'
        '活跃臂（`ACTIVE`）排在前列，已证伪退役臂标注`（已退役）`并保留完整审计统计。',
        '',
        '| 分组 | 场次 / 已结算 / 待结算 / 赛果未通过 | 首次合格模型 / 已绑定候选 / 前向可配对 | 缺模型 / 模型弃权 |',
        '| --- | --- | --- | --- |',
    ]
    for key, label in _COHORTS.items():
        stats = cohorts[key]
        lines.append(
            f"| {label} | {stats['match_count']} / {stats['settled_count']} / {stats['pending_count']} "
            f"/ {stats['rejected_result_count']} | {stats['qualified_model_count']} / {stats['bound_candidate_count']} "
            f"/ {stats['forward_pairable_count']} | {stats['missing_model_count']} / {stats['abstain_count']} |"
        )
    groups = [key for key in ('full_batch', 'low_mid') if cohorts[key]['match_count']]
    lines.extend([
        '',
        '| 分组 | 冻结臂 | 可用 / 回退 / 不可用 / 缺失 / 无效 | 可用中已结算 / 待结算 / 赛果未通过 | 回退中已结算 / 待结算 / 赛果未通过 |',
        '| --- | --- | --- | --- | --- |',
    ])
    for key in groups:
        for name, arm in _ordered_arm_items(cohorts[key]['arms']):
            status_counts = ' / '.join(str(arm[f'{status.lower()}_count']) for status in _STATUSES)
            lines.append(
                f"| {_COHORTS[key]} | {_arm_label(name, arm)} | {status_counts} | {arm['settled_count']} / {arm['pending_count']} "
                f"/ {arm['rejected_result_count']} | {arm['fallback_settled_count']} / {arm['fallback_pending_count']} "
                f"/ {arm['fallback_rejected_result_count']} |"
            )
    lines.extend([
        '',
        '| 分组 | 冻结臂 | 有效覆盖率（分组 / 全批） | 总改单（场次 / 率） | Top1 改单 | Top3 集合改单 | 胜平负改单 |',
        '| --- | --- | --- | --- | --- | --- | --- |',
    ])
    for key in groups:
        group = cohorts[key]
        for name, arm in _ordered_arm_items(group['arms']):
            avail = arm['available_count']
            cov = (
                f"{avail}/{group['match_count']}（{fmt_pct(arm['available_cohort_coverage'])}） / "
                f"{avail}/{section['batch_count']}（{fmt_pct(arm['available_batch_coverage'])}）"
            )
            any_chg = f"{arm['changed_count']}/{avail}（{fmt_pct(arm['changed_rate'])}）"
            top1_chg = f"{arm['changed_top1_count']}/{avail}（{fmt_pct(arm['changed_top1_rate'])}）"
            top3_chg = f"{arm['changed_top3_set_count']}/{avail}（{fmt_pct(arm['changed_top3_set_rate'])}）"
            wdl_chg = f"{arm['changed_wdl_count']}/{avail}（{fmt_pct(arm['changed_wdl_rate'])}）"
            lines.append(
                f"| {_COHORTS[key]} | {_arm_label(name, arm)} | {cov} | {any_chg} | {top1_chg} | {top3_chg} | {wdl_chg} |"
            )
    if not any(arm['metrics']['top1']['paired_count'] for arm in cohorts['full_batch']['arms'].values()):
        return [*lines, '', '候选同场结算证据待累积。']
    lines.extend([
        '',
        '| 分组 | 冻结臂 | 指标 | 配对覆盖（分组 / 全批） | 改单（场次 / 率） | A 命中与区间 | 候选命中与区间 | 改对 / 改错 / 净增 |',
        '| --- | --- | --- | --- | --- | --- | --- | --- |',
    ])
    for key in groups:
        group = cohorts[key]
        for name, arm in _ordered_arm_items(group['arms']):
            metrics = _METRICS if key == 'full_batch' else ('top1', 'top3')
            for metric in metrics:
                stats = arm['metrics'][metric]
                count = stats['paired_count']
                cohort_coverage, batch_coverage = (fmt_pct(stats[f'{scope}_coverage']) for scope in ('cohort', 'batch'))
                coverage = f"{count}/{group['match_count']}（{cohort_coverage}） / {count}/{section['batch_count']}（{batch_coverage}）"
                if metric == 'asian_total' and stats['push_count']:
                    coverage += f"（走盘 {stats['push_count']}）"
                changed_cell = f"{stats['changed_count']}/{count}（{fmt_pct(stats['changed_rate'])}）"
                net = '待累积' if stats['net_gain'] is None else f"{stats['net_gain']:+d}"
                lines.append(
                    f"| {_COHORTS[key]} | {_arm_label(name, arm)} | {_METRICS[metric]} | {coverage} "
                    f"| {changed_cell} | {_markdown_rate(stats, 'baseline', fmt_pct)} | {_markdown_rate(stats, 'candidate', fmt_pct)} "
                    f"| {stats['gained_count']} / {stats['lost_count']} / {net} |"
                )
    lines.extend([
        '',
        '| 全批实盘配对 | 有效结算 / 非走盘 | A（全赢 / 半赢 / 走盘 / 半输 / 全输） | 候选（同序） |',
        '| --- | --- | --- | --- |',
    ])
    for name, arm in _ordered_arm_items(cohorts['full_batch']['arms']):
        totals = arm['metrics']['asian_total']
        base, candidate = (
            ' / '.join(str(totals[f'{side}_outcomes'][outcome]) for outcome in _OUTCOMES)
            for side in ('baseline', 'candidate')
        )
        lines.append(f"| {_arm_label(name, arm)} | {totals['quote_settled_count']} / {totals['paired_count']} | {base} | {candidate} |")
    return lines
