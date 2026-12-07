# PR #151 Donor 复验证据

本次 GitHub Actions 使用产品提交 `a643f36456105d2dcc616b89f0b53f4637568424`、父提交 `bdc802854b717eb0f07d732a08a4343c096f5084` 与评审基线 `0cb4ca68bebec683f5840d681832aa54af05ba21`。数据对象固定在提交 `dc8b608b04aeb39006887517376de85feb4b1dae`。运行凭据覆盖四条仓库门控、两家盘口的三条读取路径、真实公开预测和首次赛前冻结、127 份历史冻结复跑。 [版本固定文件](pins.json)

公开预测用例按已公开的字段与案例说明重新构造。独立审核人原有 QA 包未在本次验收逐字节比对。合并签核由独立审核人决定。 [公开预测工具](public/README.md)

## 查阅 GitHub Actions 工件

一次性 workflow 从独立证据分支读取脚本及 Git 数据包，并单独检出固定产品提交。校验产品提交与工作树后，从原始 Git 对象生成可检出的源码包。Linux x86-64 的 Python 3.12.14、NumPy 2.3.5 和 SciPy 1.17.0 按版本、字节数和 SHA-256 校验后纳入工件。验收使用这些已校验的本地运行时文件，并逐步保留退出码、北京时间和原始日志。

- `source-checkout.json` 记录独立产品检出的提交、目录树、父提交和源码包摘要。
- `results/SUMMARY.md` 和 `results/summary.json` 记录实际命令与执行结果。`results/logs/` 和 `results/gates/` 保存原始命令日志。
- `results/bridge/` 保存两家盘口三路径核对及每个版本的 28 条供体专项对照。`results/public/` 保存每例真实公开入口命令、输出和首版冻结。`results/replay/` 保存 127 份冻结复跑的数据对象校验、逐场结果和对照摘要。
- `kit/` 包含核对脚本、完整源码提交对象、原始数据提交和完整 Git 目录树，以及验收所需的固定文件。每个所需文件均逐一核对 Git blob 与 SHA-256。其余数据文件只有对应树条目。

顶层 `SHA256SUMS` 登记了 312 个文件，工件内另含 18 个空锁文件。`kit/replay/pinned-input-manifest.json` 登记了 251 份输入的 Git 对象和 SHA-256，运行时的 `results/replay/inputs/result-provenance.json` 也逐份记录了结果。原件以原始 Git blob 保存于 `kit/objects/data.pack`。复跑时会按固定目录树还原并重新验证这些字节。

## 从离线工件重跑

在 Linux x86-64 及 Git、sh、tar、GNU `sha256sum` 可用的环境中，可解压 Actions 工件后校验文件并运行其中的脚本。随包解释器、依赖和 Git 对象均可在断网环境使用。结果写到新目录。

```sh
sha256sum -c SHA256SUMS
sh kit/run-offline.sh ../pr151-offline-review
```

可将源码和数据 Git 对象单独恢复，供审核人使用自己的验证代码。源码包保留固定产品提交的完整可检出历史，数据包包含归档复验所需的 251 个路径及其他已登记对象。读取固定数据文件时使用已验证的 Git blob 或对应路径。

```sh
python3 -B kit/tools/restore_git.py --out ../pr151-offline-repos
git clone --no-checkout ../pr151-offline-repos/source.git ../pr151-product
git -C ../pr151-product checkout --detach a643f36456105d2dcc616b89f0b53f4637568424
```
