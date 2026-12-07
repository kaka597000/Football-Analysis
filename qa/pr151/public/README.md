# PR #151 报价时钟供体公开入口复验

报价、赛事身份和赛前时点基于公开审核描述重建，产物标为 `RECONSTRUCTED_SYNTHETIC`。三版使用同一批用例字节、独立冻结目录及系统时钟。

| 核验用例 | 报价修复前 `bdc8028` | 直接父版 `a643f36` | 辅助身份修复版 |
| --- | --- | --- | --- |
| 合法原文只有 `payload` | `none` | `none` | `none` |
| 主、次原文均合法 | `high` | `high` | `high` |
| 次级原文与声明的 SHA-256 冲突 | `high` | `none` | `none` |
| 缓存供体原文与索引 SHA-256 冲突 | `high` | `none` | `none` |
| 主原文无效 | `none` | `none` | `none` |
| 主原文无效，次级原文合法 | `none` | `none` | `none` |
| 合法缓存供体 | `high` | `high` | `high` |
| 独立回执绑定实际原文 | `high` | `high` | `high` |
| 独立回执绑定错误原文哈希 | `none` | `none` | `none` |

驱动核对 27 份实际 `DELIVERED`／`FIRST_PREMATCH` 回执、冻结记录哈希、发布请求哈希和赛前时钟。D1、矩阵和完整大比分预警跨版对照。`casebook.html` 链接逐例实际运行文件。两个核心反控的完整输入与字段定位见输出目录 `browser-exports/`。

## 单独复跑

使用与主 kit 相同的 Python 及依赖。`SOURCE_GIT` 指向还原的本地源码库，`PR_HEAD_SHA` 取自版本文件，`PUBLIC_OUTPUT` 使用新目录。 [版本固定文件](../pins.json)

```sh
python -B run_public_donors.py \
  --source-git "$SOURCE_GIT" \
  --pre-quote-fix-sha bdc802854b717eb0f07d732a08a4343c096f5084 \
  --parent-sha a643f36456105d2dcc616b89f0b53f4637568424 \
  --fix-sha "$PR_HEAD_SHA" --out "$PUBLIC_OUTPUT"
```
