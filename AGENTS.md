# WCPP 项目工作规则

## 模型与阶段一目标

- 唯一活动模型为 `WCPP-SHARP-KERNEL-1`。赛前通过 `runtime/predict_active.py` 签发模型的首选、三个展示比分、90 分钟胜平负和实际盘口大小球。[模型实现](runtime/sharp_consensus_kernel.py)
- 新特征和选分实验通过 `alert_aware_top3`、`candidate_arms` 只读旁路同场冻结。现役输出独立签发。晋级依据真实前向同场配对的净增 `gained - lost`，同时报告配对分母和全批覆盖。[三选对照](docs/phase1-upset-alert-shadow.md) · [六臂实验](docs/multi-arm-feature-shadow-20261207.md)
- 阶段一前向研发目标为首选精确比分 **20%**、每场三选覆盖 **40%**、90 分钟胜平负 **65%**、实际盘口大小球非走盘严格全赢率 **70%**、精选三场首选整批全中率 **100%**。达成情况以真实赛前冻结和认证赛果的前向复盘为准。[项目目标](docs/project-goals.md)

## 分工与审批

| 角色 | 职责 |
| --- | --- |
| Gemini | 产品需求、策略、二次复核 |
| Codex Cloud | 开发、回归测试、验证和提交 PR。开工同步 `origin/main`，在独立分支开发，交付时注明 base/head SHA 和检查回执 |
| GPT | 独立 QA，复现边界问题并对指定提交给出复审结论 |
| Antigravity | 日常赛前预测、冻结、复盘和归档。平时只读源码仓，向数据仓追加记录 |
| 用户 | 最终合并审批 |

## 赛前、冻结与复盘

- 按赛前可用证据核验比赛身份、赛事阶段、实际盘线、报价时点与原始响应 SHA-256。`T-45m` 首发是可选补充。Understat、Transfermarkt 和 StatsBomb 按证据缺口选用。[采集与阵容规则](docs/market-and-lineup-policy.md)
- 赛前发布前追加冻结，保留实际截止时间与完整哈希链。后续修订追加，禁止覆盖或回填历史冻结，禁止赛后择优。
- 模型正式按 `Q&F&R` 结算每场首次合格冻结。发布正式按 `Q&F&R&D` 结算首次实际展示及其引用版本。四项指标各报有效分母与全批覆盖，精选三场另报完整批次全中率与全批次分母。[双轨复盘账本](docs/phase1-review-ledgers.md)
- 中国体育彩票官网及其镜像禁访，澳客允许访问。密钥只从授权环境读取，严禁写入代码、日志或冻结记录。数据仓 `kaka597000-Football-Analysis-Data` 已获用户授权公开。[数据仓](https://github.com/kaka597000/kaka597000-Football-Analysis-Data)
- 使用中文回复，首句为 HELLO BOSS。所有用户可见时间统一为北京时间（UTC+8）。

## 项目技能

按任务查阅以下步骤。技能中的旧模型或旧路径说明以本页和当前仓库入口为准。

- [赛前分析与冻结](.agents/skills/context-wcpp-prematch-freeze/SKILL.md)
- [赛后复盘与滚动验证](.agents/skills/context-wcpp-review-walk-forward/SKILL.md)
- [赔率快照与水位核验](.agents/skills/context-wcpp-odds-evidence/SKILL.md)

[历史授权与规则原文](docs/agents-history-archive-20261207.md)
