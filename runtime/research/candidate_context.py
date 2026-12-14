"""Keep optional shadow evidence outside the input seen by the active model."""

FEATURE_INPUTS = ('candidate_market_captures', 'score_market_captures', 'elo_history')


def core_fixture(fixture):
    """Preserve every existing fixture field used for prediction or quote certification."""
    if not isinstance(fixture, dict) or not any(key in fixture for key in FEATURE_INPUTS):
        return fixture
    return {key: value for key, value in fixture.items() if key not in FEATURE_INPUTS}
