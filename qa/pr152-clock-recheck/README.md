# PR #152 首冻时钟复验增量

`revision.txt` 固定本次复验提交，`tree.txt` 记录根树，`source.bundle` 需要原审核提交 `fae4ed37c2a6d1eb07059c8f983100b840827a8c`。原 15 卷提供基线源码、冻结数据和 Python。四项门控与 P1 定向结果见 `gates.md`。[PR #152](https://github.com/kaka597000/Football-Analysis/pull/152) · [原 15 卷及索引](https://github.com/kaka597000/Football-Analysis/actions/runs/47851971164)

## 离线导入并复跑 P1

在 Linux x86-64 环境中，`original` 指原包 `kit/run-offline.sh` 产出的目录，内有 `repos/head`、`repos/base`、`repos/data` 和 `runtime/python`。变量使用绝对路径，`result` 使用尚未存在的路径。从已解压的增量目录执行以下命令。

```sh
delta=$(pwd -P)
original=/path/to/pr152-review
result=/path/to/pr152-clock-review
sh "$delta/recheck.sh" "$original" "$result"
```

入口核对逐文件 SHA-256、bundle 前置提交、修订提交对象和根树，再从原审核工作树创建独立的 `source` 工作树，并用原包的 Python 运行 P1 定向用例。`gates.md` 列出在 `source` 内复跑四项门控的命令。

## 用相同冻结输入复跑两条流程

原 `replay.py` 与 `review.py` 共用 `replay.py` 中的审核提交锁定值。以下命令核对原脚本摘要，在新的审核目录复制脚本，只把副本中的 `head` 指向已校验的修订提交。两个流程都使用原包的 `repos/base`（`52de4105bca9da0eb77e8b868a26224c0f6bbb10`）和 `repos/data`（`d03d64d30c98002d3fe5ebe1655d52848a561485`）。

```sh
kit=/path/to/pr152-offline/kit
driver="$result/replay-driver"
(
  set -eu
  cd "$kit"
  sha256sum --strict --check <<'SUMS'
b97e68da18e1ee3b64eb9a3300dfdcf9940c092b96e1f7688105774601a866b9  replay.py
4bf45a2befdb80bec4af43952d7e97f74e391c283f1ae8bb8123d9a6321035ff  review.py
SUMS
  old=fae4ed37c2a6d1eb07059c8f983100b840827a8c
  new=$(cat "$delta/revision.txt")
  test "$(git -C "$result/source" rev-parse HEAD)" = "$new"
  test "$(grep -Fxc "    'head': '$old'," replay.py)" -eq 1
  mkdir -- "$driver"
  sed "s/^    'head': '$old',\$/    'head': '$new',/" replay.py > "$driver/replay.py"
  cp -- review.py "$driver/review.py"
)

py="$original/runtime/python/bin/python3.12"
"$py" -B "$driver/replay.py" \
  --base "$original/repos/base" --head "$result/source" --data "$original/repos/data" \
  --out "$result/replay"
"$py" -B "$driver/review.py" \
  --base "$original/repos/base" --head "$result/source" --data "$original/repos/data" \
  --out "$result/review"
```

`replay/summary.json` 提供 127 份冻结的逐场比对，`review/summary.json` 提供两套公开复盘入口按首版和最新版的结果。
