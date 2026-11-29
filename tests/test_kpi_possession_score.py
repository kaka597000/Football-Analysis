"""Synthetic verification of sealing checks and possession review denominators."""

import gzip
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from scripts import kpi_possession_score as review


def _picks(primary='1-0', top3=('1-0', '1-1', '0-0'), *, wdl='home', line=None, side='under'):
    return {'primary': primary, 'top3': list(top3), 'wdl': wdl, 'line': line, 'total_direction': side}


def _panel():
    markets, labels, forecasts = [], [], []
    specifications = (
        ('A', 'eng.1', '2026-11-01', 2.25, (2, 0), 1),
        ('B', 'esp.1', '2026-11-02', 2., (1, 1), 2),
        ('C', 'eng.1', '2026-11-01', None, (3, 0), 0),
        ('D', 'aus.1', '2026-11-03', 2.75, (None, None), 0),
        ('E', 'eng.1', '2026-11-02', 2.75, (3, 0), 1),
    )
    for match_id, cohort, day, line, goals, active in specifications:
        fixture = {'match_id': match_id, 'cohort': cohort, 'game_date': day}
        markets.append({**fixture, 'line': line, 'market_available': line is not None})
        labels.append({'match_id': match_id, 'home_goals': goals[0], 'away_goals': goals[1],
                       'score_basis': 'regulation_90'})
        forecasts.append({**fixture, 'active_sides': active, 'route': 'team' if active else 'common_fallback',
                          'sum': _picks(line=line), 'pos': _picks(line=line), 'B0': _picks(line=line),
                          'sharp': None, 'aggregate_line': None, 'aggregate_total_direction': None,
                          'lambda_delta': None})
    forecasts[0]['pos'] = _picks('2-0', ('2-0', '1-0', '2-1'), wdl='draw', line=2.25, side='over')
    forecasts[0]['B0']['issued_wdl'] = 'away'
    forecasts[0]['lambda_delta'] = {'home': -.1, 'away': -.2}
    forecasts[1]['sum'] = _picks('1-1', ('1-1', '1-0', '0-0'), wdl='draw', line=2.)
    forecasts[1]['pos']['wdl'] = 'draw'
    forecasts[1]['lambda_delta'] = {'home': -.3, 'away': -.4}
    markets[2].update(aggregate_line=2.5, aggregate_total_prices={'over': 1.99, 'under': 1.91})
    forecasts[2].update(aggregate_line=2.5, aggregate_total_direction={'sum': 'under', 'pos': 'over'})
    forecasts[2]['pos'].update(line=2.5, total_direction='over')
    markets[3].update(aggregate_line=2.5, aggregate_total_prices={'over': 1.99})
    forecasts[4]['sum'].update(total_direction='over')
    forecasts[4]['pos'].update(line=2.5, total_direction='over')
    forecasts[4]['sharp'] = _picks(line=2.75, side='over')
    return markets, labels, forecasts


def _jsonlines(path, rows):
    content = gzip.compress(b''.join(json.dumps(row).encode() + b'\n' for row in rows), mtime=0)
    path.write_bytes(content)
    return sha256(content).hexdigest()


class PossessionReviewTests(TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        base = Path(temporary.name)
        self.panels, self.seal, self.out = (base / name for name in ('panels', 'sealed', 'out'))
        self.panels.mkdir()
        self.seal.mkdir()
        markets, labels, forecasts = _panel()
        panel_manifest = {}
        self.sealed_manifest = {'files': {}, 'target_labels_used_for_scoring': False,
                                'labels_opened_for_scoring': False, 'label_policy': 'synthetic chronological test'}
        for name in review.PANELS:
            market_name, label_name = f'{name}-inputs.jsonl.gz', f'{name}-labels.jsonl.gz'
            files = {market_name: _jsonlines(self.panels / market_name, markets),
                     label_name: _jsonlines(self.panels / label_name, reversed(labels))}
            panel_manifest[name] = {'n': len(markets), 'files': files}
            frozen_name = f'{name}.jsonl.gz'
            self.sealed_manifest['files'][frozen_name] = _jsonlines(self.seal / frozen_name, reversed(forecasts))
        (self.panels / 'manifest.json').write_text(json.dumps({'panels': panel_manifest}), encoding='utf-8')
        self.write_sealed_manifest()

    def write_sealed_manifest(self):
        (self.seal / 'manifest.json').write_text(json.dumps(self.sealed_manifest), encoding='utf-8')

    def test_review_keeps_full_denominators_and_scores_locked_directions(self):
        result = review.score_review(self.panels, self.seal, self.out)
        self.assertEqual(result, json.loads((self.out / 'results.json').read_text(encoding='utf-8')))
        panel = result['panels']['certified_archive']
        full = panel['all']
        self.assertEqual((full['planned'], full['resolved'], full['common_total_pushes']), (5, 4, 1))
        self.assertEqual(full['tracks']['pos']['metrics']['actual_ou']['unscorable_reasons']['wrong_prediction_line'], 1)
        self.assertEqual(full['tracks']['pos']['metrics']['actual_ou']['effective_n'], 1)
        self.assertEqual(full['tracks']['sum']['metrics']['actual_ou']['effective_n'], 2)
        self.assertEqual(full['tracks']['sum']['total_settlements']['HALF_WIN'], 2)
        self.assertEqual(full['tracks']['pos']['total_settlements']['HALF_LOSS'], 1)
        pos_sum = full['paired']['pos']['sum']
        self.assertEqual((pos_sum['score_top1']['corrected'], pos_sum['score_top1']['lost']), (1, 1))
        self.assertEqual(pos_sum['score_top1']['date_block_ci_95_pp'], [-50., 50.])
        self.assertEqual(pos_sum['wdl']['lost'], 1)
        self.assertEqual(full['paired']['pos']['B0']['wdl']['lost'], 1)
        self.assertEqual(full['paired']['sum']['sharp']['score_top1']['common_n'], 1)
        self.assertEqual({key: item['planned'] for key, item in panel['by_active_sides'].items()},
                         {'0': 2, '1': 2, '2': 1, 'any': 3})
        self.assertEqual({key: item['planned'] for key, item in panel['subsets'].items()},
                         {'big_five': 4, 'quarter_lines': 3, 'big_five_quarter_lines': 2})
        self.assertEqual(panel['by_cohort']['eng.1']['planned'], 3)
        self.assertAlmostEqual(full['decision_audit']['lambda_pos_minus_sum']['home']['mean'], -.2)

        aggregate = result['panels']['supplementary']['aggregate_2_5']
        self.assertEqual((aggregate['planned'], aggregate['line_available']), (5, 1))
        self.assertEqual(aggregate['tracks']['pos']['metrics']['actual_ou']['hits'], 1)
        self.assertEqual(aggregate['tracks']['sum']['metrics']['actual_ou']['hits'], 0)
        self.assertEqual(aggregate['paired']['pos']['sum']['actual_ou']['net'], 1)
        self.assertIn('补充样本 2.5 球均价', (self.out / 'summary.md').read_text(encoding='utf-8'))
        self.assertEqual(review.score_review(self.panels, self.seal, self.out), result)

    def test_every_forecast_hash_is_checked_before_the_first_target_label(self):
        last = self.seal / 'certified_archive.jsonl.gz'
        last.write_bytes(last.read_bytes() + b'unsealed change')
        paths = []
        read_bytes = Path.read_bytes

        def tracked_read(path):
            paths.append(path.name)
            return read_bytes(path)

        with patch.object(Path, 'read_bytes', tracked_read):
            with self.assertRaisesRegex(ValueError, 'checksum mismatch for certified_archive'):
                review.score_review(self.panels, self.seal, self.out)
        self.assertFalse(any(name.endswith('-labels.jsonl.gz') for name in paths))
        self.assertFalse(self.out.exists())

    def test_complete_population_and_label_separation_are_required(self):
        name = '2025-26.jsonl.gz'
        _, _, rows = _panel()
        changed = [{**rows[0], 'cohort': 'different'}, *rows[1:]]
        self.sealed_manifest['files'][name] = _jsonlines(self.seal / name, changed)
        self.write_sealed_manifest()
        with self.assertRaisesRegex(ValueError, 'forecast identity differs'):
            review.score_review(self.panels, self.seal, self.out)
        self.sealed_manifest['files'][name] = _jsonlines(self.seal / name, rows[:-1])
        self.write_sealed_manifest()
        with self.assertRaisesRegex(ValueError, 'registered row count'):
            review.score_review(self.panels, self.seal, self.out)
        self.sealed_manifest['target_labels_used_for_scoring'] = True
        self.write_sealed_manifest()
        with self.assertRaisesRegex(ValueError, 'target-label separation'):
            review.score_review(self.panels, self.seal, self.out)
