## PR #151 Donor 独立复验

执行状态 `PASS`
产品提交 `a643f36456105d2dcc616b89f0b53f4637568424`
数据提交 `dc8b608b04aeb39006887517376de85feb4b1dae`

| 检查 | 退出码 | 用时（秒） | 原始日志 |
| --- | ---: | ---: | --- |
| restore-git | 0 | 1.0 | [logs/restore-git.log](logs/restore-git.log) |
| gates | 0 | 54.8 | [logs/gates.log](logs/gates.log) |
| bridge | 0 | 8.3 | [logs/bridge.log](logs/bridge.log) |
| public | 0 | 24.3 | [logs/public.log](logs/public.log) |
| replay | 0 | 365.3 | [logs/replay.log](logs/replay.log) |

四仓库检查扫描 298 文件、0 项发现，核查 18 个模块组，全量 489 项、便携 212 项测试通过。
归档复验逐一核对 251 个输入，覆盖 127 份冻结。

- [两家三路径证据](bridge/summary.json)
- [公开预测及首版冻结](public/summary.json)
- [127 份归档复跑](replay/REPLAY.md)

验收按已公开的字段与用例说明重新构造。独立审核人原有 QA 包未在本次验收逐字节比对。
