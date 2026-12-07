from copy import deepcopy
from datetime import timedelta, timezone
from hashlib import sha256
import json
from pathlib import Path
import sys
import tempfile
import unittest

RUNTIME = Path(__file__).resolve().parents[1]
if str(RUNTIME) not in sys.path:
    sys.path.insert(0, str(RUNTIME))

from research.analysis_freeze import aware, digest
from research.chat_display_readback import prepare
from research.display_delivery import SCHEMA as AUTHORED_SCHEMA, display_slot
from research.first_display_evidence import (
    BEIJING, SCHEMA, DisplayReceiptResolver, load_display_receipts, resolve_first_display, resolve_selection_display,
    selection_display_slot,
)


def _seal(record):
    record.pop('record_sha256', None)
    record['record_sha256'] = digest(record)
    return record


def make_display_freeze(*, match_id='espn:eng.1:123', revision=1, previous=None, track='sharp-consensus-kernel'):
    scope = dict(match_id=match_id, track=track, stage='prematch')
    fixture = dict(match_id=match_id, competition='eng.1', cohort='eng.1:league', stage='regular',
                   home='Team A', away='Team B', identity_verified=True, score_basis='regulation_90',
                   cutoff_at='2026-01-21T16:00:00+08:00', kickoff_at='2026-01-21T20:00:00+08:00')
    payload = dict(status='AVAILABLE', primary='0-0' if revision == 1 else '1-1',
                   top3=['0-0', '1-1', '1-0'], wdl='draw',
                   full_win_total={'line': 3.5, 'strict_full_win_direction': 'over'})
    return _seal(dict(scope, schema='WCPP-ISSUED-FREEZE-1', fixture=fixture, payload=payload,
                      freeze_id=f'{digest(scope)[:16]}-v{revision:06d}', revision=revision,
                      recorded_at=(aware(fixture['cutoff_at']) + timedelta(minutes=revision)).isoformat(),
                      previous_sha256=previous['record_sha256'] if previous else None,
                      evaluation_slot='FIRST_PREMATCH' if revision == 1 else 'SEPARATE_REVISION_OR_STAGE',
                      model_promotion=False))


def _artifact(raw, source, read_at):
    return dict(source_id=source, read_at=read_at.isoformat(), sha256=digest(raw), raw=raw)


def make_display_receipts(record, *, primary='2-1', alternatives=('1-1', '2-0'), wdl='主胜', total='小 2.5',
                          sent_at=None, actual_kickoff_at=None, message_id=None, body=None):
    """Build synthetic service exports for unwired-channel tests."""
    fixture = record['fixture']
    mid = record['match_id']
    recorded = aware(record['recorded_at'])
    planned = aware(fixture['kickoff_at'])
    sent = aware(sent_at) if isinstance(sent_at, str) else sent_at or recorded + (planned - recorded) / 2
    actual = aware(actual_kickoff_at) if isinstance(actual_kickoff_at, str) else actual_kickoff_at or planned
    destination = dict(channel='chatgpt', room_id='synthetic-room', author_id='synthetic-author')
    message_id = message_id or 'synthetic-original-' + record['freeze_id']
    if body is None:
        scores = '第一比分：' + (primary if primary is not None else '待定')
        for i, backup in enumerate(alternatives):
            label = ('备选一', '备选二')[i]
            scores += f'；{label}：{backup}'
        stamp = recorded.astimezone(BEIJING)
        lines = [f'赛事 {mid}', scores, f"冻结 {record['freeze_id']}（北京时间 {stamp:%Y-%m-%d %H:%M:%S}）"]
        if wdl is not None:
            lines.append('胜平负：' + wdl)
        if total is not None:
            lines.append('实际大小球：' + total)
        body = '\n'.join(lines)
    readback = dict(room_id=destination['room_id'], partial=False,
                    message=dict(destination, author='aeon', message_id=message_id, sent_at=sent.isoformat(),
                                 deleted_at=None, content={'text': body}))
    first = dict(destination, status='DELIVERED', slot=display_slot(mid), message_id=message_id,
                 delivered_at=sent.isoformat(), original_body_sha256=sha256(body.encode('utf-8')).hexdigest(),
                 **{key: record[key] for key in ('match_id', 'track', 'freeze_id', 'revision', 'record_sha256')})
    kickoff = dict({key: fixture[key] for key in ('match_id', 'competition', 'home', 'away')},
                   actual_kickoff_at=actual.isoformat())
    entry = dict(match_id=mid, message_readback=_artifact(readback, 'read-only-message-store', sent),
                 first_delivery=_artifact(first, 'independent-slot-index', sent),
                 actual_kickoff=_artifact(kickoff, 'official-start-report', actual))
    return dict(schema=SCHEMA, authorized_destinations=[destination], receipts=[entry])


def make_selection_display_receipts(record, selection, rank, **options):
    """Build an independent selected-seat delivery with its visible binding."""
    slot = selection_display_slot(selection, rank)
    options.setdefault('message_id', 'synthetic-selection-' + slot)
    bundle = make_display_receipts(record, **options)
    entry = bundle['receipts'].pop()
    binding = dict(batch_id=selection['match_id'], freeze_id=selection['freeze_id'],
                   record_sha256=selection['record_sha256'], rank=rank)
    entry['selection_binding'] = binding
    first, readback = entry['first_delivery'], entry['message_readback']
    first['raw']['slot'] = slot
    if options.get('body') is None:
        content = readback['raw']['message']['content']
        content['text'] += '\n精选批次 {batch_id} / {freeze_id} / {record_sha256} / 席位 {rank}'.format(**binding)
        first['raw']['original_body_sha256'] = sha256(content['text'].encode('utf-8')).hexdigest()
        readback['sha256'] = digest(readback['raw'])
    first['sha256'] = digest(first['raw'])
    bundle['selection_receipts'] = [entry]
    return bundle


def _selection_freeze(batch_id, *members, recorded_at='2026-01-21T17:00:00+08:00', previous=None):
    revision = previous['revision'] + 1 if previous else 1
    record = make_display_freeze(match_id=batch_id, revision=revision, previous=previous, track='top3-selection')
    record['recorded_at'] = recorded_at
    record['fixture'].update(batch_id=batch_id, kickoff_at=min(member['fixture']['kickoff_at'] for member in members))
    record['payload'] = dict(batch_id=batch_id, top3=[{'match_id': member['match_id'], 'rank': rank}
                                                     for rank, member in enumerate(members, 1)])
    return _seal(record)


class FirstDisplayEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.first = make_display_freeze()
        self.second = make_display_freeze(revision=2, previous=self.first)
        self.mid = self.first['match_id']

    def review(self, bundle=None, *, records=None):
        records = records if records is not None else [self.first, {'record': self.second}]
        return resolve_first_display(records, bundle, match_ids=[self.mid], as_of='2026-01-22T00:00:00+08:00')[self.mid]

    def test_first_real_display_can_bind_second_model_freeze(self):
        other_track = make_display_freeze(track='comprehensive')
        verified = self.review(make_display_receipts(self.second), records=[self.first, other_track, self.second])
        self.assertEqual(verified['dimension']['status'], 'PASS')
        self.assertEqual(verified['record_sha256'], self.second['record_sha256'])
        self.assertEqual(verified['dimension']['evidence']['revision'], 2)
        self.assertTrue(verified['dimension']['evidence']['sent_at'].endswith('+08:00'))
        self.assertEqual(verified['picks'], dict(primary='2-1', top3=['2-1', '1-1', '2-0'], wdl='home',
                                                total_line=2.5, total_direction='under'))
        self.assertEqual(self.first['payload']['primary'], '0-0')

    def test_missing_or_partial_evidence_stays_unknown(self):
        self.assertEqual(self.review()['dimension']['status'], 'UNKNOWN')
        for key in ('first_delivery', 'message_readback', 'actual_kickoff'):
            with self.subTest(key=key):
                bundle = make_display_receipts(self.second)
                bundle['receipts'][0].pop(key)
                bundle['receipts'][0]['publication'] = {'status': 'DELIVERED'}
                self.assertEqual(self.review(bundle)['dimension']['status'], 'UNKNOWN')
        bundle = make_display_receipts(self.second)
        readback = bundle['receipts'][0]['message_readback']
        readback['raw']['partial'] = True
        readback['sha256'] = digest(readback['raw'])
        self.assertEqual(self.review(bundle)['dimension']['status'], 'UNKNOWN')

    def test_reference_or_revision_rebinding_fails_even_with_recomputed_artifact_hash(self):
        for field, value in (('match_id', 'espn:eng.1:987'), ('track', 'comprehensive'), ('revision', True),
                             ('revision', 1), ('freeze_id', self.first['freeze_id']),
                             ('record_sha256', self.first['record_sha256']), ('slot', 'foreign-slot')):
            with self.subTest(field=field, value=value):
                bundle = make_display_receipts(self.second)
                event = bundle['receipts'][0]['first_delivery']
                event['raw'][field] = value
                event['sha256'] = digest(event['raw'])
                self.assertEqual(self.review(bundle)['dimension']['status'], 'FAIL')
        corrupted = deepcopy(self.second)
        corrupted['payload']['primary'] = '5-5'
        row = self.review(make_display_receipts(self.second), records=[self.first, corrupted])
        self.assertEqual(row['dimension']['reasons'], ['FIRST_SLOT_FREEZE_CONFLICT'])

    def test_original_edit_and_asserted_display_offset_are_rejected(self):
        bundle = make_display_receipts(self.second)
        readback = bundle['receipts'][0]['message_readback']
        readback['raw']['message']['content']['text'] = readback['raw']['message']['content']['text'].replace('2-1', '5-5')
        self.assertEqual(self.review(bundle)['dimension']['reasons'], ['MESSAGE_READBACK_INTEGRITY_CONFLICT'])
        readback['sha256'] = digest(readback['raw'])
        self.assertEqual(self.review(bundle)['dimension']['reasons'], ['FIRST_SLOT_AND_ORIGINAL_MESSAGE_CONFLICT'])
        bundle = make_display_receipts(self.second)
        first = bundle['receipts'][0]['first_delivery']
        first['raw']['ordered_scores'] = ['5-5', '1-1', '2-0']
        first['sha256'] = digest(first['raw'])
        self.assertEqual(self.review(bundle)['dimension']['reasons'], ['FIRST_SLOT_DISPLAY_CONTENT_CONFLICT'])

    def test_destination_and_reader_independence(self):
        bundle = make_display_receipts(self.second)
        bundle['authorized_destinations'][0]['room_id'] = 'different-authorized-room'
        self.assertEqual(self.review(bundle)['dimension']['reasons'], ['DISPLAY_DESTINATION_NOT_AUTHORIZED'])
        bundle = make_display_receipts(self.second)
        entry = bundle['receipts'][0]
        entry['first_delivery']['source_id'] = entry['message_readback']['source_id']
        self.assertEqual(self.review(bundle)['dimension']['reasons'], ['FIRST_SLOT_AND_MESSAGE_SOURCE_NOT_INDEPENDENT'])

    def test_report_source_fingerprints_exclude_local_paths(self):
        bundle = make_display_receipts(self.second)
        entry = bundle['receipts'][0]
        paths = {
            'message_readback': '/Users/reviewer/chat/original.json',
            'first_delivery': r'C:\Users\reviewer\first-slot.json',
            'actual_kickoff': '/workspace/official-kickoff.json',
        }
        for artifact, source in paths.items():
            entry[artifact]['source_id'] = source
        row = self.review(bundle)
        self.assertEqual(row['dimension']['status'], 'PASS')
        report = json.dumps(row)
        for artifact, source in paths.items():
            self.assertNotIn(source, report)
            self.assertNotIn(source.split('/')[-1].split('\\')[-1], report)
            self.assertEqual(row['dimension']['evidence'][f'{artifact}_source_sha256'],
                             sha256(source.encode('utf-8')).hexdigest())

    def test_actual_and_planned_kickoff_and_freeze_boundaries(self):
        planned = aware(self.second['fixture']['kickoff_at'])
        recorded = aware(self.second['recorded_at'])
        cases = ((recorded, planned, 'DISPLAY_SENT_BEFORE_OR_AT_FREEZE'),
                 (recorded - timedelta(seconds=1), planned, 'DISPLAY_SENT_BEFORE_OR_AT_FREEZE'),
                 (planned, planned + timedelta(minutes=1), 'DISPLAY_SENT_AT_OR_AFTER_PLANNED_KICKOFF'),
                 (planned - timedelta(minutes=1), planned - timedelta(minutes=1),
                  'DISPLAY_SENT_AT_OR_AFTER_ACTUAL_KICKOFF'))
        for sent, actual, reason in cases:
            with self.subTest(reason=reason):
                bundle = make_display_receipts(self.second, sent_at=sent, actual_kickoff_at=actual)
                self.assertEqual(self.review(bundle)['dimension']['reasons'], [reason])
        bundle = make_display_receipts(self.second, actual_kickoff_at=planned + timedelta(days=1))
        results = resolve_first_display([self.second], bundle, as_of=planned + timedelta(days=2))
        self.assertEqual(results[self.mid]['dimension']['status'], 'PASS')

    def test_equivalent_service_clock_offsets_and_as_of_read_boundaries(self):
        bundle = make_display_receipts(self.second)
        entry = bundle['receipts'][0]
        readback = entry['message_readback']
        sent = aware(readback['raw']['message']['sent_at'])
        readback['raw']['message']['sent_at'] = sent.astimezone(timezone.utc).isoformat()
        readback['sha256'] = digest(readback['raw'])
        self.assertEqual(self.review(bundle)['dimension']['status'], 'PASS')
        historical = resolve_first_display([self.second], bundle, as_of=sent + timedelta(seconds=1))
        self.assertEqual(historical[self.mid]['dimension']['reasons'], ['ACTUAL_KICKOFF_PROOF_MISSING'])
        with self.assertRaisesRegex(ValueError, 'timezone'):
            resolve_first_display([self.second], bundle, as_of=sent.replace(tzinfo=None))

    def test_complete_abstention_and_partial_display_do_not_inherit_model_picks(self):
        bundle = make_display_receipts(self.second, primary=None, alternatives=(), wdl=None, total=None)
        row = self.review(bundle)
        self.assertEqual(row['dimension']['status'], 'PASS')
        self.assertEqual(row['picks'], dict(primary=None, top3=[], wdl=None, total_line=None, total_direction=None))
        for alternatives in ((), ('2-1', '2-0'), ('1-1',)):
            with self.subTest(alternatives=alternatives):
                bundle = make_display_receipts(self.second, alternatives=alternatives, wdl='客胜', total='大 2.75')
                self.assertEqual(self.review(bundle)['picks'], dict(primary='2-1', top3=[], wdl='away',
                                                                   total_line=2.75, total_direction='over'))

    def test_repeated_first_proof_is_idempotent_but_conflicting_firsts_fail(self):
        bundle = make_display_receipts(self.second)
        bundle['receipts'].append(deepcopy(bundle['receipts'][0]))
        self.assertEqual(self.review(bundle)['dimension']['status'], 'PASS')
        competing = make_display_receipts(self.first)
        competing['receipts'][0].pop('message_readback')
        bundle['receipts'].extend(competing['receipts'])
        self.assertEqual(self.review(bundle)['dimension']['reasons'], ['CONFLICTING_FIRST_DISPLAY_RECEIPTS'])

    def test_one_service_message_cannot_have_conflicting_original_bodies(self):
        other = make_display_freeze(match_id='espn:eng.1:456')
        original = dict(message_id='shared-service-message', sent_at='2026-01-21T18:06:00+08:00')
        bundle = make_display_receipts(self.second, **original)
        bundle['receipts'].extend(make_display_receipts(other, **original)['receipts'])
        result = resolve_first_display([self.second, other], bundle, as_of='2026-01-22T00:00:00+08:00')
        self.assertEqual({mid: row['dimension']['status'] for mid, row in result.items()},
                         {self.mid: 'FAIL', other['match_id']: 'FAIL'})
        filtered = self.review(bundle, records=[self.second])
        self.assertEqual(filtered['dimension'], result[self.mid]['dimension'])
        self.assertEqual(filtered['dimension']['reasons'], ['CONFLICTING_FIRST_DISPLAY_RECEIPTS'])

    def test_one_service_message_can_prove_two_original_fixture_blocks(self):
        other = make_display_freeze(match_id='espn:eng.1:456')
        sent = '2026-01-21T18:06:00+08:00'
        first_body = make_display_receipts(self.second)['receipts'][0]['message_readback']['raw']['message']['content']['text']
        other_body = make_display_receipts(other)['receipts'][0]['message_readback']['raw']['message']['content']['text']
        body = first_body + '\n\n' + other_body
        bundle = make_display_receipts(self.second, message_id='shared-service-message', sent_at=sent, body=body)
        other_bundle = make_display_receipts(other, message_id='shared-service-message', sent_at=sent, body=body)
        bundle['receipts'].extend(other_bundle['receipts'])
        result = resolve_first_display([self.second, other], bundle, as_of='2026-01-22T00:00:00+08:00')
        self.assertEqual({mid: row['dimension']['status'] for mid, row in result.items()},
                         {self.mid: 'PASS', other['match_id']: 'PASS'})

    def test_selected_batch_and_rank_come_only_from_this_visible_original_block(self):
        body = make_display_receipts(self.second)['receipts'][0]['message_readback']['raw']['message']['content']['text']
        checksum = 'd' * 64
        freeze_id = '0123456789abcdef-v000001'
        marker = f'精选批次 night/1 / {freeze_id} / {checksum} / 席位 2'
        expected = dict(batch_id='night/1', freeze_id=freeze_id, record_sha256=checksum, rank=2)
        for extended, binding in ((body + '\n' + marker, expected), (body, None),
                                  (body + '\n<!--' + marker + '-->', None),
                                  (body + '\n\n赛事 other\n' + marker, None),
                                  (body + '\n' + marker + '\n' + marker, None)):
            receipt = self.review(make_display_receipts(self.second, body=extended))
            self.assertEqual(receipt['dimension']['status'], 'PASS')
            self.assertEqual(receipt.get('selection_binding'), binding)

    def selection_review(self, bundle, selection, rank=1):
        return resolve_selection_display([self.first, {'record': self.second}], bundle, selection=selection,
                                         rank=rank, match_id=self.mid, as_of='2026-01-22T00:00:00+08:00')

    def test_ordinary_and_selection_receipts_agree_on_the_original_message(self):
        selection = _selection_freeze('night/1', self.second)
        sent = aware('2026-01-21T18:06:00+08:00')
        original = dict(message_id='shared-service-message', sent_at=sent)
        selected = make_selection_display_receipts(self.second, selection, 1, **original)
        selected_entry = selected['selection_receipts'][0]
        body = selected_entry['message_readback']['raw']['message']['content']['text']
        cases = (
            ('distinct ID', dict(original, message_id='distinct-service-message'), 'PASS'),
            ('same original', dict(original, body=body, sent_at=sent.astimezone(timezone.utc)), 'PASS'),
            ('different body', original, 'FAIL'),
            ('different time', dict(original, body=body, sent_at=sent + timedelta(seconds=1)), 'FAIL'),
            ('different author', dict(original, body=body), 'FAIL'),
        )
        for label, options, expected in cases:
            with self.subTest(label=label):
                bundle = make_display_receipts(self.second, **options)
                bundle['selection_receipts'] = deepcopy(selected['selection_receipts'])
                if label == 'different author':
                    entry = bundle['receipts'][0]
                    alternate_author = 'another-authorized-author'
                    first, readback = entry['first_delivery'], entry['message_readback']
                    first['raw']['author_id'] = readback['raw']['message']['author_id'] = alternate_author
                    first['sha256'], readback['sha256'] = digest(first['raw']), digest(readback['raw'])
                    bundle['authorized_destinations'].append(dict(bundle['authorized_destinations'][0],
                                                                  author_id=alternate_author))
                resolver = DisplayReceiptResolver([self.second], bundle, as_of='2026-01-22T00:00:00+08:00')
                ordinary = resolve_first_display([], resolver, match_ids=[self.mid])[self.mid]
                selected_seat = resolve_selection_display([], resolver, selection=selection, rank=1, match_id=self.mid)
                for claim in (ordinary, selected_seat):
                    self.assertEqual(claim['dimension']['status'], expected)
                    if expected == 'FAIL':
                        self.assertEqual(claim['dimension']['reasons'], ['CONFLICTING_FIRST_DISPLAY_RECEIPTS'])
                        self.assertIsNone(claim['record_sha256'])
                        self.assertIsNone(claim['picks']['primary'])

    def test_hidden_selection_receipts_expose_conflicts_when_each_original_is_available(self):
        other = make_display_freeze(match_id='espn:eng.1:456')
        selection = _selection_freeze('night/1', self.second)
        hidden = _selection_freeze('night/2', self.second, other)
        original = dict(message_id='shared-service-message', sent_at='2026-01-21T18:06:00+08:00')
        bundle = make_selection_display_receipts(self.second, selection, 1, **original)
        competing = make_selection_display_receipts(other, hidden, 2, **original)['selection_receipts'][0]
        conflict_read = aware('2026-01-22T01:00:00+08:00')
        for artifact in ('message_readback', 'first_delivery'):
            with self.subTest(artifact=artifact):
                hidden_entry = {key: deepcopy(competing[key]) for key in ('match_id', 'selection_binding', artifact)}
                hidden_entry[artifact]['read_at'] = conflict_read.isoformat()
                receipts = dict(bundle, selection_receipts=[*bundle['selection_receipts'], hidden_entry])
                for as_of, status in ((conflict_read - timedelta(microseconds=1), 'PASS'), (conflict_read, 'FAIL')):
                    claim = resolve_selection_display([self.second], receipts, selection=selection, rank=1,
                                                      match_id=self.mid, as_of=as_of)
                    self.assertEqual(claim['dimension']['status'], status)

    def test_unauthorized_or_invalid_original_cannot_implicate_a_valid_message(self):
        selection = _selection_freeze('night/1', self.second)
        original = dict(message_id='shared-service-message', sent_at='2026-01-21T18:06:00+08:00')
        bundle = make_display_receipts(self.second, **original)
        competing = make_selection_display_receipts(self.second, selection, 1, **original)['selection_receipts'][0]
        for problem in ('unauthorized', 'bad integrity', 'missing source'):
            with self.subTest(problem=problem):
                entry = deepcopy(competing)
                first, readback = entry['first_delivery'], entry['message_readback']
                if problem == 'unauthorized':
                    first['raw']['author_id'] = readback['raw']['message']['author_id'] = 'unauthorized-author'
                    first['sha256'], readback['sha256'] = digest(first['raw']), digest(readback['raw'])
                elif problem == 'bad integrity':
                    first['sha256'] = readback['sha256'] = '0' * 64
                else:
                    first['source_id'] = readback['source_id'] = ''
                receipts = dict(bundle, selection_receipts=[entry])
                self.assertEqual(self.review(receipts)['dimension']['status'], 'PASS')
                self.assertEqual(self.selection_review(receipts, selection)['dimension']['status'], 'FAIL')

    def test_first_match_display_and_cross_batch_selection_deliveries_are_independent(self):
        other = make_display_freeze(match_id='espn:eng.1:456')
        night_a, night_b = _selection_freeze('night/1', self.second), _selection_freeze('night/2', other, self.second)
        bundle = make_display_receipts(self.first, primary='1-1', alternatives=('1-0', '2-0'),
                                       sent_at='2026-01-21T16:15:00+08:00')
        later_a = make_selection_display_receipts(self.second, night_a, 1, sent_at='2026-01-21T18:00:00+08:00')
        later_b = make_selection_display_receipts(self.second, night_b, 2, sent_at='2026-01-21T18:20:00+08:00',
                                                  primary='3-1', alternatives=('2-0', '1-1'))
        bundle['selection_receipts'] = later_a['selection_receipts'] + later_b['selection_receipts']
        ordinary = self.review(bundle)
        self.assertEqual(ordinary['picks']['primary'], '1-1')
        self.assertEqual(ordinary['record_sha256'], self.first['record_sha256'])
        self.assertIsNone(ordinary['selection_binding'])
        for selection, rank, score in ((night_a, 1, '2-1'), (night_b, 2, '3-1')):
            receipt = self.selection_review(bundle, selection, rank)
            self.assertEqual(receipt['dimension']['status'], 'PASS')
            self.assertEqual(receipt['picks']['primary'], score)
            self.assertEqual(receipt['selection_binding']['record_sha256'], selection['record_sha256'])
            self.assertEqual(receipt['selection_binding']['rank'], rank)
            self.assertEqual(receipt['dimension']['evidence']['slot'], selection_display_slot(selection, rank))
        self.assertNotEqual(selection_display_slot(night_a, 1), display_slot(self.mid))
        self.assertNotEqual(selection_display_slot(night_a, 1), selection_display_slot(night_b, 2))
        self.assertEqual(self.review(later_a)['dimension']['status'], 'UNKNOWN')

    def test_selection_delivery_needs_a_matching_visible_seat_marker(self):
        selection = _selection_freeze('night/1', self.second)
        other = _selection_freeze('night/2', self.second)
        ordinary = make_display_receipts(self.second)
        original = ordinary['receipts'][0]['message_readback']['raw']['message']['content']['text']
        matching = make_selection_display_receipts(self.second, selection, 1)
        match_body = matching['selection_receipts'][0]['message_readback']['raw']['message']['content']['text']
        conflicting = make_selection_display_receipts(self.second, other, 1)
        other_body = conflicting['selection_receipts'][0]['message_readback']['raw']['message']['content']['text']
        marker = match_body.splitlines()[-1]
        for raw in (original, other_body, original + '\n<!--' + marker + '-->', match_body + '\n' + marker):
            bundle = make_selection_display_receipts(self.second, selection, 1, body=raw)
            with self.subTest(raw=raw):
                self.assertEqual(self.selection_review(bundle, selection)['dimension']['reasons'],
                                 ['FIRST_DISPLAY_SELECTION_BINDING_MISMATCH'])
        compatible = make_display_receipts(self.second, body=match_body)
        self.assertEqual(self.review(compatible)['selection_binding']['record_sha256'], selection['record_sha256'])
        self.assertIsNone(self.selection_review(compatible, selection))

    def test_replayed_selection_receipts_do_not_override_conflicts_in_the_same_slot(self):
        selection = _selection_freeze('night/1', self.second)
        bundle = make_selection_display_receipts(self.second, selection, 1)
        entries = bundle['selection_receipts']
        entries.append(deepcopy(entries[0]))
        self.assertEqual(self.selection_review(bundle, selection)['dimension']['status'], 'PASS')
        late = make_selection_display_receipts(self.second, selection, 1, message_id='second-synthetic-delivery')
        late['selection_receipts'][0].pop('message_readback')
        entries.extend(late['selection_receipts'])
        self.assertEqual(self.selection_review(bundle, selection)['dimension']['reasons'],
                         ['CONFLICTING_FIRST_DISPLAY_RECEIPTS'])

    def test_selection_event_requires_its_scoped_slot_exact_rank_and_first_version(self):
        selection = _selection_freeze('night/1', self.second)
        bundle = make_selection_display_receipts(self.second, selection, 1)
        entry = bundle['selection_receipts'][0]
        entry['selection_binding']['rank'] = True
        self.assertEqual(self.selection_review(bundle, selection)['dimension']['reasons'],
                         ['FIRST_DISPLAY_SELECTION_BINDING_MISMATCH'])
        entry['selection_binding']['rank'] = 1
        entry['first_delivery']['raw']['slot'] = display_slot(self.mid)
        entry['first_delivery']['sha256'] = digest(entry['first_delivery']['raw'])
        self.assertEqual(self.selection_review(bundle, selection)['dimension']['reasons'], ['FIRST_SLOT_IDENTITY_CONFLICT'])
        late = _selection_freeze('night/1', self.second, previous=selection)
        later = make_selection_display_receipts(self.second, late, 1)
        self.assertIsNone(self.selection_review(later, selection))
        self.assertEqual(self.selection_review(later, late)['dimension']['reasons'],
                         ['FIRST_DISPLAY_SELECTION_FREEZE_CONFLICT'])

    def test_selection_delivery_checks_selected_freeze_time_and_batch_kickoff(self):
        early_fixture = make_display_freeze(match_id='espn:eng.1:456')
        early_fixture['fixture']['kickoff_at'] = '2026-01-21T18:00:00+08:00'
        _seal(early_fixture)
        selection = _selection_freeze('night/1', self.second, early_fixture)
        for sent, reason in ((selection['recorded_at'], 'FIRST_DISPLAY_AT_OR_BEFORE_SELECTION_FREEZE'),
                             ('2026-01-21T18:00:00+08:00', 'FIRST_DISPLAY_AT_OR_AFTER_BATCH_KICKOFF')):
            bundle = make_selection_display_receipts(self.second, selection, 1, sent_at=sent)
            with self.subTest(sent=sent):
                self.assertEqual(self.selection_review(bundle, selection)['dimension']['reasons'], [reason])

    def test_selection_resolver_without_receipts_does_not_read_the_freeze_archive(self):
        class UnreadableArchive:
            def __iter__(self):
                raise AssertionError('no selection receipt requires reading this archive')

        for no_selection_receipts in (None, make_display_receipts(self.second), {'selection_receipts': []}):
            self.assertIsNone(resolve_selection_display(UnreadableArchive(), no_selection_receipts, selection={},
                                                        rank=1, match_id=self.mid))

    def test_first_slot_needs_unambiguous_fixture_block_in_original_text(self):
        bundle = make_display_receipts(self.second)
        body = bundle['receipts'][0]['message_readback']['raw']['message']['content']['text']
        for changed in (body + '\n\n' + body, body.replace(self.second['freeze_id'], self.first['freeze_id']),
                        '赛事 different-match\n' + body.split('\n', 1)[1], '<!--\n' + body + '\n-->',
                        body.replace('备选一：1-1', '第一比分：5-5')):
            with self.subTest(changed=changed):
                bundle = make_display_receipts(self.second, body=changed)
                self.assertEqual(self.review(bundle)['dimension']['reasons'], ['ORIGINAL_DISPLAY_BLOCK_CONFLICT'])

    def test_legacy_authored_block_reuses_exact_staged_body_validation(self):
        record = make_display_freeze(track='comprehensive')
        first, alternatives = '2-1', ['1-1', '2-0']
        record['payload'].update(
            selection_scope='active_reference', primary=first, alternates=alternatives,
            displayed_scores=[first, *alternatives],
            user_facing_row=dict(match_id=self.mid, primary=first, alternates=alternatives),
            authored_stage_scope=dict(competition='eng.1', cohort='eng.1:league', stages=['regular']),
            authored_display=dict(schema=AUTHORED_SCHEMA, status='ISSUED', first=first, alternatives=alternatives,
                                  text='第一比分：2-1；备选一：1-1；备选二：2-0'),
        )
        _seal(record)
        bundle = make_display_receipts(record)
        entry = bundle['receipts'][0]
        body = entry['message_readback']['raw']['message']['content']['text']
        entry['staged'] = prepare([record], body, room_id=bundle['authorized_destinations'][0]['room_id'],
                                  author_id=bundle['authorized_destinations'][0]['author_id'],
                                  at=aware(record['recorded_at']))
        self.assertEqual(self.review(bundle, records=[record])['dimension']['status'], 'PASS')
        entry['staged']['plan_sha256'] = '0' * 64
        self.assertEqual(self.review(bundle, records=[record])['dimension']['reasons'], ['STAGED_DISPLAY_CONFLICT'])

    def test_offline_export_can_match_an_independent_hash_and_reject_duplicate_json_keys(self):
        bundle = make_display_receipts(self.second)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'display-receipts.json'
            raw = json.dumps(bundle, ensure_ascii=False).encode('utf-8')
            path.write_bytes(raw)
            self.assertEqual(load_display_receipts(path, expected_sha256=sha256(raw).hexdigest()), bundle)
            with self.assertRaisesRegex(ValueError, 'independently retained SHA-256'):
                load_display_receipts(path, expected_sha256='0' * 64)
            path.write_bytes(raw.replace(b'"schema": ', b'"schema": null, "schema": ', 1))
            with self.assertRaisesRegex(ValueError, 'duplicate key'):
                load_display_receipts(path)


if __name__ == '__main__':
    unittest.main()
