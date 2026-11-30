# 当前状态（2026-11-30）

本页统一维护当前入口；项目目标和执行规范分别以 [project-goals.json](project-goals.json)、[AGENTS.md](AGENTS.md) 为准。

- **唯一活动预测模型**：`WCPP-SHARP-KERNEL-1`（`runtime/sharp_consensus_kernel.py`），通过默认入口 `runtime/predict_active.py` 与编程接口 `runtime/prediction_service.py` 直接输出精确比分首选 `primary`、主备解耦三选 `top3` / `decoupled_top3`、共识三选 `consensus_top3`、胜平负 `wdl`、四分之一盘严格全赢率方向 `full_win_total`、矩阵哈希及报价溯源（详见[方法说明](docs/sharp-consensus-score-kernel-20261128.md)）。
- **赛事准入放开与自动分层**：不再对赛事设置 20 项白名单硬拒绝——只要满足 90 分钟常规时间赛果（`score_basis in (None, 'regulation_90')`）且具备合格赛前双市场报价（1X2 + 同线大小球，截止前 1 小时内、可追溯 HTTPS 来源与 SHA-256）即可预测。`configs/analysis-scope.json` 的 20 项赛事保留为优先范围标注清单（全部 `active_route_gap: false`），并在每场输出中自动附加复盘分桶标签：
  - `in_primary_scope`：是否属于 `configs/analysis-scope.json` 的 20 项优先赛事。
  - `calibration_domain`：`in_domain_big5`（五大联赛 `eng.1/esp.1/ger.1/ita.1/fra.1`）或 `ood_transfer`（其余赛事）。
  - `market_quality_tier`：`tier1_sharp_consensus`（命中至少 2 家尖端机构 `pinnacle / betfair exchange / betfair / bet365` 且主盘 1X2 过圆 ≤ `1.05`）或 `tier2_standard`（通过基础报价校验但不满足 Tier 1 条件，照常输出但在复盘中单独分桶），同步记录 `h2h_overround` 与 `sharp_book_count`。
- **多机构 Tier 1 报价透传与只读预警**：
  - `runtime/automation/market_bridge.py`（`attach_market_bundle()` / 兼容 `attach_total_quote()`）将截止前 1 小时内全部合格同场 1X2 与同线 totals 报价透传至 `fixture['market_snapshots']`，配合 `market_snapshot.py`（`regions=eu,uk`、1 小时窗口）与 `infer_market_snapshot.py`（支持尖端机构及 `h2h,totals`）打通多机构 Tier 1 共识，同时按单家机构隔离过期报价。
  - `runtime/research/match_alerts.py`（`WCPP-MATCH-ALERTS-1`，严格只读）的大比分预警将 `HIGH_TOTAL_MASS` 与 `HIGH_LINE_OVER_FAVORED` 合并计为同一总球维度（`total_goal_dimension`），仅在强总球或与打穿/赔率走势维度跨维度共振时升级为 `high`。
- **单模型冻结校验与分桶复盘**：`runtime/single_model_review.py` 与 `runtime/research/score_distribution_audit.py` 原生支持 `WCPP-SHARP-KERNEL-1` 冻结回读、精选校验与 90 分钟终场四指标（`Top1 / Top3 / WDL / 大小球 win/(total-push)` 含五类明细）分桶复盘，严禁混算稀释。
- **历史回溯快照**：清理前的所有旧版模型（`v2`–`v7`、`continental`、`aus_expert`、`nations_league`、`jleague_cup`、`emperor_cup`、`upset*`、`optimization*`、旧双模型路由与已关闭研究候选）完整保留在本地回溯标签 `archive/pre-single-model-cleanup`；如需回放历史双模型冻结记录，请检出该归档标签。

[模型与代码用途](models/README.md) · [架构](ARCHITECTURE.md) · [运行与验证](OPERATIONS.md) · [模块与单一模型清单](configs/module-portfolio.json)
