"""Date-isolated team score forecasts for summed and possession-adjusted xG."""

from collections import defaultdict
from copy import deepcopy
from datetime import date
from math import fsum, isfinite
from numbers import Integral, Real

from .score_form import WINDOW, poisson_matrix
from .three_arm_model import score_picks, top_three_scores


SHRINK_VALUES = (3, 6, 12)
RATE_BOUNDS = (.08, 6.)
SHAPE = (31, 31)
SIDES = ('home', 'away')
ARMS = ('sum', 'pos')
FINISHED = {'ft', 'status_full_time', 'finished', 'full_time', 'final', 'completed'}


def _day(value):
    try:
        if isinstance(value, str) and date.fromisoformat(value).isoformat() == value:
            return value
    except ValueError:
        pass
    raise ValueError('game_date must use YYYY-MM-DD')


def _identified(value):
    return isinstance(value, str) and bool(value.strip())


def _regulation(row):
    status = row.get('event_status', row.get('status'))
    return (row.get('score_basis', 'regulation_90') == 'regulation_90'
            and row.get('stage', 'regular') == 'regular'
            and (status is None or isinstance(status, str) and status.strip().casefold() in FINISHED))


def _goals(row):
    values = tuple(row.get(f'{side}_goals') for side in SIDES)
    if any(value is not None and (isinstance(value, bool) or not isinstance(value, Integral) or value < 0)
           for value in values):
        raise ValueError('history goals must be nonnegative regulation integers or missing')
    return tuple(None if value is None else int(value) for value in values)


def _labeled(row):
    home, away = _goals(row)
    if not _regulation(row) or home is None or away is None:
        raise ValueError('complete regulation goals required in the fitting and selection populations')
    return home, away


def fit_means(rows):
    """Fit one home/away goal base per league from the caller's FIT rows only."""
    samples = defaultdict(list)
    seen = set()
    for row in rows:
        match_id, cohort = row.get('match_id'), row.get('cohort')
        if not _identified(match_id) or match_id in seen or not _identified(cohort):
            raise ValueError('distinct fitting match IDs and identified leagues required')
        seen.add(match_id)
        home, away = _labeled(row)
        samples[cohort].append((_day(row.get('game_date')), home, away))
    if not samples:
        raise ValueError('empty fitting population')
    return {
        league: {'home': fsum(x[1] for x in sample) / len(sample), 'away': fsum(x[2] for x in sample) / len(sample),
                 'n': len(sample), 'through': max(x[0] for x in sample)}
        for league, sample in sorted(samples.items())
    }


def _window(rows, team, cohort, season, target_day):
    eligible, seen = [], set()
    for row in rows:
        if (row.get('cohort') != cohort or row.get('season') != season
                or team not in (row.get('home'), row.get('away')) or not _regulation(row)):
            continue
        day = _day(row.get('game_date'))
        if day >= target_day:
            continue
        match_id, home, away = (row.get(key) for key in ('match_id', 'home', 'away'))
        if (not all(_identified(value) for value in (match_id, home, away)) or home == away or match_id in seen):
            raise ValueError('distinct and identified fixtures required in canonical team history')
        seen.add(match_id)
        eligible.append((day, match_id, row))
    return [row for _, _, row in sorted(eligible, key=lambda x: x[:2], reverse=True)[:WINDOW]]


def _nonnegative(value):
    return not isinstance(value, bool) and isinstance(value, Real) and isfinite(value) and value >= 0


def _native_samples(window, goal_only):
    if goal_only:
        return None, None, 'GOAL_ONLY_SELECTION'
    if not window:
        return None, None, 'NO_PRIOR_FIXTURES'
    if len(window) < WINDOW:
        return None, None, 'FEWER_THAN_SIX_PRIOR_FIXTURES'

    records = []
    sources = set()
    for row in window:
        shots = row.get('shots')
        if not isinstance(shots, dict) or not _identified(shots.get('source')):
            return None, None, 'MISSING_NATIVE_SHOT_RECORD'
        if shots.get('estimated') is True or shots.get('native') is False:
            return None, None, 'NON_NATIVE_SHOT_RECORD'
        totals, adjusted, penalties = (
            tuple(shots.get(f'{side}_{field}') for side in SIDES)
            for field in ('sum_npxg', 'pos_npxg', 'penalty_xg')
        )
        if any(value is None for value in (*totals, *adjusted, *penalties)):
            return None, None, 'INCOMPLETE_NATIVE_SHOT_RECORD'
        if (not all(_nonnegative(value) for value in (*totals, *adjusted, *penalties))
                or any(pos > total + 1e-9 for pos, total in zip(adjusted, totals))):
            return None, None, 'INVALID_NATIVE_SHOT_VALUES'
        records.append({arm: tuple(float(xg + penalty) for xg, penalty in zip(values, penalties))
                        for arm, values in zip(ARMS, (totals, adjusted))})
        sources.add(shots['source'].strip().casefold())
    if len(sources) != 1:
        return None, None, 'MIXED_NATIVE_SHOT_SOURCES'
    return records, next(iter(sources)), None


def _by_venue(pair, at_home):
    return pair if at_home else pair[::-1]


def _ratio(observed, expected, prior):
    present = [(actual, base) for actual, base in zip(observed, expected) if actual is not None]
    denominator = prior + fsum(base for _, base in present)
    return (prior + fsum(actual for actual, _ in present)) / denominator if denominator else 1.


def _ratios(observations, exposures, prior):
    return tuple(_ratio((obs[i] for obs in observations), (base[i] for base in exposures), prior)
                 for i in range(2))


def _team(window, team, league_means, prior, goal_only):
    venues = [row['home'] == team for row in window]
    goals = [_by_venue(_goals(row), at_home) for row, at_home in zip(window, venues)]
    exposures = [_by_venue(league_means, at_home) for at_home in venues]
    observations, source, reason = _native_samples(window, goal_only)
    uses_shots = observations is not None
    if uses_shots:
        ratios = {arm: _ratios([_by_venue(value[arm], at_home) for value, at_home in zip(observations, venues)],
                              exposures, prior) for arm in ARMS}
    else:
        source = 'goals' if any(value is not None for pair in goals for value in pair) else 'league_mean'
        ratios = dict.fromkeys(ARMS, _ratios(goals, exposures, prior))
    return {
        'source': source, 'uses_shots': uses_shots, 'fallback_reason': reason,
        'match_ids': [row['match_id'] for row in window], 'window_n': len(window),
        'goal_n': sum(home is not None and away is not None for home, away in goals),
        'goals_for_n': sum(pair[0] is not None for pair in goals),
        'goals_against_n': sum(pair[1] is not None for pair in goals),
        'ratios': {arm: {'attack': attack, 'defence': defence} for arm, (attack, defence) in ratios.items()},
    }


def _poisson_forecast(home, away, line):
    matrix = poisson_matrix((home, away), SHAPE)
    scores = score_picks(matrix, line=line)
    return dict(scores, top3=top_three_scores(matrix), mu_home=home, mu_away=away, line=line,
                total_direction=None if scores['total'] is None else scores['total']['direction'])


def team_forecast(means, K, home_history, away_history, *, cohort, game_date, season, home, away, line,
                  goal_only=False):
    """Use the newest six eligible canonical fixtures before checking shot coverage.

    Histories are independent inputs for each team. The caller supplies the
    canonical finished fixtures, including rows without shot evidence. The
    optional status, score_basis and stage fields may exclude records outside
    the domestic regulation scope. Missing past goals contribute no exposure
    for the affected tally. The caller authenticates any supplied target line.
    """
    if isinstance(K, bool) or not isinstance(K, Integral) or K not in SHRINK_VALUES:
        raise ValueError('shrink K must be one of 3, 6, 12')
    if (not all(_identified(value) for value in (cohort, home, away)) or home == away
            or season is None or season == ''):
        raise ValueError('identified league, season and distinct teams required')
    day = _day(game_date)
    if cohort not in means or _day(means[cohort].get('through')) >= day:
        raise ValueError('a fitted league mean strictly before the target date is required')
    league_means = tuple(means[cohort].get(side) for side in SIDES)
    if not all(_nonnegative(value) for value in league_means):
        raise ValueError('two finite nonnegative fitted league means required')
    if line is not None:
        if not _nonnegative(line) or not (4 * float(line)).is_integer():
            raise ValueError('actual total line must be a finite nonnegative quarter-goal line')
        line = float(line)

    prior = K * fsum(league_means) / 2
    sides = {side: _team(_window(history, team, cohort, season, day), team, league_means, prior, goal_only)
             for side, team, history in zip(SIDES, (home, away), (home_history, away_history))}
    active = sum(side['uses_shots'] for side in sides.values())
    picks = {}
    for arm in ARMS:
        own, opp = (sides[side]['ratios'][arm] for side in SIDES)
        rates = (league_means[0] * own['attack'] * opp['defence'],
                 league_means[1] * opp['attack'] * own['defence'])
        rates = tuple(float(min(RATE_BOUNDS[1], max(RATE_BOUNDS[0], rate))) for rate in rates)
        if arm == 'pos' and rates == (picks['sum']['mu_home'], picks['sum']['mu_away']):
            picks[arm] = deepcopy(picks['sum'])
        else:
            picks[arm] = _poisson_forecast(*rates, line)
    return {**picks, 'active_sides': active, 'history': sides}


def select_k(means, rows):
    """Choose the single shared shrink from the full goal-only SELECT population."""
    scores = {K: {'top1_hits': 0, 'top3_hits': 0} for K in SHRINK_VALUES}
    seen = set()
    for row in rows:
        match_id = row.get('match_id')
        if not _identified(match_id) or match_id in seen:
            raise ValueError('distinct selection match IDs required')
        seen.add(match_id)
        fixture = {key: row[key] for key in ('cohort', 'game_date', 'season', 'home', 'away')}
        home, away = _labeled(row)
        actual = f'{home}-{away}'
        for K, counts in scores.items():
            prediction = team_forecast(means, K, row['home_history'], row['away_history'], **fixture,
                                       line=None, goal_only=True)['sum']
            counts['top1_hits'] += prediction['primary'] == actual
            counts['top3_hits'] += actual in prediction['top3']
    if not seen:
        raise ValueError('empty selection population')
    chosen = max(SHRINK_VALUES, key=lambda K: (scores[K]['top1_hits'], scores[K]['top3_hits'], -K))
    return {'selected_k': chosen, 'n': len(seen), 'scores': scores}
