from copy import deepcopy
from datetime import timedelta, timezone
from hashlib import sha256
import json
from pathlib import Path
import tempfile
import unittest

from research.analysis_freeze import aware, digest
from research.chat_display_readback import prepare
from research.display_delivery import SCHEMA as AUTHORED_SCHEMA, display_slot
from research.first_display_evidence import BEIJING, SCHEMA, load_display_receipts, resolve_first_display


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
        bundle = make_display_receipts(self.second, message_id='shared-service-message')
        bundle['receipts'].extend(make_display_receipts(other, message_id='shared-service-message')['receipts'])
        result = resolve_first_display([self.second, other], bundle, as_of='2026-01-22T00:00:00+08:00')
        self.assertEqual({mid: row['dimension']['status'] for mid, row in result.items()},
                         {self.mid: 'FAIL', other['match_id']: 'FAIL'})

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
