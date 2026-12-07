## PR #151 辅助赛事身份回执复验

执行状态 `PASS`

产品 `5e90eab3c111eec22dab4a6deeb2143eb5e30bf5`，直接父版 `a643f36456105d2dcc616b89f0b53f4637568424`。

开发基线 `0cb4ca68bebec683f5840d681832aa54af05ba21`，报价反控 `bdc802854b717eb0f07d732a08a4343c096f5084`。

固定数据 `dc8b608b04aeb39006887517376de85feb4b1dae`。

| 检查 | 退出码 | 用时（秒） | 原始日志 |
| --- | ---: | ---: | --- |
| restore-git | 0 | 1.2 | [logs/restore-git.log](logs/restore-git.log) |
| gates | 0 | 68.2 | [logs/gates.log](logs/gates.log) |
| bridge | 0 | 15.6 | [logs/bridge.log](logs/bridge.log) |
| public | 0 | 47.5 | [logs/public.log](logs/public.log) |
| auxiliary | 0 | 43.5 | [logs/auxiliary.log](logs/auxiliary.log) |
| archived-quotes | 0 | 7.5 | [logs/archived-quotes.log](logs/archived-quotes.log) |
| replay | 0 | 499.3 | [logs/replay.log](logs/replay.log) |

四仓库检查扫描 298 文件、0 项发现，核查 18 个模块组，全量 491 项、Portable 214 项测试通过。

两家提供商三条读取路径完成 144 条一般回归和 84 条供体专项。报价公开入口按三版核对 27 份首冻。两份非法报价原文只在报价修复前触发。

上一轮研发 Actions 工件内 9 份原始发布和 9 份首冻逐字节验真。相同的九份历史输入在固定和本机 NumPy 指令配置下分别完成 18 次只读复算，父版和修复版的完整稳定输出均精确匹配各自预登记的哈希。

辅助身份公开入口核对 24 份首冻，其中原审描述的四组场景完成 8 次。缺独立早期凭证始终为 `none`，两组合法输入始终为 `high`，错误完整原文由父版的 `high`／−18.106 个百分点转为 `none`／`null`。

固定归档核对 251 个输入，实跑 381 次预测、24 次公开复盘，逐格校验 44,100 个概率、父版与新版的 127 份稳定载荷及 138 行归档复盘视图。

- [两家三路径证据](bridge/summary.json)
- [报价公开预测及首冻](public/casebook.html)
- [上轮公开工件的报价输入复算](archived-quotes/summary.json)
- [辅助身份回执逐例证据](auxiliary/README.md)
- [127 份归档复跑](replay/REPLAY.md)

专项正反控依照公开审核描述重建。独立审核人原始 QA 包暂未取得。历史重放使用固定数据提交内的真实冻结记录。
