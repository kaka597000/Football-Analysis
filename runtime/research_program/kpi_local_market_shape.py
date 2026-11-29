"""Date-isolated local score calibration for the five-league research track."""

from collections import Counter
from datetime import date
from functools import lru_cache
import math

import numpy as np
from scipy.optimize import brentq
from scipy.special import pdtr, pdtrc

from .sharp_consensus_kernel import SHAPE
from .three_arm_model import SIDES, _quote_values, score_picks


VERSION = 'WCPP-LOCAL-MARKET-SHAPE-1'
LEAGUES = ('eng.1', 'esp.1', 'ger.1', 'ita.1', 'fra.1')
SCALES = np.array([.25, .06, .5])
NEIGHBOURS = 384
SCORE_WEIGHTS = (0., .2, .4, .6)
DIRECTION_WEIGHTS = (0., .25, .5)
PUBLIC_FIELDS = ('match_id', 'cohort', 'game_date', 'line', 'bookmaker',
                 'wdl_prices', 'total_prices', 'books_wdl', 'books_total')


def pregame(row):
    """Allow-list the forecast inputs before any matrix or neighbour calculation."""
    return {key: row.get(key) for key in PUBLIC_FIELDS}


@lru_cache(maxsize=16384)
def implied_total(line, over_share):
    """Invert the bookmaker's fair share of winning stakes, including split lines."""
    legs = (line,) if (line * 2).is_integer() else (line - .25, line + .25)

    def residual(mean):
        over = sum(pdtrc(math.floor(leg), mean) for leg in legs)
        under = sum(pdtr(math.ceil(leg) - 1, mean) for leg in legs if leg > 0)
        return over - over_share * (over + under)

    return brentq(residual, .001, 25.)


def coordinates(row):
    wdl, line, over = _quote_values(
        {'h2h': row['wdl_prices'], 'total': dict(row['total_prices'], line=row['line'])},
        cutoff=None, proxy=True)
    return np.array([wdl[0] - wdl[2], wdl[1], implied_total(line, over)]) / SCALES


def match_day(row):
    return date.fromisoformat(row['game_date'])


def check_block(rows, spec, *, known_ids=(), league_scope=None):
    """Reject partial, duplicate, overlapping or wrong-date experiment partitions."""
    if not rows or len(rows) != spec['n']:
        raise ValueError('incomplete registered block')
    ids = {r['match_id'] for r in rows}
    if len(ids) != len(rows) or ids.intersection(known_ids):
        raise ValueError('duplicate match in registered blocks')
    days = [match_day(r) for r in rows]
    if min(days).isoformat() != spec['from'] or max(days).isoformat() != spec['through']:
        raise ValueError('registered date boundaries differ')
    if league_scope is not None and any(r['cohort'] not in league_scope for r in rows):
        raise ValueError('unregistered league')
    return ids


def fit_memory(rows):
    records = []
    for r in sorted(rows, key=lambda r: (r['game_date'], r['match_id'])):
        goals = (r['home_goals'], r['away_goals'])
        if (r['cohort'] not in LEAGUES or any(type(g) is not int or not 0 <= g < SHAPE[0] for g in goals)
                or r.get('score_basis', 'regulation_90') != 'regulation_90'):
            raise ValueError('ineligible league or training score outside regulation matrix')
        cell = int(np.ravel_multi_index(goals, SHAPE))
        records.append([*coordinates(pregame(r)).tolist(), cell])
    if not records:
        raise ValueError('empty training block')
    return {'through': max(match_day(r) for r in rows).isoformat(), 'records': records}


class LocalScores:
    def __init__(self, memory):
        records = np.asarray(memory['records'], dtype=float)
        if (records.ndim != 2 or records.shape[1] != 4 or not len(records)
                or not np.isfinite(records).all()):
            raise ValueError('invalid training memory')
        self.features = records[:, :3].copy()
        self.cells = records[:, 3].astype(int)
        if (not np.array_equal(self.cells, records[:, 3]) or (self.cells < 0).any()
                or (self.cells >= np.prod(SHAPE)).any()):
            raise ValueError('invalid score-cell index')
        self.through = date.fromisoformat(memory['through'])

    def distribution(self, row):
        if match_day(row) <= self.through:
            raise ValueError('forecast date must be strictly after fitted dates')
        if row['cohort'] not in LEAGUES:
            return None
        try:
            point = coordinates(row)
        except (KeyError, TypeError, ValueError, ZeroDivisionError):
            return None
        d2 = np.square(self.features - point).sum(axis=1)
        indices = np.argsort(d2, kind='stable')[:NEIGHBOURS]
        radius2 = d2[indices[-1]]
        weights = np.exp(-.5 * d2[indices] / radius2) if radius2 else np.ones(len(indices))
        mass = np.bincount(self.cells[indices], weights, minlength=math.prod(SHAPE))
        return (mass / mass.sum()).reshape(SHAPE)


def _score(cell):
    return '%d-%d' % divmod(int(cell), SHAPE[1])


def _ranked(matrix):
    return [_score(i) for i in np.argsort(-matrix.ravel(), kind='stable')[:3]]


def options(row, local, consensus, kernel, sharp):
    """Enumerate the pre-registered heads from unlabelled inputs and fixed matrices."""
    if local is None:
        return None
    primary, backups, wdl, total = {}, {}, {}, {}
    for w in SCORE_WEIGHTS:
        primary[w] = _score(np.argmax((1 - w) * consensus + w * local)) if w else sharp['primary']
        backups[w] = _ranked((1 - w) * kernel + w * local)
    for w in DIRECTION_WEIGHTS:
        if w:
            pick = score_picks((1 - w) * consensus + w * local, line=row['line'])
            wdl[w], total[w] = pick['wdl'], pick['total']['direction']
        else:
            wdl[w], total[w] = sharp['wdl'], sharp['total_direction']
    return primary, backups, wdl, total


def displayed(primary, ranked):
    return [primary, *[score for score in ranked if score != primary][:2]]


def pick(row, heads, weights, sharp):
    if heads is None:
        return dict(sharp, fallback='sharp')
    firsts, backups, wdl, totals = heads
    first = firsts[weights['primary']]
    return {'primary': first, 'top3': displayed(first, backups[weights['backups']]),
            'wdl': wdl[weights['wdl']], 'total_direction': totals[weights['total']],
            'line': row['line'], 'fallback': None}


def choose(pairs):
    """Score precomputed options only against selection labels; never read a holdout."""
    from .kpi_validation import settle_ou

    primary_hits, top3_hits, direction_hits, total_hits = Counter(), Counter(), Counter(), Counter()
    for row, heads in pairs:
        if heads is None:
            raise ValueError('selection rows require five-league training features')
        h, a = row['home_goals'], row['away_goals']
        score = f'{h}-{a}'
        side = SIDES[0] if h > a else SIDES[2] if h < a else SIDES[1]
        firsts, backups, wdl, totals = heads
        for p, first in firsts.items():
            primary_hits[p] += first == score
            for b, backup in backups.items():
                top3_hits[p, b] += score in displayed(first, backup)
        for w in DIRECTION_WEIGHTS:
            direction_hits[w] += wdl[w] == side
            total_hits[w] += settle_ou(h + a, row['line'], totals[w]) == 'FULL_WIN'
    if not primary_hits:
        raise ValueError('empty selection block')
    p, b = max(top3_hits, key=lambda k: (primary_hits[k[0]], top3_hits[k], -k[0], -k[1]))
    weights = {'primary': p, 'backups': b,
               'wdl': max(direction_hits, key=lambda w: (direction_hits[w], -w)),
               'total': max(total_hits, key=lambda w: (total_hits[w], -w))}
    audit = {'top1': dict(primary_hits), 'top3': {f'{p}/{b}': n for (p,b),n in top3_hits.items()},
             'wdl': dict(direction_hits), 'total_full_win': dict(total_hits)}
    return weights, audit
