# 单一模型预测架构（WCPP-SHARP-KERNEL-1）

仓库已清理所有旧版双模型路由、外部多引擎注册表与已关闭研究候选，统一收敛为以 `WCPP-SHARP-KERNEL-1` 作为唯一预测引擎的轻量架构。历史模型与快照保留在 git tag `archive/pre-single-model-cleanup`。

## 核心预测链路

1. `runtime/quote_contract.py`：独立的赛前报价时点校验（`quote_audit`）、UTC 时区解析（`aware`）、规范 SHA-256 哈希（`digest`）、无凭证 HTTPS URL 校验（`public_url`）与证据快照校验（`validate` / `snapshot`）。
2. `runtime/competition_scope.py`：仅做 90 分钟常规时间（`score_basis in (None, 'regulation_90')`）与基础结构合法性校验，不再按 20 项白名单阻断预测；自动生成 `in_primary_scope` 与 `calibration_domain`（`in_domain_big5` / `ood_transfer`）。
3. `runtime/sharp_consensus_kernel.py`：唯一预测引擎 `WCPP-SHARP-KERNEL-1`。完成多机构 Power-Devig 尖端共识（`C1`）、保边际 8 参数结构化比分核（`C2b`）、主备解耦 Top3（`D1`）、亚盘大小球期望净胜选边 `selected_direction`（`legacy_net_balance`，保留 `strict_full_win_direction` 供对照审计）以及自动盘口质量分层（`tier1_sharp_consensus` / `tier2_standard`、`h2h_overround`、`sharp_book_count`）。
4. `runtime/prediction_engine.py` & `runtime/prediction_service.py`：调用 `competition_scope.require` 与 `sharp_consensus_kernel.predict`，组装完整单模型输出、执行审计（`WCPP-SINGLE-MODEL-EXECUTION-AUDIT-1`）并挂载只读诊断。
5. `runtime/prediction_diagnostics.py`：挂载单队进球统计（`team_goal_analysis`）、比分分布审计（`score_distribution_audit`）与同机构同盘口价格变动（`market_movement`），不改写任何数值结果。
6. `runtime/predict_active.py` & `runtime/publication.py`：单模型 CLI 入口、事务日志、幂等追加冻结（默认轨 `sharp-consensus-kernel`）与原子交付恢复。

## 保留的通用基础设施

- `runtime/data_sources/`：公开与授权数据采集、凭证安全客户端及进程安全配额账本。
- `runtime/database/`：追加式证据存储、赛果投影与定时刷新调度。
- `runtime/automation/`：赛程采集（`collector.py` / `run.py`）、盘口快照与桥接（`market_snapshot.py`、`infer_market_snapshot.py`、`market_identity.py`、`market_bridge.py`）及邮件通知（`email_notify.py`）。
- `runtime/research/`：追加冻结（`analysis_freeze.py`）、盘口变动、大比分/冷门只读预警与赛果复盘辅助工具。
- `runtime/asof_contract.py`、`runtime/storage_lock.py`、`runtime/runtime_config.py`：时点契约、文件锁与路径解析。
