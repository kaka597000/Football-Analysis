"""Append-only issued analyses; freezing is independent of model promotion."""
import argparse
from datetime import datetime
import sys
from pathlib import Path
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from storage_lock import exclusive_lock
import hashlib
import json
import os
from pathlib import Path
import tempfile
from zoneinfo import ZoneInfo

DEFAULT_ROOT = '/workspace/WCPP/forecasts/issued-analyses'
DEFAULT_TRACK = 'sharp-consensus-kernel'
LEGACY_ARCHIVE_TAG = 'archive/pre-single-model-cleanup'


def encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(',', ':'), allow_nan=False).encode('utf-8')


def digest(value):
    return hashlib.sha256(encoded(value)).hexdigest()


def aware(value):
    result = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if result.tzinfo is None:
        raise ValueError('timezone required')
    return result


def reject_credentials(value):
    if isinstance(value, dict):
        for key, item in value.items():
            if key.lower().replace('-', '_') in {
                'api_key', 'apikey', 'authorization', 'password', 'access_token'}:
                raise ValueError('credential field prohibited')
            reject_credentials(item)
    elif isinstance(value, list):
        for item in value:
            reject_credentials(item)
    elif isinstance(value, str):
        if any(marker in value.lower() for marker in
               ('apikey=', 'api_key=', 'access_token=', 'bearer ')):
            raise ValueError('credential-bearing text prohibited')


def verify(record):
    body = {key: value for key, value in record.items() if key != 'record_sha256'}
    if digest(body) != record.get('record_sha256'):
        raise ValueError('freeze checksum mismatch')
    return record


def save(payload, fixture, *, stage, track, root=DEFAULT_ROOT, idempotency_key=None):
    """Save actual issued content, including ABSTAIN. Never backdate or overwrite."""
    if stage not in ('prematch', 'live', 'review') or not track:
        raise ValueError('explicit stage and track required')
    reject_credentials({'fixture': fixture, 'payload': payload})
    now = datetime.now(ZoneInfo('Asia/Shanghai'))
    kickoff = aware(fixture['kickoff_at'])
    cutoff = aware(fixture['cutoff_at'])
    if cutoff > now:
        raise ValueError('invalid cutoff or late prematch freeze')
    if stage == 'live' and now < kickoff:
        raise ValueError('live analysis before kickoff')
    try:
        from .score_distribution_audit import audit_issued
    except ImportError:
        try:
            from research.score_distribution_audit import audit_issued
        except ImportError:
            from score_distribution_audit import audit_issued
    selection_audit = audit_issued(payload, fixture, stage=stage, track=track,
                                   verify_record=verify)
    selection_batch = stage == 'prematch' and track == 'top3-selection'
    scope_id = selection_audit['batch_id'] if selection_batch else fixture['match_id']
    scope = {'match_id': scope_id, 'stage': stage, 'track': track}
    folder = Path(root) / digest(scope)
    folder.mkdir(parents=True, exist_ok=True)
    with exclusive_lock(folder / '.lock'):
        records = sorted(folder.glob('[0-9]*.json'))
        previous_hash = None
        for ordinal, path in enumerate(records):
            previous = verify(json.loads(path.read_text(encoding='utf-8')))
            if previous['previous_sha256'] != previous_hash:
                raise ValueError('freeze chain mismatch')
            previous_hash = previous['record_sha256']
            if selection_batch and ordinal == 0:
                kickoff = min(kickoff, aware(previous['fixture']['kickoff_at']))
        if idempotency_key is not None:
            for path in records:
                prior = verify(json.loads(path.read_text(encoding='utf-8')))
                if prior.get('idempotency_key') == idempotency_key:
                    if prior['fixture'] != fixture or prior['payload'] != payload:
                        raise ValueError('publication idempotency conflict')
                    return {'freeze_id': prior['freeze_id'], 'recorded_at': prior['recorded_at'],
                            'path': str(path), 'sha256': prior['record_sha256'],
                            'evaluation_slot': prior['evaluation_slot']}
        # Lock contention and chain verification can cross kickoff. Do not use
        # the time captured before waiting as the issued record's timestamp.
        now = datetime.now(ZoneInfo('Asia/Shanghai'))
        if cutoff > now or (stage == 'prematch' and now >= kickoff):
            raise ValueError('invalid cutoff or late prematch freeze')
        version = len(records) + 1
        new_freeze_id = f'{digest(scope)[:16]}-v{version:06d}'
        record = dict(scope, schema='WCPP-ISSUED-FREEZE-1',
                      freeze_id=new_freeze_id,
                      recorded_at=now.isoformat(), revision=version,
                      previous_sha256=previous_hash, fixture=fixture, payload=payload,
                      evaluation_slot=('FIRST_PREMATCH' if stage == 'prematch'
                                       and version == 1 else 'SEPARATE_REVISION_OR_STAGE'),
                      model_promotion=False)
        if selection_audit is not None:
            record['selection_audit'] = selection_audit
        if idempotency_key is not None:
            record['idempotency_key'] = idempotency_key
        record['record_sha256'] = digest(record)
        for path in records:
            existing = verify(json.loads(path.read_text(encoding='utf-8')))
            if existing.get('freeze_id') == new_freeze_id and existing.get('record_sha256') != record['record_sha256']:
                raise FileExistsError(f'freeze_id hash conflict: {new_freeze_id}')
        target = folder / f'{version:06d}.json'
        raw_record = encoded(record)
        # Publish a complete fsynced record atomically, with no replacement.
        fd, temporary = tempfile.mkstemp(prefix='.pending-', dir=folder)
        try:
            with os.fdopen(fd, 'wb') as handle:
                handle.write(raw_record); handle.flush(); os.fsync(handle.fileno())
            # Large payload serialization/fsync may also cross the boundary.
            commit_time = datetime.now(ZoneInfo('Asia/Shanghai'))
            if cutoff > commit_time or (stage == 'prematch' and commit_time >= kickoff):
                raise ValueError('invalid cutoff or late prematch freeze')
            try:
                os.link(temporary, target)
            except FileExistsError:
                if target.read_bytes() != raw_record:
                    raise FileExistsError(f'refusing to overwrite conflicting immutable freeze: {target}')
            if os.name != 'nt':
                directory_fd = os.open(folder, os.O_RDONLY)
                try:
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)
        finally:
            os.unlink(temporary)
    return {'freeze_id': record['freeze_id'], 'recorded_at': record['recorded_at'],
            'path': str(target), 'sha256': record['record_sha256'],
            'evaluation_slot': record['evaluation_slot']}


def load_verified(root=DEFAULT_ROOT, *, stage=None, track=None):
    """Read and hash-chain verify issued freeze records under root (read-only)."""
    root = Path(root)
    if not root.exists():
        raise FileNotFoundError(f'freeze root not found: {root}')
    verified = []
    for folder in sorted(p for p in root.iterdir() if p.is_dir() and not p.name.startswith('.')):
        previous_hash = None
        expected_revision = 1
        for path in sorted(folder.glob('[0-9]*.json')):
            record = verify(json.loads(path.read_text(encoding='utf-8')))
            if record.get('revision') != expected_revision or record.get('previous_sha256') != previous_hash:
                raise ValueError(f'freeze chain mismatch in {path}')
            previous_hash = record['record_sha256']
            expected_revision += 1
            if stage is not None and record.get('stage') != stage:
                continue
            if track is not None and record.get('track') != track:
                continue
            verified.append(record)
    verified.sort(key=lambda r: (r.get('recorded_at', ''), r.get('match_id', ''), r.get('revision', 0)))
    return verified


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('input', help='JSON containing fixture and payload')
    parser.add_argument('--stage', required=True, choices=['prematch', 'live', 'review'])
    parser.add_argument('--track', default=DEFAULT_TRACK)
    parser.add_argument('--root', default=DEFAULT_ROOT)
    args = parser.parse_args()
    data = json.loads(Path(args.input).read_text(encoding='utf-8'))
    print(json.dumps(save(data['payload'], data['fixture'], stage=args.stage,
                          track=args.track, root=args.root), ensure_ascii=False))


if __name__ == '__main__':
    main()
