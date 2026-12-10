# 抽取链路的引用召回与有界修复（设计稿）

## 0. 一句话

在保持"每批一次模型调用"主干的条件下，补上抽取链路现在完全缺失的两件事：**批内看不到被引用的其它文档**（静态引用召回），以及**判不了的条目直接丢弃**（有界 agent 修复）。所有新增产物仍必须通过原有的对账校验、L1 门禁、去重与审批。

## 1. 现状核查

| 断言 | 核实结果 | 证据 |
|---|---|---|
| 抽取主循环是"一个 batch 一次模型调用" | 成立 | `backend/src/semantica_dataagent/discovery_doc_source.py:1245-1254`（`for batch in _batches(...)`）；`:1258-1331`（`invoke` → `invoke_llm_json`） |
| 调用的封装是单次 `httpx.post`，不带 `tools` / `response_format` / `stream` | 成立 | `knowledge_synthesizer.py:383-496`；全文件 `grep tools\|tool_choice\|response_format` 无命中 |
| 上下文按字符预算切批，不按 token | 成立 | `discovery_doc_source.py:165-191`（`_batches`）；`project_context.py:167-170`（`doc_source_max_chunks` 默认 20/上限 100，`doc_source_max_chars` 默认 4000/上限 12000） |
| 文档按 ATX 标题切块，单块 ≤900 字符 | 成立 | `markdown.py:135`（`chunks(content, limit=900)`） |
| payload 只有本文档的 chunks/sections/evidence_locations/concepts/tables | 成立 | `discovery_doc_source.py:1245-1254` |
| 批失败只记 errors 并 break/continue，不重问 | 成立 | `discovery_doc_source.py:1337-1349` |
| 跨页只累积 `earlier_concepts`，不含其它文档正文 | 成立 | `discovery_doc_source.py:1226-1233,1378`；`discovery_context.build_document_context` 只给已有绑定/候选/待审提案 |
| 引用闭包只在迁移链路实现 | 成立 | `document_migration.py:171-205`（`resolve_closure`，BFS 5 跳、最多 50 篇、200 次查找）；抽取链路无对应调用 |
| 引用支持 Markdown 链接与 `[[wiki]]` 链接 | 成立 | `document_migration.py:47-48` |
| 19 个 MCP 工具中无"列文档"工具 | 成立 | `app.py:1839-1857` |
| `search_knowledge` 的 `scopes` 支持 `docs`（查 `SDAChunk`） | 成立 | `knowledge.py:3943` |
| `read_document` 读的是代内 `SDADocument.content`，可按 section 取 | 成立 | `document_api.py:206-265` |
| 分类进入 `structured` 后裸读被拒 | 成立 | `document_api.py:186-187`（`RetrievalForbidden: A signed section is required`）；判定见 `migration_category_state.py:212-217` |
| 沙箱只挂 `work` 与 `sessions`，业务文档不经文件系统 | 成立 | `agent_sandbox.py:184-223`；ADR-0005 |
| 全链路无 token 计量 | 成立 | `knowledge_synthesizer.py:483-491` 仅在截断时读 `output_tokens` 打 warning；`Turn`/`DiscoveryRun` 无 token 字段 |

结论：抽取链路**没有任何跨文档上下文**，引用只能靠模型猜；失败项**没有第二次机会**；这两点都是能力缺口，不是提示词问题。

## 2. 目标

1. 批内能确定性拿到被引用文档的锚点内容，来源可追溯。
2. 静态解析覆盖不到的隐式引用，能在受控范围内由 agent 检索补齐。
3. 对账判不了或引文对不上的条目，能有一次带证据的修复机会，而不是直接丢弃。
4. 全部新增能力不改变产物的验收路径：仍走 `_Reconciliation` → L1 门禁 → 去重 → 审批。

## 3. 非目标

- 不替换主干"每批单次调用"的形态。
- 不改迁移链路的产物与接口。
- 不把业务文档或 DTB 数据挂进 agent 工作目录；一切经 MCP。
- 不做 token 计量与成本核算（后置）。
- 不放开工具调用的次数与 token 上限（用户明确要求）；只保留可配的运维兜底。

## 4. 设计决策

### D1 静态引用解析：三类来源 + 闭包复用

在 `_batches` 产出批次后、组装 payload 前，对批内每个 chunk 做引用解析：

1. **Markdown 链接**：`[文本](路径)`，路径解析为源目录相对路径 → `document:<分类>/<文件>`。
2. **Wiki 链接**：`[[ref]]` / `[[ref|文本]]`，沿用 `document_migration._WIKI_LINK` 的语义。
3. **显式 ref**：正文中出现的 `document:<分类>/<文件>` 字符串。

解析结果映射到当前可读代中真实存在的文档；不存在、被过滤或不可见的直接丢弃并计数，不报错。

闭包算法**直接复用** `document_migration.resolve_closure`（BFS + `depth` 去重），不另写一份。抽取链路只取默认 2 跳：引用是为了补上下文，不是为了把整个文档集拉进来。

### D2 召回粒度与预算

- 每篇被引用文档只取**锚点 section**：优先匹配引用文本与 section 标题的交集；无匹配时取该文档首个 section。不整篇注入。
- 单批预算（均可配）：
  - `doc_source_reference_max_docs`：默认 8，范围 0..50（0 表示关闭引用召回）。
  - `doc_source_reference_max_chars`：默认 6000，范围 0..24000。
  - `doc_source_reference_depth`：默认 2，范围 0..5。
- 超预算按"离当前 chunk 的引用顺序"截断，并记录 `references_truncated=true`。
- 按 `doc_ref` 去重；同一文档的多个 section 合并为一条，保留顺序与 `section_ref` 列表。

为什么只取锚点：整篇注入会把 12,000 字符的批次预算挤爆，且引入大量无关内容；锚点 section 是引用语义的最小充分单元。

### D3 payload 契约与 provenance

payload 新增 `references` 段：

```json
{
  "references": [
    {
      "doc_ref": "document:knowledge/manual/销售管理办法.md",
      "section_ref": "sales-policy#refund",
      "title": "退款口径",
      "content": "……",
      "reason": "md_link|cross_ref|implicit_agent",
      "source_chunk_ref": "chunk:..."
    }
  ]
}
```

- 系统提示词增加一条：`references` 只作为上下文，不得直接作为抽取对象；引用中的事实若被采用，必须在提案的 `source_quote` 中指向**本文档**的引文，或在 `references` 用途说明中写明来自哪篇被引用文档。
- 提案 evidence 增加 `source_doc_refs: [...]`，记录本批实际注入的被引用文档，保证审计可回溯。
- **不改义务键**：迁移链路的 `obligation_key` 仍以 `(doc_ref, 归一化陈述)` 计算，引用召回不产生新义务。

### D4 隐式引用的识别与降级

只有当以下两个条件同时成立，才进入 agent 检索：

1. 静态解析结果为空；
2. 批内文本命中暗示词表（如"参见""详见""同…口径""按…执行""口径见""参照"）。

暗示词表做成配置常量，先给最小集合，按误报率迭代。命中但无引用文档时，产出 `reason=implicit_agent` 的检索请求。

为什么加门槛：无门槛会让每批都触发 agent，成本与不确定性失控；门槛让 agent 只处理真正需要判断的批。

### D5 有界 agent 检索子步骤

工具面（全部只读，且都带项目/代作用域）：

| 工具 | 状态 | 用途 |
|---|---|---|
| `list_documents(category?)` | **新增** | 列出当前可读代的文档 ref/path/分类 |
| `search_knowledge(query, scopes=["docs"])` | 已有 | 按内容检索 chunk |
| `read_document(ref, section_ref?)` | 已有 | 读文档或 section |
| `read_concept(ref)` | 已有 | 读已有概念，避免重复造 slug |

约束：

- 输入是"当前批的文本 + 暗示词 + 允许多少字符"，输出只能是 `references` 列表（`doc_ref/section_ref/reason`），**不能直接产出提案**。
- 不限制工具调用次数与 token（按用户要求）；只保留两个可配的运维兜底：`doc_source_agent_wallclock_seconds`（默认 600）与 `doc_source_agent_max_rounds`（默认 20）。到点中断，已获得的结果照常使用。
- 结果回到 D2 的同一套预算与去重逻辑，不享有特权。

### D6 失败修复子步骤

触发条件（满足其一）：

- `_process_batch` 判 `defer` 或 `conflict`；
- `_Reconciliation` 判定 `source_quote` 不在原文、`section_ref`/`chunk_index` 不合法。

修复流程：

1. 把失败条目、对应原文 chunk、失败原因（结构化）作为输入；
2. agent 可用 D5 的只读工具补上下文；
3. 产出的修正提案**重新走** `_Reconciliation` → L1 门禁 → 去重 → `propose_in_project`；
4. 仍失败的条目写入 `deferred_items`，进入人工队列，不阻塞本批其余条目。

关键约束：修复不改变验收标准。agent 不能"绕过校验"，只能"再试一次"。

### D7 不挂载目录，遵守 ADR-0005

所有读取经 MCP，工作目录仍只挂 `work` 与 `sessions`。原因：挂载会造出与构建代并行的第二真相源（文件可能未进构建、或已过期），且绕过分类读策略；`read_document` 已经实现了代内读取与 `structured` 拒绝，直接复用即可。

## 5. 配置项

| 键 | 默认 | 范围 | 说明 |
|---|---|---|---|
| `doc_source_reference_max_docs` | 8 | 0..50 | 0 关闭引用召回 |
| `doc_source_reference_max_chars` | 6000 | 0..24000 | 注入 `references` 的总字符预算 |
| `doc_source_reference_depth` | 2 | 0..5 | 闭包跳数 |
| `doc_source_agent_wallclock_seconds` | 600 | 60..3600 | 单子步骤墙钟兜底 |
| `doc_source_agent_max_rounds` | 20 | 1..100 | 单子步骤最大轮数兜底 |

配置读取位置与 `doc_source_max_chunks` / `doc_source_max_chars` 一致（`project_context.py`）。

## 6. 变更清单

| 文件 | 改动 |
|---|---|
| `backend/src/semantica_dataagent/discovery_doc_source.py` | 引用解析入口、payload `references`、修复触发与二次校验 |
| `backend/src/semantica_dataagent/document_migration.py` | 抽出可复用的闭包函数（若现有签名与抽取链路不匹配） |
| `backend/src/semantica_dataagent/knowledge_synthesizer.py` | 系统提示词增加 `references` 使用规则 |
| `backend/src/semantica_dataagent/document_api.py` | 新增 `list_documents` 实现 |
| `backend/src/semantica_dataagent/app.py` | 注册 `list_documents` MCP 工具 |
| `backend/src/semantica_dataagent/project_context.py` | 新增 5 个配置键 |
| `backend/tests/` | 引用解析、预算截断、退化触发、修复二次校验的单测 |

## 7. 拆票

| 票 | 范围 | 依赖 | 验收 |
|---|---|---|---|
| B1 | 静态引用解析 + 闭包复用 + 锚点 section 选取 | 无 | 构造 A 引用 B 的文档，抽取 A 时 payload 的 `references` 含 B 的锚点 section |
| B2 | payload 契约 + evidence `source_doc_refs` + 提示词规则 | B1 | 提案 evidence 能追到被引用的 doc_ref；不产生新义务 |
| B3 | `list_documents` MCP 工具 | 无 | 按分类列出当前代文档；`structured` 分类返回不可见 |
| B4 | 隐式引用触发 + agent 检索子步骤 | B1,B3 | 命中暗示词且无静态引用时触发；输出只含 references；墙钟到点中断 |
| B5 | 失败修复子步骤 | B1,B4 | quote 不匹配的条目被修复后通过 `_Reconciliation`；仍失败的进 `deferred_items` |

B1/B3 可并行；B2 依赖 B1；B4 依赖 B1+B3；B5 依赖 B4。

## 8. 验收项

1. **引用召回**：`a.md` 含 `[口径](b.md)`，抽取 `a.md` 的批 payload 中 `references[0].doc_ref == document:.../b.md`，且只含锚点 section。
2. **预算**：引用 20 篇、`max_docs=8` 时只注入 8 篇，`references_truncated=true`，顺序符合引用出现顺序。
3. **去重**：同一文档被 3 个 chunk 引用，只注入一次，`section_ref` 合并。
4. **不可见**：引用指向 `structured` 分类的文档，不注入且计数为 `reference_skipped`，不报错。
5. **隐式触发**：`c.md` 含"参见销售管理办法"但无链接，触发 agent；agent 返回 `references` 后本批继续。
6. **预算关闭**：`max_docs=0` 时 payload 无 `references`，行为与现状一致。
7. **修复**：构造 quote 不在原文的提案，修复后 quote 命中；二次仍失败时该条进 `deferred_items`，同批其它条目正常落库。
8. **隔离**：全程无新增文件挂载；agent 工具调用只出现 `list_documents/search_knowledge/read_document/read_concept`。

## 9. 风险与未决

- **噪声**：引用召回可能引入与抽取目标无关的内容，导致概念漂移。缓解：只取锚点、预算上限、提示词明确"references 不是抽取对象"；上线后比对"新增概念是否引用 references"。
- **闭包爆炸**：文档间互引可能在 2 跳内拉入大量文档；靠 `max_docs` 与 `max_chars` 双闸，且按顺序截断。
- **`structured` 分类不可读**：分类一旦迁移，引用召回对它失效。这是预期行为，需在 UI/日志里说明，不能静默。
- **agent 不确定性**：隐式引用与修复由模型判断，同一批两次执行可能不同。缓解：静态优先、门槛触发、产物仍过确定性校验；若需要严格复现，可给 agent 子步骤加固定种子/温度（当前 `invoke_llm_json` 不发 temperature，属既有缺口）。
- **未决**：暗示词表的初版内容；`list_documents` 是否要返回文档摘要（当前只有 ref/path/分类）。
