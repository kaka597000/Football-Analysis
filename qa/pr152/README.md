# PR #152 离线复验

审核对象是 `fae4ed37c2a6d1eb07059c8f983100b840827a8c`。本包提供可检出的源码、固定原始数据、运行时、定向测试和研发实跑回执。独立审核人可用相同输入另写测试，独立签发合并意见。[PR #152](https://github.com/kaka597000/Football-Analysis/pull/152)

## 从解压目录直接运行

使用 Linux x86-64、Git、sh、tar 和 GNU sha256sum。将 ZIP 解压到可执行的文件系统，将结果写到包外一个尚不存在的目录。运行端用随包的 CPython 3.12.14、NumPy 2.3.5 和 SciPy 1.17.0。建议为展开数据和新结果预留至少 8 GiB。

```sh
sha256sum --quiet -c SHA256SUMS
sh kit/run-offline.sh ../pr152-review
```

入口核对内层清单，再从本地对象创建三份干净的工作树。执行顺序包括仓库四条门控、赛前特征与配对分母的正反控、127 份真实冻结的两版本重放、两套公开复盘入口、特征覆盖盘点和 4,004 场历史复算。任一步失败都会返回非零退出码。Actions 的发包验收在只有回环接口的网络命名空间中执行。

结果保存在 `../pr152-review/evidence/`。每个步骤的标准输出、错误输出和退出码可通过 `verification.json` 查找。随包的 `receipts/` 是构包当次的研发回执。再次运行会产生一套独立结果。原始采集时钟和冻结时钟保留原值，新增汇总时间使用北京时间。

## 审核人自己的测试

执行完一键命令后，可直接使用结果目录中的解释器和工作树。下例查看版本、验证 127 份已发行冻结，随后留下相同的输入供新用例使用。

```sh
result=$(cd ../pr152-review && pwd)
git -C "$result/repos/head" rev-parse HEAD
git -C "$result/repos/data" rev-parse HEAD
"$result/runtime/python/bin/python3.12" -B kit/replay.py \
  --base "$result/repos/base" --head "$result/repos/head" --data "$result/repos/data" \
  --out "$result/my-replay"
```

单独恢复全部 Git 对象也可使用 `python3.12 -B kit/git_assets.py restore --objects kit/objects --out ../pr152-repos`。固定提交均保留原提交对象、根树、全部子树和全部受版本控制的文件。源码树含测试、配置和工作流。Git 浅边界只截断固定版本以外的父历史。

| 对象 | 固定提交 | 检出位置或读取方法 |
| --- | --- | --- |
| PR 审核版 | `fae4ed37c2a6d1eb07059c8f983100b840827a8c` | `repos/head` |
| 前一版 | `65d24645dbcaef1a3011faeadc592eee18f767d5` | 从 `repos/head` 用 git show 读取 |
| 对照基线 | `52de4105bca9da0eb77e8b868a26224c0f6bbb10` | `repos/base` |
| 登记的 B0 | `ef523b02a18846596cae9eed1bb54da8e638fe4b` | 从 `repos/head` 用 git show 读取 |
| 真实冻结及原始数据 | `d03d64d30c98002d3fe5ebe1655d52848a561485` | `repos/data`，8,416 个受版本控制的文件条目 |
| 历史分割所在的数据版 | `d8dbad50b1e45a250716fa84050af3a18412f55c` | 从 `repos/data` 用 git show 读取，7,700 个文件条目 |

## 结果索引

| 包内位置 | 核对内容 |
| --- | --- |
| `artifact.json`、`SHA256SUMS`、`kit/SHA256SUMS` | QA 分支提交、来源提交、封包时间和逐文件完整性 |
| `receipts/git-verification.json`、`kit/objects/manifest.json` | 每份 Git 包大小、摘要、根树、文件数、Git fsck 和干净工作树 |
| `receipts/verification.json`、`receipts/logs/` | 四条门控的测试分母及全部步骤的退出码和原始日志 |
| `receipts/cases/` | 合成功能样例、预期与观察值、首冻重试以及配对分母 |
| `receipts/replay/` | 127 份验链冻结逐场比对，两版共 254 次推理，每份比对 20 项保护字段 |
| `receipts/review/` | 可从原始 ESPN 响应核验的赛果、14 份同批赛程清单、两个公开 CLI 的首版及最新版复盘和分母对照 |
| `receipts/coverage.json`、`receipts/history.json`、`receipts/history-rows.jsonl` | 123 场首版的特征覆盖、4,004 场历史结果及每场实际纳入情况 |

真实预测重放在同一主机比较两个固定实现。100 份可用预测共有 44,100 个矩阵格，另 27 份当时点重放会弃权。不同处理器可能产生不同的浮点字节，逐场基线和审核版的原值必须在相同运行环境下一致。历史与合成回执均单列，独立审核人的结论由其另行出具。

4,004 场历史盘中，2026 年 5 月 12 日奥萨苏纳对马竞是唯一一场全部 8 家机构均给出主客同价的比赛。原研发运行的 C1、D1 报主胜，胜平负各中 2,176/4,001。离线预跑的主客估计相差约 `1.1e-16`，两臂改报客胜，各中 2,177/4,001。观察到旧 B0 另有 4 场三选列表或顺序随数值环境变化，四场三选命中状态均一致。两份源代码在每个环境内逐场一致。可在 `receipts/verification.json` 的 `history.symmetric_wdl` 核对实际概率、方向与命中，在逐场 JSONL 查阅每项原始预测。入口逐场核对 4,004 场的结算指纹，并单独校验该平价场的原始报价和浮点边界。
