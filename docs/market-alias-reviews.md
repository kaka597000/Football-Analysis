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

2026 年 12 月 8 日北京时间 14:34 基于数据仓 `cfedb535d8c4f29b7782740b2856ee1518abf864` 补充登记欧冠（`uefa.champions` / `soccer_uefa_champs_league`）4 支俱乐部已核验别名：`Feyenoord Rotterdam`（`espn:142`）↔ `Feyenoord`、`Sporting CP`（`espn:2250`）↔ `Sporting Lisbon`、`Paris Saint-Germain`（`espn:160`）↔ `Paris Saint Germain`、`Slavia Prague`（`espn:494`）↔ `Slavia Praha`。

2026 年 12 月 9 日北京时间 15:54 基于数据仓 `ebd266a7085b5a817720ff039b2c1e5953000ad9`（`2026-12-09-ucl` 赛单）补充登记欧冠（`uefa.champions` / `soccer_uefa_champs_league`）3 支俱乐部已核验别名（注册表由 59 条增至 62 条）：`Slovan Bratislava`（`espn:521`）↔ `ŠK Slovan Bratislava`、`LASK Linz`（`espn:4411`）↔ `LASK`、`FC Porto`（`espn:437`）↔ `Porto`。

2026 年 12 月 10 日北京时间 14:28 基于数据仓 `2c8c8f63681bd6ed4c76731a550d4daa8d00ca73`（`2026-12-10-euro` 赛单及 `market/runs/20261210-uefa.europa-live/`、`market/runs/20261210-uefa.europa.conf-live/` 双源快照）补充登记欧联杯与欧协联共 27 场 30 支俱乐部已核验别名（审核记录由 62 条增至 89 条，球队规则由 68 条增至 98 条；已在国内联赛登记且跨赛事复用的 `AFC Bournemouth` `349`、`FC Twente` `152`、`Ajax Amsterdam` `139` 不重复录入）：
- 欧联杯（`uefa.europa` / `soccer_uefa_europa_league`，11 场 12 队）：`Ararat-Armenia`（`20024`）↔ `FC Ararat-Armenia`、`Hapoel Be'er`（`13083`）↔ `Hapoel Be'er Sheva`、`Jagiellonia Bialystok`（`11505`）↔ `Jagiellonia Białystok`、`Olympiacos`（`435`）↔ `Olympiakos Piraeus`、`Omonia Nicosia`（`617`）↔ `Omonoia FC`、`Viktoria Plzen`（`11706`）↔ `Viktoria Plzeň`、`Besiktas`（`1895`）↔ `Besiktas JK`、`Lech Poznan`（`2990`）↔ `Lech Poznań`、`Ferencvaros`（`622`）↔ `Ferencváros TC`、`Levski Sofia`（`490`）↔ `PFC Levski Sofia`、`Union St.-Gilloise`（`5807`）↔ `Union Saint-Gilloise`、`RB Salzburg`（`2790`）↔ `Salzburg`。
- 欧协联（`uefa.europa.conf` / `soccer_uefa_europa_conference_league`，16 场 18 队）：`Kairat Almaty`（`2528`）↔ `FC Kairat`、`F.C. København`（`909`）↔ `FC Copenhagen`、`Inter D'Escaldes`（`20703`）↔ `Inter Club d'Escaldes`、`Iberia 1999`（`20025`）↔ `FC Iberia 1999`、`CSKA Sofia`（`10834`）↔ `PFC CSKA Sofia`、`Lincoln Red Imps`（`17856`）↔ `Lincoln Red Imps FC`、`Panathinaikos`（`443`）↔ `Panathinaikos FC`、`Braga`（`2994`）↔ `SC Braga`、`Jablonec`（`7922`）↔ `FK Jablonec`、`AGF`（`7853`）↔ `AGF Aarhus`、`Egnatia`（`21943`）↔ `KF Egnatia`、`Kauno Zalgiris`（`20028`）↔ `FK Kauno Žalgiris`、`KAA Gent`（`3611`）↔ `Gent`、`FC Nordsjælland`（`3101`）↔ `FC Nordsjaelland`、`Heart of Midlothian`（`262`）↔ `Hearts`、`Borac Banja Luka`（`20710`）↔ `FK Borac Banja Luka`、`Pafos`（`22281`）↔ `Pafos FC`、`Sint-Truidense`（`936`）↔ `Sint Truiden`。

2026 年 12 月 12 日北京时间 14:30 基于 2026-27 赛季日职联第 19 轮全 20 队 ESPN 赛程原件与 API-Football `/fixtures` 原始响应（其中 12 月 12 日两场并关联数据仓 `53e72548b1a2e6516b7937b0c139b1cae7902b52`）补充登记日职联（`jpn.1` / `provider: "api-football"` / `provider_league_id: 98`）全部 6 支存在队名或大小写逐字差异的俱乐部已核验别名（审核记录由 89 条增至 95 条，球队规则由 98 条增至 104 条，严格与 `the-odds-api` 提供方隔离）：
- `Tokyo Verdy 1969`（`3393`）↔ `Tokyo Verdy`、`Shimizu S-Pulse`（`7104`）↔ `Shimizu S-pulse`、`V-Varen Nagasaki`（`19001`）↔ `V-varen Nagasaki`、`JEF United Ichihara-Chiba`（`7111`）↔ `JEF United Chiba`、`Kashima Antlers`（`7115`）↔ `Kashima`、`Urawa Red Diamonds`（`3385`）↔ `Urawa`。
- 同步在 `runtime/automation/market_snapshot.py` 中对 ESPN `jpn.1` 2026-27 常规赛放行精确白名单条件：仅当 `competition == 'jpn.1'`、`event.season.slug == 'regular-season'`、联赛 `season.type.name == 'Regular Season'`（忽略大小写）且无非正赛标记、且 `type` 为非季后赛正整数并与事件 `season.type` 一致时，方视为常规赛（其余联赛与任何非正赛标记仍保持 fail-closed 拒绝）。

2026 年 12 月 12 日北京时间 21:58 基于数据仓 `ade6f1e91c79d846d478282a2ebfaeef66ae83c7` 留存的五大联赛 ESPN 赛程原件与 InferSports `/v1/events`（`date=2026-12-12&timezone=UTC`）原始响应，补充登记 `provider: "infersports"` 13 场共 18 支俱乐部已核验别名（审核记录由 95 条增至 108 条，球队规则由 104 条增至 122 条，严格按 `provider: "infersports"` 与同赛事 `cohort` 隔离，不与 `the-odds-api` 或 `api-football` 混用）：
- 德甲（`ger.1` / `lg_PGYWSDEA` / `GER`，5 场 9 队）：`Borussia Dortmund`（`124`）↔ `Dortmund`、`FC Augsburg`（`3841`）↔ `Augsburg`、`FC Cologne`（`122`）↔ `Koln`、`SC Paderborn 07`（`3307`）↔ `Paderborn`、`SV Elversberg`（`10388`）↔ `Elversberg`、`VfB Stuttgart`（`134`）↔ `Stuttgart`、`1. FC Union Berlin`（`598`）↔ `Union Berlin`、`Borussia Mönchengladbach`（`268`）↔ `Monchengladbach`、`Eintracht Frankfurt`（`125`）↔ `Frankfurt`。
- 英超（`eng.1` / `lg_T9268DXK` / `ENPL`，2 场 3 队）：`Ipswich Town`（`373`）↔ `Ipswich`、`Newcastle United`（`361`）↔ `Newcastle`、`Leeds United`（`357`）↔ `Leeds`。
- 西甲（`esp.1` / `lg_PYBWSDEA` / `SPA`，3 场 3 队）：`Rayo Vallecano`（`101`）↔ `Vallecano`、`Málaga`（`99`）↔ `Malaga`、`Racing Santander`（`87`）↔ `R.Santander`。
- 法甲（`fra.1` / `lg_CNSP3BPA` / `FRA`，3 场 3 队）：`Paris Saint-Germain`（`160`）↔ `Paris Saint Germain`、`Le Havre AC`（`3236`）↔ `Le Havre`、`Nice`（`2502`）↔ `OGC Nice`。

## 俱乐部精确 `espn_id` 跨赛事复用规则及生效时间

为避免已在国内联赛核验登记的俱乐部在欧冠、欧联、欧协联或国内杯赛重复触发 `RAW_EVENT_TEAM_MISMATCH`，采集（`market_snapshot`）、桥接（`market_bridge`）、报价认证（`quote_contract`）、冻结（`predict_active`）与复盘（`single_model_review` / `archive_and_review`）共用一套受控跨赛事俱乐部别名复用规则（fail-closed，任一条件不满足即拒绝）：

1. **独立生效时间门控（零历史回溯）**：常量 `CLUB_CROSS_COMPETITION_ALIAS_EFFECTIVE_AT = 2026-12-08T14:34:00+08:00`。仅当赛前 `cutoff >= max(rule.reviewed_at, CLUB_CROSS_COMPETITION_ALIAS_EFFECTIVE_AT)` 时允许跨赛事复用；早于该时刻的所有历史冻结与回放保持严格同 `cohort` 语义。
2. **同提供方隔离**：仅允许同一提供方 `the-odds-api` 内部复用，严禁跨提供方（如 `the-odds-api` 与 `infersports` 互用）。
3. **仅限俱乐部赛事**：来源规则的 `cohort` 与目标 `competition` 均须为俱乐部赛事，显式排除所有国家队赛事（`uefa.nations`、`fifa.world`、`uefa.euro`、`conmebol.america`、`afc.asian`、`caf.nations` 等）；`uefa.nations` 保持 PR39 锁定的 `ALIAS_REGISTRY` 与 `ALIAS_REVIEW_SHA256` 原样不变。
4. **强制精确 `espn_id` 绑定**：目标球队必须具备非空且经核验的 `espn_id` 且与 `rule.espn_id` 精确一致；缺少 `espn_id` 时禁止凭队名跨赛事匹配。
5. **队名一致性**：目标球队若带有 `espn_name`，须与 `rule.espn_name` 一致（忽略大小写与首尾空白），且原始报价队名须与 `rule.provider_name`（或 `rule.espn_name`）一致；禁止交换主客、禁止模糊匹配。
6. **冲突与歧义拒绝**：同一提供方下同一 `espn_id` 若存在多条有效规则映射到不同 `provider_name`（或 `espn_name`），或多个不同 `espn_id` 指向同一原始队名，或同场两条跨赛事规则指向同一原始队名，均直接拒绝复用而非“先到先得”。
7. **原始审计元数据留存**：命中跨赛事复用时，在 `verify_raw_event_binding`、`quote_audit`、`quote_time_authenticity` 与 `market_snapshot` 的 `identity_alias_review` 中如实保留原规则的 `version`、原 `cohort` 与 `reviewed_at`（不伪造当前赛事为 `cohort`）。

## 赛事目录

北京时间 2026 年 12 月 5 日 17:47，The Odds API 的完整目录（含非活跃项目）返回 188 项，其中足球 68 项。响应 SHA-256 为 `195bf3037c8b3f46c6bba869cb5e40f463b0b218e4c55b2dd7b5917bb4ddeada`。[官方接口说明](https://the-odds-api.com/liveapi/guides/v4/#get-sports)

| 项目赛事 | 官方比赛市场键，或此次查核结果 |
| --- | --- |
| 世界杯正赛 `fifa.world` | `soccer_fifa_world_cup` |
| 芬超 `fin.1` | `soccer_finland_veikkausliiga` |
| 解放者杯 `conmebol.libertadores` | `soccer_conmebol_copa_libertadores` |
| 沙特联 `ksa.1` | `soccer_saudi_arabia_pro_league` |
| 亚冠精英 `afc.champions`、亚冠二级 `afc.cup`、荷兰杯 `ned.cup`、韩 K2 `kor.2` | 完整目录未列出独立赛事键。固定数据仓中的相关报价来自 InferSports，下一次可按导出行中的联赛 ID 和名称单独审核。 |
