# PR #152 报价时点验证

修订提交 `0c40f1757ce38a3fe023e66c0466ec8759a5f871`，退审提交 `fb74239f0d39bc0f37775deb51e0549b2829ca0f`。

| 用例 | C_TT / C_AH 首冻状态 | 两条复盘入口的四项配对分母 |
| --- | --- | --- |
| 合法嵌套报价与采集时间 | AVAILABLE / AVAILABLE | 1 / 1 |
| 嵌套 `quoted_at` 晚于截止 | FALLBACK / FALLBACK | 0 / 0 |
| 嵌套来源发布时间晚于截止 | FALLBACK / FALLBACK | 0 / 0 |
| 仅球队进球盘采集时间冲突 | FALLBACK / AVAILABLE | 0 / 1 |

按审核描述重建固定时钟的合成输入，直接单场、逐赛事归档、直接联赛、联赛归档共 16 份首冻，32 次实际复盘。退审版在 12 个反例中错误放行。定向复验 22/22 通过，可核对 `before.txt` 与 `targeted.txt`。

```sh
cd "$result/source"
py="$original/runtime/python/bin/python3.12"
"$py" -B scripts/check_repository.py
"$py" -B -m scripts.check_module_portfolio
"$py" -B scripts/run_tests.py --layer all
"$py" -B scripts/run_tests.py --layer portable
```

本地门控实际通过。静态检查 315 个文件、0 个问题，模块 18 组、0 个错误，全量 566/566，Portable 289/289，两套均零跳过。127 份真实冻结通过验链，2,540 项保护值及 44,100 个矩阵格差异为零。4,004 场历史逐行 SHA-256 为 `c8384839bfdd46c512d3b10b45187c55ca63ea1eef7195177fbea8e66ebf25a3`，与退审提交文件一致。
