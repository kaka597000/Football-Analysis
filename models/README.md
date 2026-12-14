# 模型与代码用途

自 `2026-11-30` 起，仓库只保留单一活动预测模型 **`WCPP-SHARP-KERNEL-1`**；所有历史版本模型、多路由适配器、旧参数目录（`models/main-v1`、`models/main-v1.1`）及已关闭研究候选已统一清理，如需回溯请检出本地回溯标签 `archive/pre-single-model-cleanup`。

## 模块分工

| 类别 | 入口或位置 | 用途与说明 |
| --- | --- | --- |
| 唯一活动模型 | `runtime/sharp_consensus_kernel.py` | `WCPP-SHARP-KERNEL-1`：Power-Devig 多机构尖端共识、保边际结构比分核、亚盘大小球期望净胜选边 `selected_direction`（`legacy_net_balance`）及自动盘口质量分层 |
| 预测与冻结入口 | `runtime/predict_active.py`、`prediction_engine.py`、`prediction_service.py`、`prediction_diagnostics.py`、`publication.py` | 单模型预测编排、只读诊断、原子交付与幂等追加冻结 |
| 报价契约与准入 | `runtime/quote_contract.py`、`runtime/competition_scope.py`、`configs/analysis-scope.json` | 赛前双市场报价校验、放开后的 90 分钟常规时间准入、20 项优先赛事标注及校准域分类 |
| 采集与盘口基础设施 | `runtime/data_sources/`、`runtime/database/`、`runtime/automation/` | 赛程/盘口采集、身份核验、盘口桥接、结果入库与邮件通知 |
| 冻结与复盘工具 | `runtime/research/`、`runtime/asof_contract.py`、`runtime/storage_lock.py`、`runtime/runtime_config.py` | 追加式冻结校验、盘口变动、只读预警与赛果核验辅助 |
| 校验与测试入口 | `scripts/check_repository.py`、`scripts/check_module_portfolio.py`、`scripts/run_tests.py` | 凭证安全扫描、单模型清单核验与全量单测 |

基础运行与测试依赖统一由根目录 `requirements.txt`（仅 `numpy`、`scipy` 及 Windows `tzdata`）与 Python 标准库 `unittest` 覆盖，不再依赖 `lightgbm`、`scikit-learn`、`torch` 等重型 ML 框架。
