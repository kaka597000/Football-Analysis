# 当前状态（2026-12-08）

本页统一维护当前入口；运行说明、阶段目标与执行规范以 [README.md](README.md)、[AGENTS.md](AGENTS.md) 与 [项目目标](docs/project-goals.md) 为准。

- **唯一活动预测模型**：`WCPP-SHARP-KERNEL-1`（`runtime/sharp_consensus_kernel.py`），通过默认入口 `runtime/predict_active.py`（支持 `--candidate-data-root` 读取本地历史归档凭证）与编程接口 `runtime/prediction_service.py` 输出精确比分首选 `primary`、主备解耦三选 `top3` / `decoupled_top3`、共识三选 `consensus_top3`、胜平负 `wdl`、四分之一盘严格全赢率方向 `full_win_total`、矩阵哈希及报价溯源（详见[方法说明](docs/sharp-consensus-score-kernel-20261128.md)）。
- **赛事准入放开、别名审核与自动分层**：不再对赛事设置 20 项白名单硬拒绝——只要满足 90 分钟常规时间赛果（`score_basis in (None, 'regulation_90')`）且具备合格赛前双市场报价（1X2 + 同线大小球，截止前 1 小时内、可追溯 HTTPS 来源与 SHA-256）即可预测。球队别名与盘口赛事键按提供方、赛事与审核生效时间核验（详见[球队别名与赛事映射](docs/market-alias-reviews.md)）。`configs/analysis-scope.json` 的 20 项赛事保留为优先范围标注清单（全部 `active_route_gap: false`），并在每场输出中自动附加复盘分桶标签：
  - `in_primary_scope`：是否属于 `configs/analysis-scope.json` 的 20 项优先赛事。
  - `calibration_domain`：`in_domain_big5`（五大联赛 `eng.1/esp.1/ger.1/ita.1/fra.1`）或 `ood_transfer`（其余赛事）。
  - `market_quality_tier`：`tier1_sharp_consensus`（命中至少 2 家尖端机构 `pinnacle / betfair exchange / betfair / bet365` 且主盘 1X2 过圆 ≤ `1.05`）或 `tier2_standard`（通过基础报价校验但不满足 Tier 1 条件，照常输出但在复盘中单独分桶），同步记录 `h2h_overround` 与 `sharp_book_count`。
- **多机构 Tier 1 报价透传与只读预警（`WCPP-MATCH-ALERTS-2`）**：
  - `runtime/automation/market_bridge.py`（`attach_market_bundle()` / 兼容 `attach_total_quote()`）将截止前 1 小时内全部合格同场 1X2 与同线 totals 报价透传至 `fixture['market_snapshots']`，并保留单次采集回执时钟供漂移核验；配合 `market_snapshot.py`（`regions=eu,uk`、1 小时窗口）与 `infer_market_snapshot.py`（支持尖端机构及 `h2h,totals`）打通多机构 Tier 1 共识，同时按单家机构隔离过期报价。
  - `runtime/research/match_alerts.py`（`WCPP-MATCH-ALERTS-2`，严格只读，`prediction_modified: false`）包含大比分预警（按总球 `total_goal_dimension`、打穿 `blowout_dimension`、赔率走势 `odds_movement_dimension` 三维评估）与校准后的冷门预警（五大联赛常规赛采用 `big5_regular_v2`，其余沿用 `legacy_v1`），并同场冻结 `alert_aware_top3` 影子三选对照 `match_alerts.shadow_top3_arms`（详见[冷门预警与三选旁路](docs/phase1-upset-alert-shadow.md)）。
- **六臂多特征旁路实验（PR #152）**：现役模型在赛前冻结时同步将六个只读对照臂（`A_baseline`、`B_c2b_primary`、`C_TT` 球队进球盘、`C_AH` 非冗余让球盘、`C_Elo` 赛前 Elo、`D_top3_concentrated`）写入 `payload.candidate_arms`，不改动现役签发值；复盘按真实前向同场配对的净增 `gained - lost` 评估晋级资格（详见[六臂多特征实验](docs/multi-arm-feature-shadow-20261207.md)）。
- **双轨正式复盘账本与分桶复盘（PR #150 / #153）**：`runtime/single_model_review.py` 与 `scripts/archive_and_review.py` 按报价 `Q`、赛前冻结 `F`、首次实际展示 `D` 与 90 分钟赛果 `R` 分别维护模型正式账本（`formal_kpis.model`，`Q&F&R` 结算首次合格冻结）与发布正式账本（`formal_kpis.publication`，`Q&F&R&D` 结算首次实际展示），同步输出四指标（`Top1 / Top3 / WDL / 大小球 win/(total-push)` 含五类明细）、精选三场完整批次账本（`selected_three_ledger.py`）、四分之一盘改边对照及全部旁路配对诊断，严禁混算稀释（详见[双轨正式账本](docs/phase1-review-ledgers.md)）。
- **历史回溯快照**：清理前的所有旧版模型（`v2`–`v7`、`continental`、`aus_expert`、`nations_league`、`jleague_cup`、`emperor_cup`、`upset*`、`optimization*`、旧双模型路由与已关闭研究候选）完整保留在本地回溯标签 `archive/pre-single-model-cleanup`；如需回放历史双模型冻结记录，请检出该归档标签。

[README 与快速开始](README.md) · [执行规范](AGENTS.md) · [模型与代码用途](models/README.md) · [架构](ARCHITECTURE.md) · [模块与单一模型清单](configs/module-portfolio.json)
