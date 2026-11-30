"""Tests for open regulation-90 eligibility, priority scope tagging, and calibration domains."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from competition_scope import (
    calibration_domain,
    classify_scope,
    in_primary_scope,
    inventory,
    permitted,
    policy,
    require,
)


class ScopeTests(unittest.TestCase):
    def test_20_priority_competitions_have_no_active_route_gaps(self):
        cfg = policy()
        self.assertEqual(len(cfg['competitions']), 20)
        self.assertEqual(cfg['expected_competition_count'], 20)
        for comp in cfg['competitions']:
            self.assertFalse(comp['active_route_gap'], comp['code'])
            require({'cohort': comp['code']})
            self.assertTrue(in_primary_scope({'cohort': comp['code']}))

    def test_open_scope_allows_any_regulation_90_competition(self):
        for cohort in ('por.1', 'fin.1', 'eng.2', 'ksa.1', 'mex.1:apertura:regular', 'tur.1'):
            with self.subTest(cohort=cohort):
                fx = {'cohort': cohort, 'score_basis': 'regulation_90'}
                self.assertTrue(permitted(fx))
                require(fx)
                self.assertFalse(in_primary_scope(fx))
                self.assertEqual(calibration_domain(fx), 'ood_transfer')

    def test_calibration_domain_splits_big5_from_ood_transfer(self):
        for code in ('eng.1', 'esp.1', 'ger.1', 'ita.1', 'fra.1'):
            info = classify_scope({'cohort': code})
            self.assertTrue(info['in_primary_scope'])
            self.assertEqual(info['calibration_domain'], 'in_domain_big5')
        for code in ('jpn.1', 'bra.1', 'uefa.champions', 'uefa.europa', 'por.1'):
            info = classify_scope({'cohort': code})
            self.assertEqual(info['calibration_domain'], 'ood_transfer')

    def test_invalid_inputs_and_non_regulation_90_are_rejected(self):
        bad_items = [
            None,
            'eng.1',
            {'cohort': None},
            {'cohort': []},
            {'cohort': 'eng.1', 'competition': []},
            {'cohort': 'eng.1', 'competition': 'bra.1'},
            {'cohort': 'eng.1', 'score_basis': 'extra_time'},
            {'cohort': 'por.1', 'score_basis': 'penalties'},
        ]
        for item in bad_items:
            with self.subTest(item=item):
                self.assertFalse(permitted(item))
                with self.assertRaises(ValueError):
                    require(item)

    def test_inventory_reflects_unified_single_model_coverage(self):
        report = inventory()
        self.assertEqual(report['scope_count'], 20)
        self.assertEqual(report['active_model'], 'WCPP-SHARP-KERNEL-1')
        self.assertTrue(report['open_regulation_90'])
        self.assertEqual(report['missing_competitions'], [])

    def test_count_and_uniqueness_follow_explicit_configuration(self):
        base = policy()
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / 'scope.json'
            for alter in ('count', 'duplicate', 'missing_count', 'bool_count'):
                item = json.loads(json.dumps(base))
                if alter == 'count':
                    item['competitions'].pop()
                elif alter == 'duplicate':
                    item['competitions'][-1] = item['competitions'][0]
                elif alter == 'missing_count':
                    del item['expected_competition_count']
                else:
                    item['expected_competition_count'] = True
                path.write_text(json.dumps(item), encoding='utf-8')
                with self.subTest(alter=alter), patch('competition_scope.CONFIG', path), self.assertRaises(ValueError):
                    policy()


if __name__ == '__main__':
    unittest.main()
