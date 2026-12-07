# PR #151 托管附加复算失败诊断

失败工件 `16058431631` 的 `valid_payload_only` 输入在 `a643f36456105d2dcc616b89f0b53f4637568424` 复算后，结果差异随 NumPy 的 AVX512F 运行时派发切换。使用失败工件附带的 Python 3.12.14、NumPy 2.3.5、SciPy 1.17.0，只设置 `NPY_DISABLE_CPU_FEATURES=AVX512F` 就逐案复现失败工件中同一组新鲜输入已发布的稳定摘要。设置前双精度 `exp` 和 `log` 使用 `AVX512_SKX`，设置后使用 `AVX2`。进一步禁用 AVX2 和 FMA3 进入 SSE 基线，九组摘要仍与 AVX2 路径一致。 [本机原生复算](parent-native.json) · [禁用 AVX512F](parent-avx512f-disabled.json) · [SSE 基线](parent-sse.json)

| 新生成 `valid_payload_only` 的比较 | 实测 |
| --- | --- |
| 失败工件精确输入 SHA-256 | `1e4aff8568721cbae8c911763a701fa74794fae6c7886515217d5c5fdf669d1d` |
| 本地原生复算与托管输出 | 698 个双精度字段及 8 个派生矩阵哈希不一致，结构一致 |
| Sharp 矩阵格 | 310/441 个末位存在差异，最大绝差 `2.7755575615628914e-17`，最大 3 ULP |
| 冷门预警、漂移及比分 | 逐项精确一致 |
| 设置 `NPY_DISABLE_CPU_FEATURES=AVX512F` 后 | 9/9 托管用例完整稳定 SHA-256 精确相等 |

举例，主用例托管矩阵 `[0][0]` 为 `0.02376612943072637`，本地原生为 `0.023766129430726365`。原相同摘要逻辑已经排除发布时间、输出路径和发布回执。本次用 `results/public/parent/{case}/fixture.json` 各自的精确字节重算，逐字段比较只出现上述浮点及派生矩阵哈希差异。改变 OpenBLAS 核心设置对该探针无影响。 [探针运行结果](numeric-route-sweep.log)

上轮工件 `16044424901` 的九个原样输入在本机原生模式逐案与上轮已发表的 stable SHA 精确匹配。对同样的输入和固定轮子禁用 AVX512F 时，父版 `a643f36` 和修复版 `5e90eab` 的九个完整摘要各自逐案精确相等，并且与独立 SSE 基线测得的九个摘要一致。原文件 SHA、冻结记录 SHA、冷门等级、具体漂移与比分等均已核验。 [修复版固定派发复算](fix-avx512f-disabled.json) · [九案 SHA 与日志合约](portable-archived-pins.json)

本轮托管与离线脚本逐份匹配已发表原样输入、载体、预测 JSON、冻结 JSON 的实际文件 SHA-256 和记录自身哈希。针对托管重算，固定 `NPY_DISABLE_CPU_FEATURES=AVX512F` 后启动解释器，用九个预先固定的可移植摘要逐案精确比较两版复算结果。保留上轮已发表 stable SHA 作为原始证据，两套摘要各自关联其派发条件。 [随工件运行的对照脚本](../../qa/pr151/archived-quotes/replay_retained.py) · [NumPy CPU 派发配置](https://numpy.org/doc/stable/reference/simd/build-options.html)
