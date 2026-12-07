# 盘口桥接复验

用原始父提交 `bdc802854b717eb0f07d732a08a4343c096f5084` 的同一份夹具构造两家提供方的离线归档。父、修复两版各从 Git 原提交解包，分别运行真实归档适配器、`attach_market_bundle()` 和 `runtime.prediction_service.run()`。所有场景为合成协议夹具，主审原始 QA 附件未取得。[合成输入来源及父版、修复版回执](../public/browser-exports/README.md)

## 运行

`--source-git` 指向已包含父、修复两个固定提交的本地仓库或 GitHub Actions 检出。三个 Python 脚本位于证据分支的 [qa/pr151/bridge](../../qa/pr151/bridge) 目录。实测环境为 Python 3.12.14、NumPy 2.3.5、SciPy 1.17.0。运行程序只读取 Git 源，禁用 Git 外部传输，临时解包后清理工作区。

```bash
python3 -B qa/pr151/bridge/run_bridge_replay.py \
  --source-git "$GITHUB_WORKSPACE/source" \
  --product-sha a643f36456105d2dcc616b89f0b53f4637568424 \
  --out "$RUNNER_TEMP/bridge-replay"
```

`summary.json` 的 `status` 为 `PASS` 时退出码为 0。原 16 组分别走归档目录、完整 JSON 往返、只复用 1X2 行的 JSON 往返。每版每路均有 4 组合格漂移和 12 组无漂移负控，投影报告逐字节一致。 [结果](summary.json) · [父版16组](baseline.json) · [修复版16组](candidate.json)

## 供体校验

每版新增 28 组。两家提供方各在三条路径上运行次级文件和缓存响应的正负对照，另各运行一组原生目录来源文件的正负对照。完整 JSON 在早期桥接输出序列化前附上供体。目录直接读取只能原生携带归档响应，额外次级文件和缓存供体在该路径的统一输出 JSON 边界附加，报告逐例标明注入阶段。共用相同来源哈希的早期大小球行仍凭自身保留的真实响应核验，供体变化针对早期 1X2。

| 每版 28 组 | 父版 `bdc8028` | 修复版 `a643f36` |
| --- | ---: | ---: |
| 14 个正控触发漂移，第三席选 `1-2` | 14 | 14 |
| 2 个原生目录坏来源在桥接拒绝，无漂移，第三席保留 `2-1` | 2 | 2 |
| 12 个字节冲突供体误触发漂移，第三席选 `1-2` | 12 | 0 |
| 12 个字节冲突供体在 `_timed_quote_proof` 拒绝，无漂移，第三席保留 `2-1` | 0 | 12 |

两版逐例复用同一份供体字节，核心预测、正式 KPI 资格及大比分预警的哈希一致。报告记录桥接保留状态、原始与供体 SHA-256、实际调用的 `_timed_quote_proof` 结果、漂移与影子第三席。 [父版供体](donor_baseline.json) · [修复版供体](donor_candidate.json)
