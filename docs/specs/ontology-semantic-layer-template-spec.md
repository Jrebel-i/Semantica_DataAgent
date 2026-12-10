# 本体/语义层生成模板规范

- 日期：2026-12-10
- 状态：草案（待维护者审定后冻结）
- 参考：[Apache Ossie core-spec](../../../ossie/core-spec/ossie-schema.json)、[NVIDIA auto-ontology dal/schema.py](../../../auto-ontology/auto_ontology/dal/schema.py)、生产业务文档 `business-scenarios/air/adp/`

---

## 0. 目的与范围

本规范定义「从业务文档/DTB 数据生成本体/语义层实体」时，每类实体必须携带的字段集合，以及字段的类型约束、枚举值和校验规则。

模板版本化存储在 `project_settings`（key `ontology_template`），UI 可编辑；每次变更记录版本号和变更原因，历史版本只读不删。生成侧在写入 Neo4j 前先读取当前激活版本的模板做字段校验，不符合的批次拒绝入库，记录到 `migration_obligations.status = 'validation_failed'`。

**覆盖范围**：
1. `Concept`（业务概念节点，对应 Neo4j `SDAConcept`）
2. `MetricDefinition`（指标定义节点，对应 Neo4j `SDAMetricDefinition`）
3. `Mapping`（概念 → 物理表/字段的映射，对应 Neo4j `MAPS_TO` 边属性）
4. `Evidence`（来源证据节点，对应 Neo4j `SDAEvidence`）

**不覆盖**：物理层（`SDATable`/`SDAField`/`SDAChunk`）、DTB 拉取链路、迁移任务管理。

---

## 1. 设计原则

### 1.1 对齐 ossie 语义模型

ossie 把语义层拆成 `dataset`（物理绑定）+ `fields`（维度）+ `metrics`（度量）+ `relationships`（关联）+ `ai_context`（AI 工具上下文）。我们的 `Concept` 对应 ossie 的 `dataset + ai_context`，`MetricDefinition` 对应 ossie 的 `metric`，`Mapping` 对应 ossie 的 `relationship`。

### 1.2 对齐 auto-ontology Term/SqlAttribute 模型

auto-ontology 的核心是：
- `Term`（含 `synonyms`、`name_certified`/`description_certified`、`generation_status`）
- `ColumnAttribute`（物理列 → Term 的具体映射，含 `source_column`、`datatype`、`certified`、`review_status`）
- `SqlAttribute`（可复用 SQL 表达式，`expression`、`source` 枚举、`certified`）

我们在 `Concept` 上引入 `synonyms`、`certified`、`generation_status` 三个字段，在 `MetricDefinition` 上引入 `expression`（SQL）和 `source` 枚举，整体结构保持一致。

### 1.3 来自真实业务文档的特有需求

分析 40 × 3 = 120 条真实语句后，发现 auto-ontology 和 ossie 都没有的业务特有字段：
- **负能力声明**（`unsupported_dimensions`）：GMV 明确不支持 `airline_account`，这是高价值的"禁止项"，能阻止 LLM 乱拼 SQL。
- **口径边界**（`boundary_notes`）：供应金额 ≠ GMV，各指标状态条件独立，不互相继承。
- **平台范围**（`platform_scope`）：ADP 和 PK 的同名指标定义不同，需要显式标注适用平台。
- **时间语义**（`time_semantics`）：默认业务时间列、快照规则（禁止跨快照累计）是查询正确性的红线。
- **SQL 规范表达式**（`canonical_sql`）：指标有官方 SQL 写法，包括等价写法说明。

---

## 2. `Concept`（业务概念）字段规范

业务概念是语义层的顶层组织单元，对应"这是什么"的问题。

### 2.1 必填字段

| 字段名 | 类型 | 约束 | 说明 |
|--------|------|------|------|
| `ref` | string | `concept:` 前缀，全局唯一 | Neo4j 节点唯一标识，格式 `concept:<source_key>__<name>` |
| `name` | string | 非空，≤ 64 字符 | 机器可读标识符（蛇形命名，英文或拼音） |
| `display_name` | string | 非空，≤ 128 字符；`origin=dtb` 时允许为空 | 中文显示名称，UI 展示用；迁移来源（`origin=migration`）必填，DTB 来源可为空 |
| `description` | string | 非空，≥ 20 字符 | 业务口径描述，说明这个概念**是什么**、**如何计量**（不是"这个字段表示…"） |
| `origin` | enum | 见 §2.3 | 概念来源标识 |
| `generation` | string | 格式 `<project_id>_<build_id>` | 所属构建代 |

### 2.2 可选但推荐字段

| 字段名 | 类型 | 说明 |
|--------|------|------|
| `synonyms` | string[] | 同义词/别名列表，如 `["ADP GMV", "ADP 销售额", "ADP 正向销售额"]` |
| `platform_scope` | string[] | 适用平台范围，如 `["ADP"]`；`[]`（空数组）= 通用（无平台限定） |
| `category` | string | 一级业务分类，如 `sales_scale`、`profitability`、`order_analysis` |
| `parent_concept_ref` | string | 父概念 ref（用于层次关系，如 `GMV` 是 `sales_scale` 的子概念） |
| `related_concept_refs` | string[] | 相关概念 ref 列表（非层次，松散关联） |
| `unsupported_dimensions` | UnsupportedDimension[] | 显式不支持的维度声明（见 §2.4） |
| `boundary_notes` | string[] | 口径边界说明，每条一句话，如 `["供应金额不等于 GMV，不可互换"]` |
| `ai_context` | string | 给 AI 工具的额外提示，说明何时/何时不应使用此概念 |
| `verified_by_human` | boolean | 是否经过人工审定（默认 false） |
| `generation_status` | enum | `generated`（模型正常生成）/ `fallback`（占位符）；默认 `generated` |
| `provenance` | Provenance | 每个属性的来源层级与证据（见 §6） |

### 2.3 `origin` 枚举

| 值 | 含义 |
|----|------|
| `dtb` | 来自 DTB ossie YAML（知识构建管道） |
| `migration` | 来自业务文档迁移（文档 → LLM → obligation → 本规范） |
| `manual` | 人工直接创建 |
| `override` | 对 DTB/migration 概念的人工覆盖层 |

### 2.4 `UnsupportedDimension` 结构

```json
{
  "dimension_field": "airline_account",
  "reason": "GMV 按渠道金额统计，不按航司账号归属，增加分组或关联供应明细不能解决",
  "source_obligation_key": "1a687117..."
}
```

| 字段 | 必填 | 说明 |
|------|------|------|
| `dimension_field` | 是 | 物理字段名或语义维度名 |
| `reason` | 是 | 一句话说明为何不支持 |
| `source_obligation_key` | 否 | 来源 obligation 指纹（可溯源） |

---

## 3. `MetricDefinition`（指标定义）字段规范

指标定义是概念的"如何计算"部分，对应 ossie 的 `metric` + auto-ontology 的 `SqlAttribute`。

### 3.1 必填字段

| 字段名 | 类型 | 约束 | 说明 |
|--------|------|------|------|
| `ref` | string | `metric:` 前缀，全局唯一 | 格式 `metric:<concept_ref_suffix>__<variant>` |
| `concept_ref` | string | 必须指向已存在的 `SDAConcept.ref` | 所属概念 |
| `name` | string | 非空，≤ 64 字符 | 指标机器可读名，如 `adp_gmv_cny` |
| `display_name` | string | 非空 | 中文显示名，如「ADP GMV（CNY）」 |
| `aggregation` | enum | 见 §3.3 | 聚合方式 |
| `source_tables` | SourceTable[] | ≥ 1 条 | 物理数据表绑定（见 §3.4） |

### 3.2 可选但推荐字段

| 字段名 | 类型 | 说明 |
|--------|------|------|
| `description` | string | 补充说明（与 Concept.description 不重复，聚焦计算细节） |
| `expression` | string | 聚合 SQL 表达式，如 `SUM(channel_total_amount_cny)` |
| `canonical_sql` | CanonicalSQL | 规范完整 SQL（见 §3.5） |
| `filter_conditions` | FilterCondition[] | 必须携带的过滤条件（见 §3.6） |
| `time_semantics` | TimeSemantics | 时间语义规则（见 §3.7） |
| `result_alias` | string | 查询结果别名，如 `adp_gmv_cny`（声明它**不是**源表字段） |
| `currency` | string | 币种，如 `CNY`；无货币含义则省略 |
| `unit` | string | 单位，如 `单`（订单量）、`元` |
| `supported_dimensions` | string[] | 明确支持的维度字段名列表 |
| `source` | enum | `manual` / `migration` / `dtb` / `inferred`；来源类型 |
| `certified` | boolean | 是否经过人工认证（默认 false） |
| `generation_status` | enum | 同 Concept |
| `provenance` | Provenance | 属性来源（见 §6） |

### 3.3 `aggregation` 枚举

`sum` / `count` / `count_distinct` / `avg` / `min` / `max` / `ratio` / `custom`

`custom` 时 `expression` 字段必填。

### 3.4 `SourceTable` 结构

```json
{
  "table_ref": "dm.dm_air_adp_order_item_metrics_df",
  "key_field": "item_num",
  "qualifier": "item_status_name = 'issued'",
  "note": "主数据表，仅使用 doris_ai 的 Doris 实例"
}
```

| 字段 | 必填 | 说明 |
|------|------|------|
| `table_ref` | 是 | `schema.table` 格式的物理表路径 |
| `key_field` | 否 | 去重/主键字段，如 `item_num` |
| `qualifier` | 否 | 资格条件（SQL WHERE 片段），如 `item_status_name = 'issued'` |
| `note` | 否 | 补充说明（如快照规则、实例要求） |

### 3.5 `CanonicalSQL` 结构

```json
{
  "expression": "COUNT(DISTINCT CASE WHEN item_status_name = 'issued' THEN item_num END)",
  "equivalent_forms": [
    "先筛选 item_status_name = 'issued' 再 COUNT(DISTINCT item_num)"
  ],
  "dialect": "doris"
}
```

| 字段 | 必填 | 说明 |
|------|------|------|
| `expression` | 是 | 规范 SQL 表达式 |
| `equivalent_forms` | 否 | 等价写法描述（自然语言） |
| `dialect` | 否 | 方言标识，默认 `ansi` |

### 3.6 `FilterCondition` 结构

```json
{
  "field": "item_status_name",
  "operator": "eq",
  "value": "issued",
  "is_mandatory": true,
  "note": "不能假设金额字段已筛选状态，必须在查询中携带"
}
```

| 字段 | 必填 | 说明 |
|------|------|------|
| `field` | 是 | 过滤字段名 |
| `operator` | 是 | `eq` / `neq` / `in` / `not_in` / `gte` / `lte` / `between` / `custom` |
| `value` | 否 | 单值，`in`/`not_in` 时用 `values[]` |
| `values` | 否 | 多值列表 |
| `is_mandatory` | 是 | true = 生成 SQL 时必须携带，不可省略 |
| `note` | 否 | 说明此条件的业务含义 |

### 3.7 `TimeSemantics` 结构

```json
{
  "default_time_column": "finished_time",
  "time_grain": ["day", "week", "month"],
  "snapshot_rule": "latest_full_snapshot",
  "snapshot_column": "day_num",
  "cross_snapshot_prohibited": true,
  "note": "day_num 不是业务日期，禁止跨快照累计"
}
```

| 字段 | 必填 | 说明 |
|------|------|------|
| `default_time_column` | 是 | 默认业务时间列 |
| `time_grain` | 否 | 支持的时间粒度列表 |
| `snapshot_rule` | 否 | `latest_full_snapshot` / `incremental` / `custom` |
| `snapshot_column` | 否 | 快照分区列名 |
| `cross_snapshot_prohibited` | 否 | 是否禁止跨快照累计（默认 true） |
| `note` | 否 | 补充说明 |

---

## 4. `Mapping`（概念-物理映射）边属性规范

对应 Neo4j 的 `MAPS_TO` 边，连接 `SDAConcept` 或 `SDAMetricDefinition` 到 `SDATable`/`SDAField`。

### 4.1 `MAPS_TO` 边属性

| 字段名 | 类型 | 必填 | 说明 |
|--------|------|------|------|
| `generation` | string | 是 | 所属构建代 |
| `origin` | enum | 是 | 同 Concept.origin |
| `confidence` | float | 否 | 映射置信度 0.0–1.0（null = 人工确认，不需分数） |
| `method` | enum | 否 | `declared` / `llm_inferred` / `value_confirmed` / `manual` |
| `certified` | boolean | 否 | 人工认证（默认 false） |
| `layer` | enum | 否 | `L0a`（DTB 直接来源）/ `L0b`（推断）/ `L1`（迁移来源）/ `L2`（人工覆盖） |
| `source_obligation_key` | string | 否 | 来源 obligation 指纹（迁移来源时填） |

---

## 5. `Evidence`（来源证据）节点规范

对应 Neo4j `SDAEvidence` 节点，通过 `HAS_EVIDENCE` 挂在概念/指标节点上。

### 5.1 字段规范

| 字段名 | 类型 | 必填 | 说明 |
|--------|------|------|------|
| `ref` | string | 是 | `evidence:<sha256>` |
| `owner_ref` | string | 是 | 所属概念/指标的 ref |
| `owner_kind` | enum | 是 | `concept` / `metric` |
| `doc_ref` | string | 是 | 来源文档 ref（`document:...` 格式） |
| `attribute` | string | 是 | 证据所支持的属性名，如 `description`、`expression`、`filter_conditions` |
| `statement` | string | 否 | 原文语句（来自 obligation，迁移来源时填） |
| `obligation_key` | string | 否 | 来源 obligation 指纹 |
| `category` | string | 否 | 文档分类，如 `business-scenarios`、`metric-semantics` |
| `status` | enum | 是 | `fresh`（当前有效）/ `stale`（文档已更新，待复核） |
| `generation` | string | 是 | 所属构建代 |

---

## 6. `Provenance`（属性来源溯源）结构

嵌套在 Concept/MetricDefinition 节点的 `provenance` 属性中，格式与现有 DTB 概念一致（扩展 `obligation_key` 字段）。

```json
{
  "attributes": {
    "description": {
      "layer": "L1",
      "origin": "migration",
      "confidence": 0.92,
      "evidence_refs": ["evidence:abc123..."],
      "obligation_key": "1a687117...",
      "verified": false
    },
    "expression": {
      "layer": "L1",
      "origin": "migration",
      "confidence": 0.88,
      "evidence_refs": ["evidence:def456..."],
      "verified": false
    }
  }
}
```

### 6.1 `layer` 枚举（来源层级）

| 值 | 含义 |
|----|------|
| `L0a` | DTB ossie 直接映射，无推断 |
| `L0b` | 基于 DTB 数据推断 |
| `L1` | 来自业务文档迁移（本规范的主场景） |
| `L2` | 人工覆盖层（优先级最高） |

---

## 7. 模板版本化与 UI 编辑规则

### 7.1 存储

模板以 JSON Schema 格式存储在 `project_settings` 表，key = `ontology_template`，value 结构：

```json
{
  "version": "1.0.0",
  "activated_at": "2026-12-10T00:00:00Z",
  "activated_by": "user_id",
  "schema": { ... }
}
```

历史版本存入 `project_audit` 表，`action = 'ontology_template_update'`。

### 7.2 UI 可编辑的内容

下列字段允许通过 UI 调整（变更后新版本号自动递增，激活后对新构建生效）：

- 各字段的「是否必填」开关（不能把原本必填字段设为可选，只能加严不能放松）
- `unsupported_dimensions`、`boundary_notes`、`ai_context` 的全局默认值模板
- `aggregation`、`layer` 的枚举扩展
- `canonical_sql.dialect` 的支持列表

### 7.3 生成侧校验流程

```
obligation → LLM 结构化提取 → 按当前激活模板校验字段完整性
  ├── 通过 → 写入 Neo4j（SDAConcept/SDAMetricDefinition）
  └── 失败 → migration_obligations.status = 'validation_failed'
              记录缺失字段列表到 obligation 的 `validation_errors` 列（待补充）
```

---

## 8. 典型完整示例（来自真实文档 `adp_gmv.md`）

```json
{
  "concept": {
    "ref": "concept:business_scenarios__adp_gmv",
    "name": "adp_gmv",
    "display_name": "ADP GMV",
    "description": "ADP 平台正向销售额，即已出票订单的渠道金额之和，按完成时间统计。只有明确为 ADP 平台时，"销售额"才默认使用本指标；PK 侧 ADP 使用 PK 指标及 ADP 分类筛选。",
    "origin": "migration",
    "synonyms": ["ADP GMV", "ADP 销售额", "ADP 正向销售额"],
    "platform_scope": ["ADP"],
    "category": "sales_scale",
    "unsupported_dimensions": [
      {
        "dimension_field": "airline_account",
        "reason": "GMV 按已出票整单渠道金额统计，不支持按航司账号归属、筛选或拆分，增加分组或关联供应明细不能解决"
      }
    ],
    "boundary_notes": [
      "供应金额（airline_total_amount_cny）不等于 GMV，不可互换",
      "ADP 机票与辅营在同一单上，整单金额统计不按产品重复计算"
    ],
    "verified_by_human": false,
    "generation_status": "generated"
  },
  "metrics": [
    {
      "ref": "metric:business_scenarios__adp_gmv__default",
      "concept_ref": "concept:business_scenarios__adp_gmv",
      "name": "adp_gmv_cny",
      "display_name": "ADP GMV（CNY）",
      "aggregation": "sum",
      "source_tables": [
        {
          "table_ref": "dm.dm_air_adp_order_item_metrics_df",
          "key_field": "item_num",
          "qualifier": "item_status_name = 'issued'",
          "note": "仅使用 doris_ai 的 Doris；按运行时探针确认有效分区范围，禁止跨快照累计"
        }
      ],
      "expression": "SUM(channel_total_amount_cny)",
      "canonical_sql": {
        "expression": "SUM(channel_total_amount_cny)",
        "equivalent_forms": ["先筛选 item_status_name = 'issued' 再 SUM(channel_total_amount_cny)"],
        "dialect": "doris"
      },
      "filter_conditions": [
        {
          "field": "item_status_name",
          "operator": "eq",
          "value": "issued",
          "is_mandatory": true,
          "note": "正向销售按状态判断，不按金额大于 0 判断，保留金额实际符号"
        }
      ],
      "time_semantics": {
        "default_time_column": "finished_time",
        "time_grain": ["day", "week", "month"],
        "snapshot_rule": "latest_full_snapshot",
        "snapshot_column": "day_num",
        "cross_snapshot_prohibited": true,
        "note": "day_num 不是业务日期，禁止跨快照累计"
      },
      "result_alias": "adp_gmv_cny",
      "currency": "CNY",
      "supported_dimensions": ["sales_channel_code"],
      "source": "migration",
      "certified": false
    }
  ]
}
```

---

## 9. 与现有 `SDAConcept` 节点的对齐

现有 DTB 来源的 `SDAConcept` 节点（3,698 个，`origin=dtb`）已满足 §2.1 必填字段，只缺：
- `display_name`（现用 `name` 代替，建议补充）
- `unsupported_dimensions`（DTB 概念无此声明，迁移来源专有）
- `boundary_notes`（同上）

迁移来源的新概念在写入时额外携带以上三个字段，存储到 `SDAConcept` 节点属性。现有节点无需回填，两类概念通过 `origin` 字段区分，C 区 UI 按 `origin` 过滤展示。
