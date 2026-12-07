# model/ 分文件存储契约

每个文件存放一个聚合根。路径从项目源目录起算，仅接受 UTF-8 的单文档
`.yaml` 文件。路径决定聚合类别。目录和文件名供浏览，移动或重命名文件时
保留内容中的身份即可保留对象身份。路径下的隐藏文件、符号链接、未知类别、
重复 YAML 键和无效内容会导致读取失败。

| 路径 | 聚合根与身份 | 文件内容与投影 |
| --- | --- | --- |
| `model/datasets/<db>/<table>.yaml` | 表的 canonical ref，含可选 catalog | `table` 与 `fields`。字段的 catalog、database、table 必须和父表相符。 |
| `model/metrics/<category>/<name>.yaml` | `metric.ref` | `metric` 与 `variants`。主口径和各变体均使用现有指标定义 schema，各有独立 ref。 |
| `model/concepts/<domain>.yaml` | 文件内的 `id` | `concepts` 保存本域概念及映射，概念各有独立 ref。 |
| `model/knowledge/<category>/<topic>.yaml` | 文件内的 `id` | `rules` 保存带 ID 的规则、例外和示例。各条目投影为只读文档 `document:model/<topic-id>/<rule-id>.md`。 |
| `model/overrides/<entry>.yaml` | 文件内的 `id` | 单条覆盖：`section`、`key`、`value`。条目独立使用 revision 链；构建时覆盖作为合并输入。 |

例如，`model/concepts/commerce.yaml` 可以包含：

```yaml
id: sales
concepts:
  - ref: concept:orders
    name: 订单
    maps_to:
      - ref: table:shop.orders
```

`CanonicalAdapter.read` 按文件路径排序，保留文档内数组顺序，产生 canonical
records 与源文件 SHA-256。派生规则文档有独立内容哈希和源文件路径。
`knowledge.read_sources` 在来源目录共享锁内合并已启用的适配器结果。只要
重复 ID 涉及 model 记录，就报告双边路径。概念映射及文档引用、指标依赖及
粒度字段、替换关系和证据指针在完整来源记录中解析。悬空引用报告发起文件，
缺失的证据章节也报告目标文档路径。旧 overrides 在后续阶段应用。
`datasets` 中的表和字段使用当前 canonical schema，来源间属性裁决由 T4 承接。

## Ownership

`plugins.require_model_writer` 注册审批流（`approval`）、演化通道（`evolution`）
与覆盖载入器（`overrides_adapter`）对上述路径的写权限，供后续写入口调用。
`overrides_adapter` 只可写入 `model/overrides` 的 revision 链，不可写其他 model
聚合。`canonical` 是 model 文件的源适配器。构建入口拒绝其他适配器对 model
路径的目录归属声明和文件来源声明。仓库写入入口与冻结守卫接线由 T9 和 T16 承接。

## 属性来源和版本

事实可通过 `provenance.attributes` 按属性名声明 `origin`、`layer`、
`verified`、`confidence`、`derived_from`、`evidence_refs`。字段名、类型、
分区等物理属性只接受 L0a。描述属性的来源优先级为 L1、L2、L0。旧数据的
实体级来源作为属性来源的默认值。人工审批可以验证来自文档或 LLM 的内容，
此时属性保留原始来源。

构建根据应用覆盖前的 L0a/L0b 输入生成 `fingerprints.l0b_inference_fingerprint`，
根据生效属性及其来源生成 `fingerprints.entry_effective_version`。可选的
`state` 对象独立记录生命周期、可信度和复核状态。

`GET /api/v1/adjudications?fact_ref=…` 使用发布构建的事实引用，联查覆盖、
审批冲突和变更影响修复的裁决。记录携带属性、候选、胜出候选、拒绝原因与
构建 ID。审批或修复候选尚未发布时没有胜出候选。

## 不可变 revision

`semantica_dataagent.revisions` 按项目源目录和聚合路径提供 `read`、
`history`、`append`、`rollback`。聚合路径沿用上表，身份取自内容。
首次修改已有文件会把原文留作第一条 revision。后续保留同一个聚合路径，
同一聚合身份也只能在一个路径下开启链。整个聚合是本接口的版本粒度，
聚合投影出的记录共享 revision。

- `model/revisions/objects/<类别>/<聚合路径片段>/<rev>.yaml` 保存不可变
  对象。对象包含 `revision.{rev,supersedes_rev,generation}` 和完整 `data`。
- `model/revisions/heads/<类别>/<聚合路径片段>` 保存当前源链头的 revision ID。
  同一源目录锁内先提交对象，再原子替换链头。读取和按 ID 还原只承认从链头
  可达的对象。若替换链头前中断，上一个链头仍可读，重试可使用同一个
  预期链头。若中断发生在替换之后，重试前应重新读取链头。
- `append` 和 `rollback` 要求传入调用者读取的 `expected_rev`。
  未版本化条目用 `None` 开启链。预期链头已变化时抛出
  `RevisionConflict`（HTTP 409）。回滚复制目标的完整内容，并将当前链头
  作为前驱。owner 使用 `approval`、`evolution` 或仅限覆盖载体的
  `overrides_adapter`，登记在 `plugins.MODEL_REVISION_WRITERS`。
- `append_many_locked` 在调用方已持有源目录锁时批量写多条链。写对象与链头前
  先落 `.git/dataagent-revision-batch.json`；失败立即回滚，进程中断后下次进入
  `source_directory.repository()` 时按 journal 判断提交是否发生并完成或回滚。
  覆盖替换产生的 tombstone 仍是正常 revision，历史读取不去除已提交版本。
- 已有聚合的 L0a/L0b 推断输入由原来源维护。revision 写入口校验这些输入
  保持一致。通用上传保护 revision 对象和链头，以及会递归恢复这些文件
  的上传目标。普通聚合可上传到 `model/datasets` 等子目录。
- Canonical 读取源链头，将实际链头文件记为该聚合投影的来源，并校验
  原有 schema 和引用。T4 事实的生效版本包含 revision ID，推断指纹
  继续取合并前的推断输入。已构建节点通过现有 `generation` 属性关联
  发布代。源 revision 的 `generation` 保留为 `null`，因为同一个源
  revision 可被多次构建。写入与历史读取均不触发构建或切代。

写接口自行取得源目录锁。接线时须在 `source_directory.repository()` 的
持锁区外调用，或由统一的写事务复用同一次加锁。
