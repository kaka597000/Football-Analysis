"""Attach lightweight read-only diagnostics without altering numerical predictions."""
try:
    from runtime.research.market_movement import analyze as analyze_market
    from runtime.research.match_alerts import analyze as analyze_alerts
    from runtime.research.score_distribution_audit import audit_prediction
    from runtime.research.team_goal_analysis import summarize_prediction
except ModuleNotFoundError:
    from research.market_movement import analyze as analyze_market
    from research.match_alerts import analyze as analyze_alerts
    from research.score_distribution_audit import audit_prediction
    from research.team_goal_analysis import summarize_prediction


def attach(output, fixture):
    """Attach team-goal, score-distribution, market-movement, and match-alert diagnostics."""
    target = output.get('model') if isinstance(output.get('model'), dict) else output
    output['team_goal_analysis'] = summarize_prediction(target)
    output['score_distribution_audit'] = audit_prediction(target)
    movement = analyze_market(fixture)
    output['market_movement'] = movement
    output['match_alerts'] = analyze_alerts(target, fixture, movement)
    return output
