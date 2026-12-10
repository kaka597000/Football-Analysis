# 无人值守采集与任务入口映射

用户授权：2026-10-30，北京时间。此授权允许本方案的有界自动任务，覆盖旧“不新增定时任务”的约束。

## 任务用途—调用入口—固定源码版本—产物位置映射（2026-12-02 对齐）

主仓 `Football-Analysis`（`main`）已收敛为单一活动预测内核 **`WCPP-SHARP-KERNEL-1`**，`runtime/automation/run.py` 仅保留 `collect` 入口；数据仓 `kaka597000/kaka597000-Football-Analysis-Data` 中既有的历史锁定研究工作流继续固定在各自历史提交上运行，不混同于当前内核主线，也不做一刀切覆盖。

| 类别 | 任务用途 | 调用入口 | 固定源码版本（`Football-Analysis`） | 产物位置（`Football-Analysis-Data`） |
| --- | --- | --- | --- | --- |
| 当前内核主线 | 赛前 18–20 小时初盘零浪费定时留底（默认关闭，需仓库变量 `WCPP_EARLY_MARKET_ENABLED == 'true'` 或手动 `workflow_dispatch`） | `.github/workflows/early-market-snapshot.yml` → `python -m runtime.automation.collect_early_market --market-runs-dir ../data-repo/market/runs` | 主仓 `main` 当前提交 | `market/runs/<YYYYMMDD>-<competition>-early-<HHMMZ>/` |
| 当前内核主线 | 主仓手动备用公开采集（默认关闭，需仓库变量 `WCPP_UNATTENDED_ENABLED == 'true'`） | `.github/workflows/unattended.yml` → `python -m runtime.automation.run collect --state-dir ../private-state` | 主仓 `main` 当前提交 | `raw/`、`runs/*-collect.json`、`normalized-results.jsonl` |
| 当前内核主线 | 单模型赛前预测与追加冻结 | `python runtime/predict_active.py` / `runtime/prediction_service.py`（配合 `runtime/automation/market_snapshot.py`、`market_bridge.py`） | 主仓 `main` 当前提交 | `forecasts/issued-analyses/`、`forecasts/slates/` |
| 当前内核主线 | 追加归档与 90 分钟赛后分桶复盘 | `python runtime/single_model_review.py` / `python scripts/archive_and_review.py` | 主仓 `main` 当前提交 | `forecasts/issued-analyses/`、`forecasts/slates/`、`forecasts/reviews/` |
| 历史锁定研究（不改动） | 数据仓定时公开赛果采集 | 数据仓 `.github/workflows/unattended.yml`（`mode=collect`）→ `python -m runtime.automation.run collect --state-dir ../private-state --max-collection-seconds 90` | 固定提交 `fbed25e9648e4ba4061042b7f97b6a2f23f1213c` | `raw/`、`runs/*-collect.json`、`normalized-results.jsonl` |
| 历史锁定研究（不改动） | 数据仓定时旧版候选训练 | 数据仓 `.github/workflows/unattended.yml`（`mode=train` / `37 2 * * *`）→ `python -m runtime.automation.run train --state-dir ../private-state --max-collection-seconds 90` | 固定提交 `6639867d502a2dfe53a9a235c8761f8ee6b91533` | `candidates/`、`runs/*-train.json`、`latest-training.json`、`candidate-index.json` |
| 历史锁定研究（不改动） | 数据仓前向研究叠加（Transformer / 市场信号等） | 数据仓 `.github/workflows/unattended.yml` 各叠加步骤 | 各自锁定提交（如 `0751528579d97587fb649ebea6ad51d148de804b`、`7c4b833c94426347941667cff540e6d78405485e`） | `workspace-updates/20261118-*` |

> **治理边界**：主仓 `.github/workflows/unattended.yml` 与 `.github/workflow-templates/unattended-private.yml` 仅暴露 `main` 上合法的 `collect` 模式；历史双模型/旧训练代码与参数仍保留在各自历史提交及 Git 标签 `archive/pre-single-model-cleanup` 中。

## 赛前初盘定时留底与冻结挂载规范（2026-12-09 生效）

1. **赛前 18–20 小时初盘自动留底（不冻结预测）**：
   - 由主仓 `.github/workflows/early-market-snapshot.yml` 定时执行 `python -m runtime.automation.collect_early_market --market-runs-dir ../data-repo/market/runs --min-hours 16 --max-hours 22`，覆盖五大联赛、欧战三大俱乐部赛事（`uefa.champions`、`uefa.europa`、`uefa.europa.conf`）及 `market_snapshot.SCOPES` 其余活跃赛事。
   - **三档调度**（需设置仓库变量 `vars.WCPP_EARLY_MARKET_ENABLED == 'true'` 启用定时，错开 GitHub Actions 整点/半点高峰拥堵槽，支持随时 `workflow_dispatch` 手动验证，无缝覆盖周末 `16:13–次日 06:17 BJT` 全部黄金档）：
     - `17 0 * * *`（每日 `00:17 UTC`，即每日 `08:17 BJT`）：覆盖次日凌晨 `00:17–06:17 BJT`（含 `01:45 / 04:00 BJT`）欧冠与欧洲晚场初盘；
     - `13 16 * * 5,6`（周五/周六 `16:13 UTC`，即周六/周日 `00:13 BJT`）：覆盖周末 `16:13–22:13 BJT` 五大联赛早场初盘；
     - `43 20 * * 5,6`（周五/周六 `20:43 UTC`，即周六/周日 `04:43 BJT`）：覆盖周末 `20:43–次日 02:43 BJT` 中晚场初盘（补齐 `22:00–00:30 BJT` 档期）。
   - **零额度浪费与幂等去重**：先仅拉取免费 ESPN scoreboard 筛查落入 `[now + 16h, now + 22h]` 窗口的合规未开赛场次；无命中赛事直接跳过（0 Odds API 消耗）；若数据仓 `market/runs/` 已存在同赛事+同 UTC 日期且 `status == "VALIDATED"` 的 `-early` 目录亦自动跳过。仅对新目录执行 `git add market/runs/` 并复用 `wcpp-private-research-state` 并发组推送至数据仓 `main`。
2. **赛前 12 小时内分析与冻结（人工/代理触发）**：
   - 先执行 `git pull --ff-only origin main` 同步代码仓 `Football-Analysis` 与数据仓 `kaka597000-Football-Analysis-Data`；
   - 采集当刻最新盘口落盘至 `<DATA_REPO>/market/runs/<YYYYMMDD>-<competition>-live`；
   - 调用 `attach_market_bundle(fixture, market_dir="<DATA_REPO>/market/runs", ...)`（传入同时包含 `-early` 与 `-live` 的上层目录）：命中 24 小时窗内合规初盘时，自动填充 `source_evidence.alert_history_1x2` 并计算 `favorite_drift_change` 参与冷门预警；未留底初盘时自动安全降级为 `null`，不阻断冻结；
   - 保持 `candidate_market_captures`（`spreads` + `team_totals`）与六臂影子实验并行兼容，最后调用 `runtime/predict_active.py` 执行正式冻结。

## 2026-11-10 状态复核

用户随后明确接受数据仓库公开，并授权同步前几轮及本轮源码、赛事数据和冻结复盘。`private=false`不再阻断同步；以下审计记录保留当时事实，旧“必须私有”要求已被此次授权覆盖。密钥仍只放环境/Secrets，不上传凭据，不改变仓库可见性。

实时 GitHub metadata 返回数据仓库 `private=false`，与部署时的私有要求冲突；当前不能继续以“已确认私有”描述该仓库。任务仍在运行，但固定源码尚未包含本地近期修复。实测主采集预算为 90 秒、训练范围为 17 队列。详见[训练鲜度与运行审计](operational-audit-20261110.md)。本轮没有变更可见性、推送或部署。

## 历史部署状态（2026-10-30）

用户已创建真实私有仓库`kaka597000/kaka597000-Football-Analysis-Data`并授权云端安装。原先期待的`Football-Analysis-Data`不是实际名称；不能根据该旧地址404认定用户没有创建仓库。
现连接具有私有仓库内容和workflow权限，仍无Secrets/Deploy keys管理权限。因此改用私有仓库自身的Actions/GITHUB_TOKEN，不需要安装包、本地电脑、个人PAT或专用Secret。已完成远端采集、训练及持久化验证，状态为DEPLOYED_PRIVATE_ACTIONS_VERIFIED；实际证据见[部署报告](unattended-deployment-20261030.md)。后续定时是否成功仍需以逐轮Actions及私有runs记录为准。

## 计划执行频率和资源

|任务|北京时间|限制|
|---|---|---|
|公开数据增量采集|每日02:17、08:17、14:17、20:17|单轮100次HTTP上限、一次总重试、150秒采集预算、单线程低频，整job5分钟上限|
|候选训练检查|每日10:37|只重训数据/代码有变化的队列，单CPU、最多21队列，整job5分钟上限|

运行使用GitHub账户自带的私有仓库Actions额度；每天5轮、31天按每轮5分钟计算上限775分钟，不含手动加跑与其他项目。账户剩余额度和计费设置本连接无权读取，不能承诺共享额度始终充足或基础设施绝无账单。未购买服务、设置付费预算、调用收费API或启用付费/GPU runner。

GitHub实际调度可能延迟；额度耗尽、仓库设置或平台故障可能停止任务。本方案记录每轮成功时间，但不能承诺永不停止。原云端停止不会影响已正确安装的GitHub任务；本方案也不会让当前聊天或Luna在后台持续运行。
本版训练是固定参数的统计模型研究，不是无人值守GPT调用、深度学习或GPU训练。模型晋级保持关闭。

## 存储和数据范围

源码和workflow模板位于公开Football-Analysis；真实workflow安装到私有数据仓库，执行器为标准ubuntu-latest。公开源码固定到完整commit，避免后台运行内容无法追溯。模板位于`.github/workflow-templates/unattended-private.yml`，更新代码需验证后同步固定commit。
采集原文、赛果增量、事件索引、训练种子及候选工件只写私有`kaka597000/kaka597000-Football-Analysis-Data`，不上传公开Actions artifact或公开训练数据。当前workflow用其自身的短期GITHUB_TOKEN写回本仓库，不授予其他仓库权限，不需要Secrets管理或SSH密钥。公开仓库原`unattended.yml`仅作停用备用。
私有数据Git提交提供跨任务恢复历史；它不是独立异地备份。当前1GB统一库、3GB历史模型仍在原处，种子不是完整数据库备份。

种子从21个已登记队列的当前工件及数据清单核验后导出，9127条、压缩约268KB。每条标为SEED_RETROSPECTIVE，缺first_known_at不反补，导出时间仅表示此次接收。历史中明确的SQLite neutral=0/1转换为布尔值；未知场地仍保留未知。
公开增量只使用现有ESPN/AsianOdds入口；严格分赛事、阶段、90分钟，取不到证据隔离；ESPN部分赛事覆盖不足时有逐源报告。盘口原文不是训练特征，未知报价时间不填抓取时间。
当前没有自动拉取所有xG、首发/伤停，没有对33项数据库赛事声称全覆盖；默认从活动21队列开始。分钟事件仅保存原始索引，未认证覆盖前不训练状态效应。

## 本地验证

本轮全目录306项测试通过，源码/凭据与diff检查通过；源码0741bfb的远端CI也通过。本地测试、远端CI和真实后台运行分别核验，不相互替代。

导出9127条；首轮真实候选训练20队列完成，J1仅82条低于120门槛而跳过。全流程不修改active-model.json。
一次真实采集烟雾：50请求、47成功、新增14条90分钟结果；45秒试验预算下约20秒结束（为下一次25秒timeout留余量）。部分赛事未扫描，盘口未取得，coverage_complete=false；不把这次报告称全量覆盖。
文件位于`/workspace/WCPP/handoffs/unattended-seed-20261030-r2`；包含原始响应、request logs、结果、候选和run状态。原Canonical未写入。

## 历史云端安装与验证记录（2026-10-30 归档说明，已不适用于当前主仓模板）

> **历史说明**：以下两节保留 2026-10-30 首次部署旧版双模式（`collect` + `train`）数据仓工作流时的历史审计记录。当前主仓 `.github/workflow-templates/unattended-private.yml` 与 `.github/workflows/unattended.yml` 已收敛为 **`collect`-only**，安装当前新模板后**不再包含也不应运行 `train` 模式**；旧训练仅保留于数据仓已锁定历史提交 `6639867d502a2dfe53a9a235c8761f8ee6b91533`。

代理核查仓库为private，将已独立验证SHA256的seed和明确scopes上传；不覆盖已有不同种子。将模板的`__WCPP_CODE_REF__`替换为已推送的完整源码commit，安装为私有`.github/workflows/unattended.yml`。
（历史步骤）当时先关闭旧公开仓库的unattended workflow，避免重复定时；不影响公开Python测试CI。手动dispatch collect、确认远端成功并在私有runs查到状态；再针对旧锁定提交 dispatch train，核查候选、诊断和私有提交。两者成功后登记DEPLOYED。
私有状态checkout明确指定`ref: main`，让排队任务读取前一任务刚保存的状态；不能用dispatch时的旧event SHA，否则即使串行也可能产生非快进推送失败。禁止force push解决此类问题。
`scripts/setup_unattended.py`和旧zip保留为原公开执行/部署密钥方案的历史备用，当前方案不使用它们，不要求用户在任何电脑登录或安装。

## 历史停止、失败和恢复记录（2026-10-30）

- 停止：禁用私有数据仓库的`unattended.yml`，必要时取消正在运行的job。旧公开仓库的Variable不控制当前私有方案。
- 所有运行共用并发组，避免私有状态多写。结果即使失败也尝试提交私有状态；若超时导致无法提交，会在Actions失败记录中可见，不能当成功采集。
- source失败、未知阶段、90分钟不明确或缺训练量都显式记录。没有新数据则SKIPPED_UNCHANGED，不每天盲目调参。
- （历史说明）旧锁定多模式工作流的重跑使用 `workflow_dispatch` 选择 `collect`/`train`；当前主仓 `unattended.yml` 与新模板仅支持 `collect`。保留旧快照、候选和诊断，不覆盖原活动工件或冻结记录。
- 当前方案无额外Deploy key/Secret，撤销workflow运行即可停止自动读写。升级固定源码commit后仍需验证一次真实运行。
