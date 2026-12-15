---
name: context-wcpp-prematch-freeze
description: 在WCPP项目进行足球赛前分析、单一活动模型 WCPP-SHARP-KERNEL-1 调用、综合判断和发布前冻结时使用。
---

适用于本仓库及其WCPP运行资产的维护者和分析代理。只处理赛前分析；已开场比赛转滚球或复盘流程。权威定义和验收门槛继续由项目文档维护，本技能负责执行顺序。

1. 先读仓库 `AGENTS.md`、运行目录 `AGENTS.md`、[用户核心需求](../../../docs/user-primary-score-requirements.md)、[冻结规则](../../../docs/analysis-freeze-policy.md)和[比分审计](../../../docs/score-distribution-adjustment.md)。使用[项目目标](../../../docs/project-goals.md)中的正式指标，不另行定义Top1或TOP3。
2. 由 6.2 Sol Max 按[API优先采集](../../../docs/api-first-collection.md)收集日常赛前资料，给出赛事/日期/所需字段、共享请求预算和输出目录。疑难任务和其他专门分工按项目驱动模型规则执行。主代理复核赛事代码、成年男子、年代/赛季、阶段/等级/回合、双方ID、场地、开球与90分钟口径。保留原响应、URL、真实查询/报价时点、哈希及缺项。中国体彩及镜像禁访，密钥只读环境。
3. 核验唯一活动模型 `WCPP-SHARP-KERNEL-1`（`runtime/sharp_consensus_kernel.py`、`configs/module-portfolio.json`）与赛事 90 分钟常规时间及双市场报价准入边界，确认球队 ID 命名空间与适用阶段。日职联、日联杯及百年构想联赛不得互换，欧国联按等级和阶段隔离；不满足 90 分钟或双市场报价硬契约时记录明确弃权（`ABSTAIN`），禁止虚构矩阵或替代报价。
4. **赛前初盘留底与冻结挂载规范**：
   - **赛前 18–20 小时初盘留底**：由 GitHub Actions `.github/workflows/early-market-snapshot.yml`（调用 `python -m runtime.automation.collect_early_market`，16–22h 窗口免费预扫 ESPN 后按需采集）自动落盘至数据仓 `market/runs/<YYYYMMDD>-<competition>-early-<HHMMZ>/`，不冻结预测。
   - **赛前 12 小时内分析与冻结**：先 `git pull --ff-only origin main` 同步代码仓与数据仓（确认数据仓 `raw/` 已检出，避免 `C_Elo` 报 `MISSING_ELO_HISTORY`）；对五大联赛及重点关注赛事优先使用 The Odds API 调用 `market_snapshot.py` 采集当刻最新盘口落盘至 `<DATA_REPO>/market/runs/<YYYYMMDD>-<competition>-live-<HHMMZ>`，且**必须附加 `--extra-markets btts,alternate_totals`**（默认省流白名单 ≤10 家机构按 1 region 计费、约 2 credits/场，同步覆盖平博 + 必发）；若首次冻结已达 `tier1_sharp_consensus`，晚间刷新遇 The Odds API `502` 等瞬时故障时直接保留首次 Tier-1，**严禁用 InferSports 刷新降级为 `tier2_standard`**；调用 `runtime.automation.market_bridge.attach_market_bundle(fixture, market_dir="<DATA_REPO>/market/runs", ...)` 传入包含 `-early` 与 `-live` 的上层目录（命中 24 小时窗内合规初盘时自动填充 `source_evidence.alert_history_1x2` 并计算 `favorite_drift_change` 参与冷门预警，无初盘时自动安全降级为 `null` 不阻断冻结）；保留 `candidate_market_captures` 与 **9 臂影子对照**（含 `F_top1_rerank`、`G_top3_matrix_expansion` 及已退役 `B_c2b_primary` / `C_AH` 历史兼容）并同步输出只读精选分层 `match_alerts.selection_focus`；调用 `runtime/predict_active.py` 时**必须附加 `--candidate-data-root <DATA_REPO>`**，冻结完成后直接读回落盘 JSON 并逐场汇报 `F_top1_rerank`、`G_top3_matrix_expansion`、`C_Elo` 的 `status`、`signals_used`（或 `reason`）及 `changed_primary` / `changed_alternates`，出现 `NOT_REQUESTED` 或 `MISSING_ELO_HISTORY` 须立即排查根因、严禁静默跳过。
5. 使用同场同输入运行 `python runtime/predict_active.py FIXTURE.json --out NEW_PREDICTION.json --candidate-data-root <DATA_REPO>`（附加 `--candidate-data-root <DATA_REPO>` 以自动挂载 `score_market_captures`（`btts` / `alternate_totals`）、本地归档市场旁路凭证与 `C_Elo`）。此CLI会写冻结；仅限已经核验的真实未来比赛，软件合成测试不得使用此发布入口。调用失败或弃权时保存错误与单一活动模型 `WCPP-SHARP-KERNEL-1` 不可用（`ABSTAIN`）状态，按冻结规则保留覆盖分母。
6. 分别审查双方进球路径、近期状态/过程、人员、赛制、全赛事负荷及反证，最后核实市场。遵守[市场与阵容规则](../../../docs/market-and-lineup-policy.md)：没有正式首发不自动阻断；重大未解决人员风险保留待定。没有矩阵不编概率，单场射门不改称xG，不能仅把矩阵最大格子改名为综合第一比分。
7. 综合输入封装为 `fixture` 和 `payload`，引用真实单一活动模型 `WCPP-SHARP-KERNEL-1` 冻结回执，保存原文、候选比较、反证、来源、版本、截止和缺项。运行 `python runtime/research/analysis_freeze.py NEW_ANALYSIS.json --stage prematch --track comprehensive`。TOP3使用同模块 `--track top3-selection`，只纳入实际合格记录，不足不凑；名单可以为空。
   欧国联后续综合分析使用 [2026-11-16 修复协议](../../../docs/nations-repair-20261116.md) 的 `WCPP-COMPREHENSIVE-REPAIR-1`，分别保存人工胜平负及实盘大小球理由/反证，不能从点比分推导方向；新刷新和新算法候选尚未晋级。
8. 发布前读回回执并验证哈希，显示冻结ID和北京时间。后续修订追加，不覆盖首次记录。按[版本管理](../../../docs/version-management.md)推送和核验远端；按[存储分工](../../../docs/football-storage-and-skills.md)准备报告副本。冻结不意味着模型晋级。
