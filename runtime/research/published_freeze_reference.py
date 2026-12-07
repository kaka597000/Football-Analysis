"""Bind the first published freeze to its archived single-model source."""

from datetime import timedelta
import re

try:
    from runtime.quote_contract import check_result_fixture_identity, resolve_fixture_team_identities
except ModuleNotFoundError:
    from quote_contract import check_result_fixture_identity, resolve_fixture_team_identities

from .analysis_freeze import aware, verify
from .score_distribution_audit import SINGLE_MODEL_TRACK, resolve_top3_item_references
from .selected_three_ledger import prematch_window


_SHA256 = re.compile(r'[0-9a-f]{64}')
_MODEL_POINTERS = ('single_model_reference', 'model_reference')


def _nonempty(value):
    return isinstance(value, str) and bool(value.strip())


def _checksum(value):
    return isinstance(value, str) and _SHA256.fullmatch(value) is not None


def _reference_complete(reference):
    return (isinstance(reference, dict) and _checksum(reference.get('sha256'))
            and _nonempty(reference.get('freeze_id')))


def _legacy_model(record):
    payload = record.get('payload')
    model = payload.get('model') if isinstance(payload, dict) else None
    return record.get('track') == 'current-test-pair' or any(
        isinstance(item, dict) and ({'current_model', 'test_model'} & item.keys())
        for item in (payload, model)
    )


def _fixture_reasons(target, model):
    published, source = target.get('fixture'), model.get('fixture')
    if not (isinstance(published, dict) and isinstance(source, dict)):
        return ['PUBLISHED_MODEL_FIXTURE_IDENTITY_MISSING']

    if not all(_nonempty(fixture.get(key)) for fixture in (published, source) for key in ('match_id', 'competition')):
        return ['PUBLISHED_MODEL_FIXTURE_IDENTITY_MISSING']
    if (target['match_id'] != model.get('match_id')
            or target['match_id'] != published['match_id'] or model['match_id'] != source['match_id']
            or published['competition'] != source['competition']):
        return ['PUBLISHED_MODEL_FIXTURE_IDENTITY_CONFLICT']
    conflicts = check_result_fixture_identity(source, published, kickoff_tolerance=timedelta(0))
    if conflicts:
        return ['PUBLISHED_MODEL_FIXTURE_IDENTITY_CONFLICT',
                *(f'PUBLISHED_MODEL_{reason.removeprefix("RESULT_")}' for reason in conflicts)]

    published_teams, source_teams = (resolve_fixture_team_identities(fixture) for fixture in (published, source))
    for side in ('home', 'away'):
        left, right = published_teams[side], source_teams[side]
        if not ((left['name'] and right['name']) or left['ids'].keys() & right['ids'].keys()):
            return ['PUBLISHED_MODEL_FIXTURE_IDENTITY_MISSING']
    return []


def published_model_reference(target, index):
    """Return the original model and no reasons, or reason codes for missing/conflicting proof.

    The supplied index maps checksums to original records from the verified archive.
    Comprehensive claims resolve through the shared reference resolver in archive mode.
    """
    if not isinstance(target, dict):
        return None, ['PUBLISHED_FREEZE_REFERENCE_MISSING']
    checksum = target.get('record_sha256')
    freeze_id, match_id = target.get('freeze_id'), target.get('match_id')
    if not (_checksum(checksum) and _nonempty(freeze_id) and _nonempty(match_id)):
        return None, ['PUBLISHED_FREEZE_REFERENCE_INVALID']
    archived = index.get(checksum)
    if archived is None:
        return None, ['PUBLISHED_FREEZE_ARCHIVE_MISSING']
    if archived != target:
        return None, ['PUBLISHED_FREEZE_REFERENCE_CONFLICT']
    payload = target.get('payload')
    if not isinstance(payload, dict):
        return None, ['PUBLISHED_FREEZE_REFERENCE_INVALID']
    if _legacy_model(target):
        return None, ['PUBLISHED_MODEL_LEGACY_DUAL_MODEL']
    track = target.get('track')
    if track == SINGLE_MODEL_TRACK:
        try:
            return verify(archived), []
        except (TypeError, ValueError):
            return None, ['PUBLISHED_FREEZE_REFERENCE_CONFLICT']
    if track != 'comprehensive':
        return None, ['PUBLISHED_FREEZE_TRACK_UNSUPPORTED']

    references = [payload[key] for key in _MODEL_POINTERS if payload.get(key) is not None]
    side_references = [key for key in ('current_test_reference', 'candidate_reference', 'comprehensive_reference')
                       if payload.get(key) is not None]
    if (references and side_references) or len(side_references) > 1:
        return None, ['PUBLISHED_MODEL_REFERENCE_AMBIGUOUS']
    if 'current_test_reference' in side_references:
        return None, ['PUBLISHED_MODEL_LEGACY_DUAL_MODEL']
    if side_references:
        return None, ['PUBLISHED_MODEL_REFERENCE_NOT_SINGLE_MODEL']
    if not references:
        return None, ['PUBLISHED_MODEL_REFERENCE_MISSING']
    if not all(_reference_complete(reference) for reference in references):
        return None, ['PUBLISHED_MODEL_REFERENCE_INVALID']
    binding = {(reference['sha256'], reference['freeze_id']) for reference in references}
    if len(binding) != 1:
        return None, ['PUBLISHED_MODEL_REFERENCE_AMBIGUOUS']
    model_hash, model_id = binding.pop()
    model = index.get(model_hash)
    if model is None:
        return None, ['PUBLISHED_MODEL_ARCHIVE_MISSING']
    if (not isinstance(model, dict) or not isinstance(model.get('payload'), dict)
            or model.get('freeze_id') != model_id):
        return None, ['PUBLISHED_MODEL_REFERENCE_CONFLICT']
    if _legacy_model(model):
        return None, ['PUBLISHED_MODEL_LEGACY_DUAL_MODEL']
    if model.get('track') != SINGLE_MODEL_TRACK:
        return None, ['PUBLISHED_MODEL_REFERENCE_NOT_SINGLE_MODEL']

    fixture_reasons = _fixture_reasons(target, model)
    if fixture_reasons:
        return None, fixture_reasons
    try:
        cutoff, _ = prematch_window(target)
        model_cutoff, _ = prematch_window(model)
        if model_cutoff > cutoff or aware(model['recorded_at']) > cutoff:
            return None, ['PUBLISHED_MODEL_REFERENCE_UNAVAILABLE_AT_CUTOFF']
    except (KeyError, TypeError, ValueError):
        return None, ['PUBLISHED_MODEL_REFERENCE_INVALID_PREMATCH']

    try:
        resolved = resolve_top3_item_references(
            {'match_id': match_id, 'comprehensive_reference': {'sha256': checksum, 'freeze_id': freeze_id}},
            verify_record=verify, reference_index=index, require_archived=True, require_single_model_inner=True,
        )
    except (AttributeError, KeyError, OSError, TypeError, ValueError):
        return None, ['PUBLISHED_MODEL_REFERENCE_CONFLICT']
    return resolved['model_rec'], []
