"""Read-only evidence states for an existing freeze review."""

import copy
import re

from .analysis_freeze import aware, digest, verify


_SHA256 = re.compile(r'[0-9a-f]{64}')
_REASON_CODE = re.compile(r'[A-Z][A-Z0-9_]{0,127}')
_STATUSES = frozenset({'PASS', 'FAIL', 'PENDING', 'UNKNOWN'})
_RESULT_CERTIFIED = frozenset({'CERTIFIED_REGULATION_90', 'CERTIFIED_REGULATION_90_EXTRACTED'})
_RESULT_PENDING = frozenset({'NOT_FINISHED', 'POSTPONED', 'SUSPENDED'})
_RESULT_UNKNOWN = frozenset({
    'MISSING_MATCH_ID',
    'INSUFFICIENT_RESULT_EVIDENCE',
    'AET_OR_PEN_MISSING_REG90_PROOF',
    'UNVERIFIED_GENERIC_FINAL_SCORE',
    'UNRECOGNIZED_RESULT_STATUS',
})


def _dimension(status, reasons, evidence=()):
    return {'status': status, 'reasons': list(reasons), 'evidence': list(evidence)}


def _object(value):
    return value if isinstance(value, dict) else {}


def _matches(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _reason_codes(reasons):
    return list(dict.fromkeys(code for code in reasons or () if _matches(_REASON_CODE, code)))


def _quote_references(record):
    record_sha = record.get('record_sha256')
    fixture = record.get('fixture')
    inputs = _object(record.get('payload')).get('input')
    by_source = {}
    for location, source in (('fixture', fixture), ('payload.input', inputs)):
        source = _object(source)
        quotes = [(f'{location}.total_quote', source.get('total_quote'))]
        snapshots = source.get('market_snapshots')
        if isinstance(snapshots, list):
            quotes.extend((f'{location}.market_snapshots[{i}]', row) for i, row in enumerate(snapshots))
        for field, quote in quotes:
            if not isinstance(quote, dict):
                continue
            proof = _object(quote.get('source_evidence', quote.get('evidence')))
            sha = quote.get('source_sha256')
            if sha is None:
                sha = proof.get('sha256')
            sha = sha if _matches(_SHA256, sha) else None
            reference = by_source.setdefault(sha, {'kind': 'quote', 'fields': []})
            reference['fields'].append(field)
            if sha is not None:
                reference['source_sha256'] = sha
    references = list(by_source.values())
    if references and _matches(_SHA256, record_sha):
        references[0]['record_sha256'] = record_sha
    return references


def _quote_dimension(record, formal_ok, formal_reasons):
    reasons = _reason_codes(formal_reasons)
    evidence = _quote_references(record)
    if formal_ok is True and not formal_reasons:
        return _dimension('PASS', ['FORMAL_KPI_EVIDENCE_CONFIRMED'], evidence)
    payload_status = _object(record.get('payload')).get('status')
    if any(not code.startswith('MISSING_')
           and (code != 'STATUS_NOT_AVAILABLE' or payload_status not in (None, '', 'UNKNOWN'))
           for code in reasons):
        return _dimension('FAIL', reasons, evidence)
    return _dimension('UNKNOWN', reasons or ['FORMAL_KPI_EVIDENCE_UNAVAILABLE'], evidence)


def _freeze_dimension(record, verified_chain):
    evidence = []
    failed, missing = [], []
    checksum = record.get('record_sha256')
    if checksum is None:
        missing.append('FREEZE_CHECKSUM_MISSING')
    elif _matches(_SHA256, checksum):
        evidence.append({'kind': 'freeze_record', 'sha256': checksum})
        try:
            verify(record)
        except (TypeError, ValueError):
            failed.append('FREEZE_CHECKSUM_MISMATCH')
    else:
        failed.append('FREEZE_CHECKSUM_INVALID')

    schema = record.get('schema')
    stage = record.get('stage')
    if schema is None:
        missing.append('FREEZE_SCHEMA_MISSING')
    elif schema != 'WCPP-ISSUED-FREEZE-1':
        failed.append('FREEZE_SCHEMA_INVALID')
    if stage is None:
        missing.append('FREEZE_STAGE_MISSING')
    elif stage != 'prematch':
        failed.append('FREEZE_STAGE_NOT_PREMATCH')
    if verified_chain is not True:
        missing.append('FREEZE_CHAIN_UNVERIFIED')

    freeze_id = record.get('freeze_id')
    if not isinstance(freeze_id, str) or not freeze_id.strip():
        missing.append('FREEZE_ID_MISSING')
    fixture = _object(record.get('fixture'))
    match_id = record.get('match_id')
    fixture_id = fixture.get('match_id')
    if not all(isinstance(value, str) and value.strip() for value in (match_id, fixture_id)):
        missing.append('FREEZE_MATCH_ID_MISSING')
    elif match_id != fixture_id:
        failed.append('FREEZE_MATCH_ID_MISMATCH')

    stamps = {}
    for key, value in (
        ('recorded_at', record.get('recorded_at')),
        ('cutoff_at', fixture.get('cutoff_at')),
        ('kickoff_at', fixture.get('kickoff_at')),
    ):
        if value is None:
            missing.append(f'FREEZE_{key.upper()}_MISSING')
            continue
        try:
            if not isinstance(value, str):
                raise TypeError('timestamp must be a string')
            stamps[key] = aware(value)
        except (TypeError, ValueError):
            failed.append(f'FREEZE_{key.upper()}_INVALID')
    recorded_at, cutoff_at, kickoff_at = (stamps.get(key) for key in ('recorded_at', 'cutoff_at', 'kickoff_at'))
    if kickoff_at is not None and recorded_at is not None and recorded_at >= kickoff_at:
        failed.append('FREEZE_RECORDED_AT_OR_AFTER_KICKOFF')
    if kickoff_at is not None and cutoff_at is not None and cutoff_at >= kickoff_at:
        failed.append('FREEZE_CUTOFF_AT_OR_AFTER_KICKOFF')
    if cutoff_at is not None and recorded_at is not None and cutoff_at > recorded_at:
        failed.append('FREEZE_CUTOFF_AFTER_RECORDING')

    if failed:
        return _dimension('FAIL', [*failed, *missing], evidence)
    if missing:
        return _dimension('UNKNOWN', missing, evidence)
    return _dimension('PASS', ['PREMATCH_FREEZE_CHAIN_AND_TIME_VERIFIED'], evidence)


def _display_dimension(display):
    display = _object(display)
    evidence = display.get('evidence')
    if isinstance(evidence, dict):
        evidence = [evidence] if evidence else []
    if (isinstance(display.get('status'), str) and display['status'] in _STATUSES
            and isinstance(display.get('reasons'), list) and isinstance(evidence, list)):
        return _dimension(display['status'], display['reasons'], copy.deepcopy(evidence))
    return _dimension('UNKNOWN', ['DISPLAY_EVIDENCE_NOT_PROVIDED'])


def _result_dimension(result):
    if result is None:
        return _dimension('UNKNOWN', ['RESULT_NOT_PROVIDED'])
    result = _object(result)
    certification = result.get('certification_status')
    if not _matches(_REASON_CODE, certification):
        return _dimension('UNKNOWN', ['RESULT_CERTIFICATION_UNAVAILABLE'])

    evidence = {'kind': 'result_certification', 'certification_status': certification}
    try:
        evidence['sha256'] = digest(result)
    except (TypeError, ValueError):
        # The certifier can retain malformed input diagnostics that cannot be hashed as JSON.
        pass
    reasons = _reason_codes(result.get('reasons')) or [certification]
    if certification in _RESULT_CERTIFIED and result.get('settleable') is True:
        status = 'PASS'
    elif certification in _RESULT_PENDING:
        status = 'PENDING'
    elif certification in _RESULT_UNKNOWN and 'NON_REGULATION_SCORE_BASIS' not in reasons:
        status = 'UNKNOWN'
    else:
        status = 'FAIL'
    return _dimension(status, reasons, [evidence])


def qualification_dimensions(record, *, formal_ok, formal_reasons, certified_result, verified_chain, display=None):
    """Project the existing eligibility and result decisions onto independent Q/F/D/R evidence.

    Pass the original record returned by the verified freeze iterator for F. The
    caller attests to chain verification separately from the record's checksum.
    D accepts the validated display dimension supplied by the evidence resolver.
    """
    record = _object(record)
    return {
        'Q': _quote_dimension(record, formal_ok, formal_reasons),
        'F': _freeze_dimension(record, verified_chain),
        'D': _display_dimension(display),
        'R': _result_dimension(certified_result),
    }
