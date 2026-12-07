"""Recoverable prediction publication; retries reuse one immutable freeze."""
import copy
import json
import os
from pathlib import Path
import tempfile
import uuid

try:
    from runtime.research.analysis_freeze import aware, digest, reject_credentials, save, verify
    from runtime.research.candidate_context import core_fixture
    from runtime.storage_lock import exclusive_lock
except ModuleNotFoundError:
    from research.analysis_freeze import aware, digest, reject_credentials, save, verify
    from research.candidate_context import core_fixture
    from storage_lock import exclusive_lock

DEFAULT_TRACK = 'sharp-consensus-kernel'


def sync_directory(path):
    # fsync(file) alone does not make a newly linked/replaced name durable.
    if os.name != 'nt':
        fd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def request_digest(state):
    return digest({
        key: state[key]
        for key in ('id', 'out', 'fixture', 'output', 'stage', 'track', 'freeze_root')
    })


def _check_input_source(source, fixture, expected):
    if isinstance(source, dict):
        if 'match_id' in source and source['match_id'] != expected:
            raise ValueError('publication model input identity mismatch')
        for field in ('kickoff_at', 'cutoff_at'):
            if field in source and aware(source[field]) != aware(fixture[field]):
                raise ValueError('publication model input time mismatch: ' + field)
        times = {'kickoff_at', 'cutoff_at'}
        if (set(source) != set(fixture)
                or {k: v for k, v in source.items() if k not in times}
                != {k: v for k, v in fixture.items() if k not in times}):
            raise ValueError('publication model input context mismatch')
    elif source is not None:
        raise ValueError('publication model input context mismatch')


def validate_identity(output, fixture):
    expected = fixture['match_id']
    if 'match_id' in output and output['match_id'] != expected:
        raise ValueError('publication fixture/output identity mismatch')
    if 'candidate_arms' in output:
        envelope = output['candidate_arms']
        audit = output.get('execution_audit')
        checksum = digest(fixture)
        if (not isinstance(envelope, dict) or envelope.get('input_sha256') != checksum
                or not isinstance(audit, dict) or audit.get('fixture_sha256') != checksum):
            raise ValueError('publication candidate input checksum mismatch')
        fixture = core_fixture(fixture)
    if 'input' in output:
        _check_input_source(output.get('input'), fixture, expected)
    model = output.get('model')
    if isinstance(model, dict) and 'input' in model:
        _check_input_source(model.get('input'), fixture, expected)


def verify_receipt(state):
    receipt = state.get('receipt')
    if receipt is None:
        if state.get('status') in ('FROZEN', 'DELIVERED'):
            raise ValueError('frozen publication receipt missing')
        return
    path = Path(receipt['path']).resolve()
    if path.parent.parent != Path(state['freeze_root']).resolve():
        raise ValueError('publication freeze root mismatch')
    record = verify(json.loads(path.read_text(encoding='utf-8')))
    if (record.get('idempotency_key') != state['id']
            or record['fixture'] != state['fixture']
            or record['payload'] != state['output']
            or record['stage'] != state['stage']
            or record['track'] != state.get('track', DEFAULT_TRACK)
            or record['match_id'] != state['fixture']['match_id']
            or record['record_sha256'] != receipt['sha256']
            or record['freeze_id'] != receipt['freeze_id']
            or record['recorded_at'] != receipt['recorded_at']
            or record['evaluation_slot'] != receipt['evaluation_slot']):
        raise ValueError('publication freeze receipt mismatch')


def atomic_json(path, value):
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix='.publication-')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as handle:
            json.dump(value, handle, ensure_ascii=False, indent=2, allow_nan=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
        sync_directory(path.parent)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


def deliver(path, content, *, before_commit=None):
    if path.exists():
        if path.read_bytes() != content:
            raise FileExistsError(path)
        sync_directory(path.parent)
        return
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix='.delivery-')
    try:
        with os.fdopen(fd, 'wb') as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        if before_commit is not None:
            before_commit()
        try:
            os.link(temp, path)  # complete file, no overwrite
        except FileExistsError:
            if path.read_bytes() != content:
                raise
        sync_directory(path.parent)
    finally:
        os.unlink(temp)


def publish(output, fixture, *, out, freeze_root, stage='prematch',
            track=DEFAULT_TRACK, resume=False):
    out = Path(out).resolve()
    journal = out.with_name(out.name + '.publication.json')
    out.parent.mkdir(parents=True, exist_ok=True)
    with exclusive_lock(str(journal) + '.lock'):
        if resume:
            state = json.loads(journal.read_text(encoding='utf-8'))
            if state['out'] != str(out):
                raise ValueError('publication target mismatch')
            if state.get('request_sha256') is not None and state['request_sha256'] != request_digest(state):
                raise ValueError('publication request checksum mismatch')
            verify_receipt(state)
            fixture, output = state['fixture'], state['output']
            stage = state['stage']
            track = state.get('track', DEFAULT_TRACK)
        else:
            if out.exists() or journal.exists():
                raise FileExistsError(out)
            reject_credentials({'fixture': fixture, 'output': output})
            validate_identity(output, fixture)
            state = {
                'id': uuid.uuid4().hex,
                'status': 'PREPARED',
                'out': str(out),
                'fixture': copy.deepcopy(fixture),
                'output': copy.deepcopy(output),
                'stage': stage,
                'track': track,
                'freeze_root': str(Path(freeze_root).resolve()),
            }
            state['request_sha256'] = request_digest(state)
            atomic_json(journal, state)
        fixture, output = state['fixture'], state['output']
        validate_identity(output, fixture)
        receipt = save(
            output, fixture, stage=stage, track=track,
            root=state['freeze_root'], idempotency_key=state['id'],
        )
        previous = state.get('receipt')
        if previous is not None:
            # save() has rechecked the hash chain. Keep the originally delivered
            # path spelling and field order, including receipts from older versions.
            if (Path(previous['path']).resolve() != Path(receipt['path']).resolve()
                    or any(previous[key] != receipt[key] for key in ('freeze_id', 'sha256', 'recorded_at', 'evaluation_slot'))):
                raise ValueError('publication freeze receipt mismatch')
            receipt = previous
        state['status'] = 'FROZEN'
        state['receipt'] = receipt
        atomic_json(journal, state)
        published = dict(output, freeze_receipt=receipt)
        content = json.dumps(published, ensure_ascii=False, indent=2, allow_nan=False).encode('utf-8')
        deliver(out, content)
        state['status'] = 'DELIVERED'
        atomic_json(journal, state)
        return published
