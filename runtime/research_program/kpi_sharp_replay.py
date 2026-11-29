"""Replay the locked B0 and Sharp formulas on normalized, result-free quotes.

The input adapter must already bind prices to the fixture, regulation period
and, for every total quote, the actual line. Closing archives provide date
proxies here. Verified historical captures require an upstream timing audit.
Like Sharp's native capture selector, the primary book supplies both markets
and additional books qualify independently for each complete market.
"""

from concurrent.futures import ProcessPoolExecutor
import json
from pathlib import Path
from tempfile import NamedTemporaryFile

import numpy as np

from v2_test.data_contract import digest
from . import market_baseline, sharp_consensus_kernel as sharp
from .three_arm_model import SIDES, probabilities, score_picks, top_three_scores


CACHE_VERSION = 'WCPP-KPI-BASELINES-1'
TOTAL_SIDES = ('over', 'under')
_ARRAY_FIELDS = ('match_ids', 'lines', 'consensus_matrix', 'kernel_matrix',
                 'wdl_probabilities', 'over_share')


def _book_market(raw, primary, prices, sides):
    expected = set(sides)
    books = {}
    conflicts = set()
    for name, quote in raw.items():
        book = sharp._book(name)
        if book and sharp._valid_prices(quote, expected):
            if book in books and books[book] != quote:
                conflicts.add(book)
            books[book] = quote
    if primary in conflicts or books.get(primary, prices) != prices:
        raise ValueError('primary book prices conflict with the market pool')
    for book in conflicts:
        del books[book]
    books[primary] = prices
    return books


def _market_input(row):
    primary = sharp._book(row['bookmaker'])
    line = float(row['line'])
    wdl, total = row['wdl_prices'], row['total_prices']
    if (not primary or not sharp._valid_prices(wdl, set(SIDES))
            or not sharp._valid_prices(total, set(TOTAL_SIDES))):
        raise ValueError('a named primary book and both complete price sets are required')
    if not np.isfinite(line) or line < 0 or not (4 * line).is_integer():
        raise ValueError('valid Asian total quarter line required')
    return {
        'match_id': row['match_id'], 'line': line, 'bookmaker': primary,
        'wdl_prices': wdl, 'total_prices': total,
        'books_wdl': _book_market(row.get('books_wdl', {}), primary, wdl, SIDES),
        'books_total': _book_market(row.get('books_total', {}), primary, total, TOTAL_SIDES),
    }


def _abstain(line, error):
    return {'primary': None, 'top3': None, 'wdl': None, 'total_direction': None, 'line': line,
            'status': 'ABSTAIN', 'reason': 'MARKET_CONSTRAINTS_UNREPRESENTABLE',
            'constraint_error': str(error)}


def _historical_wdl(matrix):
    # train_kpi_candidate.score_arrays chose the first side within 1e-12 of the maximum.
    support = matrix[:sharp.SHAPE[0], :sharp.SHAPE[1]]
    wdl = probabilities(support / support.sum())
    return SIDES[(wdl >= wdl.max() - 1e-12).argmax()]


def _replay(market):
    line = market['line']
    forecasts = {}
    matrices = dict.fromkeys(('B0', 'consensus_matrix', 'kernel_matrix', 'wdl_probabilities', 'over_share'))
    try:
        _, b0_matrix = market_baseline.quote_only_matrices(
            market['wdl_prices'], dict(market['total_prices'], line=line))
    except (ValueError, RuntimeError) as error:
        forecasts['B0'] = _abstain(line, error)
    else:
        b0 = score_picks(b0_matrix, line=line)
        forecasts['B0'] = {'primary': b0['primary'], 'top3': top_three_scores(b0_matrix),
                           'wdl': _historical_wdl(b0_matrix),
                           'issued_wdl': market_baseline._opinions(market['wdl_prices']),
                           'total_direction': b0['total']['direction'], 'line': line}
        matrices['B0'] = b0_matrix

    try:
        consensus = sharp.sharp_consensus_matrices(market['books_wdl'], market['books_total'], line)
    except (ValueError, RuntimeError) as error:
        forecasts['sharp'] = _abstain(line, error)
    else:
        forecasts['sharp'] = {
            'primary': consensus['primary'], 'top3': consensus['decoupled_top3'], 'wdl': consensus['wdl'],
            'total_direction': consensus['total']['strict_full_win_direction'], 'line': line,
            'legacy_total_direction': consensus['total']['legacy_net_direction'],
        }
        over_share, _ = sharp.pool_book_probabilities(market['books_total'], TOTAL_SIDES)
        matrices.update(consensus_matrix=consensus['consensus_matrix'], kernel_matrix=consensus['kernel_matrix'],
                        wdl_probabilities=np.array([consensus['wdl_probabilities'][side] for side in SIDES]),
                        over_share=float(over_share))
    return forecasts, matrices


def baseline_forecasts(row):
    """Return B0 and Sharp's D1 picks, using the native strict total direction.

    B0's wdl is the historical matrix ranking. issued_wdl replicates the
    published B0 direction, which requires a unique lowest 1X2 price.
    """
    forecasts, _ = _replay(_market_input(row))
    return forecasts


def baseline_matrices(row):
    """Return the 51×51 B0 and 21×21 C1/C2b matrices, WDL and fair over share.

    The matrix entries and probabilities are None for an abstaining track.
    """
    _, matrices = _replay(_market_input(row))
    return matrices


def _prepare_record(market):
    forecasts, matrices = _replay(market)
    del matrices['B0']
    return forecasts, matrices


def _prepare_into(prepared, results):
    for i, (forecasts, matrices) in enumerate(results):
        prepared['forecasts'].append(forecasts)
        for field, value in matrices.items():
            prepared[field][i] = np.nan if value is None else value


def _prepared(markets):
    return {
        'input_sha256': digest(markets),
        'match_ids': np.array([m['match_id'] for m in markets], dtype=str),
        'lines': np.array([m['line'] for m in markets], dtype=float),
    }


def prepare_baselines(rows, *, workers=1):
    """Prepare predictions and compact Sharp arrays in row order, with NaN on abstention."""
    markets = [_market_input(row) for row in rows]
    n = len(markets)
    prepared = dict(_prepared(markets), forecasts=[],
                    consensus_matrix=np.empty((n, *sharp.SHAPE)),
                    kernel_matrix=np.empty((n, *sharp.SHAPE)),
                    wdl_probabilities=np.empty((n, len(SIDES))), over_share=np.empty(n))
    if workers == 1:
        _prepare_into(prepared, map(_prepare_record, markets))
    else:
        with ProcessPoolExecutor(max_workers=workers) as pool:
            _prepare_into(prepared, pool.map(_prepare_record, markets, chunksize=32))
    return prepared


def save_prepared_baselines(path, prepared):
    """Write an atomic NumPy archive with plain arrays and Unicode pick records."""
    path = Path(path)
    arrays = {field: prepared[field] for field in _ARRAY_FIELDS}
    temp_path = None
    try:
        with NamedTemporaryFile(dir=path.parent, suffix='.npz', delete=False) as temp:
            temp_path = Path(temp.name)
            np.savez_compressed(temp, **arrays, cache_version=CACHE_VERSION,
                                b0_version=market_baseline.VERSION, sharp_version=sharp.VERSION,
                                input_sha256=prepared['input_sha256'],
                                forecasts_json=np.array([json.dumps(f, separators=(',', ':'))
                                                         for f in prepared['forecasts']], dtype=str))
        temp_path.replace(path)
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


def load_prepared_baselines(path, rows):
    """Reuse cached arrays only when the locked versions and ordered quotes match."""
    expected = _prepared([_market_input(row) for row in rows])
    with np.load(path, allow_pickle=False) as cache:
        for field, value in (('cache_version', CACHE_VERSION), ('b0_version', market_baseline.VERSION),
                             ('sharp_version', sharp.VERSION), ('input_sha256', expected['input_sha256'])):
            if cache[field].item() != value:
                raise ValueError(f'baseline cache has different {field}')
        prepared = {field: cache[field] for field in _ARRAY_FIELDS}
        prepared['forecasts'] = [json.loads(item) for item in cache['forecasts_json']]
    n = len(expected['lines'])
    if (not np.array_equal(prepared['match_ids'], expected['match_ids'])
            or not np.array_equal(prepared['lines'], expected['lines'])
            or prepared['consensus_matrix'].shape != (n, *sharp.SHAPE)
            or prepared['kernel_matrix'].shape != (n, *sharp.SHAPE)
            or prepared['wdl_probabilities'].shape != (n, len(SIDES))
            or prepared['over_share'].shape != (n,) or len(prepared['forecasts']) != n):
        raise ValueError('baseline cache arrays disagree with the ordered quotes')
    return dict(prepared, input_sha256=expected['input_sha256'])
