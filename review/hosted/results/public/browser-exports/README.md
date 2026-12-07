# PR #151 两个报价回归反控

以下 JSON 为合成重建用例的浏览导出。每份包含公开 CLI 实际读取的完整输入、输入字节哈希、供体字段指针、声明与实测哈希、各阶段发布和冻结原件的链接。原始审查附件尚未取得。

| 浏览导出 | 报价修复前输入 | 直接父版输入 | 新版输入 |
| --- | --- | --- | --- |
| [invalid_secondary.json](invalid_secondary.json) | [输入](../pre_quote_fix/invalid_secondary_file/fixture.json) | [输入](../parent/invalid_secondary_file/fixture.json) | [输入](../fix/invalid_secondary_file/fixture.json) |
| [invalid_cached_response.json](invalid_cached_response.json) | [输入](../pre_quote_fix/invalid_cached_donor/fixture.json) | [输入](../parent/invalid_cached_donor/fixture.json) | [输入](../fix/invalid_cached_donor/fixture.json) |

次级文件用例的实际重建供体是 CLI 读取的文件。缓存用例的实际供体在输入 `fixture.json` 的`quote_source_evidence` 内，导出中的 `fixture_json_pointer` 指向该记录。[实际次级供体文件](../reconstructed-inputs/invalid_secondary.json)

每个阶段目录保留预测输出及发布流水。`runs` 指向实际冻结原件和可核验的记录哈希。[浏览索引](../casebook.html) · [复验摘要](../summary.json)
