"""Fit an exact-score confidence ranker and lock selective coverage on separate dates.

Contexts define the full registered match population. Forecasts and labels may
be parallel sequences or mappings keyed by match_id. Matches with absent
mapping entries stay in the population. Labels are separate regulation-90 scorelines.

For AS_OF ranking, each context supplies kickoff_at and a batch_cutoff_at shared
by its whole UTC+8 match day. The context's available_at attests to the latest
availability of any feature or forecast used, including quote capture times.
Additional supplied source timestamps are checked individually. The upstream
registration and source audit establish the completeness of those attestations.
Historical archives without those clocks must declare HISTORICAL_DATE_PROXY.
Their game_date is a date bucket proxy when the actual kickoff is unavailable.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from numbers import Integral, Real
import re

import numpy as np
from scipy.optimize import minimize
from scipy.special import expit

from v2_test.data_contract import aware, digest


VERSION = 'WCPP-KPI-SELECTIVE-RANKER-1'
AS_OF = 'AS_OF'
HISTORICAL_DATE_PROXY = 'HISTORICAL_DATE_PROXY'
MATCH_TZ = timezone(timedelta(hours=8))
SHAPE = (21, 21)
PERCENTAGES = (50, 30, 20)
FEATURES = ('matrix_entropy', 'primary_mass', 'top3_mass', 'books_disagreement',
            'market_agreement', 'team_stability')
L2 = .10
STANDARDIZED_CLIP = 8.
_LABEL_FIELDS = {'home_goals', 'away_goals', 'actual', 'result', 'actual_score', 'score_top1_hit',
                 'actual_home_goals', 'actual_away_goals', 'label'}
_CLOCK_FIELDS = ('available_at', 'quote_available_at', 'quoted_at', 'quote_at', 'query_time',
                 'captured_at', 'source_available_at', 'market_available_at',
                 'feature_available_at', 'features_available_at',
                 'forecast_available_at', 'forecast_cutoff_at', 'cutoff_at',
                 'generated_at', 'published_at', 'issued_at', 'recorded_at', 'first_known_at')
_SCORE = re.compile(r'(0|[1-9][0-9]*)-(0|[1-9][0-9]*)')


@dataclass(frozen=True)
class _Match:
    match_id: str
    day: str
    cohort: str
    clock_mode: str
    cutoff: datetime | None
    primary: tuple | None
    features: tuple | None
    reason: str | None


def _score(value):
    if isinstance(value, str):
        match = _SCORE.fullmatch(value)
        if match:
            return tuple(map(int, match.groups()))
    elif (isinstance(value, (tuple, list)) and len(value) == 2
          and all(isinstance(goal, Integral) and not isinstance(goal, bool) and goal >= 0
                  for goal in value)):
        return tuple(map(int, value))
    raise ValueError('a nonnegative integer exact scoreline is required')


def _actual(label, match_id):
    if label is None:
        return None
    if isinstance(label, Mapping):
        if label.get('match_id', match_id) != match_id:
            raise ValueError('label match_id does not match context')
        if label.get('score_basis', 'regulation_90') != 'regulation_90':
            raise ValueError('only regulation-90 labels may fit the ranker')
        if label.get('event_status', 'FT') != 'FT':
            return None
        goals = (label.get('home_goals'), label.get('away_goals'))
        if goals == (None, None):
            return None
        return _score(goals)
    return _score(label)


def _aligned(values, identifiers, role):
    if isinstance(values, Mapping):
        if set(values).difference(identifiers):
            raise ValueError(f'{role} contains an unregistered match_id')
        return [values.get(match_id) for match_id in identifiers]
    values = list(values)
    if len(values) != len(identifiers):
        raise ValueError(f'{role} and contexts must have the same number of rows')
    return values


def _day(context, kickoff):
    value = context.get('game_date')
    if value is None and kickoff is not None:
        return kickoff.astimezone(MATCH_TZ).date().isoformat()
    if not isinstance(value, str) or date.fromisoformat(value).isoformat() != value:
        raise ValueError('game_date must be an ISO date in the UTC+8 match-day bucket')
    if kickoff is not None and value != kickoff.astimezone(MATCH_TZ).date().isoformat():
        raise ValueError('game_date differs from kickoff in UTC+8')
    return value


def _clock(context, forecast, eligible):
    mode = context.get('clock_mode', AS_OF)
    if forecast.get('clock_mode', mode) != mode:
        raise ValueError('forecast clock mode does not match registered clock mode')
    kickoff = aware(context['kickoff_at']) if context.get('kickoff_at') is not None else None
    day = _day(context, kickoff)
    if forecast.get('kickoff_at') is not None and aware(forecast['kickoff_at']) != kickoff:
        raise ValueError('forecast kickoff does not match registered kickoff')
    sources = (context, forecast)
    times = [value for source in sources for key in _CLOCK_FIELDS
             if (value := source.get(key)) is not None]
    cutoffs = [source['batch_cutoff_at'] for source in sources if source.get('batch_cutoff_at') is not None]
    if mode == HISTORICAL_DATE_PROXY:
        if times or cutoffs:
            raise ValueError('timestamped inputs require an AS_OF batch')
        return day, mode, None
    if mode != AS_OF or kickoff is None or context.get('batch_cutoff_at') is None:
        raise ValueError('AS_OF contexts require kickoff_at and a registered batch_cutoff_at')
    cutoff = aware(context['batch_cutoff_at'])
    if cutoff >= kickoff or any(aware(value) != cutoff for value in cutoffs):
        raise ValueError('one shared batch cutoff must precede every kickoff')
    if eligible and context.get('available_at') is None:
        raise ValueError('AS_OF forecast requires the latest input availability timestamp')
    if any(aware(value) > cutoff for value in times):
        raise ValueError('forecast or source became available after the shared batch cutoff')
    return day, mode, cutoff


def _features(forecast, context):
    if not forecast or str(forecast.get('status', '')).startswith('ABSTAIN'):
        return None, None, 'NO_FORECAST'
    if forecast.get('primary') is None:
        return None, None, 'NO_PRIMARY'
    primary = _score(forecast['primary'])
    values = forecast.get('score_matrix', forecast.get('matrix'))
    if values is None:
        return primary, None, 'NO_SCORE_MATRIX'
    matrix = np.asarray(values, dtype=float)
    if matrix.shape != SHAPE or not np.isfinite(matrix).all() or (matrix < 0).any():
        raise ValueError('a nonnegative finite 21 by 21 score matrix is required')
    mass = float(matrix.sum())
    if abs(mass - 1.) > 1e-6:
        raise ValueError('score matrix must be normalized')
    matrix = matrix / mass
    positive = matrix[matrix > 0]
    entropy = float(-np.dot(positive, np.log(positive)) / np.log(matrix.size))
    top3 = forecast.get('top3')
    displayed = [primary] if top3 is None else [_score(score) for score in top3]
    if top3 is not None and (len(displayed) != 3 or len(set(displayed)) != 3 or displayed[0] != primary):
        raise ValueError('displayed Top3 must contain three distinct scores with Primary first')
    if any(max(score) >= SHAPE[0] for score in displayed):
        raise ValueError('displayed score lies outside the matrix')
    top3_mass = float(sum(matrix[score] for score in displayed)) if top3 is not None else None
    features = [entropy, float(matrix[primary]), top3_mass]
    for name in FEATURES[3:]:
        value = context.get(name)
        if value is not None:
            if (isinstance(value, bool) or not isinstance(value, Real) or not np.isfinite(value)
                    or value < 0 or (name != 'books_disagreement' and value > 1)):
                raise ValueError(f'invalid pregame feature {name}')
            value = float(value)
        features.append(value)
    return primary, tuple(features), None


def _matches(forecasts, contexts):
    contexts_by_id = {}
    entries = contexts.items() if isinstance(contexts, Mapping) else ((None, row) for row in contexts)
    for key, context in entries:
        if (not isinstance(context, Mapping) or _LABEL_FIELDS.intersection(context)
                or context.get('score_basis', 'regulation_90') != 'regulation_90'):
            raise ValueError('an unlabeled context is required for every registered match')
        match_id = context.get('match_id', key)
        cohort = context.get('cohort')
        if (not isinstance(match_id, str) or not match_id.strip() or match_id != match_id.strip()
                or (key is not None and key != match_id) or match_id in contexts_by_id):
            raise ValueError('invalid, mismatched or duplicate context match_id')
        if not isinstance(cohort, str) or not cohort.strip():
            raise ValueError('context cohort is required')
        contexts_by_id[match_id] = context

    matches, schedule = [], {}
    for match_id, forecast in zip(contexts_by_id, _aligned(forecasts, contexts_by_id, 'forecasts')):
        context = contexts_by_id[match_id]
        if forecast is None:
            forecast = {}
        if (not isinstance(forecast, Mapping) or forecast.get('match_id', match_id) != match_id
                or _LABEL_FIELDS.intersection(forecast)
                or forecast.get('score_basis', 'regulation_90') != 'regulation_90'):
            raise ValueError('an unlabeled forecast with matching match_id is required')
        primary, features, reason = _features(forecast, context)
        day, mode, cutoff = _clock(context, forecast, features is not None)
        if schedule.setdefault(day, (mode, cutoff)) != (mode, cutoff):
            raise ValueError('all matches on a UTC+8 match day require a common batch cutoff and clock mode')
        matches.append(_Match(match_id, day, context['cohort'], mode, cutoff, primary, features, reason))
    return matches


def _artifact_sha256(artifact):
    return digest({key: value for key, value in artifact.items() if key != 'artifact_sha256'})


def _standardized(values, medians, means, scales, active):
    filled = np.where(np.isnan(values), medians, values)
    # Constant and entirely missing fit features stay inactive even if later observed.
    return np.clip((filled - means) / scales, -STANDARDIZED_CLIP, STANDARDIZED_CLIP) * active


def _counts(matches):
    return {'population_n': len(matches), 'eligible_n': sum(match.features is not None for match in matches),
            'from': min(match.day for match in matches), 'through': max(match.day for match in matches),
            'clock_modes': sorted({match.clock_mode for match in matches})}


def fit_ranker(forecasts, contexts, labels):
    """Fit one fixed L2 logistic model to displayed Primary exact hits on fit rows."""
    matches = _matches(forecasts, contexts)
    labeled = [(match, _actual(label, match.match_id)) for match, label in
               zip(matches, _aligned(labels, [match.match_id for match in matches], 'labels'))]
    usable = sorted(((match, outcome) for match, outcome in labeled
                     if match.features is not None and outcome is not None), key=lambda row: row[0].match_id)
    if not usable:
        raise ValueError('at least one eligible, labeled fit match is required')
    values = np.array([match.features for match, _ in usable], dtype=float)
    y = np.array([match.primary == outcome for match, outcome in usable], dtype=float)
    coverage = np.isfinite(values)
    medians = np.array([np.median(column[valid]) if valid.any() else 0.
                        for column, valid in zip(values.T, coverage.T)])
    filled = np.where(coverage, values, medians)
    means, deviations = filled.mean(axis=0), filled.std(axis=0)
    active = deviations > 1e-10
    scales = np.where(active, deviations, 1.)
    x = _standardized(values, medians, means, scales, active)
    n = len(y)

    def objective(parameters):
        intercept, coefficients = parameters[0], parameters[1:]
        logit = intercept + x @ coefficients
        residual = expit(logit) - y
        # A symmetric intercept prior makes all-hit and zero-hit fit blocks finite.
        prior = np.logaddexp(0., intercept) + np.logaddexp(0., -intercept)
        loss = (np.sum(np.logaddexp(0., logit) - y * logit) + prior) / (n + 2)
        loss += .5 * L2 * np.dot(coefficients, coefficients)
        gradient = np.r_[(residual.sum() + 2. * expit(intercept) - 1.) / (n + 2),
                         x.T @ residual / (n + 2) + L2 * coefficients]
        return loss, gradient

    result = minimize(objective, np.zeros(len(FEATURES) + 1), jac=True, method='L-BFGS-B',
                      options={'gtol': 1e-9, 'ftol': 1e-12})
    if not result.success or not np.isfinite(result.x).all():
        raise ValueError(f'predictability fit failed: {result.message}')
    artifact = {
        'version': VERSION, 'feature_names': list(FEATURES), 'l2': L2,
        'objective': 'regulation_90_exact_primary_hit',
        'fit': {**_counts(matches), 'labeled_eligible_n': n, 'primary_hits': int(y.sum()),
                'cohorts': sorted({match.cohort for match, _ in usable}),
                'match_ids': sorted(match.match_id for match in matches),
                'feature_available_n': dict(zip(FEATURES, coverage.sum(axis=0).tolist()))},
        'model': {'medians': medians.tolist(), 'means': means.tolist(), 'scales': scales.tolist(),
                  'active': active.tolist(), 'intercept': float(result.x[0]),
                  'coefficients': result.x[1:].tolist(), 'standardized_clip': STANDARDIZED_CLIP},
        'batch_rule': {'timezone': 'UTC+08:00', 'size': 3, 'tie_break': 'match_id_ascending',
                       'require_common_cutoff_before_all_kickoffs': True},
    }
    return dict(artifact, artifact_sha256=_artifact_sha256(artifact))


class PredictabilityScorer:
    """Score already issued Primary recommendations using the serialized fit."""

    def __init__(self, artifact):
        if (artifact.get('version') != VERSION or artifact.get('feature_names') != list(FEATURES)
                or _artifact_sha256(artifact) != artifact.get('artifact_sha256')):
            raise ValueError('invalid predictability ranker artifact')
        self.artifact = artifact
        model = artifact['model']
        self.medians, self.means, self.scales, self.active, self.coefficients = (
            np.asarray(model[key], dtype=float) for key in ('medians', 'means', 'scales', 'active', 'coefficients'))
        self.intercept = model['intercept']

    def _scores(self, matches):
        scores = dict.fromkeys(match.match_id for match in matches)
        eligible = [match for match in matches if match.features is not None]
        if eligible:
            values = np.array([match.features for match in eligible], dtype=float)
            x = _standardized(values, self.medians, self.means, self.scales, self.active)
            # Sum each row independently so the score and any equality tie are
            # stable when that row is scored alone or in a differently sized batch.
            scores.update(zip((match.match_id for match in eligible),
                              expit(self.intercept + (x * self.coefficients).sum(axis=1)).tolist()))
        return scores

    def confidence_scores(self, forecasts, contexts):
        return self._scores(_matches(forecasts, contexts))


def confidence_scores(artifact, forecasts, contexts):
    """Return match_id -> fitted confidence, with None for an unrankable forecast."""
    return PredictabilityScorer(artifact).confidence_scores(forecasts, contexts)


def _rank(scores):
    return sorted((match_id for match_id, score in scores.items() if score is not None),
                  key=lambda match_id: (-scores[match_id], match_id))


def lock_tiers(artifact, select_forecasts, select_contexts, select_labels=None):
    """Lock the coverage boundaries from disjoint later select scores and IDs.

    Optional select labels produce exact-hit counts for audit. The thresholds,
    ranking direction and daily selection rule use forecast information alone.
    """
    scorer = PredictabilityScorer(artifact)
    if 'tiers' in artifact:
        raise ValueError('predictability tiers are already locked')
    matches = _matches(select_forecasts, select_contexts)
    if not matches or min(match.day for match in matches) <= artifact['fit']['through']:
        raise ValueError('select dates must be strictly after all fit dates')
    if set(artifact['fit']['match_ids']).intersection(match.match_id for match in matches):
        raise ValueError('fit and select must use disjoint match IDs')
    scores = scorer._scores(matches)
    ordered = _rank(scores)
    if not ordered:
        raise ValueError('select must have at least one rankable forecast')
    tiers = {**_counts(matches), 'select_through': max(match.day for match in matches),
             'direction': 'higher_is_more_predictable',
             'inclusion': 'score_above_threshold_or_equal_with_match_id_at_or_below_boundary',
             'reference': 'eligible_select_forecasts_ceiling_of_coverage_fraction',
             'select_confidence_sha256': digest(scores), 'thresholds': {}}
    for percent in PERCENTAGES:
        count = (len(ordered) * percent + 99) // 100
        boundary = ordered[count - 1]
        tiers['thresholds'][f'top_{percent}'] = {'score': scores[boundary], 'match_id': boundary, 'selected_n': count}
    if select_labels is not None:
        labeled = {}
        for match, label in zip(matches, _aligned(select_labels, [match.match_id for match in matches], 'select labels')):
            outcome = _actual(label, match.match_id)
            if match.features is not None and outcome is not None:
                labeled[match.match_id] = match.primary == outcome
        tiers['select_label_audit'] = {}
        for tier, threshold in tiers['thresholds'].items():
            observed = [labeled[match_id] for match_id in ordered[:threshold['selected_n']] if match_id in labeled]
            tiers['select_label_audit'][tier] = {'settled_n': len(observed), 'primary_hits': sum(observed)}
    locked = dict(artifact, tiers=tiers)
    return dict(locked, artifact_sha256=_artifact_sha256(locked))


def tier_membership(artifact, forecasts, contexts):
    """Apply the locked cutoffs, returning nested membership for every match_id."""
    scorer = PredictabilityScorer(artifact)
    if 'tiers' not in artifact:
        raise ValueError('lock confidence tiers before applying membership')
    matches = _matches(forecasts, contexts)
    scores = scorer._scores(matches)
    thresholds = artifact['tiers']['thresholds']
    by_id = {match.match_id: match for match in matches}
    result = {}
    for match_id in _rank(scores) + sorted(match_id for match_id, score in scores.items() if score is None):
        match, score = by_id[match_id], scores[match_id]
        row = {'score': score, 'eligible': score is not None, 'tier': None,
               'game_date': match.day, 'reason': match.reason, 'clock_mode': match.clock_mode}
        if score is not None:
            row['tier'] = 'remainder'
        for percent in PERCENTAGES:
            threshold = thresholds[f'top_{percent}']
            included = score is not None and (-score, match_id) <= (-threshold['score'], threshold['match_id'])
            row[f'in_top_{percent}'] = included
            if included:
                row['tier'] = f'{percent}%'
        result[match_id] = row
    return result


def select_daily_top3(artifact, forecasts, contexts):
    """Rank up to three eligible fixture IDs per registered UTC+8 match day."""
    scorer = PredictabilityScorer(artifact)
    matches = _matches(forecasts, contexts)
    scores = scorer._scores(matches)
    dates, days_by_id = {}, {}
    for match in sorted(matches, key=lambda row: (row.day, row.match_id)):
        batch = dates.setdefault(match.day, {'candidate_ids': [], 'eligible_ids': [],
                                             'clock_mode': match.clock_mode,
                                             'cutoff_at': match.cutoff.astimezone(MATCH_TZ).isoformat()
                                             if match.cutoff is not None else None})
        batch['candidate_ids'].append(match.match_id)
        days_by_id[match.match_id] = match.day
    for match_id in _rank(scores):
        dates[days_by_id[match_id]]['eligible_ids'].append(match_id)
    for batch in dates.values():
        batch['selected_ids'] = batch['eligible_ids'][:3]
        batch['eligible_for_three'] = len(batch['selected_ids']) == 3
    return dates
