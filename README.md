# Football-Analysis · WCPP

面向真实赛前报价的足球预测与可复现冻结系统。仓库已统一收敛为单一活动模型 **`WCPP-SHARP-KERNEL-1`**，不再维护旧版双模型路由与多引擎注册表；对任意满足 90 分钟常规时间赛果且具备合格赛前双市场报价的赛事开放预测，并自动输出盘口质量分层与赛事域标签，保证复盘统计不被稀释。

[当前状态](CURRENT_STATE.md) · [系统架构](ARCHITECTURE.md) · [模块与代码用途](models/README.md) · [核心算法说明](docs/sharp-consensus-score-kernel-20261128.md) · [模块清单](configs/module-portfolio.json) · [执行规范](AGENTS.md)

[球队别名审核与盘口赛事键](docs/market-alias-reviews.md) · [双轨正式 KPI 与精选账本](docs/phase1-review-ledgers.md) · [冷门预警与三选旁路](docs/phase1-upset-alert-shadow.md) · [多臂候选影子实验](docs/multi-arm-feature-shadow-20261207.md)

---

## 核心模型：`WCPP-SHARP-KERNEL-1`

模型实现位于 [`runtime/sharp_consensus_kernel.py`](runtime/sharp_consensus_kernel.py)，纯 `numpy` + `scipy` 实现，无重型 ML 框架依赖：

1. **多机构 Power-Devig 尖端共识（`C1`）**：通过幂次去水 $\sum_i o_i^{-k} = 1$ 消除传统比例去水的冷门/平局抽水偏差（Favorite-Longshot Bias），按固定尖端权重汇总已验证机构概率（`Pinnacle 0.40`、`Betfair / Betfair Exchange 0.20`、`Bet365 0.20`、其余已验证机构均值 `0.20`）。
2. **保边际结构化比分核（`C2b`）与主备解耦（`D1`）**：在精确 I-Projection 投影到市场 `(WDL, Asian Total)` **之前**施加 8 参数对称结构化比分先验，确保胜平负与大小球边际零偏移；第一首选比分（`primary`）取 `C1` 最大概率格，两项互异备选比分取 `C2b` 除首选外的最高两格，组成 `top3` / `decoupled_top3`。
3. **亚盘大小球期望净胜选边（`selected_direction`）**：针对 `.25 / .75` 四分之一盘与整数盘口，当前前向预测按期望净胜结算法（`direction_objective: 'legacy_net_balance'`，第一目标 $\mathbb{E}[\text{win} + 0.5\cdot\text{half\_win} - 0.5\cdot\text{half\_loss} - \text{loss}]$，`1e-12` 平手比严格全赢率）签发 `selected_direction`，同时保留 `strict_full_win_direction`、`legacy_net_direction` 与非对称反转标记（`quarter_line_asymmetry_flip`）供历史回放与双规则对照审计。

> **历史时间外开发诊断摘要（4,004 场历史增益数字待重算复核）**（`2019/20–2023/24` 拟合 `8,955` 场，`2024/25–2026/27` 合计 `4,004` 场时间外检验）：相对单机构比例去水基线 `B0`，原开发文档记录 `WCPP-SHARP-KERNEL-1` 在三季合计上取得首选 `+7`（`536/4,004`，**待重算**）、三选 `+38`（`1,371/4,004`，**待重算**）、大小球全赢 `+8`（`2,381/4,004`，**待重算**）；在 `86` 场真实报价时点认证样本的 `47` 场非走盘四分之一盘中，严格全赢率由旧方向 `55.32% (26/47)` 提升至 `65.96% (31/47)`。历史开发诊断不代表未来实盘承诺，真实表现须以赛前首次冻结复盘为准。
>
> **待复核矛盾标注（重要）**：[`docs/sharp-consensus-score-kernel-20261128.md`](docs/sharp-consensus-score-kernel-20261128.md) 中的 `4,004` 场历史汇总表存在 `C1` 与 `D1` 待复核矛盾——表内 `C1`（`538 / 2,180 / 2,378`）与 `D1`（`536 / 2,177 / 2,381`）在首选、WDL 与大小球全赢数上不一致，而当前 `runtime/sharp_consensus_kernel.py` 源码中 `D1` 仅替换两个互异备选比分，同一输入下与 `C1` 的首选/WDL/大小球必须完全一致。原历史表数字原文保留、不手工修改，**暂停使用该表中存在矛盾的 `C1`/`D1` 差值作为当前版本增益证明**，留待后续可复现全量重算追加核验表。

---

## 赛事准入与自动复盘分桶

系统取消 20 项赛事白名单硬拒绝：只要满足 **90 分钟常规时间**（`score_basis in (None, 'regulation_90')`）且在预测截止前 1 小时内具备同事件、可追溯 HTTPS 来源与 SHA-256 的 **1X2 + 大小球双市场报价**，即可直接预测。

每场预测输出均自动附加以下审计与分桶字段，确保复盘可严格分层统计：

| 字段 | 取值与判定规则 | 用途 |
| :--- | :--- | :--- |
| `in_primary_scope` | `true` / `false`（是否属于 [`configs/analysis-scope.json`](configs/analysis-scope.json) 中的 20 项常用优先赛事） | 区分核心关注赛事与扩展赛事 |
| `calibration_domain` | `in_domain_big5`（五大联赛 `eng.1 / esp.1 / ger.1 / ita.1 / fra.1`）或 `ood_transfer`（其余全部赛事） | 区分拟合域内与跨域迁移表现 |
| `market_quality_tier` | **`tier1_sharp_consensus`**：命中至少 2 家尖端机构（`pinnacle` / `betfair exchange` / `betfair` / `bet365`）且主盘 1X2 过圆 `<= 1.05`<br>**`tier2_standard`**：通过基础双市场报价校验但不满足 Tier 1 条件 | 将高流动性尖端共识盘与单机构/高抽水盘口分桶复盘 |
| `h2h_overround` | 主盘 1X2 过圆 $\sum 1 / o_i$ | 盘口抽水率审计 |
| `sharp_book_count` | 命中去重尖端机构数量 | 市场共识深度审计 |
| [`match_alerts.score_selectivity`](runtime/research/score_selectivity.py) | `selective_score_tier` 分为 `SELECTIVE_SCORE_POOL`、`STANDARD`、`HIGH_ENTROPY_SKIP`，无法评估时为 `UNAVAILABLE` | 按矩阵熵、三选累计概率、总球标准差及赛事与盘口风险只读分层，保留全量签发与冻结 |
| `match_alerts` | `WCPP-MATCH-ALERTS-2`（`prediction_modified: false`）。`high_scoring_alert` 按总球（`total_goal_dimension`）、打穿（`blowout_dimension`）及赔率走势（`odds_movement_dimension`）三维识别风险，两项同属总球维度的 `HIGH_TOTAL_MASS` 与 `HIGH_LINE_OVER_FAVORED` 并存时保持 `watch`，在强总球或至少两个维度触发时升为 `high`。<br>`upset_alert` 输出热门未胜概率（`upset_probability`）和冷门比分（`top_upset_scores`）。五大联赛常规赛采用 `big5_regular_v2`（阈值见下），欧冠 Tier 1 采用前向 `ucl_tier1_v2`，同机构热门漂移须通过两次独立赛前采集回执、原件 SHA-256 和报价时点核验。<br>`selection_focus` 输出每日只读精选分层推荐（`wdl_focus`：`strong_core` / `core` / `caution_upset` / `skip_tossup`；`exact_score_focus`：`core_top3` / `caution_high_scoring`；`recommended_dimensions`）。 | `alert_aware_top3` 将对照写入 `match_alerts.shadow_top3_arms`，候选臂实验写入同场冻结的 `payload.candidate_arms`（含活跃臂 `A_baseline`、`C_TT`、`C_Elo`、`D_top3_concentrated`、`E_draw_aware_wdl`：均势 `|P_home - P_away| <= 0.12` 且 `P_draw >= 0.26` 时仅将影子 `wdl` 判为 `draw`、`F_top1_rerank`：仅重排 D1 `top3` 内首选、`G_top3_matrix_expansion`：保留首选不变、21×21 联合矩阵扩展两格备选；以及已标记 `RETIRED` 并保留历史回放的 `B_c2b_primary`、`C_AH`）。均为严格只读旁路，首选、三选、胜平负和大小球以现役输出签发，晋级以真实前向同场净增 `gained - lost` 评估。 |

`big5_regular_v2` 按去水热门胜率差分级。尖端机构减软机构的差值 ≤ −1.2 / −2.5 个百分点，或同机构热门胜率漂移 ≤ −2 / −4 个百分点时，分别触发 `watch` / `high`。低总球信号要求热门胜率为 52%–66%、预期总球不超过 2.65、热门未胜概率至少 34%。该信号触发 `watch`，任意两类信号同时达到 `watch` 时升为 `high`。其他赛事、阶段不明或身份冲突时沿用 `legacy_v1`。[阈值与多时点凭证](docs/phase1-upset-alert-shadow.md)

---

## 目录结构

```text
Football-Analysis/
├── configs/
│   ├── analysis-scope.json          # 20 项优先赛事标注清单（active_route_gap 均为 false）
│   ├── module-portfolio.json        # 单一模型模块清单与准入/分层规范
│   └── *-alias-reviews.json         # 已审核球队别名映射
├── runtime/
│   ├── sharp_consensus_kernel.py    # 唯一核心模型 WCPP-SHARP-KERNEL-1 与自动分层
│   ├── quote_contract.py            # 赛前报价校验（quote_audit）、时点/URL/SHA-256 契约
│   ├── competition_scope.py         # 90 分钟基础准入、优先范围与校准域分类
│   ├── predict_active.py            # 单模型预测与追加冻结 CLI 入口
│   ├── prediction_engine.py         # WCPP-SHARP-KERNEL-1 引擎调用封装
│   ├── prediction_service.py        # 单模型输出、执行审计与诊断组装
│   ├── prediction_diagnostics.py    # 单队进球、比分分布、同线盘口变动与大比分/冷门只读预警
│   ├── publication.py               # 幂等追加冻结与原子文件交付恢复
│   ├── single_model_review.py       # 单模型冻结回读、TOP3 精选校验与赛后四指标分桶复盘入口
│   ├── automation/                  # 赛程采集、多机构 Tier 1 盘口快照/桥接与邮件通知
│   ├── data_sources/                # 公开与授权采集客户端、配额账本与场地核验
│   ├── database/                    # 追加式证据存储、赛果投影与定时刷新调度
│   └── research/                    # 冻结校验、伤停/首发核验、盘口变动、大比分/冷门预警与复盘辅助
├── scripts/
│   ├── check_repository.py                 # 凭证泄漏与异常二进制/大文件静态扫描
│   ├── check_module_portfolio.py            # 单一模型清单与配置一致性校验
│   ├── archive_and_review.py                # 追加归档与双轨正式复盘
│   ├── export_market_alias_candidates.py    # 导出待审核球队别名与赛事映射
│   ├── audit_upset_alert_calibration.py     # 冷门预警阈值复算
│   ├── audit_candidate_feature_coverage.py # 盘点实验特征赛前覆盖
│   ├── replay_candidate_history.py         # 复算固定历史比分与盘口对照
│   └── run_tests.py                        # 分隔离进程运行 portable / all 测试套件
├── docs/                            # 治理规范、采集策略与历史研究归档文档
└── requirements.txt                 # 仅 numpy、scipy 及 Windows tzdata
```

---

## 快速开始

### 1. 安装依赖（Python 3.12）

```bash
python -m pip install -r requirements.txt
```

### 2. 运行单场赛前预测与追加冻结

```bash
# CLI：执行预测、写入追加式不可覆盖冻结并原子输出 JSON
python runtime/predict_active.py fixture.json \
  --candidate-data-root /workspace/Football-Analysis-Data \
  --freeze-root /workspace/WCPP/forecasts/issued-analyses \
  --out /workspace/WCPP/outputs/prediction.json

# 断点恢复未完成交付（不重跑推理、不重复生成冻结）
python runtime/predict_active.py --resume-publication \
  --freeze-root /workspace/WCPP/forecasts/issued-analyses \
  --out /workspace/WCPP/outputs/prediction.json
```

发布和恢复交付后，`stdout` 仅打印输出路径，`stderr` 显示影子臂覆盖、回退原因及比分精选摘要。

也可通过 Python 编程接口直接计算（只返回预测与只读诊断，不写盘）。

```python
import sys
sys.path.insert(0, "runtime")
from prediction_service import run

result = run(fixture)
print(
    result["primary"],
    result["top3"],
    result["wdl"],
    result["full_win_total"]["selected_direction"],
    result["market_quality_tier"],
    result["calibration_domain"],
)
```

### 3. 数据采集入口

```bash
python runtime/data_sources/cli.py --plan batch-plan.json \
  --cache-dir /workspace/WCPP/cache/api-first \
  --out /workspace/WCPP/staging/new-api-evidence.json
```

**按需采集波胆**　在本地设置环境变量 `ODDSPAPI_API_KEY`，从仓库根目录运行 [OddsPapi v4 采集器](runtime/automation/oddspapi_correct_score_snapshot.py)。以下示例按 ESPN 比赛 ID 采集英超 Market `10336`，默认机构为 `betfair-ex` 和 `pinnacle`。每次使用新的运行目录，预测时将同一数据仓根目录传给 `--candidate-data-root`，供 `F_top1_rerank` 读取合格信号。

```bash
python -B -m runtime.automation.oddspapi_correct_score_snapshot \
  --competition eng.1 --match-id "$MATCH_ID" --out "$DATA_REPO/market/runs/$RUN_ID"
```

### 4. 多机构 Tier 1 盘口透传、追加归档与单模型赛后分桶复盘

- **多机构报价桥接**：`runtime/automation/market_bridge.py` 提供 `attach_market_bundle()`（兼容 `attach_total_quote()`），在核验截止时间与 1 小时窗口后将同场全部合格 1X2 与同线 totals 快照完整透传至 `fixture['market_snapshots']`，并输出剔除原因及 Tier 1 缺口审计；`market_snapshot.py`（默认 `regions=eu,uk`、1 小时窗口）与 `infer_market_snapshot.py`（纳入 `pinnacle / betfair / betfair exchange / bet365` 与 `h2h,totals`）均按单家机构隔离时效，避免单家超时丢弃其他有效尖端机构。
- **单模型冻结与赛后分桶复盘**：`runtime/single_model_review.py` 与 `scripts/archive_and_review.py` 原生支持 `WCPP-SHARP-KERNEL-1` 批复盘与 `top3-selection` 精选复盘，按 90 分钟终场赛果自动结算 Top1、Top3、WDL 与实际盘口大小球严格全赢率 `win / (total - push)`（保留五类结算明细），并严格按 `in_primary_scope`、`calibration_domain`、`market_quality_tier`、`match_alerts` 各预警分级分桶统计（如需回放历史双模型冻结，请检出标签 `archive/pre-single-model-cleanup`）：

```bash
# 单模型批复盘 / TOP3 精选复盘（自动生成 JSON+Markdown，追加归档到数据仓、仅提交目标文件并自动推送）
python runtime/single_model_review.py \
  --freeze-root /workspace/Football-Analysis-Data/forecasts/issued-analyses \
  --mode batch \
  --fetch-espn \
  --archive-data-repo /workspace/Football-Analysis-Data \
  --review-id 2026-12-01-four-leagues

# 追加归档本地冻结与当日场次汇总到 Football-Analysis-Data 并推送
python scripts/archive_and_review.py archive \
  --source-root /workspace/WCPP/forecasts/issued-analyses \
  --data-repo /workspace/Football-Analysis-Data \
  --slate-summary /workspace/WCPP/slates/2026-11-30.json \
  --slate-id 2026-11-30-four-leagues \
  --commit --push
```

正式 KPI 要求每条参与认证的盘口都有自己的时点凭证，且 `quoted_at` 早于 `query_time`。报价桥接按 `source_sha256` 保留原始响应，复盘按机构、市场、盘线和赔率核验同一报价行。`forecasts/slates/` 下的批次清单可用 `match_ids` 或 `freeze_ids` 指定该批子项，并用 `formal_kpi_eligible` 统一否决正式资格。

球队别名按提供方、赛事和赛前截止加载已审核映射。待审核的球队名称与盘口赛事键（`sport_key`）缺口可从冻结导出，别名以实际审核时间生效。[球队别名与赛事映射](docs/market-alias-reviews.md)

- **双轨正式账本（PR #150）**按报价 Q、赛前冻结 F、首次实际展示 D 和 90 分钟赛果 R 核验。模型正式（`formal_kpis.model`）按 `Q&F&R` 结算首次合格模型冻结。发布正式（`formal_kpis.publication`）按 `Q&F&R&D` 结算首展内容与其引用冻结。两轨各报四项命中、有效分母和全批覆盖。
- **比分精选与错误归因**按 `selective_score_tier` 分桶，`score_error_taxonomy` 表并列展示全批和精选池的七类结果，极端长尾另列。候选臂同场报告有效覆盖率、改单率、改对、改错和净增。[复盘口径](.agents/skills/context-wcpp-review-walk-forward/SKILL.md)
- **精选三场完整批次**由 `selected_three_ledger.py` 按 `batch_id`、首版选单与三个有序席位记账。三席首选全中的批次除以三席均有效结算的批次，覆盖率按全部登记批次报告，缺席、待结算与证据不合格单列。
- **四分之一盘同场对照**使用 `quarter_line_asymmetry_flip=True` 的场次，在同一实盘线、报价与认证赛果上比较 `strict_full_win_direction` 与 `legacy_net_direction` 的全赢率和五档结算。[账本与结算口径](docs/phase1-review-ledgers.md)

省略 `--review-id` 时，归档名由报告内容确定。相同报告重试会复用首份 JSON 与 Markdown。自动推送只写入核验过的 `origin` 分支，且待推送内容仅含这次归档的提交。精选复盘可按原冻结 SHA 在归档目录内解析引用。

### 5. 验证与测试

全部测试离线运行，不发送真实外部网络请求：

```bash
python scripts/check_repository.py
python -B -m scripts.check_module_portfolio
python scripts/run_tests.py --layer portable
python scripts/run_tests.py --layer all
```

---

## 安全、治理与历史回溯

- **凭证安全**：所有 API Key 与 SMTP 密码仅从环境变量读取，严禁写入代码、日志或冻结记录；提交前运行 `scripts/check_repository.py` 校验。
- **数据合规**：严禁访问中国体育彩票官网及任何镜像（澳客允许）；赔率与水位变动仅作为报价历史证据，不将其等同于资金流。
- **冻结与复盘纪律**：预测记录采用追加式 SHA-256 哈希链保存（默认轨 `sharp-consensus-kernel`），永不覆盖或回填既有冻结；复盘保留全批次覆盖分母，并按 `in_primary_scope`、`calibration_domain`、`market_quality_tier` 分桶汇报。
- **旧模型回溯**：清理前的历史模型（`v2`–`v7`、`continental`、`aus_expert`、`nations_league`、`jleague_cup`、`emperor_cup`、`upset*`、旧双模型路由及历史参数目录 `models/main-v1*`）完整保留在 Git 标签 `archive/pre-single-model-cleanup`，如需核查可随时检出：

```bash
git checkout archive/pre-single-model-cleanup
```
