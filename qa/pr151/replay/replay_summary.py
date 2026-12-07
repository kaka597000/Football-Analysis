"""Compare fresh public outputs and independently check formal score arithmetic."""

from collections import Counter, defaultdict
from decimal import Decimal
import gzip

from compare_replay import (
    ARMS, compare_clis, compare_predictions, digest, retrospective, same, stable_report,
)
from replay_predictions import DATA_COMMIT, FREEZE_ROOT, instant, read_json, require, sha256, write_json
from replay_review_clis import ENTRIES


POLICIES = ('first', 'latest')
MODES = ('batch', 'top3')
SOURCES = ('baseline', 'parent', 'head')
DIAGNOSTIC_FIELDS = ('team_goal_analysis', 'score_distribution_audit', 'market_movement', 'match_alerts')
ALERT_FIELDS = ('high_scoring_alert', 'upset_alert', 'shadow_top3_arms')
METRICS = {'top1': 'exact_primary_hit', 'top3': 'top3_hit', 'wdl': 'wdl_hit'}
TOTALS = ('win', 'half_win', 'push', 'half_loss', 'loss')


def verify_receipts(out, archive, sources, proof):
    runs = {label: out / 'runs' / label for label in SOURCES}
    predictions = {}
    for label, path in runs.items():
        receipt = read_json(path / 'prediction-command.json')
        raw_prediction_path = path / 'predictions.json.gz'
        forecast = read_json(raw_prediction_path)
        commit = sources[label]
        require(receipt['source_commit'] == forecast['source_commit'] == commit
                and receipt['exit_code'] == 0 and forecast['data_commit'] == DATA_COMMIT
                and receipt['predictions_gzip_sha256'] == sha256(raw_prediction_path.read_bytes()),
                f'prediction receipt or commit mismatch: {label}')
        require(forecast['public_prediction_calls'] == len(forecast['predictions']) == 127
                and forecast['prediction_execution_receipts'].keys() == proof['fixture_clocks'].keys(),
                f'fresh source replay did not cover every freeze: {label}')
        for freeze_id, call in forecast['prediction_execution_receipts'].items():
            require(call['source_identity'] == {'commit': commit, 'status': 'GIT_IDENTIFIED', 'worktree_dirty': False}
                    and call['fixture_sha256'] == proof['fixture_clocks'][freeze_id]['fixture_sha256'],
                    f'prediction used the wrong source or fixture: {label}/{freeze_id}')
        overall_calls = read_json(path / 'cli/review-run.json')
        require(overall_calls['public_cli_calls'] == 8 and overall_calls['source_commit'] == commit
                and overall_calls['snapshot_file_hashes_sha256'] == proof['snapshot_file_hashes_sha256']
                and overall_calls['result_input_sha256'] == proof['results_for_review_sha256'],
                f'review inputs differ from the restored archive: {label}')
        for mode in MODES:
            for policy in POLICIES:
                for entry, command in ENTRIES.items():
                    prefix = path / 'cli' / f'{mode}-{policy}-{entry}'
                    command_receipt = read_json(prefix.with_suffix('.receipt.json'))
                    argv = command_receipt['argv']
                    require(command_receipt['exit_code'] == 0 and tuple(argv[2:2 + len(command)]) == command
                            and argv[argv.index('--mode') + 1] == mode
                            and argv[argv.index('--revision-policy') + 1] == policy
                            and argv[argv.index('--freeze-root') + 1] == str(archive / 'snapshot' / FREEZE_ROOT)
                            and argv[argv.index('--results') + 1] == str(archive / 'results-for-review.json')
                            and '--fetch-espn' not in argv and '--archive-data-repo' not in argv,
                            f'actual review run differs from head public inputs: {prefix.name}')
                    require(command_receipt['json_sha256'] == sha256(gzip.decompress(prefix.with_suffix('.json.gz').read_bytes()))
                            and command_receipt['markdown_sha256'] == sha256(prefix.with_suffix('.md').read_bytes()),
                            f'review output differs from its actual command receipt: {prefix.name}')
        predictions[label] = forecast
    return runs, predictions


def forecast_inventory(outputs):
    groups = {}
    for label, replay in outputs.items():
        statuses = Counter(row['status'] for row in replay['predictions'].values())
        matrices = [row['matrix'] for row in replay['predictions'].values() if row['matrix'] is not None]
        shape = Counter(f'{len(matrix)}x{len(matrix[0])}' for matrix in matrices)
        groups[label] = {
            'status_counts': dict(statuses), 'matrix_count': len(matrices), 'matrix_dimensions': dict(shape),
            'matrix_cell_count': sum(sum(map(len, matrix)) for matrix in matrices),
            'first_status_counts': dict(Counter(row['status'] for freeze_id, row in replay['predictions'].items()
                                          if replay['freeze_metadata'][freeze_id]['slot'] == 'FIRST_PREMATCH')),
            'revision_status_counts': dict(Counter(row['status'] for freeze_id, row in replay['predictions'].items()
                                             if replay['freeze_metadata'][freeze_id]['slot'] != 'FIRST_PREMATCH')),
        }
    return groups


def compare_v2(parent, head):
    exact = Counter()
    rows = []
    for freeze_id, before in parent['predictions'].items():
        after = head['predictions'][freeze_id]
        full_equal = same(before, after)
        exact['entire_stable_payload'] += full_equal
        fields = {}
        paths = [(name,) for name in DIAGNOSTIC_FIELDS] + [('match_alerts', name) for name in ALERT_FIELDS]
        for path in paths:
            left, right = before[path[0]], after[path[0]]
            if len(path) == 2:
                left, right = left[path[1]], right[path[1]]
            field = '.'.join(path)
            old_hash, new_hash = digest(left), digest(right)
            equal = old_hash == new_hash
            exact[field] += equal
            fields[field] = {'parent_sha256': old_hash, 'head_sha256': new_hash, 'exact': equal}
        rows.append({'freeze_id': freeze_id, 'match_id': head['freeze_metadata'][freeze_id]['match_id'],
                     'full_payload_exact': full_equal, 'diagnostic_fields': fields,
                     'parent_matrix_sha256': before['matrix_hash'], 'head_matrix_sha256': after['matrix_hash']})
    thresholds_equal = same(parent['upset_threshold_profiles'], head['upset_threshold_profiles'])
    return {'exact_counts': dict(exact), 'fixtures': len(rows), 'threshold_profiles_identical': thresholds_equal,
            'threshold_profiles': head['upset_threshold_profiles'],
            'full_payload_mismatch_freezes': [row['freeze_id'] for row in rows if not row['full_payload_exact']]}, rows


def by_freeze(predictions, head_alerts, diagnostics):
    v2_by_id = {row['freeze_id']: row for row in diagnostics}
    rows = []
    for row in sorted(head_alerts, key=lambda fixture: (fixture['recorded_at'], fixture['freeze_id'])):
        freeze_id = row['freeze_id']
        status_and_matrix = {}
        for label, output in predictions.items():
            prediction = output['predictions'][freeze_id]
            matrix = prediction['matrix']
            status_and_matrix[label] = {
                'status': prediction['status'], 'matrix_sha256': prediction['matrix_hash'],
                'matrix_dimensions': [len(matrix), len(matrix[0])] if matrix else None,
                'high_scoring_alert_sha256': digest(prediction['match_alerts']['high_scoring_alert']),
            }
        comparison = v2_by_id[freeze_id]
        rows.append({
            **{key: row[key] for key in ('freeze_id', 'match_id', 'competition', 'home', 'away', 'revision', 'slot',
                                         'record_sha256', 'fixture_sha256', 'reused_fixture_cutoff_at', 'recorded_at',
                                         'kickoff_at', 'primary', 'top3', 'decoupled_top3', 'wdl', 'wdl_probabilities',
                                         'full_win_total', 'full_high_scoring_alert')},
            'status_and_matrix': status_and_matrix,
            'baseline_to_head_protected_payload_exact': row['protected_payload_canonical_exact'],
            'parent_to_head_full_payload_exact': comparison['full_payload_exact'],
            'parent_to_head_diagnostics': {field: detail['exact'] for field, detail in comparison['diagnostic_fields'].items()},
            'head_upset_level': row['v2']['upset_alert']['level'],
            'head_upset_signals': row['v2']['upset_alert']['triggered_signals'],
            'head_shadow_top3_arms': row['v2']['shadow_top3_arms'],
        })
    return rows


def compare_review_reports(runs, outputs):
    baseline_cli, parent_cli, head_cli = [runs[label] / 'cli' for label in SOURCES]
    base_parent, parent_views = compare_clis(baseline_cli, parent_cli, outputs['baseline'], outputs['parent'])
    base_head, head_views = compare_clis(baseline_cli, head_cli, outputs['baseline'], outputs['head'])
    parent_head = {}
    for name in base_head:
        left = stable_report(read_json(parent_cli / f'{name}.json.gz'))
        right = stable_report(read_json(head_cli / f'{name}.json.gz'))
        parent_head[name] = {'canonical_exact': same(left, right), 'rows': len(right['matches']),
                               'parent_sha256': digest(left), 'head_sha256': digest(right)}
    base_views = {f'{mode}-{policy}': read_json(baseline_cli / f'{mode}-{policy}-single_model_review.json.gz')
                  for mode in MODES for policy in POLICIES}
    return {'baseline_to_parent_existing_fields': base_parent,
            'baseline_to_head_existing_fields': base_head, 'parent_to_head_complete_reports': parent_head}, {
        'baseline': base_views, 'parent': parent_views, 'head': head_views,
    }


def archived_views(archive, reports):
    indexed = {label: {p: {row['freeze_id']: row for row in views[f'batch-{p}']['matches']} for p in POLICIES}
               for label, views in reports.items()}
    originals = {}
    claims = defaultdict(list)
    for path in sorted((archive / 'snapshot/forecasts/reviews').glob('*.json')):
        historical = read_json(path)
        rows = []
        for original in historical['matches']:
            freeze_id = original['freeze_id']
            matching_policy = next((p for p in POLICIES if freeze_id in indexed['baseline'][p]), None)
            require(matching_policy is not None, f'original review row absent from both public batch views: {freeze_id}')
            projected = {label: indexed[label][matching_policy][freeze_id] for label in SOURCES}
            for entry in projected.values():
                require(entry['match_id'] == original['match_id']
                        and instant(entry['recorded_at']) == instant(original['recorded_at']),
                        f'original review member differs from restored freeze: {freeze_id}')
            claims[freeze_id].append({'report': path.name, 'settled': original['settled']})
            hashes = {label: digest(entry) for label, entry in projected.items()}
            rows.append({'freeze_id': freeze_id, 'match_id': original['match_id'],
                         'record_sha256': projected['head']['record_sha256'], 'revision': projected['head']['revision'],
                         'public_batch_policy': matching_policy, 'fresh_row_sha256': hashes,
                         'all_three_exact': len(set(hashes.values())) == 1})
        originals[path.name] = {'original_json_sha256': sha256(path.read_bytes()),
                                'original_markdown_sha256': sha256(path.with_suffix('.md').read_bytes()), 'rows': rows}
    row_count = sum(len(view['rows']) for view in originals.values())
    require(len(originals) == 15 and row_count == 138, 'wrong original archived review membership')
    return {'method': 'project original exact freeze IDs from fresh public first/latest batch reports',
            'view_count': len(originals), 'rows': row_count,
            'exact_rows': sum(row['all_three_exact'] for view in originals.values() for row in view['rows']),
            'views': originals}, claims


def legacy_membership(archive, claims):
    forecasts = archive / 'snapshot/forecasts'
    records = {record['freeze_id']: record for path in (forecasts / 'issued-analyses').glob('*/*.json')
               if (record := read_json(path))}
    first_ids = {freeze_id for freeze_id, row in records.items() if row['evaluation_slot'] == 'FIRST_PREMATCH'}
    listed = Counter()
    membership = []
    for manifest in sorted((forecasts / 'slates').glob('*.json')):
        value = read_json(manifest)
        rows = value['matches'] if isinstance(value, dict) else value
        for row in rows:
            freeze_id = row['freeze_id']
            original = records[freeze_id]
            record_sha = original['record_sha256']
            require(original['match_id'] == row['match_id'] and freeze_id in first_ids
                    and row.get('freeze_sha', record_sha[:16]) == record_sha[:16]
                    and row.get('freeze_sha256', record_sha) == record_sha, f'slate member changed: {manifest.name}')
            listed[freeze_id] += 1
            if manifest.name == '2026-12-07-mls.json' or original['payload']['status'] != 'AVAILABLE':
                continue
            states = {item['settled'] for item in claims[freeze_id]}
            require(len(states) == 1, f'legacy archive settlement claim is missing or equivocal: {freeze_id}')
            if states == {True}:
                membership.append({'freeze_id': freeze_id, 'match_id': row['match_id'], 'record_sha256': record_sha,
                                   'high_scoring_alert_level': original['payload']['match_alerts']['high_scoring_alert']['level'],
                                   'archive_review_claims': claims[freeze_id]})
    high_scoring = Counter(row['high_scoring_alert_level'] for row in membership)
    require(listed == Counter(first_ids) and len(membership) == 94
            and high_scoring == {'high': 30, 'watch': 17, 'none': 47}, 'original first slate coverage differs')
    return {'data_commit': DATA_COMMIT, 'members': membership, 'original_reported_settled': len(membership),
            'frozen_high_scoring_levels': dict(high_scoring)}


def settle_total(goals, line, direction):
    quarters = Decimal(str(line)) * 4
    require(quarters == quarters.to_integral_value() and direction in ('over', 'under'), 'invalid official total')
    quarters = int(quarters)
    legs = (quarters - 1, quarters + 1) if quarters % 2 else (quarters, quarters)
    changes = [(4 * goals - leg) * (1 if direction == 'over' else -1) for leg in legs]
    full_and_half = sum((change > 0) - (change < 0) for change in changes)
    return TOTALS[2 - full_and_half]


def verify_formal_report(report, results):
    output = {}
    for label, ledger in report['formal_kpis'].items():
        counts = {dim: dict.fromkeys(('PASS', 'FAIL', 'PENDING', 'UNKNOWN'), 0) for dim in ('Q', 'F', 'D', 'R')}
        hits, evaluated, asian = Counter(), Counter(), Counter()
        formal_count = 0
        for row in ledger['matches']:
            dimensions = {dim: row['qualification'][dim]['status'] for dim in counts}
            for dim, status in dimensions.items():
                counts[dim][status] += 1
            eligible = all(dimensions[key] == 'PASS' for key in ledger['criteria'])
            require(row['formal_kpi_eligible'] == eligible, 'formal eligibility differs from qualification dimensions')
            formal_count += eligible
            if dimensions['R'] == 'PASS':
                result = results[row['match_id']]
                home, away = result['home_goals'], result['away_goals']
                actual = f'{home}-{away}'
                actual_wdl = 'home' if home > away else ('away' if away > home else 'draw')
                require(row['settled'] and row['actual_score'] == actual and row['actual_wdl'] == actual_wdl,
                        f'ledger certified a different 90-minute score: {row["match_id"]}')
            if not eligible or row['status'] != 'AVAILABLE':
                continue
            calculated = {'top1': row['predicted_primary'] == actual if row['predicted_primary'] else None,
                          'top3': actual in row['predicted_top3'] if row['predicted_top3'] else None,
                          'wdl': row['predicted_wdl'] == actual_wdl if row['predicted_wdl'] else None}
            for metric, hit in calculated.items():
                require(row[METRICS[metric]] == hit, f'formal {metric} does not match original actual score')
                evaluated[metric] += hit is not None
                hits[metric] += hit is True
            line, direction = row['predicted_total_line'], row['predicted_total_direction']
            if line is not None and direction and not row.get('total_exclusion_reason'):
                asian_total = settle_total(home + away, line, direction)
                require(row['asian_total_outcome'] == asian_total, 'formal total differs from independent exact settlement')
                asian[asian_total] += 1
        summary = ledger['overall']
        require(ledger['dimension_counts'] == counts and summary['eligible_count'] == formal_count,
                f'formal counts differ from the public {label} report')
        for metric in METRICS:
            require(summary[f'{metric}_hits'] == hits[metric] and summary[f'{metric}_evaluated_count'] == evaluated[metric],
                    f'formal {metric} aggregate differs from the public {label} report')
        for outcome in TOTALS:
            require(summary['asian_total'][outcome] == asian[outcome], f'formal total counts disagree: {outcome}')
        require(summary['asian_total']['non_push_count'] == sum(asian.values()) - asian['push'], 'formal total denominator differs')
        output[label] = {'criteria': ledger['criteria'], 'qualification_counts': counts,
                         'formal_eligible_count': formal_count, 'metrics': summary,
                         'independent_checks_passed': True}
    return output


def summarize(out, archive, sources, proof):
    runs, predictions = verify_receipts(out, archive, sources, proof)
    baseline_parent, parent_alerts = compare_predictions(predictions['baseline'], predictions['parent'])
    baseline_head, head_alerts = compare_predictions(predictions['baseline'], predictions['head'])
    v2_comparison, v2_rows = compare_v2(predictions['parent'], predictions['head'])
    review_comparison, reports = compare_review_reports(runs, predictions)
    historical, claims = archived_views(archive, reports)
    membership = legacy_membership(archive, claims)
    result_path = archive / 'results-for-review.json'
    results = {row['match_id']: row for row in read_json(result_path)}
    head_report = reports['head']['batch-first']
    ledgers = {label: {view: verify_formal_report(report, results) for view, report in views.items()}
               for label, views in reports.items()}
    retro_parent = retrospective(parent_alerts, reports['parent']['batch-first'], result_path, membership)
    retro_head = retrospective(head_alerts, head_report, result_path, membership)
    write_json(out / 'archive-review-views.json', historical)
    write_json(out / 'legacy-94-membership.json', membership)
    write_json(out / 'head-alert-rows.json.gz', head_alerts)
    write_json(out / 'v2-diagnostic-rows.json.gz', v2_rows)
    write_json(out / 'by-freeze.json', by_freeze(predictions, head_alerts, v2_rows))

    protected_exact = all(comparison['conserved_public_payloads'] == 127
                          and comparison['available_matrices_exact'] == 100 and comparison['matrix_cells_exact'] == 44100
                          and comparison['abstentions_exact'] == 27 and not comparison['unexpected_prediction_differences']
                          for comparison in (baseline_parent, baseline_head))
    review_exact = all(case['canonical_exact'] for case in review_comparison['parent_to_head_complete_reports'].values())
    all_ledgers_exact = same(ledgers['baseline'], ledgers['parent']) and same(ledgers['parent'], ledgers['head'])
    historical_exact = historical['exact_rows'] == historical['rows'] == 138
    alert_exact = same(baseline_parent['alert_and_arm_rates'], baseline_head['alert_and_arm_rates'])
    retrospective_exact = same(retro_parent, retro_head)
    status = 'PASS' if all((protected_exact, v2_comparison['exact_counts']['entire_stable_payload'] == 127,
                           v2_comparison['threshold_profiles_identical'], review_exact, all_ledgers_exact,
                           historical_exact, alert_exact, retrospective_exact)) else 'FAIL'
    arms = head_report['market_diagnostics']['shadow_top3_arms']
    return {
        'status': status, 'sources': sources, 'data_commit': DATA_COMMIT,
        'input_verification': {key: value for key, value in proof.items() if key != 'fixture_clocks'},
        'execution': {
            'predictions_computed_in_this_run': True, 'prior_outputs_used': False,
            'prediction_calls': {**{label: item['public_prediction_calls'] for label, item in predictions.items()}, 'total': 381},
            'review_cli_calls': {**dict.fromkeys(SOURCES, 8), 'total': 24}, 'runtime_versions': predictions['head']['runtime_versions'],
        },
        'prediction_comparison': {'status_matrix_coverage': forecast_inventory(predictions),
                                  'baseline_to_parent': baseline_parent, 'baseline_to_head': baseline_head,
                                  'parent_to_head_v2': v2_comparison, 'protected_payloads_exact': protected_exact},
        'review_comparison': {**review_comparison, 'formal_ledgers_all_versions_exact': all_ledgers_exact,
                              'original_views': {key: value for key, value in historical.items() if key != 'views'}},
        'formal_ledgers': ledgers,
        'historical_frozen_arms': {'version': arms['version'], 'cohorts': arms['cohorts'],
                                  'paired_counts': {cohort: {arm: value['all'][arm]['paired_count'] for arm in ARMS}
                                                    for cohort, value in arms['cohorts'].items()}},
        'retrospective_replay': retro_head, 'retrospective_replay_identical_to_parent': retrospective_exact,
    }
