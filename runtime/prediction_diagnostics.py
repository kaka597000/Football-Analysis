"""Attach lightweight read-only diagnostics without altering numerical predictions."""
try:
    from runtime.research.candidate_arms import build_candidate_arms
    from runtime.research.market_movement import analyze as analyze_market
    from runtime.research.match_alerts import analyze as analyze_alerts
    from runtime.research.score_distribution_audit import audit_prediction
    from runtime.research.team_goal_analysis import summarize_prediction
except ModuleNotFoundError:
    from research.candidate_arms import build_candidate_arms
    from research.market_movement import analyze as analyze_market
    from research.match_alerts import analyze as analyze_alerts
    from research.score_distribution_audit import audit_prediction
    from research.team_goal_analysis import summarize_prediction


def attach(output, fixture, *, candidate_fixture=None):
    """Freeze the existing diagnostics and the independent feature experiment together."""
    target = output.get('model') if isinstance(output.get('model'), dict) else output
    output['team_goal_analysis'] = summarize_prediction(target)
    output['score_distribution_audit'] = audit_prediction(target)
    movement = analyze_market(fixture)
    output['market_movement'] = movement
    output['match_alerts'] = analyze_alerts(target, fixture, movement)
    # Standalone diagnostic callers can supply a model excerpt without an execution audit.
    # Only the prediction service can bind a candidate panel to the full audited input.
    if isinstance(output.get('execution_audit'), dict):
        complete_fixture = fixture if candidate_fixture is None else candidate_fixture
        output['candidate_arms'] = build_candidate_arms(output, complete_fixture)
    return output
