# 语义层字段规范（Semantic Layer Spec）

- 日期：2026-12-10
- 状态：草案（待维护者审定后冻结；与本体层规范合并审定后替代原合并草案）
- 上游草案：[ontology-semantic-layer-template-spec.md](./ontology-semantic-layer-template-spec.md)，本文档由其拆分而来
- 配套文档：[ontology-layer-spec.md](./ontology-layer-spec.md)（本体层：业务世界里有什么；其 §3 为两份规范共用的基础结构）
- 参考：[NVIDIA auto-ontology dal/schema.py](../../../auto-ontology/auto_ontology/dal/schema.py)（`sql_attribute`、`column__semantic_fk` 推断证据、`sql_attribute_review`）、[auto-ontology server/models.py](../../../auto-ontology/auto_ontology/server/models.py)（`review_status`、`TableSemanticFk.data_backed`）、[Apache Ossie core-spec](../../../ossie/core-spec/ossie-schema.json)（`Metric`/`Expression`/`DataType`/`DefaultAggregation`）、生产迁移库真实 observations（ADP GMV 40 条、ADP 订单量 40 条、PK 订单量变体 variant_001 15 条）

---

## 1. 目的与定位

语义层回答一个问题：**怎么算、怎么查**。它定义指标定义（聚合什么、绑哪张表）、维度能力（支持按什么拆、明确不支持按什么拆）、过滤条件（哪些 WHERE 片段必须携带）、时间语义（按哪个时间列、取哪个快照）、映射关系（概念/指标落到哪张物理表哪个字段、这个落点是怎么推断出来的）以及规范 SQL（官方写法和等价写法）。

语义层**不是**：业务词汇表（"ADP GMV 是什么、还叫什么"归本体层 `Concept`，见 ontology-layer-spec.md）；也不是物理层（表/字段的采集、描述、抽样值归 `SDATable`/`SDAField`）。一条铁律：语义层的每个字段都是**可执行的查询约束**，写进来的每句话都应当能变成 SQL 的一部分或阻止一段错误 SQL——纯业务背景介绍不进语义层，进本体层的 `ai_context`/`boundary_notes`。

产出实体：`MetricDefinition`（Neo4j `SDAMetricDefinition`）、`Mapping`（`MAPS_TO` 边）、`CanonicalSQL`/`FilterCondition`/`TimeSemantics`（节点内嵌套结构）。维度声明挂指标不挂概念（§5，实证依据见该节）。

---

## 2. 设计原则

### 2.1 对齐 auto-ontology 的 SqlAttribute 模型

auto-ontology 的 `sql_attribute` 是可复用 SQL 表达式的事实标准：`name`、`expression`、`source`（`manual`/`sql`/`table`/`bridgeTable`）、`certified`，认证记录 `sql_attribute_review` 带 `expression_hash`（表达式文本的 sha256，表达式被改认证即失效）。本规范的 `MetricDefinition` 继承 `expression`/`certified` 与 expression_hash 漂移机制（§4.2 认证字段）；`source` 枚举不照搬（auto-ontology 的值描述"表达式从哪类语句提炼"，本项目需要的是"这条指标定义从哪条链路进来"，用本体层 `origin` 枚举）。

### 2.2 对齐 ossie 的 Metric/Expression/DataType

- `aggregation` 枚举取 ossie `DefaultAggregation` 全集（`sum`/`avg`/`min`/`max`/`count`/`count_distinct`/`median`/`stddev`/`variance`）并加本项目扩展 `ratio`/`custom`；ossie 的 `none`（"不隐式聚合"）不采纳——它是 Field 默认聚合的值，指标定义必须可聚合。
- `datatype` 采用 ossie `DataType` 十值枚举（`String`/`Integer`/`Decimal`/`Float`/`Boolean`/`Date`/`Time`/`DateTime`/`DateTimeTz`/`Opaque`），逻辑类型与物理类型解耦。
- `desired_direction`（`higher_is_better`/`lower_is_better`/`neutral`）采自 ossie `MetricExtendedMetadata`，服务利润类指标的展示与目标判断。
- CanonicalSQL 的 `dialect` 为自由字符串，对齐 ossie `Dialect`（"非空字符串即合法，OSSIE_SQL_2026 是唯一被定义的方言"）；本项目注册 `doris`/`ansi` 两个常用值。

### 2.3 对齐 auto-ontology 的推断证据（column__semantic_fk）

auto-ontology 的 `column__semantic_fk` 为每条映射边记录**怎么来的**：`method` 六值枚举（`declared`/`llm_pick`/`value_confirmed`/`value_match`/`meaning_judged`/`extension_key`）、`containment`（值覆盖率）、`vector_distance`（检索距离）、`join_verified`（join 试跑返回行，只存 TRUE 或 NULL、**从不存 FALSE**——验证不过的边根本不入库）、`rationale`（模型的理由）、`use_in_join_paths`。本规范的 `Mapping` 边逐项继承（§8），并按 models.py 的 `TableSemanticFk.data_backed` 补派生字段——SQL agent 只把 data-backed 的映射当可信 join 路径。

### 2.4 本项目特有扩展及实证依据

- **维度能力按指标声明**：真实文档里 ADP 订单量支持 `airline_account` 维度（"某航司账号订单量：在相同口径内增加对应范围"），而同一概念的 GMV 明确不支持（"GMV 不支持该维度，**不能将订单量的维度能力扩展给 GMV**"）。上游草案把 `unsupported_dimensions` 挂在 Concept 上是结构错误——维度是"怎么查"的属性，同一概念下不同指标能力不同。拆分后 `supported_dimensions`/`unsupported_dimensions` 挂 `MetricDefinition`（§5）。
- **筛选值稳定性**（`value_stability`）：PK 订单量变体 variant_001 的 `supplier_code` 筛选标注"业务筛选（不固定）""多值组合 = 口径不固定，编排器需验证"——存在一类筛选条件，其取值集合随业务变化，不能像 `item_status_name = 'issued'` 那样写死（§6）。
- **时间谓词形态**（`time_predicate_style`）：ADP 文档明文"finished_time >= start_time AND finished_time < end_time"（左闭右开）；variant_001 的时间过滤"继承外层 WHERE"。两种形态都必须可表达（§7）。
- **查询红线**（`pitfall_notes`）：每份业务文档末尾都有"错误做法"清单（"直接汇总全部状态的渠道金额，会混入非已出票订单"等 5 条），这是阻止 LLM 乱拼 SQL 的高价值负知识，独立成字段（§4.2）。
- **引擎约束**（`SourceTable.engine`）："仅使用 doris_ai 的 Doris"是硬性实例约束，结构化承载而非塞进 note（§4.4）。
- **去重与重算规则**：去重计数类指标"总计应在总计范围内重新去重，不默认相加分组"写入 pitfall_notes（§12 订单量示例）。

---

## 3. 引用本体层的共用结构

以下结构**只在本体层定义，本文档逐字引用**（字段名、类型、枚举值与 ontology-layer-spec.md §3 完全一致，语义层模板通过 `references.shared_structures_version` 声明依据的本体层版本）：

- **Provenance**（§3.1）：指标定义的每个属性（`expression`、`filter_conditions`、`time_semantics`…）同样逐属性记录 layer/origin/confidence/evidence_refs。
- **Evidence**（§3.2）：指标属性的证据节点 `owner_kind=metric`，其余字段不变。
- **认证与漂移检测**（§3.3）：`certification` 结构与 `review_status` 四值判定沿用；指标场景下 binding 除表/列快照外增加 `expression_hash`（§4.2），漂移检测输入为 binding vs 当前物理状态、expression_hash vs 当前 expression、证据 status。
- **generation_status**（§3.4）：`generated`/`fallback` + `generation_note` 同样适用指标定义。

---

## 4. MetricDefinition（指标定义）字段规范

指标定义是概念的"如何计算"部分，对应 ossie 的 `metric` + auto-ontology 的 `SqlAttribute`。

### 4.1 必填字段

| 字段名 | 类型 | 必填条件 | 对业务的一句话解释（非技术） | 技术约束 |
|--------|------|----------|------------------------------|----------|
| `ref` | string | 必填 | 这个算法在图谱里的唯一门牌号 | `metric:<source_key>__<name>__<variant>` 格式，全局唯一，≤ 256 字符 |
| `concept_ref` | string | 必填 | 这条算法算的是哪个业务词 | 指向已存在 `SDAConcept.ref`；落库转 `BELONGS_TO` 边（节点属性留副本） |
| `name` | string | 必填 | 指标的机器可读名 | 蛇形命名，≤ 64 字符，同一概念下唯一；如 `adp_gmv_cny` |
| `display_name` | string | 必填 | 界面给人看的指标名 | ≤ 128 字符，如「ADP GMV（CNY）」 |
| `aggregation` | enum（§10） | 必填 | 按什么方式汇总：求和、去重计数还是别的 | 见 §10；`ratio`/`custom` 时 `expression` 必填且不得为空 |
| `expression` | string | 必填 | 这条指标的核心算式 | 合法 SQL 聚合表达式（写入前经 sqlglot 解析校验，对齐 auto-ontology `/sql-attributes/validate` 行为：解析失败是 422 而非 `valid:false`）；如 `SUM(channel_total_amount_cny)` |
| `source_tables` | SourceTable[]（§4.4） | 必填，≥ 1 条 | 从哪张表算出来 | 每条 `table_ref` 必须指向物理层已收录的表 |
| `origin` | enum（本体层 §6） | 必填 | 这条定义从哪条链路进来 | `dtb`/`migration`/`manual`/`override` 四值，与本体层 origin 同枚举 |
| `generation` | string | 必填 | 属于哪一代构建 | `<project_id>_<build_id>` |
| `generation_status` | enum（本体层 §6） | 必填 | 这条定义是真提取的还是占位的 | 默认 `generated`；`fallback` 时 `generation_note` 必填 |

### 4.2 可选但推荐字段

| 字段名 | 类型 | 必填条件 | 对业务的一句话解释（非技术） | 技术约束 |
|--------|------|----------|------------------------------|----------|
| `description` | string | 可选 | 计算口径的补充说明 | 聚焦计算细节，与 Concept.description（是什么）不重复 |
| `canonical_sql` | CanonicalSQL（§9） | 文档给出官方写法时必填 | 官方认可的完整 SQL 和等价写法 | 见 §9 |
| `filter_conditions` | FilterCondition[]（§6） | 文档声明必须携带的筛选时必填 | 算这条数必须带上的筛选条件 | 见 §6 |
| `time_semantics` | TimeSemantics（§7） | 有时间口径时必填 | 按哪个时间列、取哪个快照 | 见 §7 |
| `result_alias` | string | 文档声明结果别名时必填 | 查询结果列叫什么，并声明它不是源表字段 | ≤ 64 字符；如 `adp_gmv_cny`——业务指标名（`adp_gmv`）≠ 结果别名 ≠ 源表字段（不存在 `gmv_cny` 列） |
| `currency` | string | 金额类指标必填 | 数值是哪种钱 | ISO 4217 码，如 `CNY`；非货币指标省略 |
| `unit` | string | 非货币计数类指标必填 | 数值的计量单位 | 如 `单`（订单量）、`人次`（票量） |
| `datatype` | enum（§10） | 可选 | 结果是什么类型的数 | ossie `DataType` 十值；金额类用 `Decimal` |
| `desired_direction` | enum（§10） | 可选 | 数越大越好还是越小越好 | `higher_is_better`/`lower_is_better`/`neutral`，默认 `neutral` |
| `supported_dimensions` | string[]（§5） | 文档声明可用维度时必填 | 明确支持按哪些字段拆分 | 字段名列表；与 `unsupported_dimensions` 不得重叠 |
| `unsupported_dimensions` | UnsupportedDimension[]（§5） | 文档声明不支持时必填 | 明确不支持按哪些字段拆，为什么 | 见 §5 |
| `pitfall_notes` | string[] | 文档含错误做法清单时必填 | 生成 SQL 时绝对不能踩的坑 | 每条一句话 = 错误做法 + 后果，取自文档反例节 |
| `certification` | object（§3.3 + 本节） | 人工认证时必填 | 指标认证档案 | 沿用本体层 certification 结构；`binding[].expression_hash` 必填 |
| `provenance` | object（本体层 §3.1） | 有来源声明时必填 | 每个属性分别从哪来 | 本体层结构 |
| `certified` | boolean | 未认证时缺省（读作 false） | 是否经人工认证（扁平标志，与 certification 冗余，读取便利） | 对齐 auto-ontology `_certified`：NOT NULL 默认 false |
| `review_status` | enum（本体层 §6） | 派生字段，不人工编辑 | 认证是否仍然成立 | 四值判定同本体层 §3.3，输入含 expression_hash 比对 |

认证 binding 的指标特有形态：

```json
{
  "database_name": "doris_ai",
  "schema_name": "dm",
  "table_name": "dm_air_adp_order_item_metrics_df",
  "column_name": "channel_total_amount_cny",
  "data_type": "DECIMAL(18,2)",
  "expression_hash": "3f7a91b2c4..."
}
```

`expression_hash` = `expression` 规范化文本的 sha256（对齐 auto-ontology `sql_attribute_review.expression_hash`，以 sqlglot 规范化后计算）。表达式被改写即漂移信号。

### 4.3 aggregation 枚举

对齐 ossie `DefaultAggregation` 并扩展：

| 值 | 含义 |
|----|------|
| `sum` / `avg` / `min` / `max` | 基础聚合 |
| `count` / `count_distinct` | 计数 / 去重计数（`count_distinct` 时 pitfall_notes 应说明去重键与分组重算规则） |
| `median` / `stddev` / `variance` | ossie 全集补齐（样本统计） |
| `ratio` | 比率，`expression` 必填且含除法；分子分母类型均为精确数值时须显式 CAST（对齐 ossie 宽表语义：两精确数值相除的标度是实现定义行为） |
| `custom` | 以上都不适用，`expression` 必填 |

### 4.4 SourceTable（物理表绑定）

```json
{
  "table_ref": "dm.dm_air_adp_order_item_metrics_df",
  "engine": "doris_ai",
  "key_field": "item_num",
  "qualifier": "item_status_name = 'issued'",
  "note": "主数据表；金额汇总前检查 item_num 重复记录，按运行时探针确认有效分区范围"
}
```

| 字段名 | 类型 | 必填条件 | 对业务的一句话解释（非技术） | 技术约束 |
|--------|------|----------|------------------------------|----------|
| `table_ref` | string | 必填 | 从哪张表取数 | `schema.table` 格式；对应 ossie `dataset.source` |
| `engine` | string | 有实例限定时必填 | 只能用哪个库的实例算 | 如 `doris_ai`；文档写"仅使用 doris_ai 的 Doris"时此字段必填，不得只进 note |
| `key_field` | string | 有去重/主键要求时必填 | 按什么字段保证不重不漏 | 如 `item_num`；`count_distinct` 指标的去重键必须在此声明 |
| `qualifier` | string | 表内需先限定子集时必填 | 只取表里符合条件的那些行 | SQL WHERE 片段；与 `filter_conditions` 语义重复时以 `filter_conditions` 为准（此处是表级资格，条件级约束见 §6） |
| `note` | string | 可选 | 取数注意事项 | ≤ 200 字符；快照规则入 `time_semantics`，不入此 |

### 4.5 结果别名的三重区分

真实文档明确：`adp_gmv` 是业务指标名（概念层），`adp_gmv_cny` 是查询结果别名（**计算结果，不是源表字段**），源表不存在 `gmv_cny` 列。三者不得混淆——`result_alias` 的存在即声明"此列名仅出现在 SELECT 输出，禁止把它当源表列读"。

---

## 5. 维度声明（Dimension）

维度能力挂**指标**不挂概念。实证：同一概念（ADP 订单分析）下，订单量支持 `airline_account`（"某航司账号订单量：在相同口径内增加对应范围"），GMV 不支持（"按航司账号归属采购侧 GMV 不成立，增加分组或关联供应明细不能解决"），且文档明令"不能将订单量的维度能力扩展给 GMV"。

### 5.1 supported_dimensions

| 字段名 | 类型 | 必填条件 | 对业务的一句话解释（非技术） | 技术约束 |
|--------|------|----------|------------------------------|----------|
| `supported_dimensions` | string[] | 文档声明时必填 | 明确允许 GROUP BY / WHERE 的字段 | 元素为物理字段名或语义维度名；时间维度写入形式如 `finished_time`（粒度细则归 time_semantics）；必须与 `unsupported_dimensions` 不相交 |

### 5.2 UnsupportedDimension

```json
{
  "dimension_field": "airline_account",
  "reason": "GMV 按已出票整单渠道金额统计，不支持按航司账号归属、筛选或拆分，增加分组或关联供应明细不能解决",
  "source_obligation_key": "1a687117"
}
```

| 字段名 | 类型 | 必填条件 | 对业务的一句话解释（非技术） | 技术约束 |
|--------|------|----------|------------------------------|----------|
| `dimension_field` | string | 必填 | 不允许按什么拆 | 物理字段名或语义维度名 |
| `reason` | string | 必填 | 为什么不行，一句话说死 | 必须给出"加了分组/关联也解决不了"级别的理由，不是"暂不支持" |
| `source_obligation_key` | string | 迁移来源时必填 | 这条禁令出自哪份文档 | obligation 指纹，可溯源 |

### 5.3 维度隔离原则

维度声明**不跨指标继承**：为指标 A 声明的 `supported_dimensions` 不为同概念指标 B 生效；未声明 `supported_dimensions` 且未声明 `unsupported_dimensions` 的指标，其维度能力视为未定义，生成 SQL 前须澄清（对齐项目澄清规则：文档已指明的除外）。

---

## 6. FilterCondition（过滤条件）

```json
{
  "field": "item_status_name",
  "operator": "eq",
  "value": "issued",
  "is_mandatory": true,
  "value_stability": "fixed",
  "note": "正向销售按状态判断，不按金额大于 0 判断，保留金额实际符号；业务状态编码 40。不能假设金额字段已筛选状态，必须在查询中携带"
}
```

| 字段名 | 类型 | 必填条件 | 对业务的一句话解释（非技术） | 技术约束 |
|--------|------|----------|------------------------------|----------|
| `field` | string | 必填 | 筛哪个字段 | 物理字段名，须存在于绑定的 source_tables 中 |
| `operator` | enum（§10） | 必填 | 怎么比 | `eq`/`neq`/`in`/`not_in`/`gte`/`lte`/`between`/`custom` |
| `value` | string/number | `operator` 为单值类型时必填 | 比较值 | `eq`/`neq`/`gte`/`lte` 用 |
| `values` | array | `operator` 为 `in`/`not_in` 时必填 | 一组候选值 | `between` 用 `value`+`value_upper` 或 `values[2]`；`custom` 时整段 WHERE 片段入 `raw` |
| `raw` | string | `operator=custom` 时必填 | 直接写死的 WHERE 片段 | 经 sqlglot 校验为合法谓词 |
| `is_mandatory` | boolean | 必填 | 生成 SQL 时必须带上吗 | true = 不可省略，省略即为错误 SQL |
| `value_stability` | enum（§10） | 必填，默认 `fixed` | 这组筛选值是写死的，还是会随业务变 | `fixed`（如状态=issued）/ `business_varying`（如 supplier_code 组合）；`business_varying` 不得写死为 `in (...)` 交给生成器 |
| `note` | string | 可选 | 这条筛选的业务含义 | ≤ 200 字符 |

**value_stability 的语义**（variant_001 实证）：`business_varying` 表示"这组值是某次业务快照下的取值分布，多值组合 = 口径不固定"——生成器不得把它当常量条件拼接，编排器须在运行时验证当前取值（或经澄清确认范围）。`is_mandatory=false` 且 `value_stability=business_varying` 是典型组合（按需筛选，但筛的时候值不固定）。

---

## 7. TimeSemantics（时间语义）

```json
{
  "default_time_column": "finished_time",
  "time_predicate_style": "half_open",
  "time_grain": ["day", "week", "month"],
  "snapshot_rule": "latest_full_snapshot",
  "snapshot_column": "day_num",
  "cross_snapshot_prohibited": true,
  "note": "day_num 不是业务日期，禁止跨快照累计；仅使用 doris_ai 的 Doris，按运行时探针确认有效分区/快照范围"
}
```

| 字段名 | 类型 | 必填条件 | 对业务的一句话解释（非技术） | 技术约束 |
|--------|------|----------|------------------------------|----------|
| `default_time_column` | string | 必填 | 默认按哪个时间列统计 | 如 `finished_time`（订单完成时间）；须存在于绑定表中 |
| `time_predicate_style` | enum（§10） | 必填，默认 `half_open` | 期间条件怎么写 | `half_open`（`col >= start AND col < end`，ADP 文档明文形态）/ `closed`（闭区间）/ `inherit_outer`（继承外层查询的时间条件，variant_001 形态——指标变体不自带期间） |
| `time_grain` | string[] | 文档声明支持粒度时必填 | 支持按日/周/月还是别的粒度聚合 | 取值 `day`/`week`/`month`/`quarter`/`year`（对齐 ossie `DefaultTimeGranularity`，去掉 `auto`）；趋势类查询粒度须在此列表内 |
| `snapshot_rule` | enum（§10） | 有快照机制时必填 | 取哪个快照的数据 | `latest_full_snapshot`（实际最新全量快照）/ `incremental` / `custom` |
| `snapshot_column` | string | `snapshot_rule` 非 `incremental` 且表有快照分区列时必填 | 快照分区列叫什么 | 如 `day_num`；note 必须声明它不是业务日期 |
| `cross_snapshot_prohibited` | boolean | 必填，默认 true | 禁止把几个快照加在一起吗 | true = 禁止跨快照累计；快照表缺省即 true |
| `snapshot_state_semantics` | string | 快照内状态为当前态时必填 | 这个快照里看到的状态是"当时当下"的 | 一句话，如"最新快照的状态为该快照当前状态，不能还原历史状态或状态变更次数"（订单量文档实证） |
| `note` | string | 可选 | 时间口径补充说明 | ≤ 200 字符 |

---

## 8. Mapping（概念/指标 → 物理表字段的映射边）

对应 Neo4j `MAPS_TO` 边，连接 `SDAConcept` 或 `SDAMetricDefinition` 到 `SDATable`/`SDAField`。每条映射边必须回答"这个落点是怎么来的"，证据字段逐项对齐 auto-ontology `column__semantic_fk`。

### 8.1 边属性规范

| 字段名 | 类型 | 必填条件 | 对业务的一句话解释（非技术） | 技术约束 |
|--------|------|----------|------------------------------|----------|
| `generation` | string | 必填 | 属于哪一代构建 | `<project_id>_<build_id>` |
| `origin` | enum（本体层 §6） | 必填 | 映射从哪条链路进来 | 同 Concept.origin |
| `layer` | enum（本体层 §6） | 必填 | 来源层级：DTB 直取/DTB 推断/文档迁移/人工覆盖 | `L0a`/`L0b`/`L1`/`L2` |
| `method` | enum（§10） | 推断映射必填；`layer=L1` 且文档显式声明时可省 | 这条映射是怎么认出来的 | auto-ontology 六值 + `manual`，见 §10 |
| `confidence` | float 0.0–1.0 | 推断映射必填；人工确认时 null | 模型对这条映射的把握 | null = 人工背书，不需分数 |
| `containment` | float 0.0–1.0 | `method` 为取值验证类时必填 | 映射列的值有多少落进了目标键 | 值覆盖率；对齐 auto-ontology 同名字段 |
| `vector_distance` | float | `method=llm_pick` 时必填 | 向量检索把这对列凑到一起的距离 | 检索器距离值；值越小越近 |
| `join_verified` | boolean | join 试跑执行过时必填 | 真拿这两列连一次库，试出数据了吗 | 只存 TRUE（试出行）或 NULL（没试）；**FALSE 不存在**——验证失败的映射边不入库（auto-ontology 明文约束） |
| `rationale` | string | `method` 为推断/判断类时必填 | 凭什么连这两者 | 模型的理由，一句话；审计"意外的映射"时先读它 |
| `use_in_join_paths` | boolean | 必填，默认 true | 这条映射参与自动找 join 路径吗 | false = 仅供展示不进路径规划 |
| `data_backed` | boolean | 派生字段 | 有数据实证的映射才算可信 join 依据 | 派生规则见 §8.2；SQL agent 仅把 data_backed 的映射当可信 join 路径 |
| `certified` | boolean | 未认证时缺省（读作 false） | 人工认证过这条映射吗 | 对齐 auto-ontology `_certified` |
| `source_obligation_key` | string | 迁移来源（`layer=L1`）时必填 | 出自哪次提取 | obligation 指纹 |

### 8.2 data_backed 派生规则（对齐 models.py `TableSemanticFk.data_backed`）

`data_backed = false` 当且仅当满足其一：`method` ∈ {`llm_pick`, `meaning_judged`}、或 `method` 为 NULL。即使 `join_verified=true`，一次 join 出行也不构成键关系（一个共享值不等于外键），这两类映射对 SQL agent 展示为**未验证路径**。`declared`/`value_confirmed`/`value_match`/`extension_key`/`manual` 且 `join_verified` 非 FALSE 均为 data-backed。

### 8.3 重复与覆盖

同一 `(from_ref, to_ref)` 只允许一条 MAPS_TO 边；重复提交按更新处理（保留 `generation` 最新值，历史入审计）——对齐项目既有规则"重复 maps_to 被静默丢弃"属缺陷，此处规范化为显式更新语义。

---

## 9. CanonicalSQL（规范 SQL）

```json
{
  "expression": "COUNT(DISTINCT CASE WHEN item_status_name = 'issued' THEN item_num END) AS adp_order_count",
  "equivalent_forms": [
    "在相同基础范围（同快照、同期间、同渠道范围）内，先筛选 item_status_name = 'issued' 再 COUNT(DISTINCT item_num)，与上述表达式等价",
    "结果别名不作为源表字段读取"
  ],
  "dialect": "doris"
}
```

| 字段名 | 类型 | 必填条件 | 对业务的一句话解释（非技术） | 技术约束 |
|--------|------|----------|------------------------------|----------|
| `expression` | string | 必填 | 官方认可的写法 | 合法 SQL（sqlglot 解析校验）；与 `MetricDefinition.expression` 不一致时以 canonical_sql 为完整形态、expression 为最简聚合形态，两者须可互相推导 |
| `equivalent_forms` | string[] | 文档声明等价写法时必填 | 换种写法结果一样吗 | 自然语言描述每条；**等价成立的前提条件必须写全**（同快照、同期间、同范围——ADP 文档原文要求） |
| `dialect` | string | 必填，默认 `ansi` | 这段 SQL 是哪种方言写的 | 自由字符串（ossie Dialect 对齐），注册表维护 `doris`/`ansi`/`ossie_sql_2026` |

与 ossie `Expression` 的对应：本结构等价于 ossie 的单方言形态（`expression.sql`）；如需多方言并载，扩展 `nonportable_dialects: [{dialect, expression}]` 数组（ossie 同名结构），当前版本不启用。

---

## 10. 枚举值定义（速查表）

| 枚举 | 值 | 含义 |
|------|----|------|
| `aggregation` | `sum`/`avg`/`min`/`max` | 基础聚合 |
| | `count`/`count_distinct` | 计数/去重计数 |
| | `median`/`stddev`/`variance` | ossie 全集补齐 |
| | `ratio` | 比率，expression 必填含除法，精确数值相除须显式 CAST |
| | `custom` | 其他，expression 必填 |
| `datatype` | `String`/`Integer`/`Decimal`/`Float`/`Boolean`/`Date`/`Time`/`DateTime`/`DateTimeTz`/`Opaque` | ossie DataType 十值；Decimal 精确、Float 近似；Opaque + nonportable_extensions 承载方言外类型 |
| `desired_direction` | `higher_is_better`/`lower_is_better`/`neutral` | ossie MetricExtendedMetadata |
| `filter operator` | `eq`/`neq`/`in`/`not_in`/`gte`/`lte`/`between`/`custom` | 比较方式 |
| `value_stability` | `fixed` | 筛选值写死，可直接拼接 |
| | `business_varying` | 业务筛选不固定，多值组合 = 口径不固定，编排器运行时验证 |
| `time_predicate_style` | `half_open` | `col >= start AND col < end`（默认） |
| | `closed` | 闭区间 |
| | `inherit_outer` | 继承外层查询时间条件（指标变体场景） |
| `snapshot_rule` | `latest_full_snapshot` | 实际最新全量快照 |
| | `incremental` | 增量链路 |
| | `custom` | 自定义，note 必填 |
| `mapping method` | `declared` | 数据库约束或文档显式声明 |
| | `llm_pick` | 模型从向量检索候选中挑选，未做取值验证（data_backed=false） |
| | `value_confirmed` | 检索命中且目标键实际容纳映射列取值 |
| | `value_match` | 仅凭取值重合选中的键 |
| | `meaning_judged` | 取值几乎全覆盖导致重合无区分度，模型按名称/描述判断（data_backed=false） |
| | `extension_key` | 模型判定源表为目标表的扩展表，其键降级为引用 |
| | `manual` | 人工声明 |

---

## 11. 与 Neo4j 节点/边的对应

| 模板实体/字段 | Neo4j 位置 | 说明 |
|---------------|-----------|------|
| `MetricDefinition` | `SDAMetricDefinition` 节点 | 标量字段为节点属性 |
| `source_tables`/`filter_conditions`/`time_semantics`/`canonical_sql`/`unsupported_dimensions` | 节点属性（JSON 字符串） | 嵌套结构整体序列化 |
| `certification`/`provenance` | 节点属性（JSON 字符串） | 本体层共用结构 |
| `concept_ref` | `BELONGS_TO` 边（`SDAMetricDefinition → SDAConcept`） | 引用以边为准，节点属性留副本；副本与边不一致以边为准 |
| `Mapping` | `MAPS_TO` 边 | 起点 `SDAConcept` 或 `SDAMetricDefinition`，终点 `SDATable` 或 `SDAField`；§8.1 全部字段为边属性 |
| `Evidence`（owner_kind=metric） | `SDAEvidence` 节点 + `HAS_EVIDENCE` 边 | 本体层 §3.2 结构 |
| `data_backed`/`review_status` | 派生属性 | 漂移检测流程写回边/节点 |

查询侧建议索引：`MAPS_TO` 边按 `(generation, origin)` 组合、`SDAMetricDefinition.ref` 唯一约束（本项目实测缺组合索引致全表扫描）。

---

## 12. 完整 JSON 示例

### 12.1 ADP GMV 指标（基于生产迁移库 adp_gmv.md 真实 observations）

```json
{
  "metric": {
    "ref": "metric:business_scenarios__adp_gmv__default",
    "concept_ref": "concept:business_scenarios__adp_gmv",
    "name": "adp_gmv_cny",
    "display_name": "ADP GMV（CNY）",
    "description": "已出票订单的渠道金额之和。金额字段未预筛选状态，必须在查询中携带已出票条件。",
    "aggregation": "sum",
    "expression": "SUM(channel_total_amount_cny)",
    "canonical_sql": {
      "expression": "SUM(channel_total_amount_cny)",
      "equivalent_forms": [
        "在相同快照、期间与渠道范围内，先筛选 item_status_name = 'issued' 再 SUM(channel_total_amount_cny)，两种写法等价"
      ],
      "dialect": "doris"
    },
    "source_tables": [
      {
        "table_ref": "dm.dm_air_adp_order_item_metrics_df",
        "engine": "doris_ai",
        "key_field": "item_num",
        "qualifier": "item_status_name = 'issued'",
        "note": "金额汇总前检查 item_num 重复记录"
      }
    ],
    "filter_conditions": [
      {
        "field": "item_status_name",
        "operator": "eq",
        "value": "issued",
        "is_mandatory": true,
        "value_stability": "fixed",
        "note": "正向销售按状态判断，不按金额大于 0 判断，保留金额实际符号；业务状态编码 40"
      }
    ],
    "time_semantics": {
      "default_time_column": "finished_time",
      "time_predicate_style": "half_open",
      "time_grain": ["day", "week", "month"],
      "snapshot_rule": "latest_full_snapshot",
      "snapshot_column": "day_num",
      "cross_snapshot_prohibited": true,
      "note": "day_num 不是业务日期，禁止跨快照累计"
    },
    "result_alias": "adp_gmv_cny",
    "currency": "CNY",
    "datatype": "Decimal",
    "desired_direction": "higher_is_better",
    "supported_dimensions": ["sales_channel_code", "finished_time"],
    "unsupported_dimensions": [
      {
        "dimension_field": "airline_account",
        "reason": "GMV 按已出票整单渠道金额统计，不支持按航司账号归属、筛选或拆分，增加分组或关联供应明细不能解决",
        "source_obligation_key": "1a687117"
      }
    ],
    "pitfall_notes": [
      "直接汇总全部状态的渠道金额，会混入非已出票订单",
      "ADP 状态不同于 PK，复制 PK 状态编码或追加改期状态会改变范围",
      "产品在同一单上，将整单金额复制到机票、行李和座位后相加会重复统计",
      "跨快照累计或关联后重复行会放大金额"
    ],
    "origin": "migration",
    "generation": "proj1_build7",
    "generation_status": "generated",
    "certified": false,
    "review_status": "untracked",
    "provenance": {
      "attributes": {
        "expression": {
          "layer": "L1",
          "origin": "migration",
          "confidence": 0.95,
          "evidence_refs": ["evidence:7d21ab03"],
          "obligation_key": "1a687117",
          "verified": false
        },
        "time_semantics": {
          "layer": "L1",
          "origin": "migration",
          "confidence": 0.93,
          "evidence_refs": ["evidence:7d21ab05"],
          "obligation_key": "1a687117",
          "verified": false
        }
      }
    }
  },
  "mappings": [
    {
      "from_ref": "metric:business_scenarios__adp_gmv__default",
      "to_ref": "field:doris_ai.dm.dm_air_adp_order_item_metrics_df.channel_total_amount_cny",
      "generation": "proj1_build7",
      "origin": "migration",
      "layer": "L1",
      "method": "declared",
      "confidence": null,
      "certified": false,
      "source_obligation_key": "1a687117"
    }
  ]
}
```

### 12.2 ADP 订单量指标（count_distinct、维度差异、去重红线）

```json
{
  "metric": {
    "ref": "metric:business_scenarios__adp_order_count__default",
    "concept_ref": "concept:business_scenarios__adp_order_count",
    "name": "adp_order_count",
    "display_name": "ADP 订单量",
    "description": "已出票订单的去重数量，按 item_num 去重，按完成时间统计。同单多产品只计一单。",
    "aggregation": "count_distinct",
    "expression": "COUNT(DISTINCT CASE WHEN item_status_name = 'issued' THEN item_num END)",
    "canonical_sql": {
      "expression": "COUNT(DISTINCT CASE WHEN item_status_name = 'issued' THEN item_num END) AS adp_order_count",
      "equivalent_forms": [
        "在相同基础范围内，先筛选 item_status_name = 'issued' 再 COUNT(DISTINCT item_num)，与上述表达式等价；结果别名不作为源表字段读取"
      ],
      "dialect": "doris"
    },
    "source_tables": [
      {
        "table_ref": "dm.dm_air_adp_order_item_metrics_df",
        "engine": "doris_ai",
        "key_field": "item_num",
        "qualifier": "item_status_name = 'issued'"
      }
    ],
    "time_semantics": {
      "default_time_column": "finished_time",
      "time_predicate_style": "half_open",
      "time_grain": ["day", "week", "month"],
      "snapshot_rule": "latest_full_snapshot",
      "snapshot_column": "day_num",
      "cross_snapshot_prohibited": true,
      "snapshot_state_semantics": "最新快照的状态为该快照当前状态，不能还原历史状态或状态变更次数"
    },
    "result_alias": "adp_order_count",
    "unit": "单",
    "datatype": "Integer",
    "supported_dimensions": ["sales_channel_code", "airline_account", "finished_time"],
    "pitfall_notes": [
      "直接 COUNT(1) 或 COUNT(item_num) 会重复计单，应使用已出票订单的 COUNT(DISTINCT item_num)",
      "item_num 缺失时不能凭空补号计单，应说明数据缺失",
      "每个分组分别去重；总计应在总计范围内重新去重，不默认相加存在重叠的分组",
      "按产品展开后计行数会放大结果，同单多产品只计一次",
      "同查 GMV 时沿用航司账号分组——GMV 不支持该维度，不能将订单量的维度能力扩展给 GMV"
    ],
    "origin": "migration",
    "generation": "proj1_build7",
    "generation_status": "generated"
  }
}
```

注意：`supported_dimensions` 含 `airline_account`——与 GMV 指标刻意不同，是维度隔离原则（§5.3）的实证。

### 12.3 PK 订单量变体 variant_001（business_varying 筛选 + inherit_outer 时间）

```json
{
  "metric": {
    "ref": "metric:metric_semantics__order_count__variant_001",
    "concept_ref": "concept:metric_semantics__order_count",
    "name": "order_count_oc",
    "display_name": "订单量（oc 口径）",
    "aggregation": "sum",
    "expression": "SUM(oc_item_count)",
    "source_tables": [
      { "table_ref": "dm.dm_air_order_item_metrics_d" },
      { "table_ref": "app.app_air_order_lower_fare_delivery_record_df", "note": "关联表" }
    ],
    "filter_conditions": [
      {
        "field": "supplier_code",
        "operator": "in",
        "values": ["BKK-SL-DC-THB", "JKT-QG-DC-IDR", "KUL-AAB-WANO-DC-USD", "SGN-VJ-DC-USD"],
        "is_mandatory": false,
        "value_stability": "business_varying",
        "note": "业务筛选不固定；多值组合 = 口径不固定，编排器需在运行时验证当前取值分布"
      }
    ],
    "time_semantics": {
      "default_time_column": "finished_time",
      "time_predicate_style": "inherit_outer",
      "note": "时间过滤继承外层 WHERE 的时间范围条件"
    },
    "origin": "migration",
    "generation": "proj1_build7",
    "generation_status": "generated"
  },
  "mappings": [
    {
      "from_ref": "concept:metric_semantics__order_count",
      "to_ref": "field:doris_ai.dm.dm_air_order_item_metrics_d.oc_item_count",
      "generation": "proj1_build7",
      "origin": "dtb",
      "layer": "L0b",
      "method": "value_confirmed",
      "confidence": 0.94,
      "containment": 0.998,
      "vector_distance": 0.12,
      "join_verified": true,
      "rationale": "字段名与订单量同义，映射列取值 99.8% 落入目标键，join 试跑返回行",
      "use_in_join_paths": true,
      "data_backed": true
    }
  ]
}
```

`data_backed` 由 §8.2 规则派生（`value_confirmed` + `join_verified=true` → true），示例中随边写出仅为展示最终形态。

---

## 13. 版本化规则

### 13.1 模板存储

模板存储于 `project_settings`，key = `semantic_template`（本体层模板独立存 `ontology_template`，见 ontology-layer-spec.md §9）。模板文档自身由 `schemas/v2/semantic_template.schema.json` 校验，默认种子见 `schemas/v2/semantic_template.default.json`。value 结构：

```json
{
  "template_version": 1,
  "activated_at": "2026-12-11T00:00:00Z",
  "activated_by": "user_id",
  "references": {
    "shared_structures_version": 1,
    "shared_structures_template": "ontology_template"
  },
  "fields": [
    {
      "path": "metric.ref",
      "type": "string",
      "since_version": 1,
      "required_since": 1,
      "status": "active"
    }
  ]
}
```

`template_version` 是项目内单调递增整数。服务端写入语义层模板时自动将 `references.shared_structures_version` 对齐当前本体模板版本。Provenance/Evidence/认证/生成状态结构升级时两份模板必须同步升版。历史版本写入 `project_audit`（`action = 'semantic_template_update'`），只读不删。

### 13.2 变更与激活

- 已弃用的字段（`status=deprecated`）不能改回 `active`。
- 已有字段的 `since_version` 固定为首次引入的版本，后续写入不得修改。

- 变更产生新版本号，激活后仅对新构建生效，存量节点不回填。
- UI 可编辑项：字段必填开关**只能加严不能放松**；`aggregation`/`operator`/`mapping method` 枚举扩展、`canonical_sql.dialect` 注册表、`value_stability` 默认值可自服务调整；放松类变更需维护者审批。
- 变更 `mapping method` 枚举时必须同步核对 §8.2 的 data_backed 派生规则（新增 method 必须显式归入 data-backed 或 not 两类之一）。

### 13.3 生成侧校验流程

```
obligation → LLM 结构化提取 → 按当前激活 semantic_template 校验字段完整性
  ├── 通过 → 写入 Neo4j（SDAMetricDefinition / BELONGS_TO / MAPS_TO / SDAEvidence）
  └── 失败 → migration_obligations.status = 'validation_failed'
              缺失字段清单写入 obligation 的 validation_errors
```

映射边写入前的补充校验：`join_verified` 不接受 FALSE（验证失败的映射不入库）；`method` 与证据字段的配套关系（§8.1 必填条件列）逐条校验。

### 13.4 存量对齐

DTB 来源概念经 ossie YAML `metrics` 导入为 `MetricDefinition`（`origin=dtb`）：`expression`/`aggregation` 来自 ossie 表达式，`datatype` 来自 ossie 声明；`filter_conditions`/`time_semantics`/`canonical_sql`/维度声明 ossie 无对应结构，允许为空但**禁止臆造**——缺失即缺失，补全走人工认证或后续迁移，不回填。
