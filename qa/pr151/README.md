# PR #151 辅助赛事身份回执复验工具

本次复验以 `a643f36456105d2dcc616b89f0b53f4637568424` 为直接父版，固定开发基线 `0cb4ca68bebec683f5840d681832aa54af05ba21` 和数据仓提交 `dc8b608b04aeb39006887517376de85feb4b1dae`。上一轮报价修复前的 `bdc802854b717eb0f07d732a08a4343c096f5084` 用于报价反控。产品 SHA 与其他身份由唯一版本文件固定。 [版本固定文件](pins.json)

辅助身份与报价专项输入基于公开审核描述及仓库用例重建，标记为 `RECONSTRUCTED_SYNTHETIC`。独立审核人的原始 QA 包暂未取得。历史重放使用固定数据提交内的 127 份真实冻结记录及原生赛果响应。 [报价专项](public/README.md) · [归档重放](replay/README.md)

## 查阅 GitHub Actions 工件

工作流从独立 QA 分支读取验证工具及 Git 数据对象，另行检出固定产品提交。它验证产品提交、仓库状态和版本关系，再打包真实源码 Git 对象。Python 3.12.14、NumPy 2.3.5、SciPy 1.17.0 按各自字节数和 SHA-256 校验后纳入工件。 [Actions 运行记录](https://github.com/kaka597000/Football-Analysis/actions/workflows/pr151-aux-identity-qa.yml)

| 工件内路径 | 内容 |
| --- | --- |
| `results/SUMMARY.md`、`results/summary.json` | 中文摘要、执行次数、产品版本和各步骤退出码 |
| `results/logs/`、`results/gates/` | 实际运行日志及四条仓库门控回执 |
| `results/bridge/summary.json` | 两家提供商三条读取路径的 144 条回归检查及 84 条报价供体对照 |
| `results/public/casebook.html` | 同一批报价输入在三版的 27 份公开预测、发布及首冻 |
| `results/archived-quotes/` | 上轮 9 份发布与首冻按字节校验，9 份报价输入在固定、本机两种 NumPy 配置分别复算 18 次 |
| `results/auxiliary/README.md` | 辅助身份凭证逐例对照和输入、预测、发布、首冻路径 |
| `results/replay/REPLAY.md`、`results/replay/by-freeze.json` | 固定归档重放摘要、三版 381 次预测、24 次公开复盘和逐场对照 |
| `source-checkout.json`、`results/git-verification.json` | 独立源码检出及本地 Git 还原验证 |
| `kit/`、`SHA256SUMS` | 复跑脚本、锁定依赖、源码包、数据包及文件校验清单 |

工件中原始 CLI 回执保留运行时路径。逐例索引提供解压后可用的相对路径。数据包包含验收所需的 251 个固定文件，其余来源路径按清单提供完整 Git 树条目及所列附带文件。离线运行逐一核对所需文件的 Git blob 与 SHA-256。 [数据树与对象清单](objects/manifest.json) · [固定输入清单](replay/pinned-input-manifest.json)

原报价输入的两种 NumPy 指令配置、原始发布和冻结文件均可逐例核查。[原件及数值运行条件](archived-quotes/README.md)

## 从离线工件重跑

在 Linux x86-64 环境解压工件，使用 Git、sh、tar 和 GNU `sha256sum`。随包 Python 和依赖支持断网安装。结果写入新的同级目录。

```sh
sha256sum -c SHA256SUMS
sh kit/run-offline.sh ../pr151-aux-identity-review
```

也可单独还原 Git 对象，使用自行选择的审核脚本读取固定数据和源码。还原仓的 `product`、`parent`、`pre_quote_fix` 和 `baseline` 指向 Git 验证回执中的版本。

```sh
python3 -B kit/tools/restore_git.py --out ../pr151-offline-repos
git clone --no-checkout ../pr151-offline-repos/source.git ../pr151-product
git -C ../pr151-product checkout --detach refs/heads/product
```
