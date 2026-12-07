"""Exercise the real local archive builders, bridge and prediction runtime without collection."""
import argparse
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import importlib.util
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory


CORE_FIELDS = ('matrix_hash', 'consensus_matrix_sha256', 'kernel_matrix_sha256', 'primary', 'top3',
               'wdl', 'wdl_probabilities', 'full_win_total', 'implied_means', 'formal_kpi_eligible')


def fingerprint(value):
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)
    return sha256(encoded.encode('utf-8')).hexdigest()


def fixture_helper(source, fixtures):
    sys.path.insert(0, str(source.resolve()))
    spec = importlib.util.spec_from_file_location('producer_fixture_data', fixtures)
    helper = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(helper)
    return helper.MarketBridgeTests()


def fixtures_for(test_case):
    now = datetime(2026, 12, 7, 6, tzinfo=timezone.utc)
    kickoff = now + timedelta(hours=2) - timedelta(seconds=10)
    domestic = {'match_id': 'espn:1', 'cohort': 'eng.1', 'competition': 'eng.1', 'stage': 'regular',
                'home': 'espn:10', 'away': 'espn:20', 'kickoff_at': kickoff.isoformat(),
                'cutoff_at': now.isoformat(), 'score_basis': 'regulation_90'}
    nations = dict(domestic, cohort='uefa.nations:A:league-phase', competition='uefa.nations', stage='league-phase')
    providers = (
        ('the-odds-api', domestic, test_case.certified_channel),
        ('infersports', nations, test_case.certified_infer_channel),
    )
    return now, kickoff, providers


def run(source, fixtures):
    test_case = fixture_helper(source, fixtures)
    from runtime.automation.market_bridge import attach_market_bundle
    from runtime.prediction_service import run as predict
    from runtime.quote_contract import digest

    now, kickoff, providers = fixtures_for(test_case)
    result = []
    for provider, fixture, build in providers:
        cases = [('valid', None, None), ('late_odds_request', 'odds', 'request_started_at'),
                 ('conflicting_capture_alias', 'odds', 'query_time'),
                 ('late_identity_request', 'identity', 'request_started_at'), ('late_channel_creation', None, None),
                 ('legacy_valid', None, None), ('legacy_conflicting_clock', 'odds', 'query_time')]
        if provider == 'infersports':
            cases.append(('late_provider_event_request', 'events', 'request_started_at'))
        else:
            cases.append(('late_original_requested_at', 'odds', 'requested_at'))
        for case, source_name, field in cases:
            with TemporaryDirectory() as directory:
                root = Path(directory)
                early_dir, current_dir = root / 'earlier', root / 'current'
                delayed_archive = case == 'late_channel_creation'
                early_quote = kickoff - (timedelta(hours=2, minutes=15) if delayed_archive else timedelta(hours=12))
                late_alias = (early_quote + timedelta(seconds=6)).isoformat()
                metadata = {source_name: {field: late_alias}} if source_name else {}
                origin = build(early_dir, fixture, early_quote, {'home': 1.36, 'draw': 5.30, 'away': 9.50},
                               clock_changes=metadata, total_line=3.0)
                if case.startswith('legacy_'):
                    saved = origin['snapshots'][0]
                    for observation in saved['observations']:
                        observation['evidence'].pop('capture_receipt', None)
                    saved['snapshot_sha256'] = digest({k: v for k, v in saved.items() if k != 'snapshot_sha256'})
                if delayed_archive:
                    origin['created_at'] = (now - timedelta(seconds=1)).isoformat()
                if delayed_archive or case.startswith('legacy_'):
                    (early_dir / 'market-channel.json').write_text(json.dumps(origin), encoding='utf-8')
                initial, _ = attach_market_bundle(dict(fixture, cutoff_at=origin['created_at']), early_dir,
                                                   now=datetime.fromisoformat(origin['created_at']))
                portable = json.loads(json.dumps(initial))
                portable['cutoff_at'] = fixture['cutoff_at']
                first_row, = [row for row in portable['market_snapshots'] if row['market'] == '1x2']
                build(current_dir, fixture, kickoff - timedelta(hours=2), {'home': 1.80, 'draw': 3.75, 'away': 4.80})
                current, _ = attach_market_bundle(fixture, current_dir, now=now)
                imported, _ = attach_market_bundle(fixture, root, now=now)
                reused, _ = attach_market_bundle(portable, current_dir, now=now)
                reused_row, _ = attach_market_bundle(dict(fixture, market_snapshots=[first_row],
                                                         quote_source_evidence=portable['quote_source_evidence']),
                                                    current_dir, now=now)
                current_prediction = predict(current)
                current_core = {key: current_prediction[key] for key in CORE_FIELDS}
                current_high_scoring = current_prediction['match_alerts']['high_scoring_alert']
                entry = {'provider': provider, 'case': case, 'early_formal': predict(initial)['formal_kpi_eligible'],
                         'valid_receipt_in_early_json': isinstance(first_row.get('capture_receipt'), dict),
                         'current_only_numeric_sha256': fingerprint(current_core),
                         'current_only_high_scoring_sha256': fingerprint(current_high_scoring)}
                for path, prediction_input in (('directory', imported), ('json_reuse', reused),
                                               ('json_1x2_row_reuse', reused_row)):
                    output = predict(prediction_input)
                    alerts = output['match_alerts']
                    core = {key: output[key] for key in CORE_FIELDS}
                    entry[path] = {
                        'drift': alerts['upset_alert']['signals_detail']['favorite_drift_change'],
                        'formal_kpi_eligible': output['formal_kpi_eligible'],
                        'high_scoring_equal': alerts['high_scoring_alert'] == current_high_scoring,
                        'numeric_output_equal': core == current_core,
                        'numeric_output_sha256': fingerprint(core),
                        'high_scoring_sha256': fingerprint(alerts['high_scoring_alert']),
                    }
                result.append(entry)
    return result


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, required=True)
    parser.add_argument('--fixtures', type=Path, required=True)
    parser.add_argument('--donor-proofs', action='store_true', help='run the separate donor-boundary acceptance matrix')
    args = parser.parse_args()
    if args.donor_proofs:
        from donor_cases import run_donor_cases

        report = run_donor_cases(fixture_helper(args.source, args.fixtures))
    else:
        report = run(args.source, args.fixtures)
    print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False))
