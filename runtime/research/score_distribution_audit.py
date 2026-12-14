"""Read-only score-path diagnostics, with no forced increase in forecast goals.

A joint mode below a mean is a distribution property, not evidence of bias.
A manual score's probability is its mass in the referenced model, never a
calibrated probability for the independent comprehensive judgement.
"""
import re
from datetime import datetime
import json
from pathlib import Path
import numpy as np
try:
    from .team_goal_analysis import summarize_prediction
    from .selected_three_ledger import ordered_selections, prematch_window, reference_identity, selection_batch_id
except ImportError:
    from team_goal_analysis import summarize_prediction
    from selected_three_ledger import ordered_selections, prematch_window, reference_identity, selection_batch_id

VERSION = 'WCPP-SCORE-DISTRIBUTION-AUDIT-0.3'
DECISION_POLICY = 'WCPP-COMPREHENSIVE-REPAIR-1'
PAIR_DIAGNOSTIC_VERSION = 'WCPP-CURRENT-TEST-DISAGREEMENT-0.1'
RESEARCH_SCOPE = 'candidate_research'
SINGLE_MODEL_TRACK = 'sharp-consensus-kernel'
LEGACY_ARCHIVE_TAG = 'archive/pre-single-model-cleanup'


def parse_score(value):
    if isinstance(value, str) and re.fullmatch(r'\d+-\d+', value):
        return tuple(map(int, value.split('-')))
    if (isinstance(value, (list, tuple)) and len(value) == 2
            and all(type(x) is int and x >= 0 for x in value)):
        return tuple(value)
    raise ValueError('nonnegative integer home-away score required')


def _score_view(matrix, score):
    h, a = parse_score(score)
    if h >= matrix.shape[0] or a >= matrix.shape[1]:
        return {'score': f'{h}-{a}', 'status': 'OUTSIDE_MATRIX_SUPPORT'}
    p = float(matrix[h, a]); peak = float(matrix.max())
    return {'score': f'{h}-{a}', 'status': 'IN_MATRIX', 'model_probability': p,
            'probability_rank': int(np.sum(matrix > p)) + 1,
            'ties_at_probability': int(np.sum(matrix == p)),
            'relative_probability_to_joint_mode': p / peak,
            'probability_scope': 'REFERENCED_MODEL_NOT_COMPREHENSIVE_CALIBRATION'}


def _best(matrix, totals, predicate):
    mask = predicate(totals)
    if not mask.any() or float(matrix[mask].max()) <= 0:
        return None
    flat = int(np.argmax(np.where(mask, matrix, -1)))
    return _score_view(matrix, (flat // matrix.shape[1], flat % matrix.shape[1]))


def audit_prediction(prediction, comprehensive_primary=None):
    summary = summarize_prediction(prediction)
    if summary['status'] != 'AVAILABLE':
        return {'version': VERSION, 'status': 'UNAVAILABLE',
                'reason': summary['reason'], 'numeric_output_modified': False}
    matrix = np.asarray(prediction['matrix'], dtype=float)
    totals = np.add.outer(np.arange(matrix.shape[0]), np.arange(matrix.shape[1]))
    probabilities = np.bincount(totals.ravel(), weights=matrix.ravel(),
                                minlength=sum(matrix.shape) - 1)
    flat = int(np.argmax(matrix)); joint = (flat // matrix.shape[1], flat % matrix.shape[1])
    mean = summary['home']['mean'] + summary['away']['mean']
    total_mode = int(np.argmax(probabilities))
    flags = []
    if sum(joint) < mean:
        flags.append('JOINT_MODE_BELOW_MEAN_IS_NOT_BY_ITSELF_A_CALIBRATION_ERROR')
    if sum(joint) <= 2 and float(probabilities[3:].sum()) > .5:
        flags.append('LOW_JOINT_MODE_WITH_MAJORITY_MASS_AT_THREE_PLUS')
    result = {'version': VERSION, 'status': 'AVAILABLE',
              'matrix_sha256': summary['source_matrix_sha256'],
              'numeric_output_modified': False, 'primary_reordered': False,
              'total_probabilities': probabilities.tolist(), 'total_mean': mean,
              'total_mode': total_mode, 'joint_mode': f'{joint[0]}-{joint[1]}',
              'joint_mode_total': sum(joint),
              'joint_mode_total_minus_mean': sum(joint) - mean,
              'p_total_le_2': float(probabilities[:3].sum()),
              'p_total_ge_3': float(probabilities[3:].sum()),
              'p_total_ge_4': float(probabilities[4:].sum()),
              'p_home_zero': summary['home']['p0'], 'p_away_zero': summary['away']['p0'],
              'comparison_candidates_not_recommendations': {
                  'joint_mode': _score_view(matrix, joint),
                  'best_at_total_mode': _best(matrix, totals, lambda x: x == total_mode),
                  'best_three_plus': _best(matrix, totals, lambda x: x >= 3),
                  'best_four_plus': _best(matrix, totals, lambda x: x >= 4)},
              'flags': flags, 'comprehensive_selection': {'status': 'NOT_PROVIDED'}}
    train_end = prediction.get('training_data_cutoff')
    fixture = prediction.get('input', {})
    result['history_freshness'] = {
        'training_match_cutoff': train_end,
        'days_from_training_to_fixture': (datetime.fromisoformat(fixture['kickoff_at'][:10])
             - datetime.fromisoformat(train_end[:10])).days if train_end and fixture.get('kickoff_at') else None,
        'latest_available_matches_included': 'NOT_VERIFIED_BY_THIS_DIAGNOSTIC',
        'notice': 'Age alone does not establish missing matches; check verified current schedules.'}
    if comprehensive_primary is not None:
        selected = parse_score(comprehensive_primary); view = _score_view(matrix, selected)
        view.update(total_minus_mean=sum(selected)-mean,
                    home_change_from_joint_mode=selected[0]-joint[0],
                    away_change_from_joint_mode=selected[1]-joint[1],
                    total_change_from_joint_mode=sum(selected)-sum(joint),
                    zero_sides=[side for side, value in zip(('home','away'),selected) if value == 0])
        for side, index in [('home',0),('away',1)]:
            if selected[index] == 0:
                marginal = summary[side]['marginal']
                view[side+'_zero_comparison'] = {
                    'p0': marginal[0], 'p1': marginal[1] if len(marginal)>1 else 0.,
                    'p_ge_2': summary[side]['p_ge_2']}
        result['comprehensive_selection'] = view
    return result


def pair_disagreement(bundle):
    """Compare genuine current/test matrices without changing either forecast.

    Jensen-Shannon divergence is a descriptive difference between the two saved
    distributions.  It is not evidence independence, causal confidence, model
    quality, or permission to choose whichever Primary later wins.
    """
    if not isinstance(bundle, dict):
        raise ValueError('current/test bundle required')
    matrices = {}
    summaries = {}
    primary = {}
    for key in ('current_model', 'test_model'):
        prediction = bundle.get(key)
        if not isinstance(prediction, dict):
            raise ValueError('both current and test predictions are required')
        summary = summarize_prediction(prediction)
        summaries[key] = summary
        if summary['status'] != 'AVAILABLE':
            return {
                'version': PAIR_DIAGNOSTIC_VERSION,
                'status': 'NOT_READY',
                'reason': f'{key}:{summary["reason"]}',
                'changes_primary': False,
                'formal_kpi_eligible': False,
            }
        matrices[key] = np.asarray(prediction['matrix'], dtype=float)
        primary[key] = '-'.join(map(str, parse_score(prediction['primary'])))
    shapes = {matrix.shape for matrix in matrices.values()}
    if len(shapes) != 1:
        raise ValueError('current/test matrices require identical score support')
    stack = np.stack([matrices['current_model'], matrices['test_model']])
    average = stack.mean(axis=0)
    divergence = 0.0
    for matrix in stack:
        mask = matrix > 0
        divergence += float(np.sum(matrix[mask] * np.log(matrix[mask] / average[mask]))) / len(stack)
    return {
        'version': PAIR_DIAGNOSTIC_VERSION,
        'status': 'READY',
        'matrix_shape': list(stack.shape[1:]),
        'matrix_sha256': {key: summaries[key]['source_matrix_sha256'] for key in summaries},
        'primary_scores': primary,
        'primary_disagreement': len(set(primary.values())) > 1,
        'jensen_shannon_nats': max(0.0, divergence),
        'changes_primary': False,
        'formal_kpi_eligible': False,
        'is_calibrated_confidence': False,
        'independent_evidence_count': None,
        'interpretation': 'Distribution disagreement diagnostic only; never best-of-two selection evidence.',
    }


def attach_pair(bundle):
    audits = {k: audit_prediction(bundle[k]) for k in ('current_model','test_model')}
    disagreement = pair_disagreement(bundle)
    for k, value in audits.items():
        bundle[k]['score_distribution_audit'] = value
    bundle['current_test_disagreement'] = disagreement
    return bundle


def _referenced_models(reference_payload):
    """Return mapping of model name -> prediction dict for single-model or legacy pair payloads."""
    if not isinstance(reference_payload, dict):
        raise ValueError('referenced model payload must be an object')
    if 'current_model' in reference_payload or 'test_model' in reference_payload:
        return {k: reference_payload[k] for k in ('current_model', 'test_model')}
    if 'matrix' in reference_payload or 'status' in reference_payload:
        return {'sharp_consensus_kernel': reference_payload}
    if isinstance(reference_payload.get('model'), dict):
        return {'sharp_consensus_kernel': reference_payload['model']}
    raise ValueError(
        f'single-model prediction required; legacy dual-model replay lives in git tag {LEGACY_ARCHIVE_TAG}'
    )


def comprehensive_audit(payload, pair):
    """Check documented comparisons; completeness is not validation of judgement."""
    primary = payload.get('primary')
    if primary is None:
        return {'version': VERSION, 'status': 'ABSTAIN', 'top3_ready': False,
                'missing_comparisons': [], 'reason': 'NO_COMPREHENSIVE_PRIMARY'}
    score = parse_score(primary)
    models = _referenced_models(pair)
    audits = {k: audit_prediction(v, primary) for k, v in models.items()}
    available = [a for a in audits.values() if a['status']=='AVAILABLE']
    if not available:
        return {'version': VERSION, 'status':'UNAVAILABLE', 'top3_ready': False,
                'models':audits,'missing_comparisons':['NO_REFERENCED_SCORE_MATRIX']}
    details = payload.get('selection_evidence', {})
    if not isinstance(details, dict) or not isinstance(details.get('zero_vs_one', {}), dict):
        raise ValueError('selection_evidence and zero_vs_one must be objects')
    compared = {parse_score(x) for x in details.get('compared_scores', [])}
    missing = []
    if score not in compared or len(compared) < 2:
        missing.append('AT_LEAST_TWO_EXPLICIT_SCORE_CANDIDATES_INCLUDING_PRIMARY')
    for side,index in [('home',0),('away',1)]:
        if score[index] == 0:
            entry = details.get('zero_vs_one', {}).get(side, {})
            if not isinstance(entry,dict) or not str(entry.get('reason','')).strip() or not str(entry.get('counterevidence','')).strip():
                missing.append(side.upper()+'_ZERO_VS_ONE_SUPPORT_AND_COUNTEREVIDENCE')
    if any('LOW_JOINT_MODE_WITH_MAJORITY_MASS_AT_THREE_PLUS' in a['flags'] for a in available):
        if not any(sum(s)>=3 for s in compared) or not str(details.get('three_plus_path','')).strip():
            missing.append('THREE_PLUS_CANDIDATE_AND_PATH_WHEN_MAJORITY_MASS_IS_HIGHER')
    if payload.get('total_direction') in ['大','小'] and not str(details.get('total_reason','')).strip():
        missing.append('ACTUAL_LINE_DIRECTION_REASON_INDEPENDENT_OF_POINT_SCORE')
    if any(a['comprehensive_selection']['status']!='IN_MATRIX' for a in available):
        missing.append('PRIMARY_OUTSIDE_REFERENCED_MATRIX_SUPPORT')
    directions={}
    for name in audits:
        if audits[name]['status']!='AVAILABLE':continue
        m=np.asarray(models[name]['matrix'],float);h,a=np.indices(m.shape)
        probabilities=dict(zip(('主胜','平局','客胜'),
            map(float,(m[h>a].sum(),m[h==a].sum(),m[h<a].sum()))))
        chosen=payload.get('wdl')
        directions[name]={'model_direction':max(probabilities,key=probabilities.get),
                          'model_probabilities':probabilities,
                          'comprehensive_direction':chosen,
                          'selected_direction_model_probability':probabilities.get(chosen)}
    unsupported_direction=(payload.get('wdl') in ('主胜','平局','客胜') and directions
        and payload['wdl'] not in {v['model_direction'] for v in directions.values()})
    policy=payload.get('decision_policy_version')
    policy_checks=[]
    if policy not in (None,DECISION_POLICY):raise ValueError('unknown comprehensive decision policy')
    if policy==DECISION_POLICY:
        for name,required in [('wdl_evidence',bool(unsupported_direction)),
                              ('total_evidence',payload.get('total_direction') in ('大','小'))]:
            entry=details.get(name,{})
            if required and (not isinstance(entry,dict) or any(
                    not isinstance(entry.get(k),str) or not entry[k].strip()
                    for k in ('reason','counterevidence'))):
                policy_checks.append(name.upper()+'_SUPPORT_AND_COUNTEREVIDENCE')
        # This records manual discretion, without inventing learned weights or
        # automatically substituting a model direction for the user's judgement.
        if payload.get('override_validation_status')!='UNVALIDATED_MANUAL_RESEARCH':
            policy_checks.append('EXPLICIT_UNVALIDATED_MANUAL_OVERRIDE_STATUS')
        missing.extend(policy_checks)
    return {'version': VERSION, 'status':'NEEDS_COMPARISON' if missing else 'COMPARISONS_DOCUMENTED',
            'top3_ready':not missing,'models':audits,'missing_comparisons':missing,
            'decision_policy_version':policy,'independent_wdl_comparison':directions,
            'direction_disagrees_with_all_referenced_models':bool(unsupported_direction),
            'point_score_does_not_determine_wdl':True,
            'completeness_is_not_accuracy_evidence':True,
            'numeric_output_modified':False,'primary_reordered':False}


def _aware(value):
    result = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if result.tzinfo is None:
        raise ValueError('timezone required in referenced freeze')
    return result


_TOP3_ABSTAIN_MARKERS = frozenset({
    '观望', '弃权', '不推', '不推荐', '放弃', '跳过', '无', '空', '暂不推荐',
    'abstain', 'observe', 'pass', 'none', 'null', 'skip', 'no_bet', 'nobet',
    'no_pick', 'nopick', 'hold', 'wait', 'watch', 'n/a', 'na', '-', '',
})


def _is_top3_abstain(value):
    if value is None:
        return True
    return isinstance(value, str) and value.strip().casefold() in _TOP3_ABSTAIN_MARKERS


def canonical_score(value, *, context='score'):
    if isinstance(value, str) and re.fullmatch(r'\s*\d+\s*-\s*\d+\s*', value):
        h, a = (int(p.strip()) for p in value.split('-', 1))
        return f'{h}-{a}'
    if (isinstance(value, (list, tuple)) and len(value) == 2
            and all(type(x) is int and x >= 0 for x in value)):
        return f'{value[0]}-{value[1]}'
    raise ValueError(f'invalid score value in {context}: {value!r}')


def _raw_top3_equal(left, right):
    if _is_top3_abstain(left) and _is_top3_abstain(right):
        return True
    if isinstance(left, (list, tuple)) and isinstance(right, (list, tuple)):
        l_clean = [None if _is_top3_abstain(x) else str(x).strip() for x in left]
        r_clean = [None if _is_top3_abstain(x) else str(x).strip() for x in right]
        return l_clean == r_clean
    return left == right


def extract_explicit_top3(container, *, context='payload'):
    """Read explicit displayed top3 or legacy displayed_top3 alias from a single container."""
    if not isinstance(container, dict):
        return False, None
    has_top3 = 'top3' in container
    has_disp = 'displayed_top3' in container
    if has_top3 and has_disp:
        if not _raw_top3_equal(container['top3'], container['displayed_top3']):
            raise ValueError(f'conflicting top3 and displayed_top3 in {context}')
        return True, container['top3']
    if has_top3:
        return True, container['top3']
    if has_disp:
        return True, container['displayed_top3']
    return False, None


def normalize_and_validate_top3(raw_top3, *, primary=None, context='payload'):
    """Validate and normalize a displayed top3 score list against business invariants.

    Explicit null / abstain / empty list clears top3 without error.
    Any non-empty displayed top3 MUST be a list/tuple of exactly 3 mutually distinct valid
    scores and MUST include primary when primary is present (guaranteeing top1_hit => top3_hit).
    """
    if _is_top3_abstain(raw_top3):
        return []
    if not isinstance(raw_top3, (list, tuple)):
        raise ValueError(f'{context} top3 must be a list of scores or abstain/null')
    if len(raw_top3) > 3:
        raise ValueError(f'{context} top3 must contain at most three entries')
    if not raw_top3:
        return []
    if all(_is_top3_abstain(item) for item in raw_top3):
        return []
    if any(_is_top3_abstain(item) for item in raw_top3):
        raise ValueError(f'{context} top3 cannot mix scores with abstain/null entries')
    scores = [canonical_score(item, context=f'{context}.top3') for item in raw_top3]
    if len(scores) != 3:
        raise ValueError(f'{context} top3 must contain exactly three distinct scores')
    if len(set(scores)) != 3:
        raise ValueError(f'{context} top3 scores must be mutually distinct')
    if primary is not None and primary not in scores:
        raise ValueError(f'{context} top3 must include primary score {primary}')
    return scores


def resolve_authoritative_primary(payload):
    """Read the displayed primary independently of the backup-score list."""
    if not isinstance(payload, dict):
        return None
    displayed = payload.get('displayed_output')
    if displayed is not None and not isinstance(displayed, dict):
        raise ValueError('displayed_output must be a mapping')
    raw = (payload if displayed is None else displayed).get('primary')
    context = 'payload.primary' if displayed is None else 'displayed_output.primary'
    return None if _is_top3_abstain(raw) else canonical_score(raw, context=context)


def resolve_authoritative_score_picks(payload):
    """Single authoritative score-pick reader shared by freeze validation and post-match review.

    Priority:
      1. Explicit ``payload['displayed_output']`` (written by TOP3/comprehensive resolution;
         never falls back to underlying ``model_output`` or stale flat legacy keys).
      2. Flat record explicit displayed fields (``top3`` / legacy alias ``displayed_top3``);
         if both exist and disagree, raises ValueError rather than letting stale fields shadow.
      3. Underlying model ``decoupled_top3`` ONLY when neither ``top3`` nor ``displayed_top3``
         key is present in the flat payload.
    """
    if not isinstance(payload, dict):
        return {'primary': None, 'top3': [], 'consensus_top3': []}

    primary = resolve_authoritative_primary(payload)
    if 'displayed_output' in payload and payload['displayed_output'] is not None:
        displayed = payload['displayed_output']
        top3_present, raw_top3 = extract_explicit_top3(displayed, context='displayed_output')
        top3 = normalize_and_validate_top3(raw_top3, primary=primary, context='displayed_output') if top3_present else []
        if 'consensus_top3' in displayed:
            cons_top3 = normalize_and_validate_top3(
                displayed.get('consensus_top3'), primary=primary, context='displayed_output.consensus_top3',
            )
        else:
            cons_top3 = list(top3)
        return {'primary': primary, 'top3': top3, 'consensus_top3': cons_top3}

    explicit_present, raw_top3 = extract_explicit_top3(payload, context='payload')
    if explicit_present:
        top3 = normalize_and_validate_top3(raw_top3, primary=primary, context='payload')
    elif 'decoupled_top3' in payload:
        top3 = normalize_and_validate_top3(payload.get('decoupled_top3'), primary=primary, context='payload.decoupled_top3')
    else:
        top3 = []

    if 'consensus_top3' in payload:
        raw_cons = payload.get('consensus_top3')
        cons_top3 = normalize_and_validate_top3(raw_cons, primary=None, context='payload.consensus_top3')
    else:
        cons_top3 = list(top3)
    return {'primary': primary, 'top3': top3, 'consensus_top3': cons_top3}


def validate_displayed_top3(payload):
    """Enforce identical score-pick & displayed-top3 validation rules across freeze save and review."""
    if not isinstance(payload, dict):
        return
    # Top3-selection slate containers hold a list of match pick dicts under 'top3'.
    top3_val = payload.get('top3')
    if isinstance(top3_val, (list, tuple)) and any(isinstance(x, dict) for x in top3_val):
        if len(top3_val) > 3:
            raise ValueError('top3 must contain at most three entries')
        for item in top3_val:
            if isinstance(item, dict):
                validate_displayed_top3(item)
        return

    for key in ('top3', 'displayed_top3', 'decoupled_top3', 'consensus_top3', 'kernel_top3'):
        values = payload.get(key)
        if isinstance(values, (list, tuple)) and len(values) > 3:
            raise ValueError(f'{key} must contain at most three entries')

    # Validate nested displayed_output using the exact same authoritative parser.
    if 'displayed_output' in payload and payload['displayed_output'] is not None:
        resolve_authoritative_score_picks({'displayed_output': payload['displayed_output']})

    # Validate flat fields too (even if displayed_output is also present, flat fields must not be malformed).
    flat_view = {k: v for k, v in payload.items() if k != 'displayed_output'}
    if any(k in flat_view for k in ('primary', 'top3', 'displayed_top3', 'decoupled_top3', 'consensus_top3')):
        resolve_authoritative_score_picks(flat_view)
    if 'kernel_top3' in flat_view:
        normalize_and_validate_top3(flat_view.get('kernel_top3'), primary=None, context='payload.kernel_top3')


def _resolve_referenced_primary(pick, payload, *, label):
    # A cited abstention also governs seats that copied a flat comparison score.
    frozen_primary = resolve_authoritative_primary(payload)
    if frozen_primary is None:
        return None
    displayed = pick.get('displayed_output')
    if displayed is not None and not isinstance(displayed, dict):
        raise ValueError('displayed_output must be a mapping')
    source = displayed if displayed is not None and 'primary' in displayed else pick
    if 'primary' not in source:
        return frozen_primary
    if _is_top3_abstain(source['primary']):
        return None
    primary = canonical_score(source['primary'], context='TOP3 displayed primary')
    if primary != frozen_primary:
        raise ValueError(f'TOP3 recommendation differs from referenced {label} freeze: primary')
    return primary


def resolve_selection_primary(pick, model_payload, *, comprehensive_payload=None):
    """Resolve the cited recommendation while allowing the seat to abstain."""
    if comprehensive_payload is not None:
        return _resolve_referenced_primary(pick, comprehensive_payload, label='comprehensive')
    return _resolve_referenced_primary(pick, model_payload, label='single-model')


def resolve_selection_score_picks(pick, model_payload, *, comprehensive_payload=None):
    """Read the effective displayed picks after the selection references have been verified."""
    comp = comprehensive_payload or {}
    for submitted in (pick, comp, model_payload):
        validate_displayed_top3(submitted)
    model_picks = resolve_authoritative_score_picks(model_payload)
    primary = resolve_selection_primary(pick, model_payload, comprehensive_payload=comprehensive_payload)
    if primary is None:
        return None, [], model_picks

    # Model score arrays may fill the primary, but only explicit model display metadata
    # can supply its backups when the selection and comprehensive record are silent.
    model_display = {}
    if comprehensive_payload is None:
        model_display = {k: model_payload[k] for k in ('displayed_output', 'displayed_top3') if k in model_payload}
    for context, container in (('TOP3 pick', pick), ('comprehensive payload', comp),
                               ('model displayed metadata', model_display)):
        displayed = container.get('displayed_output') or {}
        present, raw = extract_explicit_top3(displayed, context=f'{context}.displayed_output')
        if not present:
            present, raw = extract_explicit_top3(container, context=context)
        if present:
            return primary, normalize_and_validate_top3(raw, primary=primary, context=context), model_picks
    return primary, [], model_picks


def _reference(reference, *, expected_track, match_id, cutoff, verify_record,
               reference_index=None, require_archived=False):
    if not isinstance(reference, dict) or not isinstance(reference.get('sha256'), str) or not reference['sha256']:
        raise ValueError('complete issued freeze reference required')
    checksum = reference['sha256']
    record = (reference_index or {}).get(checksum)
    if record is None:
        if require_archived:
            raise ValueError(f'issued reference missing from archive: {checksum}')
        if not reference.get('path'):
            raise ValueError('issued reference needs a path or a verified archive record')
        record = json.loads(Path(reference['path']).read_text(encoding='utf-8'))
    record = verify_record(record)
    if (record['record_sha256'] != checksum
            or 'freeze_id' in reference and record.get('freeze_id') != reference['freeze_id']):
        raise ValueError('issued reference identity, track or checksum mismatch')
    if expected_track is not None and record['track'] != expected_track:
        if record.get('track') == 'current-test-pair' and expected_track == SINGLE_MODEL_TRACK:
            raise ValueError(
                'Legacy dual-model freeze cannot be reviewed on main; '
                f'checkout git tag {LEGACY_ARCHIVE_TAG} to replay historical dual-model freezes.'
            )
        raise ValueError('issued reference identity, track or checksum mismatch')
    if record['stage'] != 'prematch':
        raise ValueError('issued reference identity, track or checksum mismatch')
    if match_id is not None and record['match_id'] != match_id:
        raise ValueError('issued reference identity, track or checksum mismatch')
    if cutoff is not None and (_aware(record['recorded_at']) > cutoff or _aware(record['fixture']['cutoff_at']) > cutoff):
        raise ValueError('referenced analysis was unavailable at selection cutoff')
    return record


def _pick_single_model_ref(container, *, context='TOP3 item'):
    """Return the unique direct single-model reference from container, rejecting conflicting aliases."""
    direct_single = container.get('single_model_reference')
    direct_model = container.get('model_reference')
    if direct_single is not None and direct_model is not None:
        if (not isinstance(direct_single, dict) or not isinstance(direct_model, dict)
                or direct_single.get('sha256') != direct_model.get('sha256')
                or Path(str(direct_single.get('path', ''))).resolve() != Path(str(direct_model.get('path', ''))).resolve()):
            raise ValueError(f'conflicting single_model_reference and model_reference in {context}')
    return direct_single if direct_single is not None else direct_model


def resolve_top3_item_references(
    item,
    *,
    verify_record,
    match_id=None,
    cutoff=None,
    require_single_model_inner=False,
    reference_index=None,
    require_archived=False,
):
    """Single shared TOP3 item reference resolver used by both freeze auditing and review settlement.

    Refuses ambiguous items that carry both comprehensive_reference and a direct model
    reference (or conflicting single_model_reference / model_reference), ensuring freeze
    auditing and post-match review ALWAYS inspect the exact same target record.
    """
    if not isinstance(item, dict):
        raise ValueError('TOP3 item must be an object')
    resolved_match_id = match_id if match_id is not None else item.get('match_id')
    comp_ref = item.get('comprehensive_reference')
    single_ref = _pick_single_model_ref(item, context='TOP3 item')

    if comp_ref is not None and single_ref is not None:
        raise ValueError(
            'ambiguous dual references in TOP3 item: specify either comprehensive_reference '
            'or single_model_reference, not both'
        )

    if single_ref is not None:
        model_rec = _reference(
            single_ref,
            expected_track=SINGLE_MODEL_TRACK,
            match_id=resolved_match_id,
            cutoff=cutoff,
            verify_record=verify_record,
            reference_index=reference_index,
            require_archived=require_archived,
        )
        return {
            'mode': 'single_model',
            'comp_rec': None,
            'model_rec': model_rec,
            'target_rec': model_rec,
        }

    if comp_ref is not None:
        comp_rec = _reference(
            comp_ref,
            expected_track='comprehensive',
            match_id=resolved_match_id,
            cutoff=cutoff,
            verify_record=verify_record,
            reference_index=reference_index,
            require_archived=require_archived,
        )
        comp_payload = comp_rec.get('payload') or {}
        inner_ref = _pick_single_model_ref(comp_payload, context='comprehensive freeze')
        model_rec = None
        if inner_ref is not None:
            model_rec = _reference(
                inner_ref,
                expected_track=SINGLE_MODEL_TRACK,
                match_id=comp_rec['match_id'],
                cutoff=_aware(comp_rec['fixture']['cutoff_at']),
                verify_record=verify_record,
                reference_index=reference_index,
                require_archived=require_archived,
            )
        elif require_single_model_inner:
            raise ValueError(
                'TOP3 selection references legacy dual-model comprehensive freeze; '
                f'checkout git tag {LEGACY_ARCHIVE_TAG} for legacy dual-model replay.'
            )
        return {
            'mode': 'comprehensive',
            'comp_rec': comp_rec,
            'model_rec': model_rec,
            'target_rec': comp_rec,
        }

    raise ValueError('TOP3 item missing single_model_reference or comprehensive_reference')


def _same_fixture(left, right, *, require_identity=False):
    if (not isinstance(left, dict) or not isinstance(right, dict)
            or not left.get('kickoff_at') or not right.get('kickoff_at')):
        raise ValueError('paired reference requires fixture and kickoff')
    if _aware(left['kickoff_at']) != _aware(right['kickoff_at']):
        raise ValueError('paired reference kickoff mismatch')
    for key in ('match_id', 'competition', 'cohort', 'home', 'away', 'phase'):
        if require_identity and (not left.get(key) or not right.get(key)):
            raise ValueError('candidate reference requires fixture identity: '+key)
        if key in left and key in right and left[key] != right[key]:
            raise ValueError('paired reference fixture identity mismatch: '+key)


def validate_top3_reference_window(resolved, batch_kickoff):
    target = resolved['target_rec']
    _, target_kickoff = prematch_window(target)
    if target['fixture'].get('match_id') != target['match_id']:
        raise ValueError('TOP3 reference fixture identity mismatch')
    if batch_kickoff > target_kickoff:
        raise ValueError('batch kickoff must not follow selected match kickoff')
    model = resolved['model_rec']
    if model is not None and model is not target:
        prematch_window(model)
        if model['fixture'].get('match_id') != model['match_id']:
            raise ValueError('TOP3 model fixture identity mismatch')
        _same_fixture(target['fixture'], model['fixture'])


def validate_top3_recommendation_reference(item, resolved, *, require_comprehensive_fields=False):
    """Confirm that the selection carries the recommendation of its exact cited freeze."""
    record = resolved['target_rec']
    payload = record['payload']
    if resolved['mode'] == 'single_model':
        fwt = payload.get('full_win_total') or {}
        total_dir = fwt['selected_direction'] if 'selected_direction' in fwt else fwt.get('strict_full_win_direction')
        fields = {'wdl': payload.get('wdl'), 'total_line': fwt.get('line'),
                  'total_direction': total_dir}
        label = 'single-model'
    else:
        fields = {key: payload.get(key) for key in ('wdl', 'total_line', 'total_direction')}
        label = 'comprehensive'
    _resolve_referenced_primary(item, payload, label=label)
    for key, value in fields.items():
        if (key in item or (label == 'comprehensive' and require_comprehensive_fields)) and item.get(key) != value:
            raise ValueError(f'TOP3 recommendation differs from referenced {label} freeze: {key}')


def _research_pair(payload, fixture, cutoff, verify_record):
    """Read an explicit existing candidate schema without promoting its roles."""
    record = _reference(payload.get('candidate_reference'),
                        expected_track='nations-paired-candidates',
                        match_id=fixture['match_id'], cutoff=cutoff,
                        verify_record=verify_record)
    _same_fixture(record['fixture'], fixture, require_identity=True)
    if (record['payload'].get('active_route') is not False
            or record['payload'].get('formal_kpi_eligible') is not False):
        raise ValueError('explicit inactive research candidate pair required')
    pair = {}
    for role in ('current', 'test'):
        prediction = record['payload'].get(role)
        if not isinstance(prediction, dict) or prediction.get('role') != role:
            raise ValueError('candidate pair role mismatch')
        if (prediction.get('status') != 'TRAINED_CANDIDATE_RESEARCH_ONLY'
                or prediction.get('formal_kpi_eligible') is not False):
            raise ValueError('explicit research-only prediction required')
        if not prediction.get('version') or not re.fullmatch(
                r'[0-9a-f]{64}', str(prediction.get('artifact_sha256', ''))):
            raise ValueError('candidate model version and artifact identity required')
        _same_fixture(prediction.get('input', {}), record['fixture'], require_identity=True)
        if not (_aware(prediction['input']['cutoff_at'])
                <= _aware(prediction['generated_at']) <= _aware(record['recorded_at'])
                < _aware(fixture['kickoff_at'])):
            raise ValueError('candidate prediction chronology mismatch')
        if not prediction.get('matrix_hash'):
            raise ValueError('candidate source matrix hash required')
        # summarize_prediction checks probability validity and the original hash.
        if summarize_prediction(prediction)['status'] != 'AVAILABLE':
            raise ValueError('both candidate score matrices required')
        pair[role+'_model'] = prediction
    return pair


def audit_issued(payload, fixture, *, stage, track, verify_record):
    """Derive new-record audit metadata, preserving old payloads and their hashes.

    Only new TOP3 selections require documented comparisons. Whole-batch analyses,
    including missing evidence and abstentions, are still frozen honestly.
    """
    validate_displayed_top3(payload)
    if stage != 'prematch' or track not in ('comprehensive', 'top3-selection'):
        return None
    cutoff = _aware(fixture['cutoff_at'])
    scope = payload.get('selection_scope', 'active_reference')
    if scope not in ('active_reference', RESEARCH_SCOPE):
        raise ValueError('unknown selection scope')
    if track == 'comprehensive':
        if scope == RESEARCH_SCOPE:
            pair = _research_pair(payload, fixture, cutoff, verify_record)
            result = comprehensive_audit(payload, pair)
            result.update(selection_scope=RESEARCH_SCOPE, formal_kpi_eligible=False,
                          active_model_promotion=False,
                          reference_track='nations-paired-candidates')
            return result
        single_ref = _pick_single_model_ref(payload, context='comprehensive freeze')
        if single_ref is not None:
            if payload.get('current_test_reference') is not None:
                raise ValueError('ambiguous comprehensive freeze: cannot specify both single_model_reference and current_test_reference')
            record = _reference(single_ref, expected_track=SINGLE_MODEL_TRACK,
                                match_id=fixture['match_id'], cutoff=cutoff,
                                verify_record=verify_record)
            _same_fixture(record['fixture'], fixture)
            result = comprehensive_audit(payload, record['payload'])
            result.update(reference_track=SINGLE_MODEL_TRACK, model_mode='single_model')
            return result
        reference = payload.get('current_test_reference')
        if reference is None:
            return {'version': VERSION, 'status': 'UNAVAILABLE', 'top3_ready': False,
                    'reason': 'NO_VERIFIED_MODEL_FREEZE_REFERENCE',
                    'expected_single_model_track': SINGLE_MODEL_TRACK,
                    'legacy_dual_model_archive_tag': LEGACY_ARCHIVE_TAG}
        record = _reference(reference, expected_track='current-test-pair',
                            match_id=fixture['match_id'], cutoff=cutoff, verify_record=verify_record)
        _same_fixture(record['fixture'], fixture)
        return comprehensive_audit(payload, record['payload'])
    batch_id = selection_batch_id(payload, fixture)
    kickoff = _aware(fixture['kickoff_at'])
    items = payload.get('top3')
    if not isinstance(items, list) or len(items) > 3:
        raise ValueError('TOP3 requires a list of at most three issued selections')
    slots = []
    ref_modes = set()
    for rank, (item, issue) in enumerate(ordered_selections(items), 1):
        if issue == 'TOP3_MATCH_ID_MISSING':
            raise ValueError('TOP3 selection requires an explicit match identity')
        if issue is not None:
            raise ValueError('TOP3 ranks must be consecutive with unique matches')
        if item is None:
            slots.append({'rank': rank, 'match_id': None, 'reference': None})
            continue
        validate_displayed_top3(item)
        match_id = item['match_id']
        resolved = resolve_top3_item_references(
            item,
            verify_record=verify_record,
            match_id=match_id,
            cutoff=cutoff,
            require_single_model_inner=False,
        )
        validate_top3_reference_window(resolved, kickoff)
        validate_top3_recommendation_reference(item, resolved, require_comprehensive_fields=True)
        slots.append({'rank': rank, 'match_id': match_id, 'reference': reference_identity(resolved['target_rec'])})
        model_payload = (resolved['model_rec'] or {}).get('payload') or {}
        comp_payload = resolved['comp_rec']['payload'] if resolved['comp_rec'] is not None else None
        resolve_selection_score_picks(item, model_payload, comprehensive_payload=comp_payload)
        if resolved['mode'] == 'single_model':
            if scope != 'active_reference':
                raise ValueError('single-model TOP3 selection requires active_reference scope')
            record = resolved['model_rec']
            rec_payload = record['payload']
            if rec_payload.get('status') != 'AVAILABLE':
                raise ValueError('TOP3 requires AVAILABLE single-model freeze output')
            ref_modes.add('single_model')
            continue
        record = resolved['comp_rec']
        if not record.get('selection_audit', {}).get('top3_ready'):
            raise ValueError('TOP3 requires resolved score/zero-goal/total comparisons; freeze the full analysis first')
        if record['selection_audit'].get('selection_scope', 'active_reference') != scope:
            raise ValueError('TOP3 scope must match referenced comprehensive analysis')
        ref_modes.add('comprehensive')
    result = {'version': VERSION, 'status': 'COMPARISONS_DOCUMENTED', 'n': len(items),
              'batch_id': batch_id, 'slots': slots,
              'completeness_is_not_accuracy_evidence': True, 'numeric_output_modified': False}
    if ref_modes == {'single_model'}:
        result.update(reference_track=SINGLE_MODEL_TRACK, model_mode='single_model')
    if scope == RESEARCH_SCOPE:
        result.update(selection_scope=RESEARCH_SCOPE, formal_kpi_eligible=False,
                      active_model_promotion=False)
    return result
