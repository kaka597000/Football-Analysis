"""Train a dated closing-proxy challenger, with a fixed comparison by season."""

import argparse
from collections import Counter, defaultdict, deque
from concurrent.futures import ProcessPoolExecutor
from datetime import date, datetime, time, timezone
import gzip
import hashlib
from itertools import groupby
import json
import math
from pathlib import Path
import sys

import lightgbm as lgb
import numpy as np
from scipy.optimize import minimize
from scipy.special import logsumexp

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT/'runtime'), str(ROOT/'runtime/v5'), str(ROOT)]
from research.analysis_freeze import aware
from research_program import kpi_score_candidate as model
from research_program.score_form import WINDOW, cell_index, poisson_matrix, summarize

SEASONS = {'fit': ('1920','2021','2122','2223','2324'), 'select': ('2425',),
           'known_holdout': ('2526',), 'final': ('2627',)}
DIRECTIONS = ('home','draw','away')
REGULARIZATION = .008
OWN_XG_COUNT = model.FEATURE_NAMES.index('own_xg_n')
OWN_HISTORY_COUNT = model.FEATURE_NAMES.index('own_n')
XG_VALUE_COLUMNS = tuple(f'{side}_{field}' for side in ('own', 'opponent') for field in ('xgf', 'xga'))
XG_COUNT_COLUMNS = ('own_xg_n', 'opponent_xg_n')
XG_RECIPES = ('form_xg', 'blend_25', 'blend_50')


def historical_xg_pair(row, cutoff=None):
    """Select a complete provider pair from a normalized post-match record."""
    for key in ('xg_understat', 'xg'):
        values = row.get(key)
        if not isinstance(values, dict):
            continue
        pair = values.get('home'), values.get('away')
        try:
            if not all(type(value) in (int, float) and value >= 0 and math.isfinite(value) for value in pair):
                continue
            available_at = values.get('data_available_at')
            if available_at is not None:
                if not isinstance(available_at, str):
                    continue
                available = aware(available_at)
                if cutoff is not None and available > cutoff:
                    continue
        except (TypeError, ValueError, OverflowError):
            continue
        return pair
    return None


def form_cutoff(fixture, target_day):
    cutoff = fixture.get('cutoff_at')
    kickoff = fixture.get('kickoff_at')
    if cutoff and kickoff and aware(cutoff) >= aware(kickoff):
        raise ValueError('xG feature cutoff must be before kickoff')
    return aware(cutoff or kickoff) if cutoff or kickoff else datetime.combine(target_day, time.min, tzinfo=timezone.utc)


def prior_form(games, target_day, cutoff, team):
    history = []
    for game in reversed(games):
        home_xg, away_xg = historical_xg_pair(game, cutoff) or (None, None)
        at_home = game['home'] == team
        own, opponent = ('home', 'away') if at_home else ('away', 'home')
        xgf, xga = (home_xg, away_xg) if at_home else (away_xg, home_xg)
        history.append({'date': game['game_date'], 'gf': game[own + '_goals'], 'ga': game[opponent + '_goals'],
                        'xgf': xgf, 'xga': xga})
    return summarize(history, target_day)


def bilateral_prior_xg(features):
    return (features[:, :, OWN_XG_COUNT] > 0).all(axis=1)


def prior_window_counts(features):
    return {side: {'matches': int(row[OWN_HISTORY_COUNT]), 'xg_pairs': int(row[OWN_XG_COUNT])}
            for side, row in zip(('home', 'away'), features, strict=True)}


def prior_xg_fallback(features):
    if not (features[:, OWN_HISTORY_COUNT] > 0).all():
        return 'insufficient_prior_matches'
    if not (features[:, OWN_XG_COUNT] > 0).all():
        return 'missing_paired_prior_xg'
    return None


def fallback_counts(reasons):
    return {reason: {'matches': matches, 'fraction_of_population': matches / len(reasons)}
            for reason, matches in sorted(Counter(reason for reason in reasons if reason).items())}


def xg_training_preflight(examples, use_xg, *, partitions=SEASONS, require_market=False):
    """Count true historical xG inputs over all fixtures in each date split."""
    if type(use_xg) is not bool:
        raise ValueError('use_xg must be boolean')

    def coverage(rows):
        total = len(rows)
        counts = np.stack([row[3][:, OWN_XG_COUNT] for row in rows]) if rows else np.empty((0, 2))
        home, away = (counts > 0).T
        matches = int((home & away).sum())
        return {'eligible_matches': total, 'both_teams_prior_xg_matches': matches,
                'home_prior_xg_matches': int(home.sum()), 'away_prior_xg_matches': int(away.sum()),
                'prior_xg_coverage': matches / total if total else None,
                'prior_xg_missing_reasons': fallback_counts([prior_xg_fallback(row[3]) for row in rows]),
                'same_match_xg_pairs_postmatch_only': sum(historical_xg_pair(row[0]) is not None for row in rows)}

    splits = {}
    for name in partitions:
        rows = [row for row in examples if row[1] == name]
        by_cohort = defaultdict(list)
        for row in rows:
            by_cohort[row[0]['cohort']].append(row)
        splits[name] = {**coverage(rows), 'by_cohort': {key: coverage(group)
                        for key, group in sorted(by_cohort.items())}}
    fit = coverage([row for row in examples if row[1] == 'fit' and (not require_market or row[0].get('market'))])
    passes = 2 * fit['both_teams_prior_xg_matches'] > fit['eligible_matches']
    return {'schema': 'WCPP-XG-TRAINING-PREFLIGHT-1', 'use_xg': use_xg,
            'status': ('PASSED' if passes else 'INSUFFICIENT_PRIOR_XG_COVERAGE') if use_xg else 'NOT_REQUIRED',
            'minimum_coverage_exclusive': .5, 'gated_partition': 'fit', 'window_matches_per_team': WINDOW,
            'gate_population': 'PRICED_FIT_FIXTURES' if require_market else 'ALL_ELIGIBLE_FIT_FIXTURES', 'gated_fit': fit,
            'coverage_definition': 'Both teams have at least one complete finite nonnegative xG/xGA pair in '
                                   'their previous six league matches dated strictly before the target day. '
                                   'Each split covers every eligible fixture. The gate uses the actual fit population.',
            'input_xg_fields': ['xg_understat.home', 'xg_understat.away', 'xg.home', 'xg.away'],
            'xg_measure': 'EXPECTED_GOALS_INCLUDING_PENALTIES',
            'availability_time_basis': 'Explicit source data_available_at must be at or before the fixture cutoff, '
                                       'kickoff, or start of target date when a clock is absent. Null availability '
                                       'uses date-only retrospective history.',
            'information_set': 'STRICT_PRIOR_MATCH_DATE_HISTORICAL_PROXY', 'historical_asof_certified': False,
            'splits': splits}


def require_training_preflight(path, examples, use_xg, *, partitions=SEASONS, require_market=False):
    preflight = xg_training_preflight(examples, use_xg, partitions=partitions, require_market=require_market)
    preflight['source_data_sha256'] = signature(path)
    print(json.dumps({'xg_training_preflight': preflight}, allow_nan=False), flush=True)
    if preflight['status'] == 'INSUFFICIENT_PRIOR_XG_COVERAGE':
        fit = preflight['gated_fit']
        raise ValueError('xG training requires strictly greater than 50% bilateral prior xG coverage '
                         f"({fit['both_teams_prior_xg_matches']}/{fit['eligible_matches']} fit fixtures)")
    return preflight


def read_archive_rows(path):
    opener = gzip.open if Path(path).suffix == '.gz' else open
    with opener(path, 'rt', encoding='utf-8') as handle:
        for line in handle:
            yield json.loads(line)


def require_priced_partitions(examples, partitions):
    priced = [row for row in examples if row[0].get('market')]
    counts = dict.fromkeys(partitions, 0)
    for _, partition, _, _ in priced:
        counts[partition] += 1
    missing = [name for name, count in counts.items() if count == 0]
    if missing:
        print(json.dumps({'training_input_preflight': {'status': 'MISSING_MARKET_PARTITIONS',
                                                        'priced_match_counts': counts,
                                                        'missing_partitions': missing}}), flush=True)
        raise ValueError(f'normalized market input is required in partitions {", ".join(missing)}')
    return priced


def read_examples(path):
    seasons = {s: group for group, seq in SEASONS.items() for s in seq}
    data = []
    split_dates = defaultdict(set)
    for r in read_archive_rows(path):
        if r['cohort'] in model.LEAGUES and r['season'] in seasons:
            if (r['historical_proxy'] is not True or r['score_basis'] != 'regulation_90'
                    or r['stage'] != 'regular'):
                raise ValueError('expected a historical closing proxy with a regular league regulation score')
            data.append(r)
            split_dates[seasons[r['season']]].add(date.fromisoformat(r['game_date']))
    if len({r['match_id'] for r in data}) != len(data):
        raise ValueError('duplicate historical match identities')
    for name in SEASONS:
        if not split_dates[name]:
            raise ValueError(f'missing date partition {name}')
    for earlier, later in zip(SEASONS, list(SEASONS)[1:]):
        if max(split_dates[earlier]) >= min(split_dates[later]):
            raise ValueError(f'overlapping date partitions {earlier} and {later}')
    history = defaultdict(lambda: deque(maxlen=WINDOW))
    full = defaultdict(int)
    examples = []
    for day, values in groupby(sorted(data, key=lambda r: r['game_date']), key=lambda r: r['game_date']):
        matches = list(values)
        day_date = date.fromisoformat(day)
        for r in matches:
            split = seasons[r['season']]
            full[split] += 1
            cutoff = form_cutoff(r, day_date)
            recent = [prior_form(history[r['cohort'], r[role]], day_date, cutoff, r[role]) for role in ('home','away')]
            actual = [int(r['home_goals']),int(r['away_goals'])]
            if min(actual)<0 or max(actual)>=min(model.SHAPE):
                raise ValueError('historical result outside score support')
            examples.append((r, split, actual, model.form_features(r['cohort'], *recent)))
        for r in matches:
            for role in ('home', 'away'):
                history[r['cohort'], r[role]].append(r)
    return examples, dict(full)


def means_fit(features, actual, use_xg):
    x = features.copy()
    if not use_xg:
        model.mask_xg(x)
    params={'objective':'poisson','num_leaves':12,'min_data_in_leaf':150,
            'learning_rate':.04,'lambda_l2':3.,'verbosity':-1,
            'num_threads':3,'seed':33,'deterministic':True,'force_col_wise':True}
    train = lgb.Dataset(x.reshape(-1,x.shape[-1]), label=actual.ravel(), feature_name=list(model.FEATURE_NAMES))
    return lgb.train(params,train,num_boost_round=125).model_to_string()


def xg_fit_diagnostics(model_text):
    booster = model.booster(model_text)
    names = booster.feature_name()
    if tuple(names) != model.FEATURE_NAMES:
        raise ValueError('fitted form feature schema differs from the training input')
    splits = dict(zip(names, booster.feature_importance(importance_type='split').tolist()))
    value_splits = {name: splits[name] for name in XG_VALUE_COLUMNS}
    coverage_splits = {name: splits[name] for name in XG_COUNT_COLUMNS}
    return {'value_column_splits': value_splits, 'coverage_column_splits': coverage_splits,
            'learned_value_splits': any(value_splits.values())}


def fit_tilt(matrix, actual):
    cols = model.market_context(matrix)
    cell = cell_index(matrix.shape[1:])
    scores = np.minimum(actual,4) @ [5,1]
    groups = np.stack([matrix[:,cell==i].sum(axis=-1) for i in range(25)],axis=1)
    logits_base=np.log(np.maximum(groups,1e-250))
    observed=np.eye(25)[scores]
    def objective(beta):
        b=beta.reshape(cols.shape[-1],25)
        logits=logits_base+cols@b
        lognorm=logsumexp(logits,axis=1,keepdims=True)
        loss=np.mean(lognorm[:,0]-logits[np.arange(len(scores)),scores])+.5*REGULARIZATION*np.sum(beta**2)
        grad=cols.T@(np.exp(logits-lognorm)-observed)/len(scores)+REGULARIZATION*b
        return loss,grad.ravel()
    solve=minimize(objective,np.zeros(cols.shape[-1]*25),method='L-BFGS-B',jac=True,
                   options={'maxiter':180,'gtol':1e-7,'ftol':1e-12})
    if not solve.success:
        raise ValueError(f'score calibration did not converge: {solve.message}')
    return solve.x.reshape(cols.shape[-1],25)


def score_arrays(matrices, actual, lines):
    flat=matrices.reshape(len(actual),-1)
    top=np.argsort(-flat,axis=1,kind='stable')[:,:3]
    home,away=np.indices(matrices.shape[-2:])
    true_index=actual[:,0]*matrices.shape[-1]+actual[:,1]
    true_total=actual.sum(axis=1)
    truth_wdl=np.where(actual[:,0]>actual[:,1],0,np.where(actual[:,0]==actual[:,1],1,2))
    dirp=np.stack([matrices[:,mask].sum(axis=1) for mask in (home>away,home==away,home<away)],axis=1)
    wdl=(dirp>=dirp.max(axis=1,keepdims=True)-1e-12).argmax(axis=1)
    total=home+away
    sides=np.empty(len(actual),int)
    settlements=np.empty(len(actual),int)
    for line in sorted(set(lines)):
        idx=np.flatnonzero(lines==line)
        picks=matrices[idx]
        legs=(line,line) if (float(line)*2).is_integer() else (line-.25,line+.25)
        settlegrid=sum(np.sign(total-leg).astype(int) for leg in legs)
        # Identical non-push denominator for both directions. Tie resolved by settlement balance.
        o=picks[:,settlegrid==2].sum(axis=-1);u=picks[:,settlegrid==-2].sum(axis=-1)
        net=np.sum(picks*settlegrid,axis=(1,2))
        is_over=(o-u>1e-12) | ((np.abs(o-u)<=1e-12) & (net>=-1e-12))
        sides[idx]=np.where(is_over,1,-1)
        settlements[idx]=sides[idx]*sum(np.sign(true_total[idx]-leg).astype(int) for leg in legs)
    return dict(top=top, exact=top[:,0]==true_index, three=(top==true_index[:,None]).any(axis=1),
                wdl=wdl, wdl_hit=wdl==truth_wdl, ou=sides, settlement=settlements,
                logloss=-np.log(np.maximum(flat[np.arange(len(actual)),true_index],1e-250)))


def summary(pack):
    n=len(pack['exact'])
    totals={name:int((pack['settlement']==code).sum()) for name,code in
            [('win',2),('half_win',1),('push',0),('half_loss',-1),('loss',-2)]}
    return dict(n=n,primary=int(pack['exact'].sum()),top3=int(pack['three'].sum()),
                wdl=int(pack['wdl_hit'].sum()),total_full_win=totals['win'],
                total_non_push=n-totals['push'],settlements=totals,
                joint_log_loss=float(pack['logloss'].mean()))


def signature(data):
    return hashlib.sha256(Path(data).read_bytes()).hexdigest()


def train(path, out, protocol, jobs, *, use_xg=True, preflight_only=False):
    examples, population = read_examples(path)
    preflight = require_training_preflight(path, examples, use_xg)
    if preflight_only:
        return preflight
    data = require_priced_partitions(examples, SEASONS)
    # Form training uses every match in the fit period, including rows missing prices.
    train_rows=[v for v in examples if v[1]=='fit']
    x=np.stack([r[3] for r in train_rows])
    y=np.array([r[2] for r in train_rows])
    source_protocol_sha256 = signature(protocol)
    f_goal=means_fit(x,y,False)
    f_xg=means_fit(x,y,True) if use_xg else None
    diagnostics = xg_fit_diagnostics(f_xg) if use_xg else None
    recs,splits,ys,xs=zip(*data)
    labels=np.array(splits)
    actual=np.array(ys)
    x=np.stack(xs)
    lines=np.array([r['market']['total']['line'] for r in recs])
    print('fit models; constructing same-quote markets',len(data),population,flush=True)
    if jobs>1:
        with ProcessPoolExecutor(max_workers=jobs) as pool:
            m=np.stack(list(pool.map(model.quotes_matrix,recs,chunksize=84)))
    else:
        m=np.stack([model.quotes_matrix(r) for r in recs])
    fit=labels=='fit'
    calibration=fit_tilt(m[fit],actual[fit])
    tilt=model.recalibrate(m,calibration)
    goals_features=x.copy()
    model.mask_xg(goals_features)
    goal_rates = model.expected_form(f_goal, goals_features)
    all_matrices = {'market': m, 'market_tilt': tilt,
                    'form_goals': np.stack([poisson_matrix(pair, model.SHAPE) for pair in goal_rates])}
    covered = bilateral_prior_xg(x)
    fallback = np.asarray([prior_xg_fallback(row) for row in x], dtype=object)
    if use_xg:
        rates = goal_rates.copy()
        if covered.any():
            rates[covered] = model.expected_form(f_xg, x[covered])
        xg_matrix = np.stack([poisson_matrix(pair, model.SHAPE) for pair in rates])
        all_matrices.update(form_xg=xg_matrix, blend_25=.75*tilt+.25*xg_matrix, blend_50=.50*tilt+.50*xg_matrix)
    xg_evaluation = {}
    for split in SEASONS:
        mask = labels == split
        available = int(covered[mask].sum())
        xg_evaluation[split] = {'priced_matches': int(mask.sum()),
                                'form_xg_matches': available if use_xg else 0,
                                'form_goals_fallback_matches': int(mask.sum()) - available if use_xg else 0,
                                'fallback_reasons': fallback_counts(fallback[mask]) if use_xg else {},
                                'status': ('XG_AVAILABLE' if available else 'FALLBACK_ONLY') if use_xg else 'DISABLED'}
    def eval_arm(arm,mat,mask):return score_arrays(mat[mask],actual[mask],lines[mask])
    mask=labels=='select'
    tuning={k:summary(eval_arm(k,v,mask)) for k,v in all_matrices.items()
            if k not in XG_RECIPES or xg_evaluation['select']['form_xg_matches']}
    def objective(name):
        z=tuning[name]
        return z['primary'], z['top3'], z['wdl'], z['total_full_win']/z['total_non_push'], -z['joint_log_loss']
    selected=max(tuning,key=objective)
    output={'version':model.VERSION,'selected_recipe':selected,'built_at':datetime.now(timezone.utc).isoformat(),
            'selection_end':max(r['game_date'] for r,l in zip(recs,labels) if l=='select'),
            'source_data_sha256':preflight['source_data_sha256'],'protocol_sha256':source_protocol_sha256,
            'fit_end':max(r['game_date'] for r,split,*_ in train_rows if split=='fit'),
            'tilt':calibration.tolist(),'form_goals':f_goal,'use_xg':use_xg,
            'xg_training_preflight':preflight,
            'features':list(model.FEATURE_NAMES),'source_date_basis':'historical closing-time proxy'}
    if use_xg:
        output.update(form_xg=f_xg, xg_fit_diagnostics=diagnostics)
    output['artifact_sha256']=model.artifact_identity(output)
    out.mkdir(parents=True,exist_ok=True)
    with (out/'artifact.json').open('x') as handle:
        handle.write(json.dumps(output,indent=2,allow_nan=False)+'\n')
    # Execute final evaluation only after selecting the recipe and serializing its artifact.
    report={'version':model.VERSION,'selected_recipe':selected,'population':population,
            'xg_training_preflight':preflight,'xg_fit_diagnostics':diagnostics,'xg_evaluation':xg_evaluation,
            'pricing_method':'archival closing proxy; phase valid; total at actual source line',
            'time_partitions':SEASONS,'selection':tuning,'checks':{}}
    for split in ('known_holdout','final'):
        mask=labels==split
        results={k:eval_arm(k,v,mask) for k,v in all_matrices.items()}
        stats={k:summary(v) for k,v in results.items()}
        b=results['market']; z=results[selected]
        paired={}
        for name in ('exact','three','wdl_hit','settlement'):
            left,right=b[name],z[name]
            if name=='settlement':
                eligible=left!=0
                left,right=left[eligible]==2,right[eligible]==2
            gain=int((right & ~left).sum());loss=int((left & ~right).sum())
            paired[name]={'n':len(left),'gains':gain,'losses':loss,'net':gain-loss}
        report['checks'][split]={'all_trials':stats,'selected':stats[selected],'paired_market':paired}
        with (out/f'{split}-predictions.jsonl').open('x') as handle:
            for j, index in enumerate(np.flatnonzero(mask)):
                row = recs[index]
                forecast = {}
                for recipe, item in results.items():
                    wants_xg = recipe in XG_RECIPES
                    triggered = wants_xg and bool(covered[index])
                    component = None
                    if wants_xg or recipe == 'form_goals':
                        component = 'form_xg' if triggered else 'form_goals'
                    forecast[recipe] = {
                        'top3': [f'{n//model.SHAPE[1]}-{n%model.SHAPE[1]}' for n in item['top'][j]],
                        'wdl': DIRECTIONS[item['wdl'][j]], 'settlement': int(item['settlement'][j]),
                        'feature_triggered': triggered, 'form_component': component,
                        'fallback_reason': fallback[index] if wants_xg else None}
                handle.write(json.dumps({'id': row['match_id'], 'cohort': row['cohort'], 'date': row['game_date'],
                                         'actual': actual[index].tolist(), 'line': float(lines[index]),
                                         'prior_window': prior_window_counts(x[index]), 'forecast': forecast},
                                        allow_nan=False) + '\n')
    with (out/'evaluation.json').open('x') as handle:
        handle.write(json.dumps(report,indent=2,allow_nan=False)+'\n')
    print(json.dumps(report,indent=2),flush=True)


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('data',type=Path)
    parser.add_argument('--protocol',type=Path)
    parser.add_argument('--out',type=Path)
    parser.add_argument('--jobs',type=int,default=4)
    parser.add_argument('--use-xg', action=argparse.BooleanOptionalAction, default=True,
                        help='fit the xG comparison when bilateral prior coverage passes (default: enabled)')
    parser.add_argument('--preflight-only', action='store_true', help='report coverage without fitting a model')
    args=parser.parse_args()
    if not args.preflight_only and (args.protocol is None or args.out is None):
        parser.error('training requires --protocol and --out')
    train(args.data,args.out,args.protocol,args.jobs,use_xg=args.use_xg,preflight_only=args.preflight_only)
