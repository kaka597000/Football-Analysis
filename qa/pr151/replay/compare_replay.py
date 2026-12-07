#!/usr/bin/env python3
"""Compare PR-B predictions and CLI reports, then settle the retrospective arms separately."""

from collections import Counter
from copy import deepcopy
import re

from replay_predictions import BIG5, DATA_COMMIT, RESULT_SHA256, canonical, read_json, require, sha256
from replay_review_clis import ENTRIES


ARMS = ('upset_hedge_top3', 'diversified_top3')
ALERT_RESEARCH_KEYS = ('version', 'upset_alert', 'shadow_top3_arms')
FIRST = 'FIRST_PREMATCH'
SCORE = re.compile(r'(?:0|[1-9][0-9]*)-(?:0|[1-9][0-9]*)')


def rate(hits, count):
    return hits / count if count else None


def digest(value):
    return sha256(canonical(value))


def same(left, right):
    return canonical(left) == canonical(right)


def protected(prediction):
    value = dict(prediction)
    value['match_alerts'] = {key: item for key, item in prediction['match_alerts'].items()
                             if key not in ALERT_RESEARCH_KEYS}
    return value


def valid_scores(scores, primary):
    return (isinstance(scores, list) and len(scores) == 3 and scores[0] == primary
            and all(isinstance(score, str) and SCORE.fullmatch(score) for score in scores) and len(set(scores)) == 3)


def validate_arms(prediction):
    diagnostic = prediction['match_alerts']['shadow_top3_arms']
    d1 = prediction['decoupled_top3']
    require(diagnostic['version'] == 'WCPP-ALERT-TOP3-1', 'unexpected shadow Top3 version')
    if diagnostic['status'] == 'AVAILABLE':
        require(prediction['status'] == 'AVAILABLE' and valid_scores(d1, prediction['primary'])
                and diagnostic['baseline_d1'] == d1, 'shadow baseline differs from D1')
        for name in ARMS:
            require(valid_scores(diagnostic[name], prediction['primary']) and diagnostic[name][:2] == d1[:2],
                    f'{name} changed D1 slots one or two or emitted an invalid score list')
    else:
        require(diagnostic['status'] == 'UNAVAILABLE' and diagnostic.get('reason')
                and all(diagnostic.get(name) == [] for name in ('baseline_d1', *ARMS)), 'invalid unavailable arms')
    return diagnostic


def alert_level(alert):
    if alert['status'] == 'UNAVAILABLE':
        return 'unavailable'
    return alert['level']


def alert_rates(rows):
    counts = {}
    for version in ('v1', 'v2'):
        alerts = [row[version]['upset_alert'] for row in rows]
        levels = Counter(alert_level(alert) for alert in alerts)
        favorites = sum(alert['status'] == 'AVAILABLE' for alert in alerts)
        available = len(alerts) - levels['unavailable']
        alerted = levels['watch'] + levels['high']
        counts[version] = {
            'all_records': len(rows), 'matrix_available': available,
            'clear_favorites': favorites, 'levels': {level: levels[level] for level in ('unavailable', 'none', 'watch', 'high')},
            'watch_or_high_count': alerted, 'watch_or_high_rate_all_records': rate(alerted, len(rows)),
            'watch_or_high_rate_matrix_available': rate(alerted, available),
            'watch_or_high_rate_clear_favorites': rate(alerted, favorites),
            'high_rate_all_records': rate(levels['high'], len(rows)),
            'high_rate_matrix_available': rate(levels['high'], available),
            'high_rate_clear_favorites': rate(levels['high'], favorites),
            'signals': dict(sorted(Counter(signal for alert in alerts for signal in alert['triggered_signals']).items())),
            'favorite_drift_value_count': sum((alert.get('signals_detail') or {}).get('favorite_drift_change')
                                               is not None for alert in alerts),
            'verified_favorite_drift_pair_count': sum((alert.get('signals_detail') or {}).get('favorite_drift_evidence')
                                                       is not None for alert in alerts),
            'threshold_profiles': dict(sorted(Counter(alert['threshold_profile'] for alert in alerts
                                                        if 'threshold_profile' in alert).items())),
        }
    transitions = Counter(f'{alert_level(row["v1"]["upset_alert"])}->{alert_level(row["v2"]["upset_alert"])}' for row in rows)
    counts['upset_level_transitions'] = dict(sorted(transitions.items()))
    shadow_available = [row['v2']['shadow_top3_arms'] for row in rows if row['v2']['shadow_top3_arms']['status'] == 'AVAILABLE']
    counts['shadow_top3_arms'] = {
        'available_count': len(shadow_available),
        'changed_count': {name: sum(arms[name] != arms['baseline_d1'] for arms in shadow_available) for name in ARMS},
        'unavailable_reasons': dict(sorted(Counter(row['v2']['shadow_top3_arms']['reason'] for row in rows
                                          if row['v2']['shadow_top3_arms']['status'] != 'AVAILABLE').items())),
    }
    counts['fixtures_with_retained_1x2_history'] = sum(row['retained_1x2_history_rows'] > 0 for row in rows)
    counts['retained_1x2_history_rows'] = sum(row['retained_1x2_history_rows'] for row in rows)
    return counts


def compare_predictions(baseline, head):
    for key in ('data_commit', 'input_verification', 'freeze_metadata', 'archived_diagnostics_inventory', 'runtime_versions'):
        require(same(baseline[key], head[key]), f'{key} differs between source replays')
    require(baseline['data_commit'] == DATA_COMMIT, 'comparison did not use the pinned data baseline')
    for replay in (baseline, head):
        require(replay['prediction_entrypoint'] == 'runtime.prediction_service.run'
                and replay['publication_entrypoint_alias'] == 'runtime.predict_active.run'
                and replay['publication_entrypoint_trace']['publication_boundary_intercepted'] is True,
                'public path verification missing')
    require(baseline['predictions'].keys() == head['predictions'].keys(), 'prediction membership changed')
    rows = []
    compared_fields = Counter()
    expected_matrix_cells = 0
    core_differences = []
    for freeze_id, before in baseline['predictions'].items():
        after = head['predictions'][freeze_id]
        before_alerts, after_alerts = before['match_alerts'], after['match_alerts']
        require(before_alerts['version'] == 'WCPP-MATCH-ALERTS-1' and after_alerts['version'] == 'WCPP-MATCH-ALERTS-2',
                f'alert version did not advance from V1 to V2: {freeze_id}')
        left, right = protected(before), protected(after)
        hashes = {}
        for key in sorted(left.keys() | right.keys()):
            before_hash = digest(left[key]) if key in left else None
            after_hash = digest(right[key]) if key in right else None
            if before_hash != after_hash:
                core_differences.append({'freeze_id': freeze_id, 'field': key,
                                         'baseline_sha256': before_hash, 'head_sha256': after_hash})
            else:
                compared_fields[key] += 1
            hashes[key] = {'baseline_sha256': before_hash, 'head_sha256': after_hash}
        hs_before = before_alerts['high_scoring_alert']
        hs_after = after_alerts['high_scoring_alert']
        require(same(hs_before, hs_after), f'full high_scoring_alert changed: {freeze_id}')
        if before['matrix'] is not None and after['matrix'] is not None:
            require(same(before['matrix'], after['matrix']), f'full probability matrix changed: {freeze_id}')
            expected_matrix_cells += 21 * 21
        shadow = validate_arms(after)
        meta = baseline['freeze_metadata'][freeze_id]
        source_fixture = after['input'] or {}
        source_evidence = source_fixture.get('source_evidence')
        retained_history = source_evidence.get('alert_history_1x2') if isinstance(source_evidence, dict) else None
        drift = after_alerts['upset_alert'].get('signals_detail') or {}
        require((drift.get('favorite_drift_change') is None) == (drift.get('favorite_drift_evidence') is None),
                f'V2 drift value has no paired provenance: {freeze_id}')
        rows.append({
            **meta, 'freeze_id': freeze_id, 'archive_stage': 'prematch', 'fixture_stage': source_fixture.get('stage'),
            'matrix_available': after['matrix'] is not None, 'status': after['status'],
            'retained_1x2_history_rows': len(retained_history) if isinstance(retained_history, list) else 0,
            'protected_payload_canonical_exact': same(left, right), 'protected_field_digests': hashes,
            'primary': after['primary'], 'top3': after['top3'], 'decoupled_top3': after['decoupled_top3'],
            'wdl': after['wdl'], 'wdl_probabilities': after['wdl_probabilities'],
            'full_win_total': after['full_win_total'], 'full_high_scoring_alert': hs_after,
            'full_high_scoring_alert_sha256': digest(hs_after),
            'v1': {'version': before_alerts['version'], 'upset_alert': before_alerts['upset_alert']},
            'v2': {'version': after_alerts['version'], 'upset_alert': after_alerts['upset_alert'], 'shadow_top3_arms': shadow},
        })
    first = [row for row in rows if row['slot'] == FIRST]
    big5 = [row for row in rows if row['competition'] in BIG5]
    first_big5 = [row for row in big5 if row['slot'] == FIRST]
    require(len(first) == 123 and len(rows) == 127 and expected_matrix_cells == 44100, 'replay comparison coverage changed')
    strict = sum(row['protected_payload_canonical_exact'] for row in rows)
    summary = {
        'source_baseline': baseline['source_commit'], 'source_head': head['source_commit'],
        'archive_verification': baseline['input_verification'],
        'runtime_versions': baseline['runtime_versions'],
        'head_upset_threshold_profiles': head['upset_threshold_profiles'],
        'issuance_api_traces': {name: replay['publication_entrypoint_trace']
                                for name, replay in (('baseline', baseline), ('head', head))},
        'conserved_public_payloads': strict,
        'protected_field_exact_counts': dict(sorted(compared_fields.items())),
        'canonical_fields_compared': sum(len(row['protected_field_digests']) for row in rows),
        'full_high_scoring_alert_objects_exact': len(rows),
        'available_matrices_exact': expected_matrix_cells // 441,
        'matrix_cells_exact': expected_matrix_cells,
        'abstentions_exact': sum(row['status'].startswith('ABSTAIN') and row['protected_payload_canonical_exact'] for row in rows),
        'unexpected_prediction_differences': core_differences,
        'provenance_only_exclusions': ['generated_at', 'model.generated_at', 'execution_audit.source_identity',
                                      'execution_audit.entrypoint'],
        'expected_prediction_changes': [f'match_alerts.{key}' for key in ALERT_RESEARCH_KEYS],
        'archived_payload_status_counts': dict(sorted(Counter(row['stored_payload_status']
                                             for row in baseline['archived_diagnostics_inventory'].values()).items())),
        'archived_payload_alert_versions': dict(sorted(Counter(row['version']
                                             for row in baseline['archived_diagnostics_inventory'].values()).items())),
        'archived_records_with_shadow_top3_arms': sum(row['stored_shadow_top3_arms'] is not None
                                                    for row in baseline['archived_diagnostics_inventory'].values()),
        'archive_vs_replay_status_differences': [
            {'freeze_id': row['freeze_id'], 'match_id': row['match_id'], 'revision': row['revision'],
             'archived_status': baseline['archived_diagnostics_inventory'][row['freeze_id']]['stored_payload_status'],
             'both_replays_status': row['status'], 'replayed_reasons': head['predictions'][row['freeze_id']].get('reasons')}
            for row in rows if baseline['archived_diagnostics_inventory'][row['freeze_id']]['stored_payload_status'] != row['status']
        ],
        'alert_and_arm_rates': {name: alert_rates(group) for name, group in (
            ('first_all_competitions', first), ('all_revisions_all_competitions', rows),
            ('first_big5', first_big5), ('all_revisions_big5', big5),
        )},
    }
    return summary, rows


def stable_report(report, archive_wrapper=False, remove_shadow=False):
    result = {key: value for key, value in report.items() if key not in ('generated_at', 'freeze_root')}
    if archive_wrapper and result.get('mode') == 'batch':
        require(result.pop('review_version') == 'WCPP-SINGLE-MODEL-REVIEW-1', 'unexpected review CLI envelope')
        result.pop('mode')
    if remove_shadow:
        result['market_diagnostics'] = {key: value for key, value in result['market_diagnostics'].items()
                                        if key != 'shadow_top3_arms'}
    return result


def verify_frozen_shadow(shadow, head_replay, report, expected_count):
    frozen_inventory = head_replay['archived_diagnostics_inventory']
    expected_rows = report['formal_kpis']['model']['matches']
    require(shadow['version'] == 'WCPP-ALERT-TOP3-1', 'incorrect frozen shadow ledger version')
    require(len(shadow['matches']) == len(expected_rows) == expected_count, 'unexpected frozen shadow rows')
    for row, reported in zip(expected_rows, shadow['matches'], strict=True):
        freeze_id = row['freeze_id']
        require(reported['freeze_id'] == freeze_id and reported['record_sha256'] == row['record_sha256']
                and reported['match_id'] == row['match_id'] and reported['baseline_d1'] is None,
                'frozen shadow row does not refer to its original archive')
        require(frozen_inventory[freeze_id]['stored_shadow_top3_arms'] is None,
                'original archive has a shadow arm; update the population proof')
        expected_reason = 'NO_FROZEN_SHADOW_ARMS' if row['status'] == 'AVAILABLE' else 'MODEL_UNAVAILABLE'
        for arm in ARMS:
            require(reported['arms'][arm] == {'status': expected_reason, 'scores': None, 'changed': None,
                                               'baseline_hit': None, 'arm_hit': None},
                    f'historical report reconstructed or settled a non-frozen arm: {freeze_id}/{arm}')
    low_mid = sum(row['high_scoring_alert_level'] in ('none', 'watch') for row in expected_rows)
    require(set(shadow['cohorts']) == {'full_batch', 'low_mid'}, 'incorrect shadow cohorts')
    for group, n in (('full_batch', expected_count), ('low_mid', low_mid)):
        members = [row for row in expected_rows if group == 'full_batch' or row['high_scoring_alert_level'] in ('none', 'watch')]
        for scope in ('all', 'formal'):
            scoped = members if scope == 'all' else [row for row in members
                                                      if row['status'] == 'AVAILABLE' and row['formal_kpi_eligible']]
            for arm in ARMS:
                value = shadow['cohorts'][group][scope][arm]
                expected_missing = Counter('NO_FROZEN_SHADOW_ARMS' if row['status'] == 'AVAILABLE' else 'MODEL_UNAVAILABLE'
                                           for row in scoped)
                require(value['scope_count'] == len(scoped) and value['cohort_count'] == n
                        and value['batch_count'] == expected_count and value['frozen_arm_count'] == 0
                        and all(value[key] == 0 for key in ('paired_count', 'baseline_hits', 'arm_hits',
                                                          'changed_count', 'gained_count', 'lost_count'))
                        and value['scope_coverage'] == rate(0, len(scoped)) and value['cohort_coverage'] == rate(0, n)
                        and value['batch_coverage'] == rate(0, expected_count) and value['baseline_rate'] is None
                        and value['arm_rate'] is None and value['net_hits'] is None and value['rate_delta'] is None
                        and value['missing_evidence_counts'] == dict(expected_missing), 'frozen shadow count mismatch')
    return deepcopy(shadow['cohorts'])


def compare_clis(baseline_dir, head_dir, baseline, head):
    for directory, replay in ((baseline_dir, baseline), (head_dir, head)):
        receipt = read_json(directory / 'review-run.json')
        require(receipt['source_commit'] == replay['source_commit'] and receipt['data_commit'] == DATA_COMMIT
                and receipt['result_input_sha256'] == RESULT_SHA256 and receipt['public_cli_calls'] == 8,
                'incorrect source or fixture inputs in CLI replay')
    comparisons = {}
    reports = {}
    for mode in ('batch', 'top3'):
        for policy in ('first', 'latest'):
            label = f'{mode}-{policy}'
            cases = {}
            for entry in ENTRIES:
                left = read_json(baseline_dir / f'{label}-{entry}.json.gz')
                right = read_json(head_dir / f'{label}-{entry}.json.gz')
                expected = 123 if mode == 'batch' else 0
                require(len(left['matches']) == len(right['matches']) == expected, f'CLI population changed: {label}/{entry}')
                old = stable_report(left)
                new = stable_report(right, remove_shadow=True)
                require(same(old, new), f'existing CLI report fields changed: {label}/{entry}')
                frozen = verify_frozen_shadow(right['market_diagnostics']['shadow_top3_arms'], head, right, expected)
                cases[entry] = right
                comparisons[f'{label}-{entry}'] = {'rows': expected, 'unchanged_existing_report_sha256': digest(old),
                                                   'historical_frozen_shadow_top3_arms': frozen}
            require(same(stable_report(cases['single_model_review'], archive_wrapper=True),
                         stable_report(cases['freeze_archive_review'])), f'public review CLI parity did not hold: {label}')
            reports[label] = cases['single_model_review']
    return comparisons, reports


def paired_metrics(scope, arm):
    paired = []
    exits = Counter()
    n_frozen = 0
    for row, score in scope:
        arms = row['v2']['shadow_top3_arms']
        if arms['status'] != 'AVAILABLE':
            exits[arms['reason']] += 1
            continue
        n_frozen += 1
        if score is None:
            exits['NO_CERTIFIED_REGULATION_RESULT'] += 1
            continue
        baseline_hit, arm_hit = score in arms['baseline_d1'], score in arms[arm]
        paired.append({'match_id': row['match_id'], 'freeze_id': row['freeze_id'], 'actual_score': score,
                       'baseline_hit': baseline_hit, 'arm_hit': arm_hit, 'changed': arms[arm] != arms['baseline_d1'],
                       'gained': arm_hit and not baseline_hit, 'lost': baseline_hit and not arm_hit})
    n = len(paired)
    baseline_hits = sum(pair['baseline_hit'] for pair in paired)
    arm_hits = sum(pair['arm_hit'] for pair in paired)
    return {
        'scope_count': len(scope), 'replayed_arm_available_count': n_frozen,
        'paired_count': n, 'paired_coverage': rate(n, len(scope)),
        'baseline_hits': baseline_hits, 'baseline_rate': rate(baseline_hits, n),
        'arm_hits': arm_hits, 'arm_rate': rate(arm_hits, n),
        'changed_count': sum(pair['changed'] for pair in paired),
        'gained_count': sum(pair['gained'] for pair in paired), 'lost_count': sum(pair['lost'] for pair in paired),
        'net_hits': arm_hits - baseline_hits if n else None, 'rate_delta': rate(arm_hits - baseline_hits, n),
        'unpaired_counts': dict(sorted(exits.items())), 'paired_matches': paired,
    }


def retrospective(rows, first_report, result_file, legacy_membership=None):
    require(sha256(result_file.read_bytes()) == RESULT_SHA256, 'retro analysis used a different result input')
    results = {item['match_id']: item for item in read_json(result_file)}
    first = {row['freeze_id']: row for row in rows if row['slot'] == FIRST}
    reviewed = {row['freeze_id']: row for row in first_report['matches']}
    formal_ids = {row['match_id'] for row in first_report['formal_kpis']['model']['matches']
                  if row['formal_kpi_eligible'] and row['status'] == 'AVAILABLE'}
    require(first.keys() == reviewed.keys(), 'first review membership differs from archived first replay')
    full = []
    for freeze_id, row in first.items():
        history = reviewed[freeze_id]
        score = None
        if history['qualification']['R']['status'] == 'PASS' and history['settled']:
            result = results[row['match_id']]
            score = f"{result['home_goals']}-{result['away_goals']}"
            require(score == history['actual_score'], f'certified regulation score mismatch: {freeze_id}')
        full.append((row, score))
    low_mid = [pair for pair in full if alert_level(pair[0]['full_high_scoring_alert']) in ('none', 'watch')]
    groups_by_name = {
        'full_batch': full, 'low_mid': low_mid, 'big5': [pair for pair in full if pair[0]['competition'] in BIG5],
    }
    if legacy_membership is not None:
        group_ids = {row['freeze_id'] for row in legacy_membership['members']}
        group = [pair for pair in full if pair[0]['freeze_id'] in group_ids]
        require(len(group_ids) == len(group) == 94 and legacy_membership['data_commit'] == DATA_COMMIT,
                'incorrect subset reported settled in archived reviews')
        groups_by_name['archived_94_selected_by_reported_settlement'] = group
    groups = {}
    for name, group in groups_by_name.items():
        groups[name] = {scope: {arm: paired_metrics(members, arm) for arm in ARMS} for scope, members in (
            ('all', group), ('formal_model_subset', [pair for pair in group if pair[0]['match_id'] in formal_ids]),
        )}
    return {'evidence_class': 'RETROSPECTIVE_PUBLIC_PREDICTION_REPLAY', 'grouping': 'original first prematch freezes',
            'certified_result_rows': sum(score is not None for _, score in full), 'cohorts': groups}


