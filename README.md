# PR #151 辅助赛事身份回执复验

本轮产品提交为 `5e90eab3c111eec22dab4a6deeb2143eb5e30bf5`，父提交为 `a643f36456105d2dcc616b89f0b53f4637568424`，PR 基线为 `0cb4ca68bebec683f5840d681832aa54af05ba21`。研发在父提交复现了两种身份回执借用晚间缓存原文的问题。修复在组合证据前分别校验回执和被引用的原始响应。独立审阅人负责合并裁定。[PR #151](https://github.com/kaka597000/Football-Analysis/pull/151) · [本轮两文件差异](https://github.com/kaka597000/Football-Analysis/compare/a643f36456105d2dcc616b89f0b53f4637568424...5e90eab3c111eec22dab4a6deeb2143eb5e30bf5)

## InferSports 的公开预测与首冻

| 早期 `provider_event_receipt` | 父提交 | 修复提交 |
| --- | --- | --- |
| 缺回执，仅有晚间合格缓存 | `none / null` | `none / null` |
| 合法纯时钟回执 | `high / −18.106` | `high / −18.106` |
| 合法完整原文 | `high / −18.106` | `high / −18.106` |
| 回执自带的原文字节为错误的 `{"data":[]}` | `high / −18.106` | `none / null` |

表中数值为热门方胜率漂移的百分点数。四个场景在两版间采用同一份输入。另测了 ESPN 身份回执 `identity_receipt` 和文件载体。共 24 次公开预测、发布及赛前首冻，逐份核验 `DELIVERED`、`FIRST_PREMATCH`、发布请求与冻结哈希。首选、D1 三选、胜平负、大小球、大比分预警和实验第三席均一致。[四组输入、输出与首冻原件](review/auxiliary/README.md) · [同场配对 JSON](review/auxiliary/comparison.json)

本轮身份正反控按独立审核意见与父版的 InferSports 测试归档重建。两次身份采集间隔 9 小时 55 分钟，以 3.5 总球盘口复现了实际预警变化和第三席保持的情况。独立审核人的 308 文件工件在粘贴文本中没有可访问的链接，两边原始 JSON 尚未逐字节对照。[重建输入来源](review/auxiliary/reconstructed-inputs/provenance.json)

## 报价供体回归

从上轮 GitHub Actions 工件取出 9 份已发布测试输入，保留输入原字节、原时间和引用的两个文件。在父提交和修复提交各运行一次，只读重算的 18 份稳定输出全部与原发布记录一致。这些输入的来源是上轮公开研发工件。[原件来源与哈希](qa/pr151/archived-quotes/source.json) · [逐份重放结果](review/archived-quotes/summary.json)

同一套报价输入还覆盖两家提供商的目录、完整 JSON 和单条 1X2 读取路径。含修改前的对照提交 `bdc8028`，三版共 144 项路径检查和 84 个供体专项。父提交与修复提交均拦住 12 个错误报价供体，14 个合格对照继续触发。三版公开报价供体预测另有 27 份首冻验链通过。[桥接分类与分母](review/quote-bridge/summary.json) · [公开预测与首冻](review/quote-public/summary.json)

## 固定实盘冻结重放

123 份赛前首版和 4 份修订在基线、父提交和修复提交分别重放，共生成 381 份预测。两个公开复盘入口完成 24 次运行，15 个原归档视图的 138 行按冻结 ID 核对一致。

| 检查 | 结果 |
| --- | --- |
| 基线与修复的受保护输出 | 127/127 份一致，含 100 张矩阵、44,100 个格子以及 27 份弃权 |
| 父提交与修复的全部稳定预测、冷门预警和实验三选 | 127/127 份一致 |
| 模型正式首版四项命中 / 有效分母 | 首选 3/10，三选 7/10，胜平负 8/10，大小球全赢 4/7 |

真实冻结里具备独立时钟证据的有效漂移对为 0。四个身份场景的校验能力由上面的正反对照检验。本批真实重放检验现役输出与账本的稳定性。[真实重放报告](review/replay/REPLAY.md) · [24 次公开复盘回执](review/replay/RECEIPTS.md) · [逐场结果](review/replay/by-freeze.json)

## 仓库门控

| 命令 | 独立检出实跑结果 |
| --- | --- |
| `python -B scripts/check_repository.py` | 298 个源文件，0 项发现 |
| `python -B -m scripts.check_module_portfolio` | 18 组、62 个运行时源码，0 错误 |
| `python -B scripts/run_tests.py --layer all` | 491/491 |
| `python -B scripts/run_tests.py --layer portable` | 214/214 |

将新增的两个测试放回父提交得到 11 个失败子用例，涵盖两种身份回执、内嵌原文、文件、混合格式、嵌套时钟及缓存自身的字节冲突。修复后桥接和预警模块 59/59 通过。[父提交失败日志](review/gates/before-regression.log) · [定向结果](review/gates/after-bridge-alerts.log) · [四项门控与日志索引](review/gates/verification.json) · [产品 CI 6 项通过](review/gates/github-product-ci.json)

固定真实数据提交为 `dc8b608b04aeb39006887517376de85feb4b1dae`。复验工作流从 GitHub 独立检出产品，核验 Git 对象后运行测试并生成可离线还原的工件。[复验脚本与固定版本](qa/pr151/README.md) · [本次 GitHub Actions](https://github.com/kaka597000/Football-Analysis/actions/runs/47815105766)
