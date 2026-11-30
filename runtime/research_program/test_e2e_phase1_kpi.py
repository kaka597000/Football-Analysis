"""New Phase 1 tests from the current public engineering contracts.

The earlier uncommitted audit is unavailable. Run the frozen assessment check
with WCPP_E2E_REQUIRE_CANDIDATE=1 and the original input and output receipts.
Development tests read only the explicitly named fit and select assets.
"""

from datetime import datetime, timedelta, timezone
import gzip
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'runtime'), str(ROOT)]
from research_program import kpi_feature_pipeline as features
from research_program import kpi_marginal_models as marginal
from research_program import kpi_score_kernel_v2 as kernel
from research_program import kpi_selective_ranker as ranker
from research_program import phase1_context_reference, phase1_lock
from research_program import sharp_consensus_kernel as sharp
from research_program.phase1_evaluation import score_panel
from research_program.test_sharp_consensus_kernel import _fixture as market_capture
from scripts import eval_phase1_kpi as runner


DEVELOPMENT = Path('/workspace/phase1-evidence-20261130/development')
ASSESSMENT = Path('/workspace/phase1-evidence-20261130/assessment')
BASE_REVISION = '46fdd716700cc7321e7a8b10945d6f3f1820b581'
# Git object IDs from the named revision also let a shallow checkout check the bytes.
PROTECTED = dict(line.split() for line in '''
runtime/asof_contract.py d5b9fbc50c70fcd85547f19432ac7be7dba01f53
runtime/continental/ucl_ml.py 57075c7fb83887c6705aeace7a5d05ecb3c15b37
runtime/database/registry.py 66e3d6fbb1cec206432853fc326f93b2484d719f
runtime/ml-source-compatibility.json bb765ccfc66931ef7f8ff404e97d8fdb93636df8
runtime/ml_core.py da8a1acbfc16b8285b1791870eb0aed352690d37
runtime/model_source_identity.py 07090aa7ae611924905e7627adaaf3186e817e7b
runtime/v2/evidence.py 09ccc92bdb2420b857cb3ef6d5ea6600f354ed12
runtime/v2/model.py 9aac285513f66d25cec78a1a8ead2e67f68d2c2c
runtime/v3/context.py bc7ab39712c9f56097311dbea3bedd8dbd16b8a3
runtime/v4/README.md c3c08715d8bfdae91aee1fb0e3ea8aa79e5eda84
runtime/v4/checked_context_learning.py 4460ea7258727aa46adf657bbab41e8292ef8ded
runtime/v4/cli.py 1fb4187d9e531355cbfc5302119eafe004a56a1a
runtime/v4/competition_router.py 97223771b0aea24ae66d5a62ddce6703a9b99ce2
runtime/v4/context_learning.py 6f79a0086cd1b654e123fd97d12e3259f284d786
runtime/v4/decision_audit.py aced3146be29afb7dd6fe44904c546abb3343112
runtime/v4/diagnostics.py 2b3efbc39bea7fac7122e78bf1496b36e24ce2f7
runtime/v4/main_model.py b94b1fd7c326f8428924f3109b08efe02b854dcc
runtime/v4/provider_feed.py e0ca4f300a736731abad2d46003090074695caf2
runtime/v4/review.py fb125bece5985b0fa52b89f3dbbabf28c3433a0c
runtime/v4/test_competition_router.py 5465d4259984ef2446a5bdd18d977914a856069d
runtime/v4/test_decision_diagnostics.py 8bedd2797c7bff472ccb55aacbd7201e3588fbb8
runtime/v4/test_main.py bbdecde2869aca267705b9c2752e763192a73a34
runtime/v5/weighted_model.py c223db87e3fccd77cd9e12b725c9896aea95ef60
runtime/v6/ml_model.py 7878269bc00318b1d7493ffbf684d58e89011086
runtime/v7/continued_model.py 5a9a680ed09814e20f36b448d3211326764db40d
'''.strip().splitlines())


def _fixture(match_id, day, *, goals=(2, 1), line=2.75, season=None):
    wdl = {'home': 1.85, 'draw': 3.65, 'away': 4.5}
    totals = {'over': 1.92, 'under': 1.98}
    return {'match_id': match_id, 'game_date': day, 'cohort': 'eng.1', 'season': season,
            'score_basis': 'regulation_90', 'historical_proxy': True,
            'home_id': 'home:synth', 'away_id': 'away:synth',
            'home_goals': goals[0], 'away_goals': goals[1],
            'xg_understat': {'provider': 'Understat', 'home': 1.58, 'away': .83},
            'bookmaker': 'Pinnacle', 'line': line, 'wdl_prices': wdl, 'total_prices': totals,
            'books_wdl': {'Pinnacle': wdl}, 'books_total': {'Pinnacle': totals}}


def _perturb(row):
    return {**row, 'home_goals': 11, 'away_goals': 10,
            'xg_understat': {'provider': 'Understat', 'home': 10.75, 'away': 11.4}}


def _splits_directory():
    if os.environ.get('WCPP_PHASE1_SPLITS'):
        return Path(os.environ['WCPP_PHASE1_SPLITS'])
    base = Path(os.environ.get('WCPP_PHASE1_DATA', '/workspace/football-xg-audit-data-20261130'))
    candidates = (base / runner.DATA_PACKAGE / 'splits', Path('/workspace/kpi-research-20261129/splits'))
    return next((path for path in candidates if (path / 'fit.jsonl.gz').is_file()), None)


def _forecast_digest(predictions):
    return phase1_lock.sha(phase1_lock.encode([
        {**{k: v for k, v in row.items() if k != 'score_matrix'},
         'matrix_sha256': phase1_lock.sha(np.asarray(row['score_matrix'], dtype='<f8').tobytes())}
        for row in predictions
    ]))


def _same_tracks(prediction):
    return dict.fromkeys(('candidate', 'B0', 'D1'), prediction)


def _confidence_artifact():
    rows = [_fixture('fit-a', '2023-10-01'), _fixture('fit-b', '2023-10-01')]
    contexts = features.build_contexts(rows)
    m2 = marginal.forecast_marginals(rows, contexts, marginal.neutral_marginals())
    predictions = kernel.forecast_many(m2, contexts, kernel.neutral_kernel())
    rank = ranker.fit_ranker(predictions, contexts, ['2-1', '8-8'])
    return rank, predictions[0]


def _market_only_registry(directory, fixture):
    manifest = directory / 'dataset.json'
    manifest.write_bytes(b'{}')
    route = {'current_engine': 'generic_poisson', 'test_engine': 'generic_poisson',
             'test_version': 'SYNTHETIC_TEST'}
    for prefix, role, rates in (('', 'current', [1.4, 1.]), ('test_', 'test', [1.8, .9])):
        path = directory / (role + '.json')
        artifact = {'version': 'SYNTHETIC_' + role, 'role': role, 'model_kind': 'constant',
                    'engine_contract': 'WCPP-GENERIC-POISSON-ROUTE-1',
                    'core': {'constant': rates, 'fit_n': 100, 'fit_end': '2023-01-01'},
                    'created_at': '2024-01-01T00:00:00Z',
                    'forecast_scope': {'cohort': fixture['cohort'], 'competition': fixture['competition'],
                                       'stages': ['regular']},
                    'dataset_manifest': str(manifest),
                    'dataset_manifest_sha256': phase1_lock.sha(manifest.read_bytes())}
        raw = phase1_lock.encode(artifact)
        path.write_bytes(raw)
        route[prefix + 'artifact_path'], route[prefix + 'artifact_sha256'] = str(path), phase1_lock.sha(raw)
    registry = directory / 'registry.json'
    registry.write_bytes(phase1_lock.encode({'version': 'SYNTHETIC', 'status': 'ACTIVE_RESEARCH',
                                             'models': {fixture['cohort']: route}}))
    return registry


class Phase1EndToEndContract(unittest.TestCase):
    def test_same_day_results_cannot_enter_context_or_forecast(self):
        rows = [_fixture(f'prior-{i}', f'2024-03-0{i}') for i in (1, 2, 3)]
        rows += [_fixture('target-a', '2024-03-04'), _fixture('target-b', '2024-03-04'),
                 _fixture('later', '2024-03-05')]
        changed = [*rows[:3], _perturb(rows[3]), _perturb(rows[4]), rows[5]]
        original, perturbed = features.build_contexts(rows), features.build_contexts(changed)
        self.assertEqual(original[:5], perturbed[:5])
        self.assertTrue(original[3]['has_history'])
        self.assertNotEqual(original[-1]['attack_diff'], perturbed[-1]['attack_diff'])
        artifact = marginal.fit_marginals(rows[:3], original[:3])
        before = marginal.forecast_marginals(rows[3:5], original[3:5], artifact)
        after = marginal.forecast_marginals(changed[3:5], perturbed[3:5], artifact)
        self.assertEqual(before, after)
        fitted_kernel = kernel.neutral_kernel()
        self.assertEqual(_forecast_digest(kernel.forecast_many(before, original[3:5], fitted_kernel)),
                         _forecast_digest(kernel.forecast_many(after, perturbed[3:5], fitted_kernel)))

    def test_development_fit_and_select_forecasts_ignore_target_scores(self):
        splits = _splits_directory()
        development = Path(os.environ.get('WCPP_PHASE1_DEVELOPMENT', DEVELOPMENT))
        if splits is None and not development.exists():
            fit = [_fixture(f'f{i}', f'2023-08-{i + 1:02}', season='2324') for i in range(8)]
            select = [_fixture(f's{i}', f'2024-08-{i + 15:02}', season='2425') for i in range(8)]
            combined = features.build_contexts(fit + select)
            fit_ctx, select_ctx = combined[:len(fit)], combined[len(fit):]
        else:
            self.assertIsNotNone(splits, 'registered development source directory')
            source_report = json.loads((development / 'context-coverage.json').read_bytes())['splits']
            loaded = {}
            for part in ('fit', 'select'):
                rows, receipt = runner.load_block(SimpleNamespace(splits_dir=splits), part)
                raw = (development / f'{part}-contexts.jsonl.gz').read_bytes()
                contexts = [json.loads(line) for line in gzip.decompress(raw).splitlines()]
                self.assertEqual(receipt['input_sha256'], source_report[part]['input_sha256'])
                self.assertEqual(phase1_lock.sha(raw), source_report[part]['output_sha256'])
                self.assertEqual([row['match_id'] for row in rows], [ctx['match_id'] for ctx in contexts])
                loaded[part] = rows, contexts
            fit, fit_ctx = loaded['fit']
            select, select_ctx = loaded['select']
            self.assertEqual((8955, 1752), (len(fit), len(select)))

        changed_fit = [_perturb(row) if row['season'] == '2324' else row for row in fit]
        before = marginal.rolling_fit_forecasts(fit, fit_ctx)
        after = marginal.rolling_fit_forecasts(changed_fit, fit_ctx)
        self.assertEqual(len(fit), len(before))
        self.assertEqual(phase1_lock.sha(phase1_lock.encode(before)), phase1_lock.sha(phase1_lock.encode(after)))
        fixed_kernel = kernel.neutral_kernel()
        self.assertEqual(_forecast_digest(kernel.forecast_many(before, fit_ctx, fixed_kernel)),
                         _forecast_digest(kernel.forecast_many(after, fit_ctx, fixed_kernel)))
        artifact = marginal.fit_marginals(fit, fit_ctx)
        before = marginal.forecast_marginals(select, select_ctx, artifact)
        after = marginal.forecast_marginals([_perturb(row) for row in select], select_ctx, artifact)
        self.assertEqual(phase1_lock.sha(phase1_lock.encode(before)), phase1_lock.sha(phase1_lock.encode(after)))
        self.assertEqual(_forecast_digest(kernel.forecast_many(before, select_ctx, fixed_kernel)),
                         _forecast_digest(kernel.forecast_many(after, select_ctx, fixed_kernel)))

    def test_fitted_and_history_dates_must_precede_prediction(self):
        fit = [_fixture('fit', '2024-06-02')]
        context = features.build_contexts(fit)
        artifact = marginal.fit_marginals(fit, context)
        self.assertEqual(artifact['fit_through'], '2024-06-02')
        with self.assertRaisesRegex(ValueError, 'strictly later'):
            marginal.forecast_marginals(fit, context, artifact)
        future = _fixture('future', '2024-08-15')
        context = features.build_contexts([future])[0]
        with self.assertRaisesRegex(ValueError, 'history must precede'):
            marginal.forecast_marginal(future, dict(context, history_through='2024-08-15'), artifact)
        post_cutoff = dict(future, cutoff_at='2024-08-15T10:00:00Z', quoted_at='2024-08-15T10:00:01Z')
        with self.assertRaisesRegex(ValueError, 'post-cutoff'):
            marginal.forecast_marginal(post_cutoff, context, artifact)
        self.assertAlmostEqual(1., sum(marginal.forecast_marginal(future, context, artifact)['wdl_probs']))

    def test_delayed_season_uses_registration_after_june(self):
        first = [_fixture(f'early-{i}', f'2019-08-{i + 9:02}', goals=(4, 3), season='1920') for i in range(6)]
        first += [_fixture('june', '2020-06-30', season='1920'), _fixture('delayed', '2020-07-20', season='1920')]
        second = [_fixture('next', '2020-09-12', season='2021')]
        rows = [*first, *second]
        contexts = features.build_contexts(rows)
        replayed = marginal.rolling_fit_forecasts(rows, contexts)
        self.assertEqual(replayed[:len(first)], marginal.forecast_marginals(first, contexts[:-1],
                                                                            marginal.neutral_marginals()))
        previous = marginal.fit_marginals(first, contexts[:-1])
        self.assertEqual(previous['fit_through'], '2020-07-20')
        self.assertEqual(replayed[-1], marginal.forecast_marginal(second[0], contexts[-1], previous))

    def test_matrix_preserves_both_marginals_and_displays_three_different_scores(self):
        rows = [_fixture('low', '2024-08-15', line=1.75), _fixture('high', '2024-08-16', line=3.25)]
        contexts = features.build_contexts(rows)
        m2 = marginal.forecast_marginals(rows, contexts, marginal.neutral_marginals())
        predictions = kernel.forecast_many(m2, contexts, kernel.neutral_kernel())
        for requested, prediction in zip(m2, predictions, strict=True):
            matrix = prediction['score_matrix']
            self.assertEqual(matrix.shape, (21, 21))
            self.assertTrue(np.isfinite(matrix).all() and (matrix >= 0.).all())
            self.assertAlmostEqual(1., matrix.sum(), places=12)
            wdls = [np.tril(matrix, -1).sum(), matrix.trace(), np.triu(matrix, 1).sum()]
            sums = np.add.outer(np.arange(21), np.arange(21))
            totals = np.bincount(sums.ravel(), weights=matrix.ravel(), minlength=41)
            np.testing.assert_allclose(wdls, requested['wdl_probs'], rtol=0, atol=1e-9)
            np.testing.assert_allclose(totals, [*requested['total_probs'], *([0.] * 20)], rtol=0, atol=1e-9)
            self.assertEqual(prediction['primary'], prediction['top3'][0])
            self.assertEqual(3, len(set(prediction['top3'])))

    def test_single_book_quarter_handicap_constrains_the_correct_fair_stake(self):
        row = _fixture('one-book', '2024-08-15')
        m2 = marginal.forecast_marginal(row, features.TeamMemory().context(row), marginal.neutral_marginals())
        model = kernel.neutral_kernel()
        base = kernel.forecast(m2, {}, model)['score_matrix']
        alternative = base.copy()
        moved = float(base[2, 1]) * .15
        self.assertGreater(moved, 0.)
        alternative[2, 1] -= moved
        alternative[3, 0] += moved
        margins = np.subtract.outer(np.arange(21), np.arange(21))
        # Home -1.25 has two half-stakes at -1 and -1.5, so a one-goal win half-loses.
        stake = (np.sign(margins - 1.) + np.sign(margins - 1.5)) / 2
        self.assertEqual(stake[2, 1], -.5)

        def fair_share(matrix):
            return float(np.sum(matrix * np.maximum(stake, 0.)) / np.sum(matrix * np.abs(stake)))

        fair = fair_share(alternative)
        close = {'wdl': row['wdl_prices'], 'total': row['total_prices'], 'total_line': row['line'],
                 'ah_line': -1.25, 'ah': {'home': 1 / fair, 'away': 1 / (1 - fair)}}
        path = {'match_id': row['match_id'], 'bookmaker': 'Pinnacle', 'close_proxy': close}
        context = features.TeamMemory().context(row, path)
        self.assertIsNone(context['books_disagreement'])
        self.assertTrue(context['has_ah'])
        self.assertAlmostEqual(context['ah_probs']['home'], fair, places=10)
        adjusted = marginal.forecast_marginal(row, context, marginal.neutral_marginals())
        prediction = kernel.forecast(adjusted, context, model)
        self.assertEqual('hard', prediction['projection']['ah_mode'])
        self.assertAlmostEqual(fair, fair_share(prediction['score_matrix']), places=8)
        missing = features.TeamMemory().context(row, dict(path, close_proxy=dict(close, ah={'home': 1 / fair})))
        self.assertFalse(missing['has_ah'])
        no_ah = marginal.forecast_marginal(row, missing, marginal.neutral_marginals())
        np.testing.assert_array_equal(base, kernel.forecast(no_ah, missing, model)['score_matrix'])

    def test_half_wins_and_push_use_distinct_total_denominators(self):
        rows = [_fixture('half', '2024-09-01'), _fixture('push', '2024-09-01', line=3.),
                _fixture('full', '2024-09-02', goals=(3, 1)), _fixture('missing', '2024-09-02')]
        predictions = [_same_tracks({'primary': '2-1', 'top3': ['2-1', '2-0', '1-1'],
                                     'wdl': 'home', 'total_direction': 'over', 'line': row['line']}) for row in rows[:3]]
        evaluation = score_panel(rows, [*predictions, _same_tracks(None)], {}, draws=64)
        issued = evaluation['full']['tracks']['candidate']
        total = issued['metrics']['actual_ou']
        self.assertEqual(issued['total_settlements'], {'FULL_WIN': 1, 'HALF_WIN': 1, 'PUSH': 1,
                                                       'HALF_LOSS': 0, 'FULL_LOSS': 0})
        self.assertEqual((total['hits'], total['effective_n'], total['full_n']), (1, 2, 3))
        self.assertIs(evaluation['rows'][0]['tracks']['candidate']['outcomes']['actual_ou'], False)
        self.assertTrue(0. < total['full_wilson_ci_95_pct'][0] < total['full_wilson_ci_95_pct'][1] < 100.)

    def test_locked_confidence_order_and_utc8_shared_batch_cutoff(self):
        fitted, prediction = _confidence_artifact()
        rows = [_fixture(f'tie-{i}', '2024-08-15') for i in reversed(range(10))]
        contexts = features.build_contexts(rows)
        forecasts = [prediction] * len(rows)
        locked = ranker.lock_tiers(fitted, forecasts, contexts)
        self.assertEqual(locked['tiers']['direction'], 'higher_is_more_predictable')
        membership = ranker.tier_membership(locked, forecasts, contexts)
        for percent, n in ((50, 5), (30, 3), (20, 2)):
            self.assertEqual([mid for mid, entry in membership.items() if entry[f'in_top_{percent}']],
                             [f'tie-{i}' for i in range(n)])
            self.assertEqual(locked['tiers']['thresholds'][f'top_{percent}']['match_id'], f'tie-{n - 1}')
        shared = {'cohort': 'eng.1', 'clock_mode': ranker.AS_OF,
                  'available_at': '2024-09-01T14:50:00Z', 'batch_cutoff_at': '2024-09-01T15:00:00Z'}
        real_clocks = [dict(shared, match_id='pre-midnight', kickoff_at='2024-09-01T15:59:59Z'),
                       dict(shared, match_id='early', kickoff_at='2024-09-01T16:00:00Z'),
                       dict(shared, match_id='late', kickoff_at='2024-09-02T03:00:00Z')]
        batches = ranker.select_daily_top3(locked, [prediction] * 3, real_clocks)
        self.assertEqual(batches['2024-09-01']['selected_ids'], ['pre-midnight'])
        self.assertEqual(batches['2024-09-02']['selected_ids'], ['early', 'late'])
        with self.assertRaisesRegex(ValueError, 'after the shared batch cutoff'):
            ranker.select_daily_top3(locked, [prediction] * 3,
                                     [*real_clocks[:2], dict(real_clocks[-1], query_time='2024-09-01T17:00:00Z')])
        certified_rows = []
        clocked_contexts = []
        source_times = [('15:10', '15:20', '15:30'), ('15:15', '15:25', '15:35'), ('16:50', '17:00', '17:10')]
        for clock, (quoted, queried, cutoff) in zip(real_clocks, source_times, strict=True):
            day = datetime.fromisoformat(clock['kickoff_at']).astimezone(ranker.MATCH_TZ).date().isoformat()
            clocked_contexts.append(dict(clock, game_date=day))
            market_evidence = {'query_time': f'2024-09-01T{queried}:00Z',
                               'book_quotes': {'Pinnacle': {'wdl': {'quoted_at': f'2024-09-01T{quoted}:00Z'}}}}
            certified_rows.append({'match_id': clock['match_id'], 'cohort': clock['cohort'],
                                   'kickoff_at': clock['kickoff_at'], 'cutoff_at': f'2024-09-01T{cutoff}:00Z',
                                   'market_evidence': market_evidence})
        scoring, prepared = runner.score_dates(certified_rows, clocked_contexts, 'certified')
        per_match, scheduled = runner.ranking_lists('certified', locked, [prediction] * 3, prepared, scoring)
        self.assertEqual(set(per_match), {'pre-midnight', 'early', 'late'})
        day = scheduled['2024-09-02']
        self.assertEqual(day['candidate_ids'], ['early', 'late'])
        self.assertEqual(day['selected_ids'], ['early'])
        self.assertEqual(day['unavailable_at_common_cutoff'], {'late': 'QUOTE_NOT_YET_RECEIVED'})

    def test_three_of_three_and_all_days_use_separate_denominators(self):
        fitted, prediction = _confidence_artifact()
        plan = [('2024-09-01', 3), ('2024-09-03', 2), ('2024-09-05', 3), ('2024-09-07', 1)]
        rows = [_fixture(f'{day}-{i}', day, goals=tuple(map(int, prediction['primary'].split('-'))))
                for day, n in plan for i in range(n)]
        rows[-2].update(home_goals=None, away_goals=None)
        contexts = features.build_contexts(rows)
        predictions = [prediction] * (len(rows) - 1) + [None]
        daily = ranker.select_daily_top3(fitted, predictions, contexts)
        result = score_panel(rows, [_same_tracks(pred) for pred in predictions], {}, draws=64, selection_rule=daily)
        selected = result['selection']['by_tier']['selected_three']
        metrics = selected['tracks']['candidate']['metrics']['score_top1']
        self.assertEqual((selected['all_days'], selected['calendar_days'], selected['days_with_three']), (4, 7, 2))
        self.assertEqual((metrics['all_days']['hits'], metrics['all_days']['n']), (1, 4))
        self.assertEqual((metrics['three_match_days']['hits'], metrics['three_match_days']['n']), (1, 2))
        self.assertEqual((metrics['scorable_days']['hits'], metrics['scorable_days']['n']), (1, 1))
        self.assertEqual(metrics['calendar_days']['n'], 7)
        self.assertEqual(selected['selected_ids_by_date']['2024-09-07'], [])
        self.assertEqual(len(metrics['all_days']['wilson_ci_95_pct']), 2)

    def test_protected_blob_bytes_and_v4_tree_equal_prior_revision(self):
        present = subprocess.run(['git', 'cat-file', '-e', BASE_REVISION], cwd=ROOT, capture_output=True)
        v4 = {path for path in PROTECTED if path.startswith('runtime/v4/')}
        specified = sorted(set(PROTECTED) - v4)
        if not present.returncode:
            raw = subprocess.check_output(['git', 'ls-tree', '-r', '-z', BASE_REVISION, '--', 'runtime/v4', *specified], cwd=ROOT)
            records = [entry.decode().split('\t', 1) for entry in raw.split(b'\0') if entry]
            self.assertEqual({path: metadata.split()[-1] for metadata, path in records}, PROTECTED)
        index = subprocess.check_output(['git', 'ls-files', '--stage', '-z', '--', 'runtime/v4', *specified], cwd=ROOT)
        records = [entry.decode().split('\t', 1) for entry in index.split(b'\0') if entry]
        self.assertEqual({path: metadata.split()[1] for metadata, path in records}, PROTECTED)
        working = subprocess.check_output(['git', 'ls-files', '-z', '--cached', '--others', '--exclude-standard',
                                           '--', 'runtime/v4'], cwd=ROOT)
        self.assertEqual({path.decode() for path in working.split(b'\0') if path}, v4)
        for path, expected in PROTECTED.items():
            with self.subTest(path=path):
                item = ROOT / path
                self.assertTrue(item.is_file() and not item.is_symlink())
                data = item.read_bytes()
                self.assertEqual(hashlib.sha1(f'blob {len(data)}\0'.encode() + data).hexdigest(), expected)

    def test_real_prediction_run_keeps_models_and_old_sharp_read_only(self):
        from predict_active import run
        from prediction_engine import predict_models

        now = datetime.now(timezone.utc)
        kickoff = now + timedelta(hours=3)
        quote_time = (now - timedelta(minutes=3)).isoformat()
        query_time = (now - timedelta(minutes=2)).isoformat()
        fixture = market_capture(extra_book=False)
        fixture.update(gender='male', age='senior', competition='eng.1', phase='PreMatch', identity_verified=True,
                       home='Synthetic Home', away='Synthetic Away', neutral=False, date=kickoff.date().isoformat(),
                       cutoff_at=now.isoformat(), kickoff_at=kickoff.isoformat())
        for quote in [fixture['total_quote'], *fixture['market_snapshots']]:
            quote.update(quoted_at=quote_time, query_time=query_time)
        before_fixture = phase1_lock.encode(fixture)
        with TemporaryDirectory() as root:
            directory = Path(root)
            registry = _market_only_registry(directory, fixture)
            # Only the artifact path is substituted. Both engines and both sidecars run normally.
            lock = {'version': phase1_lock.VERSION, 'protocol': 'WCPP-KPI-REGISTRATION-1',
                    'locked_at': (now - timedelta(days=1)).isoformat(), 'sources': phase1_lock.current_sources(),
                    'marginals': marginal.neutral_marginals(), 'kernel': kernel.neutral_kernel()}
            lock['sha256'] = phase1_lock.sha(phase1_lock.encode(lock))
            lock_path = directory / 'synthetic-lock.json'
            lock_path.write_bytes(phase1_lock.encode(lock))
            files = {path: path.read_bytes() for path in directory.glob('*.json')}
            expected = predict_models(fixture, registry)
            old = sharp.predict(fixture)
            phase1_context_reference._packaged_lock.cache_clear()
            self.addCleanup(phase1_context_reference._packaged_lock.cache_clear)
            with patch.object(phase1_context_reference, 'DEFAULT_LOCK', lock_path):
                result = run(fixture, registry)
            for track, previous in (('current_model', 'current'), ('test_model', 'experimental')):
                for key in ('matrix', 'matrix_hash', 'primary', 'primary_probability', 'top3', 'wdl', 'total'):
                    self.assertEqual(expected[previous].get(key), result[track].get(key), (track, key))
            self.assertEqual(old['status'], 'AVAILABLE')
            self.assertEqual(result['sharp_consensus_reference'], old)
            reference = result['phase1_context_reference']
            self.assertEqual(reference['status'], 'AVAILABLE', reference)
            self.assertEqual(reference['lock_sha256'], lock['sha256'])
            self.assertIs(reference['prediction_values_modified'], False)
            self.assertIs(reference['formal_kpi_eligible'], False)
            self.assertEqual(reference['top3'][0], reference['primary'])
            self.assertEqual(phase1_lock.encode(fixture), before_fixture)
            self.assertEqual({path: path.read_bytes() for path in directory.glob('*.json')}, files)

    def test_signed_lock_and_real_single_evaluation_receipts(self):
        if os.environ.get('WCPP_E2E_REQUIRE_CANDIDATE') != '1':
            self.skipTest('complete assessment assets require WCPP_E2E_REQUIRE_CANDIDATE=1')
        lock_path = Path(os.environ.get('WCPP_PHASE1_LOCK', phase1_lock.DEFAULT_LOCK))
        self.assertTrue(lock_path.is_file(), f'missing signed research lock: {lock_path}')
        locked = phase1_lock.load_lock(lock_path)
        self.assertEqual(locked['kernel']['version'], kernel.VERSION)
        self.assertEqual(locked['marginals']['version'], marginal.VERSION)
        self.assertEqual(locked['ranker']['version'], ranker.VERSION)
        ranker.PredictabilityScorer(locked['ranker'])
        self.assertEqual(locked['assessment']['draws'], 5000)

        evidence = Path(os.environ.get('WCPP_PHASE1_EVIDENCE', ASSESSMENT))
        if evidence.name == 'single-evaluation.json':
            receipt_file = evidence
        elif evidence.name == locked['sha256']:
            receipt_file = evidence / 'single-evaluation.json'
        else:
            receipt_file = evidence / locked['sha256'] / 'single-evaluation.json'
        self.assertTrue(receipt_file.is_file(), f'missing actual single-evaluation receipt: {receipt_file}')
        receipt = json.loads(receipt_file.read_bytes())
        self.assertEqual(receipt['version'], phase1_lock.VERSION)
        self.assertEqual(receipt['lock_sha256'], locked['sha256'])
        self.assertEqual(receipt['locked_at_beijing'], locked['locked_at'])
        self.assertLessEqual(datetime.fromisoformat(locked['locked_at']),
                             datetime.fromisoformat(receipt['evaluated_at_beijing']))
        panels = receipt['panels']
        self.assertEqual(receipt['panels_sha256'], phase1_lock.sha(phase1_lock.encode(panels)))
        expected_counts = {'select': 1752, 'known_holdout': 1752, 'final': 500, 'certified': 86, 'incremental': 48}
        expected_metrics = {'score_top1', 'score_top3', 'wdl', 'actual_ou'}
        self.assertEqual(set(panels), set(expected_counts))

        splits = _splits_directory()
        self.assertIsNotNone(splits, 'actual registered split files required for digest verification')
        data_root = Path(os.environ.get('WCPP_PHASE1_DATA', '/workspace/football-xg-audit-data-20261130'))
        refresh = Path(os.environ.get('WCPP_PHASE1_REFRESH', data_root / runner.DATA_PACKAGE / 'refresh_20261129'))
        self.assertEqual(locked['inputs']['fit']['input_sha256'], phase1_lock.sha((splits / 'fit.jsonl.gz').read_bytes()))
        self.assertEqual(locked['inputs']['select'], panels['select']['input_evidence'])
        for name, expected in expected_counts.items():
            with self.subTest(panel=name):
                document = panels[name]
                self.assertEqual(document['full']['planned'], expected)
                self.assertEqual(document['full']['resolved'], expected)
                self.assertEqual(len(document['rows']), expected)
                self.assertEqual(document['locked_model']['sha256'], locked['sha256'])
                self.assertEqual(document['bootstrap']['draws'], 5000)
                self.assertEqual(document['bootstrap']['seed'], locked['assessment']['seed'])
                self.assertEqual(document['bootstrap']['unit'], 'game_date')
                self.assertEqual(document['bootstrap']['confidence'], .95)
                evidence = document['input_evidence']
                if name == 'incremental':
                    self.assertEqual((evidence['refreshed'], evidence['matched_final'], evidence['new']), (548, 500, 48))
                    self.assertEqual(len(evidence['sources']), 5)
                    for source in evidence['sources']:
                        filename = source['filename']
                        self.assertEqual(Path(filename).name, filename)
                        self.assertEqual(source['sha256'], phase1_lock.sha((refresh / filename).read_bytes()))
                else:
                    raw_path = data_root / runner.CERTIFIED_PATH if name == 'certified' else splits / (runner.BLOCKS[name][0] + '.jsonl.gz')
                    self.assertEqual(evidence['input_sha256'], phase1_lock.sha(raw_path.read_bytes()))
                    if name == 'certified':
                        self.assertEqual(evidence['input_sha256'], runner.CERTIFIED_SHA)
                        for scope, count in (('full', 86), ('big_five', 45), ('nonpush_quarter', 47)):
                            self.assertEqual(document['certified_scope_checks'][scope]['observed_n'], count)
                    self.assertEqual(evidence['ordered_ids_sha256'], phase1_lock.sha(phase1_lock.encode(
                        [row['match_id'] for row in document['rows']])))

                raw = (receipt_file.parent / f'{name}-forecasts.jsonl.gz').read_bytes()
                self.assertEqual(document['locked_model']['frozen_forecasts_sha256'], phase1_lock.sha(raw))
                shows = [json.loads(line) for line in gzip.decompress(raw).splitlines()]
                self.assertEqual(len(shows), expected)
                ids = [row['match_id'] for row in shows]
                self.assertEqual(len(set(ids)), expected)
                self.assertEqual(ids, [row['match_id'] for row in document['rows']])
                self.assertEqual(document['full']['match_ids'], ids)
                selected = json.loads((receipt_file.parent / f'{name}-selected.json').read_bytes())
                self.assertEqual({day: batch['selected_ids'] for day, batch in selected.items()},
                                 document['selection']['by_tier']['selected_three']['selected_ids_by_date'])
                for displayed, scored in zip(shows, document['rows'], strict=True):
                    candidate = displayed['forecasts']['candidate']
                    self.assertEqual(candidate['version'], locked['kernel']['version'])
                    self.assertIn(candidate['wdl'], ('home', 'draw', 'away'))
                    self.assertIn(candidate['total_direction'], ('over', 'under'))
                    self.assertEqual(candidate['line'], displayed['line'])
                    self.assertRegex(candidate['matrix_sha256'], r'^[0-9a-f]{64}$')
                    self.assertEqual(candidate['primary'], candidate['top3'][0])
                    self.assertEqual(len(candidate['top3']), 3)
                    self.assertEqual(len(set(candidate['top3'])), 3)
                    for score in candidate['top3']:
                        self.assertRegex(score, r'^(?:[0-9]|1[0-9]|20)-(?:[0-9]|1[0-9]|20)$')
                    home, away = scored['result']
                    exact = f'{home}-{away}'
                    outcomes = scored['tracks']['candidate']['outcomes']
                    self.assertEqual(outcomes['score_top1'], exact == candidate['primary'])
                    self.assertEqual(outcomes['score_top3'], exact in candidate['top3'])
                metrics = document['full']['tracks']['candidate']['metrics']
                self.assertEqual(set(metrics), expected_metrics)
                for metric_name, metric in metrics.items():
                    denominator = expected - (document['full']['common_total_pushes'] if metric_name == 'actual_ou' else 0)
                    self.assertEqual(metric['full_n'], denominator)
                    self.assertLessEqual(metric['hits'], metric['effective_n'])
                    self.assertEqual(len(metric['full_wilson_ci_95_pct']), 2)
                for baseline in ('B0', 'D1'):
                    self.assertEqual(set(document['full']['paired'][baseline]), expected_metrics)
                    for delta in document['full']['paired'][baseline].values():
                        self.assertGreaterEqual(delta['match_dates'], 2)
                        self.assertEqual(delta['net'], delta['corrected'] - delta['lost'])
                        self.assertEqual(len(delta['date_block_ci_95_pp']), 2)


if __name__ == '__main__':
    unittest.main()
