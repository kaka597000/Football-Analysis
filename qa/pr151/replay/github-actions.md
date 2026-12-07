# GitHub Actions 调用

工作流先恢复完整源码 Git 仓及固定数据对象仓。将本目录放入 `qa/pr151/replay/`，并在准备好 Python 和数值依赖之后执行以下步骤。`PR_HEAD_SHA` 使用实际补丁提交的完整 SHA。`REVIEW_SOURCE_GIT` 和 `REVIEW_DATA_GIT` 指向已恢复的本地仓库。

```yaml
- name: Recompute the three WCPP source revisions
  shell: bash
  run: |
    set -euo pipefail
    python -B qa/pr151/replay/run_replay.py \
      --source-git "$REVIEW_SOURCE_GIT" \
      --data-git "$REVIEW_DATA_GIT" \
      --baseline-ref 0cb4ca68bebec683f5840d681832aa54af05ba21 \
      --parent-ref bdc802854b717eb0f07d732a08a4343c096f5084 \
      --head-ref "$PR_HEAD_SHA" \
      --github-summary "$GITHUB_STEP_SUMMARY" \
      --out "$RUNNER_TEMP/pr151-replay"
```

机器判定取 `$RUNNER_TEMP/pr151-replay/summary.json` 的 `status`。非零退出与 `FAIL` 表示这次运行未通过。可按工作流交付方式保留 `REPLAY.md`、`summary.json`、`by-freeze.json`、`comparison.json`、`archive-review-views.json` 和 `runs/`。`--github-summary` 同步写入本次步骤的 Markdown 摘要。
