# POS 前瞻签发的原生射门输入

在既有 `scripts/issue_kpi_possession.py` 命令上添加 `--statsbomb-cache DIR`。目录结构沿用原始采集器的 `snapshot/`，含 `git-tree.json`、`data/competitions.json`、对应赛季的 `data/matches/<competition>/<season>.json` 和目标队最近六场需要的 `data/events/<match>.json`。发行时离线读取。原生数据来源为 [StatsBomb Open Data](https://github.com/statsbomb/open-data)。

既有选择锁默认使用注册提取器的固定 StatsBomb 提交与目录指纹。未来另行预登记的窗口可在选择锁中加入 `statsbomb_open_data` 对象，填写已独立核验的官方完整 `commit` 与 `tree_fingerprint_sha256`。指纹使用注册提取器对完整递归 Git 树的排序、序列化及 SHA-256 规则。选择锁本身的字节摘要仍属于计划身份。

程序核验 Git 树指纹、每个读取文件的 Git blob 与大小，按联赛、赛季、日期、主客顺序和球队名称唯一绑定已完赛记录，复核比分并重算逐事件 SUM/POS。在原模型固定的近六场窗口内，一侧每场都须满足射门完整性才能触发。冻结的 `payload.native_input` 保存窗口场次、实际读取时刻、可用原生文件的 URL 与摘要，以及未通过场次的原因。该时刻取发行程序完成本次读取的系统时间，只证明本次签发前可见。历史赛季正控按这个实际时刻标记。

省略目录、固定提交未收录该赛季、缺少原始事件及校验失败可从审计字段区分。目录树与锁冲突会阻止新签发。旧单重跑优先验证已冻结首版并返回原 SHA 和记录时间。
