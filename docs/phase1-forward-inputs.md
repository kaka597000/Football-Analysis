# 第一阶段前瞻输入采集与冻结

从下一场尚未开赛的五大联赛开始，保留射门、官方首发和盘口的原始响应。每份资料同时有来源字节、SHA-256、本地首次收件时间和对应比赛。冻结包仅供后续独立研究，当前模型与测试模型的输出另行签发。

## 执行

采集器先把无凭据的原始公开响应和请求回执落到本地。一次 `ingest` 接收一份原文。同一场、同一来源、同一时间和同一字节的重复运行返回同一回执。首次接收时会固定这场的比赛、队伍、历史赛程、官方域名与采用的模型版本。源文件从收件目录复制到按内容哈希命名的证据库。每波快照均用仓库现有的锁和不可覆盖的原子发布函数写入。

```bash
python scripts/phase1_forward_intake.py ingest --plan local/plan.json --capture local/capture.json --evidence-root local/evidence --store local/forward-evidence
python scripts/phase1_forward_intake.py freeze --plan local/plan.json --hours 24 --store local/forward-evidence
python scripts/phase1_forward_intake.py freeze --plan local/plan.json --hours 6 --store local/forward-evidence
python scripts/phase1_forward_intake.py freeze --plan local/plan.json --hours 1 --store local/forward-evidence
python -m unittest -v runtime/research_program/test_phase1_forward_intake.py
```

`--hours` 是距开球的目标小时数。先在 T−24、T−6、T−1 各窗口截止前收件，再在该窗口结束后、开赛前组装快照。回执中 `first_seen_at` 由本机运行时填入。快照单列波次截止 `as_of` 和实际组装时间 `assembled_at`，均为北京时间。例如北京时间 22:00 开球，21:01 才首次收到的名单会在 T−60 快照中留空。刷新同一波次会读回第一份封存结果。赛后可以核验原件和读取已有快照。

## 比赛计划与回执

下面是面向程序的结构示例，比赛和球队 ID 均为演示值。目标与既往赛程使用一个事前选定的比赛日期时区，默认北京时间。机器回执中每个时刻都含真实时区偏移。

```json
{
  "schema": "WCPP-PHASE1-FORWARD-INPUT-1",
  "match_id": "fixture-42", "home_id": "club-H", "away_id": "club-A",
  "game_date": "2030-02-10", "kickoff_at": "2030-02-10T22:00:00+08:00",
  "calendar_timezone": "Asia/Shanghai",
  "official_hosts": {"club-H": ["home-club.example.org"], "club-A": ["away-club.example.org"]},
  "market_identity": {"event_id": "event-42", "sport_key": "soccer_epl", "home_name": "Home", "away_name": "Away"},
  "history": [{
    "match_id": "prior-19", "home_id": "club-H", "away_id": "club-C",
    "game_date": "2030-02-02", "kickoff_at": "2030-02-02T22:00:00+08:00",
    "provider_match_id": "190", "provider_home_id": "10", "provider_away_id": "30", "provider_league_id": "47"
  }],
  "models": {}
}
```

`history` 按完整的同赛季联赛已完赛赛程登记双方最近六场。先从赛程确定成员，再检查逐场数据。每次射门采集通过 `prior_match_id` 引用其中一条。所有入选历史日期严格早于目标日期。同日和目标比赛自身都无法进入历史特征。仅有一个历史文件时，快照会分别保留逐脚数据、覆盖的比赛 ID 和空的六场均值。

每个收件清单均包含以下字段。SHA-256 对文件的原始字节计算。路径相对 `--evidence-root`，URL 使用实际公开且不携带凭据的地址。

```json
{
  "kind": "fotmob", "prior_match_id": "prior-19",
  "url": "https://www.fotmob.com/api/data/matchDetails?matchId=190",
  "requested_at": "2030-02-09T21:55:00+08:00",
  "captured_at": "2030-02-09T21:55:02+08:00",
  "file": "fotmob-190.json", "sha256": "<原文64位十六进制SHA-256>"
}
```

## 原文适配与缺项

| 数据 | 接受的本地原文 | 数值与缺项 |
|---|---|---|
| FotMob 逐脚 xG | `kind=fotmob`，比赛详情提供双方原生 ID、联赛、开球时刻、常规时间终场和 `content.shotmap.shots`。每脚保留射门 ID、球队、半场、分钟、补时、原始行序、xG 与点球状态。 | 普通 xG、非点球 xG 和两队对手值分别汇总。缺 xG 或点球状态时保留空值和计数。空射门表不能证明双方零 xG。 |
| 开源 xG | `kind=open_xg`，计划 `models.open_xg` 先登记 `version,sha256,artifact_file,source_hosts,repository_url,revision,license,trained_through`。模型文件与收件原文分别校验。原文包含 `match_id,home_id,away_id,game_date,kickoff_at,status=FT90,complete=true,model_version,model_sha256,shots`。每脚使用 `id,team_id,period,minute,added_minute,xg,penalty`。 | 独立输出六场覆盖、场均非点球 xG 与 xGA。不跨提供方拼接窗口。FotMob 行序、评论序号和自制开放模型的序列字段都只能描述记录。本入口的这两类源统一标记 `possession_eligible=false`。原生控球证据走已有的完整事件校验入口。 |
| 双方官方首发 | `kind=official_xi` 的回执增加 `team_id`。原始官方 JSON 的默认字段为 `match_id,team_id,confirmed,published_at,starters`。球队或联赛官方服务器的域名由计划 `official_hosts` 登记。每方需有 11 名不同的球员 ID。 | 计划可以按球队声明 `official_json`，用 `paths` 中的字段路径数组定位原 JSON 的对应值，`player_id_path` 指向名单项里的球员 ID，`event_id` 与 `team_id` 登记原生身份。来源晚到、预测首发或发布时间冲突会影响可用性。 |
| 先前球员强度 | `kind=ratings` 的输入使用与开源模型相同的版本和字节校验，注册键为 `models.ratings`，另声明 `scale`。评分包包含 `ratings_by_team[team][player]`、`model_version,model_sha256,built_at,inputs_through,scale`。 | 原始数据截至日和模型训练截至日均早于目标日。双方 11 人分别映射到同版本、同量表后才输出球队均值和主减客差值。列明未覆盖球员，缺评分的均值留空。 |
| 多机构、多盘线 | `kind=market` 接收 The Odds API 单场原文。校验赛事、球队顺序和开球。支持 `h2h,totals,alternate_totals,spreads,alternate_spreads`。市场时钟取各市场的 `last_update`。 | 同一原生市场记录内具备完整报价才成对。大小球两侧同线，亚盘换算到主队视角后同线。分机构、市场与盘线建轨迹，取该波截止前一小时内的最新有效报价。同价位有冲突时留空。相邻两波同轨可算十进制价格差。 |

其他来源无法提供官方 JSON、原始射门轨迹、完整序列归属或机构原生时钟时，该字段继续登记缺项。俱乐部实际端点和身份映射须事前核验，域名白名单由采集方维护。SHA-256 证明留存文件与读取文件一致。发布真实性取决于已核实的来源与采集回执。

## 验收与后续实盘

每波文件路径为 `<store>/<比赛ID摘要>/T-24.json`、`T-6.json`、`T-1.json`。包内 `receipts` 逐份关联观测，`market_paths` 显示各盘口波次，`recent_six` 列出预定和实际覆盖的比赛 ID，`missing` 列出不足项。不可重算的已登记预测继续用其原工件。

离线测试可重复构造官方双方首发、11 人先前评分、点球和非点球以及同一机构的三次变价，验证 T−60 主客强度差和双边盘口变化。另覆盖 T−59 才收到的早期发布记录、缺报价时钟、跨盘报价、来源摘要不符、未登记模型和赛后新入库。首次真实前瞻批次须同时追加全赛程分母、首次预测记录和赛后客观结果，再并列复核全批及精选三场命中率。
