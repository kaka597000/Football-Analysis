"""Run native bridge and serialized donor carriers through the loaded source checkout."""

from copy import deepcopy
from datetime import datetime, timedelta
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from reproduce import CORE_FIELDS, fingerprint, fixtures_for


def roundtrip(value):
    return json.loads(json.dumps(value, ensure_ascii=False, allow_nan=False))


def row_for(fixture, source_hash):
    sidecar = fixture.get('source_evidence', {}).get('alert_history_1x2', [])
    rows = [row for row in [*fixture['market_snapshots'], *sidecar]
            if row['market'] == '1x2' and row['source_sha256'] == source_hash]
    return rows[0] if len(rows) == 1 else None


def edited_bytes(raw, provider):
    value = json.loads(raw)
    if provider == 'the-odds-api':
        market = next(item for item in value[0]['bookmakers'][0]['markets'] if item['key'] == 'h2h')
        next(item for item in market['outcomes'] if item['name'] == 'Home')['price'] = 1.37
    else:
        next(item for item in value['odds'] if item['market_type'] == 'h2h')['prices']['home'] = 1.37
    return json.dumps(value).encode('utf-8')


def write_donor(fixture, source_hash, donor_kind, original, donor_bytes, root):
    earlier = row_for(fixture, source_hash)
    if earlier is None:
        raise ValueError('missing validated earlier 1X2 capture for donor test')
    receipt = earlier.pop('capture_receipt')
    earlier['source_evidence'] = {'payload': original.decode('utf-8')}
    if donor_kind == 'secondary_file':
        file = root / 'secondary-donor.json'
        file.write_bytes(donor_bytes)
        earlier['evidence'] = dict(receipt, file=str(file))
    else:
        # Preserve the genuine response for any earlier totals sibling that shares
        # these raw bytes. The case changes only the separate 1X2 clock donor.
        for sibling in fixture['market_snapshots']:
            if sibling['market'] == 'totals' and sibling['source_sha256'] == source_hash:
                sibling.setdefault('source_evidence', {'payload': original.decode('utf-8')})
        cached = dict(receipt, payload=donor_bytes.decode('utf-8'))
        fixture.setdefault('quote_source_evidence', {})[source_hash] = cached


def observe_prediction(predict, proof_module, fixture, earlier_hash):
    actual = proof_module._timed_quote_proof
    trace = []

    def observe(row, retained, capture, cutoff):
        try:
            proof = actual(row, retained, capture, cutoff)
        except (OSError, TypeError, ValueError) as error:
            if capture.source_sha256 == earlier_hash:
                trace.append({'accepted': False, 'error': str(error)})
            raise
        if capture.source_sha256 == earlier_hash:
            trace.append({'accepted': True})
        return proof

    with patch.object(proof_module, '_timed_quote_proof', side_effect=observe):
        output = predict(fixture)
    return output, trace


def summarize_case(output, trace, compared, attached, attach_audit, earlier_hash, donor_bytes):
    history_present = row_for(attached, earlier_hash) is not None
    stage = 'not_blocked'
    if not history_present:
        stage = 'attach_market_bundle'
    elif any(not result['accepted'] for result in trace):
        stage = '_timed_quote_proof'
    elif not trace:
        stage = 'earlier_proof_not_reached'
    alerts = output['match_alerts']
    arms = alerts['shadow_top3_arms']
    core = {key: output[key] for key in CORE_FIELDS}
    return {
        'historical_capture_retained': history_present, 'blocking_stage': stage,
        'earlier_quote_sha256': earlier_hash, 'donor_bytes_sha256': sha256(donor_bytes).hexdigest(),
        'bridge_excluded': attach_audit['excluded'], 'timed_quote_proof_calls': trace,
        'formal_kpi_eligible': output['formal_kpi_eligible'],
        'numeric_output_equal': core == {key: compared[key] for key in CORE_FIELDS},
        'numeric_output_sha256': fingerprint(core),
        'high_scoring_equal': alerts['high_scoring_alert'] == compared['match_alerts']['high_scoring_alert'],
        'high_scoring_sha256': fingerprint(alerts['high_scoring_alert']),
        'drift': alerts['upset_alert']['signals_detail']['favorite_drift_change'], 'upset_level': alerts['upset_alert']['level'],
        'd1': arms['baseline_d1'], 'hedge': arms['upset_hedge_top3'], 'hedge_third': arms['upset_hedge_top3'][2],
    }


def run_donor_cases(test_case):
    from runtime.automation.market_bridge import attach_market_bundle as attach
    from runtime.prediction_service import run as predict
    from runtime.research import verified_favorite_drift as proof_module

    now, kickoff, providers = fixtures_for(test_case)
    result = []
    for provider, fixture, build in providers:
        with TemporaryDirectory(prefix='pr151-bridge-donor-') as folder:
            root = Path(folder)
            archive_dir = root / 'archives'
            archive_dir.mkdir()
            early_dir, live_dir = archive_dir / 'earlier', archive_dir / 'live'
            origin = build(early_dir, fixture, kickoff - timedelta(hours=12),
                           {'home': 1.36, 'draw': 5.30, 'away': 9.50}, total_line=3.0)
            build(live_dir, fixture, kickoff - timedelta(hours=2),
                  {'home': 1.80, 'draw': 3.75, 'away': 4.80}, total_line=3.75)
            clean, _ = attach(fixture, live_dir, now=now)
            compared = predict(clean)
            if compared['match_alerts']['upset_alert']['level'] != 'none':
                raise ValueError(f'{provider}: current-only control already has an upset signal')
            first, _ = attach(dict(fixture, cutoff_at=origin['created_at']), early_dir,
                              now=datetime.fromisoformat(origin['created_at']))
            if predict(first)['formal_kpi_eligible'] is not True:
                raise ValueError(f'{provider}: earlier quote failed formal evidence before donor mutation')
            original_file = early_dir / 'odds.json'
            raw = original_file.read_bytes()
            earlier_hash = sha256(raw).hexdigest()
            invalid = edited_bytes(raw, provider)
            if invalid == raw:
                raise ValueError(f'{provider}: negative-control donor bytes equal the confirmed response')

            directory, audit = attach(fixture, archive_dir, now=now)
            output, trace = observe_prediction(predict, proof_module, directory, earlier_hash)
            result.append(dict(summarize_case(output, trace, compared, directory, audit, earlier_hash, raw),
                               provider=provider, path='directory', donor='archive_source', valid_bytes=True,
                               native_carrier=True, injection_stage='unmodified_archive'))

            for path in ('directory', 'json_reuse', 'json_1x2_row_reuse'):
                for donor_kind in ('secondary_file', 'cached_response'):
                    for valid in (False, True):
                        donor_bytes = raw if valid else invalid
                        if path == 'directory':
                            stage = 'normalized_directory_output_json_boundary'
                            attached = roundtrip(directory)
                            write_donor(attached, earlier_hash, donor_kind, raw, donor_bytes, root)
                            attached, audit_for_case = roundtrip(attached), audit
                        else:
                            stage = 'prior_bridge_output_before_json_reload'
                            reused = deepcopy(first)
                            write_donor(reused, earlier_hash, donor_kind, raw, donor_bytes, root)
                            reused = roundtrip(reused)
                            reused['cutoff_at'] = fixture['cutoff_at']
                            if path == 'json_1x2_row_reuse':
                                reused = dict(fixture, market_snapshots=[row_for(reused, earlier_hash)],
                                              quote_source_evidence=reused['quote_source_evidence'])
                            attached, audit_for_case = attach(reused, live_dir, now=now)
                        output, trace = observe_prediction(predict, proof_module, attached, earlier_hash)
                        result.append(dict(summarize_case(output, trace, compared, attached, audit_for_case,
                                                         earlier_hash, donor_bytes),
                                           provider=provider, path=path, donor=donor_kind, valid_bytes=valid,
                                           native_carrier=path != 'directory', injection_stage=stage))

            original_file.write_bytes(invalid)
            rejected, rejection = attach(fixture, archive_dir, now=now)
            output, trace = observe_prediction(predict, proof_module, rejected, earlier_hash)
            result.append(dict(summarize_case(output, trace, compared, rejected, rejection, earlier_hash, invalid),
                               provider=provider, path='directory', donor='archive_source', valid_bytes=False,
                               native_carrier=True, injection_stage='archive_source_bytes_before_attachment'))
    return result
