# 修订提交验证

研发提交 `fb74239f0d39bc0f37775deb51e0549b2829ca0f`，退审提交 `d6c894cf67088fc1fa46cf57dcb6d415eac0828b`，PR 基线 `52de4105bca9da0eb77e8b868a26224c0f6bbb10`。

| 门控 | 本地结果 |
| --- | --- |
| 仓库检查 | 315 个源码文件，0 个问题 |
| 模块组合检查 | 18 组，69 个运行时源码，0 个错误 |
| 全量测试 | 564/564 通过，分组 91 + 122 + 61 + 28 + 262，0 跳过 |
| Portable | 287/287 通过，0 跳过 |

公开预测和首冻自动化覆盖 14 个时钟用例及 15 个状态与混合盘口用例。资格参数矩阵覆盖逐赛事和联赛两种原文格式，每种格式包含 52 个条件。在直接文件、归档加载和 JSON 序列化复用中逐例校验。两套公开复盘入口分别核对原正控及归档 AH 回退后的同场配对分母。

`public-status-receipts.json` 记录在两版干净工作树上用同一批六份合成输入实际回放的结果，包括赛前首冻哈希、报价原文哈希和两条候选臂状态。旧版将两份不合格归档报价计为可用，修订版的 6/6 份输入均符合预期。两版的六份首冻均通过验链，受保护值和合法实验矩阵哈希逐例一致。

## 复跑四条仓库命令

```sh
cd "$result/source"
py="$original/runtime/python/bin/python3.12"
"$py" -B scripts/check_repository.py
"$py" -B -m scripts.check_module_portfolio
"$py" -B scripts/run_tests.py --layer all
"$py" -B scripts/run_tests.py --layer portable
```
