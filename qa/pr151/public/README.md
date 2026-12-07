# PR #151 报价凭证供体公开入口复验

目录中的报价、赛事身份和赛前时点均根据审核回执独立合成重建，产物以 `RECONSTRUCTED_SYNTHETIC` 标记。主审原始附件当前未取得。两版使用同一批用例字节、独立冻结目录和操作系统的实际时钟。[两个阻断用例的 GitHub 浏览索引](donor-comparison-a643f36/browser-exports/README.md)

`invalid_secondary.json` 与 `invalid_cached_response.json` 的浏览导出各包含完整重建输入、实际 CLI 输入的路径及 SHA-256、供体字段及两版发布回执。次级供体的实际重建原文是 CLI 读取的独立文件，缓存供体则内嵌在实际输入的 `quote_source_evidence`。[次级文件用例导出](donor-comparison-a643f36/browser-exports/invalid_secondary.json) · [缓存用例导出](donor-comparison-a643f36/browser-exports/invalid_cached_response.json) · [实际次级供体原文](donor-comparison-a643f36/reconstructed-inputs/invalid_secondary.json)

| 核验用例 | 父提交 `bdc8028` | 修复提交 `a643f36` |
| --- | --- | --- |
| 合法原文仅 `payload` | `none` | `none` |
| 主、次原件均合法 | `high` | `high` |
| `invalid_secondary.json` 次级原文与声明的 SHA-256 冲突 | `high` | `none` |
| 缓存供体原文与索引 SHA-256 冲突 | `high` | `none` |
| 主原文无效 | `none` | `none` |
| 主原文无效，次级原文合法 | `none` | `none` |
| 合法缓存供体 | `high` | `high` |
| 独立回执绑定实际原文 | `high` | `high` |
| 独立回执绑定错误原文哈希 | `none` | `none` |

公开预测入口实际发布 18 次。每份发布流水通过 `DELIVERED`、`FIRST_PREMATCH`、记录哈希、发布请求哈希和赛前时间核验。两版的 D1 均为 `1-1 / 2-2 / 2-1`，合格漂移为 −18.106 个百分点，对冲为 `1-1 / 2-2 / 1-2`。9 组公开预测的核心数值、441 个矩阵单元及完整大比分预警跨版本一致。[父版独立复现](parent-repro/casebook.html) · [同字节对照](donor-comparison-a643f36/comparison.json) · [文件校验](donor-comparison-a643f36/SHA256SUMS)

## 现场复跑

使用装有项目依赖的 Python，通过本地 Git 库检出固定提交。指定一个全新的输出目录。仅复现父版时可省略 `--fix-sha`。

```bash
python -B run_public_donors.py \
  --source-git /path/to/local-repository.git \
  --parent-sha bdc802854b717eb0f07d732a08a4343c096f5084 \
  --fix-sha a643f36456105d2dcc616b89f0b53f4637568424 \
  --out /path/to/new-public-result
```

双阶段通过时 `summary.json` 的 `status` 为 `PASS`。`casebook.html` 可直接在浏览器打开，页面链接本轮实跑输入、公开输出、发布及冻结原件。[可执行脚本](run_public_donors.py)
