# WCPP-SHARP-KERNEL-1 赛后分桶复盘报告

- 生成时间（北京时间）：`2026-12-07T20:00:12.575459+08:00`
- 冻结目录：`/workspace/pr151-aux-20261207/original-replay/run-5e90eab/inputs/snapshot/forecasts/issued-analyses`
- 评估口径：`prematch` / `revision_policy=latest`（正式 KPI 严格过滤 `formal_kpi_eligible=True`，并列展示全批分母与正式有效分母）

## 正式 KPI 双口径

模型取赛前首个 Q、F 均合格的冻结版本。发布取首条可核验实际发送的内容，按其所引冻结版本结算。各项观望保留在全批内。

| 口径 | 全批 | 90 分钟已认证 | 正式已结算 | 首选 命中/有效 | 三选 命中/有效 | 胜平负 命中/有效 | 大小球 全赢/非走盘 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 模型正式 Q/F/R | 123 | 15 | 10 | 3/10（30.0%） | 7/10（70.0%） | 8/10（80.0%） | 4/7（57.1%） |
| 发布正式 Q/F/D/R | 123 | 15 | 0 | 0/0（-） | 0/0（-） | 0/0（-） | 0/0（-） |

| 口径 | 证据 | PASS | FAIL | PENDING | UNKNOWN |
| --- | --- | ---: | ---: | ---: | ---: |
| 模型正式 Q/F/R | Q | 77 | 46 | 0 | 0 |
| 模型正式 Q/F/R | F | 123 | 0 | 0 | 0 |
| 模型正式 Q/F/R | D | 0 | 0 | 0 | 123 |
| 模型正式 Q/F/R | R | 15 | 59 | 0 | 49 |
| 发布正式 Q/F/D/R | Q | 0 | 0 | 0 | 123 |
| 发布正式 Q/F/D/R | F | 0 | 0 | 0 | 123 |
| 发布正式 Q/F/D/R | D | 0 | 0 | 0 | 123 |
| 发布正式 Q/F/D/R | R | 15 | 59 | 0 | 49 |

## 1. 所选版本逐场汇总（双分母并列）

下表保留所选修订版的既有逐场统计。正式签发以双口径表为准。

| 指标 | 正式有效分母 (`eligible_settled`) | 正式命中 / 全批完场分母 (`settled_batch / total_batch`) |
| --- | --- | --- |
| 场次构成（全批 / 正式有效 / 非正式研究 / 弃权） | 正式有效 `77/123`（正式覆盖率 62.6%） | 全批 `123`（非正式 `22` / 弃权 `24`） |
| 结算进度（已完场 / 未完场） | 正式有效已完场 `10` | 全批已完场 `15/123`（未完场 `108`） |
| Top1 精确比分命中 | `3/10`（30.0%） | `3/15`（20.0%） |
| Top3 三选命中 | `7/10`（70.0%） | `7/15`（46.7%） |
| 1X2 胜平负命中 | `8/10`（80.0%） | `8/15`（53.3%） |
| 亚盘大小球严格全赢 `win/(total-push)` | `4/7`（57.1%；赢 `4` / 半赢 `0` / 走 `3` / 半输 `2` / 输 `1`） | 全批非走盘 `4/12`（33.3%） |

### 非正式 / 研究记录独立统计（不计入正式 KPI）

- 场次：`22`（已完场 `4`）｜首选 `0/4`（0.0%）｜Top3 `4/4`（100.0%）｜1X2 `3/4`（75.0%）｜大小球严格全赢 `4/4`（100.0%）

## 2. 自动分桶统计

### 优先赛事范围 (`in_primary_scope`)

| 分桶 | 全批/已完场/正式有效完场 | 首选(有效 / 全批) | Top3(有效 / 全批) | 1X2(有效 / 全批) | 大小球全赢 `win/(n-push)` | 实测4+球 / 净胜3+ / 冷门率 |
| --- | --- | --- | --- | --- | --- | --- |
| `open_scope_other` | `32/0/0` | `0/0` (-) / `0/0` (-) | `0/0` (-) / `0/0` (-) | `0/0` (-) / `0/0` (-) | `0/0` (-) | - / - / - |
| `primary_scope` | `91/15/10` | `3/10` (30.0%) / `3/15` (20.0%) | `7/10` (70.0%) / `7/15` (46.7%) | `8/10` (80.0%) / `8/15` (53.3%) | `4/7` (57.1%) | 6.7% / 6.7% / 0.0% |

### 校准域 (`calibration_domain`)

| 分桶 | 全批/已完场/正式有效完场 | 首选(有效 / 全批) | Top3(有效 / 全批) | 1X2(有效 / 全批) | 大小球全赢 `win/(n-push)` | 实测4+球 / 净胜3+ / 冷门率 |
| --- | --- | --- | --- | --- | --- | --- |
| `in_domain_big5` | `60/14/10` | `3/10` (30.0%) / `3/14` (21.4%) | `7/10` (70.0%) / `7/14` (50.0%) | `8/10` (80.0%) / `8/14` (57.1%) | `4/7` (57.1%) | 7.1% / 7.1% / 0.0% |
| `ood_transfer` | `63/1/0` | `0/0` (-) / `0/1` (0.0%) | `0/0` (-) / `0/1` (0.0%) | `0/0` (-) / `0/1` (0.0%) | `0/0` (-) | 0.0% / 0.0% / 0.0% |

### 盘口质量分层 (`market_quality_tier`)

| 分桶 | 全批/已完场/正式有效完场 | 首选(有效 / 全批) | Top3(有效 / 全批) | 1X2(有效 / 全批) | 大小球全赢 `win/(n-push)` | 实测4+球 / 净胜3+ / 冷门率 |
| --- | --- | --- | --- | --- | --- | --- |
| `tier1_sharp_consensus` | `80/10/10` | `3/10` (30.0%) / `3/10` (30.0%) | `7/10` (70.0%) / `7/10` (70.0%) | `8/10` (80.0%) / `8/10` (80.0%) | `4/7` (57.1%) | 10.0% / 10.0% / 0.0% |
| `tier2_standard` | `19/4/0` | `0/0` (-) / `0/4` (0.0%) | `0/0` (-) / `0/4` (0.0%) | `0/0` (-) / `0/4` (0.0%) | `0/0` (-) | 0.0% / 0.0% / 0.0% |
| `unknown` | `24/1/0` | `0/0` (-) / `0/1` (0.0%) | `0/0` (-) / `0/1` (0.0%) | `0/0` (-) / `0/1` (0.0%) | `0/0` (-) | 0.0% / 0.0% / - |

### 分联赛 (`competition`)

| 分桶 | 全批/已完场/正式有效完场 | 首选(有效 / 全批) | Top3(有效 / 全批) | 1X2(有效 / 全批) | 大小球全赢 `win/(n-push)` | 实测4+球 / 净胜3+ / 冷门率 |
| --- | --- | --- | --- | --- | --- | --- |
| `afc.champions` | `8/0/0` | `0/0` (-) / `0/0` (-) | `0/0` (-) / `0/0` (-) | `0/0` (-) / `0/0` (-) | `0/0` (-) | - / - / - |
| `afc.cup` | `5/0/0` | `0/0` (-) / `0/0` (-) | `0/0` (-) / `0/0` (-) | `0/0` (-) / `0/0` (-) | `0/0` (-) | - / - / - |
| `aus.1` | `2/0/0` | `0/0` (-) / `0/0` (-) | `0/0` (-) / `0/0` (-) | `0/0` (-) / `0/0` (-) | `0/0` (-) | - / - / - |
| `bra.copa_do_brazil` | `1/0/0` | `0/0` (-) / `0/0` (-) | `0/0` (-) / `0/0` (-) | `0/0` (-) / `0/0` (-) | `0/0` (-) | - / - / - |
| `eng.1` | `20/9/8` | `2/8` (25.0%) / `2/9` (22.2%) | `6/8` (75.0%) / `6/9` (66.7%) | `6/8` (75.0%) / `6/9` (66.7%) | `4/5` (80.0%) | 0.0% / 0.0% / 0.0% |
| `eng.2` | `1/0/0` | `0/0` (-) / `0/0` (-) | `0/0` (-) / `0/0` (-) | `0/0` (-) / `0/0` (-) | `0/0` (-) | - / - / - |
| `esp.1` | `12/3/2` | `1/2` (50.0%) / `1/3` (33.3%) | `1/2` (50.0%) / `1/3` (33.3%) | `2/2` (100.0%) / `2/3` (66.7%) | `0/2` (0.0%) | 33.3% / 33.3% / 0.0% |
| `fra.1` | `9/0/0` | `0/0` (-) / `0/0` (-) | `0/0` (-) / `0/0` (-) | `0/0` (-) / `0/0` (-) | `0/0` (-) | - / - / - |
| `ger.1` | `9/0/0` | `0/0` (-) / `0/0` (-) | `0/0` (-) / `0/0` (-) | `0/0` (-) / `0/0` (-) | `0/0` (-) | - / - / - |
| `ger.dfb_pokal` | `4/0/0` | `0/0` (-) / `0/0` (-) | `0/0` (-) / `0/0` (-) | `0/0` (-) / `0/0` (-) | `0/0` (-) | - / - / - |
| `ita.1` | `10/2/0` | `0/0` (-) / `0/2` (0.0%) | `0/0` (-) / `0/2` (0.0%) | `0/0` (-) / `0/2` (0.0%) | `0/0` (-) | 0.0% / 0.0% / 0.0% |
| `ita.coppa_italia` | `2/0/0` | `0/0` (-) / `0/0` (-) | `0/0` (-) / `0/0` (-) | `0/0` (-) / `0/0` (-) | `0/0` (-) | - / - / - |
| `jpn.1` | `4/0/0` | `0/0` (-) / `0/0` (-) | `0/0` (-) / `0/0` (-) | `0/0` (-) / `0/0` (-) | `0/0` (-) | - / - / - |
| `kor.2` | `3/0/0` | `0/0` (-) / `0/0` (-) | `0/0` (-) / `0/0` (-) | `0/0` (-) / `0/0` (-) | `0/0` (-) | - / - / - |
| `mex.1` | `1/0/0` | `0/0` (-) / `0/0` (-) | `0/0` (-) / `0/0` (-) | `0/0` (-) / `0/0` (-) | `0/0` (-) | - / - / - |
| `ned.1` | `5/0/0` | `0/0` (-) / `0/0` (-) | `0/0` (-) / `0/0` (-) | `0/0` (-) / `0/0` (-) | `0/0` (-) | - / - / - |
| `ned.cup` | `9/0/0` | `0/0` (-) / `0/0` (-) | `0/0` (-) / `0/0` (-) | `0/0` (-) / `0/0` (-) | `0/0` (-) | - / - / - |
| `nor.1` | `7/1/0` | `0/0` (-) / `0/1` (0.0%) | `0/0` (-) / `0/1` (0.0%) | `0/0` (-) / `0/1` (0.0%) | `0/0` (-) | 0.0% / 0.0% / 0.0% |
| `por.1` | `6/0/0` | `0/0` (-) / `0/0` (-) | `0/0` (-) / `0/0` (-) | `0/0` (-) / `0/0` (-) | `0/0` (-) | - / - / - |
| `usa.1` | `5/0/0` | `0/0` (-) / `0/0` (-) | `0/0` (-) / `0/0` (-) | `0/0` (-) / `0/0` (-) | `0/0` (-) | - / - / - |

### 大比分/打穿预警 (`high_scoring_alert`)

| 分桶 | 全批/已完场/正式有效完场 | 首选(有效 / 全批) | Top3(有效 / 全批) | 1X2(有效 / 全批) | 大小球全赢 `win/(n-push)` | 实测4+球 / 净胜3+ / 冷门率 |
| --- | --- | --- | --- | --- | --- | --- |
| `high` | `31/2/2` | `1/2` (50.0%) / `1/2` (50.0%) | `1/2` (50.0%) / `1/2` (50.0%) | `2/2` (100.0%) / `2/2` (100.0%) | `0/2` (0.0%) | 50.0% / 50.0% / 0.0% |
| `none` | `48/7/5` | `2/5` (40.0%) / `2/7` (28.6%) | `4/5` (80.0%) / `4/7` (57.1%) | `3/5` (60.0%) / `3/7` (42.9%) | `4/5` (80.0%) | 0.0% / 0.0% / 0.0% |
| `unavailable` | `24/1/0` | `0/0` (-) / `0/1` (0.0%) | `0/0` (-) / `0/1` (0.0%) | `0/0` (-) / `0/1` (0.0%) | `0/0` (-) | 0.0% / 0.0% / - |
| `watch` | `20/5/3` | `0/3` (0.0%) / `0/5` (0.0%) | `2/3` (66.7%) / `2/5` (40.0%) | `3/3` (100.0%) / `3/5` (60.0%) | `0/0` (-) | 0.0% / 0.0% / 0.0% |

### 冷门预警 (`upset_alert`)

| 分桶 | 全批/已完场/正式有效完场 | 首选(有效 / 全批) | Top3(有效 / 全批) | 1X2(有效 / 全批) | 大小球全赢 `win/(n-push)` | 实测4+球 / 净胜3+ / 冷门率 |
| --- | --- | --- | --- | --- | --- | --- |
| `none` | `99/14/10` | `3/10` (30.0%) / `3/14` (21.4%) | `7/10` (70.0%) / `7/14` (50.0%) | `8/10` (80.0%) / `8/14` (57.1%) | `4/7` (57.1%) | 7.1% / 7.1% / 0.0% |
| `unavailable` | `24/1/0` | `0/0` (-) / `0/1` (0.0%) | `0/0` (-) / `0/1` (0.0%) | `0/0` (-) / `0/1` (0.0%) | `0/0` (-) | 0.0% / 0.0% / - |

## 3. 逐场明细

| 赛事 | 对阵 | KPI资格 | 分层 | 预警(HS/UP) | 展示预测(首选 / Top3 / 1X2 / 大小) | 实测赛果 | 命中(首选/Top3/1X2/大小) |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `ita.1` | Lecce vs Atalanta | `informal_research` | `tier2_standard` | `watch/none` | `1-1` / `1-1,1-2,0-1` / `away` / `under 3.5` | `1-2` | `N/Y/Y/win` |
| `nor.1` | Lillestrom vs Hamarkameratene | `informal_research` | `tier2_standard` | `watch/none` | `2-1` / `2-1,1-1,2-0` / `home` / `under 3.5` | `2-0` | `N/Y/Y/win` |
| `ita.1` | Cagliari vs AC Milan | `informal_research` | `tier2_standard` | `none/none` | `1-1` / `1-1,0-1,1-2` / `away` / `under 2.5` | `0-1` | `N/Y/Y/win` |
| `esp.1` | Espanyol vs Getafe | `informal_research` | `tier2_standard` | `none/none` | `1-1` / `1-1,1-0,0-0` / `home` / `under 2.5` | `0-0` | `N/Y/N/win` |
| `por.1` | Benfica vs FC Famalicao | `informal_research` | `tier2_standard` | `high/none` | `2-0` / `2-0,3-0,4-0` / `home` / `under 3.5` | `未完场` | `-` |
| `por.1` | Casa Pia vs Braga | `informal_research` | `tier2_standard` | `none/none` | `0-1` / `0-1,0-2,1-1` / `away` / `under 2.5` | `未完场` | `-` |
| `afc.champions` | Pohang Steelers vs Shanghai Port FC | `informal_research` | `tier2_standard` | `none/none` | `1-1` / `1-1,1-2,2-1` / `away` / `under 3.5` | `未完场` | `-` |
| `afc.champions` | Kashiwa Reysol vs Cong An Ha Noi | `informal_research` | `tier2_standard` | `high/none` | `2-0` / `2-0,3-0,2-1` / `home` / `under 3.5` | `未完场` | `-` |
| `afc.champions` | Vissel Kobe vs Newcastle Jets | `informal_research` | `tier2_standard` | `high/none` | `3-0` / `3-0,2-0,4-0` / `home` / `over 3.5` | `未完场` | `-` |
| `afc.champions` | Buriram United vs Kyoto Sanga | `informal_research` | `tier2_standard` | `none/none` | `1-1` / `1-1,1-0,2-1` / `home` / `under 2.5` | `未完场` | `-` |
| `afc.champions` | Johor Darul Ta'zim vs Daejeon Hana Citizen FC | `informal_research` | `tier2_standard` | `watch/none` | `2-0` / `2-0,2-1,1-0` / `home` / `under 3.5` | `未完场` | `-` |
| `afc.champions` | Beijing Guoan vs Ratchaburi FC | `informal_research` | `tier2_standard` | `high/none` | `2-1` / `2-1,2-0,1-1` / `home` / `under 3.5` | `未完场` | `-` |
| `ger.dfb_pokal` | Holstein Kiel vs FC Cologne | `informal_research` | `tier1_sharp_consensus` | `none/none` | `1-1` / `1-1,1-2,0-1` / `away` / `under 2.75` | `未完场` | `-` |
| `ger.dfb_pokal` | VfB Stuttgart vs Dynamo Dresden | `formal_kpi` | `tier1_sharp_consensus` | `high/none` | `2-0` / `2-0,2-1,3-1` / `home` / `under 3.75` | `未完场` | `-` |
| `ned.cup` | RKC Waalwijk vs SC Cambuur | `informal_research` | `tier2_standard` | `high/none` | `1-1` / `1-1,1-2,2-2` / `away` / `under 3.5` | `未完场` | `-` |
| `ned.cup` | AFC vs Purmersteijn | `informal_research` | `tier2_standard` | `watch/none` | `2-0` / `2-0,2-1,1-1` / `home` / `under 3.5` | `未完场` | `-` |
| `ned.cup` | NAC Breda vs SC Genemuiden | `informal_research` | `tier2_standard` | `high/none` | `2-0` / `2-0,3-0,4-0` / `home` / `under 3.5` | `未完场` | `-` |
| `ned.cup` | Willem II vs Excelsior | `informal_research` | `tier2_standard` | `none/none` | `1-1` / `1-1,0-1,1-2` / `away` / `over 2.5` | `未完场` | `-` |
| `ned.cup` | Almere City vs VVSB | `informal_research` | `tier2_standard` | `high/none` | `4-0` / `4-0,3-0,5-0` / `home` / `over 4.5` | `未完场` | `-` |
| `ger.dfb_pokal` | Borussia Mönchengladbach vs SV Darmstadt 98 | `informal_research` | `tier1_sharp_consensus` | `none/none` | `2-0` / `2-0,2-1,1-1` / `home` / `under 3.0` | `未完场` | `-` |
| `ger.dfb_pokal` | Bayern Munich vs Hertha Berlin | `formal_kpi` | `tier1_sharp_consensus` | `high/none` | `2-0` / `2-0,2-1,3-1` / `home` / `under 3.5` | `未完场` | `-` |
| `eng.1` | Coventry City vs Ipswich Town | `formal_kpi` | `tier1_sharp_consensus` | `none/none` | `1-1` / `1-1,2-1,1-2` / `home` / `under 2.75` | `2-0` | `N/N/Y/win` |
| `ita.coppa_italia` | Internazionale vs Genoa | `informal_research` | `tier1_sharp_consensus` | `watch/none` | `2-0` / `2-0,3-0,1-0` / `home` / `under 3.0` | `未完场` | `-` |
| `ned.cup` | Go Ahead Eagles vs TOP Oss | `informal_research` | `tier2_standard` | `high/none` | `3-0` / `3-0,2-0,4-0` / `home` / `over 3.5` | `未完场` | `-` |
| `kor.2` | Daegu FC vs Hwaseong | `abstain` | `unknown` | `unavailable/unavailable` | `-` / `-` / `-` / `-` | `未完场` | `-` |
| `kor.2` | Seoul E-Land FC vs Busan I Park | `abstain` | `unknown` | `unavailable/unavailable` | `-` / `-` / `-` / `-` | `未完场` | `-` |
| `afc.champions` | Jeonbuk Hyundai Motors vs Gamba Osaka | `abstain` | `unknown` | `unavailable/unavailable` | `-` / `-` / `-` / `-` | `未完场` | `-` |
| `afc.cup` | FC Seoul vs Melbourne Victory | `informal_research` | `tier2_standard` | `none/none` | `1-1` / `1-1,1-0,2-1` / `home` / `under 2.75` | `未完场` | `-` |
| `afc.cup` | The Cong-Viettel FC vs Persib Bandung | `abstain` | `unknown` | `unavailable/unavailable` | `-` / `-` / `-` / `-` | `未完场` | `-` |
| `afc.champions` | Port FC vs Kashima Antlers | `abstain` | `unknown` | `unavailable/unavailable` | `-` / `-` / `-` / `-` | `未完场` | `-` |
| `esp.1` | espn:89 vs espn:86 | `formal_kpi` | `tier1_sharp_consensus` | `high/none` | `1-2` / `1-2,1-3,0-2` / `away` / `under 3.75` | `0-4` | `N/N/Y/half_loss` |
| `eng.1` | espn:382 vs espn:357 | `formal_kpi` | `tier1_sharp_consensus` | `none/none` | `1-1` / `1-1,2-1,2-0` / `home` / `under 3.0` | `2-0` | `N/Y/Y/win` |
| `eng.1` | espn:364 vs espn:366 | `formal_kpi` | `tier1_sharp_consensus` | `watch/none` | `2-0` / `2-0,1-0,3-0` / `home` / `under 3.0` | `2-1` | `N/N/Y/push` |
| `eng.1` | espn:306 vs espn:393 | `formal_kpi` | `tier1_sharp_consensus` | `none/none` | `1-1` / `1-1,0-1,1-2` / `away` / `under 2.5` | `1-1` | `Y/Y/N/win` |
| `eng.1` | espn:363 vs espn:384 | `formal_kpi` | `tier1_sharp_consensus` | `watch/none` | `1-1` / `1-1,2-1,2-0` / `home` / `over 3.0` | `2-1` | `N/Y/Y/push` |
| `eng.1` | espn:337 vs espn:359 | `formal_kpi` | `tier1_sharp_consensus` | `none/none` | `1-1` / `1-1,1-2,0-1` / `away` / `under 2.75` | `1-1` | `Y/Y/N/win` |
| `eng.1` | espn:362 vs espn:368 | `formal_kpi` | `tier1_sharp_consensus` | `none/none` | `1-1` / `1-1,2-1,1-0` / `home` / `under 2.75` | `2-1` | `N/Y/Y/half_loss` |
| `eng.1` | espn:361 vs espn:360 | `formal_kpi` | `tier1_sharp_consensus` | `watch/none` | `1-1` / `1-1,2-1,1-2` / `home` / `over 3.0` | `2-1` | `N/Y/Y/push` |
| `eng.1` | espn:349 vs espn:331 | `abstain` | `unknown` | `unavailable/unavailable` | `-` / `-` / `-` / `-` | `0-0` | `-/-/-/-` |
| `esp.1` | espn:83 vs espn:1068 | `formal_kpi` | `tier1_sharp_consensus` | `high/none` | `2-1` / `2-1,2-0,3-1` / `home` / `over 3.5` | `2-1` | `Y/Y/Y/loss` |
| `usa.1` | St. Louis CITY SC vs LAFC | `abstain` | `unknown` | `unavailable/unavailable` | `-` / `-` / `-` / `-` | `未完场` | `-` |
| `mex.1` | Toluca vs Cruz Azul | `formal_kpi` | `tier1_sharp_consensus` | `none/none` | `1-1` / `1-1,2-1,1-2` / `home` / `under 2.75` | `未完场` | `-` |
| `usa.1` | San Jose Earthquakes vs Houston Dynamo FC | `abstain` | `unknown` | `unavailable/unavailable` | `-` / `-` / `-` / `-` | `未完场` | `-` |
| `afc.cup` | Adelaide United FC vs BG Pathum United | `abstain` | `unknown` | `unavailable/unavailable` | `-` / `-` / `-` / `-` | `未完场` | `-` |
| `afc.cup` | Phnom Penh Crown FC vs Gangwon FC | `abstain` | `unknown` | `unavailable/unavailable` | `-` / `-` / `-` / `-` | `未完场` | `-` |
| `afc.cup` | Kitchee SC vs Kuching City | `abstain` | `unknown` | `unavailable/unavailable` | `-` / `-` / `-` / `-` | `未完场` | `-` |
| `ned.cup` | FC Emmen vs FC Utrecht | `abstain` | `unknown` | `unavailable/unavailable` | `-` / `-` / `-` / `-` | `未完场` | `-` |
| `ned.cup` | Roda JC Kerkrade vs RKAV Volendam | `abstain` | `unknown` | `unavailable/unavailable` | `-` / `-` / `-` / `-` | `未完场` | `-` |
| `eng.1` | Tottenham Hotspur vs Fulham | `formal_kpi` | `tier1_sharp_consensus` | `none/none` | `1-1` / `1-1,1-0,2-1` / `home` / `over 2.5` | `未结算(RESULT_FIXTURE_IDENTITY_MISMATCH)` | `-` |
| `ita.coppa_italia` | Juventus vs Sassuolo | `formal_kpi` | `tier1_sharp_consensus` | `high/none` | `2-0` / `2-0,2-1,3-0` / `home` / `over 3.0` | `未完场` | `-` |
| `ned.cup` | Ajax Amsterdam vs FC Den Bosch | `abstain` | `unknown` | `unavailable/unavailable` | `-` / `-` / `-` / `-` | `未完场` | `-` |
| `jpn.1` | FC Tokyo vs Kawasaki Frontale | `formal_kpi` | `tier1_sharp_consensus` | `watch/none` | `2-1` / `2-1,1-1,2-0` / `home` / `over 3.25` | `未结算(RESULT_FIXTURE_IDENTITY_MISMATCH)` | `-` |
| `nor.1` | Molde vs Viking FK | `formal_kpi` | `tier1_sharp_consensus` | `high/none` | `1-2` / `1-2,2-2,1-3` / `away` / `over 4.25` | `未结算(RESULT_FIXTURE_IDENTITY_MISMATCH)` | `-` |
| `ned.1` | Telstar vs FC Groningen | `abstain` | `unknown` | `unavailable/unavailable` | `-` / `-` / `-` / `-` | `未结算(RESULT_FIXTURE_IDENTITY_MISMATCH)` | `-` |
| `ger.1` | Bayern Munich vs SC Paderborn 07 | `abstain` | `unknown` | `unavailable/unavailable` | `-` / `-` / `-` / `-` | `未结算(RESULT_FIXTURE_IDENTITY_MISMATCH)` | `-` |
| `ita.1` | Bologna vs AS Roma | `formal_kpi` | `tier1_sharp_consensus` | `none/none` | `1-1` / `1-1,0-1,1-2` / `away` / `over 2.5` | `未结算(RESULT_FIXTURE_IDENTITY_MISMATCH)` | `-` |
| `fra.1` | Toulouse vs Paris Saint-Germain | `abstain` | `unknown` | `unavailable/unavailable` | `-` / `-` / `-` / `-` | `未结算(RESULT_FIXTURE_IDENTITY_MISMATCH)` | `-` |
| `esp.1` | Alavés vs Espanyol | `formal_kpi` | `tier1_sharp_consensus` | `none/none` | `1-0` / `1-0,1-1,2-1` / `home` / `over 2.25` | `未结算(RESULT_FIXTURE_IDENTITY_MISMATCH)` | `-` |
| `kor.2` | Seoul E-Land FC vs Daegu FC | `abstain` | `unknown` | `unavailable/unavailable` | `-` / `-` / `-` / `-` | `未完场` | `-` |
| `aus.1` | Western Sydney Wanderers FC vs Perth Glory FC | `abstain` | `unknown` | `unavailable/unavailable` | `-` / `-` / `-` / `-` | `未结算(RESULT_FIXTURE_IDENTITY_MISMATCH)` | `-` |
| `eng.1` | Chelsea vs Liverpool | `formal_kpi` | `tier1_sharp_consensus` | `watch/none` | `1-1` / `1-1,1-2,2-2` / `away` / `over 3.0` | `未结算(RESULT_FIXTURE_IDENTITY_MISMATCH)` | `-` |
| `esp.1` | Racing Santander vs Deportivo | `formal_kpi` | `tier1_sharp_consensus` | `watch/none` | `1-1` / `1-1,2-1,1-2` / `home` / `over 3.25` | `未结算(RESULT_FIXTURE_IDENTITY_MISMATCH)` | `-` |
| `ita.1` | Monza vs Como | `formal_kpi` | `tier1_sharp_consensus` | `watch/none` | `0-2` / `0-2,1-2,1-1` / `away` / `over 3.0` | `未结算(RESULT_FIXTURE_IDENTITY_MISMATCH)` | `-` |
| `ger.1` | 1. FC Union Berlin vs Hamburg SV | `formal_kpi` | `tier1_sharp_consensus` | `none/none` | `1-1` / `1-1,2-1,1-0` / `home` / `under 2.75` | `未结算(RESULT_FIXTURE_IDENTITY_MISMATCH)` | `-` |
| `ger.1` | FC Augsburg vs FC Cologne | `formal_kpi` | `tier1_sharp_consensus` | `high/none` | `1-1` / `1-1,2-1,2-2` / `home` / `over 3.25` | `未结算(RESULT_FIXTURE_IDENTITY_MISMATCH)` | `-` |
| `ger.1` | SC Freiburg vs TSG Hoffenheim | `formal_kpi` | `tier1_sharp_consensus` | `watch/none` | `1-1` / `1-1,2-1,2-0` / `home` / `over 3.25` | `未结算(RESULT_FIXTURE_IDENTITY_MISMATCH)` | `-` |
| `ger.1` | Bayer Leverkusen vs Borussia Mönchengladbach | `formal_kpi` | `tier1_sharp_consensus` | `high/none` | `2-1` / `2-1,2-0,3-1` / `home` / `under 3.75` | `未结算(RESULT_FIXTURE_IDENTITY_MISMATCH)` | `-` |
| `ger.1` | RB Leipzig vs Mainz | `formal_kpi` | `tier1_sharp_consensus` | `high/none` | `2-1` / `2-1,1-1,3-1` / `home` / `under 3.5` | `未结算(RESULT_FIXTURE_IDENTITY_MISMATCH)` | `-` |
| `eng.1` | Manchester United vs Coventry City | `formal_kpi` | `tier1_sharp_consensus` | `high/none` | `2-1` / `2-1,1-1,2-0` / `home` / `over 3.25` | `未结算(RESULT_FIXTURE_IDENTITY_MISMATCH)` | `-` |
| `eng.1` | Leeds United vs Ipswich Town | `formal_kpi` | `tier1_sharp_consensus` | `none/none` | `2-0` / `2-0,1-0,2-1` / `home` / `under 2.75` | `未结算(RESULT_FIXTURE_IDENTITY_MISMATCH)` | `-` |
| `eng.1` | Aston Villa vs Crystal Palace | `formal_kpi` | `tier1_sharp_consensus` | `none/none` | `1-1` / `1-1,2-1,2-0` / `home` / `under 3.0` | `未结算(RESULT_FIXTURE_IDENTITY_MISMATCH)` | `-` |
| `eng.1` | AFC Bournemouth vs Hull City | `formal_kpi` | `tier1_sharp_consensus` | `none/none` | `2-0` / `2-0,1-0,2-1` / `home` / `under 2.75` | `未结算(RESULT_FIXTURE_IDENTITY_MISMATCH)` | `-` |
| `esp.1` | Rayo Vallecano vs Levante | `formal_kpi` | `tier1_sharp_consensus` | `none/none` | `1-1` / `1-1,2-1,1-0` / `home` / `under 2.75` | `未结算(RESULT_FIXTURE_IDENTITY_MISMATCH)` | `-` |
| `fra.1` | Lille vs AJ Auxerre | `formal_kpi` | `tier1_sharp_consensus` | `none/none` | `2-0` / `2-0,1-0,2-1` / `home` / `over 2.5` | `未结算(RESULT_FIXTURE_IDENTITY_MISMATCH)` | `-` |
| `ita.1` | Frosinone vs Internazionale | `formal_kpi` | `tier1_sharp_consensus` | `high/none` | `1-2` / `1-2,1-3,1-1` / `away` / `under 4.0` | `未结算(RESULT_FIXTURE_IDENTITY_MISMATCH)` | `-` |
| `eng.1` | Nottingham Forest vs Brighton & Hove Albion | `formal_kpi` | `tier1_sharp_consensus` | `none/none` | `1-1` / `1-1,0-1,1-2` / `away` / `under 2.5` | `未结算(RESULT_FIXTURE_IDENTITY_MISMATCH)` | `-` |
| `esp.1` | Villarreal vs Real Sociedad | `formal_kpi` | `tier1_sharp_consensus` | `high/none` | `1-1` / `1-1,2-1,2-2` / `home` / `over 3.25` | `未结算(RESULT_FIXTURE_IDENTITY_MISMATCH)` | `-` |
| `ger.1` | Eintracht Frankfurt vs Werder Bremen | `formal_kpi` | `tier1_sharp_consensus` | `high/none` | `1-1` / `1-1,2-1,2-2` / `home` / `over 3.25` | `未结算(RESULT_FIXTURE_IDENTITY_MISMATCH)` | `-` |
| `ita.1` | Napoli vs Lecce | `formal_kpi` | `tier1_sharp_consensus` | `high/none` | `2-0` / `2-0,2-1,3-0` / `home` / `over 3.25` | `未结算(RESULT_FIXTURE_IDENTITY_MISMATCH)` | `-` |
| `fra.1` | Strasbourg vs Lorient | `formal_kpi` | `tier1_sharp_consensus` | `none/none` | `1-1` / `1-1,1-0,2-1` / `home` / `under 2.5` | `未结算(RESULT_FIXTURE_IDENTITY_MISMATCH)` | `-` |
| `fra.1` | Paris FC vs Le Mans | `formal_kpi` | `tier1_sharp_consensus` | `none/none` | `2-0` / `2-0,2-1,1-0` / `home` / `under 3.0` | `未结算(RESULT_FIXTURE_IDENTITY_MISMATCH)` | `-` |
| `fra.1` | AS Monaco vs Angers | `formal_kpi` | `tier1_sharp_consensus` | `high/none` | `2-0` / `2-0,3-0,1-0` / `home` / `over 3.0` | `未结算(RESULT_FIXTURE_IDENTITY_MISMATCH)` | `-` |
| `fra.1` | Lens vs Le Havre AC | `formal_kpi` | `tier1_sharp_consensus` | `high/none` | `2-0` / `2-0,2-1,3-0` / `home` / `over 3.25` | `未结算(RESULT_FIXTURE_IDENTITY_MISMATCH)` | `-` |
| `eng.1` | Brentford vs Manchester City | `formal_kpi` | `tier1_sharp_consensus` | `watch/none` | `1-1` / `1-1,1-2,2-2` / `away` / `over 3.25` | `未结算(RESULT_FIXTURE_IDENTITY_MISMATCH)` | `-` |
| `esp.1` | Barcelona vs Celta Vigo | `formal_kpi` | `tier1_sharp_consensus` | `high/none` | `2-0` / `2-0,3-0,2-1` / `home` / `under 3.5` | `未结算(RESULT_FIXTURE_IDENTITY_MISMATCH)` | `-` |
| `jpn.1` | Gamba Osaka vs Yokohama F. Marinos | `formal_kpi` | `tier1_sharp_consensus` | `none/none` | `1-1` / `1-1,2-1,1-2` / `home` / `under 2.75` | `未结算(RESULT_FIXTURE_IDENTITY_MISMATCH)` | `-` |
| `aus.1` | Sydney FC vs Melbourne Victory | `formal_kpi` | `tier1_sharp_consensus` | `none/none` | `1-1` / `1-1,2-1,1-0` / `home` / `over 2.5` | `未结算(RESULT_FIXTURE_IDENTITY_MISMATCH)` | `-` |
| `jpn.1` | Machida Zelvia vs Fagiano Okayama | `formal_kpi` | `tier1_sharp_consensus` | `none/none` | `1-0` / `1-0,1-1,2-0` / `home` / `under 2.5` | `未结算(RESULT_FIXTURE_IDENTITY_MISMATCH)` | `-` |
| `jpn.1` | Kashiwa Reysol vs Avispa Fukuoka | `formal_kpi` | `tier1_sharp_consensus` | `none/none` | `2-0` / `2-0,1-0,2-1` / `home` / `over 2.5` | `未结算(RESULT_FIXTURE_IDENTITY_MISMATCH)` | `-` |
| `ned.1` | Heerenveen vs SC Cambuur | `formal_kpi` | `tier1_sharp_consensus` | `high/none` | `2-1` / `2-1,1-1,3-1` / `home` / `over 3.5` | `未结算(RESULT_FIXTURE_IDENTITY_MISMATCH)` | `-` |
| `ita.1` | Genoa vs Torino | `formal_kpi` | `tier1_sharp_consensus` | `none/none` | `1-1` / `1-1,1-0,0-0` / `home` / `over 2.25` | `未结算(RESULT_FIXTURE_IDENTITY_MISMATCH)` | `-` |
| `eng.2` | Burnley vs Preston North End | `formal_kpi` | `tier1_sharp_consensus` | `none/none` | `1-1` / `1-1,2-1,1-0` / `home` / `under 2.75` | `未完场` | `-` |
| `esp.1` | Osasuna vs Elche | `formal_kpi` | `tier1_sharp_consensus` | `none/none` | `1-1` / `1-1,1-0,2-1` / `home` / `over 2.25` | `未结算(RESULT_FIXTURE_IDENTITY_MISMATCH)` | `-` |
| `nor.1` | Sarpsborg FK vs SK Brann | `formal_kpi` | `tier1_sharp_consensus` | `high/none` | `1-1` / `1-1,2-1,2-2` / `home` / `over 3.5` | `未结算(RESULT_FIXTURE_IDENTITY_MISMATCH)` | `-` |
| `ned.1` | Go Ahead Eagles vs FC Twente | `formal_kpi` | `tier1_sharp_consensus` | `high/none` | `1-2` / `1-2,1-1,0-2` / `away` / `over 3.25` | `未结算(RESULT_FIXTURE_IDENTITY_MISMATCH)` | `-` |
| `ned.1` | Ajax Amsterdam vs FC Utrecht | `formal_kpi` | `tier1_sharp_consensus` | `high/none` | `2-0` / `2-0,2-1,3-1` / `home` / `under 3.75` | `未结算(RESULT_FIXTURE_IDENTITY_MISMATCH)` | `-` |
| `ita.1` | Lazio vs Atalanta | `formal_kpi` | `tier1_sharp_consensus` | `watch/none` | `1-1` / `1-1,2-1,2-2` / `home` / `over 3.25` | `未结算(RESULT_FIXTURE_IDENTITY_MISMATCH)` | `-` |
| `fra.1` | Troyes vs Lyon | `formal_kpi` | `tier1_sharp_consensus` | `none/none` | `1-1` / `1-1,0-1,1-2` / `away` / `under 2.5` | `未结算(RESULT_FIXTURE_IDENTITY_MISMATCH)` | `-` |
| `eng.1` | Newcastle United vs Sunderland | `formal_kpi` | `tier1_sharp_consensus` | `none/none` | `1-0` / `1-0,1-1,2-0` / `home` / `under 2.5` | `未结算(RESULT_FIXTURE_IDENTITY_MISMATCH)` | `-` |
| `eng.1` | Everton vs Fulham | `formal_kpi` | `tier1_sharp_consensus` | `none/none` | `1-1` / `1-1,1-0,2-1` / `home` / `under 2.5` | `未结算(RESULT_FIXTURE_IDENTITY_MISMATCH)` | `-` |
| `ger.1` | Schalke 04 vs Borussia Dortmund | `formal_kpi` | `tier1_sharp_consensus` | `none/none` | `1-1` / `1-1,1-2,0-2` / `away` / `under 3.0` | `未结算(RESULT_FIXTURE_IDENTITY_MISMATCH)` | `-` |
| `esp.1` | Athletic Club vs Real Madrid | `formal_kpi` | `tier1_sharp_consensus` | `watch/none` | `1-2` / `1-2,1-1,0-2` / `away` / `over 3.25` | `未结算(RESULT_FIXTURE_IDENTITY_MISMATCH)` | `-` |
| `por.1` | Rio Ave vs Casa Pia | `abstain` | `unknown` | `unavailable/unavailable` | `-` / `-` / `-` / `-` | `未完场` | `-` |
| `por.1` | Estrela vs Gil Vicente | `abstain` | `unknown` | `unavailable/unavailable` | `-` / `-` / `-` / `-` | `未完场` | `-` |
| `ned.1` | ADO Den Haag vs Excelsior | `formal_kpi` | `tier1_sharp_consensus` | `none/none` | `1-1` / `1-1,2-1,1-2` / `home` / `under 2.75` | `未完场` | `-` |
| `nor.1` | Tromso vs IK Start | `formal_kpi` | `tier1_sharp_consensus` | `none/none` | `2-1` / `2-1,1-1,2-0` / `home` / `under 3.0` | `未结算(RESULT_FIXTURE_IDENTITY_MISMATCH)` | `-` |
| `nor.1` | Kristiansund BK vs Lillestrom | `formal_kpi` | `tier1_sharp_consensus` | `high/none` | `1-1` / `1-1,2-1,1-2` / `home` / `over 3.25` | `未结算(RESULT_FIXTURE_IDENTITY_MISMATCH)` | `-` |
| `nor.1` | KFUM Oslo vs Fredrikstad | `formal_kpi` | `tier1_sharp_consensus` | `none/none` | `1-1` / `1-1,1-2,2-1` / `away` / `under 3.0` | `未结算(RESULT_FIXTURE_IDENTITY_MISMATCH)` | `-` |
| `fra.1` | Stade Rennais vs Brest | `formal_kpi` | `tier1_sharp_consensus` | `watch/none` | `1-1` / `1-1,2-1,1-2` / `home` / `over 3.0` | `未结算(RESULT_FIXTURE_IDENTITY_MISMATCH)` | `-` |
| `eng.1` | Tottenham Hotspur vs Arsenal | `formal_kpi` | `tier1_sharp_consensus` | `none/none` | `1-1` / `1-1,0-1,1-2` / `away` / `over 2.5` | `未结算(RESULT_FIXTURE_IDENTITY_MISMATCH)` | `-` |
| `ger.1` | SV Elversberg vs VfB Stuttgart | `formal_kpi` | `tier1_sharp_consensus` | `high/none` | `1-1` / `1-1,1-2,2-2` / `away` / `over 3.5` | `未结算(RESULT_FIXTURE_IDENTITY_MISMATCH)` | `-` |
| `ita.1` | Juventus vs Udinese | `formal_kpi` | `tier1_sharp_consensus` | `none/none` | `1-0` / `1-0,2-0,1-1` / `home` / `under 2.5` | `未结算(RESULT_FIXTURE_IDENTITY_MISMATCH)` | `-` |
| `usa.1` | Charlotte FC vs FC Cincinnati | `formal_kpi` | `tier1_sharp_consensus` | `watch/none` | `1-1` / `1-1,2-1,1-2` / `home` / `over 3.0` | `未完场` | `-` |
| `esp.1` | Getafe vs Valencia | `formal_kpi` | `tier1_sharp_consensus` | `none/none` | `1-1` / `1-1,0-0,1-0` / `home` / `under 2.0` | `未结算(RESULT_FIXTURE_IDENTITY_MISMATCH)` | `-` |
| `por.1` | Estoril vs Vitória de Guimaraes | `abstain` | `unknown` | `unavailable/unavailable` | `-` / `-` / `-` / `-` | `未完场` | `-` |
| `nor.1` | Hamarkameratene vs Sandefjord | `formal_kpi` | `tier1_sharp_consensus` | `none/none` | `1-1` / `1-1,2-1,1-2` / `home` / `under 2.75` | `未结算(RESULT_FIXTURE_IDENTITY_MISMATCH)` | `-` |
| `bra.copa_do_brazil` | Grêmio vs Palmeiras | `abstain` | `unknown` | `unavailable/unavailable` | `-` / `-` / `-` / `-` | `未完场` | `-` |
| `ita.1` | AC Milan vs Parma | `formal_kpi` | `tier1_sharp_consensus` | `watch/none` | `2-0` / `2-0,3-0,1-0` / `home` / `under 3.0` | `未完场` | `-` |
| `fra.1` | Marseille vs Nice | `formal_kpi` | `tier1_sharp_consensus` | `none/none` | `1-1` / `1-1,2-1,1-0` / `home` / `under 2.75` | `未完场` | `-` |
| `esp.1` | Atlético Madrid vs Real Betis | `formal_kpi` | `tier1_sharp_consensus` | `none/none` | `2-0` / `2-0,2-1,1-1` / `home` / `under 3.0` | `未完场` | `-` |
| `por.1` | FC Famalicao vs Académico de Viseu | `abstain` | `unknown` | `unavailable/unavailable` | `-` / `-` / `-` / `-` | `未完场` | `-` |
| `usa.1` | FC Dallas vs St. Louis CITY SC | `formal_kpi` | `tier1_sharp_consensus` | `none/none` | `1-1` / `1-1,2-1,1-0` / `home` / `under 2.75` | `未完场` | `-` |
| `usa.1` | Vancouver Whitecaps vs San Jose Earthquakes | `formal_kpi` | `tier1_sharp_consensus` | `watch/none` | `2-0` / `2-0,2-1,1-0` / `home` / `over 3.25` | `未完场` | `-` |

## 冻结市场诊断

### HS 低中预警与全批对照

低中预警包含冻结的 `none` 与 `watch`。覆盖率以全批冻结数为分母，大小球覆盖包含走盘。

| 分组 | 口径 | 全批覆盖 / 已完场 / 有原报价 | Top1 | Top3 | 胜平负 | 大小球全赢 |
| --- | --- | --- | --- | --- | --- | --- |
| 全批 | 全部可评 | 123/123（100.0%） / 15 / 122 | 3/14（21.4%），覆盖 11.4% | 11/14（78.6%），覆盖 11.4% | 11/14（78.6%），覆盖 11.4% | 8/11（72.7%），覆盖 14/123（11.4%） |
| 全批 | 正式 | 123/123（100.0%） / 15 / 122 | 3/10（30.0%），覆盖 8.1% | 7/10（70.0%），覆盖 8.1% | 8/10（80.0%），覆盖 8.1% | 4/7（57.1%），覆盖 10/123（8.1%） |
| HS 低中 | 全部可评 | 68/123（55.3%） / 12 / 68 | 2/12（16.7%），覆盖 9.8% | 10/12（83.3%），覆盖 9.8% | 9/12（75.0%），覆盖 9.8% | 8/9（88.9%），覆盖 12/123（9.8%） |
| HS 低中 | 正式 | 68/123（55.3%） / 12 / 68 | 2/8（25.0%），覆盖 6.5% | 6/8（75.0%），覆盖 6.5% | 6/8（75.0%），覆盖 6.5% | 4/5（80.0%），覆盖 8/123（6.5%） |
| HS 高 | 全部可评 | 31/123（25.2%） / 2 / 31 | 1/2（50.0%），覆盖 1.6% | 1/2（50.0%），覆盖 1.6% | 2/2（100.0%），覆盖 1.6% | 0/2（0.0%），覆盖 2/123（1.6%） |
| HS 高 | 正式 | 31/123（25.2%） / 2 / 31 | 1/2（50.0%），覆盖 1.6% | 1/2（50.0%），覆盖 1.6% | 2/2（100.0%），覆盖 1.6% | 0/2（0.0%），覆盖 2/123（1.6%） |
| HS 未知 | 全部可评 | 24/123（19.5%） / 1 / 23 | 0/0（-），覆盖 0.0% | 0/0（-），覆盖 0.0% | 0/0（-），覆盖 0.0% | 0/0（-），覆盖 0/123（0.0%） |
| HS 未知 | 正式 | 24/123（19.5%） / 1 / 23 | 0/0（-），覆盖 0.0% | 0/0（-），覆盖 0.0% | 0/0（-），覆盖 0.0% | 0/0（-），覆盖 0/123（0.0%） |

### 首选比分冻结概率分档

分档使用实际展示首选对应的冻结单格概率。覆盖率以全批冻结数为分母。

| 分组 | 口径 | 全批覆盖 / 已完场 / 有原报价 | Top1 | Top3 | 胜平负 | 大小球全赢 |
| --- | --- | --- | --- | --- | --- | --- |
| <10% | 全部可评 | 25/123（20.3%） / 4 / 25 | 1/4（25.0%），覆盖 3.3% | 3/4（75.0%），覆盖 3.3% | 4/4（100.0%），覆盖 3.3% | 1/3（33.3%），覆盖 4/123（3.3%） |
| <10% | 正式 | 25/123（20.3%） / 4 / 25 | 1/3（33.3%），覆盖 2.4% | 2/3（66.7%），覆盖 2.4% | 3/3（100.0%），覆盖 2.4% | 0/2（0.0%），覆盖 3/123（2.4%） |
| 10%–<15% | 全部可评 | 74/123（60.2%） / 10 / 74 | 2/10（20.0%），覆盖 8.1% | 8/10（80.0%），覆盖 8.1% | 7/10（70.0%），覆盖 8.1% | 7/8（87.5%），覆盖 10/123（8.1%） |
| 10%–<15% | 正式 | 74/123（60.2%） / 10 / 74 | 2/7（28.6%），覆盖 5.7% | 5/7（71.4%），覆盖 5.7% | 5/7（71.4%），覆盖 5.7% | 4/5（80.0%），覆盖 7/123（5.7%） |
| 15%–<20% | 全部可评 | 0/123（0.0%） / 0 / 0 | 0/0（-），覆盖 0.0% | 0/0（-），覆盖 0.0% | 0/0（-），覆盖 0.0% | 0/0（-），覆盖 0/123（0.0%） |
| 15%–<20% | 正式 | 0/123（0.0%） / 0 / 0 | 0/0（-），覆盖 0.0% | 0/0（-），覆盖 0.0% | 0/0（-），覆盖 0.0% | 0/0（-），覆盖 0/123（0.0%） |
| ≥20% | 全部可评 | 0/123（0.0%） / 0 / 0 | 0/0（-），覆盖 0.0% | 0/0（-），覆盖 0.0% | 0/0（-），覆盖 0.0% | 0/0（-），覆盖 0/123（0.0%） |
| ≥20% | 正式 | 0/123（0.0%） / 0 / 0 | 0/0（-），覆盖 0.0% | 0/0（-），覆盖 0.0% | 0/0（-），覆盖 0.0% | 0/0（-），覆盖 0/123（0.0%） |
| 未知 | 全部可评 | 24/123（19.5%） / 1 / 23 | 0/0（-），覆盖 0.0% | 0/0（-），覆盖 0.0% | 0/0（-），覆盖 0.0% | 0/0（-），覆盖 0/123（0.0%） |
| 未知 | 正式 | 24/123（19.5%） / 1 / 23 | 0/0（-），覆盖 0.0% | 0/0（-），覆盖 0.0% | 0/0（-），覆盖 0.0% | 0/0（-），覆盖 0/123（0.0%） |

### 大小球改边同场对照

同场配对使用原模型冻结的 `quarter_line_asymmetry_flip=True`、同一盘线和报价，以及经核验的 90 分钟赛果。

| 口径 | 改边 / 未改边 / 未知 | 可配对 / 改边 | 非走盘 | 现行（全赢 / 半赢 / 走 / 半输 / 全输） | 旧方向（同序） | 全赢率（现行 / 旧） | 净增全赢与全赢率差 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 全批 | 23 / 76 / 24 | 0/23（0.0%） | 0 | 0 / 0 / 0 / 0 / 0 | 0 / 0 / 0 / 0 / 0 | - / - | 证据不足 |
| 正式 | 0 / 10 / 0 | 0/0（-） | 0 | 0 / 0 / 0 / 0 / 0 | 0 / 0 / 0 / 0 / 0 | - / - | 证据不足 |

- 全批未配对包括缺少经核验的 90 分钟赛果 23 场。

### 冻结影子三比分同场对照

按首个符合报价和赛前冻结资格的 Sharp 版本锁定同场 D1 和影子方案。缺少合格版本的比赛以首次冻结留在全批覆盖。配对使用该版的有效比分矩阵与同一份认证的 90 分钟赛果。正式口径要求报价、赛前冻结和赛果资格均通过。HS 低中仅含 `none` 与 `watch`。

| 分组 | 口径 | 影子方案 | 已冻结方案 | 配对覆盖（口径 / 分组 / 全批） | D1 命中 | 影子命中 | 改分 / 改对 / 改错 | 净增与命中率差 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 全批 | 全部可评 | 冷门对冲 | 0/123 | 0/123（0.0%） / 0/123（0.0%） / 0/123（0.0%） | 0/0（-） | 0/0（-） | 0 / 0 / 0 | 证据不足 |
| 全批 | 全部可评 | 情景多样化 | 0/123 | 0/123（0.0%） / 0/123（0.0%） / 0/123（0.0%） | 0/0（-） | 0/0（-） | 0 / 0 / 0 | 证据不足 |
| 全批 | 正式 | 冷门对冲 | 0/10 | 0/10（0.0%） / 0/123（0.0%） / 0/123（0.0%） | 0/0（-） | 0/0（-） | 0 / 0 / 0 | 证据不足 |
| 全批 | 正式 | 情景多样化 | 0/10 | 0/10（0.0%） / 0/123（0.0%） / 0/123（0.0%） | 0/0（-） | 0/0（-） | 0 / 0 / 0 | 证据不足 |
| HS 低中 | 全部可评 | 冷门对冲 | 0/68 | 0/68（0.0%） / 0/68（0.0%） / 0/123（0.0%） | 0/0（-） | 0/0（-） | 0 / 0 / 0 | 证据不足 |
| HS 低中 | 全部可评 | 情景多样化 | 0/68 | 0/68（0.0%） / 0/68（0.0%） / 0/123（0.0%） | 0/0（-） | 0/0（-） | 0 / 0 / 0 | 证据不足 |
| HS 低中 | 正式 | 冷门对冲 | 0/8 | 0/8（0.0%） / 0/68（0.0%） / 0/123（0.0%） | 0/0（-） | 0/0（-） | 0 / 0 / 0 | 证据不足 |
| HS 低中 | 正式 | 情景多样化 | 0/8 | 0/8（0.0%） / 0/68（0.0%） / 0/123（0.0%） | 0/0（-） | 0/0（-） | 0 / 0 / 0 | 证据不足 |

- 全批 · 全部可评 · 冷门对冲未配对包括原模型未出预测 24 场、原冻结缺少影子方案 99 场。
- 全批 · 全部可评 · 情景多样化未配对包括原模型未出预测 24 场、原冻结缺少影子方案 99 场。
- 全批 · 正式 · 冷门对冲未配对包括原冻结缺少影子方案 10 场。
- 全批 · 正式 · 情景多样化未配对包括原冻结缺少影子方案 10 场。
- HS 低中 · 全部可评 · 冷门对冲未配对包括原冻结缺少影子方案 68 场。
- HS 低中 · 全部可评 · 情景多样化未配对包括原冻结缺少影子方案 68 场。
- HS 低中 · 正式 · 冷门对冲未配对包括原冻结缺少影子方案 8 场。
- HS 低中 · 正式 · 情景多样化未配对包括原冻结缺少影子方案 8 场。
