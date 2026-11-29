# 五大联赛逐射门与逐控球回合的比分实验

候选 `WCPP-POSSESSION-NPXG-1` 比较同一球队、同一批历史比赛与相同的非点球射门。SUM 加总逐脚 xG。POS 对同队、同半场、同原生控球回合中的射门计算至少进一球的概率，再按比赛累加。两组对点球都使用其原始 xG。赛制、球队模型、比分排序、盘口、预测范围和缺数回退见预登记协议。[协议和完整结果](https://github.com/kaka597000/kaka597000-Football-Analysis-Data/tree/data/five-league-possession-npxg-20261129/workspace-updates/20261129-five-league-possession-npxg)

从完整联赛赛程取每队此前六场。完赛日期须严格早于目标比赛日，筛选射门完整性发生在取定这六场之后。普通日期隔离回放、具有历史机构报价时点的回放、实际前瞻冻结各有独立标识。球队数据来源为 StatsBomb Open Data。详见数据包的署名及固定源清单。[StatsBomb Open Data](https://github.com/statsbomb/open-data/tree/4b73468fc5b0f1950f9f66fada70ad3a4f9327cb)

<img src="https://raw.githubusercontent.com/statsbomb/open-data/4b73468fc5b0f1950f9f66fada70ad3a4f9327cb/img/SB%20-%20Icon%20Lockup%20-%20Colour%20positive.png" width="120" alt="StatsBomb">

## 在 Python 3.12 环境复现

从源码仓根目录运行。以下示例将配对数据仓放在相邻目录，使用一个新的工作目录。第一条评分命令仅需要已发布的封存预测与市场面板。

```bash
paired_root=../kaka597000-Football-Analysis-Data
study_dir="$paired_root/workspace-updates/20261129-five-league-possession-npxg"
work_dir=$(mktemp -d)
python scripts/kpi_possession_score.py --panels "$study_dir/inputs/market-panels" \
  --forecasts "$study_dir/forecasts" --out "$work_dir/score-from-sealed"
```

重建特征会从固定的 StatsBomb 公共版本下载约 6.7 GB 事件文件。已有核验缓存可在相同目录使用 `--offline`。原始事件与逐场衍生输入由使用者在本地生成。下列命令只在工作目录写入复跑结果。

```bash
python scripts/kpi_possession_statsbomb.py --out-dir "$work_dir/statsbomb" --workers 8
mkdir -p "$work_dir/prospective"
tar -xzf "$study_dir/inputs/prospective-evidence.tar.gz" -C "$work_dir/prospective"
python scripts/kpi_possession_experiment.py fit \
  --protocol "$study_dir/protocol.json" --panels "$study_dir/inputs/market-panels" \
  --out "$work_dir/artifact.json"
python scripts/kpi_possession_experiment.py predict \
  --protocol "$study_dir/protocol.json" --panels "$study_dir/inputs/market-panels" \
  --artifact "$work_dir/artifact.json" --events "$work_dir/statsbomb/matches.jsonl" \
  --certified-history "$work_dir/prospective/canonical-history-2627.jsonl" \
  --out "$work_dir/forecasts"
python scripts/kpi_possession_score.py --panels "$study_dir/inputs/market-panels" \
  --forecasts "$work_dir/forecasts" --out "$work_dir/review"
cmp "$study_dir/artifact.json" "$work_dir/artifact.json"
diff -rq "$study_dir/forecasts" "$work_dir/forecasts"
cmp "$study_dir/review/results.json" "$work_dir/review/results.json"
```

如需从原始足球数据文件重建市场面板，解包 `inputs/football-data-early.tar.gz` 到独立目录，将该目录传给 `scripts/kpi_possession_market_panel.py --public-dir`，同时传入 `--data-root "$paired_root"` 和新的 `--out` 目录。

前瞻发行入口为 `scripts/issue_kpi_possession.py`。每个预测绑定实际生成时刻、赛前状态、窗口清单和冻结轨道。复盘已发首版使用数据包中的 `forward-issuance/verification.json` 及其逐场记录。
