"""Read independently retained channel evidence for the first actual prematch display.

The caller supplies a trusted export of original channel readbacks and first-slot
events. A local publication journal, a staged body or hashes generated from an
untrusted export cannot establish delivery. An externally retained file hash can
pin the export at load time. This reader never accesses a channel or creates a
receipt.

The export contains a schema tag, authorized_destinations and receipts. Each
receipt identifies the match and holds separate message_readback, first_delivery
and actual_kickoff artifacts. Each artifact contains source_id, read_at, sha256 of
the canonical JSON and the raw response. The first-slot event binds the version
to the UTF-8 message body hash. Its visible fixture block starts with `赛事
<match_id>` and includes the `冻结` line with the freeze ID and Beijing recording
time. Recommendations use the literal `第一比分`, `备选一`, `备选二`, `胜平负`
and `实际大小球` labels. An authored batch may supply its existing staged plan.
Optional selection_receipts use the same three originals with a selection_binding
containing the batch ID, first selection freeze ID and hash, and the seat rank.
Their channel first-slot event uses selection_display_slot for that seat.
"""

from collections import defaultdict
from datetime import datetime, timedelta, timezone
from functools import cached_property
from hashlib import sha256
from itertools import chain
import json
from pathlib import Path
import re

from research.analysis_freeze import aware, digest, reject_credentials, verify
from research.chat_display_readback import first_delivery_lookup
from research.display_delivery import ABSTAIN_TEXT, delivery_request, display_slot
from research.selected_three_ledger import PLANNED_SLOTS, ordered_selections, prematch_window, selection_batch_id


SCHEMA = 'WCPP-FIRST-DISPLAY-RECEIPTS-1'
BEIJING = timezone(timedelta(hours=8))
_DESTINATION_FIELDS = ('channel', 'room_id', 'author_id')
_MESSAGE_KEY_FIELDS = ('channel', 'room_id', 'message_id')
_SELECTION_BINDING_FIELDS = ('batch_id', 'freeze_id', 'record_sha256', 'rank')
_FIXTURE_FIELDS = ('match_id', 'competition', 'home', 'away')
_FIRST_IDENTITY_FIELDS = (*_DESTINATION_FIELDS, 'message_id', 'sent_at', 'body_sha256',
                          'track', 'freeze_id', 'revision', 'record_sha256')
_SCORE = r'(?:0|[1-9][0-9]?)-(?:0|[1-9][0-9]?)'
_WDL = {'主胜': 'home', '平局': 'draw', '客胜': 'away', 'home': 'home', 'draw': 'draw', 'away': 'away'}
_SIDE = {'大': 'over', '小': 'under', 'over': 'over', 'under': 'under'}


class _EvidenceProblem(ValueError):
    def __init__(self, reason, *, status='FAIL'):
        super().__init__(reason)
        self.status = status


def _require(condition, reason):
    if not condition:
        raise _EvidenceProblem(reason)


def _nonempty_text(value):
    return isinstance(value, str) and bool(value.strip())


def _timestamp(value, reason):
    try:
        return aware(value)
    except (AttributeError, TypeError, ValueError) as exc:
        raise _EvidenceProblem(reason) from exc


def _json_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('duplicate key in first-display receipts')
        result[key] = value
    return result


def _index_bundle(bundle):
    if bundle is None:
        return set(), {}, ()
    if not isinstance(bundle, dict) or bundle.get('schema') != SCHEMA:
        raise ValueError(f'first-display receipts require schema {SCHEMA}')
    destinations, entries = bundle.get('authorized_destinations'), bundle.get('receipts')
    if not isinstance(destinations, list) or not isinstance(entries, list):
        raise ValueError('first-display receipts require destination and receipt lists')
    allowed = set()
    for destination in destinations:
        if not isinstance(destination, dict) or not all(
            _nonempty_text(destination.get(field)) for field in _DESTINATION_FIELDS
        ):
            raise ValueError('invalid authorized first-display destination')
        allowed.add(tuple(destination[field] for field in _DESTINATION_FIELDS))
    by_match = defaultdict(list)
    for entry in entries:
        if not isinstance(entry, dict) or not _nonempty_text(entry.get('match_id')):
            raise ValueError('missing match_id in first-display receipt')
        by_match[entry['match_id']].append(entry)
    return allowed, by_match, _selection_entries(bundle)


def _selection_entries(bundle):
    entries = bundle.get('selection_receipts', [])
    if not isinstance(entries, list) or any(not isinstance(entry, dict) for entry in entries):
        raise ValueError('selection_receipts must be a list of first-display receipt objects')
    return entries


def load_display_receipts(path, *, expected_sha256=None):
    """Load an explicitly supplied offline export from a trusted verifier."""
    raw = Path(path).read_bytes()
    if expected_sha256 is not None and sha256(raw).hexdigest() != expected_sha256:
        raise ValueError('first-display export does not match its independently retained SHA-256')
    bundle = json.loads(raw.decode('utf-8'), object_pairs_hook=_json_object)
    if bundle is None:
        raise ValueError(f'first-display receipts require schema {SCHEMA}')
    _index_bundle(bundle)
    reject_credentials(bundle)
    return bundle


def _artifact(entry, name, as_of):
    """Check an independently archived service response and its read clock."""
    artifact = entry.get(name)
    if artifact is None:
        return None, None
    reason = f'{name.upper()}_INTEGRITY_CONFLICT'
    _require(isinstance(artifact, dict), reason)
    raw = artifact.get('raw')
    _require(isinstance(raw, dict) and _nonempty_text(artifact.get('source_id')), reason)
    try:
        actual_hash = digest(raw)
    except (TypeError, ValueError) as exc:
        raise _EvidenceProblem(reason) from exc
    _require(artifact.get('sha256') == actual_hash, reason)
    read_at = _timestamp(artifact.get('read_at'), reason)
    if read_at > as_of:
        return None, None
    return raw, read_at


def _destination(item, destinations):
    destination = tuple(item.get(field) for field in _DESTINATION_FIELDS)
    _require(all(_nonempty_text(value) for value in destination) and destination in destinations,
             'DISPLAY_DESTINATION_NOT_AUTHORIZED')
    return destination


def _source_fingerprint(artifact):
    return sha256(artifact['source_id'].strip().encode('utf-8')).hexdigest()


def _public_id(value):
    if re.fullmatch(r'[\w.@:+-]+', value):
        return value
    return 'sha256:' + sha256(value.encode('utf-8')).hexdigest()


def _freeze(records, first):
    reason = 'FIRST_SLOT_FREEZE_CONFLICT'
    candidates = records.get(first['freeze_id'], ())
    _require(candidates and all(candidate == candidates[0] for candidate in candidates), reason)
    record = candidates[0]
    try:
        verify(record)
    except (TypeError, ValueError) as exc:
        raise _EvidenceProblem(reason) from exc
    fixture = record.get('fixture')
    _require(isinstance(fixture, dict) and fixture.get('match_id') == first['match_id'], reason)
    _require(all(record.get(field) == first[field] for field in ('match_id', 'track', 'revision', 'record_sha256'))
             and type(record.get('revision')) is int and record.get('stage') == 'prematch', reason)
    return record


def _first_event(raw, read_at, match_id, destinations, *, slot):
    reason = 'FIRST_SLOT_IDENTITY_CONFLICT'
    _destination(raw, destinations)
    _require(raw.get('status') == 'DELIVERED' and raw.get('match_id') == match_id and raw.get('slot') == slot, reason)
    _require(all(_nonempty_text(raw.get(field)) for field in ('message_id', 'track', 'freeze_id'))
             and type(raw.get('revision')) is int and raw['revision'] > 0
             and raw.get('first_visible_verified', True) is True, reason)
    sent = _timestamp(raw.get('delivered_at'), 'FIRST_SLOT_TIME_CONFLICT')
    _require(sent <= read_at, 'FIRST_SLOT_TIME_CONFLICT')
    body_hash = raw.get('original_body_sha256')
    freeze_hash = raw.get('record_sha256', raw.get('freeze_sha256'))
    for checksum in (body_hash, freeze_hash):
        _require(isinstance(checksum, str) and re.fullmatch(r'[0-9a-f]{64}', checksum), reason)
    _require(raw.get('freeze_sha256', freeze_hash) == freeze_hash
             and raw.get('body_sha256', body_hash) == body_hash, reason)
    return dict(raw, record_sha256=freeze_hash), sent


def _channel_message(raw, read_at, destinations):
    if raw.get('partial') is not False or raw.get('message') is None:
        return None, None, None
    reason = 'ORIGINAL_MESSAGE_CONFLICT'
    message = raw['message']
    _require(isinstance(message, dict) and message.get('room_id', raw.get('room_id')) == raw.get('room_id'),
             reason)
    message = dict(message, room_id=raw.get('room_id'))
    _destination(message, destinations)
    _require(_nonempty_text(message.get('message_id')) and message.get('deleted_at') is None, reason)
    if message['channel'] == 'chatgpt':
        _require(message.get('author') == 'aeon', reason)
    content = message.get('content')
    _require(isinstance(content, dict) and _nonempty_text(content.get('text')), reason)
    sent = _timestamp(message.get('sent_at'), reason)
    _require(sent <= read_at, reason)
    return message, content['text'], sent


def _empty_picks():
    return dict(primary=None, top3=[], wdl=None, total_line=None, total_direction=None)


def _result(status, reasons, *, evidence=None, picks=None):
    return dict(dimension=dict(status=status, reasons=reasons, evidence=evidence or {}),
                record_sha256=evidence.get('record_sha256') if status == 'PASS' else None,
                picks=picks if picks is not None else _empty_picks())


def _visible_selection_binding(block):
    lines = [line for line in block.splitlines() if line.startswith('精选批次 ')]
    if len(lines) != 1:
        return None
    marker = re.fullmatch(r'精选批次 (.+) / ([a-f0-9]{16}-v[0-9]{6,}) / ([0-9a-f]{64}) / 席位 ([123])', lines[0])
    if marker is None:
        return None
    return {'batch_id': marker[1], 'freeze_id': marker[2], 'record_sha256': marker[3], 'rank': int(marker[4])}


def _selection_binding(selection, rank):
    if type(rank) is not int or not 1 <= rank <= PLANNED_SLOTS:
        raise ValueError('first-display selection rank must name a planned seat')
    return dict(batch_id=selection['match_id'], freeze_id=selection['freeze_id'],
                record_sha256=selection['record_sha256'], rank=rank)


def _selection_binding_key(binding):
    if not isinstance(binding, dict) or binding.keys() != set(_SELECTION_BINDING_FIELDS):
        return None
    key = tuple(binding[field] for field in _SELECTION_BINDING_FIELDS)
    if all(isinstance(value, str) for value in key[:-1]) and isinstance(key[-1], (int, float)):
        return key
    return None


def _selection_slot(binding):
    return digest(dict(binding, scope='top3-selection-first-display'))


def selection_display_slot(selection, rank):
    """Return the channel first-event slot for an immutable selection seat."""
    return _selection_slot(_selection_binding(selection, rank))


def _message_identity(message, sent, body_hash):
    key = tuple(message[field] for field in _MESSAGE_KEY_FIELDS)
    return key, (message['author_id'], sent, body_hash)


def _original_identities(entry, destinations, as_of, *, selection):
    """Read message identity from either available, authorized service original."""
    invalid = (AttributeError, KeyError, OverflowError, TypeError, ValueError)
    try:
        raw, read_at = _artifact(entry, 'message_readback', as_of)
        if raw is not None:
            message, body, sent = _channel_message(raw, read_at, destinations)
            if message is not None:
                yield _message_identity(message, sent, sha256(body.encode('utf-8')).hexdigest())
    except invalid:
        pass  # Unusable artifacts are diagnosed when reviewing their own claim.

    try:
        raw, read_at = _artifact(entry, 'first_delivery', as_of)
        match_id = entry.get('match_id')
        if raw is None or not _nonempty_text(match_id):
            return
        if selection:
            binding = entry.get('selection_binding')
            key = _selection_binding_key(binding)
            if key is None or type(key[-1]) is not int or not 1 <= key[-1] <= PLANNED_SLOTS:
                return
            slot = _selection_slot(binding)
        else:
            slot = display_slot(match_id)
        first, sent = _first_event(raw, read_at, match_id, destinations, slot=slot)
        yield _message_identity(first, sent, first['original_body_sha256'])
    except invalid:
        pass


def _conflicting_receipts(by_match, selection_entries, destinations, as_of):
    by_message = defaultdict(set)
    ordinary_entries = chain.from_iterable(by_match.values())
    for selection, entries in ((False, ordinary_entries), (True, selection_entries)):
        for entry in entries:
            for key, signature in _original_identities(entry, destinations, as_of, selection=selection):
                by_message[key].add((id(entry), signature))

    conflicts = set()
    for claims in by_message.values():
        entries = {entry_id for entry_id, _ in claims}
        if len(entries) > 1 and len({signature for _, signature in claims}) > 1:
            conflicts.update(entries)
    return conflicts


def _displayed_picks(body, record, recorded):
    """Project only the literal fields in a unique visible fixture block."""
    reason = 'ORIGINAL_DISPLAY_BLOCK_CONFLICT'
    header = f"赛事 {record['match_id']}"
    visible = re.sub(r'<!--[\s\S]*?(?:-->|\Z)', lambda part: '\n' * part[0].count('\n'), body)
    lines = visible.split('\n')
    indices = [index for index, line in enumerate(lines) if line.strip() == header]
    _require(len(indices) == 1 and lines[indices[0]] == header, reason)
    start = indices[0]
    end = start + 1
    while end < len(lines) and lines[end].strip() and not lines[end].lstrip().startswith('赛事 '):
        end += 1
    block = lines[start:end]
    freeze_marker = f"冻结 {record['freeze_id']}（北京时间 {recorded.astimezone(BEIJING):%Y-%m-%d %H:%M:%S}）"
    _require([line for line in block if line.startswith('冻结 ')] == [freeze_marker], reason)

    request = None
    payload = record.get('payload')
    if isinstance(payload, dict) and 'authored_display' in payload:
        try:
            request = delivery_request(record)
        except (AttributeError, KeyError, TypeError, ValueError) as exc:
            raise _EvidenceProblem(reason) from exc
        authored_lines = request['text'].split('\n')
        _require(block[:len(authored_lines)] == authored_lines, reason)

    scores = [line for line in block if line.startswith(('第一比分：', '第一比分待定'))]
    wdls = [line.removeprefix('胜平负：') for line in block if line.startswith('胜平负：')]
    totals = [line.removeprefix('实际大小球：') for line in block if line.startswith('实际大小球：')]
    _require(bool(scores or wdls or totals) and all(len(values) <= 1 for values in (scores, wdls, totals)), reason)

    displayed = _empty_picks()
    ordered = []
    if scores and scores[0] != ABSTAIN_TEXT:
        segments = scores[0].split('；')
        _require(segments[0].startswith('第一比分：')
                 and all(value.startswith(('备选一：', '备选二：')) for value in segments[1:]), reason)
        primary = segments[0].removeprefix('第一比分：')
        if re.fullmatch(_SCORE, primary):
            displayed['primary'] = primary
            labels = [segment.split('：', 1)[0] for segment in segments[1:]]
            alternatives = [segment.split('：', 1)[1] for segment in segments[1:]]
            ordered = [primary, *(score for score in alternatives if re.fullmatch(_SCORE, score))]
            if labels == ['备选一', '备选二'] and len(ordered) == len(set(ordered)) == 3:
                displayed['top3'] = ordered
    if wdls:
        displayed['wdl'] = _WDL.get(wdls[0].strip().casefold())
    if totals:
        total = re.fullmatch(r'(大|小|over|under) *([0-9]{1,2}(?:\.(?:0|00|25|5|50|75))?)',
                             totals[0].strip().casefold())
        if total:
            displayed['total_direction'] = _SIDE[total[1]]
            displayed['total_line'] = float(total[2])
    return displayed, ordered, '\n'.join(block), request


def _check_stage(staged, records, first, raw_message, at):
    """Reuse the existing exact staged-body verification where it applies."""
    if staged is None:
        return
    reason = 'STAGED_DISPLAY_CONFLICT'
    try:
        batch = []
        for binding in staged['plan']['matches']:
            matches = records.get(binding['freeze_id'], ())
            if not matches:
                raise _EvidenceProblem('STAGED_DISPLAY_FREEZE_MISSING', status='UNKNOWN')
            _require(all(candidate == matches[0] for candidate in matches), reason)
            batch.append(matches[0])
        lookup = first_delivery_lookup(
            batch, staged, room_id=first['room_id'], author_id=first['author_id'], message_id=first['message_id'],
            read_message=lambda _: raw_message, lookup_original=lambda _: first, at=at,
        )
        _require(lookup(first['slot']) is not None, reason)
    except _EvidenceProblem:
        raise
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        raise _EvidenceProblem(reason) from exc


def _review_receipt(entry, match_id, records, destinations, as_of, *, selection_binding=None, selection_window=None):
    evidence = {}
    try:
        if selection_binding is not None:
            declared = entry.get('selection_binding')
            _require(entry.get('match_id') == match_id and declared == selection_binding
                     and type(declared['rank']) is int, 'FIRST_DISPLAY_SELECTION_BINDING_MISMATCH')
        raw_first, first_read = _artifact(entry, 'first_delivery', as_of)
        raw_message, message_read = _artifact(entry, 'message_readback', as_of)
        raw_kickoff, kickoff_read = _artifact(entry, 'actual_kickoff', as_of)
        message, body, message_sent = (None, None, None)
        if raw_message is not None:
            message, body, message_sent = _channel_message(raw_message, message_read, destinations)
        if raw_first is None:
            raise _EvidenceProblem('FIRST_SLOT_PROOF_MISSING', status='UNKNOWN')
        match_slot = display_slot(match_id)
        slot = _selection_slot(selection_binding) if selection_binding is not None else match_slot
        first, sent = _first_event(raw_first, first_read, match_id, destinations, slot=slot)
        public_ids = {key: _public_id(first[key]) for key in (*_DESTINATION_FIELDS, 'message_id',
                                                            'track', 'freeze_id')}
        evidence = dict(public_ids, slot=first['slot'], revision=first['revision'],
                        record_sha256=first['record_sha256'], sent_at=sent.astimezone(BEIJING).isoformat(),
                        body_sha256=first['original_body_sha256'], first_delivery_sha256=entry['first_delivery']['sha256'],
                        first_delivery_source_sha256=_source_fingerprint(entry['first_delivery']))
        record = _freeze(records, first)
        fixture = record['fixture']
        cutoff = _timestamp(fixture.get('cutoff_at'), 'DISPLAY_FREEZE_TIME_CONFLICT')
        recorded = _timestamp(record.get('recorded_at'), 'DISPLAY_FREEZE_TIME_CONFLICT')
        planned = _timestamp(fixture.get('kickoff_at'), 'DISPLAY_FREEZE_TIME_CONFLICT')
        evidence.update(freeze_recorded_at=recorded.astimezone(BEIJING).isoformat(),
                        planned_kickoff_at=planned.astimezone(BEIJING).isoformat())
        _require(cutoff <= recorded < sent, 'DISPLAY_SENT_BEFORE_OR_AT_FREEZE')
        _require(sent < planned, 'DISPLAY_SENT_AT_OR_AFTER_PLANNED_KICKOFF')
        if selection_window is not None:
            selection_recorded, batch_deadline = selection_window
            _require(selection_recorded < sent, 'FIRST_DISPLAY_AT_OR_BEFORE_SELECTION_FREEZE')
            _require(sent < batch_deadline, 'FIRST_DISPLAY_AT_OR_AFTER_BATCH_KICKOFF')

        if raw_kickoff is not None:
            _require(all(_nonempty_text(fixture.get(key)) and raw_kickoff.get(key) == fixture[key]
                         for key in _FIXTURE_FIELDS), 'ACTUAL_KICKOFF_IDENTITY_CONFLICT')
            actual = _timestamp(raw_kickoff.get('actual_kickoff_at'), 'ACTUAL_KICKOFF_TIME_CONFLICT')
            _require(actual <= kickoff_read, 'ACTUAL_KICKOFF_TIME_CONFLICT')
            evidence.update(actual_kickoff_at=actual.astimezone(BEIJING).isoformat(),
                            actual_kickoff_sha256=entry['actual_kickoff']['sha256'],
                            actual_kickoff_source_sha256=_source_fingerprint(entry['actual_kickoff']))
            _require(sent < actual, 'DISPLAY_SENT_AT_OR_AFTER_ACTUAL_KICKOFF')

        if message is None:
            raise _EvidenceProblem('ORIGINAL_CHANNEL_MESSAGE_MISSING', status='UNKNOWN')
        message_source = _source_fingerprint(entry['message_readback'])
        _require(evidence['first_delivery_source_sha256'] != message_source,
                 'FIRST_SLOT_AND_MESSAGE_SOURCE_NOT_INDEPENDENT')
        _require(all(message[key] == first[key] for key in (*_DESTINATION_FIELDS, 'message_id'))
                 and message_sent == sent and sha256(body.encode('utf-8')).hexdigest() == evidence['body_sha256'],
                 'FIRST_SLOT_AND_ORIGINAL_MESSAGE_CONFLICT')
        evidence.update(message_readback_sha256=entry['message_readback']['sha256'],
                        message_readback_source_sha256=message_source)
        picks, ordered_scores, block, request = _displayed_picks(body, record, recorded)
        allowed_text = (body, block, request['text']) if request else (body, block)
        _require(first.get('original_text', body) == body and first.get('text', body) in allowed_text
                 and first.get('ordered_scores', ordered_scores) == ordered_scores
                 and ('request_sha256' not in first or request is not None
                      and first['request_sha256'] == digest(request)), 'FIRST_SLOT_DISPLAY_CONTENT_CONFLICT')
        visible_binding = _visible_selection_binding(block)
        if selection_binding is not None:
            asserted = first.get('selection_binding', selection_binding)
            _require(visible_binding == selection_binding and asserted == selection_binding
                     and type(asserted['rank']) is int, 'FIRST_DISPLAY_SELECTION_BINDING_MISMATCH')
        # The existing staged-body verifier addresses the original authored match block.
        _check_stage(entry.get('staged'), records, dict(first, slot=match_slot), raw_message, as_of)
        if raw_kickoff is None:
            raise _EvidenceProblem('ACTUAL_KICKOFF_PROOF_MISSING', status='UNKNOWN')
        return {**_result('PASS', ['FIRST_DISPLAY_CONFIRMED'], evidence=evidence, picks=picks),
                'selection_binding': visible_binding}
    except _EvidenceProblem as exc:
        return _result(exc.status, [str(exc)], evidence=evidence)
    except (AttributeError, KeyError, OverflowError, TypeError, ValueError):
        return _result('FAIL', ['INVALID_FIRST_DISPLAY_EVIDENCE'], evidence=evidence)


def _review_time(as_of):
    if isinstance(as_of, str):
        as_of = aware(as_of)
    if as_of is None:
        as_of = datetime.now(timezone.utc)
    if not isinstance(as_of, datetime) or as_of.utcoffset() is None:
        raise ValueError('first-display review time must be timezone-aware')
    return as_of


def _index_records(records):
    by_id = defaultdict(list)
    known_matches = set()
    for item in records:
        record = item.get('record', item)
        if _nonempty_text(record.get('freeze_id')) and _nonempty_text(record.get('match_id')):
            by_id[record['freeze_id']].append(record)
            known_matches.add(record['match_id'])
    return by_id, known_matches


def _combine_claims(claims, *, message_conflict=False):
    if not claims:
        return _result('UNKNOWN', ['FIRST_DISPLAY_RECEIPT_MISSING'])
    dimensions = [claim['dimension'] for claim in claims]
    originals = [dimension['evidence'] for dimension in dimensions if 'message_id' in dimension['evidence']]
    firsts = {tuple(original[key] for key in _FIRST_IDENTITY_FIELDS) for original in originals}
    actual_starts = {original['actual_kickoff_at'] for original in originals if 'actual_kickoff_at' in original}
    if message_conflict or len(firsts) > 1 or len(actual_starts) > 1:
        return _result('FAIL', ['CONFLICTING_FIRST_DISPLAY_RECEIPTS'], evidence={'claims': originals})
    failed = [dimension for dimension in dimensions if dimension['status'] == 'FAIL']
    if failed:
        return _result('FAIL', list(dict.fromkeys(reason for term in failed for reason in term['reasons'])),
                       evidence=failed[0]['evidence'])
    return next((claim for claim in claims if claim['dimension']['status'] == 'PASS'), claims[0])


def _selection_window(selection, rank, match_id):
    try:
        verify(selection)
        payload, fixture = selection['payload'], selection['fixture']
        item, error = ordered_selections(payload.get('top3'))[rank - 1]
        _require(selection.get('track') == 'top3-selection' and type(selection.get('revision')) is int
                 and selection['revision'] == 1 and selection.get('previous_sha256') is None
                 and selection_batch_id(payload, fixture) == selection['match_id']
                 and not error and item is not None and item['match_id'] == match_id,
                 'FIRST_DISPLAY_SELECTION_FREEZE_CONFLICT')
        _, deadline = prematch_window(selection)
        return aware(selection['recorded_at']), deadline
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        raise _EvidenceProblem('FIRST_DISPLAY_SELECTION_FREEZE_CONFLICT') from exc


class DisplayReceiptResolver:
    """Share bundle-wide message checks and one review cutoff across both display scopes."""

    def __init__(self, records, receipts=None, *, as_of=None):
        self._records = records
        self._as_of = _review_time(as_of)
        self._destinations, self._by_match, self._selection_entries = _index_bundle(receipts)
        self._conflicts = _conflicting_receipts(self._by_match, self._selection_entries, self._destinations, self._as_of)
        self._ordinary_displays = {}
        self._selection_refs = defaultdict(set)
        for position, entry in enumerate(self._selection_entries):
            declared = _selection_binding_key(entry.get('selection_binding'))
            if declared is not None:
                self._selection_refs[declared].add(position)
            first = entry.get('first_delivery')
            raw_first = first.get('raw') if isinstance(first, dict) else None
            if isinstance(raw_first, dict) and isinstance(raw_first.get('slot'), str):
                self._selection_refs[raw_first['slot']].add(position)

    @cached_property
    def _freezes(self):
        return _index_records(self._records)

    def _resolve_claims(self, match_id, entries, *, selection_binding=None, selection_window=None):
        by_id, _ = self._freezes
        attempts = [
            _review_receipt(entry, match_id, by_id, self._destinations, self._as_of,
                            selection_binding=selection_binding, selection_window=selection_window)
            for entry in entries
        ]
        return _combine_claims(attempts, message_conflict=any(id(entry) in self._conflicts for entry in entries))

    def first_display(self, *, match_ids=None):
        """Resolve one actual first display per ordinary match."""
        _, known_matches = self._freezes
        requested = dict.fromkeys(sorted(known_matches | self._by_match.keys()) if match_ids is None else match_ids)
        for mid in requested:
            if mid not in self._ordinary_displays:
                self._ordinary_displays[mid] = self._resolve_claims(mid, self._by_match.get(mid, ()))
        return {mid: self._ordinary_displays[mid] for mid in requested}

    def selection_display(self, *, selection, rank, match_id):
        """Resolve a first-version selection seat, returning None if it has no receipt."""
        if not self._selection_entries:
            return None
        binding = _selection_binding(selection, rank)
        declared = self._selection_refs.get(_selection_binding_key(binding), set())
        asserted = self._selection_refs.get(_selection_slot(binding), set())
        if not (declared or asserted):
            return None
        try:
            window = _selection_window(selection, rank, match_id)
        except _EvidenceProblem as exc:
            return _result(exc.status, [str(exc)])

        entries = [self._selection_entries[position] for position in sorted(declared | asserted)]
        return self._resolve_claims(match_id, entries, selection_binding=binding, selection_window=window)


def _display_resolver(records, receipts, as_of):
    if isinstance(receipts, DisplayReceiptResolver):
        if as_of is not None and _review_time(as_of) != receipts._as_of:
            raise ValueError('first-display resolver uses a different review time')
        return receipts
    return DisplayReceiptResolver(records, receipts, as_of=as_of)


def resolve_first_display(records, receipts=None, *, match_ids=None, as_of=None):
    """Resolve one actual first display per match using the complete verified freeze archive.

    Accept raw freeze dictionaries or the archive iterator's record wrappers.
    The certified first event can pin any revision. Missing evidence remains UNKNOWN,
    and conflicting evidence fails without falling forward to a later display.
    Pass a prepared resolver as receipts to reuse its archive and review cutoff.
    """
    return _display_resolver(records, receipts, as_of).first_display(match_ids=match_ids)


def resolve_selection_display(records, receipts=None, *, selection, rank, match_id, as_of=None):
    """Resolve an independent selection first event using the same bundle-wide checks."""
    if receipts is None or (isinstance(receipts, dict) and receipts.get('selection_receipts', []) == []):
        return None
    resolver = _display_resolver(records, receipts, as_of)
    return resolver.selection_display(selection=selection, rank=rank, match_id=match_id)
