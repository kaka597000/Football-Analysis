# 阶段一实盘复盘账本

两个复盘入口都支持 `--mode batch` 和 `--mode top3`，使用同一份 90 分钟赛果认证。以下命令从源码仓根目录执行，`$FREEZES` 指向数据仓的 `forecasts/issued-analyses`，`$RESULTS` 指向带比赛身份、完赛状态与来源的赛果 JSON 或 JSONL。

```sh
python scripts/archive_and_review.py review --mode batch --freeze-root "$FREEZES" --results "$RESULTS" --out review.json --markdown-out review.md
python runtime/single_model_review.py --mode top3 --freeze-root "$FREEZES" --results "$RESULTS" --out selected.json --markdown-out selected.md
```

## 模型正式与发布正式

| 维度 | PASS 所需证据 | 缺件或冲突的处理 |
| --- | --- | --- |
| Q 报价 | 原冻结通过现有机构时点、原始响应及比赛身份强绑定，且未被批次否决 | 缺凭证或有明确否决的场次保留在全批 |
| F 冻结 | 已验归档链、原内容 SHA-256、可审核的赛前冻结时间 | 散落的记录不能单独证明链完整；损坏的正式归档沿用原有完整性检查 |
| D 首次展示 | 授权渠道实际首条消息、独立首送槽事件、原文、所引冻结版本和实际开球凭证 | 未留存回执为 UNKNOWN，冲突为 FAIL，展示中的观望按单项处理 |
| R 赛果 | 既有 90 分钟认证通过，包括必要的加时或点球拆分证据 | 明确未完赛为 PENDING，缺少赛果证据或存在冲突时列出原因码 |

`formal_kpis.model` 每场锁定第一个 Q/F 均合格的 Sharp 冻结，再用 R 结算。`formal_kpis.publication` 锁定首条实际可见内容与从消息核验的冻结版本，要求 Q/F/D/R 全部通过。综合发布须追溯到同场当时已冻结的 Sharp 原件。观望的单项保留在全批；发布大小球仅在原始实际盘线有据可查时结算。四项命中分开报告分子、有效分母与全批覆盖，大小球分为全赢、半赢、走盘、半输、全输。非走盘全赢率为全赢数除以结算数减走盘数。分母为零时 JSON 为 `null`，Markdown 显示 `-`。

每条逐场记录的 `qualification` 保存每维的 `status`、`reasons` 和 `evidence`。两个口径的 `dimension_counts` 按其所对应的版本分别计数。`matches`、`overall` 和 `buckets` 延续 `--revision-policy first|latest` 的逐场对照；两套正式账本各自锁定首个符合本口径的版本。全批登记、赛果已认证以及各单项有效样本都可从汇总表核对。

### 首次展示输入

向任一命令追加 `--display-receipts channel-receipts.json`。输入来自复核人独立取得的服务端导出。冻结正文中的 `displayed_at`、本地生成的报告、赛程清单和赛后聊天转述均缺少这条服务链。当前离线入口核验所提供证据之间的一致性；取得授权渠道的真实导出是数据采集端的责任。

文件的 `schema` 为 `WCPP-FIRST-DISPLAY-RECEIPTS-1`，`authorized_destinations` 列出授权的 `channel`、`room_id`、`author_id`。每个 `receipts[]` 条目带 `match_id` 及三份独立原件。

| 原件 | 复核字段 |
| --- | --- |
| `message_readback` | 房间、作者、消息号、服务发送时间、完整原文 |
| `first_delivery` | 该场首送槽、首条消息号、送达时间、正文 SHA-256、所引冻结 ID/修订/SHA-256 |
| `actual_kickoff` | 经独立核实的比赛身份及实际开球时间 |

每份原件都有 `source_id`、带时区的 `read_at`、`raw` 及其规范 JSON 的 `sha256`。规范化沿用 `analysis_freeze.digest`。服务发送在冻结之后且严格早于计划与实际开球。收到两份彼此冲突的首送凭证时，冲突原因留在该场记录。导出格式和可运行的构造样例见 [首次展示测试](../runtime/research/test_first_display_evidence.py)。

## 精选三场

`--mode top3` 的 `selected_three_batches` 保存每张首版选单及三个有序席位，`selected_three_summary` 汇总所有登记批次。新选单可显式声明 `batch_id`，既有选单沿用冻结批次身份。两个批次选中同一场比赛会占两个各自可追溯的席位；同一批次再修订仍只有一个首次账本。逐场正式模型统计继续以比赛身份去重。空席、待赛、证据不合格和首选观望均保留其位置。

全中批率按三席首选全部命中的批数除以三席均已有效结算的批数。报告分别给出三席均有赛前冻结、三席均有效结算、三席均已按该批次实际展示的批数及登记批次分母，并保留逐场首展覆盖。整批实发需要各席的可见逐场正文有单独一行 `精选批次 <batch_id> / <首版freeze_id> / <首版record_sha256> / 席位 <1或2或3>`，以核对批次、版本与席位。每席实际展示的内容须与选单相符，发送时间须晚于该首版选单且早于最早开球。只有逐场首展回执的比赛仍可进入发布正式单场 KPI。排除 `HS=high` 的对照保持首版席位，剔除的席位没有替补。`slates/` 下普通比赛清单不能证明当时确有一张精选选单。

同场已有更早的单场发布时，可用同一输入文件的 `selection_receipts[]` 提交独立精选首送回执。它带 `match_id`、`selection_binding`（`batch_id`、首版 `freeze_id`、`record_sha256`、`rank`），以及与单场相同的三份服务原件。`first_delivery.raw.slot` 使用 `first_display_evidence.selection_display_slot(selection, rank)` 生成；普通 `receipts[]` 仍独立认定该场的首次发布。两个批次使用同一场比赛时，各自核验消息中的首版批次和席位。

复盘先核对整份授权回执包。同一渠道、房间和消息号须对应同一作者、发送时刻和正文哈希。即使另一份原件属于精选席位或未入选的比赛，冲突也会使受影响的首次展示凭证记为 `FAIL`。一条完整消息若确实包含多个逐场区块，可在相应席位复用。

`--mode top3` 的两套正式逐场统计锁定各批首版登记的比赛 ID，跨批去重。查看 `latest` 时仍给这些比赛取赛果，包括不足三席的历史选单。精选所引综合稿的权威首选明确观望时，该席保留，胜平负和大小球独立结算。精选大小球须能在原模型冻结中核实所荐盘线的双边报价及原始响应。缺证时逐场与席位均标记 `SELECTED_TOTAL_LINE_NOT_IN_BOUND_QUOTE`，大小球有效分母排除该席。

## 大比分分层和大小球反转

`market_diagnostics` 使用首次合格模型冻结。没有合格版本的比赛以首次冻结列入全批覆盖。全量、已知低中预警（`none/watch`）、高预警、未知预警分别给出四项命中率与覆盖率。冻结首选的单格概率按 `<10%`、`10%–<15%`、`15%–<20%`、`≥20%`、未知列示。分界固定用于分布描述，模型出分及精选入场规则沿用原版本。

四分之一盘仅在原冻结显式标记 `quarter_line_asymmetry_flip=true`、可核验报价与两种方向属于同场同线且赛果通过 90 分钟认证时形成一对。报告对 `strict_full_win_direction` 与 `legacy_net_direction` 分别展示五档结算和全赢率，并给出配对覆盖、缺失原因及同场全赢净场次。样本为空时保留配对分母 0。

同一份报告的 `market_diagnostics.shadow_top3_arms` 逐场列出原冻结三选与冷门对冲、结构多样化两种三选的改对、改错及样本覆盖。规则和复算命令见[冷门预警与三选对照](phase1-upset-alert-shadow.md)。
