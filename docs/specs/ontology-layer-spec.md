# 本体层字段规范（Ontology Layer Spec）

- 日期：2026-12-10
- 状态：草案（待维护者审定后冻结；与语义层规范合并审定后替代原合并草案）
- 上游草案：[ontology-semantic-layer-template-spec.md](./ontology-semantic-layer-template-spec.md)，本文档由其拆分而来
- 配套文档：[semantic-layer-spec.md](./semantic-layer-spec.md)（语义层：怎么算/怎么查）
- 参考：[NVIDIA auto-ontology dal/schema.py](../../../auto-ontology/auto_ontology/dal/schema.py)（`term` 认证与生成状态、`column_attribute_review_binding` 认证快照）、[Apache Ossie core-spec ossie-schema.json](../../../ossie/core-spec/ossie-schema.json)（`AIContext`）、生产迁移库 `migration_units.observations`（ADP GMV 40 条、订单量 40 条真实语句实证）

---

## 1. 目的与定位

本体层回答一个问题：**业务世界里有什么**。它定义"概念"这一类实体的字段集合——这个业务词是什么、叫什么名字、有哪些同义说法、属于哪个领域、和别的概念是什么关系——以及每个说法从哪来、有没有经过人工认证、认过之后业务世界变了怎么发现。

本体层**不是**：计算口径手册（`SUM(channel_total_amount_cny)`、快照规则、过滤条件属于语义层，见 semantic-layer-spec.md）；也不是物理世界的清单（`SDATable`/`SDAField`/`SDAChunk` 属物理层，DTB 拉取链路不在本规范内）。一个概念可以说"ADP GMV 是已出票订单的渠道销售额"，但不能说"它等于 SUM 某字段"——后一句话归语义层的 `MetricDefinition`。

产出实体：`Concept`（Neo4j `SDAConcept`）、`ConceptRelation`（概念间关系边）、`Evidence`（Neo4j `SDAEvidence`）、`Provenance`（嵌套属性结构）。Provenance、Evidence、认证与生成状态是本体层与语义层共用的基础结构，**只在本规范定义一次**，语义层按字段名与结构逐字引用，不重复定义。

---

## 2. 设计原则

### 2.1 对齐 auto-ontology 的 Term 模型

auto-ontology 的 `term` 表是业务词汇表的事实标准：`name`、`description`、`synonyms`、`name_certified`/`description_certified`（人名/描述分开认证）、`generation_status`（`generated`/`fallback` + `generation_note`）、`source` + `(name, source)` 唯一。本规范的 `Concept` 逐项继承这些字段与语义，其中认证 flag 的存储语义（NOT NULL 默认 false——"读不到就是没认证"，避免每次读取都写 COALESCE）也一并继承。

auto-ontology 的 `column_attribute_review_binding` 是认证快照的事实标准：认证时把被认证对象指向的物理列（database/schema/table/column/data_type）以**值拷贝**落库，且刻意**不建外键**——"物理对象被删除是漂移的证据，而不是抹掉认证记录的理由"。本规范把这一机制搬到概念认证上（§3.3）。

auto-ontology 的 `column_attribute`（物理列 → Term 的具体映射）**不进本体层**：它是"概念落到哪张表哪个字段"，属于语义层 Mapping 的范畴。

### 2.2 对齐 ossie 及一处刻意偏离

ossie 的 `dataset` 是"业务实体 + 物理绑定"的混合体（`source: retail.customers` 直接写在 dataset 上），`ai_context`（`instructions`/`synonyms`/`examples`）挂在所有实体上。本规范采纳其 `ai_context` 结构（§4.3），但**把物理绑定从概念上剥离**：同一业务概念可能由多个平台承载（ADP 平台与 PK 侧 ADP 同名指标口径不同、数据源不同）——"是什么"必须先于且独立于"从哪算"。概念只保留业务身份，物理落点全部交给语义层 Mapping。这是与 ossie 的最大结构差异，也是 ADP/PK 双平台场景实证出的需求。

### 2.3 本项目特有扩展及依据

- **平台范围**（`platform_scope`）：真实文档要求"涉及 ADP 的查询必须声明 ADP 平台还是 PK 侧 ADP"，同名概念不同平台口径不同，概念必须显式携带适用平台。
- **口径边界**（`boundary_notes`）：真实文档明确"供应金额不等于 GMV，不可互换""未限定状态的渠道金额不是本指标"——概念之间的边界与概念的定义同等重要。
- **领域与分类**（`domain`/`category`）：迁移文档目录天然两级（`business-scenarios/air/adp/sales-scale/`），第一级映射 `domain`，末级映射 `category`。
- **超长 ref 防线**（≤ 256 字符）：本项目实测中超长维度值 ref 曾击穿新建索引，ref 长度必须有硬上限。
- **fallback 显式标识**：模型提取失败时的占位概念必须能被机器识别（`generation_status=fallback`），不得冒充真实语义进入问答检索主路径。

### 2.4 与语义层的分工边界

| 问题 | 本体层 | 语义层 |
|------|--------|--------|
| "ADP 销售额"指什么、还叫什么 | Concept + synonyms | — |
| 供应金额和 GMV 什么关系 | ConceptRelation | — |
| GMV 怎么算、查哪张表、必须带什么 WHERE | — | MetricDefinition + Mapping |
| GMV 支不支持按航司账号拆 | — | 维度声明（挂指标，不挂概念） |
| 这个说法谁说的、认证过没有 | Evidence + certification | 沿用同一套结构 |

---

## 3. 共用基础结构（语义层引用本章，不重复定义）

### 3.1 Provenance（属性来源溯源）

嵌在每个实体节点的 `provenance` 属性中（JSON 字符串存储），逐属性记录来源层级与证据。格式与现有 DTB 概念一致，扩展 `obligation_key` 字段。

```json
{
  "attributes": {
    "description": {
      "layer": "L1",
      "origin": "migration",
      "confidence": 0.92,
      "evidence_refs": ["evidence:9f2a1c..."],
      "obligation_key": "1a687117...",
      "verified": false
    }
  }
}
```

| 字段 | 类型 | 必填 | 说明 |
|------|------|------|------|
| `attributes.<属性名>` | object | 每个有来源声明的属性一条 | 该属性的来源档案 |
| `.layer` | enum（§6） | 是 | 来源层级：DTB 直取、DTB 推断、文档迁移、人工覆盖 |
| `.origin` | enum（§6） | 是 | 与宿主实体 `origin` 枚举一致 |
| `.confidence` | float 0.0–1.0 | 推断来源时必填；人工确认时为 null | 模型对该属性正确性的打分；null 表示人工背书，不需分数 |
| `.evidence_refs` | string[] | 是 | 支撑该属性的 `Evidence.ref` 列表，至少 1 条 |
| `.obligation_key` | string | 迁移来源时必填 | 来源 obligation 指纹，用于回溯提取任务 |
| `.verified` | boolean | 是 | 该属性是否经人工复核（与 §3.3 的实体级认证互补：这是属性级） |

约束：`evidence_refs` 指向的 Evidence 必须真实存在且 `owner_ref` 指向宿主实体；`layer=L2`（人工覆盖）时 `verified` 必须为 true。

### 3.2 Evidence（来源证据节点）

对应 Neo4j `SDAEvidence` 节点，通过 `HAS_EVIDENCE` 边挂在概念或指标上。一条证据 = 一份文档里的一句话支撑一个实体的一个属性。

| 字段名 | 类型 | 必填条件 | 对业务的一句话解释（非技术） | 技术约束 |
|--------|------|----------|------------------------------|----------|
| `ref` | string | 必填 | 这条证据在图谱里的唯一门牌号 | `evidence:<sha256>` 格式，对（owner_ref + attribute + statement）取 sha256，≤ 256 字符 |
| `owner_ref` | string | 必填 | 这句话在给谁作证 | 指向 Concept 或 MetricDefinition 的 ref；落库时转 `HAS_EVIDENCE` 边，节点属性留副本 |
| `owner_kind` | enum（§6） | 必填 | 证据挂在概念上还是指标上 | `concept` / `metric` |
| `doc_ref` | string | 必填 | 这句话出自哪份文档 | `document:<路径>` 格式，路径保留 URL 编码原样（如 `%E8%AE%A2%E5%8D%95%E9%87%8F.md`） |
| `attribute` | string | 必填 | 这句话证明的是对方的哪个说法 | 必须是 owner 实体字段表中存在的属性名（如 `description`、`synonyms`、`boundary_notes`、`expression`） |
| `statement` | string | 迁移来源时必填 | 文档原话，逐字保留 | 截取自 obligation 证据语句，≤ 500 字符；表格行原样保留管道符 |
| `obligation_key` | string | 迁移来源时必填 | 由哪个提取任务产出 | obligation 指纹 |
| `category` | string | 可选 | 文档属于哪类资料 | 如 `business-scenarios`、`metric-semantics`，取文档目录首段 |
| `doc_sha256` | string | 可选 | 证据采集时文档的版本指纹 | sha256 十六进制；文档更新后与现值不符即为 stale 判定依据 |
| `status` | enum（§6） | 必填 | 这句话现在还算数吗 | `fresh` / `stale`；由漂移检测流程维护，人工编辑实体不直接改它 |
| `generation` | string | 必填 | 属于哪一代构建 | 格式 `<project_id>_<build_id>` |

约束：同一 `(owner_ref, attribute, doc_ref, statement)` 不重复入库；`status=stale` 不删除证据（历史凭证），只标记待复核。

### 3.3 认证与漂移检测

概念的两个身份要素分别认证：**名字**（`name_certified`）和**口径描述**（`description_certified`），沿用 auto-ontology 的分离设计——名字对了不代表描述对。

存储结构（`SDAConcept` 节点的 `certification` 属性，JSON）：

```json
{
  "name_certified": true,
  "description_certified": false,
  "reviewed_at": "2026-12-08T09:30:00+08:00",
  "reviewed_by": "user_wang",
  "incompatible": false,
  "binding": [
    {
      "database_name": "doris_ai",
      "schema_name": "dm",
      "table_name": "dm_air_adp_order_item_metrics_df",
      "column_name": "channel_total_amount_cny",
      "data_type": "DECIMAL(18,2)"
    }
  ]
}
```

| 字段 | 类型 | 必填条件 | 说明 |
|------|------|----------|------|
| `name_certified` | boolean | 未认证时缺省（读作 false） | 名字经人工认证。对齐 auto-ontology `_certified` 语义：NOT NULL 默认 false，读不到即未认证 |
| `description_certified` | boolean | 同上 | 口径描述经人工认证 |
| `reviewed_at` | datetime | 任一 flag 为 true 时必填 | 最近一次人工认证时间 |
| `reviewed_by` | string | 同上 | 认证人 Better Auth user id |
| `incompatible` | boolean | 必填，默认 false | 漂移检测判定当前状态与认证时**不兼容**（非仅不一致） |
| `binding` | object[] | 认证时必填 | 认证时点的物理绑定快照，逐条值拷贝 |

**binding 值拷贝原则**（对齐 auto-ontology `column_attribute_review_binding` 的刻意设计）：binding 记录的是名称与类型的**值**，不是指向物理节点的引用（不建边、不存 id 依赖）。理由：物理表被删、列被改名、类型被改，恰恰是"认证可能失效"的证据；若用引用，物理对象一删认证记录就跟着消失，漂移反而被掩盖。binding 里的 `data_type` 是认证时点的类型值，列类型变更即为漂移信号。

**review_status（派生枚举，不由人工编辑）**：由漂移检测流程比对 certification.binding 与当前物理状态、以及证据 status 后写回节点属性（供查询过滤），也可查询时即时计算。四值判定：

| 值 | 判定条件 | 业务含义 |
|----|----------|----------|
| `untracked` | 无认证记录（两个 certified 均为 false） | 从未人工审定，生成侧产出即此状态 |
| `current` | 有认证记录，binding 与当前物理状态一致，且无 stale 证据 | 认证仍然成立 |
| `pending` | 有认证记录，但检测到漂移信号（来源文档更新且 doc_sha256 变化、证据转 stale）待复核 | 认证可能过期，提醒复核；复核后更新 binding 或转 incompatible |
| `incompatible` | 有认证记录，且物理绑定不兼容（表/列消失、列类型变更、映射指向了别处） | 认证已失效，该概念在复核前不应参与口径类问答 |

漂移检测的输入：① binding vs 当前 `MAPS_TO` 边与 `SDAField` 状态（当前物理状态由语义层承载，检测逻辑跨层读取）；② 证据 `status` 与 `doc_sha256` 比对。检测不自动改写业务字段，只更新 `review_status`/`incompatible`/证据 `status`。

### 3.4 术语生成状态（generation_status）

对齐 auto-ontology `term.generation_status`（CHECK 约束限定两值）与 `generation_note`：

| 值 | 含义 | 依据 |
|----|------|------|
| `generated` | 提取流程正常产出，内容是真实语义 | 默认值 |
| `fallback` | 模型步骤失败，由确定性占位符顶上（表名/文档标题 + 模板化描述）——**占位符不是语义，不得冒充** | auto-ontology #533：占位符"必须不能被当成一个" |

约束：`generation_status=fallback` 时 `generation_note` 必填（说明为何降级）；fallback 实体不进入问答检索主路径（检索层过滤或降权），UI 显式标识；人工补全内容并认证后转 `generated`。迁移提取失败产生的占位概念同样适用本机制。

---

## 4. Concept（业务概念）字段规范

业务概念是本体层的顶层组织单元，对应"这是什么"的问题。

### 4.1 必填字段

| 字段名 | 类型 | 必填条件 | 对业务的一句话解释（非技术） | 技术约束 |
|--------|------|----------|------------------------------|----------|
| `ref` | string | 必填 | 这个业务词在图谱里的唯一门牌号 | `concept:<source_key>__<name>` 格式，全局唯一，≤ 256 字符 |
| `name` | string | 必填 | 机器读的规范名，全库唯一写法 | 蛇形命名（英文或拼音），≤ 64 字符；`(name, source)` 唯一（对齐 auto-ontology `uq_term_name_source`） |
| `display_name` | string | `origin=migration`/`manual`/`override` 时必填；`origin=dtb` 时可选 | 界面上给人看的名字 | ≤ 128 字符，中文；`origin=dtb` 允许为空（存量 DTB 概念以 `name` 代替展示） |
| `description` | string | 必填（fallback 时可为模板占位描述） | 这个业务词到底是什么、按什么边界理解 | ≥ 20 字符；描述"是什么"，禁止写成"这个字段表示…"（字段解释归物理层） |
| `origin` | enum（§6） | 必填 | 这个概念是哪条路进来的 | 见 §6，四值 |
| `generation` | string | 必填 | 属于哪一代构建 | 格式 `<project_id>_<build_id>` |
| `generation_status` | enum（§6） | 必填 | 这条内容是模型真提取的，还是占位顶包的 | 默认 `generated`；`fallback` 时 `generation_note` 必填（§3.4） |

### 4.2 可选但推荐字段

| 字段名 | 类型 | 必填条件 | 对业务的一句话解释（非技术） | 技术约束 |
|--------|------|----------|------------------------------|----------|
| `synonyms` | string[] | 文档给出别名时必填，否则可选 | 业务上还管它叫什么，用户换种问法也能认出 | 元素 ≤ 64 字符；如 `["ADP GMV", "ADP 销售额", "ADP 正向销售额"]`；不与 `name`/`display_name` 重复 |
| `domain` | string | 迁移来源推荐填写 | 属于哪条业务线 | 如 `air`、`hotel`；取文档目录第一级 |
| `category` | string | 迁移来源推荐填写 | 业务线里的哪个分析主题 | 如 `sales_scale`、`profitability`、`order_analysis`；取文档目录末级 |
| `platform_scope` | string[] | 平台限定概念必填 | 这个说法只在哪些平台口径下成立 | 如 `["ADP"]`；空数组 = 通用（无平台限定）；取值注册表管理（`ADP`/`PK`/…） |
| `boundary_notes` | string[] | 有明确边界声明时必填 | 它和别的说法的分界线，防止混用 | 每条一句话，如 `["供应金额不等于 GMV，不可互换"]`；描述概念间边界，查询级红线归语义层 |
| `ai_context` | object（§4.3） | 可选 | 给问答助手的额外使用提示 | 见 §4.3，ossie 对齐结构 |
| `certification` | object（§3.3） | 人工认证时必填 | 认证档案：谁认的、认的时候物理长什么样 | 结构与漂移判定见 §3.3 |
| `provenance` | object（§3.1） | 有来源声明时必填 | 每个属性分别从哪来、有没有证据 | 见 §3.1 |

与上游草案的差异：草案的 `verified_by_human`（单布尔）删除，由 `certification.name_certified`/`description_certified` 承载——名字与口径描述的认证是两件事，一个布尔表达不了。

维度能力（`supported_dimensions`/`unsupported_dimensions`）挂在语义层 `MetricDefinition`，不在 `Concept` 上；两规范出现字段归属冲突时以 semantic-layer-spec §5 为准，本体层模板不声明维度字段。

### 4.3 ai_context 结构（对齐 ossie AIContext）

```json
{
  "instructions": "问题出现「ADP 销售额」且未指定 PK 侧时默认使用本概念；出现「按航司账号看销售额」时不得使用本概念。",
  "examples": ["上月 ADP 各渠道 GMV 分布", "ADP 本周销售趋势"]
}
```

| 字段 | 类型 | 必填条件 | 说明 |
|------|------|----------|------|
| `instructions` | string | 可选 | 何时用、何时不用的一段话 |
| `examples` | string[] | 可选 | 典型问法样例，每条一句话 |

ossie 的 `synonyms` 键不采纳进 ai_context——同义词在本规范是一等字段（`synonyms`），不放在提示结构里重复。整体也接受纯字符串形态（等价于只有 `instructions`）。

---

## 5. ConceptRelation（概念关系）字段规范

概念之间的关系是独立实体（对应 Neo4j 概念间关系边），而不是草案中 Concept 上的两个引用字段——关系本身需要来源、理由与证据，"ADR 记在边上而不是节点上"。

三种关系：**is-a**（层级：ADP GMV 是销售额的平台特化）、**relates-to**（关联：GMV 与供应金额同表不同字段）、**mutually-exclusive**（互斥：ADP 平台与 PK 侧 ADP 的同名指标必须二选一）。

### 5.1 字段表

| 字段名 | 类型 | 必填条件 | 对业务的一句话解释（非技术） | 技术约束 |
|--------|------|----------|------------------------------|----------|
| `from_ref` / `to_ref` | string | 必填 | 谁和谁有关系 | 两端必须是已存在的 `SDAConcept.ref`；落库为关系边端点 |
| `relation_type` | enum（§6） | 必填 | 是层级、关联还是互斥 | 三值见 §6；边类型即关系（Neo4j 用 ISA / RELATES_TO / MUTUALLY_EXCLUSIVE 三种边类型，本字段作模板层规范值） |
| `generation` | string | 必填 | 属于哪一代构建 | `<project_id>_<build_id>` |
| `origin` | enum（§6） | 必填 | 这条关系怎么来的 | 与 Concept.origin 同枚举 |
| `method` | enum（§6） | 推断关系时必填 | 是文档明说的，还是模型看出来的 | `declared` / `llm_inferred` / `manual` |
| `rationale` | string | `method=llm_inferred` 或互斥关系时必填 | 凭什么说它们有这个关系 | 一句话；互斥关系必填（互斥是强声明，无理由的互斥不成立） |
| `confidence` | float 0.0–1.0 | 推断关系时必填；人工确认时 null | 模型对这条关系的把握 | null = 人工背书 |
| `evidence_refs` | string[] | `method=declared` 时必填 | 文档原话在哪 | 指向 Evidence（`owner_kind=concept`） |

### 5.2 图结构约束

- **is-a 构成 DAG**：不得成环；校验在写入时执行（Neo4j 侧用方向一致的出边表达）。
- **mutually-exclusive 对称**：存储为单条有向边，读取时按双向解释；禁止同一对概念双向重复写边。
- **矛盾校验**：`A is-a B` 与 `A mutually-exclusive B` 不得共存；同一对概念的同型关系只允许一条（重复提交按更新处理并留审计）。
- 关系不携带认证 flag——关系的可信度由 `method`/`confidence`/`evidence_refs` 表达；人工确认一条关系 = `method=manual` 或 `confidence=null`。

---

## 6. 枚举值定义（速查表）

| 枚举 | 值 | 含义 |
|------|----|------|
| `origin` | `dtb` | 来自 DTB ossie YAML（知识构建管道） |
| | `migration` | 来自业务文档迁移（文档 → LLM → obligation → 本规范） |
| | `manual` | 人工直接创建 |
| | `override` | 对 dtb/migration 概念的人工覆盖层 |
| `layer`（Provenance/映射） | `L0a` | DTB ossie 直接映射，无推断 |
| | `L0b` | 基于 DTB 数据推断 |
| | `L1` | 来自业务文档迁移（主场景） |
| | `L2` | 人工覆盖层（优先级最高） |
| `generation_status` | `generated` | 正常生成，内容是真实语义 |
| | `fallback` | 占位符顶包，`generation_note` 必填，不入检索主路径 |
| `relation_type` | `is-a` | 层级关系，构成 DAG |
| | `relates-to` | 松散关联，读取时双向 |
| | `mutually-exclusive` | 互斥，`rationale` 必填 |
| `relation method` | `declared` | 文档明文声明 |
| | `llm_inferred` | 模型推断，需 `confidence` + `rationale` |
| | `manual` | 人工创建 |
| `review_status` | `untracked` | 无认证记录 |
| | `current` | 认证成立，绑定与证据无漂移 |
| | `pending` | 检测到漂移信号，待人工复核 |
| | `incompatible` | 物理绑定已不兼容，复核前不参与口径类问答 |
| `evidence status` | `fresh` | 当前有效 |
| | `stale` | 来源文档已更新（doc_sha256 不符），待复核 |
| `owner_kind` | `concept` / `metric` | 证据挂在概念或指标上（metric 于语义层定义） |

---

## 7. 与 Neo4j 节点/边的对应

| 模板实体/字段 | Neo4j 位置 | 说明 |
|---------------|-----------|------|
| `Concept` | `SDAConcept` 节点 | 全部标量字段为节点属性 |
| `synonyms`/`platform_scope`/`boundary_notes` | `SDAConcept` 节点属性（字符串数组） | Neo4j 原生支持 list 属性 |
| `certification`/`provenance`/`ai_context` | `SDAConcept` 节点属性（JSON 字符串） | 嵌套结构整体序列化；读取侧解析 |
| `ConceptRelation` | `ISA` / `RELATES_TO` / `MUTUALLY_EXCLUSIVE` 边 | 关系属性：`generation`、`origin`、`method`、`confidence`、`rationale`、`evidence_refs` |
| `Evidence` | `SDAEvidence` 节点 | `owner_ref` 落库转 `HAS_EVIDENCE` 边（边属性 `attribute`），节点属性保留 `owner_ref`/`owner_kind` 副本供低成本读取 |
| `owner_ref`（Evidence） | `HAS_EVIDENCE` 边 | 主从规则：**引用关系以边为准，节点属性为冗余副本**；副本与边不一致时以边为准 |
| Concept → 物理落点 | `MAPS_TO` 边 | 边规范见 semantic-layer-spec.md §8；本体层不定义其属性 |

派生字段 `review_status` 写回 `SDAConcept` 节点属性（漂移检测流程维护）。查询侧建议索引：`(generation, origin)` 组合、`ref` 唯一约束——本项目实测中缺组合索引曾导致 `(generation, …)` MATCH 全表扫描（25 分钟 → 3.5 分钟）。

---

## 8. 完整 JSON 示例（ADP GMV，基于生产迁移库真实 observations）

```json
{
  "concept": {
    "ref": "concept:business_scenarios__adp_gmv",
    "name": "adp_gmv",
    "display_name": "ADP GMV",
    "description": "ADP 平台正向销售额，即已出票订单的渠道金额之和，按订单完成时间统计。仅当问题明确为 ADP 平台时，「销售额」才默认使用本指标；PK 侧 ADP 使用 PK 指标及 ADP 分类筛选。",
    "origin": "migration",
    "generation": "proj1_build7",
    "generation_status": "generated",
    "synonyms": ["ADP GMV", "ADP 销售额", "ADP 正向销售额"],
    "domain": "air",
    "category": "sales_scale",
    "platform_scope": ["ADP"],
    "boundary_notes": [
      "供应金额不等于 GMV，不可互换",
      "ADP 机票与辅营在同一单上，整单金额统计不按产品重复计算",
      "未限定状态的渠道金额不是本指标"
    ],
    "ai_context": {
      "instructions": "问题出现「ADP 销售额」且未指定 PK 侧时默认使用本概念；出现「按航司账号看销售额」时不得使用本概念，该维度不受支持。",
      "examples": ["上月 ADP 各渠道 GMV 分布", "ADP 本周销售趋势"]
    },
    "certification": {
      "name_certified": true,
      "description_certified": false,
      "reviewed_at": "2026-12-08T09:30:00+08:00",
      "reviewed_by": "user_wang",
      "incompatible": false,
      "binding": [
        {
          "database_name": "doris_ai",
          "schema_name": "dm",
          "table_name": "dm_air_adp_order_item_metrics_df",
          "column_name": "channel_total_amount_cny",
          "data_type": "DECIMAL(18,2)"
        }
      ]
    },
    "review_status": "current",
    "provenance": {
      "attributes": {
        "description": {
          "layer": "L1",
          "origin": "migration",
          "confidence": 0.92,
          "evidence_refs": ["evidence:9f2a1c04"],
          "obligation_key": "1a687117",
          "verified": false
        },
        "synonyms": {
          "layer": "L1",
          "origin": "migration",
          "confidence": 0.97,
          "evidence_refs": ["evidence:5b3e77a2"],
          "obligation_key": "1a687118",
          "verified": false
        }
      }
    }
  },
  "relations": [
    {
      "from_ref": "concept:business_scenarios__adp_gmv",
      "to_ref": "concept:business_scenarios__adp_supply_amount",
      "relation_type": "relates-to",
      "generation": "proj1_build7",
      "origin": "migration",
      "method": "declared",
      "rationale": "同表不同金额字段，文档明确「供应金额不等于 GMV，不可互换」",
      "confidence": null,
      "evidence_refs": ["evidence:9f2a1c04"]
    },
    {
      "from_ref": "concept:business_scenarios__adp_gmv",
      "to_ref": "concept:business_scenarios__pk_adp_sales",
      "relation_type": "mutually-exclusive",
      "generation": "proj1_build7",
      "origin": "migration",
      "method": "declared",
      "rationale": "「只说 ADP 销售额不能直接确定数据源」，ADP 平台与 PK 侧 ADP 口径不同，必须先声明范围二选一",
      "confidence": null,
      "evidence_refs": ["evidence:1c8d90ee"]
    }
  ],
  "evidence": [
    {
      "ref": "evidence:9f2a1c04",
      "owner_ref": "concept:business_scenarios__adp_gmv",
      "owner_kind": "concept",
      "doc_ref": "document:business-scenarios/air/adp/sales-scale/adp_gmv.md",
      "attribute": "description",
      "statement": "ADP 平台正向销售额是已出票订单的渠道金额，按完成时间统计。只有明确为 ADP 平台时，「销售额」才默认使用本指标；PK 侧 ADP 使用 PK 指标及 ADP 分类筛选。",
      "obligation_key": "1a687117",
      "category": "business-scenarios",
      "doc_sha256": "e3b0c44298fc1c14",
      "status": "fresh",
      "generation": "proj1_build7"
    }
  ]
}
```

fallback 概念示例（片段）：

```json
{
  "ref": "concept:business_scenarios__baggage_sales",
  "name": "baggage_sales",
  "display_name": "行李销售额",
  "description": "（占位）行李产品销售额，口径待补充。",
  "origin": "migration",
  "generation": "proj1_build7",
  "generation_status": "fallback",
  "generation_note": "文档仅声明「需产品金额拆解口径，不使用整单金额代替」，无可用字段与公式，模型提取降级为占位"
}
```

---

## 9. 版本化规则

### 9.1 模板存储

模板存储于 `project_settings`，key = `ontology_template`（语义层模板独立存 `semantic_template`，见语义层文档 §13）。模板文档自身由 `schemas/v2/ontology_template.schema.json` 校验，默认种子见 `schemas/v2/ontology_template.default.json`。value 结构：

```json
{
  "template_version": 1,
  "activated_at": "2026-12-11T00:00:00Z",
  "activated_by": "user_id",
  "fields": [
    {
      "path": "concept.ref",
      "type": "string",
      "since_version": 1,
      "required_since": 1,
      "status": "active",
      "description": "概念唯一门牌号"
    }
  ]
}
```

`template_version` 是项目内单调递增整数，从 1 起；`required_since=null` 表示可选，整数表示从该版本起必填；`status=deprecated` 的字段不再要求必填但保留识别。历史版本写入 `project_audit`（`action = 'ontology_template_update'`），只读不删。

### 9.2 变更与激活

- 变更产生新版本号，激活后仅对新构建生效，存量节点不回填。
- UI 可编辑项沿草案规则并加严：字段必填开关**只能加严不能放松**（不得把必填改为可选）；`boundary_notes`/`ai_context` 的全局默认模板、`relation_type`/`origin` 枚举扩展可自服务调整；放松类变更需维护者审批。
- 拆分迁移：语义层模板通过 `references.shared_structures_version` 声明依据的本体层模板版本（Provenance/Evidence/认证结构变更时两份模板同步升版），版本检查器拒绝引用不存在版本的语义层模板。

### 9.3 生成侧校验流程

```
obligation → LLM 结构化提取 → 按当前激活 ontology_template 校验字段完整性
  ├── 通过 → 写入 Neo4j（SDAConcept / ConceptRelation 边 / SDAEvidence）
  └── 失败 → migration_obligations.status = 'validation_failed'
              缺失字段清单写入 obligation 的 validation_errors
```

模型提取整体失败时产出 `generation_status=fallback` 的占位概念（而非拒绝入库），保证构建计数守恒，同时不冒充语义（§3.4）。

### 9.4 存量对齐

现有 DTB 来源 `SDAConcept`（约 3,698 个，`origin=dtb`）已满足 §4.1 必填字段，缺：`display_name`（现以 `name` 代替展示）、`boundary_notes`、`platform_scope`、`certification`（无认证记录，`review_status=untracked`）。不回填；两类概念以 `origin` 区分，UI 按 `origin` 过滤展示，认证入口对存量概念同样开放。
