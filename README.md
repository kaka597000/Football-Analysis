# PR #151 研发复验记录

产品审核提交为 `a643f36456105d2dcc616b89f0b53f4637568424`。本页记录的是研发执行结果，独立合并裁定由审阅人签发。[产品 PR](https://github.com/kaka597000/Football-Analysis/pull/151) · [本轮两文件差异](https://github.com/kaka597000/Football-Analysis/compare/bdc802854b717eb0f07d732a08a4343c096f5084...a643f36456105d2dcc616b89f0b53f4637568424)

GitHub Actions 于北京时间 2026 年 12 月 7 日 17:26 在独立检出上复跑通过。发布后又核对了工件的 SHA-256、清单中的 312 个文件，并从工件内的 Git 对象还原核对了全部 251 份固定输入。[Actions 原始报告及日志](review/hosted/results/SUMMARY.md) · [执行记录](https://github.com/kaka597000/Football-Analysis/actions/runs/47788633869) · [完整性核验回执](review/github-actions.json)

## 公开预测和赛前首冻

每组输入在父版和修复版逐字节相同。18 次公开调用均取得 `DELIVERED` 回执并通过 `FIRST_PREMATCH` 冻结验链。研发根据审阅意见重建了这九组合成输入。独立审阅时使用的原件尚未取得。[两个反例的完整输入与冻结](review/public/browser-exports/README.md) · [九组逐项输出、漂移与哈希](review/public/comparison.json)

| 同一历史报价的时钟证据 | 父版预警 / 实验第三席 | 修复版预警 / 实验第三席 |
| --- | --- | --- |
| 正确原文，缺独立时钟 | none / 2-1 | none / 2-1 |
| 主、次响应都合法 | high / 1-2 | high / 1-2 |
| 次级响应的文件字节与声明 SHA 不符 | high / 1-2 | none / 2-1 |
| 缓存响应的字节与声明 SHA 不符 | high / 1-2 | none / 2-1 |
| 主响应错误，缺正确次级原文 | none / 2-1 | none / 2-1 |
| 主响应错误，次级原文正确 | none / 2-1 | none / 2-1 |
| 合法 SHA 缓存 | high / 1-2 | high / 1-2 |
| 绑定正确的独立采集回执 | high / 1-2 | high / 1-2 |
| 独立采集回执声明错误 SHA | none / 2-1 | none / 2-1 |

三组合格正控的漂移均为 −18.106 个百分点。两组被修复的反例均输出 `favorite_drift_change=null`，实验比分恢复为 `1-1 / 2-2 / 2-1`。现役 D1、Sharp 矩阵和大比分预警逐组一致。

## 仓库检查与两家提供商的三条读取路径

| 命令或读取路径 | 结果 |
| --- | --- |
| `python -B scripts/check_repository.py` | 298 个源文件，0 项发现 |
| `python -B -m scripts.check_module_portfolio` | 18 组、62 个运行时源码，0 个错误 |
| `python -B scripts/run_tests.py --layer all` | 489/489 |
| `python -B scripts/run_tests.py --layer portable` | 212/212 |
| The Odds API 与 InferSports，经目录读取、完整 JSON 复用、单条 1X2 复用 | 父版和修复版每条路径各跑 16 个对照，每条各 4 个有效漂移、12 个拒绝，验收字段逐字节相同 |

新增两项仓库测试覆盖 36 个子用例，包括有原文的回执、纯时钟回执、内嵌/文件/缓存供体、文件缺失、两种原文形式冲突以及合格回执与坏响应并存。将新断言放回父版时出现 23 次失败。[四条检查及原始日志](review/gates/verification.json) · [父版失败日志](review/gates/bdc8028-new-tests.log) · [桥接逐路径结果](review/bridge/summary.json)

两个提供商还逐路径运行了 28 个专门针对原文与时钟拼接的用例。父版错误放行 12 个供体，修复版将 12 个全部拦在历史报价认证层。另有 2 个原生目录原文篡改用例在读取阶段被拒，14 个合法正控均触发预期对冲。目录不保存并行的次级响应或 SHA 缓存，在这条路径上，双供体实验从目录读出的规范 JSON 边界注入。完整 JSON 和 1X2 行用例在序列化复用前注入。[父版逐项记录](review/bridge/donor_baseline.json) · [修复版逐项记录](review/bridge/donor_candidate.json)

## 127 份真实冻结

对 123 份赛前首版与 4 份调整版分别运行基线、父提交与修复提交，共重新生成 381 份预测。两个公开复盘入口按首版/最新版、全批/精选组合运行 24 次。固定数据仓 251 份输入逐份核验 Git 对象及 SHA-256。

| 真实重放项目 | 结果 |
| --- | --- |
| 受保护的 Sharp 输出 | 127/127 份一致，含 100 张矩阵、44,100 个格子及 27 份弃权 |
| 父版与修复版的完整大比分、冷门预警及实验三选 | 127/127 份一致 |
| 父版与修复版的公开复盘 | 8/8 份一致，三个版本的 15 个原归档视图均对应到原 138 行 |
| 模型正式首版命中 / 有效分母 | 首选 3/10，三选 7/10，胜平负 8/10，大小球全赢 4/7 |
| 发布正式首版有效分母 | 四项均为 0 |

这批真实冻结中有效的双时点独立时钟证据为 0。修复能否拦住错误漂移由前面的正反对照验证，历史样本用于检验既有输出。[逐场重放与分母](review/replay/REPLAY.md) · [127 份逐场 JSON](review/replay/by-freeze.json) · [两个公开复盘入口的修复版输出](review/replay/runs/head/cli)

## 固定版本与复验入口

| 对象 | Git 版本 |
| --- | --- |
| PR 基线 | `0cb4ca68bebec683f5840d681832aa54af05ba21` |
| 被退回的父提交 | `bdc802854b717eb0f07d732a08a4343c096f5084` |
| 本轮审核提交 | `a643f36456105d2dcc616b89f0b53f4637568424` |
| 127 份真实冻结使用的数据提交 | `dc8b608b04aeb39006887517376de85feb4b1dae` |

公开预测入口为 `runtime/predict_active.py`。复验脚本覆盖上述三份源码的真实预测及两个公开复盘 CLI，校验固定数据仓对象与 SHA-256。[脚本与执行说明](qa/pr151/README.md) · [固定数据仓](https://github.com/kaka597000/kaka597000-Football-Analysis-Data/tree/dc8b608b04aeb39006887517376de85feb4b1dae)
