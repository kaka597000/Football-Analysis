# Runtime 目录说明

本目录承载 `Football-Analysis` 单一活动模型 **`WCPP-SHARP-KERNEL-1`** 的全部推理、报价校验、追加冻结与数据采集运行时代码。旧版多路由模型（`v2`–`v7`、`wcpp.py`、`shadow.py` 等）已归档至 Git 标签 `archive/pre-single-model-cleanup`。

## 核心模块

- `sharp_consensus_kernel.py`：唯一预测模型 `WCPP-SHARP-KERNEL-1`（Power-Devig 共识、保边际 8 参数结构核、主备解耦 Top3、四分之一盘严格全赢率选边、自动质量分层）。
- `quote_contract.py`：赛前双市场报价审核（`quote_audit`）、时间戳/URL/SHA-256 校验与证据快照契约。
- `competition_scope.py`：90 分钟常规时间基础准入、`in_primary_scope`（20 项优先赛事）与 `calibration_domain`（`in_domain_big5` / `ood_transfer`）标注。
- `predict_active.py` / `prediction_engine.py` / `prediction_service.py` / `prediction_diagnostics.py` / `publication.py`：单模型 CLI、编排、只读诊断（单队进球、比分分布审计、同线盘口变动与 `match_alerts` 跨维度校准大比分/冷门预警）与原子追加冻结。
- `single_model_review.py`：单模型冻结回读、TOP3 精选校验与赛后四指标分桶复盘入口（`Top1 / Top3 / WDL / 大小球 win/(total-push)`，拒绝在主分支回放旧双模型冻结并提示回溯 `archive/pre-single-model-cleanup`）。
- `automation/`、`data_sources/`、`database/`、`research/`：赛程与多机构尖端盘口采集（`market_bridge.attach_market_bundle()` 透传多机构 1X2 与同线 totals 快照至 `market_snapshots`）、身份核验、配额账本、结果存储、不可用人员/首发、`match_alerts.py` 只读预警与 `freeze_archive_review.py` 冻结归档及赛后分桶复盘工具。

## 运行测试

在仓库根目录执行：

```bash
python scripts/run_tests.py --layer portable
python scripts/run_tests.py --layer all
```
