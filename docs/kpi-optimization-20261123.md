# 首阶段命中率验收与盘口对照

2026年11月23日，北京时间。新登记复用原 65% 协议（`WCPP-KPI-REGISTRATION-1`），其首阶段目标为第一推荐精确比分 20%、每场三个比分 40%、胜平负 65%、实际盘口大小球全赢率 70%。首选优先。正式推荐按赛前实际首次展示的顺序结算，两个备选均须与首选及彼此不同。首选命中也计三选命中。每个指标分别列命中数、有效分母和全批覆盖，大小球单列五种结算，走盘从有效分母剔除。

同日曾启用的 V2 登记将胜平负锁在 60%。恢复相同批次及工件时沿用最早的有效登记与回执，复盘读取原记录的门槛。本页下方的历史比较及各研究协议沿用各自原始条件。研究轨的首次冻结和项目对用户实际展示的首次推荐分别统计。

## 运行入口

- 默认双模型入口附加独立盘口基线、严格全赢选边参照和实际 Test 近况输入诊断。盘口基线核验同一事件、同一次采集、同一家机构、带来源报价时点的两类市场。对比分分布的计算只使用盘口与泊松结构。
- `scripts/train_kpi_candidate.py` 分别拟合近期进失球和真实xG的进球率、盘口比分分布校准。训练使用目标日期前的比赛信息，按赛季固定切分。
- xG 拟合预检按完整拟合队列计算覆盖率。两队各自在目标赛日前最近六场同联赛比赛中至少有一对真实 xG/xGA，才覆盖该目标。每对必须来自同一来源，两个数均有效、非负且有限，实测 `0.0` 有效。报告另列目标场自身的赛后 xG，以及有盘口评价中回退到进球分支的场次。重建来源缺原始发布时间时，证据为回顾性日期代理。
- `scripts/forecast_kpi_candidate.py` 运行独立候选和盘口对照，并从同一赛前输入冻结两个首版。缺盘口时可记录合格近期数据的独立比分与胜平负预测，大小球记录缺项。
- `runtime/research_program/kpi_validation.py review` 校验首版冻结与终场证据，计算四指标、逐场净增、覆盖、真实盘口五类结算。组别中有待完赛样本时继续列出。

```bash
python scripts/train_kpi_candidate.py FIXTURES.jsonl --preflight-only
python scripts/train_kpi_candidate.py FIXTURES.jsonl --protocol PROTOCOL.json --out TRAINING
python scripts/train_kpi_candidate.py FIXTURES.jsonl --protocol PROTOCOL.json --out GOALS_ONLY --no-use-xg
python scripts/forecast_kpi_candidate.py --fixtures FUTURE.json --artifact ARTIFACT.json --out ISSUED
python runtime/research_program/kpi_validation.py review --plan PLAN.json --captures CAPTURE1.json CAPTURE2.json --results RESULTS.json --evidence-root EVIDENCE --out REVIEW.json
```

历史输入来自数据仓库本批归档，支持已规范化的 `.jsonl` 和 `.jsonl.gz`。工件保存所读取文件的 SHA-256。比赛概率证据通过 SHA-256 绑定到预测首版，复盘读取实际终场来源和真实盘线。

开启 xG 时，完整拟合队列的双队覆盖率必须严格大于 50%。预检在拟合或建立训练输出前打印 JSON。仅进球模式继续拟合进失球和盘口分支。

数据仓 `workspace-updates/20261123-kpi-optimization/source-assets.tar.gz` 中的 `normalized/closing-proxy-with-xg.jsonl.gz` 使用双方赛后总 xG。`normalized/closing-proxy.jsonl.gz` 是合并 Understat 前的版本。旧档的日期隔离重放与具有可核 xG 首次可用时刻的赛前输入分别列示。

新签发的普通 KPI 预测保存 `feature_triggered`、`form_component` 和 `fallback_reasons`。新工件若选中需要 xG 的配方，计划在赛前锁定 `required_feature`。一场都没有触发时，`kpi_validation.py review` 输出诊断并以非零状态退出。已触发但还未结算时，报告列出待结算场次。旧首版缺少使用记录时保留为未知。

## 样本与决定

五大联赛2019/20至2023/24拟合8,955场，7,222场连接真实历史 Understat xG。2024/25选型1,752场，2025/26作为此前已经分析过的复核赛季。2026/27截至11月8日500场用于冻结选型后的后续日期评价。历史收盘代理缺少当时的来源发布时间，大小球样本均为有来源价格的2.5球线。另复核80场已有真实盘口来源时点的比赛，含整数、半球与四分之一球盘口。该批赛果在本轮研究开始前已经复盘。

| 500场后续日期样本 | 第一比分 | 三选比分 | 胜平负 | 大小球全赢 |
|---|---:|---:|---:|---:|
| 首选命中优先选出的盘口基线 | 63/500 | 161/500 | 281/500 | 301/500 |
| 盘口比分分布校准 | 64/500 | 159/500 | 281/500 | 301/500 |
| 盘口校准加25%近期真实xG模型 | 64/500 | 154/500 | 276/500 | 305/500 |
| 仅用近期真实xG预测 | 56/500 | 143/500 | 248/500 | 285/500 |

500场的单项名义95%区间依次为10.0%至15.8%、28.3%至36.4%、51.8%至60.5%、55.8%至64.4%。两种加料方案在具体样本中均只多中1个第一比分，同时减少了三选命中。日期留出只支持当前研究结果。

先在新入口做独立赛前研究。第一轮真实赛前三场提取双方近六场xG，盘口报价来源时点缺失，大小球及盘口对照记缺项。四项目标待实战验收。固定高比分备选经1,752场复算，三选从540降到522，保留为研究。默认使用概率排序。真实前向预测、诊断和复盘可各自查到引用。
