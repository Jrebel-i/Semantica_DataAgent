# 融合检索与 MCP 结果约定

当前排序参数版本为 `6`（`get_capabilities.ranking_version == "6"`），使用倒数排名融合，k 为 60；精确、别名、全文、向量、图展开的权重分别为 2、1.25、1、1、0.5。无产出表的任务分数乘以 0.5。`alias` 与 `fulltext` 视为同一词法通道：两者同时命中仍为中置信度，只有再叠加向量或图展开等独立通道才升为高置信度。精确命中或两路及以上独立通道命中为高置信度；仅词法命中为中置信度，其他为低置信度。置信度是排序信号，不是概率。

**返回顺序即最终排名**，客户端不得自行按 `score` 重新排序；`score` 字段仍保留原始融合（RRF）分数。当数仓型项目显式启用重排且查询范围为 `scope=docs`（含可选 `category`）时，检索会在最终融合之后、歧义标记与 `top_k` 截断之前对融合列表前缀（最多前 30 条、非空正文段落）执行单次模型重排并按重排结果重排对应位置；其余项目类型、其它范围（包括 `scope=all` 即使传入 `category`）、开关未启用或可送段落少于 2 条时跳过重排。重排请求超时、限流、并发槽位已满、返回错误或协议校验失败时，整批回退并严格保留本次融合基线顺序。

`scope=all` 与 `scope=fields` 包含 Concept，REST 也支持单独查询 `scope=concepts`。Concept 的 `name` 或任一 `synonyms` 与查询按 `trim`、大小写不敏感整词相等时记 `alias` 来源；子串不命中。同一别名命中多个 Concept 时，在 `top_k` 截断前计数，相关命中封顶为中置信度；有 `MAPS_TO` 时，只有与这些共享别名 Concept 有映射关系的 table/字段会因全文与向量双命中降级，没有 `MAPS_TO` 的旧知识代仍按全文与向量双命中的 table 降级；含 `exact` 来源的命中不降级。封顶只下调高置信度，不提高低置信度。尚未重建、仍只有旧全文索引的知识代不会通过全文命中 Concept，但别名与向量通道仍可用。

命中 Concept 时，图展开沿 `MAPS_TO` 找到映射的表或字段；命中物理表或字段时可以反向找到 Concept。展开中的映射同时挂到 Concept、映射目标和所属表的 `concept_matches`。同一命中里的同一 Concept 只展示一条完整映射，主映射优先，同等主次时按说明和条件字典序选择。不同 Concept 按主映射优先、再按 `concept_ref` 排序。元素包含概念名、`concept_ref`、`description`、`condition` 和 `is_primary`，未展开到映射时为空列表。REST/OpenAPI 将 `concept_matches` 声明为可选字段。

`scope=tables` 只返回表，精确表名优先。字段注释、文档和 Concept 都可作为找表线索。Concept 直接映射的表和映射字段的所属表记为 `graph` 来源。共享别名命中的映射表沿用置信度封顶规则，有精确命中的表保持高置信度。`scope=fields` 仍可返回 Concept 候选。

当至少两个不同文档的候选段落都包含查询词时，标记为**可能歧义**并列出段落引用。该保守规则提示调用方核对原文，并不证明口径确有冲突；它只检查已召回的段落和字面查询词。

所有 MCP 工具接受 `cursor`。每页最多 25 条或 12,000 字符；单个值过大时通过 `result_fragment` 返回 JSON 文本片段，客户端应拼接全部片段后解码 JSON。续页必须使用相同工具和参数。每页重新执行工具，因此知识内容变化后应从头分页。

列表型工具的 `outputSchema` 接受 `result` 数组页和 `result_fragment` 字符片段页。两种页都可以带 `truncated` 和 `next_cursor`，有 `next_cursor` 时继续请求下一页。

对数仓型项目的 `search_knowledge(..., scope="docs")`（含重排关闭、跳过、生效与回退），分页使用 v2 一致性游标并在两阶段校验：

1. **检索前校验**（先完成权限与项目解析，不触发 embedding、图/向量存储或重排调用）：校验游标版本（`v == 2`）、`project_id`、参数指纹（`fingerprint`）、分页模式（`items` / `chars`）、非负整数 `offset`、元数据字段类型与 `payload_sha256` 格式；旧版 v1 游标、跨项目游标、参数不匹配或畸形游标直接返回 `invalid_input`（“游标已失效或不匹配，请移除 cursor，从第一页重新检索”）。若将数仓 `docs` 产出的 v2 游标带入非数仓 `docs` 请求，也会在检索前直接按失效游标拒绝。
2. **检索后校验**（复用同一次检索返回的 `SearchResult` 元数据与规范 JSON 编码 `ensure_ascii=False, sort_keys=True, separators=(",", ":")`）：校验本次实际 `project_id`、`generation`、`policy_fingerprint`、`rerank_status`、分页模式（`items` / `chars`）、完整待分页结果规范 JSON 的 SHA-256 及偏移边界（`0 <= offset < 总条目数或总字符数`）。任一项失配返回 `invalid_input`（“检索结果已变化，请移除 cursor，从第一页重新检索”），客户端应移除 `cursor` 从第一页重新检索，不得拼接失效续页。

工具输入或业务校验失败返回 `invalid_input`（不可重试）；连接和超时失败返回 `unavailable`（可重试）；其他异常返回 `internal_error`（不可重试）。错误信息与下一步建议使用固定文案，不包含内部异常详情。

## MCP 项目选择

每个 MCP 请求只服务一个项目。优先级固定为：在线 agent 凭据绑定的项目 > 请求显式选择 > 与 REST 相同的缺省规则（能访问默认项目就用默认，否则只有一个可访问项目就用它，否则要求指定）。普通令牌用查询参数 `project` 或请求头 `X-Dataagent-Project` 二选一；两者同时出现且不一致时返回 `invalid_input`。凭据绑定的项目不能被请求参数覆盖，指向其它项目时统一按“项目不存在”拒绝。

未指定项目且令牌可访问多个项目时返回 `invalid_input`，消息以 `请指定项目` 开头并列出可访问的 `id（名称）`。项目不存在、无权限都返回同样的“项目不存在”，不泄露项目是否存在。`get_capabilities` 返回当前解析到的 `project` 与请求者可访问的 `projects`；`ask_dataagent` 在非默认项目上返回明确的工具错误。


## 项目类型与工具集

项目类型在创建时确定，之后任何接口都不能修改。`tools/list` 按请求解析出的项目类型过滤：数仓型项目返回全部工具；文档型项目只返回 `search_knowledge`、`read_document`、`list_categories`、`read_category_index`、`request_clarification`、`propose_correction`、`report_knowledge_gap` 和 `get_capabilities`。调用被排除的工具返回 `invalid_input`，消息为“该项目类型不支持此工具”。`get_capabilities.tools` 与 `tools/list` 返回同一份过滤后的列表；项目解析失败时工具列表为空，不回退到全部工具。权威表是 `backend/src/semantica_dataagent/project_types.py` 的 `TOOL_PROJECT_TYPES`，新增工具必须归类。
