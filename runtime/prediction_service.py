"""Compose single-model WCPP-SHARP-KERNEL-1 predictions with read-only diagnostics."""
try:
    from runtime.research.candidate_context import core_fixture
    from runtime.prediction_diagnostics import attach
    from runtime.prediction_engine import (
        ROOT,
        file_sha256,
        object_sha256,
        predict_match,
        source_identity,
    )
except ModuleNotFoundError:
    from research.candidate_context import core_fixture
    from prediction_diagnostics import attach
    from prediction_engine import (
        ROOT,
        file_sha256,
        object_sha256,
        predict_match,
        source_identity,
    )


def run(fixture):
    """Run WCPP-SHARP-KERNEL-1 as the sole prediction engine and attach diagnostics."""
    primary_fixture = core_fixture(fixture)
    state = predict_match(primary_fixture)
    prediction = state['prediction']
    output = {
        'match_id': fixture.get('match_id'),
        'cohort': fixture.get('cohort'),
        'competition': prediction.get('competition'),
        'model_version': state['model_version'],
        'status': prediction.get('status'),
        'primary': prediction.get('primary'),
        'primary_probability': prediction.get('primary_probability'),
        'top3': prediction.get('top3'),
        'decoupled_top3': prediction.get('decoupled_top3'),
        'consensus_top3': prediction.get('consensus_top3'),
        'kernel_top3': prediction.get('kernel_top3'),
        'wdl': prediction.get('wdl'),
        'wdl_probabilities': prediction.get('wdl_probabilities'),
        'full_win_total': prediction.get('full_win_total'),
        'implied_means': prediction.get('implied_means'),
        'in_primary_scope': prediction.get('in_primary_scope'),
        'calibration_domain': prediction.get('calibration_domain'),
        'market_quality_tier': prediction.get('market_quality_tier'),
        'h2h_overround': prediction.get('h2h_overround'),
        'sharp_book_count': prediction.get('sharp_book_count'),
        'pooled_h2h_books': prediction.get('pooled_h2h_books'),
        'pooled_total_books': prediction.get('pooled_total_books'),
        'book_provenance': prediction.get('book_provenance'),
        'consensus_matrix_sha256': prediction.get('consensus_matrix_sha256'),
        'kernel_matrix_sha256': prediction.get('kernel_matrix_sha256'),
        'matrix': prediction.get('matrix'),
        'matrix_hash': prediction.get('matrix_hash'),
        'generated_at': prediction.get('generated_at'),
        'input': prediction.get('input'),
        'formal_kpi_eligible': prediction.get('formal_kpi_eligible', False),
        'model': prediction,
        'selection_policy': 'SINGLE_MODEL_SHARP_CONSENSUS_KERNEL',
    }
    if prediction.get('reasons') is not None:
        output['reasons'] = list(prediction['reasons'])
    if prediction.get('formal_kpi_ineligible_reasons') is not None:
        output['formal_kpi_ineligible_reasons'] = list(prediction['formal_kpi_ineligible_reasons'])
    output['execution_audit'] = {
        'schema': 'WCPP-SINGLE-MODEL-EXECUTION-AUDIT-1',
        'source_identity': source_identity(),
        'fixture_sha256': object_sha256(fixture),
        'entrypoint': str(ROOT / 'predict_active.py'),
        'entrypoint_sha256': file_sha256(ROOT / 'predict_active.py'),
        'engine': state['engine'],
        'engine_sha256': file_sha256(state['engine_path']),
        'model_version': state['model_version'],
        'prediction_values_modified': False,
        'selection_policy': 'SINGLE_MODEL_SHARP_CONSENSUS_KERNEL',
    }
    return attach(output, primary_fixture, candidate_fixture=fixture)
