# 五大联赛第一阶段比分候选

`WCPP-LOCAL-MARKET-SHAPE-1` 已完成拟合和时间外复算，登记为独立研究候选。2025/26 和 2026/27 的 2,252 场中，候选与原版 Sharp 在 2,250 场共同出分。首选均中 294 场，三选分别中 767 和 778 场。在全部 86 场机构报价时点样本中，候选首选中 12 场，三选中 20 场，Sharp 三选中 19 场。首选优先的选型结果和留出表现支持继续使用现有活动版本。[协议、工件、全批逐场与验收报告](https://github.com/kaka597000/kaka597000-Football-Analysis-Data/tree/data/five-league-kpi-20261129/workspace-updates/20261129-five-league-kpi)

## 算法与来源

只用 2019/20 至 2023/24 的 8,955 场已完赛比赛建立比分分布。每场使用主报价机构的三个赛前市场变量，即去水后的主胜减客胜概率、平局概率、由实际大小球盘线及双侧赔率反推的进球均值。最后一项按亚洲盘分注结算换算，能够比较不同盘线。根据三个变量定位最接近的 384 场，按距离加权统计完整比分。首选与备选分别和 Sharp 的共识矩阵及结构矩阵混合，胜平负和大小球另行选权重。联赛外样本沿用 Sharp。结果字段经独立输入白名单隔离。[候选实现](../runtime/research_program/kpi_local_market_shape.py)

2024/25 选型只比较事先登记的固定权重。先比首选命中数，其次比每场固定展示的三个比分，最后选择数值较小的权重。两个方向头各按自己的命中目标选权重。1,752 场中 1,751 场可评，选出首选 0%、备选 40%、胜平负 0%、大小球 0%。备选命中从 600 增至 601。先将工件哈希及选择计数推送到数据仓，再读入独立评估文件。原项目此前已公布这些赛季和时点样本的结果，其证据等级为本候选日期外复核。[选型锁](https://github.com/kaka597000/kaka597000-Football-Analysis-Data/blob/d067c93bd2a5cbe26b377dfafa6aa99142f4ad14/workspace-updates/20261129-five-league-kpi/selection-lock.json)

历史收盘数据的实际来源盘线全部为 2.5，原始文件缺少机构发布时间。时点样本使用 The Odds API 归档响应中的分机构、分市场更新时间，并校验抓取、首冻、开球、常规时间完赛和结果来源。重放 Sharp 的历史输入按已绑定同一赛事和响应的具名机构分别汇集两市场。前向发行从原文重新核实赛事、同次采集、同书双市场、盘线、90 分钟及真实写入时间。旧 Sharp 的附加机构路径曾接受不同赛事或不同采集中的赔率行，原版依然作为可重复的对照。[严格取证](../runtime/research_program/kpi_coherent_capture.py) · [原版回放](../runtime/research_program/kpi_sharp_replay.py)

## 从两仓复现

以下命令在源码根目录运行。设置 `DATA` 为配对数据分支的目录，使用项目的 Python 3.12 隔离环境。输出路径使用新目录。生成器从既有原始档案重建输入，也可解压交付中的同名 JSONL 直接复算。

```bash
P="$DATA/workspace-updates/20261129-five-league-kpi"
R="$(mktemp -d)"
python scripts/kpi_market_history_inputs.py --data-root "$DATA" --output "$R/history.jsonl"
python scripts/kpi_market_certified_inputs.py --data "$DATA" --out "$R/cert.jsonl" --audit-out "$R/cert-audit.json"
python scripts/kpi_local_market_experiment.py split --history "$R/history.jsonl" --protocol "$P/protocol.json" --out "$R/splits"
python scripts/kpi_local_market_experiment.py fit --fit "$R/splits/fit.jsonl.gz" --selection "$R/splits/selection.jsonl.gz" --protocol "$P/protocol.json" --out "$R/artifact.json.gz"
cmp "$R/artifact.json.gz" "$P/artifact.json.gz"
for season in 2025-26 2026-27
do
  python scripts/kpi_local_market_experiment.py evaluate --cohort "$season" --input "$R/splits/$season.jsonl.gz" --artifact "$R/artifact.json.gz" --protocol "$P/protocol.json" --out "$R/scores"
done
python scripts/kpi_local_market_experiment.py evaluate --cohort certified_archive --input "$R/cert.jsonl" --artifact "$R/artifact.json.gz" --protocol "$P/protocol.json" --out "$R/scores"
```

认证样本默认重建的 80 场直接读取历史归档赛果原文，6 场读取当时的归档核验回执。给认证生成器加上 `--extra-results "$P/supplemental-results"` 能对最后 6 场的 ESPN 与 FotMob 原文也逐条验哈希。两个模式的预测输入和赛果一致。[补充结果证据](https://github.com/kaka597000/kaka597000-Football-Analysis-Data/tree/data/five-league-kpi-20261129/workspace-updates/20261129-five-league-kpi/supplemental-results)

每个评分文件分别记录首选、展示三选、90 分钟胜平负和实际盘口全赢。除逐场有效分母外，还记录全批分母、出分率、未结算及整盘走盘。共同可评场逐场比较两个方法的改对、改错与净值，置信区间以比赛日为单位重抽样。历史 B0 按其矩阵胜平负并列规则复算，另存正式发行按唯一最低价选胜平负的覆盖和计数。[配对评分器](../runtime/research_program/kpi_stage1_scorecard.py)

## 真实赛前首版

以下命令使用当下的真实时间，发行窗口、四场完整名单、工件、训练源码与原始证据均须与选型锁相符。后续新报价写入新的输入快照，所有尝试引用同一份计划和既有发行目录。缺价时写入带原因的尝试，首次正式预测只在开球前且证据合格时生成。首版将候选和 B0 共同冻结，同次证据保留 Sharp 作为第三条对照。

```bash
python scripts/issue_kpi_local_market.py --fixtures "$P/forward/prepared-fixtures.json" --artifact "$P/artifact.json.gz" --protocol "$P/protocol.json" --evidence-root "$P/forward" --out "$P/forward-issuance"
```
