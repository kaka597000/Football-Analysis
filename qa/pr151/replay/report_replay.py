"""Write a small machine summary and an audit report that renders in GitHub."""

from replay_predictions import write_json


def compact_formal(ledger):
    metrics = ledger['metrics']
    asian = metrics['asian_total']
    return {
        'population': metrics['total_batch_count'], 'eligibility': ledger['qualification_counts'],
        'formal_eligible_count': ledger['formal_eligible_count'],
        **{name: {'hits': metrics[f'{name}_hits'], 'evaluated': metrics[f'{name}_evaluated_count']}
           for name in ('top1', 'top3', 'wdl')},
        'asian_total': {key: asian[key] for key in ('win', 'half_win', 'push', 'half_loss', 'loss', 'non_push_count')},
    }


def compact(report):
    comparison = report['prediction_comparison']
    baseline_head = comparison['baseline_to_head']
    review = report['review_comparison']
    sources = report['sources']
    coverage = comparison['status_matrix_coverage']
    frozen_full = report['historical_frozen_arms']['cohorts']
    retro = report['retrospective_replay']['cohorts']
    return {
        'status': report['status'], 'sources': sources, 'data_commit': report['data_commit'],
        'input_verification': report['input_verification'], 'execution': report['execution'],
        'core': {
            'baseline_head_protected_payloads_exact': baseline_head['conserved_public_payloads'],
            'baseline_parent_protected_payloads_exact': comparison['baseline_to_parent']['conserved_public_payloads'],
            'protected_field_comparisons': baseline_head['canonical_fields_compared'],
            'full_hs_objects_exact': baseline_head['full_high_scoring_alert_objects_exact'],
            'available_matrices_exact': baseline_head['available_matrices_exact'],
            'matrix_cells_exact': baseline_head['matrix_cells_exact'],
            'abstentions_exact': baseline_head['abstentions_exact'],
            'parent_head_exact_counts': comparison['parent_to_head_v2']['exact_counts'],
            'parent_head_thresholds_exact': comparison['parent_to_head_v2']['threshold_profiles_identical'],
            'status_matrix_coverage': coverage,
            'head_verified_drift_pairs': baseline_head['alert_and_arm_rates']['all_revisions_all_competitions']['v2']
                                         ['verified_favorite_drift_pair_count'],
        },
        'review': {
            'parent_head_reports_exact': sum(case['canonical_exact']
                                            for case in review['parent_to_head_complete_reports'].values()),
            'baseline_head_existing_reports_exact': len(review['baseline_to_head_existing_fields']),
            'formal_ledgers_all_versions_exact': review['formal_ledgers_all_versions_exact'],
            'original_views': review['original_views'],
        },
        'formal_ledgers': {label: compact_formal(ledger) for label, ledger in report['formal_ledgers']['head']['batch-first'].items()},
        'historical_frozen_arms': {
            cohort: {name: {key: values['all'][name][key] for key in ('cohort_count', 'paired_count', 'arm_rate', 'net_hits')}
                     for name in values['all']}
            for cohort, values in frozen_full.items()
        },
        'retrospective_replay': {
            cohort: {name: {key: stats[key] for key in ('scope_count', 'paired_count', 'baseline_hits', 'arm_hits',
                                                       'gained_count', 'lost_count', 'net_hits')}
                     for name, stats in retro[cohort]['all'].items()}
            for cohort in ('full_batch', 'low_mid')
        },
    }


def markdown(summary):
    core, review = summary['core'], summary['review']
    inputs, execution = summary['input_verification'], summary['execution']
    ledgers = summary['formal_ledgers']
    historical = summary['historical_frozen_arms']
    retro = summary['retrospective_replay']
    lines = [
        '# PR #151 固定归档重放', '',
        f"结果 **{summary['status']}**。三版现场计算 {execution['prediction_calls']['total']} 份预测，"
        f"运行 {execution['review_cli_calls']['total']} 次公开复盘。", '',
        '| 对象 | 提交 |', '| --- | --- |',
        *(f"| {label} | `{summary['sources'][key]}` |" for key, label in (
            ('baseline', '基线'), ('parent', '本轮父提交'), ('head', '本轮修复头'))),
        f"| 数据 | `{summary['data_commit']}` |", '',
        f"{inputs['pinned_git_blob_and_sha256_match_count']} 份原件通过 Git 对象和 SHA-256 校验。"
        f"复验 {inputs['prematch_fixture_count']} 个冻结时钟，并从原始响应再认证 {inputs['verified_regulation_finals']} 份 90 分钟赛果。", '',
        '## 对照结果', '', '| 检查 | 一致数 |', '| --- | ---: |',
        f"| 基线到修复的受保护预测 | {core['baseline_head_protected_payloads_exact']}/127 |",
        f"| 完整比分矩阵与格子 | {core['available_matrices_exact']}/100 张，{core['matrix_cells_exact']:,}/44,100 格 |",
        f"| 弃权与完整大比分预警 | {core['abstentions_exact']}/27，{core['full_hs_objects_exact']}/127 |",
        f"| 父提交到修复的完整稳定载荷 | {core['parent_head_exact_counts']['entire_stable_payload']}/127 |",
        f"| 父提交到修复的 V2 冷门与影子方案 | {core['parent_head_exact_counts']['match_alerts.upset_alert']}/127，"
        f"{core['parent_head_exact_counts']['match_alerts.shadow_top3_arms']}/127 |",
        f"| 父提交到修复的完整公开复盘报告 | {review['parent_head_reports_exact']}/8 |",
        f"| {review['original_views']['view_count']} 个归档视图按冻结 ID 对照 | {review['original_views']['exact_rows']}/{review['original_views']['rows']} 行 |",
        '', '## 正式账本与影子覆盖', '',
        '| 首版账本 | 第一比分 | 三选 | 胜平负 | 大小球全赢／非走盘 |', '| --- | ---: | ---: | ---: | ---: |',
    ]
    for key, label in (('model', '模型正式'), ('publication', '实际发布')):
        ledger = ledgers[key]
        cells = [f"{ledger[metric]['hits']}/{ledger[metric]['evaluated']}" for metric in ('top1', 'top3', 'wdl')]
        asian = ledger['asian_total']
        lines.append(f"| {label} | {' | '.join(cells)} | {asian['win']}/{asian['non_push_count']} |")
    hedge_key = 'upset_hedge_top3'
    full, low = (historical[group][hedge_key] for group in ('full_batch', 'low_mid'))
    replay = retro['full_batch'][hedge_key]
    lines.extend(['',
                  f"原实盘冻结的影子配对覆盖为全批 {full['paired_count']}/{full['cohort_count']}、"
                  f"HS 低中组 {low['paired_count']}/{low['cohort_count']}。固定历史具备独立时钟证据的漂移对为 {core['head_verified_drift_pairs']}。", '',
                  f"历史重放形成 {replay['paired_count']} 对。D1 命中 {replay['baseline_hits']} 次，"
                  f"冷门对冲命中 {replay['arm_hits']} 次，多样化命中 {retro['full_batch']['diversified_top3']['arm_hits']} 次。", '',
                  '比较归一生成时钟及执行路径，源码身份逐份校验。原归档视图由本次公开首版及最新版报告按原冻结 ID 对照。', ''])
    return '\n'.join(lines)


def publish_markdown(out, content, github_summary):
    if github_summary is not None:
        with github_summary.open('a', encoding='utf-8') as handle:
            handle.write(content + '\n')
    (out / 'REPLAY.md').write_text(content + '\n', encoding='utf-8')


def write_reports(out, report, github_summary):
    short = compact(report)
    write_json(out / 'comparison.json', report)
    publish_markdown(out, markdown(short), github_summary)
    with (out / 'REPLAY.md').open('a', encoding='utf-8') as handle:
        handle.write('[机器摘要](summary.json) · [逐场结果](by-freeze.json) · [完整对照](comparison.json) · '
                     '[归档视图](archive-review-views.json)\n')
    write_json(out / 'summary.json', short)


def write_failure_report(out, sources, error, github_summary):
    write_json(out / 'summary.json', {'status': 'FAIL', 'sources': sources, 'failure': str(error)})
    publish_markdown(out, f'# PR #151 固定归档重放\n\n结果 **FAIL**\n\n`{error}`\n', github_summary)
