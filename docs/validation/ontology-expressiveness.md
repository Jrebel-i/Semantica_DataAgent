# Ossie 表达力矩阵（#684）

以 Apache Ossie `f215e7758e62353d44f76c88f92343f33fbce4eb`（`0.3.0.dev0`）为基准，对照[改造方案](../specs/semantic-ontology-refactor.md) §1–§4、§9，并以 §5、§7.1、§8.2 补足复核、叙述与引用的契约。以下上游路径均相对于这个提交。结论未经业务审定。

- **可表达**：规范定义了相应结构和含义。若该结构本身携带方言或 vendor 数据，可交换的是载体。
- **需私有扩展**：项目语义由本地读写端解释，可以经标准扩展容器保留。
- **需标准扩展**：要求独立消费者一致解释或执行，当前标准欠缺相应契约。私有暂存只能供理解该载荷的消费者使用。
- **驳回**：拒绝该编码或推断。对应业务需要如有合法表示，单列判定。

结构以 `core-spec/ossie-schema.json`、`ontology/ontology.json`、`ontology/mapping.json` 核对，语义以 `core-spec/spec.md` 和 `ontology/ontology.md` 核对。`core-spec/spec.yaml` 是分组件的字段参考。表达式查 `core-spec/expression_language.md` 与 `core-spec/grammar/OssieExpression.g4`，执行语义查 `core-spec/relational_semantics.md` 和 `core-spec/wide_table_semantics.md`。后两者的查询层构造不能直接当成模型文档属性（见 `core-spec/spec_layers.md`）。

## 构造矩阵

表中私有挂载点均以当前对象的 `nonportable_extensions[]` 中 `vendor_name: SEMANTICA_DATAAGENT` 那条记录的 `data` 为起点。挂载形状是供后续票验证的建议。

| 构造 | 判定 | 上游证据与落点 |
|---|---|---|
| C01 单模型交换与数据集 | 可表达 | `core-spec/spec.md` 的 Semantic Model、Datasets 与 `core-spec/ossie-schema.json` 根结构、`Dataset`。根级 `version/name/datasets`，逻辑 `name`、`source` 可引用物理表、视图或查询，查询源需消费者支持。本地 §2 聚合根文件在构建时按 ID 合并再导出。 |
| C02 把项目目录、多个模型 bundle 或 `semantic_model` 包装当作当前模型文档 | 驳回 | `core-spec/spec.md` 的 Semantic Model、Migrating earlier document shapes。根是单模型；`ontology/ontology.json#$defs/OntologyMap` 中的嵌入模型属于另一类文档。 |
| C03 逻辑字段、计算字段、逻辑数据类型 | 可表达 | `core-spec/ossie-schema.json#$defs/Field`、`DataType` 与 `core-spec/spec.md` 的 Fields、Name Resolution。字段 `name` 绑定逻辑引用，`expression` 指向物理列或行级计算，`datatype` 为枚举。 |
| C04 注释、字段/指标显示名、同义词和示例 | 可表达 | `core-spec/ossie-schema.json#$defs/Field`、`Metric`、`AIContext`。用 `description`、`display_name`、`ai_context.instructions/synonyms/examples`。`core-spec/spec.md` 的 Fields 明确引用使用 `name`。 |
| C05 数据集显示名及本地稳定实体 ID | 需私有扩展 | `core-spec/ossie-schema.json#$defs/Dataset` 无 `display_name` 或独立 ID，字段和指标的逻辑 `name` 也没有项目内的版本身份语义。建议对象级 `identity.id`，数据集级 `presentation.display_name`。 |
| C06 主键、复合主键、唯一键 | 可表达 | `core-spec/spec.md` 的 Primary Key Examples、Unique Keys Examples。数据集 `primary_key` 是字段名数组，`unique_keys` 是数组的数组，同一键内重复引用同一解析字段无效（如未加引号的 `email` 与 `EMAIL`）；多个 `unique_keys` 声明同一字段集合，改变顺序或大小写仍属于冗余，验证器给出警告。主键声明与数据库实际约束应各自核验。 |
| C07 物理类型原文、分区、任务 SQL、血缘、维值与观测范围 | 需私有扩展 | `core-spec/ossie-schema.json#$defs/Dataset`、`Field` 无这组 L0a/L0b 观测契约。沿用字段级 `raw_type`、`partition`，建议数据集级 `observation.{scope,completeness,task_sql_refs,dimension_snapshot_ref}`、`lineage.inputs`。示例维值可到 C04；采样或截断须保留范围。 |
| C08 指标计算、数据集和模型作用域 | 可表达 | `core-spec/spec.md` 的 Metric Scoping、`core-spec/expression_language.md` 的 Aggregation Functions、Measure Evaluation、Window Functions。支持过滤聚合、比率和窗口，可用 `AGG(dataset.metric)` 从模型指标求值数据集指标。跨数据集字段引用放模型级。关系与宽表查询分别见 `core-spec/relational_semantics.md` §3、§5–§8 和 `core-spec/wide_table_semantics.md` §4–§5。 |
| C09 同一指标的多口径、默认口径、适用范围与依赖 | 需私有扩展 | `core-spec/ossie-schema.json#$defs/Metric` 每条只有一个 `expression`，方言变体共享同一口径。建议指标级 `metric_variant.{default_id,variants[]}`，每项含 `id,metric_ref,scope,dependency_refs`，可独立交换的计算写成标准指标后由 `metric_ref` 引用。 |
| C10 等值关系、复合列配对、方向和基数 | 可表达 | `core-spec/spec.md` 的 Relationships 与 `core-spec/ossie-schema.json#$defs/Relationship`。两端用逻辑数据集和字段名，非空等长数组按下标配对并合取；支持 `ManyToOne/OneToMany/OneToOne`，默认 `ManyToOne`。基数是信息性声明，不证明外键存在、JOIN 类型或过滤传播。 |
| C11 本地关系身份、失效检查和覆盖 | 需私有扩展 | `core-spec/spec.md` 的 Relationships 定义关系 `name` 与显式端点，未定义 §4 的规范化身份或裁决。关系级建议 `identity.id`、`relationship_override.{action,target_ref,l0b_inference_fingerprint}`；被抑制的关系不进入有效 core 关系集合，裁决可保存在模型级扩展。整体反向及列对重排同 ID，单侧交换异 ID；方向与基数独立覆盖。 |
| C12 便携的直接多对多、范围或非等值 JOIN | 需标准扩展 | `core-spec/spec.md` 的 Relationships、Cardinality 和 `core-spec/wide_table_semantics.md` §4–§5 只给出当前关系与路径语义。有桥表且语义等价时可以显式建两条受支持关系；任意谓词或直接多对多的查询行为需标准定义。局部暂存建议模型级 `relationship_candidates[]`，以 `id,endpoints,predicate,cardinality` 保存；无法等价表达时应让 core 查询显式不可用。 |
| C13 对两端列各自排序、用物理列别名替代逻辑字段，或用默认基数伪装多对多 | 驳回 | `core-spec/spec.md` 的 Relationships、Name Resolution。独立排序改变 JOIN 配对；物理列名可能无法解析；默认基数会声明没有依据的约束。 |
| C14 分组、隐藏、默认聚合与期望方向 | 可表达 | `core-spec/extended_metadata.md`、`core-spec/spec.md` 的 Extended Metadata 和 schema 的 `FieldExtendedMetadata/MetricExtendedMetadata`。字段和指标都可有 `group_labels/hidden`；只有字段有 `default_aggregation`，只有指标有 `desired_direction`。这些元数据不改变查询结果。 |
| C15 概念继承、概念身份、关系角色和约束 | 可表达 | `ontology/ontology.json#$defs/OntologyComponent`、`Relationship`，`ontology/ontology.md` 的 Extends、Roles、Identifying relationships、Derivation expressions、Requires。支持 `EntityType/ValueType`、`extends`、`identify_by`、`requires`、`derived_by` 与带角色的关系。这些是概念层结构；概念 `identify_by` 与物理数据集键各有作用域。 |
| C16 概念到语义模型的绑定 | 可表达 | `ontology/mapping.json` 的独立 `ontology_ref/semantic_model_ref/concept_mappings`，`ontology/ontology.json#$defs/ConceptMapping`、`OntologyMap` 与 `ontology/ontology.md` 的 Ontology mappings。支持对象、参照及嵌套链接映射，独立文档是推荐形式，上游验证器已支持，解析器与转换器尚未支持；嵌入形式已弃用，仍为兼容而接受。引用名称需与目标一致，表达式字段须解析到逻辑字段。 |
| C17 可移植的 BI 钻取/汇总层级及顺序 | 需标准扩展 | `core-spec/spec.md` 的 Group labels 明确分组没有层级或钻取路径；`ontology/ontology.md` 的 Extends 只表达概念继承；`core-spec/wide_table_semantics.md` §4 的路径选择处理关系导航。建议暂存数据集级 `hierarchies[]`，含 `id,ordered_level_refs,rollup_rules`。跨消费者执行需约定层级顺序、父子粒度及汇总语义。 |
| C18 时间角色、标准时间展示粒度和实际分桶 | 可表达 | `core-spec/ossie-schema.json#$defs/Dimension`、`DefaultTimeGranularity`、`core-spec/spec.md` 的 DataType and is_time、Default time granularity。`dimension.is_time` 标角色，`extended_metadata.default_time_granularity` 取 `day/week/month/quarter/year/auto`，是建议；固定分桶写成明确表达式，如 `core-spec/expression_language.md` 的 `DATE_TRUNC`。 |
| C19 可移植的自定义日历和强制粒度契约 | 需标准扩展 | `core-spec/spec.md` 的 Default time granularity 与 `core-spec/expression_language.md` 的 Date Truncation 没有定义可寻址的财务日历或指标准入粒度。可建具体日历维度；需要通用识别或强制执行时，建议暂存数据集级 `calendar.{id,timezone,level_refs}` 与指标级 `time_grain.allowed_level_refs`。 |
| C20 同口径的方言差异 | 可表达 | `core-spec/spec.md` 的 Expression Object、`core-spec/expression_language.md` 的 Dialect Extensions、`extensions/dialects.md`。使用 `expression.sql` 与/或 `nonportable_dialects[]` 的 `dialect/expression`。两者同时提供标准方言时顶层 `sql` 优先。方言-only 的表达式只可由支持该方言的消费者执行。 |
| C21 把业务口径差异放进方言变体，或把任意 SQL 查询塞进便携表达式 | 驳回 | `core-spec/spec.md` 的 Expression Object 将其定义为同一字段或指标的方言形式，`validation/validate.py` 的 `validate_metric_agreement` 只做启发式告警；`core-spec/expression_language.md` 的 Not Supported in Expressions 限制便携表达式。业务差异走 C09，复杂查询需要由受支持的 source/query 层承载。 |
| C22 扩展载体与未知内容保真 | 可表达 | `core-spec/spec.md` 的 Non-portable Extensions 与 `extensions/nonportable_extensions.md`。模型、数据集、字段、关系、指标有数组载体；独立 mapping 根也有，本体根没有。保留未知 vendor/子键、嵌套 null、JSON 标量类型；日期、版本和码值按项目约定加引号。上游不解释业务键。 |
| C23 属性级 provenance、置信度与来源优先权 | 需私有扩展 | `core-spec/ossie-schema.json#$defs/Field`、`Metric`、`Dataset` 无属性来源；`ontology/ontology.md` 的 Annotations 是开放注解。建议承载对象级 `provenance.attributes`，按属性路径存 `origin,verified,layer,confidence,derived_from,evidence_refs`；物理属性只收 L0a，描述属性按 L1 > L2 > L0，`class` 仅展示。无扩展槽的本体对象在模型级或独立 mapping 根按稳定 `fact_ref` 旁挂。 |
| C24 统一裁决、双指纹、revision 和代际 | 需私有扩展 | `core-spec/spec.md` 的 Semantic Model `version` 是规范版本，`ontology/mapping.json` 的引用只提供名称和定位。建议模型级 `adjudications[]` 保存 `fact_ref,attribute,candidates,winners,rejected_reasons,build_id`，对象级 `fingerprints.{l0b_inference_fingerprint,entry_effective_version}` 及 `revision.{rev,supersedes_rev,generation}`。只改 L1 时，原始推断指纹保持稳定。 |
| C25 生命周期、可信状态、事后复核和提案 | 需私有扩展 | `core-spec/ossie-schema.json#$defs/SemanticModel` 无工作流状态。建议对象级 `lifecycle.status`、`trust.status`、`review.{status,review_started_at,review_deadline,write_locked}`、`proposal.status` 分列；复核起点绑定实际生效代。 |
| C26 叙述条目、规则和历史例外 | 需私有扩展 | `core-spec/spec.md` 的 AI Context Structure 仅给上下文；`ontology/ontology.md` 的 Requires 能表达概念约束但无条目版本或迁移契约。建议模型或所属数据集级 `knowledge.entries[]` 含 `id,rev,kind,scope,text,machine_checkable,evidence_refs`。叙述存 `false` 并计入 §7 分母和占比；无机器判定依据的文本不冒充约束。 |
| C27 稳定可追溯引用 | 需私有扩展 | `ontology/mapping.json#$defs/DocumentReference` 的 `name/iri` 用来定位文档；`ontology/ontology.md` 的 Global identifiers 用于概念/关系。建议模型级 `knowledge.references[]` 存 `ref,generation,legacy_document_ref,status`；`ref` 采用 `<kind>:<id>@<rev>`（最终前缀依 §8.2/T11），与 `document:cat/path#chunk-N` 双向关联，保留退役引用。 |
| C28 本地取数约束与行级策略描述 | 需私有扩展 | `core-spec/spec.md` 的 Non-portable Extensions 与 Hidden。建议数据集或模型级 `query_constraints.rules[]`，含 `id,scope,predicate,policy_ref`。本地生成与执行端均执行约束；通用消费者可忽略 vendor 载荷。 |
| C29 用 `hidden`、`ai_context` 或可忽略的 vendor 载荷保证跨消费者访问控制 | 驳回 | `core-spec/spec.md` 的 Hidden、Portability。隐藏对象仍可查询，提示与私有载荷不能授予权限或作为独立执行方的强制边界。 |
| C30 本体 IRI、前缀与外部词汇注解 | 可表达 | `ontology/ontology.json#$defs/Annotations` 与 `ontology/ontology.md` 的 Global identifiers、Annotations。可保留 JSON 注解和 QName；未知注解没有 Ossie 业务含义，不能据此承诺通用 OWL 推理。 |
| C31 跨消费者执行带 `WHERE` 后缀的过滤映射 | 需标准扩展 | `ontology/ontology.md` 的 Object mappings、Link mappings 定义 SQL 值表达式与对象元组，未定义示例中 `dataset.field WHERE (...)` 的后缀语法；`ontology/ontology.json` 接受字符串。建议独立 mapping 根级 `mapping_filters[]` 以 `mapping_path,predicate` 暂存，或在消费者支持时将过滤移入明确建模的查询源。 |

## `examples/` 逐文件证据

锁定提交的 `git ls-tree -r --name-only f215e77 -- examples` 返回 **16 个跟踪文件**，包括 **15 份 YAML/JSON 文档和 1 个 README**；`samples/` 不存在。下表覆盖全部 16 个路径。每行列出文件内有判定意义的构造，同类字段实例复用同一判定，C 编号对应矩阵。复合主键的示例与复合 JOIN 的规范示例是两份不同的证据。

| 上游文件 | 构造及判定 |
|---|---|
| `examples/README.md` | 示例索引与验证入口；扁平单模型是 C01 可表达，以 README 作为模型输入是 C02 同类驳回（无模型结构）。 |
| `examples/minimal.json` | 根模型和 `orders` 数据集（C01 可表达）；`order_id` 字段和主键（C03/C06 可表达）；模型指标 `order_count`（C08 可表达）。 |
| `examples/minimal.yaml` | 同一 `orders`、`order_id`、`order_count` 的 YAML 形态（C01/C03/C06/C08 可表达）。 |
| `examples/flights.semantic_model.yaml` | `RUNWAY/AIRCRAFT/AIRPORT/FLIGHT/CARRIER/ROUTE` 的 source、行级字段及类型（C01/C03 可表达）；没有声明数据集键或 core JOIN。 |
| `examples/flights.ontology.yaml` | `NrFeet` 等值类型继承、取消代码约束、顶层机场/航司存在约束、`Airport`/`Route` 延误派生与关联角色（C15 可表达）。派生属于本体语言。 |
| `examples/flights.mapping.yaml` | `Flights` 与 `Flights semantic model` 的相对 IRI、`Runway` 对象和嵌套 `children` 链接、机场/航线字段映射（C16 可表达）；部分 `Flight` 链接带过滤后缀（C31 需标准扩展）。 |
| `examples/flights.yaml` | 本体概念、约束和延误派生（C15 可表达），`ontology_mappings` 内嵌 `flights_mapping`、模型与 `Flight` 等概念映射（C01/C03/C16 可表达）；部分 `Flight` 链接带过滤后缀（C31 需标准扩展）。 |
| `examples/people.semantic_model.yaml` | `EMPLOYEE/DEPARTMENT/EMPLOYEE_EXIT` 和字段（C01/C03 可表达）；离职事件的 `[EMPLOYEE_ID, EXIT_DATE]` 是复合主键（C06 可表达）。 |
| `examples/people.ontology.yaml` | 员工编号、状态约束、`Employee.reports_to` 的两角色属于同一概念、`reports_up_to` 为递归派生、`ExitEvent` 复合概念身份和派生（C15 可表达）；组织关系可声明，通用 BI 钻取见 C17。 |
| `examples/people.mapping.yaml` | 三个概念的对象/参照/嵌套链接（C16 可表达）；`MANAGER_ID IS NOT NULL` 与 `REGRETTABLE == TRUE` 的过滤后缀（C31 需标准扩展）。 |
| `examples/sap_business_partner.semantic_model.yaml` | 三个数据集的源与字段（C01/C03 可表达），`CUSTOMER_SALES_AREA` 四列复合主键（C06 可表达）。 |
| `examples/sap_business_partner.ontology.yaml` | 编码值类型、`requires` 约束、`BusinessPartner` 与 `CustomerSalesArea` 的身份、从 `BusinessPartner.customer_nr` 派生 `Customer`，以及一元 `delivery_blocked` 关系（C15 可表达，该关系由映射填充）。 |
| `examples/sap_business_partner.mapping.yaml` | 合作伙伴与销售区复合参照及嵌套对象映射（C16 可表达）；`DELIVERY_BLOCK <> ''` 的过滤后缀（C31 需标准扩展）。 |
| `examples/foaf_owl_import.yaml` | `Person` 和 `name/knows` 关系（C15 可表达），`prefixes`、QName `foaf:Person`、词汇和关系注解（C30 可表达）。 |
| `examples/renamed_fields.yaml` | `orders/customers`、重命名与 `total_usd` 计算字段（C01/C03 可表达）；逻辑字段主键、默认基数等值关系、汇总指标（C06/C10/C08 可表达）；`order_date.dimension.is_time`（C18 可表达）；8 字段与 4 指标均只有 `ANSI_SQL` 方言形式（C20 可表达）。 |
| `examples/tpcds_semantic_model.yaml` | 五数据集、字段与 AI 同义词（C01/C03/C04 可表达）；`store_sales` 复合主键及 `unique_keys`（C06 可表达）；四条单列关系（C10 可表达）；时间维度、数据集和模型指标、累计/排名/逐月差额窗口（C18/C08 可表达）；`SALESFORCE` 嵌套对象和 `DBT` 配置（C22 载体可表达，具体行为需私有扩展）。 |

后续构造反例应保留以下区别：用 `core-spec/spec.md` 的 `order_lines_to_products` 复合关系检查同序配对，用 §4 的单侧换位检查身份差异；用 `core-spec/spec.md` 的 Extended Metadata 示例验证显示名与默认粒度，15 份数据文档中时间标记主要由 `renamed_fields.yaml` 和 TPC-DS 示例佐证；用 `extensions/nonportable_extensions.md` 的标量示例设计保真验证，TPC-DS 示例只证明嵌套 vendor 载荷可携带。

## 验证边界

在锁定提交的只读归档副本中，用上游 `validation/validate.py` 分别以核心、本体、映射 schema 验证，结果为 **7/7 核心模型、5/5 本体、3/3 独立映射通过**。三份独立映射的部分 `WHERE` 表达式产生 10 条 SQL 解析警告，验证器跳过这些表达式的字段引用检查。C16 覆盖标准映射结构，C31 记录示例过滤后缀的互操作缺口。通过结果只覆盖验证器实际执行的检查。

T2 用脱敏真实仓核对复杂 JOIN、历史例外、复合键与多口径。T8 用上述 15 份数据文档做读取验证并覆盖扩展载荷保真。本文的表达力结论来自锁定版上游材料，本项目适配器与实际查询结果仍需后续验证。
