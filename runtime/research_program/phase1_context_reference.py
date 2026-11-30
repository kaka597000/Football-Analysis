"""Issue a separate market-only research reference from a verified prospective capture."""

from datetime import datetime
from functools import lru_cache

from . import sharp_consensus_kernel as sharp
from .future_validation import quote_audit
from .phase1_lock import BEIJING, DEFAULT_LOCK, VERSION, load_lock


@lru_cache(maxsize=1)
def _packaged_lock(modified_ns):
    return load_lock(DEFAULT_LOCK)


def predict(fixture):
    reference = {'version': VERSION, 'match_id': fixture.get('match_id'),
                 'prediction_values_modified': False, 'formal_kpi_eligible': False}
    if fixture.get('score_basis') not in (None, 'regulation_90'):
        return dict(reference, status='UNAVAILABLE', reason='REGULATION_SCOPE_REQUIRED')
    if not DEFAULT_LOCK.is_file():
        return dict(reference, status='UNAVAILABLE', reason='RESEARCH_LOCK_NOT_INSTALLED')
    try:
        locked = _packaged_lock(DEFAULT_LOCK.stat().st_mtime_ns)
        audit = quote_audit(fixture, max_age_seconds=sharp.MAXIMUM_QUOTE_AGE.total_seconds())
        if not audit['eligible']:
            return dict(reference, status='UNAVAILABLE', reasons=audit['reasons'])
        cutoff = datetime.fromisoformat(fixture['cutoff_at'])
        if datetime.fromisoformat(locked['locked_at']) > cutoff:
            return dict(reference, status='UNAVAILABLE', reason='LOCK_AFTER_FIXTURE_CUTOFF')
        quote = audit['quote']
        captured, reason = sharp._verified_book_captures(fixture, quote)
        if reason:
            return dict(reference, status='UNAVAILABLE', reason=reason)
        book = sharp._book(quote['bookmaker'])
        day = datetime.fromisoformat(fixture['kickoff_at']).astimezone(BEIJING).date().isoformat()
        market = {'match_id': fixture['match_id'], 'game_date': day, 'cohort': fixture.get('cohort'),
                  'bookmaker': book, 'line': captured['line'], 'wdl_prices': captured['h2h'][book],
                  'total_prices': captured['totals'][book], 'books_wdl': captured['h2h'],
                  'books_total': captured['totals']}
        # This route only has authenticated quotes. Unverified fixture extras cannot enable residuals.
        context = {'match_id': market['match_id'], 'game_date': day, 'cohort': market['cohort'],
                   'league': market['cohort'], 'has_history': False, 'has_ah': False}
        from .kpi_marginal_models import forecast_marginal
        from .kpi_score_kernel_v2 import forecast
        marginal = forecast_marginal(market, context, locked['marginals'])
        prediction = forecast(marginal, context, locked['kernel'])
        picks = {field: prediction[field] for field in ('primary', 'top3', 'wdl', 'total_direction')}
        return dict(reference, **picks, line=market['line'], status='AVAILABLE',
                    lock_sha256=locked['sha256'], context_scope='VERIFIED_MARKETS_ONLY',
                    history_residual_enabled=False, handicap_enabled=False)
    except (KeyError, ValueError, TypeError, OSError, ArithmeticError, RuntimeError) as error:
        return dict(reference, status='UNAVAILABLE', reason='INVALID_RESEARCH_INPUT_OR_LOCK',
                    detail=type(error).__name__)
