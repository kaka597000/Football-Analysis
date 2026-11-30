"""Fit on separated development files, seal parameters, then evaluate one immutable replay."""

import argparse
from collections import Counter
from copy import deepcopy
from datetime import datetime, timedelta
import gzip
import json
import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'runtime'), str(ROOT)]
import numpy as np
import scipy
from threadpoolctl import threadpool_limits
from publication import deliver
from storage_lock import exclusive_lock
from research_program import kpi_marginal_models as marginal
from research_program import kpi_score_kernel_v2 as kernel
from research_program import kpi_selective_ranker as ranker
from research_program.kpi_local_market_shape import LEAGUES, pregame
from research_program.kpi_sharp_replay import baseline_forecasts
from research_program.phase1_lock import BEIJING, DEFAULT_LOCK, VERSION, current_sources, encode, load_lock, now_beijing, sha
from scripts.kpi_local_market_experiment import read_rows
from scripts.phase1_context_inputs import TeamMemory, build_contexts, load_market_paths, load_market_paths_from_csvs
from scripts.phase1_context_inputs import market_reference_coverage

BLOCKS = {'fit': ('fit', '2019-08-09', '2024-06-02', 8955),
          'select': ('selection', '2024-08-15', '2025-05-25', 1752),
          'known_holdout': ('2025-26', '2025-08-15', '2026-05-24', 1752),
          'final': ('2026-27', '2026-08-15', '2026-11-08', 500),
          'certified': ('certified', '2026-11-14', '2026-11-22', 86)}
PANELS = ('select', 'known_holdout', 'final', 'certified', 'incremental')
CERTIFIED_PATH = 'workspace-updates/20261129-five-league-kpi/certified-inputs.jsonl.gz'
CERTIFIED_SHA = 'e1c25d6d421c6bbdc6be7dd0a3ebbe98a3b46cc349a058e69febfd2f8addb1a3'
ARCHIVE = 'workspace-updates/20261123-kpi-optimization/source-assets.tar.gz'
DATA_PACKAGE = 'workspace-updates/20261130-phase1-context-kernel'
FOLDS = ('1920', '2021', '2122', '2223', '2324')
DRAW_SEED = 20261130


def json_ready(obj):
    if isinstance(obj, np.ndarray):
        return json_ready(obj.tolist())
    if isinstance(obj, np.generic):
        return json_ready(obj.item())
    if isinstance(obj, dict):
        return {str(k): json_ready(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [json_ready(v) for v in obj]
    return obj


def store(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    deliver(path, data)


def write_rows(path, rows):
    store(path, gzip.compress(b''.join(encode(json_ready(row)) + b'\n' for row in rows), mtime=0))


def load_block(args, name, locked=None):
    if name not in ('fit', 'select') and locked is None:
        raise ValueError('a verified parameter lock is required before opening an evaluation file')
    stub, start, end, count = BLOCKS[name]
    path = args.data_root / CERTIFIED_PATH if name == 'certified' else args.splits_dir / (stub + '.jsonl.gz')
    data_sha = sha(path.read_bytes())
    if name == 'certified' and data_sha != CERTIFIED_SHA:
        raise ValueError('certified quote/label artifact differs from the registered release')
    rows = read_rows(path)
    ids = {r['match_id'] for r in rows}
    days = [r['game_date'] for r in rows]
    if len(rows) != len(ids) or len(ids) != count or (min(days), max(days)) != (start, end):
        raise ValueError('wrong registered population for ' + name)
    if name != 'certified' and any(r['cohort'] not in LEAGUES for r in rows):
        raise ValueError('unexpected league in ' + name)
    return rows, {'input_sha256': data_sha, 'ordered_ids_sha256': sha(encode([r['match_id'] for r in rows])),
                  'n': count, 'from': start, 'through': end}


def development(args):
    memory = TeamMemory()
    sets = {}
    for name in ('fit', 'select'):
        rows, evidence = load_block(args, name)
        seasons = {r['season'] for r in rows}
        if seasons != (set(FOLDS) if name == 'fit' else {'2425'}):
            raise ValueError('unexpected development season')
        market = load_market_paths(rows, args.data_root / ARCHIVE, seasons=seasons)
        ctx = build_contexts(rows, market_paths=market, memory=memory)
        evidence['raw_market_coverage'] = market_reference_coverage(rows, market)
        evidence['same_match_xg_pairs_after_match'] = sum(
            isinstance(r.get('xg_understat'), dict) and all(r['xg_understat'].get(side) is not None for side in ('home','away'))
            for r in rows)
        sets[name] = (rows, ctx, evidence)
    if {r['match_id'] for r in sets['fit'][0]} & {r['match_id'] for r in sets['select'][0]}:
        raise ValueError('overlapping development identities')
    return sets, memory


def _pick(items, indices):
    return [items[i] for i in indices]


def kernel_crossfit(fit, ctx, oof):
    out = [None] * len(fit)
    history = []
    for season in FOLDS:
        target = [i for i, r in enumerate(fit) if r['season'] == season]
        start = min(fit[i]['game_date'] for i in target)
        earlier = [i for i in history if fit[i]['game_date'] < start]
        art = kernel.neutral_kernel()
        if earlier:
            art = kernel.fit_kernel(_pick(oof, earlier), _pick(ctx, earlier), _pick(fit, earlier))
        for i, f in zip(target, kernel.forecast_many(_pick(oof, target), _pick(ctx, target), art), strict=True):
            out[i] = f
        history.extend(target)
    if any(f is None for f in out):
        raise ValueError('missing chronological out-of-fold ranking forecast')
    return out


def fit_lock(args):
    if args.lock.exists():
        doc = load_lock(args.lock)
        print('复用已锁定工件', doc['sha256'], flush=True)
        return doc
    source_hashes = current_sources()
    dev, _ = development(args)
    fit, fc, fa = dev['fit']
    select, sc, sa = dev['select']
    print('拟合与选型', len(fit), len(select), flush=True)
    oof = marginal.rolling_fit_forecasts(fit, fc)
    m2, margins_audit = marginal.select_marginals(marginal.fit_marginals(fit, fc), select, sc)
    sm = marginal.forecast_marginals([pregame(r) for r in select], sc, m2)
    print('完成 M2 前推和选型；开始逐季 M3 与精选器拟合', flush=True)
    rank_fit = kernel_crossfit(fit, fc, oof)
    ranking = ranker.fit_ranker(rank_fit, fc, fit)
    del rank_fit
    m3 = kernel.select_strategy(sm, sc, select, kernel.fit_kernel(oof, fc, fit))
    forecasts = kernel.forecast_many(sm, sc, m3)
    ranking = ranker.lock_tiers(ranking, forecasts, sc, select)
    document = json_ready({'version': VERSION, 'protocol': 'WCPP-KPI-REGISTRATION-1', 'locked_at': now_beijing(),
                'sources': source_hashes, 'inputs': {'fit': fa, 'select': sa}, 'marginals': m2,
                'marginal_selection': margins_audit, 'kernel': m3, 'ranker': ranking,
                'crossfit': {'seasons': list(FOLDS), 'first_season': 'NEUTRAL_MARKET',
                             'stacked_fit': 'EARLIER_SEASONS_AND_STRICTLY_EARLIER_DATE'},
                'runtime': {'python': sys.version.split()[0], 'numpy': np.__version__,
                            'scipy': scipy.__version__, 'training_threads': 1},
                'assessment': {'draws': 5000, 'seed': DRAW_SEED, 'cluster': 'match_day',
                               'cohorts': list(PANELS), 'tier_targets_percent': [100, 50, 30, 20],
                               'extension_cutoff': '2026-11-23', 'certified_features': 'VERIFIED_MARKETS_ONLY',
                               'certified_prices': 'ORIGINAL_FROZEN_PRIMARY_BOOK_BOTH_MARKETS',
                               'historical_clock': 'DATE_PROXY', 'retuning_after_scores': False}})
    if source_hashes != current_sources():
        raise ValueError('source changed during fitting; lock discarded')
    document['sha256'] = sha(encode(document))
    store(args.lock, encode(document) + b'\n')
    print('研究参数已锁定', document['sha256'], document['locked_at'], flush=True)
    return document


def score_dates(rows, contexts, name):
    contexts = deepcopy(contexts)
    result = []
    earliest = {}
    for row, ctx in zip(rows, contexts, strict=True):
        if row['match_id'] != ctx['match_id']:
            raise ValueError('context identities must match market rows')
        scoring_row = dict(row, competition_id=row['cohort'], big_five=row['cohort'] in LEAGUES)
        day = ctx['game_date']
        if name == 'certified':
            kickoff = datetime.fromisoformat(row['kickoff_at']).astimezone(BEIJING)
            day = kickoff.date().isoformat()
            ctx.update(clock_mode='AS_OF', game_date=day, kickoff_at=kickoff.isoformat(),
                       available_at=row['market_evidence']['query_time'])
            scoring_row['available_at'] = ctx['available_at']
            earliest[day] = min(earliest.get(day, kickoff), kickoff)
        scoring_row['game_date'] = day
        result.append(scoring_row)
    for ctx, row in zip(contexts, result, strict=True):
        if name == 'certified':
            ctx['batch_cutoff_at'] = (earliest[ctx['game_date']] - timedelta(microseconds=1)).isoformat()
            row['batch_cutoff_at'] = ctx['batch_cutoff_at']
    return result, contexts


def ranking_lists(name, locked_ranker, candidates, contexts, rows):
    if name != 'certified':
        return (ranker.tier_membership(locked_ranker, candidates, contexts),
                ranker.select_daily_top3(locked_ranker, candidates, contexts))
    # Each match can pass the fixed score threshold at its own recorded cutoff.
    # To rank a slate, only quotes actually available together can compete.
    individual, batch_forecasts, batch_contexts, excluded = {}, [], [], {}
    for row, pred, ctx in zip(rows, candidates, contexts, strict=True):
        single = dict(ctx, batch_cutoff_at=row['cutoff_at'])
        individual.update(ranker.tier_membership(locked_ranker, [pred], [single]))
        cutoff = datetime.fromisoformat(ctx['batch_cutoff_at'])
        available = datetime.fromisoformat(ctx['available_at'])
        quotes = row['market_evidence']['book_quotes']
        times = [datetime.fromisoformat(q['quoted_at']) for group in quotes.values() for q in group.values()]
        valid = available <= cutoff and bool(times) and all(t <= cutoff <= t + timedelta(hours=1) for t in times)
        if valid:
            batch_forecasts.append(pred)
            batch_contexts.append(ctx)
        else:
            excluded[row['match_id']] = 'QUOTE_NOT_YET_RECEIVED' if available > cutoff else 'QUOTE_OUTSIDE_FRESHNESS_WINDOW'
            batch_forecasts.append(None)
            batch_contexts.append({k: ctx[k] for k in ('match_id','game_date','cohort','clock_mode','kickoff_at','batch_cutoff_at')})
    daily = ranker.select_daily_top3(locked_ranker, batch_forecasts, batch_contexts)
    for rule in daily.values():
        rule['cutoff_basis'] = 'EARLIEST_KICKOFF_PROXY'
        rule['unavailable_at_common_cutoff'] = {mid: excluded[mid] for mid in rule['candidate_ids'] if mid in excluded}
    # A tier is ordered by its frozen score, including when each pick was eligible at a different time.
    ordered = sorted(individual, key=lambda mid: (-individual[mid]['score'], mid))
    return {mid: individual[mid] for mid in ordered}, daily


def panel(args, name, locked, rows, contexts, directory, input_receipt):
    from research_program.phase1_evaluation import score_panel
    scores, ctx = score_dates(rows, contexts, name)
    markets = [pregame(row) for row in scores]
    marginal_rows = marginal.forecast_marginals(markets, ctx, locked['marginals'])
    neutral = deepcopy(locked['marginals'])
    neutral['choices']['shape'] = 'poisson'
    poisson = marginal.forecast_marginals(markets, ctx, neutral)
    candidates = kernel.forecast_many(marginal_rows, ctx, locked['kernel'])
    membership, daily = ranking_lists(name, locked['ranker'], candidates, ctx, scores)
    tiers = {f'{percent}%': [k for k, v in membership.items() if v[f'in_top_{percent}']]
             for percent in (50, 30, 20)}
    tiers['100%'] = [r['match_id'] for r in rows]
    tiers['selected_three'] = [k for d in daily.values() for k in d['selected_ids']]
    forecasts = []
    shape_audit = Counter()
    max_residual = {'wdl': 0., 'total': 0.}
    for row, m2, m3, context in zip(markets, marginal_rows, candidates, ctx, strict=True):
        pred = dict(m3)
        matrix = np.asarray(pred.pop('score_matrix'), dtype=float)
        if (matrix.shape != (21, 21) or not np.isfinite(matrix).all() or matrix.min() < 0
                or abs(matrix.sum()-1) > 1e-8 or pred['primary'] != pred['top3'][0]
                or len(set(pred['top3'])) != 3):
            raise ValueError('invalid candidate output for ' + row['match_id'])
        goals = np.add.outer(np.arange(21), np.arange(21))
        observed = np.bincount(goals.ravel(), weights=matrix.ravel(), minlength=41)
        wdl = [np.tril(matrix, -1).sum(), matrix.trace(), np.triu(matrix, 1).sum()]
        max_residual['wdl'] = max(max_residual['wdl'], float(np.max(np.abs(np.array(wdl) - m2['wdl_probs']))))
        max_residual['total'] = max(max_residual['total'], float(np.max(np.abs(observed[:21] - m2['total_probs']))))
        shape_audit['has_history'] += int(bool(context.get('has_history')))
        shape_audit['has_ah'] += int(bool(context.get('has_ah')))
        shape_audit[pred['projection']['ah_mode']] += 1
        pred['matrix_sha256'] = sha(matrix.astype('<f8', copy=False).tobytes())
        base = baseline_forecasts(row)
        forecasts.append({'candidate': pred, 'B0': base['B0'], 'D1': base['sharp']})
    # Freeze the actual displayed opinions and the list of selected IDs before settling.
    row_path = directory / (name + '-forecasts.jsonl.gz')
    write_rows(row_path, ({'match_id': r['match_id'], 'game_date': r['game_date'], 'line': r['line'],
                           'forecasts': f, 'eligibility': membership[r['match_id']]} for r, f in zip(scores, forecasts)))
    store(directory / (name + '-selected.json'), encode(daily))
    evaluation = score_panel(scores, forecasts, tiers, draws=5000, seed=DRAW_SEED, selection_rule=daily,
                             tier_thresholds=locked['ranker']['tiers']['thresholds'], require_common_cutoff=name == 'certified')
    evaluation['input_evidence'] = input_receipt
    evaluation['dispersion'] = dispersion_results(scores, marginal_rows, poisson)
    evaluation['locked_model'] = {'sha256': locked['sha256'], 'shape_audit': dict(shape_audit),
                                  'maximum_m2_marginal_residual': max_residual,
                                  'frozen_forecasts_sha256': sha(row_path.read_bytes())}
    return json_ready(evaluation)


def dispersion_results(scores, fitted, poisson):
    groups = {'all': [], 'line_2_5': [], 'other_lines': [], 'poisson_mean_ge_3_6': []}
    for row, model, reference in zip(scores, fitted, poisson, strict=True):
        total = row['home_goals'] + row['away_goals']
        if not 0 <= total <= 20:
            raise ValueError('observed total outside locked 0..20 support')
        p, q = np.asarray(model['total_probs']), np.asarray(reference['total_probs'])
        loss = [-np.log(max(float(p[total]), 1e-300)), -np.log(max(float(q[total]), 1e-300)),
                float(np.max(abs(p - q)))]
        groups['all'].append(loss)
        groups['line_2_5' if row['line'] == 2.5 else 'other_lines'].append(loss)
        if float(q @ np.arange(len(q))) >= 3.6:
            groups['poisson_mean_ge_3_6'].append(loss)
    return {key: {'n': len(values),
                  'conditional_nll': float(np.mean([v[0] for v in values])) if values else None,
                  'poisson_nll': float(np.mean([v[1] for v in values])) if values else None,
                  'maximum_mass_difference': max((v[2] for v in values), default=None)}
            for key, values in groups.items()}


def single_replay(args, locked):
    from scripts.phase1_incremental import load_extension, certified_overlap
    directory = args.evidence_dir / locked['sha256']
    directory.mkdir(parents=True, exist_ok=True)
    final_path = directory / 'single-evaluation.json'
    with exclusive_lock(str(directory / 'evaluation.lock')):
        if final_path.exists():
            result = json.loads(final_path.read_bytes())
            if result['lock_sha256'] != locked['sha256'] or sha(encode(result['panels'])) != result['panels_sha256']:
                raise ValueError('immutable replay integrity check failed')
            for name, summary in result['panels'].items():
                if sha((directory / (name + '-forecasts.jsonl.gz')).read_bytes()) != summary['locked_model']['frozen_forecasts_sha256']:
                    raise ValueError('cached forecast receipt has changed: ' + name)
            return result
        dev, memory = development(args)
        for k in ('fit', 'select'):
            if dev[k][2] != locked['inputs'][k]:
                raise ValueError('development source differs from lock')
        groups = {'select': dev['select']}
        previous = {r['match_id'] for k in ('fit','select') for r in dev[k][0]}
        for name in ('known_holdout', 'final'):
            rows, receipt = load_block(args, name, locked)
            if previous.intersection(r['match_id'] for r in rows):
                raise ValueError('historical fixture repeated across partitions')
            previous.update(r['match_id'] for r in rows)
            paths = load_market_paths(rows, args.data_root / ARCHIVE, seasons={r['season'] for r in rows})
            receipt['raw_market_coverage'] = market_reference_coverage(rows, paths)
            groups[name] = (rows, build_contexts(rows, market_paths=paths, memory=memory), receipt)
        certified, receipt = load_block(args, 'certified', locked)
        # Use exactly the frozen bookmaker in both markets for all three tracks.
        # The independent audit also retains other books from the same raw feed.
        for row in certified:
            book = row['bookmaker']
            prices = row['frozen_books_wdl'], row['frozen_books_total']
            if prices != ({book: row['wdl_prices']}, {book: row['total_prices']}):
                raise ValueError('original certified line and primary prices have changed')
            row['books_wdl'], row['books_total'] = prices
            all_clocks = row['market_evidence']['book_quotes']
            row['market_evidence'] = {**row['market_evidence'],
                                      'book_quotes': {market: {book: quotes[book]} for market, quotes in all_clocks.items()}}
        receipt['original_frozen_books'] = dict(Counter(row['bookmaker'] for row in certified))
        # Historic features without a timestamp proven at each original cutoff are excluded.
        groups['certified'] = (certified, [TeamMemory().context(row) for row in certified], receipt)
        if not args.no_incremental:
            more, raw, evidence = load_extension(locked, args.refresh_dir, groups['final'][0],
                                                 allow_download=args.fetch_refresh)
            paths = load_market_paths_from_csvs(more, raw, seasons={'2627'})
            evidence['raw_market_coverage'] = market_reference_coverage(more, paths)
            evidence['also_in_certified'] = certified_overlap(more, certified)
            groups['incremental'] = (more, build_contexts(more, market_paths=paths, memory=memory), evidence)
        panels = {}
        for name, (rows, contexts, receipt) in groups.items():
            print('按已锁定规则评估', name, len(rows), flush=True)
            panels[name] = panel(args, name, locked, rows, contexts, directory, receipt)
        result = {'version': VERSION, 'lock_sha256': locked['sha256'], 'locked_at_beijing': locked['locked_at'],
                  'evaluated_at_beijing': now_beijing(), 'panels_sha256': sha(encode(panels)), 'panels': panels}
        store(final_path, encode(result) + b'\n')
        return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--candidate', default='kpi_score_kernel_v2', choices=['kpi_score_kernel_v2'])
    parser.add_argument('--fit-lock', action='store_true', help='Only read the fit and select populations')
    parser.add_argument('--lock', type=Path, default=DEFAULT_LOCK)
    parser.add_argument('--data-root', type=Path, default=os.environ.get('WCPP_PHASE1_DATA'))
    parser.add_argument('--splits-dir', type=Path, default=os.environ.get('WCPP_PHASE1_SPLITS'))
    parser.add_argument('--evidence-dir', type=Path, default=os.environ.get('WCPP_PHASE1_EVIDENCE'))
    parser.add_argument('--refresh-dir', type=Path, default=os.environ.get('WCPP_PHASE1_REFRESH'))
    parser.add_argument('--fetch-refresh', action='store_true', help='Retrieve missing official Football-Data CSVs after lock')
    parser.add_argument('--no-incremental', action='store_true', help='Skip the separate post-November-8 extension')
    parser.add_argument('--splits', default='select,known_holdout,final,certified,incremental')
    parser.add_argument('--draws', type=int, choices=[5000], default=5000)
    parser.add_argument('--out', type=Path)
    parser.add_argument('--md-out', type=Path)
    args = parser.parse_args(argv)
    if args.data_root is None:
        roots = [ROOT.parent / s for s in ('football-xg-audit-data-20261130','kaka597000-Football-Analysis-Data')]
        args.data_root = next((p for p in roots if (p/CERTIFIED_PATH).is_file()), roots[-1])
    pkg = args.data_root / DATA_PACKAGE
    if args.splits_dir is None:
        args.splits_dir = pkg / 'splits'
        if not args.splits_dir.is_dir():
            args.splits_dir = ROOT.parent / 'kpi-research-20261129/splits'
    args.refresh_dir = args.refresh_dir or pkg / 'refresh_20261129'
    if args.fit_lock:
        args.lock.parent.mkdir(parents=True, exist_ok=True)
        with exclusive_lock(str(args.lock.with_suffix('.fit.lock'))), threadpool_limits(limits=1):
            fit_lock(args)
        return 0
    names = args.splits.split(',')
    if len(set(names)) != len(names) or not set(names) <= set(PANELS):
        parser.error('unknown or duplicate panel')
    if args.no_incremental and 'incremental' in names:
        parser.error('incremental was both requested and excluded')
    if args.out is None or args.md_out is None:
        parser.error('evaluation requires both --out and --md-out')
    if any(p.resolve().is_relative_to(ROOT) for p in (args.out, args.md_out)):
        parser.error('write evaluation outputs outside the source tree')
    locked = load_lock(args.lock)
    if args.evidence_dir is None:
        packaged = pkg / 'assessment'
        args.evidence_dir = packaged if (packaged / locked['sha256'] / 'single-evaluation.json').is_file() else args.out.resolve().parent / 'phase1-evidence'
    receipt = single_replay(args, locked)
    from research_program.phase1_evaluation import render_report
    output = {**receipt, 'displayed_panels': names}
    selected = {name: receipt['panels'][name] for name in names}
    store(args.out, encode(output) + b'\n')
    store(args.md_out, render_report(selected, generated_at=receipt['evaluated_at_beijing']).encode('utf-8'))
    print('已核验研究工件', locked['sha256'], '已输出', args.out, args.md_out, flush=True)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
