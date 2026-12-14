"""Replay the registered Big Five closing-price panel with B0, C1, C2b and D1."""

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import date
import gzip
from hashlib import sha256
from inspect import getsource
import json
from math import isfinite
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import zlib


ROOT = Path(__file__).resolve().parents[1]
BASE_COMMIT = '52de4105bca9da0eb77e8b868a26224c0f6bbb10'
B0_COMMIT = 'ef523b02a18846596cae9eed1bb54da8e638fe4b'
DATA_COMMIT = 'd8dbad50b1e45a250716fa84050af3a18412f55c'
SPLIT_DIRECTORY = Path('workspace-updates/20261130-phase1-context-kernel/splits')
SPLITS = {
    '2024/25': ('selection', 'tune_2425', 1752,
                'd46185dfebda815e0dd7fd665a297f95edb6fde60d0cc906a4babbadad1145df'),
    '2025/26': ('2025-26', 'secondary_2526_previously_examined', 1752,
                'c60b88a1817a27867df4d0e84c12d5948cef964bc41b5bf0c6fce58717190b53'),
    '2026/27': ('2026-27', 'holdout_2627_pre_nov21', 500,
                '133ae7ad498e81dccdb9765ee202d207e557589d29268be0da42d06aba4c7699'),
}
LEAGUES = {'eng.1', 'esp.1', 'ger.1', 'ita.1', 'fra.1'}
WDL = ('home', 'draw', 'away')
TOTAL_SIDES = ('over', 'under')
ARMS = ('B0', 'C1', 'C2b', 'D1')
METRICS = ('top1', 'top3', 'wdl', 'total_full_win')
SETTLEMENT = ('win', 'half_win', 'push', 'half_loss', 'loss')
SHARP_FILES = ('runtime/sharp_consensus_kernel.py', 'runtime/competition_scope.py', 'runtime/quote_contract.py')
B0_FILES = (
    'runtime/research_program/__init__.py', 'runtime/research_program/kpi_sharp_replay.py',
    'runtime/research_program/market_baseline.py', 'runtime/research_program/three_arm_model.py',
    'runtime/research_program/elo_kelly_shadow.py', 'runtime/research_program/sharp_consensus_kernel.py',
    'runtime/v2/model.py', 'runtime/v2_test/data_contract.py',
)


def json_bytes(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(',', ':')).encode()


def finite_float(value):
    number = float(value)
    if not isfinite(number):
        raise ValueError('nonfinite JSON number')
    return number


def git(repo, *args):
    return subprocess.check_output(['git', '-C', str(repo), *args], stderr=subprocess.PIPE,
                                   env=dict(os.environ, GIT_NO_LAZY_FETCH='1'))


def commit_at(repo, ref):
    return git(repo, 'rev-parse', '--verify', '--end-of-options', f'{ref}^{{commit}}').decode().strip()


def load_splits(root, ref):
    """Read the released splits from a checkout directory or its local Git objects."""
    rows, assets = [], {}
    revision = None
    if ref:
        try:
            revision = commit_at(root, ref)
        except subprocess.CalledProcessError:
            pass
    for season, (filename, partition, expected, checksum) in SPLITS.items():
        name = f'{filename}.jsonl.gz'
        relative = SPLIT_DIRECTORY / name
        locations = [root / name, root / 'splits' / name, root / relative]
        path = relative if ref else next((p for p in locations if p.is_file()), locations[0])
        asset = assets[season] = {'path': str(path), 'expected': expected, 'loaded': 0}
        if ref and not revision:
            asset['status'] = 'DATA_REVISION_UNAVAILABLE'
            continue
        try:
            content = git(root, 'cat-file', 'blob', f'{revision}:{relative.as_posix()}') if ref else path.read_bytes()
        except (FileNotFoundError, subprocess.CalledProcessError):
            asset['status'] = 'SPLIT_ASSET_ABSENT'
            continue
        except OSError:
            asset['status'] = 'SPLIT_ASSET_UNREADABLE'
            continue
        asset['sha256'] = sha256(content).hexdigest()
        asset['matches_registered_sha256'] = asset['sha256'] == checksum
        try:
            records = [json.loads(line, parse_constant=finite_float, parse_float=finite_float)
                       for line in gzip.decompress(content).splitlines()]
        except (EOFError, OSError, UnicodeError, ValueError, zlib.error):
            asset['status'] = 'SPLIT_ASSET_MALFORMED'
            continue
        asset['loaded'] = len(records)
        if len(records) != expected:
            asset['status'] = 'SPLIT_SIZE_MISMATCH'
        elif not asset['matches_registered_sha256']:
            asset['status'] = 'SPLIT_CHECKSUM_MISMATCH'
        else:
            asset['status'] = 'AVAILABLE'
        rows.extend((season, partition, index, row) for index, row in enumerate(records, 1))
    return rows, {'requested_ref': ref, 'commit': revision, 'registered_commit': DATA_COMMIT, 'splits': assets}


def finite_number(value):
    try:
        return type(value) in (int, float) and isfinite(value)
    except OverflowError:
        return False


def prices_valid(value, keys):
    return (isinstance(value, dict) and set(value) == set(keys)
            and all(finite_number(odd) and odd > 1 for odd in value.values()))


def fixture_identity_valid(row, season, partition):
    fields = ('cohort', 'game_date', 'home', 'away')
    if any(not isinstance(row.get(key), str) or not row[key].strip() for key in fields):
        return False
    try:
        year = int(season[:4])
        day = date.fromisoformat(row['game_date'])
    except ValueError:
        return False
    identity = '|'.join(row[key] for key in fields)
    match_id = 'football-data:' + sha256(identity.encode()).hexdigest()[:24]
    return (row.get('match_id') == match_id and row['cohort'] in LEAGUES and row['home'] != row['away']
            and row.get('season') == season[2:4] + season[-2:] and row.get('partition') == partition
            and date(year, 7, 1) <= day < date(year + 1, 7, 1) and row.get('stage') == 'regular')


def fixture_input(row, season, partition, index, occurrences):
    row = row if isinstance(row, dict) else {}
    result = {key: row.get(key) for key in ('match_id', 'cohort', 'game_date', 'home', 'away', 'home_goals',
                                           'away_goals', 'source_file', 'source_line', 'source_sha256')}
    result.update(season=season, asset_row=index, market=None, issues=[])
    issues = result['issues']
    if not fixture_identity_valid(row, season, partition):
        return dict(result, issues=['INVALID_FIXTURE_IDENTITY_OR_SPLIT'])
    if occurrences[row['match_id']] != 1:
        return dict(result, issues=['DUPLICATE_FIXTURE_ID'])
    if row.get('score_basis') != 'regulation_90':
        return dict(result, issues=['REGULATION_90_REQUIRED'])
    if any(row.get(field) is None for field in ('home_goals', 'away_goals')):
        issues.append('RESULT_ABSENT')
    elif any(type(row[field]) is not int or row[field] < 0 for field in ('home_goals', 'away_goals')):
        issues.append('RESULT_INVALID')

    if (row.get('historical_proxy') is not True or row.get('timestamp_certified') is not False
            or row.get('evidence_type') != 'historical_closing_proxy'
            or row.get('quoted_at') is not None or row.get('first_known_at') is not None):
        issues.append('CLOSING_PROXY_PROVENANCE_REQUIRED')
        return result
    line, book = row.get('line'), row.get('bookmaker')
    if line is None:
        issues.append('ACTUAL_LINE_ABSENT')
    elif not finite_number(line) or line < 0 or not (line * 4.0).is_integer():
        issues.append('ACTUAL_LINE_INVALID')
    has_bookmaker = isinstance(book, str) and bool(book.strip())
    if not has_bookmaker:
        issues.append('B0_BOOKMAKER_ABSENT')
    for price_key, pool_key, sides in (('wdl_prices', 'books_wdl', WDL), ('total_prices', 'books_total', TOTAL_SIDES)):
        if row.get(price_key) is None:
            issues.append(f'{price_key.upper()}_ABSENT')
        elif not prices_valid(row[price_key], sides):
            issues.append(f'{price_key.upper()}_INVALID')
        pool = row.get(pool_key)
        if not pool:
            issues.append(f'{pool_key.upper()}_ABSENT')
        elif not isinstance(pool, dict) or any(not name.strip() or not prices_valid(p, sides) for name, p in pool.items()):
            issues.append(f'{pool_key.upper()}_INVALID')
        elif has_bookmaker and pool.get(book) != row.get(price_key):
            issues.append(f'{pool_key.upper()}_PRIMARY_BOOK_CONFLICT')
        elif len({name.strip().casefold() for name in pool}) != len(pool):
            issues.append(f'{pool_key.upper()}_DUPLICATE_BOOK')
    if all(issue.startswith('RESULT_') for issue in issues):
        result['market'] = {key: row[key] for key in ('match_id', 'line', 'bookmaker', 'wdl_prices', 'total_prices',
                                                      'books_wdl', 'books_total')}
    return result


def source_files(root, commit, filenames, destination, *, worktree=False):
    identities = {}
    for name in filenames:
        committed = git(root, 'cat-file', 'blob', f'{commit}:{name}')
        data = (root / name).read_bytes() if worktree else committed
        path = destination / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        identities[name] = {'sha256': sha256(data).hexdigest(), 'matches_commit': committed == data}
    return identities


def unavailable(reason, detail=None):
    return {'status': 'ABSTAIN', 'reason': reason, 'detail': detail}


def matrix_digest(matrix):
    return sha256(matrix.astype('<f8', copy=False).tobytes(order='C')).hexdigest()


def forecast(picks, top3, matrix):
    return dict(picks, status='AVAILABLE', top3=top3, matrix_sha256=matrix_digest(matrix))


def b0_forecast(b0, market):
    line = float(market['line'])
    try:
        _, matrix = b0.market_baseline.quote_only_matrices(market['wdl_prices'], dict(market['total_prices'], line=line))
    except (ValueError, RuntimeError) as error:
        return unavailable('MARKET_CONSTRAINTS_UNREPRESENTABLE', str(error))
    picks = b0.score_picks(matrix, line=line)
    picks['wdl'] = b0._historical_wdl(matrix)
    return forecast(picks, b0.top_three_scores(matrix), matrix)


def sharp_forecasts(sharp, market):
    line = float(market['line'])
    try:
        engine = sharp.sharp_consensus_matrices(market['books_wdl'], market['books_total'], line)
    except (ValueError, RuntimeError) as error:
        return dict.fromkeys(ARMS[1:], unavailable('MARKET_CONSTRAINTS_UNREPRESENTABLE', str(error)))
    consensus, kernel = engine['consensus_matrix'], engine['kernel_matrix']
    d1_fields = {key: engine[key] for key in ('primary', 'primary_probability', 'wdl', 'wdl_probabilities')}
    d1_dir = engine['total'].get('selected_direction') or engine['total']['strict_full_win_direction']
    d1_fields['total'] = {**engine['total'], 'direction': d1_dir}
    c1_fields = sharp.score_picks(consensus, line=line)
    c1_fields['total'].pop('objective', None)
    settlements = c1_fields['total']['settlements']
    balance = {side: p['win'] + .5 * p['half_win'] - .5 * p['half_loss'] - p['loss']
               for side, p in settlements.items()}
    legacy_direction = engine['total'].get('legacy_net_direction') or max(TOTAL_SIDES, key=balance.get)
    try:
        strict_direction = sharp.score_picks(consensus, line=line, total_objective='strict_full_win')['total']['direction']
    except TypeError:
        strict_direction = c1_fields['total']['direction']
    c1_fields['total'].update(strict_full_win_direction=strict_direction, legacy_net_direction=legacy_direction,
                              quarter_line_asymmetry_flip=strict_direction != legacy_direction)
    if 'selected_direction' in engine['total']:
        c1_fields['total']['selected_direction'] = c1_fields['total']['direction']
    if 'direction_objective' in engine['total']:
        c1_fields['total']['direction_objective'] = getattr(sharp, 'DEFAULT_TOTAL_OBJECTIVE', 'legacy_net_balance')
    return {
        'C1': forecast(c1_fields, engine['consensus_top3'], consensus),
        'C2b': forecast(sharp.score_picks(kernel, line=line), engine['kernel_top3'], kernel),
        'D1': forecast(d1_fields, engine['decoupled_top3'], consensus),
    }


def engine_worker(role, root):
    """Load one repository revision in its own interpreter."""
    sys.path[:0] = [str(root), str(root / 'runtime')]
    import numpy
    import scipy

    markets = json.load(sys.stdin)
    if role == 'B0':
        from research_program import kpi_sharp_replay as b0

        identity = {'version': b0.market_baseline.VERSION, 'method': b0.market_baseline.METHOD,
                    'features': ['per-fixture single-book 1X2 decimal odds', 'Asian total line and both decimal odds'],
                    'trained_artifacts': [], 'calibration': 'per-fixture I-projection; no fitted parameters',
                    'score_support': [51, 51],
                    'wdl_tie_break': 'first of home/draw/away within 1e-12 of max on the normalized 21x21 grid'}
        predictions = [b0_forecast(b0, market) for market in markets]
    else:
        from runtime import sharp_consensus_kernel as sharp

        identity = {'version': sharp.VERSION, 'sharp_book_weights': sharp.SHARP_BOOK_WEIGHTS,
                    'other_book_weight': sharp.OTHER_VERIFIED_BOOK_WEIGHT, 'structural_theta': sharp.STRUCTURAL_THETA,
                    'score_support': sharp.SHAPE}
        predictions = [sharp_forecasts(sharp, market) for market in markets]
    identity.update(numpy=numpy.__version__, scipy=scipy.__version__, python=sys.version.split()[0])
    sys.stdout.buffer.write(json_bytes({'model': identity, 'predictions': predictions}))


def run_engine(role, root, commit, filenames, destination, markets, expected_count):
    try:
        revision = commit_at(root, commit or 'HEAD')
        files = source_files(root, revision, filenames, destination, worktree=commit is None)
    except (OSError, subprocess.CalledProcessError) as error:
        return {'status': 'MODEL_SOURCE_ASSET_UNAVAILABLE', 'requested_ref': commit or 'WORKTREE',
                'detail': error.stderr.decode().strip() if isinstance(error, subprocess.CalledProcessError) else str(error)}
    result = subprocess.run(
        [sys.executable, '-BI', str(Path(__file__).resolve()), '--worker', role, '--source-root', str(destination)],
        input=markets, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False,
    )
    provenance = {'commit': revision, 'source_files': files, 'mode': 'commit' if commit else 'worktree'}
    if result.returncode:
        return dict(provenance, status='MODEL_EXECUTION_FAILED', detail=result.stderr.decode().strip())
    payload = json.loads(result.stdout)
    if len(payload['predictions']) != expected_count:
        return dict(provenance, status='MODEL_EXECUTION_FAILED', detail='prediction count differs from market input count')
    return dict(payload, **provenance, status='AVAILABLE')


def c1_d1_issue(tracks):
    c1, c2b, d1 = (tracks[arm] for arm in ARMS[1:])
    if {key: value for key, value in c1.items() if key != 'top3'} != {
        key: value for key, value in d1.items() if key != 'top3'
    }:
        return 'C1_D1_PREDICTIONS_DIFFER_OUTSIDE_TOP3'
    if c1['status'] != 'AVAILABLE':
        return None
    if c2b['status'] != 'AVAILABLE':
        return 'D1_BACKUPS_WITHOUT_C2B_PREDICTION'
    ordered = [c1['primary'], *[score for score in c2b['top3'] if score != c1['primary']][:2]]
    if len(set(ordered)) != 3 or d1['top3'] != ordered:
        return 'D1_BACKUPS_DIFFER_FROM_C2B_RANKING'
    return None


def score(pick, row, settle):
    if pick['status'] != 'AVAILABLE' or any(issue.startswith('RESULT_') for issue in row['issues']):
        return dict.fromkeys(METRICS), None
    home, away = row['home_goals'], row['away_goals']
    actual = f'{home}-{away}'
    actual_wdl = 'home' if home > away else 'away' if home < away else 'draw'
    total = pick['total']
    if total['line'] != row['market']['line']:
        raise ValueError(f'{row["match_id"]}: predictions must use the archived line')
    settled = settle(home + away, total['line'], total['direction'])
    return dict(zip(METRICS, (actual == pick['primary'], actual in pick['top3'], actual_wdl == pick['wdl'],
                              None if settled == 'push' else settled == 'win'), strict=True)), settled


def paired(before, after):
    common = [(a, b) for a, b in zip(before, after, strict=True) if a is not None and b is not None]
    improved = sum(not a and b for a, b in common)
    worsened = sum(a and not b for a, b in common)
    return {'n': len(common), 'before_hits': sum(a for a, _ in common), 'after_hits': sum(b for _, b in common),
            'improved': improved, 'worsened': worsened, 'net_hits': improved - worsened}


def summarize(rows, expected):
    markets = [row['market'] for row in rows if row['market'] is not None]
    result = {'expected_fixtures': expected, 'loaded_rows': len(rows),
              'valid_market_inputs': len(markets),
              'b0_books': dict(Counter(market['bookmaker'] for market in markets)),
              'actual_lines': dict(Counter(str(market['line']) for market in markets)),
              'missing_input_rows': max(expected - len(rows), 0),
              'input_issue_counts': dict(Counter(issue for row in rows for issue in row['issues'])),
              'by_source': {}, 'comparison': {}}
    for source in ('base', 'current'):
        tracks, vs_b0, invariants = {}, {}, []
        for arm in ARMS:
            arms = [row[source][arm] for row in rows]
            tracks[arm] = {
                'predicted': sum(arm_row['prediction']['status'] == 'AVAILABLE' for arm_row in arms),
                'abstention_reasons': dict(Counter(arm_row['prediction']['reason'] for arm_row in arms
                                                   if arm_row['prediction']['status'] != 'AVAILABLE')),
                'metrics': {metric: {'n': sum(record['hits'][metric] is not None for record in arms),
                                     'hits': sum(record['hits'][metric] is True for record in arms)} for metric in METRICS},
                'total_settlements': {label: sum(record['settlement'] == label for record in arms) for label in SETTLEMENT},
            }
            if arm != 'B0':
                vs_b0[arm] = {metric: paired([row[source]['B0']['hits'][metric] for row in rows],
                                            [record['hits'][metric] for record in arms]) for metric in METRICS}
        for row in rows:
            issue = c1_d1_issue({arm: item['prediction'] for arm, item in row[source].items()})
            if issue:
                invariants.append({'match_id': row['match_id'], 'reason': issue})
        result['by_source'][source] = {'tracks': tracks, 'paired_vs_b0': vs_b0, 'c1_d1_invariant_violations': invariants}
    for arm in ARMS:
        result['comparison'][arm] = {
            'rows_with_different_predictions': sum(row['base'][arm]['prediction'] != row['current'][arm]['prediction']
                                                    for row in rows),
            'paired_current_vs_base': {metric: paired([row['base'][arm]['hits'][metric] for row in rows],
                                                       [row['current'][arm]['hits'][metric] for row in rows])
                                       for metric in METRICS},
        }
    return result


def replay(args):
    sys.dont_write_bytecode = True
    for folder in (ROOT, ROOT / 'runtime'):
        if str(folder) not in sys.path:
            sys.path.insert(0, str(folder))
    from runtime.research.freeze_archive_review import settle_asian_total

    raw_rows, assets = load_splits(args.data_root, args.data_ref)
    occurrences = Counter(row['match_id'] for _, _, _, row in raw_rows
                          if isinstance(row, dict) and isinstance(row.get('match_id'), str))
    rows = [fixture_input(row, season, partition, index, occurrences) for season, partition, index, row in raw_rows]
    market_rows = [row['market'] for row in rows if row['market'] is not None]
    markets = json_bytes(market_rows)
    with TemporaryDirectory(prefix='wcpp-candidate-history-') as folder, ThreadPoolExecutor(max_workers=3) as executor:
        targets = {
            'B0': (args.b0_source_root or args.source_root, B0_COMMIT, B0_FILES, Path(folder) / 'b0'),
            'base': (args.source_root, args.base_ref, SHARP_FILES, Path(folder) / 'base'),
            'current': (args.source_root, args.source_ref, SHARP_FILES, Path(folder) / 'current'),
        }
        futures = {name: executor.submit(run_engine, 'B0' if name == 'B0' else 'sharp', *target, markets, len(market_rows))
                   for name, target in targets.items()}
        engines = {name: job.result() for name, job in futures.items()}
    match_ids = [market['match_id'] for market in market_rows]
    predictions = {name: dict(zip(match_ids, engine.pop('predictions'), strict=True))
                   if engine['status'] == 'AVAILABLE' else {} for name, engine in engines.items()}
    unavailable_fixtures = []
    for row in rows:
        missing_market = 'MARKET_INPUT_UNAVAILABLE' if row['market'] is None else None
        match_id = row['market']['match_id'] if row['market'] is not None else None
        b0 = predictions['B0'].get(match_id) or unavailable(missing_market or engines['B0']['status'])
        failures = {}
        for source in ('base', 'current'):
            sharp = predictions[source].get(match_id) or dict.fromkeys(
                ARMS[1:], unavailable(missing_market or engines[source]['status']))
            row[source] = {}
            for arm, pick in dict(B0=b0, **sharp).items():
                hits, settlement = score(pick, row, settle_asian_total)
                row[source][arm] = {'prediction': pick, 'hits': hits, 'settlement': settlement}
            failures[source] = {arm: item['prediction'] for arm, item in row[source].items()
                                if item['prediction']['status'] != 'AVAILABLE'}
        if row['issues'] or any(failures.values()):
            unavailable_fixtures.append({'match_id': row['match_id'], 'season': row['season'], 'asset_row': row['asset_row'],
                                         'input_issues': row['issues'], 'abstentions': failures})

    splits = {season: summarize([row for row in rows if row['season'] == season], info['expected'])
              for season, info in assets['splits'].items()}
    total = summarize(rows, sum(asset['expected'] for asset in assets['splits'].values()))
    violations = any(source['c1_d1_invariant_violations'] for source in total['by_source'].values())
    model_failure = any(engine['status'] == 'MODEL_EXECUTION_FAILED' for engine in engines.values())
    if violations or model_failure:
        status = 'FAILED'
    elif not rows:
        status = 'UNAVAILABLE'
    elif (any(asset['status'] != 'AVAILABLE' for asset in assets['splits'].values()) or total['input_issue_counts']
          or any(engine['status'] != 'AVAILABLE' for engine in engines.values())):
        status = 'INCOMPLETE'
    else:
        status = 'COMPLETE_WITH_ABSTENTIONS' if unavailable_fixtures else 'COMPLETE'
    asset_metadata = {'kind': 'historical_closing_proxy', 'quote_timing': 'closing category, no bookmaker timestamp',
                      'timestamp_certified': False, 'first_prematch_freeze': False, 'formal_kpi_eligible': False,
                      'fit_or_calibration_on_replay_rows': False, 'prediction_input_sha256': sha256(markets).hexdigest(),
                      'settlement_function_sha256': sha256(getsource(settle_asian_total).encode()).hexdigest()}
    return {'schema': 'WCPP-HISTORICAL-CANDIDATE-REPLAY-1', 'status': status, 'data': dict(assets, **asset_metadata),
            'models': engines, 'splits': splits, 'total': total, 'unavailable_fixtures': unavailable_fixtures}, rows


def main():
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog='For shallow source clones, fetch the base commit and research/phase1-context-kernel-20261130 for B0. '
               'The registered data files are in data/phase1-context-kernel-20261130 in the data repository.',
    )
    parser.add_argument('--source-root', type=Path, default=ROOT, help='repository supplying Sharp source')
    parser.add_argument('--source-ref', help='historical Sharp Git ref to replay as current, default is the working tree')
    parser.add_argument('--base-ref', default=BASE_COMMIT, help='base Sharp Git ref')
    parser.add_argument('--b0-source-root', type=Path, help='repository containing the pinned historical B0 commit')
    parser.add_argument('--data-root', type=Path, help='split directory, data archive directory or data repository')
    parser.add_argument('--data-ref', help=f'data Git ref, e.g. {DATA_COMMIT}')
    parser.add_argument('--out', type=Path, help='report JSON path outside the source and data directories, default stdout')
    parser.add_argument('--rows-out', type=Path, help='optional fixture JSONL path outside the source and data directories')
    parser.add_argument('--worker', choices=('B0', 'sharp'), help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.worker:
        engine_worker(args.worker, args.source_root.resolve())
        return 0
    if args.data_root is None:
        parser.error('--data-root is required')
    protected = {root.resolve() for root in (ROOT, args.source_root, args.b0_source_root, args.data_root) if root}
    outputs = [path.resolve() for path in (args.out, args.rows_out) if path]
    if any(path.is_relative_to(root) for root in protected for path in outputs) or len(set(outputs)) != len(outputs):
        parser.error('report and fixture output paths must be distinct and outside source and data directories')
    report, rows = replay(args)
    rows_bytes = b''.join(json_bytes(row) + b'\n' for row in rows)
    report['fixture_rows_sha256'] = sha256(rows_bytes).hexdigest()
    if args.rows_out:
        args.rows_out.write_bytes(rows_bytes)
    formatted = json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False) + '\n'
    if args.out:
        args.out.write_text(formatted, encoding='utf-8')
    else:
        print(formatted, end='')
    if report['status'] == 'FAILED':
        return 1
    return 2 if report['status'] in ('INCOMPLETE', 'UNAVAILABLE') else 0


if __name__ == '__main__':
    raise SystemExit(main())
