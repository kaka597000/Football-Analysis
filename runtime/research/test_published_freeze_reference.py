"""Archive-based fixture coverage for published model source bindings."""

import copy
from datetime import timedelta
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

RUNTIME = Path(__file__).resolve().parents[1]
for path in (str(RUNTIME.parent), str(RUNTIME)):
    if path not in sys.path:
        sys.path.insert(0, path)

from runtime.research import analysis_freeze as af
from runtime.research import freeze_archive_review as far
from runtime.research.published_freeze_reference import published_model_reference
from runtime.research.test_freeze_archive_review import _make_fixture, _make_payload


def make_published_freezes(root, fixture, *, model_payload=None, published_payload=None, bind=True):
    """Save a Sharp original and its separately ordered comprehensive publication."""
    if model_payload is None:
        model_payload = _make_payload(comp=fixture['competition'], primary='1-1', top3=('1-1', '1-0', '2-0'))
    model = af.save(model_payload, fixture, stage='prematch', track=far.DEFAULT_SINGLE_MODEL_TRACK, root=root)
    published_fixture = dict(fixture, cutoff_at=model['recorded_at'])
    payload = {'primary': '2-1', 'displayed_top3': ['2-1', '1-1', '2-0']}
    if bind:
        payload['single_model_reference'] = model
    payload.update(published_payload or {})
    published = af.save(payload, published_fixture, stage='prematch', track='comprehensive', root=root)
    index = _verified_index(root)
    return index[model['sha256']], index[published['sha256']]


def _verified_index(root):
    return {item['record']['record_sha256']: item['record'] for item in far.iter_freeze_records(root)}


def _replace_as_historical_freeze(root, record):
    """Exercise previously retained malformed evidence through the normal archive reader."""
    scope = af.digest({key: record[key] for key in ('match_id', 'stage', 'track')})
    record.pop('record_sha256')
    record['record_sha256'] = af.digest(record)
    (root / scope / f"{record['revision']:06d}.json").write_bytes(af.encoded(record))
    return _verified_index(root)


class PublishedFreezeReferenceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.fixture = _make_fixture('espn:100', 'eng.1', 'Arsenal', 'Everton')
        self.model, self.published = make_published_freezes(self.root, self.fixture)

    def test_uses_exact_sharp_source_archived_with_comprehensive_delivery(self):
        index = _verified_index(self.root)
        for target in (self.model, self.published):
            with self.subTest(track=target['track']):
                source, reasons = published_model_reference(target, index)
                self.assertIs(source, index[self.model['record_sha256']])
                self.assertEqual(reasons, [])
        self.assertEqual(self.model['payload']['primary'], '1-1')
        self.assertEqual(self.published['payload']['primary'], '2-1')

    def test_missing_references_never_read_the_original_receipt_path(self):
        index = {self.published['record_sha256']: self.published}
        with patch.object(Path, 'read_text', side_effect=AssertionError('unverified receipt path read')):
            self.assertEqual(published_model_reference(self.published, index), (None, ['PUBLISHED_MODEL_ARCHIVE_MISSING']))
        _, unbound = make_published_freezes(self.root, self.fixture, bind=False)
        self.assertEqual(published_model_reference(unbound, _verified_index(self.root)),
                         (None, ['PUBLISHED_MODEL_REFERENCE_MISSING']))

    def test_archived_fixture_must_preserve_team_direction_competition_and_kickoff(self):
        for changes in (
            {'home': 'Everton', 'away': 'Arsenal'},
            {'home_name': 'Fulham'},
            {'match_id': 'espn:101'},
            {'competition': 'eng.2'},
            {'kickoff_at': (af.aware(self.fixture['kickoff_at']) + timedelta(minutes=1)).isoformat()},
        ):
            with self.subTest(changes=changes):
                historical = copy.deepcopy(self.published)
                historical['fixture'].update(changes)
                index = _replace_as_historical_freeze(self.root, historical)
                source, reasons = published_model_reference(historical, index)
                self.assertIsNone(source)
                self.assertIn('PUBLISHED_MODEL_FIXTURE_IDENTITY_CONFLICT', reasons)

    def test_rejects_temporally_unavailable_model(self):
        historical = copy.deepcopy(self.published)
        historical['fixture']['cutoff_at'] = (af.aware(self.model['recorded_at']) - timedelta(seconds=1)).isoformat()
        index = _replace_as_historical_freeze(self.root, historical)
        self.assertEqual(published_model_reference(historical, index),
                         (None, ['PUBLISHED_MODEL_REFERENCE_UNAVAILABLE_AT_CUTOFF']))

    def test_requires_freeze_id_and_rejects_ambiguous_or_legacy_references(self):
        direct = self.published['payload']['single_model_reference']
        cases = (
            ({'single_model_reference': {'sha256': direct['sha256']}}, 'PUBLISHED_MODEL_REFERENCE_INVALID'),
            ({'model_reference': dict(direct, freeze_id='different')}, 'PUBLISHED_MODEL_REFERENCE_AMBIGUOUS'),
            ({'current_test_reference': direct}, 'PUBLISHED_MODEL_REFERENCE_AMBIGUOUS'),
            ({'current_test_reference': direct, 'single_model_reference': None}, 'PUBLISHED_MODEL_LEGACY_DUAL_MODEL'),
        )
        for changes, expected in cases:
            with self.subTest(expected=expected):
                historical = copy.deepcopy(self.published)
                historical['payload'].update(changes)
                index = _replace_as_historical_freeze(self.root, historical)
                self.assertEqual(published_model_reference(historical, index), (None, [expected]))


if __name__ == '__main__':
    unittest.main()
