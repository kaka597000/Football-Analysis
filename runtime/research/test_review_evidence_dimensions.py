"""Coverage of independent qualification evidence in review rows."""

import copy
from datetime import timedelta
import json
from pathlib import Path
import sys
import tempfile
import unittest

RUNTIME = Path(__file__).resolve().parents[1]
for path in (str(RUNTIME.parent), str(RUNTIME)):
    if path not in sys.path:
        sys.path.insert(0, path)

from runtime.research import analysis_freeze as af
from runtime.research import freeze_archive_review as far
from runtime.research.review_evidence_dimensions import qualification_dimensions
from runtime.research.test_freeze_archive_review import _ft, _make_fixture, _make_payload


class QualificationDimensionsTests(unittest.TestCase):
    def setUp(self):
        self.match_id = 'espn:100'
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.fixture = _make_fixture(self.match_id, 'eng.1', 'Arsenal', 'Everton')

    def _save(self, *, fixture=None, **payload_fields):
        receipt = af.save(
            _make_payload(comp='eng.1', **payload_fields),
            self.fixture if fixture is None else fixture,
            stage='prematch', track=far.DEFAULT_SINGLE_MODEL_TRACK, root=self.root,
        )
        return next(
            item['record'] for item in far.iter_freeze_records(self.root)
            if item['record']['record_sha256'] == receipt['sha256']
        )

    def _dimensions(self, record, *, result=None, display=None, verified_chain=True, batch_flag=None):
        formal_ok, formal_reasons = far._evaluate_formal_kpi_eligibility(
            record, batch_formal_kpi_eligible=batch_flag,
        )
        return qualification_dimensions(
            record, formal_ok=formal_ok, formal_reasons=formal_reasons,
            certified_result=result, verified_chain=verified_chain, display=display,
        )

    def test_positive_quote_eligibility_and_batch_veto_are_independent_of_other_dimensions(self):
        record = self._save()
        certified = far.certify_result(_ft(self.match_id, 2, 1), expected_fixture=record['fixture'])
        display_ref = {'first_delivery_source': 'delivery-export-100', 'first_delivery_sha256': 'a' * 64}
        display = {'status': 'PASS', 'reasons': [], 'evidence': display_ref}
        dimensions = self._dimensions(record, result=certified, display=display)
        self.assertEqual({key: item['status'] for key, item in dimensions.items()}, dict.fromkeys('QFDR', 'PASS'))
        self.assertEqual(dimensions['Q']['evidence'][0]['source_sha256'], self.fixture['total_quote']['source_sha256'])
        self.assertEqual(dimensions['F']['evidence'][0]['sha256'], record['record_sha256'])
        self.assertEqual(dimensions['D']['evidence'], [display_ref])
        self.assertEqual(dimensions['R']['evidence'][0]['sha256'], af.digest(certified))

        with_veto = self._dimensions(record, result=certified, display=display, batch_flag=False)
        self.assertEqual(with_veto['Q']['status'], 'FAIL')
        self.assertIn('BATCH_FORMAL_KPI_VETOED', with_veto['Q']['reasons'])
        self.assertEqual({key: with_veto[key] for key in 'FDR'}, {key: dimensions[key] for key in 'FDR'})
        with_veto['D']['evidence'][0]['first_delivery_source'] = 'changed'
        self.assertEqual(display_ref['first_delivery_source'], 'delivery-export-100')

    def test_missing_quote_and_proxy_quote_have_distinct_statuses(self):
        unknown = self._dimensions({})['Q']
        self.assertEqual(unknown['status'], 'UNKNOWN')
        self.assertIn('MISSING_EXPLICIT_FORMAL_KPI_TRUE', unknown['reasons'])

        fixture = _make_fixture(self.match_id, 'eng.1', 'Arsenal', 'Everton', include_certified_quote=False)
        missing = self._dimensions(self._save(fixture=fixture))
        self.assertEqual(missing['Q']['status'], 'UNKNOWN')
        self.assertIn('MISSING_CERTIFIED_QUOTE_EVIDENCE', missing['Q']['reasons'])
        self.assertEqual(missing['F']['status'], 'PASS')

        proxy = copy.deepcopy(self.fixture)
        proxy['total_quote']['source_url'] = 'https://site.api.espn.com/apis/site/v2/sports/soccer/eng.1/scoreboard'
        proxy_dims = self._dimensions(self._save(fixture=proxy))
        self.assertEqual(proxy_dims['Q']['status'], 'FAIL')
        self.assertIn('ESPN_CAPTURE_TIME_PROXY_PROHIBITED', proxy_dims['Q']['reasons'])
        self.assertEqual(proxy_dims['F']['status'], 'PASS')

    def test_freeze_requires_the_original_hash_chain_and_uses_strict_time_boundaries(self):
        record = self._save()
        unchecked = self._dimensions(record, verified_chain=1)
        self.assertEqual(unchecked['F']['status'], 'UNKNOWN')
        self.assertIn('FREEZE_CHAIN_UNVERIFIED', unchecked['F']['reasons'])

        modified = copy.deepcopy(record)
        modified['payload']['primary'] = '9-9'
        changed = self._dimensions(modified)
        self.assertEqual(changed['F']['status'], 'FAIL')
        self.assertIn('FREEZE_CHECKSUM_MISMATCH', changed['F']['reasons'])
        self.assertEqual(changed['Q'], unchecked['Q'])

        kickoff = af.aware(record['fixture']['kickoff_at'])
        for recorded, cutoff, expected_status, expected_reason in (
            (kickoff, kickoff - timedelta(seconds=1), 'FAIL', 'FREEZE_RECORDED_AT_OR_AFTER_KICKOFF'),
            (kickoff - timedelta(seconds=1), kickoff, 'FAIL', 'FREEZE_CUTOFF_AT_OR_AFTER_KICKOFF'),
            (kickoff - timedelta(seconds=2), kickoff - timedelta(seconds=1), 'FAIL', 'FREEZE_CUTOFF_AFTER_RECORDING'),
            (kickoff - timedelta(seconds=1), kickoff - timedelta(seconds=1), 'PASS',
             'PREMATCH_FREEZE_CHAIN_AND_TIME_VERIFIED'),
        ):
            with self.subTest(expected_reason=expected_reason):
                timed = copy.deepcopy(record)
                timed['recorded_at'] = recorded.isoformat()
                timed['fixture']['cutoff_at'] = cutoff.isoformat()
                timed.pop('record_sha256')
                timed['record_sha256'] = af.digest(timed)
                scope = af.digest({key: timed[key] for key in ('match_id', 'stage', 'track')})
                (self.root / scope / '000001.json').write_bytes(af.encoded(timed))
                original = far.iter_freeze_records(self.root)[0]['record']
                result = self._dimensions(original)['F']
                self.assertEqual(result['status'], expected_status)
                self.assertIn(expected_reason, result['reasons'])

    def test_display_receipt_absence_and_positive_freeze_claims_are_independent(self):
        record = self._save()
        self.assertEqual(self._dimensions(record)['D']['status'], 'UNKNOWN')
        absence = {'status': 'UNKNOWN', 'reasons': ['FIRST_DISPLAY_RECEIPT_MISSING'], 'evidence': {}}
        display = self._dimensions(record, display=absence)['D']
        self.assertEqual(display, dict(absence, evidence=[]))
        conflict = {
            'status': 'FAIL', 'reasons': ['FIRST_SLOT_DISPLAY_CONTENT_CONFLICT'],
            'evidence': [{'record_sha256': record['record_sha256']}],
        }
        dimensions = self._dimensions(record, display=conflict)
        self.assertEqual(dimensions['D'], conflict)
        self.assertEqual(dimensions['F']['status'], 'PASS')

    def test_only_unified_certifier_decides_regulation_result_evidence(self):
        record = self._save()
        extra_time = _ft(
            self.match_id, 3, 2, status='aet', score_basis='extra_time_120',
            period_scores={'p1': {'home': 1, 'away': 1}, 'p2': {'home': 1, 'away': 1},
                           'p3': {'home': 1, 'away': 0}},
        )
        cases = (
            (None, 'UNKNOWN', 'RESULT_NOT_PROVIDED'),
            (_ft(self.match_id, 0, 0, status='POSTPONED'), 'PENDING', 'MATCH_POSTPONED'),
            (_ft(self.match_id, 0, 0, status='live'), 'PENDING', 'MATCH_NOT_FINISHED'),
            (_ft(self.match_id, 0, 0, status='CANCELLED'), 'FAIL', 'MATCH_CANCELLED'),
            (_ft(self.match_id, 2, 1, status='aet'), 'UNKNOWN', 'AET_OR_PEN_MISSING_REG90_PROOF'),
            (_ft(self.match_id, 2, 1, score_basis='extra_time_120'), 'FAIL', 'NON_REGULATION_SCORE_BASIS'),
            (_ft(self.match_id, 2, 1, source=None), 'UNKNOWN', 'MISSING_RESULT_SOURCE'),
            (_ft(self.match_id, 2, 1, home='Everton', away='Arsenal'), 'FAIL', 'RESULT_TEAMS_SWAPPED'),
            (extra_time, 'PASS', 'CERTIFIED_REGULATION_90_EXTRACTED'),
        )
        for raw, expected_status, expected_reason in cases:
            with self.subTest(expected_reason=expected_reason):
                result = far.certify_result(raw, expected_fixture=record['fixture']) if raw else None
                dimensions = self._dimensions(record, result=result)
                self.assertEqual(dimensions['R']['status'], expected_status)
                self.assertIn(expected_reason, dimensions['R']['reasons'])
                self.assertEqual(dimensions['Q']['status'], 'PASS')
                self.assertEqual(dimensions['F']['status'], 'PASS')
        sources = far.collect_certified_results([_ft(self.match_id, 2, 1), _ft(self.match_id, 3, 1)])
        conflict = sources.certify_for_fixture(self.match_id, record['fixture'])
        dimension = self._dimensions(record, result=conflict)['R']
        self.assertEqual(dimension['status'], 'FAIL')
        self.assertIn('CONFLICTING_MATCH_RESULTS', dimension['reasons'])

    def test_source_references_resolve_by_hash_without_copying_local_paths(self):
        fixture = copy.deepcopy(self.fixture)
        checksum = fixture['total_quote']['source_sha256']
        fixture['quote_source_evidence'][checksum]['file'] = '/workspace/local/absolute-quote.json'
        fixture['market_snapshots'] = [fixture['total_quote'], fixture['total_quote']]
        record = self._save(fixture=fixture)
        certified = far.certify_result(
            _ft(self.match_id, 2, 1, source={'provider': 'ESPN', 'file': '/workspace/local/absolute-result.json'}),
            expected_fixture=record['fixture'],
        )
        dimensions = self._dimensions(record, result=certified)
        self.assertEqual(dimensions['Q']['status'], 'PASS')
        self.assertEqual(dimensions['R']['status'], 'PASS')
        self.assertEqual(dimensions['Q']['evidence'], [{
            'kind': 'quote', 'source_sha256': checksum, 'record_sha256': record['record_sha256'],
            'fields': ['fixture.total_quote', 'fixture.market_snapshots[0]', 'fixture.market_snapshots[1]'],
        }])
        self.assertNotIn('/workspace/', json.dumps(dimensions))


if __name__ == '__main__':
    unittest.main()
