"""Synthetic verification of sealing checks and possession review denominators."""

import gzip
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys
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
        if active:
            history = {'home': {'uses_shots': False}, 'away': {'uses_shots': False}}
            for side in tuple(history)[:active]:
                history[side] = {'uses_shots': True, 'source': 'synthetic-native',
                                 'match_ids': [f'{match_id}-{side}-{index}' for index in range(6)]}
            forecasts[-1]['history'] = history
    forecasts[0]['pos'] = _picks('2-0', ('2-0', '1-0', '2-1'), wdl='draw', line=2.25, side='over')
    forecasts[0]['B0']['issued_wdl'] = 'away'
    forecasts[0]['lambda_delta'] = {'home': -.1, 'away': -.2}
    forecasts[1]['sum'] = _picks('1-1', ('1-1', '1-0', '0-0'), wdl='draw', line=2.)
    forecasts[1]['pos']['wdl'] = 'draw'
    forecasts[1]['lambda_delta'] = {'home': -.3, 'away': -.4}
    markets[0].update(aggregate_line=2.5, aggregate_total_prices={'over': 1.99, 'under': 1.91})
    forecasts[0].update(aggregate_line=2.5, aggregate_total_direction={'sum': 'over', 'pos': 'under'})
    forecasts[2]['history'] = {'home': {'uses_shots': False, 'fallback_reason': 'MISSING_NATIVE_SHOT_RECORD'},
                               'away': {'uses_shots': False, 'fallback_reason': 'FEWER_THAN_SIX_PRIOR_FIXTURES'}}
    markets[3].update(aggregate_line=2.5, aggregate_total_prices={'over': 1.99})
    forecasts[4]['sum'].update(total_direction='over')
    forecasts[4]['pos'].update(line=2.5, total_direction='over')
    forecasts[4]['sharp'] = _picks(line=2.75, side='over')
    return markets, labels, forecasts


def _jsonlines(path, rows):
    content = gzip.compress(b''.join(json.dumps(row).encode() + b'\n' for row in rows), mtime=0)
    path.write_bytes(content)
    return sha256(content).hexdigest()


def _untriggered(row):
    directions = row['aggregate_total_direction'] or {}
    return {**row, 'active_sides': 0, 'route': 'common_fallback', 'pos': row['sum'],
            'history': {} if row['active_sides'] else row.get('history', {}),
            'aggregate_total_direction': dict.fromkeys(review.ARMS, directions.get('sum'))}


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

    def reseal(self, panel, rows):
        filename = f'{panel}.jsonl.gz'
        self.sealed_manifest['files'][filename] = _jsonlines(self.seal / filename, rows)
        self.write_sealed_manifest()

    def run_cli(self, out, *args):
        return subprocess.run([sys.executable, review.__file__, '--panels', str(self.panels),
                               '--forecasts', str(self.seal), '--out', str(out), *args],
                              capture_output=True, text=True, check=False)

    def test_review_keeps_full_denominators_and_scores_locked_directions(self):
        result = review.score_review(self.panels, self.seal, self.out)
        self.assertEqual(result, json.loads((self.out / 'results.json').read_text(encoding='utf-8')))
        self.assertEqual(result['status'], review.EVALUATED)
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
        self.assertEqual(panel['by_cohort']['aus.1']['candidate_evaluation']['status'], review.ZERO_TRIGGER)
        self.assertNotIn('paired', panel['by_cohort']['aus.1'])
        self.assertEqual(set(panel['by_active_sides']['0']['tracks']), set(review.CONTROLS))
        self.assertNotIn('decision_audit', panel['by_active_sides']['0'])
        self.assertEqual(full['candidate_evaluation']['feature_triggered_matches'], 3)
        self.assertEqual(full['candidate_evaluation']['feature_trigger_rate_pct'], 60.)
        self.assertAlmostEqual(full['decision_audit']['lambda_pos_minus_sum']['home']['mean'], -.2)

        aggregate = result['panels']['supplementary']['aggregate_2_5']
        self.assertEqual((aggregate['planned'], aggregate['line_available']), (5, 1))
        self.assertEqual(aggregate['tracks']['pos']['metrics']['actual_ou']['hits'], 1)
        self.assertEqual(aggregate['tracks']['sum']['metrics']['actual_ou']['hits'], 0)
        self.assertEqual(aggregate['paired']['pos']['sum']['actual_ou']['net'], 1)
        self.assertIn('补充样本 2.5 球均价', (self.out / 'summary.md').read_text(encoding='utf-8'))
        self.assertEqual(review.score_review(self.panels, self.seal, self.out), result)

    def test_cli_rejects_zero_trigger_windows_and_preserves_independent_windows(self):
        _, _, forecasts = _panel()
        for name in ('2025-26', 'certified_archive'):
            self.reseal(name, [_untriggered(row) for row in forecasts])

        cli = self.run_cli(self.out)
        self.assertEqual(cli.returncode, 1, cli.stderr)
        receipt = json.loads(cli.stdout)
        self.assertEqual(receipt['status'], review.PARTIAL_REJECTION)
        self.assertEqual(receipt['rejected_panels'], ['2025-26', 'certified_archive'])
        result = json.loads((self.out / 'results.json').read_text(encoding='utf-8'))
        certified = result['panels']['certified_archive']
        rejected = certified['all']
        self.assertEqual(rejected['candidate_evaluation'], {
            'status': review.ZERO_TRIGGER, 'feature_triggered_matches': 0, 'total_matches': 5,
            'feature_trigger_rate_pct': 0., 'fallback_routes': {'common_fallback': 5},
            'fallback_route_pct_of_all_matches': {'common_fallback': 100.},
            'fallback_reason': {'recorded_team_sides': {'FEWER_THAN_SIX_PRIOR_FIXTURES': 1,
                                                       'MISSING_NATIVE_SHOT_RECORD': 1},
                                'unrecorded_team_sides': 8},
            'out_of_scope_matches': 1,
        })
        groups = (rejected, *certified['by_cohort'].values(), *certified['by_active_sides'].values(),
                  *certified['subsets'].values())
        for card in groups:
            self.assertEqual(set(card['tracks']), set(review.CONTROLS))
            self.assertNotIn('paired', card)
            self.assertNotIn('decision_audit', card)
            expected = review.ZERO_TRIGGER if card['planned'] else review.EMPTY_GROUP
            self.assertEqual(card['candidate_evaluation']['status'], expected)

        rejected_output = self.out.parent / 'only-zero'
        cli = self.run_cli(rejected_output, '--panel', '2025-26')
        self.assertEqual(cli.returncode, 1, cli.stderr)
        self.assertEqual(json.loads(cli.stdout)['status'], review.ZERO_TRIGGER)
        summary = (rejected_output / 'summary.md').read_text(encoding='utf-8')
        self.assertIn('| 2025-26 | B0 |', summary)
        self.assertNotIn('## 同场配对', summary)
        self.assertNotIn('POS − SUM', summary)

        (self.seal / '2025-26.jsonl.gz').unlink()
        cli = self.run_cli(self.out.parent / 'early', '--panel', 'supplementary')
        self.assertEqual(cli.returncode, 0, cli.stderr)
        receipt = json.loads(cli.stdout)
        self.assertEqual(receipt['status'], review.EVALUATED)
        self.assertEqual(set(receipt['panels']), {'supplementary'})
        self.assertEqual(receipt['panels']['supplementary']['feature_triggered_matches'], 3)

    def test_aggregate_subgroup_uses_only_covered_lines_for_activation(self):
        markets, _, forecasts = _panel()
        markets[2].update(aggregate_line=markets[0].pop('aggregate_line'),
                          aggregate_total_prices=markets[0].pop('aggregate_total_prices'))
        market_file = self.panels / 'supplementary-inputs.jsonl.gz'
        manifest_file = self.panels / 'manifest.json'
        manifest = json.loads(manifest_file.read_text(encoding='utf-8'))
        manifest['panels']['supplementary']['files'][market_file.name] = _jsonlines(market_file, markets)
        manifest_file.write_text(json.dumps(manifest), encoding='utf-8')
        forecasts[2].update(aggregate_line=2.5, aggregate_total_direction={'pos': 'under', 'sum': 'under'})
        self.reseal('supplementary', forecasts)

        audited = review.score_review(self.panels, self.seal, self.out, panel_names=('supplementary',))
        panel = audited['panels']['supplementary']
        self.assertEqual(panel['all']['candidate_evaluation']['status'], review.EVALUATED)
        aggregate = panel['aggregate_2_5']
        self.assertEqual(aggregate['candidate_evaluation']['status'], review.ZERO_TRIGGER)
        self.assertEqual(aggregate['candidate_evaluation']['total_matches'], 1)
        self.assertNotIn('tracks', aggregate)
        self.assertNotIn('paired', aggregate)

    def test_native_activations_can_leave_equal_picks(self):
        _, _, forecasts = _panel()
        for row in forecasts:
            row['pos'] = row['sum']
        self.reseal('supplementary', forecasts)
        audited = review.score_review(self.panels, self.seal, self.out, panel_names=('supplementary',))
        active = audited['panels']['supplementary']['by_active_sides']['any']
        self.assertEqual(active['candidate_evaluation']['status'], review.EVALUATED)
        self.assertEqual(active['decision_audit']['pos_vs_sum']['score_top1'], {'common_n': 3, 'changed': 0})
        self.assertEqual(active['paired']['pos']['sum']['score_top1']['net'], 0)

    def test_claimed_activation_requires_both_team_records_and_native_window(self):
        _, _, forecasts = _panel()
        active = forecasts[0]
        home = active['history']['home']
        cases = [
            ({}, 'sealed history contradicts active sides'),
            ({'home': home}, 'sealed history contradicts active sides'),
            ({'home': home, 'away': home}, 'sealed history contradicts active sides'),
            ({**active['history'], 'home': {**home, 'source': ''}}, 'active sides require native source'),
            ({**active['history'], 'home': {**home, 'match_ids': ['repeat'] * 6}}, 'active sides require native source'),
        ]
        for history, error in cases:
            with self.subTest(history=history):
                self.reseal('supplementary', [{**active, 'history': history}, *forecasts[1:]])
                with self.assertRaisesRegex(ValueError, error):
                    review.score_review(self.panels, self.seal, self.out, panel_names=('supplementary',))
                self.assertFalse(self.out.exists())

    def test_legacy_replay_requires_published_inputs(self):
        with self.assertRaisesRegex(ValueError, 'exact original published panel and forecast manifests'):
            review.score_review(self.panels, self.seal, self.out, legacy_replay=True)
        self.assertFalse(self.out.exists())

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
