# 修订提交验证

研发门控固定在审核提交 `d6c894cf67088fc1fa46cf57dcb6d415eac0828b`。

| 门控 | 结果 |
| --- | --- |
| 仓库检查 | 314 个源码文件，0 项发现 |
| 模块组合检查 | 18 组，68 个运行时源码，0 项错误 |
| 全量测试 | 559/559 通过，0 跳过（90 + 122 + 61 + 28 + 258） |
| Portable 测试 | 282/282 通过，0 跳过 |

## P1 定向复跑

`recheck.sh` 通过公开预测入口分别走内联报价与留档报价，每条路径覆盖七种时钟凭证。用例核对合法凭证、冲突请求和抓取时点、旧代理时钟，以及相同报价原文下单独无效的 TT 或 AH 请求。每次均核对源输入摘要、首冻回执、主模型矩阵以及候选臂回退。入口还运行 `runtime.research.test_candidate_feature_coverage` 的八项检查。

同一批 14 份公开入口合成输入在旧提交和修订提交各执行一次。主用例符合预期的数量从 7/10 到 10/10，混合 TT/AH 用例从 2/4 到 4/4。14 组的输入摘要、主模型矩阵及受保护字段逐例一致，首冻及输入绑定均通过核对。离线定向入口通过 9 项 unittest 检查，其中公开入口测试含上述 14 个子用例。

## 离线重跑四项门控

复用 `README.md` 中的 `original` 和 `result`。

```sh
cd "$result/source"
py="$original/runtime/python/bin/python3.12"
"$py" -B scripts/check_repository.py
"$py" -B -m scripts.check_module_portfolio
"$py" -B scripts/run_tests.py --layer all
"$py" -B scripts/run_tests.py --layer portable
```
