# PR #152 报价资格复验增量

`source.bundle` 自原 15 个分卷还原出的 `fae4ed37c2a6d1eb07059c8f983100b840827a8c` 追加三次修订。退审提交见 `reviewed.txt`，本轮提交见 `revision.txt`，对应根树见 `tree.txt`。六次原始条件复现及原样复跑的逐例实际回执在 `public-status-receipts.json`，固定数据与门控记录在 `regression-receipt.json` 和 `gates.md`。[PR #152](https://github.com/kaka597000/Football-Analysis/pull/152) · [原分卷与索引](https://github.com/kaka597000/Football-Analysis/actions/runs/47851971164)

## 离线导入与定向验证

`original` 指原包 `kit/run-offline.sh` 生成的结果目录，包含 `repos/head`、`repos/base`、`repos/data` 和 `runtime/python`。用绝对路径指定结果目录，从解压后的增量目录执行。

```sh
delta=$(pwd -P)
original=/path/to/pr152-review
result=/path/to/pr152-eligibility-review
sh "$delta/recheck.sh" "$original" "$result"
```

入口核对 ZIP 内的逐文件 SHA-256、bundle 前置提交、各修订之间的提交关系及最终根树，使用还原包内的 Python 运行实际公开预测、首冻、复盘和参数化资格测试。源码在 `$result/source`。

## 固定冻结、复盘与历史复算

`kit` 指原分卷解压后的工具目录。以下命令校验原工具的 SHA-256，并为新提交创建单独的复跑副本。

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
  revision=$(cat "$delta/revision.txt")
  test "$(git -C "$result/source" rev-parse HEAD)" = "$revision"
  test "$(grep -Fxc "    'head': '$old'," replay.py)" -eq 1
  mkdir -- "$driver"
  sed "s/^    'head': '$old',\$/    'head': '$revision',/" replay.py > "$driver/replay.py"
  cp -- review.py "$driver/review.py"
)

export GIT_ALLOW_PROTOCOL=file GIT_NO_LAZY_FETCH=1 GIT_NO_REPLACE_OBJECTS=1
export PYTHONHASHSEED=0 PYTHONNOUSERSITE=1 PYTHONDONTWRITEBYTECODE=1
export OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 MKL_NUM_THREADS=1 BLIS_NUM_THREADS=1
export VECLIB_MAXIMUM_THREADS=1 NPY_DISABLE_CPU_FEATURES=AVX512F
py="$original/runtime/python/bin/python3.12"
"$py" -B "$driver/replay.py" \
  --base "$original/repos/base" --head "$result/source" --data "$original/repos/data" \
  --out "$result/replay"
"$py" -B "$driver/review.py" \
  --base "$original/repos/base" --head "$result/source" --data "$original/repos/data" \
  --out "$result/review"
"$py" -B "$result/source/scripts/replay_candidate_history.py" \
  --source-root "$result/source" --source-ref "$(cat "$delta/revision.txt")" \
  --base-ref 52de4105bca9da0eb77e8b868a26224c0f6bbb10 \
  --data-root "$original/repos/data" --data-ref d8dbad50b1e45a250716fa84050af3a18412f55c \
  --out "$result/history.json" --rows-out "$result/history-rows.jsonl"
```

预测和复盘生成各自的 `summary.json`。历史回执同时输出 4,004 场逐场记录，可核对 `regression-receipt.json` 中的 SHA-256。
