# 默认接口优先采集流程

2026-10-29起执行。先定位比赛身份、北京时间开球及赛制，再按字段列所需数据。
先复用仍有效的历史/来源缓存，调用适用API，最后为实际缺项选择适合的驱动模型查询公开网页。
ESPN、FotMob公共JSON属于接口阶段；有apikey的接口不是唯一API。

```bash
python runtime/data_sources/cli.py --plan batch-plan.json \
  --cache-dir /workspace/WCPP/cache/api-first --out /workspace/WCPP/staging/本批次-api.json
```

批计划由主代理或其选定的驱动模型在核准赛事ID后构造，不把未知ID拼成看似真实的请求。
同一接口/参数只取一次，同日赛程、同联赛赔率按批复用；独立服务可并行，同服务串行。
API-Football默认至少间隔10秒。2026-10-30起可在计划中显式配置quota_policies，并传--quota-ledger共享SQLite路径，启用跨进程额度锁；未配置或历史脚本未迁移时仍仅有原限速，应同批单进程运行。预算必须按实际免费权限核实，示例quota-policy.example.json不包含已实测额度。
401/403/429或缺绑定在本批停止同服务后续请求；不重复探测已明确受阻的入口。
暂时不自动重试，网络失败保存原因后进入适用备用接口。状态与权限按当次证据判断，不把旧Free套餐结论永久化。

已提供安全读取适配：BSD、OpenFoot、5Dollar、football-data.org、API-Football/API-SPORTS、APIfootball.com、The Odds API、TheRundown、ESPN、FotMob。
5Dollar先查/status，竞彩参数固定types=jingcailottery；参数本身不证明权限。
APIfootball.com与API-Football是两个不同服务，不交叉发送密钥。
TheRundown使用官方`https://therundown.io`和`X-TheRundown-Key`，绑定`WCPP_THERUNDOWN_API_KEY`或`therundown`；受保护探针是`/api/v2/markets`。公开`/api/v2/sports`和`/api/v2/affiliates`成功不证明密钥有效。适配不等于开通账户权限、取得足球数据或自动纳入采集任务。
HTTP错误现保存固定`failure_kind`，区分Cloudflare品牌HTML阻断、普通HTML拒绝、JSON鉴权/套餐拒绝和限流；原`error_code`兼容保留，不保存错误正文。CF-Ray单独出现不足以判定Cloudflare阻断，分类也不代表已查出具体防火墙规则。最新两家403排查见[诊断记录](api-access-diagnosis-20261113.md)。
The Odds API的spreads保留原市场名，未独立验证前不称亚洲盘。
未适配接口仍可作为候选来源，但不能宣传已经自动接入；新增服务须先核实官方地址和鉴权方式。

计划示意（纯软件测试身份，不是真实赛事）：

```json
{
  "requests": {
    "summary": {"provider": "espn", "path": "/usa.1/summary", "params": {"event": "SYNTHETIC_ONLY"}, "ttl_seconds": 60}
  },
  "fields": [{
    "match_id": "SYNTHETIC_ONLY", "field": "fixture",
    "candidates": [{"request_id": "summary", "pointer": "/header",
      "identity_checks": [{"pointer": "/header/id", "equals": "SYNTHETIC_ONLY"}]}]
  }]
}
```

`fields[].candidates`依优先级排列；接口尚可满足字段时不请求下一级。
JSON Pointer和identity_checks由实际响应模式及独立核准的球队/比赛身份决定。
身份检查至少覆盖唯一赛事ID；不能只核一个球队名就混入其他日期、男女或年龄队列。
`value_checks`可要求确认首发标志等精确值，不能将previousLineup等历史阵容当本场首发。
赔率字段必须设置`requires_source_time=true`、`max_age_seconds`和候选`source_time_pointer`；查询时间不代替机构报价时间。

TTL建议：赛前首发60秒、赔率60秒；球队历史6小时并核查是否有新完赛、静态档案一天以上。
具体TTL写入计划，缓存校验哈希与查询时间；陈旧、未来或破损缓存不采用。
本程序不自动判定一份历史包是否已覆盖最新完赛，主代理须检查数据截止时间。
0值可能真实，不等于缺项；空列表、null、错误身份、缺失或陈旧报价时间均不能补齐字段。
伤停空列表不是健康证明，xG=0占位值和过程字段口径仍需独立核验。

结果的`api_evidence`仅表示取得可审查证据，状态始终是API_EVIDENCE_PENDING_REVIEW。
不自动确认官方首发、清洗入库、训练或改变模型输入。

## 网页缺项的模型路由

`web_gap_tasks` 在适用接口阶段结束后生成。`assigned_model` 给出计划分派的提供方模型 ID，`status` 为 `PLANNED_NOT_RUN`，等待主代理执行。实际使用的模型以调用回执为准。负责查询的模型保存原始来源、抓取时间、信息时间及未解决原因。

1. 字段上的 `web_gap_model` 优先。可填写提供方模型 ID，例如 `gpt-6-luna`。显式填写 `null` 时按该字段的有效难度自动路由。空白字符串会报错。
2. 字段省略 `web_gap_model` 且明确填写 `web_gap_difficulty` 为 `hard`、`breakthrough` 或 `routine` 时，按字段难度自动路由并覆盖批量模型。
3. 字段省略 `web_gap_model` 且难度省略或为 `null` 时，继承计划顶层的 `web_gap_model`。顶层的模型省略或为 `null` 时使用自动路由。

有效难度优先取字段上的 `web_gap_difficulty`，省略时继承批量难度。字段难度为 `null` 时清除继承的难度。自动路由将 `hard`、`breakthrough` 分派给 `gpt-6.2-astra`，将 `routine`、`null` 和旧计划缺省分派给 `gpt-6.2-sol`。接口缺项本身按现有难度处理。标记 `hard` 或 `breakthrough` 时在批次记录中说明具体难点。

显式指定或继承 `web_gap_model` 为 `gpt-6.2-astra` 时，该字段的有效难度须为 `hard` 或 `breakthrough`。冲突在联网前报出对应的字段下标。最终分派为 `gpt-6.2-sol` 时，`reasoning_effort` 为 `max`。Astra 和其他模型的 `reasoning_effort` 为 `null`，执行调用时省略该参数。

例如，批计划设置 `"web_gap_model": "gpt-6.2-sol"`，单个困难字段只需设置 `"web_gap_difficulty": "hard"` 即可自动分派 Astra。该字段也可同时显式指定 `"web_gap_model": "gpt-6.2-astra"`。

若字段API不存在/不覆盖，应把已知失败入口和覆盖证据记入本批，不虚构请求以通过程序。
本入口要求至少一个适用API候选；确无候选的字段由主代理另记NO_APPLICABLE_API后安排公开来源查询，禁止编造候选。
缺项查不到就如实保留，不无限搜索、不猜阵容或盘口；禁止中国体彩及镜像，澳客允许。

此修改提供默认批采集入口和执行规范，不会自动迁移散落在历史报告里的临时脚本。
既有双模型数值入口仍为runtime/predict_active.py，核验后的同批输入才交给它。
未用真实比赛验证整个分析耗时，不能据单次接口耗时承诺整批几分钟完成。

## API-Football 正式赔率采集通道（第三认证源）

`v3.football.api-sports.io` 已纳入 `runtime/quote_contract.py` 的 `CERTIFIED_QUOTE_SOURCE_HOSTS`（与 `api.the-odds-api.com`、`api.infersports.dev` 并列），可通过 `runtime/automation/api_football_market_snapshot.py` 采集赛前双市场（`Match Winner` 1X2 与 `Goals Over/Under` 大小球）快照并直接接入 `market_bridge.attach_market_bundle()`：

```bash
python -m runtime.automation.api_football_market_snapshot \
  --out <DATA_REPO>/market/runs/<YYYYMMDD>-<competition>-af-live \
  --competition <competition> \
  --date <YYYYMMDD>
```

- 密钥仅从环境变量 `WCPP_API_FOOTBALL_KEY`（或 `APIFOOTBALL`）读取并通过 `x-apisports-key` 请求头发送，严禁写入 URL 或返回正文。
- 严格保留 `response[].update` 作为上游报价时间（`quote_time_basis='provider_last_update'`），不以抓取时间替代，并继续执行 1 小时新鲜度上限与 401/403/429 及非空 `errors` 载荷同服务熔断。
- 必须同时保留 `/fixtures` 原始响应作为 `provider_event_evidence` 以绑定主客队名、联赛 ID、轮次阶段与开球时间；别名严格按 `provider='api-football'` 隔离，不与 `the-odds-api` 跨源混用。

## InferSports 多联赛俱乐部赔率采集通道（第二认证源扩展）

`api.infersports.dev` 现已通过 `runtime/quote_contract.py`（`INFER_LEAGUE_MAP`）与 `runtime/automation/infer_market_snapshot.py` 将覆盖范围从欧国联（`uefa.nations`）扩展至 24 项经实盘双源核验的俱乐部赛事（含五大联赛、次级联赛、荷甲、葡超、日职联、澳超、欧冠、欧协联等）：

```bash
python -m runtime.automation.infer_market_snapshot \
  --out <DATA_REPO>/market/runs/<YYYYMMDD>-<competition>-infer-live \
  --competition <competition> \
  --date <YYYYMMDD>
```

- 密钥仅从环境变量 `WCPP_INFERSPORTS_KEY`（或 `infer_yapan_zhishu`）读取并通过 `Authorization: Bearer` 发送，严禁写入 URL 或返回正文。
- 严格保留每条赔率行自身的 `as_of` 作为上游报价时间（`quote_time_basis='provider_as_of'`），不以抓取时间或响应级时间替代；`market_max_age_seconds` 强制受限于 `[1, 3600]`，并在单场多条大小球盘口同时返回时，按同机构在新鲜窗内优先选择最均衡主盘口（避免多盘口同时间戳触发歧义拒收）。
- 必须同时保留 `/v1/events` 原始分页响应作为 `provider_event_evidence` 以绑定联赛 ID、联赛简称、开球时刻、`scheduled` 状态及主客队名；别名严格按 `provider='infersports'` 同赛事隔离，并在 `/odds` 返回未绑定事件或 `401/403/429` 时立即停批。
- 5DollarFootball（`api.5dollarfootballapi.com`）于 2026-12-12 实盘核查 `community` 套餐确认：`/status`（`300/hour`）与 `/fixtures` 可查询五大联赛及日职联赛程，但 `/fixtures/{id}/odds` 当前 `closing` 盘口缺失报价时间戳，且 `/odds/history` 与非 `bet365` 机构查询均返回 `403 insufficient_plan`（需 `Ultra` 套餐）；按报价时间真实性契约暂不纳入正式实时赔率认证源。
