# PR #151 固定归档重放工具

入口从本地 Git 对象恢复数据，并分别在三份源码的干净检出中重新计算。默认基线是 `0cb4ca68bebec683f5840d681832aa54af05ba21`，默认父提交是 `bdc802854b717eb0f07d732a08a4343c096f5084`。`--head-ref` 指向本轮实际源码提交。工具核对基线是父提交的祖先，且父提交是修复头的第一父提交。

```sh
python -B replay/run_replay.py \
  --source-git "$SOURCE_GIT" --data-git "$DATA_GIT" \
  --baseline-ref 0cb4ca68bebec683f5840d681832aa54af05ba21 \
  --parent-ref bdc802854b717eb0f07d732a08a4343c096f5084 \
  --head-ref "$PR_HEAD_SHA" --out "$REPLAY_OUTPUT"
```

运行环境需要 Git、Python 3.12、NumPy 2.3.5、SciPy 1.17.0。`SOURCE_GIT`、`DATA_GIT` 均为本地仓库目录，`REPLAY_OUTPUT` 采用新目录。`--jobs` 默认 4。数据仓可以由固定提交 `dc8b608b04aeb39006887517376de85feb4b1dae`、该提交的 Git 树和清单中的 251 个 blob 恢复。74 份赛果在运行中由 Git 中的请求台账与原始 ESPN 响应重新认证。[固定路径](replay-required-data.json) · [原件哈希](pinned-input-manifest.json)

每版执行 127 次 `runtime.prediction_service.run()`。其中一个原 fixture 经 `predict_active.main()` 调用同一函数，在发布边界截获载荷用于只读验证。两套公开复盘各运行 `batch/top3 × first/latest`，三版合计 24 次。首版账本的资格分母和大小球五类结算逐场独立复核。15 个原归档视图按原冻结 ID 在本次全批首版及最新版报告中定位。

| 输出 | 内容 |
| --- | --- |
| `summary.json` | 机器判定 `status`、锁定源版本、输入校验、实际执行次数、保护字段和正式账本 |
| `REPLAY.md` | GitHub 可阅读的验证结果 |
| `by-freeze.json` | 127 份原冻结的逐场状态、矩阵、HS 完整对象、现役值和 V2 诊断对照 |
| `comparison.json`、`archive-review-views.json` | 完整三版对照，以及 15 个归档视图的成员及 138 行投影指纹 |
| `inputs/fixed-input-verification.json`、`inputs/result-provenance.json` | Git 对象验证、赛果来源和原时钟 |
| `runs/baseline/`、`runs/parent/`、`runs/head/` | 三版逐场完整预测、原 JSON、Markdown、实际 CLI 参数及日志 |

完整稳定预测比较归一生成时钟和执行目录，源码身份逐次核对。结果目录中的历史重放和原冻结影子分母分别报告。[GitHub Actions 调用](github-actions.md)
