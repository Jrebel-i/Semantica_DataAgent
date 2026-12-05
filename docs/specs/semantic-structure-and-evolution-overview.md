# 四 Spec 综合设计（汇总版）

三份独立设计（Claude Code 协调者、Codex gpt-6.1-sol、agy Gemini-4-Neon）对照后产出。
本文列出每个 spec 的合并方案，以及「协调者初稿遗漏、被另两方发现」的关键差异。

---

## Spec A：语义层结构化

### A1：grain 结构化

三方均认同从自由文本字符串升级为结构化对象；**Codex 给出了更精确的 grain 语义**：

```json
"grain": {
  "entity_keys": ["field:dw.orders.shop_id"],
  "time": {
    "field_ref": "field:dw.orders.paid_at",
    "unit": "day",
    "timezone": "Asia/Shanghai"
  },
  "description": "每日店铺粒度（可选，供人读）"
}
```

- `entity_keys`：结果一行的业务键集合（非主表，是聚合维度）
- `time`：时间字段 + 日历单位（day/month/year/…） + 时区（三方均认同，时区是协调者初稿遗漏）
- 空 entity_keys + null time = 全局标量，**显式声明**，不靠缺省推断
- 过渡：旧字符串 `grain` 通过 `oneOf` 兼容，映射为 `{"description": "<原文>", "legacy_unstructured": true}`

**协调者初稿遗漏**：时区字段；`entity_keys` vs 主表键的区分；全局标量的显式表示。

### A2：relationship 基数

三方一致：增加 `cardinality` 枚举（`one_to_one / many_to_one / one_to_many / many_to_many / unknown`），方向为 from→to。**全文统一使用 `unknown`，不再使用 `unspecified`。**

**执行许可规则（统一定义，A2 与 D3 共用）**：
- `cardinality=unknown`：已有历史关系仍可用于检索和问答，但**阻断自动取数**（blocking），不降为 warning。需要人工 acknowledge 或提供显式 cardinality 声明后才能进入取数流程。
- `one_to_many / many_to_many` 且主表聚合未预去重：`422 fanout_risk`（blocking）。

**agy 额外发现**（协调者初稿遗漏）：
- 增加 `cardinality_source: "declared" | "probed" | "ossie"` ——区分来源，降低置信度的基数不能直接用于自动取数
- **`fk_probing.py` 已存在**，可在探活时顺带统计去重率作为 cardinality 候选建议——协调者完全未提及此模块；`fk_probing.py` 当前探测逻辑需补充两侧有效行数和组合键计数，才能可靠推断基数方向

**Codex 额外发现**：
- 反向遍历时 cardinality 语义取反（one_to_many 反向 = many_to_one）

### A3：metric_definition 版本

**三方均认同**采用内容哈希（非自增整数）作为版本 ID，原因：Git 合并/回滚时天然幂等。

**agy 给出的格式**更清晰：`definition_version: "mv1:<sha256前12位>"`（`mv1` 是算法版本号）

哈希输入范围（三方基本一致）：`expression + dialect + filters + grain + table_refs + concept_ref`，**排除**展示性 `description` 变更。

**Codex 额外强调**：
- 区分「候选版本」vs「可执行版本」：只有人工确认 + 构建通过的才可执行
- 旧知识代清理后历史快照必须仍可查（版本绑定不可变快照，不能随代清理）

### A4：显式依赖字段（协调者初稿遗漏）

**两方均发现**协调者初稿只提 `field_refs` 数组，粒度不够。合并方案：

```json
"dependencies": {
  "table_refs": ["table:dw.orders"],
  "field_refs": {
    "expression": ["field:dw.orders.amount"],
    "filter": ["field:dw.orders.status"],
    "grain": ["field:dw.orders.paid_at"]
  },
  "relationship_refs": ["rel:dw.orders->dw.dim_shop:fk_shop"]
}
```

按角色分组（expression/filter/grain）是 **Spec B 变更影响分析的关键**——只有知道字段是哪种角色，才能判断删除它是 Tier 2（直接阻断）还是 Tier 3（语义可能漂移）。

### A5：构建管道改造（协调者初稿遗漏）

**Codex 明确指出**：当前 `STAGES` 顺序是 tables→dimensions→documents→concepts→tasks，`concept_stage` 写 `HAS_METRIC` 边时依赖端点已存在。建议：**先落端点（表/字段），再写指标依赖边**，不能乱序。

**agy 明确指出**：Neo4j 不支持嵌套 Map 属性，`grain` 对象需序列化为 `grain_json` 字符串 + 展平的关键字段（`grain_entity_table_ref`, `grain_time_unit`, `grain_is_structured`）分别存为节点属性。

### A6：Ossie 双向传输（协调者初稿遗漏）

**两方均发现**：`ossie_source.py` 通过 `SEMANTICA_VENDOR_NAME` 自定义扩展透传新字段（grain 结构化、cardinality）。协调者未提此机制，需要在 `ossie_source.py` / `ossie_export.py` 中读写 vendor extension。

---

## Spec B：变更影响引擎

### B1：Diff 边界（协调者初稿遗漏的核心问题）

**Codex 明确指出**协调者的设计有根本缺陷：

> "首次拉取只能建立基线，不能声称某列刚被删除——没有旧快照就不能检测删除。"

每个项目、拉取实例必须保存**最后一次已分析的提交**（`last_analyzed_commit`）。比较 `base_commit..head_commit` 间的规范化产物差异——协调者初稿写的是「做 diff」但没有说清楚比较什么版本。

**熔断兼容（协调者初稿遗漏）**：
- 拉取触发 `zero_tables` 或 `drop_exceeded` 熔断时，**不触发**变更影响引擎，防止接口抖动误标全库 `stale`
- 归档/删除中项目跳过

### B2：三级 Diff（三方基本一致，agy 最精细）

| 级别 | 对比单位 | 关键补充 |
|---|---|---|
| 表级 | table ref（含 catalog） | 疑似改名：同库内表消失+同批出现+Jaccard≥0.7，标候选不自动改绑 |
| 字段级 | field ref（含父表） | 区分 compatible_widening（int→bigint）vs incompatible_change（string→decimal）；疑似改名候选 |
| 任务 SQL | task ref + 实例 | 用 sqlglot 规范化 AST 比对，忽略排版；`task_formatting_only` 不触发；金额/100 属于实质变化 |

**agy 额外强调**（协调者遗漏）：sqlglot 解析超时或失败时，**降级为文本哈希变化**并记录原因，不能崩溃——呼应 LESSONS.md #113（sqlglot IndexError 曾让构建失败）。

### B3：持久化状态机（协调者初稿遗漏）

**两方均发现**协调者只提了「diff 结果落库」，没有完整状态机。合并方案：

新增两张表：
- `change_impact_runs`：唯一约束 `(project_id, instance_id, base_commit, head_commit)`，状态 `pending→diffing→analyzing→proposing→completed/failed`，幂等重试
- `entity_health_status`：`(project_id, entity_ref)` 主键，`status: active/stale/pending_analysis`，含 `severity`（breaking/semantic_drift）、`stale_reason`、`impact_run_id`、`repair_proposal_id`

**拉取提交时设置待分析屏障（时序修正）**：`pull_service._finalize_instance_pull` 成功登记拉取提交的**同一事务**中，必须将该实例所有已知依赖实体写入 `entity_health_status(status=pending_analysis)`，并在 `change_impact_runs` 中固定变更前依赖快照（`pre_change_snapshot_ref`）。在 `change_impact_run` 状态达到 `completed` 之前：
- `pending_analysis` 状态的实体按 **stale** 处理，拒绝自动取数
- 分析完成后，无问题的实体从 `pending_analysis` 恢复为 `active`，有问题的转为 `stale`

这样即使执行前复核（D3）早于分析完成，也能保守拒绝，不会因时序竞争漏放旧计划。旧依赖图快照在分析完成前不得裁剪。

**关键设计（agy）**：`entity_health_status` 作为实时权威源（SQLite），Spec D 的查询门禁直接读这里，不经过 Neo4j——因为 Neo4j 更新要等构建完成，而 stale 标记必须在构建前生效。

### B4：影响追踪图算法

**agy 给出最清晰的分层**（协调者只有方向描述）：

- 1跳直接依赖：`field_ref ← [:MAPS_TO] — Concept`；`field_ref ← [:DEPENDS_ON{role}] — MetricDef`
- 2跳间接依赖：任务SQL变化 → 产出表 → 下游指标（有界，`impact_lineage_max_depth` 默认2）
- 超过2跳：标低置信度漂移，不级联告警风暴

**协调者初稿遗漏**：`impact_lineage_max_depth` 配置；2跳的具体路径定义。

### B5：三档处置（三方一致，合并细化）

| 档位 | 触发条件 | 动作 |
|---|---|---|
| Tier 1 静默 | 新增列、注释变化、SQL纯排版、类型兼容拓宽 | 仅记录计数，零噪音 |
| Tier 2 stale | 依赖字段删除、类型不兼容变更、partition键变化（影响grain.time_field）、SQL逻辑变化命中依赖 | 写 entity_health_status(stale)，立即暂停取数，问答附警告 |
| Tier 3 LLM提案 | Tier2基础上+疑似改名/语义漂移+有替代候选 | 异步LLM，经L1+去重，走Spec C审批 |

**Codex 补充**：LLM 不参与决定停用（停用是确定性的），只生成修复提案——协调者初稿这点逻辑是对的但表述不够清晰。

### B6：stale 恢复（协调者遗漏的两条路径）

- **自动恢复**：修复提案批准+构建通过 → 自动置回 `active`；或下次拉取恢复了缺失字段且无新变化 → 自动恢复
- **管理员手动确认**：`POST /api/v1/impact/entities/{entity_ref}/acknowledge`（task_logic_changed 等语义漂移场景，业务方确认无影响）——协调者未提此接口

**多原因聚合与精确恢复（评审发现）**：同一指标可同时因多个独立原因失效（字段删除 + 另一实例任务SQL变化）。`entity_health_status` 须逐原因、按依赖版本和提交分别记录 `stale_reason` 条目（`entity_health_stale_reasons` 子表，`(entity_ref, impact_run_id, reason_type, broken_ref)`），只有所有原因都消除后才能置回 `active`。`acknowledge` 接口须限定：指定 `impact_run_id`（只确认具体那次分析的结果）+ 只允许语义漂移类型（`task_logic_changed`/`schema_drift`），不允许确认字段删除类破坏性变更；确认只解除该 `impact_run_id` 对应的原因条目，不影响其他未解除的原因。

---

## Spec C：本体层自动生效

### C1：分层路由（三方基本一致，细节有差异）

合并后的优先级路由（按序判定，高优先级优先）：

| 优先级 | 条件 | 路由 |
|---|---|---|
| 1 | L1 失败 / 重复 / 冷却 | rejected |
| 2 | 项目开关 `ontology_auto_apply_enabled=false` 或项目冻结 | manual（协调者遗漏此开关） |
| 3 | Markdown 文档 / 外键关系 / 语义层（metric_definition） | manual |
| 4 | 修改/删除任何已批准定义 | manual，红线 |
| 5 | 歧义冲突（同一词映射多个字段，呼应 LESSONS.md #165） | manual |
| 6 | 命中抑制列表（`proposal_suppression.py`，协调者遗漏） | manual 或按策略跳过 |
| 7 | 纯本体新增（新概念/无冲突同义词/无歧义映射），且未超批量配额 | auto_apply |

**协调者初稿遗漏**：
- `ontology_auto_apply_enabled` 项目级开关
- `ontology_auto_apply_batch_limit` 配额熔断（默认50条/次运行，防止脏文档灌入垃圾）
- `proposal_suppression.py` 已存在需要扩展（回滚后写抑制）
- 混合补丁拆分原则（LLM一次输出概念+指标时，必须拆分为独立提案，不能整包走最高风险）

### C2：数据模型扩展（协调者初稿遗漏的字段）

`correction_proposals` 表新增：
- `approval_tier: "auto" | "manual"`
- `auto_applied: bool`
- `approval_origin: "human" | "auto_l1"`（供C1规则4判断「是否已批准」）
- `batch_id: str | null`（冷启动批次分组）
- `reverted_at`, `revert_commit`

**agy 指出**：`approval_origin` 是关键——只有 `auto_l1` 的概念被回滚修改时走人工，不能让自动生效的覆盖随意被再次自动修改。

### C3：崩溃恢复与批次构建追溯（三方均提，协调者最简略）

**关键细节（Codex/agy）**：
- 自动生效流程必须复用 `corrections.py` 现有的 `.git/dataagent-correction-<id>.json` journal（已有崩溃恢复机制），不能另起炉灶
- 防抖合并构建：冷启动30条本体自动生效，不能触发30次构建——复用 `auto_build_debounce_seconds`（默认30秒，呼应 LESSONS.md #224 的默认值缺失问题）

**多提案→单次构建的多对一关联（评审发现）**：当前 `auto_build.py` 的防抖只延迟触发，`db.py` 中构建记录只关联单个提案 ID。30条提案共用一次构建时，这个一对一关系会丢失追溯。需要新增 `correction_batch_builds` 关联表（`batch_id, build_id, proposal_ids[]`），在批次防抖窗口关闭、实际触发构建时持久写入。Spec B 的 `change_impact_runs` 和 Spec D 的文档抽取任务都需要通过 `batch_id` 确认「覆盖该批次的构建已发布」，不能仅依赖时间先后推断。崩溃恢复重放时 `batch_id` 不变，构建幂等重试后更新关联记录而非新建。

### C4：结构化语义回滚（协调者初稿遗漏）

**agy 发现**重要场景：自动生效 commit 之后若有其他提案修改了同一 YAML 文件的相邻行，`git revert` 会产生文本冲突，导致无法回滚。

解决方案：**结构化语义回滚**——按提案写入的 `structured_patch` 覆盖键，在最新 YAML 上精确删除新增的键/同义词/映射，生成新的反向 commit。若目标键已被后续人工提案修改，返回 409 由管理员处理。

### C5：ADR（agy 建议，协调者和 Codex 均遗漏）

需**按届时可用编号**新建 ADR（`0014` 已被 `docs/adr/0014-historical-tickets-and-pure-eval-bank.md` 占用，实施前先查 `docs/adr/` 目录确定下一号），正式记录对 ADR-0013 第3条的修订范围和理由，交叉引用 0013。

---

## Spec D：执行时绑定与 MD 上传触发

### D1：MD 上传触发时机（三方存在分歧，需要决策）

- 协调者：「上传成功后异步入队」（构建同时）
- Codex：「上传完成后对 Git commit 差异异步触发，即使构建尚未发布也可读原文」（构建并行）
- **agy：「构建成功切换代后触发 Post-Build Hook」**（构建之后）

**推荐采纳 agy 方案**（Post-Build Hook）：原因是 LLM 抽取时需要检索「已发布的概念、物理表字段以及相关指标作上下文」，这些必须在构建完成后才可用；构建前触发会导致引用校验不准确，要么缺引用要么报悬空。

具体流程：`upload → Git commit → 触发增量构建（防抖）→ 构建成功 → Post-Build Hook → 入队文档抽取任务`

**可补领机制（评审发现）**：上传提交成功登记后，自动构建可能被关闭、登记失败、或首次构建为全量而非增量——任何情况下上传均应返回成功，不依赖当次构建一定触发。实现方式：上传时在 `document_extraction_jobs` 中按 `(project_id, source_commit, doc_path)` 写入 `pending` 记录；Post-Build Hook 触发时按 `build.source_commit` 匹配所有 `pending` 记录并推进；若重启或漏登记，可由管理员触发 `POST /api/v1/documents/extraction-jobs/recover` 扫描已发布代中的 `pending` 记录补领，不需重新上传文件。首次全量构建也会触发该发布代覆盖范围内所有 pending 记录。

### D2：plan_bindings 双通道（协调者初稿遗漏）

**agy/Codex 均发现**协调者只考虑了显式绑定（Agent 传 metric_refs），没考虑旧客户端/手写 SQL 的情况。

合并方案（`plan_gate.py` 新模块）：
- **显式声明**（`binding_source="explicit"`）：Agent/前端传 `metric_refs`，直接按 ref 查，每条 ref 须校验与当前 SQL、项目和已发布版本一致
- **AST 自动推断**（`binding_source="inferred"`）：未传时，用 sqlglot 提取 SQL 引用的物理表+聚合表达式，匹配当前代 MetricDefinition，自动补入 bindings，防止漏绑绕过 stale 检查

**Codex 明确**：人工手写的通用 SQL（`semantic_mode: "manual"`）不强制绑定——只有业务问数 Agent 生成的 SQL 要求绑定。

**绑定完整性与多解规则（评审发现）**：两个不同口径的指标可以引用相同物理表、相同聚合表达式，但过滤条件或粒度不同，AST 推断会得到多个候选匹配。处理规则：
- 推断结果唯一解：自动绑定，标记 `binding_source="inferred"`
- 推断结果无匹配：业务计划（`semantic_mode` 非 `manual`）返回 `422 binding_unresolved`，要求调用方提供显式 `metric_refs`；`manual` 模式跳过
- 推断结果多解：同样返回 `422 binding_ambiguous`，列出候选 ref，要求调用方澄清，不自动选择
- 显式列表只覆盖部分 SQL 引用（漏绑）：`plan_gate` 对未绑定的物理表若能找到候选指标，升级为 `binding_ambiguous` 告警

可信调用来源由服务端入口和权限确定：REST、会话 MCP、非会话 MCP 三个规划入口都需将调用来源和显式绑定信息传入同一 `plan_gate` 入口，不能绕过。

### D3：双阶段校验（协调者基本有，细节补充）

**规划阶段**（`_create_plan`）：
- 任一 binding 指向 `stale` 或 `pending_analysis` → `409 metric_stale`，含 `repair_proposal_id`
- grain.entity_keys / grain.time.field_ref（统一字段名，与 Spec A1 一致，不再使用 `grain.keys`/`grain.time_field`）须在 SQL GROUP BY / SELECT 中出现；声明粒度与实际聚合层级不符 → 警告，未达声明粒度则阻断
- `one_to_many/many_to_many` JOIN 且主表聚合未预去重 → `422 fanout_risk`（blocking）
- `cardinality=unknown` → **blocking**（与 A2 统一：阻断自动取数，需人工 acknowledge 或显式声明，不再降为 warning）

**执行前二次复核**（`_execute`，协调者初稿遗漏）：
- 规划后、用户确认执行前（最长 TTL 1800s，可配置，当前 `_execute` 允许 `planned` 或 `failed` 进入 `running`——改造后 `failed` 计划须先重新走规划阶段绑定复核，不能直接认领），指标可能变 stale 或版本漂移
- 读 `entity_health_status` 二次检查（含 `pending_analysis`，按阻断处理），不向数仓提交 SQL 直到通过
- 复核与 CAS 认领在同一事务内：`planned→running` 的条件更新须同时检查项目修订号、绑定指标的当前版本与健康状态，防止认领成功后立刻被新拉取作废的窗口

**Codex 补充的 compare-and-swap 机制**（协调者遗漏）：B 的影响屏障和 D 的执行认领共享同一个持久修订计数，用 CAS 原子认领 `planned→running`，防止并发乱序。

### D4：新模块与新表（协调者初稿较简略）

**agy 建议的新模块**（比协调者更合理）：
- `plan_gate.py`：独立放 `resolve_plan_bindings` + `evaluate_plan_gate`，不污染 `query_api.py`
- `upload_extraction.py`：MD 上传抽取的队列、Worker、崩溃恢复、`/api/v1/documents/extraction-jobs` API

**新表**（agy 最完整）：
- `query_plan_bindings`：独立关联表（非塞进 plan_data JSON），支持按 `metric_ref + version` 反查历史
- `document_extraction_jobs`：抽取任务状态机
- `document_extraction_watermarks`：已处理 `chunk_sha256` 水位（防重复）

### D5：整链路追溯（协调者基本有，agy 最系统）

**agy 提出的 `GET /api/v1/queries/{query_id}/provenance` 接口**（协调者未提此具体接口名），一次性返回完整追溯树：`query → plan_bindings → metric_version_snapshot → origin_proposal → approval → build → git_commit → md_section`。

**agy 额外发现**（协调者遗漏）：
- `skills/dataagent-retrieval` 中需补充指引，让 Agent 在 `propose_query` 时传 `metric_refs`——否则自动推断会有误差
- 文档上传 UI 需要两段式进度条（增量构建 + 智能抽取）

---

## 跨 Spec 的共同发现（三方均有，协调者未显式列出）

1. **权限守护**：所有新增 REST 路由必须同步登记 `permissions.py` + `test_permission_matrix_guard.py`——LESSONS.md 要求，协调者四份文档均未在验收条件里明确
2. **迁移单头规则**：新增迁移必须接在 `master` 当前最大号之后（LESSONS.md 迁移撞号教训），四份文档均未提及但必须执行
3. **OpenAPI/类型漂移**：新增接口后必须 `uv run python -m semantica_dataagent.openapi > web/contract/openapi.json` + `pnpm --dir web check:types`——协调者未在验收条件里列全
4. **fork 安全**：新增进程级锁（如 `entity_health_status` 写锁）必须注册 `os.register_at_fork`（code-standards.md 规则）
5. **`test_api_time.py`**：所有新增时间字段（`stale_at`, `resolved_at`, `created_at` 等）必须使用 `UtcDatetime` 并加进该测试清单

---

## 待人工决策项

1. **MD 上传触发时机**：已推荐 Post-Build Hook，确认？
2. **grain 中 `entity_keys` 允许为空列表**（全局标量）vs 要求至少有一个键？（影响 L1 校验规则）
3. **`cardinality` 是否对新建 relationship 提案强制要求**？（agy 建议强制，Codex 建议允许 unknown）
4. **`ontology_auto_apply_batch_limit` 默认值 50 是否合适**？
5. **`stale` 指标问答时是完全拒绝回答还是仅拒绝取数**？（三方给出的答案不完全一致：agy 允许检索+附警告，Codex 更保守）
