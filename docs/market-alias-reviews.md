# 导出待审核的盘口身份

在源码仓根目录运行以下命令，传入数据仓的签发目录。工具将 UTF-8 JSON 写到标准输出。

```shell
python -B scripts/export_market_alias_candidates.py --freeze-root ../kaka597000-Football-Analysis-Data/forecasts/issued-analyses > market-alias-candidates.json
```

如果冻结引用相对路径的原始响应，可用 `--evidence-root` 指定这些文件的根目录。工具首先校验冻结文件和每条修订链，只读取签发时已经标记为 `ABSTAIN` 且带有目标原因的版本。每条报价都按原截止时点核验各自的辅助身份凭证，再按提供方、事件 ID 和主报价响应 SHA-256 合并。同组原因取并集，两个不同的修订保留各自的 `freeze_id`。

若同组的已核验原件对主客、联赛或开球时刻等事件身份信息有冲突，整行标为 `unavailable`，提供方队名和赛事字段留空。InferSports 内嵌身份对象显式声明的 `id` 或 `event_id` 与目标矛盾时，原因中会保留 `RAW_EVENT_ID_MISMATCH`。相同身份的重复报价合并为一行，调换顺序得到同一核验结论。

| 输出字段 | 如何核查 |
| --- | --- |
| `freezes_scanned`、`flagged_freezes` | 已校验的冻结版本数、命中筛选条件的冻结版本数。一份冻结可对应多份原始响应。 |
| `frozen_reasons`、`raw_reasons` | 前者取签发时记录的目标原因，后者在原截止时点重验已留存的报价与事件，可以同时发现队名不符和赛事缺映射。 |
| `fixture_home/away`、`espn_home/away` | 保留主客方向。ESPN 比赛优先使用可校验的赛程原件；API-Football 比赛的 ESPN 字段为 `null`。 |
| `provider`、`provider_event_id`、`provider_home/away` | 按原提供方及精确事件 ID 定位双方。出现冲突事件、缺原件或 SHA 校验失败时，提供方队名留空，保留待审行。 |
| `source_sha256`、`evidence_status` | 前者是冻结报价声明的原件哈希。`verified` 表示已校验原件并定位到双方名称；球队同一性仍需审核。 |
| `sport_key`、`provider_league_id/name` | The Odds API 提供赛事键。InferSports 提供自己的联赛 ID 和名称，两类标识分别保留。 |

## 审核与生效时点

核对同一赛事、开球时刻、ESPN 事件 ID、双方 ESPN 球队 ID、主客次序及盘口方原文后，把已确认的别名登记进 `configs/market-team-alias-reviews.json`。填入实际审核时间和来源 SHA-256。`phase` 记录取证阶段，现有报价契约按提供方、赛事及赛前截止时点读取审核表。杯赛使用自己的赛事代码。

2026 年 12 月 5 日北京时间 17:58 完成这一批审核，覆盖 10 项国内联赛及德国杯、意大利杯。科隆的提供方原文为 `1. FC Köln`。正式报价对 `St. Louis CITY SC` / `St. Louis City SC`、`Mito Hollyhock` / `Mito HollyHock` 已能忽略大小写做精确比较；这两条也为逐字比较的采集入口留有凭据。韩 K1 的盘口源可查，11 场已查原始事件缺少能核对的 ESPN 国内赛程和球队 ID，本批未登记韩 K1 别名。

## 赛事目录

北京时间 2026 年 12 月 5 日 17:47，The Odds API 的完整目录（含非活跃项目）返回 188 项，其中足球 68 项。响应 SHA-256 为 `195bf3037c8b3f46c6bba869cb5e40f463b0b218e4c55b2dd7b5917bb4ddeada`。[官方接口说明](https://the-odds-api.com/liveapi/guides/v4/#get-sports)

| 项目赛事 | 官方比赛市场键，或此次查核结果 |
| --- | --- |
| 世界杯正赛 `fifa.world` | `soccer_fifa_world_cup` |
| 芬超 `fin.1` | `soccer_finland_veikkausliiga` |
| 解放者杯 `conmebol.libertadores` | `soccer_conmebol_copa_libertadores` |
| 沙特联 `ksa.1` | `soccer_saudi_arabia_pro_league` |
| 亚冠精英 `afc.champions`、亚冠二级 `afc.cup`、荷兰杯 `ned.cup`、韩 K2 `kor.2` | 完整目录未列出独立赛事键。固定数据仓中的相关报价来自 InferSports，下一次可按导出行中的联赛 ID 和名称单独审核。 |
