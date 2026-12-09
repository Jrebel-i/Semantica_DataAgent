# Semantica DataAgent

Semantica DataAgent 是面向数据团队的数仓问答系统。业务同学用自然语言问「上周支付销售额多少」「退款怎么扣」，它找到该用的表、字段和口径，给出带出处的解释，或者生成经过校验、由提问者确认后才执行的 SQL。数据工程师也可以通过 MCP，在 Claude Code、Codex 等 AI 客户端里使用同一份知识。

它的核心不是「把文档丢给大模型」，而是把数仓元数据、业务口径和使用经验**沉淀成可校验、可追溯、可回滚的结构化知识**，并让知识在使用中持续演化。

[整体架构](#整体架构) · [知识从哪里来](#知识从哪里来) · [知识怎么存储](#知识怎么存储) · [知识怎么处理](#知识怎么处理) · [知识怎么召回](#知识怎么召回) · [为什么用结构化知识而不是文档](#为什么用结构化知识而不是文档) · [智能沉淀与自动演化](#智能沉淀与自动演化) · [用户系统与权限](#用户系统与权限) · [部署与启动](#部署与启动) · [扩展与开发](#扩展与开发)

## 它解决什么问题

> 一笔订单周日下单，周一支付。这笔销售额算在哪一周？

答案取决于口径：**下单销售额**按下单日、未支付也计入；**支付销售额**按支付日、只计成功支付。现实里，这类口径散落在 wiki、群聊和某位同事的脑子里，同一个指标常有好几份互相矛盾的说法；数仓表结构一变，旧文档悄悄失效也没人知道。

DataAgent 的设计目标：

1. **每个口径只有一个权威版本**：能说清它来自哪里、谁确认过、什么时候改过。
2. **回答必须有依据**：引用的定义、表和字段都能点开核对；取数前先给出查询计划，由提问者确认。
3. **知识会自己变好，但不会悄悄变坏**：纠错、对话回顾、历史查询都会产生改进建议，按风险分级生效，所有改动可追溯、可回滚。

## 整体架构

```mermaid
flowchart LR
    subgraph IN["知识来源"]
        P["数仓元数据拉取器<br/>表 / 字段 / 任务 SQL / 维度值"]
        F["标准 JSON / Ossie 文件"]
        M["业务 Markdown 文档"]
        E["演化来源<br/>纠错 / 对话回顾 / 历史查询"]
    end

    subgraph SRC["源目录（Git，唯一权威）"]
        G["ossie/ · pulls/ 物理事实<br/>model/ 本体语义层<br/>knowledge/ 业务文档"]
    end

    subgraph BUILD["构建"]
        A["源适配器 → 规范数据模型"]
        O["叠加修正 / 实体哈希"]
        S["分阶段写入<br/>表 → 维度 → 文档 → 概念指标 → 任务血缘"]
    end

    subgraph STORE["检索存储（按知识代隔离）"]
        N["Neo4j<br/>图谱 + 全文索引"]
        V["Milvus<br/>语义向量"]
    end

    subgraph SERVE["服务"]
        R["融合检索 / SQL 校验 / 计划门禁"]
        MCP["MCP 端点 /mcp/"]
        W["Web 工作台 + 在线 Agent 沙箱"]
        C["外部 AI 客户端"]
    end

    P --> G
    F --> G
    M --> G
    E -- "纠错提案（审批或分级自动生效）" --> G
    G --> A --> O --> S
    S --> N
    S --> V
    N --> R
    V --> R
    R --> MCP
    MCP --> W
    MCP --> C
    W -. "问答轨迹 / 纠错 / 缺口" .-> E
```

一句话概括：**所有知识先落到 Git 源目录，构建把它编译成一代只读的检索数据（Neo4j + Milvus），Agent 只通过 MCP 工具读取当前代并受校验门禁约束；任何改进都以「纠错提案」的形式回写源目录，再触发构建。**

| 组成 | 技术 | 职责 |
| --- | --- | --- |
| 后端 | Python 3.12、FastAPI、SQLAlchemy/Alembic、sqlglot | REST API、MCP 服务、构建流水线、检索、SQL 校验与执行、调度 |
| 前端 | React 19、antd 6、Vite | 工作台：问答、知识浏览、构建、审批、迁移、平台设置 |
| 在线 Agent | pi / Claude Code / Codex（runner 插件） | 每轮对话在隔离沙箱（Docker 或 K8s Pod）中运行，只能通过 MCP 访问知识 |
| 知识存储 | Git、Neo4j 5、Milvus 2.5+、Embedding/Rerank 服务 | 见[知识怎么存储](#知识怎么存储) |
| 应用数据 | SQLite（WAL） | 项目、用户、会话、提案、构建、代指针、审计等状态 |

## 知识从哪里来

知识按**项目**组织。项目之间互不可见、互不检索。项目分两种：**数仓型项目**支持表、字段、血缘、维度值、SQL 校验与取数；**文档型项目**只做文档检索、阅读和澄清。

### 四类来源

| 来源 | 内容 | 怎么进入源目录 |
| --- | --- | --- |
| **数仓元数据拉取** | 库表、字段、类型、分区、任务 SQL、上下游依赖、维度表码值 | 拉取器插件按项目配置定时或手动拉取，写入 `ossie/<实例>/` 与 `pulls/<实例>/` 并提交 Git。内置 DTB AI Gateway 拉取器 |
| **标准元数据文件** | 表、字段、任务、血缘、外键、维度值的 JSON/CSV/XLSX，或 Apache Ossie 语义模型 | 上传或直接放入源目录，格式见 [schemas/README.md](schemas/README.md) |
| **业务文档** | 指标口径说明、业务规则、FAQ、操作指南（Markdown） | 上传到 `knowledge/<知识类>/`。在数仓型项目中它是**迁移输入**，见[为什么用结构化知识而不是文档](#为什么用结构化知识而不是文档) |
| **演化来源** | 用户纠错、知识缺口、对话回顾、历史查询挖掘、上传文档抽取 | 一律生成**纠错提案**，经校验和分级审批后写回源目录，见[智能沉淀与自动演化](#智能沉淀与自动演化) |

> [!NOTE]
> 进入知识库的真实数据**只有维度表码值**（用于把「华东区」映射到字段取值）。业务事实表的数据行永远不会落盘；数据探活只保留重合率等聚合统计。

### 源目录：唯一权威来源

每个项目有一个**位于应用仓库之外的 Git 仓库**作为源目录。上传、拉取、纠错的每一次写入都是一次以操作人为作者的 Git 提交；Neo4j 与 Milvus 中的一切都能从它重建。

```text
<source>/
├── ossie/<instance>/*.yaml          # L0 物理事实：拉取器独占写入（Ossie 格式）
├── pulls/<instance>/                # 同一拉取实例的任务 SQL、维度码表
├── model/                           # 本体语义层：按聚合根分文件，schemas/v2/model 校验
│   ├── datasets/<db>/<table>.yaml   #   一张表连同字段的业务语义
│   ├── metrics/<cat>/<name>.yaml    #   一个指标连同它的口径变体
│   ├── concepts/<domain>.yaml       #   业务概念、同义词、到表/字段的映射
│   ├── knowledge/<cat>/<topic>.yaml #   规则 / 例外 / 示例
│   ├── overrides/<id>.yaml          #   修正覆盖：说明、同义词、约束、外键、已审定指标
│   └── revisions/                   #   不可变修订链，回滚 = 追加新修订
├── knowledge/<category>/**.md       # 业务 Markdown（每个一级目录是一个知识类）
└── tables.json / fields.json / ...  # 可选：扁平格式的标准元数据（samples/demo 使用此格式）
```

### 拉取流程

```mermaid
flowchart LR
    A["拉取器插件 pull()"] --> B{"熔断检查<br/>表数为 0 或骤降超阈值"}
    B -- 触发 --> X["标记 blocked，不落盘"]
    B -- 通过 --> C["原子写入 ossie/ + pulls/<br/>提交 Git（无变化则跳过）"]
    C --> D["登记变更影响分析<br/>受影响指标先标 pending_analysis"]
    D --> E["入队构建<br/>有成功全量则增量，否则全量"]
```

DTB 拉取器通过只读 SQL 读取元数据表、任务版本和维度表，再确定性地转换成 Ossie 模型：用 sqlglot 从任务 SQL 推断主键、JOIN 关系与方向，低基数维度值内联进字段说明，完整码表单独保存供精确查码。单张维表拉取失败时沿用上次快照。

## 知识怎么存储

### 三个区，一个合并视图

每一条事实只有一个「可以改它的地方」，避免同一件事在两处各说各的。

| 区 | 目录 | 放什么 | 谁能写 |
| --- | --- | --- | --- |
| **数据源** | `ossie/`、`pulls/` | 从数仓拉取的物理事实，以及算法推断的主外键、JOIN、血缘 | 只有拉取器。人和模型不能直接改写，有异议通过覆盖修正 |
| **本体语义层** | `model/` | 概念、同义词、指标与口径变体、表关系、使用约束、业务规则 | 审批流或分级自动生效通道，每次修改产生新修订 |
| **知识文档** | `knowledge/` | 业务方写的 Markdown | 业务维护者；已接管的知识类不再接受文档写入 |

另有只读的**合并视图**，展示三区叠加后「当前真正生效的知识」。点开任意一个值，可以看到候选值有哪些、哪个被采纳、为什么。

合并按**属性级来源**裁决：物理属性（类型、分区、列）只能来自数据源；描述性属性（说明、显示名、同义词、使用约束）按 `人类权威 L1 > 模型推导 L2 > 拉取事实 L0` 择优，每个属性记录 `origin` 与 `verified`。

### 存储分工

| 存储 | 存什么 | 说明 |
| --- | --- | --- |
| **Git 源目录** | 全部知识原文：拉取产物、本体语义层 YAML、业务文档 | 唯一权威。纠错、回滚都是新提交，不改写历史 |
| **Neo4j** | 表、字段、任务、血缘、概念、指标、文档段落、维度值组成的图谱，以及 CJK 全文索引 | 所有节点带 `generation` 属性，按知识代隔离 |
| **Milvus** | 表/字段/指标/概念/任务描述与文档段落的语义向量 | 每个知识代一个集合 `sda_<代名>`，向量带 scope、category 等元数据用于过滤 |
| **SQLite** | 项目配置、用户与权限、会话、纠错提案、构建记录、代指针、迁移状态、查询审计 | 不存知识内容；另有独立的 Embedding 缓存库 |

Neo4j 中的主要节点与关系：

```text
(SDATable)-[:HAS_FIELD]->(SDAField)-[:HAS_VALUE]->(SDADimensionValue)
(SDATable)-[:RELATES_TO {cardinality}]->(SDATable)          外键关系
(SDATask)-[:READS|PRODUCES]->(SDATable)                     任务血缘；字段级 FIELD_DEPENDS_ON
(SDAConcept)-[:MAPS_TO]->(SDATable|SDAField)                概念到物理对象的映射
(SDAConcept)-[:HAS_METRIC]->(SDAMetricDefinition)-[:DEPENDS_ON {role}]->(SDAField)
(SDADocument)-[:HAS_SECTION|HAS_CHUNK]->(SDASection|SDAChunk)
```

### 知识代

每次构建都产出一整套新的检索数据，称为一个**知识代**。系统用一个指针记录当前对外服务的代：

- 生产问答只读指针代，构建期间不停服；切换和回滚只是移动指针，默认保留最近 2 代。
- 每次请求从头到尾只读一个显式选定的代，检索、表描述、SQL 校验、证据签发看到的都是同一份知识。
- 已接管文档的项目里，新构建先登记为**候选代**，通过准入检查、维护者确认后才上线，工作台显示「已构建，待上线」。

## 知识怎么处理

### 构建流水线

```mermaid
flowchart TD
    A["读取源目录（一致性读锁）"] --> B["源适配器解析<br/>canonical · markdown · ossie"]
    B --> C["规范数据模型<br/>表 / 字段 / 任务 / 血缘 / 外键 / 维度值 / 文档 / 概念 / 指标"]
    C --> D["叠加修正覆盖层<br/>失效目标软跳过并告警"]
    D --> E["计算实体哈希<br/>决定增量或回退全量"]
    E --> F["写入新知识代"]
    F --> F1["表与字段"] --> F2["维度值"] --> F3["文档：切节、切块、挂表"] --> F4["概念与指标依赖边"] --> F5["任务解析：表级与字段级血缘"]
    F5 --> G["关系对账与校验<br/>重复 ID、悬空引用直接失败"]
    G --> H{"项目已接管文档？"}
    H -- 否 --> I["发布即上线"]
    H -- 是 --> J["登记候选代，等待准入与确认"]
```

几个关键处理：

- **规范数据模型**：所有来源先被转换成统一形态，构建只认这一种形态。新增数据来源只需写一个源适配器。
- **任务解析**：用 sqlglot 解析 SQL、Hive、Spark、Doris 及 DTB shell 任务，展开临时视图，得到表级上游依赖和字段级血缘。解析失败只降级，不中断构建。
- **派生文档**：结构化规则、Ossie 计算字段和指标表达式会渲染成 `generated=true` 的只读文档参与检索，避免把计算列当物理列写进 SQL。
- **文档切分**：Markdown 按标题切节、按约 900 字符切块，保留行号以便引用精确定位；名为 `db.table.md` 的文档会自动挂到同名表。
- **增量与全量**：增量构建同样写出完整新代，但用实体哈希检测变化并复用 Embedding 缓存。以下情况自动回退全量：没有成功的全量、配置变化、上次全量失败、变更比例超阈值、增量失败。构建任务持久化排队：不同项目并行，同一项目串行。
- **变更影响分析**：每次拉取后对比前后两次提交，区分新增列、注释变化等静默变化，以及删列、类型不兼容、分区键变化、任务 SQL 逻辑变化等破坏性变化。受影响的指标被标为 `stale`，暂停自动取数，直到修复提案生效或维护者确认。是否停用由规则确定，模型只负责生成修复提案。

## 知识怎么召回

### 一个问题怎么被回答

```mermaid
flowchart TD
    A["在工作台或 AI 客户端提问"] --> B["get_capabilities / list_categories<br/>确定项目与可用知识类"]
    B --> C["search_knowledge 融合检索<br/>命中概念、指标、表字段、规则"]
    C --> D["read_metric / read_concept / describe_tables<br/>lookup_dim_values / get_lineage / find_join_path 补全证据"]
    D --> E{"口径或字段是否明确？"}
    E -- 不明确 --> F["request_clarification<br/>给出有依据的选项，停下等用户选"]
    F --> G
    E -- 明确 --> G["按选定口径处理"]
    G --> H["解释类：回答并附可点开的引用"]
    G --> I["取数类：生成 SQL → validate_sql"]
    I --> J["propose_query：计划门禁<br/>指标绑定 / stale / 基数与扇出检查"]
    J --> K["展示查询计划，提问者确认"]
    K --> L["execute_query：用提问者个人凭据执行<br/>返回摘要与下载"]
```

### 融合检索

`search_knowledge` 同时走五个召回通道，用加权倒数排名融合（RRF，k=60）合并：

| 通道 | 命中方式 | 权重 |
| --- | --- | --- |
| 精确 | 表名、字段名、`db.table`、指标名完全相等 | 2 |
| 别名 | 概念名或任一同义词整词相等 | 1.25 |
| 全文 | Neo4j CJK 全文索引（名称、注释、说明、表达式、段落正文） | 1 |
| 向量 | Milvus 语义相似度，按代、范围、知识类过滤 | 1 |
| 图展开 | 从前几路的种子沿 `MAPS_TO`、`HAS_FIELD` 等关系扩散 | 0.5 |

- **置信度**：精确命中，或两路以上独立通道同时命中为高；只有词法命中为中；其他为低。别名与全文算同一个词法通道。同一别名对应多个概念时封顶为中，提示调用方澄清。
- **重排**：数仓型项目开启重排后，对文档检索的前 30 条做一次模型重排；任何失败都整批回退到融合顺序。
- **歧义提示**：两份以上不同文档的段落都包含查询词时，标记「可能歧义」并列出出处。
- **证据令牌**：检索结果里的概念、指标和段落附带 HMAC 签名的短期证据令牌，绑定项目、知识代和段落；读取已被结构化接管的原文段落时必须出示令牌。

详细规则见 [docs/fusion-search.md](docs/fusion-search.md)。

### MCP 工具

Web 工作台的在线 Agent 和外部 AI 客户端使用同一个 MCP 端点 `/mcp/`，工具集按项目类型过滤：

| 类别 | 工具 | 文档型项目 |
| --- | --- | --- |
| 检索与阅读 | `search_knowledge` `list_categories` `read_category_index` `read_document` | ✓ |
| 结构化知识 | `read_concept` `read_metric` `describe_tables` `lookup_dim_values` `get_lineage` `read_task_sql` `find_join_path` | |
| SQL 与取数 | `validate_sql` `sample_table_data` `propose_query` `execute_query` | |
| 交互与反馈 | `request_clarification` `report_knowledge_gap` `propose_correction` | ✓ |
| 其他 | `get_capabilities` `ask_dataagent` | 仅 `get_capabilities` |

Agent 的标准检索流程写在 [skills/dataagent-retrieval/SKILL.md](skills/dataagent-retrieval/SKILL.md)：索引地图只用于定位、不能当证据；有歧义必须澄清并停下；最终交付的 SQL 必须是通过 `validate_sql` 的那一版；回答末尾附引用。

### SQL 校验与取数门禁

| 关卡 | 检查内容 |
| --- | --- |
| `validate_sql` | 基于当前代快照检查语法、表、字段（含歧义与近似建议）、分区约束，以及每个 JOIN 是否有依据：显式外键、字段血缘、文档中的连接条件为强证据，表级血缘、同名键为弱证据 |
| 只读约束 | 只接受单条 `SELECT` / `WITH`，拒绝 DML、DDL、`INTO` |
| 计划门禁 | 把 SQL 绑定到已发布指标，绑定不到或有多解时要求显式声明；指标为 `stale` 或待分析时拒绝；JOIN 基数未知或有扇出风险时阻断 |
| 执行前复核 | 用户确认后，在同一事务内再次检查指标版本、健康状态和项目修订号，再以 CAS 认领执行；确认超时（默认 30 分钟）需重新规划 |
| 数据权限 | 执行时使用**提问者本人**保存的数据平台凭据，DataAgent 不代持共享账号 |

## 为什么用结构化知识而不是文档

把文档切块、做向量检索再交给大模型，是最快的起步方式，DataAgent 也支持这样冷启动。但在数仓问数场景里，**文档适合人读，不适合当运行时的事实来源**：

| 问题 | 直接用文档 | 用结构化知识 |
| --- | --- | --- |
| 同一口径多处描述 | 文档、wiki、旧版本各说各的，检索到哪份算哪份 | 一个指标一个文件、一个 ID，重复 ID 或悬空引用直接构建失败 |
| 表结构变化 | 文档悄悄失效，没人知道 | 指标显式声明依赖哪些字段及其角色（计算、过滤、粒度），删列或改类型会自动标 `stale` 并暂停取数 |
| SQL 正确性 | 模型从段落里「读」口径，过滤条件、统计粒度容易漏 | 口径变体是结构化的表达式加必需过滤条件，SQL 可以绑定到具体指标版本并做机器校验 |
| JOIN 是否安全 | 无从判断 | 外键关系带基数，未知基数或有扇出风险时阻断自动取数 |
| 业务说法到字段的映射 | 依赖向量相似度碰运气 | 概念、同义词通过 `MAPS_TO` 映射到具体表字段，支持别名精确召回和图展开 |
| 「为什么是这个值」 | 只能给出相似段落 | 属性级来源与裁决记录，可以说清候选值、采纳理由和审批人 |
| 修改与回滚 | 整篇文档的文本 diff，自动修改风险大 | 按键的结构化补丁，可以按风险分级自动生效、精确回滚，不会因相邻编辑冲突 |
| 自动演化 | 模型改写文档难以校验 | 每条新增或修改都能做 schema、引用、表达式、L0 命中校验 |

因此 DataAgent 的原则是：**业务文档是迁移的输入，不是长期的知识源。** 文档里的陈述被逐条结构化进本体语义层，文档本身逐步退出检索。

### 文档迁移

迁移按知识类逐个推进，维护者在「迁移与冻结」页面操作：

1. **冻结快照**：固定一份待迁移的文档清单。
2. **逐页扫描**：系统把文档拆成一条条陈述，逐条结构化进本体语义层，经审批发布。中途失败可以从失败的那一页续做。
3. **处置剩余陈述**：结构化不了的，由维护者裁定为「已撤回」「已合并」或「不是业务语义」。裁定永久有效，判错了可以重开。
4. **接管前预览**：对比接管前后同样的问题会召回什么，确认不会挤掉原本能答对的内容。
5. **接管**：所有陈述都已表达或裁定、并通过准入检查后，维护者显式「接管」该知识类。此后该类问答只用结构化知识和由它渲染的派生文档；原始文档退出检索，有权限的维护者仍可人工浏览。

接管之后：新构建先作为候选代，确认后上线；某个已接管的知识类不再满足准入条件时，会自动退回「文档也可读」并告警，只有维护者重新接管才会恢复；维护者也可以随时「释放」一个知识类。没有接管的知识类不受影响。设计细节见 [docs/specs/document-migration-structured-only.md](docs/specs/document-migration-structured-only.md)。

## 智能沉淀与自动演化

### 演化闭环

```mermaid
flowchart LR
    subgraph SRC["触发来源"]
        A1["交互式纠错<br/>用户用自然语言描述正确规则"]
        A2["知识缺口<br/>问答中登记、管理员确认"]
        A3["对话回顾<br/>定时拉取脱敏对话"]
        A4["历史查询发现<br/>挖掘数仓查询日志"]
        A5["上传文档抽取"]
    end
    SRC --> B["检索当前知识上下文<br/>+ 大模型归纳"]
    B --> C["L1 静态校验<br/>schema / 引用 / 表达式 / 物理表列存在"]
    C --> D["去重与抑制<br/>对比已有知识、待审队列、回滚冷却池"]
    D --> E{"分级路由"}
    E -- 低风险 --> F["自动生效"]
    E -- 中风险 --> G["自动生效 + 7 天复核期"]
    E -- 高风险 --> H["人工审批"]
    F --> I["写回源目录 Git 提交"]
    G --> I
    H -- 批准 --> I
    I --> J["防抖合并后增量构建 → 新知识代"]
    J --> K["可审计、可一键回滚"]
```

五条来源最后都汇成同一种**纠错提案**，带变更目标、Git Diff 或结构化补丁、原始证据和归纳理由，走同一条校验、审批和回滚流程：

| 来源 | 怎么产生 |
| --- | --- |
| **交互式纠错** | 用户在对话里指出「这个口径过期了」，用自然语言描述正确规则，不必自己找文件。系统检索上下文、定位目标并生成修改预览 |
| **知识缺口** | Agent 在问答中发现缺失知识时登记缺口，管理员确认后可补充描述生成提案 |
| **对话回顾** | 演化运行按项目定时或手动按时间窗，从可插拔的对话追踪源（内置 Langfuse）拉取脱敏后的人机对话，只取消息、不取工具明细和查询结果。模型归纳高频口径与隐性纠偏 |
| **历史查询发现** | 知识发现运行读取数仓真实查询日志，先做字面量脱敏和模板指纹聚类，再由模型总结常用查询模式、指标口径与表使用说明，用于冷启动。可选用触发人个人凭据做受控的数据探活来验证候选外键 |
| **上传文档抽取** | 新上传的文档在构建发布后按段落抽取结构化提案 |

### 按风险分级生效

| 档位 | 范围 | 处理 |
| --- | --- | --- |
| **自动生效** | 只新增、不改动已有定义：新概念、无冲突的同义词、唯一的字段映射 | 校验通过即写入，可审计、可撤回。单批次最多自动生效 50 个概念条目，超出整体转人工 |
| **自动生效 + 复核期** | 修改已验证的定义：必须通过机器校验且不减少已有断言；改变有效行为的需通过行为评估；指标 SQL 改写需候选代回归通过 | 切代上线后进入 **7 天复核期**，期间同键写锁，有异议一键回滚 |
| **人工审批** | 业务文档、外键关系、Ossie 模型、有歧义的术语、修改推断条目、红线变更（改物理事实、放宽取数约束等）、项目冻结期间的任何变更 | 进入审批队列，展示来源、证据、理由和 Diff |

保护机制：

- **结构化回滚**：按提案写入的覆盖键在最新 YAML 上生成反向修订，不依赖整提交的 `git revert`，相邻编辑不会冲突。目标键已被后续修改，或仍有指标引用该概念时，转人工处理。
- **回滚后冷却**：被回滚的提案进入抑制池，避免模型反复提出同样的错误修改。
- **项目开关**：可以按项目关闭本体自动生效，所有提案都走人工。
- **不污染当前代**：所有改动都要构建成功并切代后才对问答生效；构建失败时旧代继续服务。
- **评测题集**：开发集与留出集独立于源目录存放，用于按需回归准确率，见 [docs/evaluation.md](docs/evaluation.md)。

## 用户系统与权限

### 登录与凭据

所有 REST 与 MCP 请求都使用 `Authorization: Bearer <token>`。系统区分以下几类凭据：

| 凭据 | 怎么获得 | 用途 |
| --- | --- | --- |
| **Web 会话** `sda_sess_…` | 钉钉扫码登录，或管理员用户名密码登录 | 浏览器访问工作台，默认 7 天有效，可登出吊销 |
| **用户长期令牌** | `init` 输出的初始管理员令牌，或管理员在「用户管理」签发 | 脚本调用 REST / MCP。Web 登录页不接受粘贴令牌 |
| **MCP 服务账号** `sda_sa_…` | 用户在「MCP 接入」页自助生成，每人同时只有一个有效 | 外部 AI 客户端连接 `/mcp/`，只能用于 MCP |
| **Agent 轮次凭据** | 每轮在线对话自动签发 | 锁定到对话、轮次和项目，轮次结束或用户停用即失效 |
| **评测凭据** | 评测入口签发 | 只读，绑定项目、知识代和工具白名单 |

**接入企业用户系统**：

- **钉钉 OAuth2**（内置）：配置 `DINGTALK_CLIENT_ID`、`DINGTALK_CLIENT_SECRET`、`DINGTALK_REDIRECT_URI` 即启用，可用 `DINGTALK_ALLOWED_CORP_IDS` 限制企业。用户首次登录按 unionId 自动建档；平台设置中可指定新用户的默认角色，但不能是管理类角色。
- **管理员密码**：未启用钉钉或需要兜底时使用。通过 `DATAAGENT_ADMIN_PASSWORD`（`init` 时）或 `semantica-dataagent set-admin-password` 设置，至少 8 位。
- **其他身份源**（OIDC、LDAP、企业微信等）：目前没有认证插件接口。`oauth_states.provider` 与 `user_sessions.auth_method` 已是通用字段，可以仿照 [auth_api.py](backend/src/semantica_dataagent/auth_api.py) 中的钉钉流程增加一个 OAuth 提供方。也可以由外部系统调用用户管理 API 创建用户并签发令牌。

### 角色与权限

权限分平台级和项目级两层，用户的有效权限 = 平台角色绑定 ∪ 目标项目角色绑定。预置角色每次启动时按代码同步：

| 角色 | 层级 | 能力 |
| --- | --- | --- |
| 平台管理员 `platform_admin` | 平台 | 全部权限：用户、角色、平台设置、项目生命周期 |
| 知识库维护者 `knowledge_maintainer` | 平台 | 基础成员权限 + 创建项目、编辑知识、构建、发布、审批纠错、确认变更影响 |
| 项目管理者 `project_manager` | 项目 | 基础成员权限 + 成员管理、项目设置、确认变更影响 |
| 平台用户 `platform_user` | 项目 | 基础成员权限：浏览项目、提问、读知识、看自己的历史、提交纠错 |

- 管理员可以创建自定义角色，并为每个角色单独配置可用的 MCP 工具白名单。
- 每次请求依次检查：是否授权 → 项目类型是否支持（不支持返回 422）→ 项目是否冻结或归档（写操作返回 409）。后台任务执行时会实时复核发起人权限；定时任务使用专用系统身份。
- 项目管理者只能委派「可委派且不超出自己权限」的角色，每个项目至少保留一个显式管理者。

### 个人凭据与数据权限

DataAgent 不代持共享的数仓账号或模型密钥，敏感操作都绑定到具体的人：

- **数据平台密钥**：用户在「个人设置」保存自己的 DTB / AI Gov Dev Key。取数、知识发现、数据探活都用**发起人本人**的密钥，数据权限由数仓平台按个人身份执行。未配置时会提示先保存。
- **模型密钥**：在线对话使用提问者本人在「个人设置」保存的大模型 Key，未配置时无法发起对话。
- **个人环境变量**：可注入自己的 Agent 会话，系统保留名不可覆盖。
- 以上密钥、提供方密钥、Langfuse 密钥等都用 `DATAAGENT_ENCRYPTION_KEY`（Fernet）加密存储。**该密钥丢失或更换后，已有密文全部无法解密，请妥善备份。**

### MCP 客户端接入

在工作台「MCP 接入」页生成个人服务账号后，页面会给出现成的配置，例如：

```bash
claude mcp add --transport http dataagent http://<后端地址>:8000/mcp/ \
  --header "Authorization: Bearer sda_sa_xxx"
```

每个 MCP 请求只服务一个项目：用查询参数 `?project=<id>` 或请求头 `X-Dataagent-Project` 指定；不指定时，能访问默认项目就用默认项目，否则只能访问一个项目时用该项目，否则报错并列出可选项目。项目不存在和无权限返回同样的「项目不存在」，不泄露项目是否存在。

## 部署与启动

### 环境要求

| 用途 | 需要准备 |
| --- | --- |
| 运行应用 | Linux 或 WSL、Git、Python 3.12、[uv](https://docs.astral.sh/uv/)、Node.js 22 或 24、pnpm 10 |
| 构建和检索知识 | Neo4j 5（Community 即可）、Milvus 2.5+、OpenAI 兼容接口的 Embedding 服务；可选 Rerank 服务 |
| 在线问答 | Docker（运行 Agent 沙箱），以及 Agent 可访问的大模型服务（Anthropic Messages / OpenAI Completions / OpenAI Responses 兼容） |
| 可选 | Langfuse（对话回顾）、数据平台执行器凭据（取数） |

### 本地启动

下面用仓库自带的电商示例 [samples/demo](samples/demo/) 构建一个数仓项目。示例问答只读文档和元数据，不需要业务数据库账号。

**1. 准备外部依赖**（已有可跳过，以下为本地开发示例）

```bash
# Neo4j
docker run -d --name sda-neo4j -p 7474:7474 -p 7687:7687 \
  -e NEO4J_AUTH=neo4j/change-me-please neo4j:5.26-community

# Milvus standalone（官方脚本）
curl -sfL https://raw.githubusercontent.com/milvus-io/milvus/master/scripts/standalone_embed.sh -o standalone_embed.sh
bash standalone_embed.sh start

# Embedding（OpenAI 兼容 /embeddings 接口，示例用 infinity + bge-m3）
docker run -d --name sda-embedding -p 7997:7997 \
  michaelf34/infinity:0.0.77-cpu v2 --model-id BAAI/bge-m3 --port 7997
```

**2. 安装依赖并准备示例源目录**

```bash
uv sync --directory backend --locked
pnpm --dir web install --frozen-lockfile
docker build -t semantica-dataagent-agent-runner:1.2.2 deploy/agent-runner

demo_source=$(mktemp -d "${TMPDIR:-/tmp}/semantica-demo.XXXXXX")
cp -R samples/demo/. "$demo_source/"
echo "$demo_source"
```

源目录必须位于本仓库之外，后续纠错也会写回那里。记下输出的路径；长期使用请选择持久目录。

**3. 初始化并启动后端**

```bash
mkdir -p data
export DATAAGENT_DB_PATH="$PWD/data/app.db"
if [ ! -f data/fernet.key ]; then
  (umask 077 && uv run --directory backend python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())' > data/fernet.key)
fi
export DATAAGENT_ENCRYPTION_KEY="$(cat data/fernet.key)"
export DATAAGENT_ADMIN_PASSWORD='change-me-please'   # Web 登录用，至少 8 位

uv run --directory backend semantica-dataagent init   # 执行数据库迁移、创建 admin，打印一次性管理员令牌
uv run --directory backend semantica-dataagent serve  # 默认监听 127.0.0.1:8000
```

`init` 只能在空库上执行一次，输出的令牌用于 API / MCP 调用，请保存。之后修改密码可执行 `semantica-dataagent set-admin-password`。`serve` 启动时会自动迁移数据库；迁移前会备份为 `<db>.bak-<时间戳>`，只保留最近 3 份。

**4. 启动前端**

```bash
pnpm --dir web dev
```

打开终端打印的地址，用用户名 `admin` 和上面设置的密码登录。开发服务器只代理 `/api` 和 `/healthz`；MCP 客户端请直接连接后端 `http://127.0.0.1:8000/mcp/`。

**5. 配置并构建知识**

1. 「平台设置」：填写 Neo4j（如 `bolt://127.0.0.1:7687`）、Milvus（如 `http://127.0.0.1:19530`）、Embedding 地址（如 `http://127.0.0.1:7997`）和模型名，源目录填上面输出的绝对路径。
2. 配置在线 Agent 的模型提供方和对话模型；在「个人设置」保存你自己的大模型 Key。
3. 选择默认数仓项目「业务数据」，启用 `canonical` 和 `markdown` 源适配器，在构建页面发起全量构建。
4. 构建成功后打开「问答」，输入 **“下单销售额和支付销售额分别按哪一天统计？请引用两份定义。”** 点击回答中的引用，对照示例里的两种口径。

### 常用环境变量

| 变量 | 说明 |
| --- | --- |
| `DATAAGENT_DB_PATH` | **必填**，SQLite 文件路径 |
| `DATAAGENT_ENCRYPTION_KEY` | **必填**，Fernet 密钥，用于加密所有密钥类配置 |
| `DATAAGENT_LISTEN` | 监听地址，默认 `127.0.0.1:8000` |
| `DATAAGENT_ADMIN_PASSWORD` | `init` / `set-admin-password` 使用的管理员密码 |
| `DATAAGENT_PUBLIC_URL` | Agent 沙箱访问 MCP 的基地址，默认从监听地址推导 |
| `DATAAGENT_STATIC_DIR` | 生产环境由后端托管前端构建产物的目录 |
| `DATAAGENT_AGENT_MODE` | 在线 Agent 运行方式：`sandbox`（默认，Docker 隔离）、`k8s`（每轮一个 Pod）、`local`（本机进程，无隔离，仅限可信调试） |
| `DATAAGENT_AGENT_ROOT` / `DATAAGENT_PROJECTS_ROOT` | Agent 工作目录 / 非默认项目源目录根路径 |
| `DATAAGENT_AGENT_CPUS` / `DATAAGENT_AGENT_MEMORY` | 每个 Agent 沙箱的资源上限，默认 2 核 / 2g |
| `DINGTALK_*` | 钉钉登录配置，见[用户系统与权限](#用户系统与权限) |
| `GATEWAY_AGENT_KEY` | 历史查询挖掘使用的数据网关密钥（可选） |

Neo4j、Milvus、Embedding、Rerank、源目录等连接信息不走环境变量，由管理员在「平台设置」中保存（对应 `PUT /api/v1/settings`），完整键列表见 [docs/code-standards.md](docs/code-standards.md)。

### 在线 Agent 沙箱

工作台里的每一轮对话都在独立沙箱中运行 pi、Claude Code 或 Codex，只能通过带轮次凭据的 MCP 访问知识：

- **Docker 模式**：容器挂在内部网络，只能经中继访问模型服务和 MCP 端点，资源受限，启动时清理孤儿容器。
- **K8s 模式**：每轮在会话命名空间创建一个 Pod，非 root、只读根文件系统、丢弃全部 capability；初始化容器设置 iptables 默认拒绝，只放行模型服务和 MCP，始终拦截内网、环回和云元数据地址。

### Kubernetes 部署

清单位于 [deploy/k8s](deploy/k8s/)，环境与运维细节见 [docs/infrastructure.md](docs/infrastructure.md)。

| 清单 | 内容 |
| --- | --- |
| `deploy/k8s/app/` | 应用镜像 Dockerfile（前端构建 + Python 运行时 + kubectl）、单副本 Deployment + 20Gi PVC + NodePort Service、会话命名空间、仅限会话命名空间的 RBAC、会话 NetworkPolicy、发布脚本 `release.sh` |
| `deploy/k8s/dev.yaml` 等 | Neo4j 5.26 Community 与 Milvus 2.5 StatefulSet |
| `deploy/k8s/embedding.yaml` / `rerank.yaml` | infinity + bge-m3 / bge-reranker-v2-m3，模型文件 SHA-256 校验通过才启动 |
| `deploy/k8s/langfuse/` | Langfuse 及其 Postgres、ClickHouse、Redis、MinIO |
| `deploy/agent-runner/` | 在线 Agent 运行镜像（pi、Claude Code、Codex） |

首次安装流程：

```bash
# 1. 创建加密密钥与 Neo4j 密码 Secret
kubectl -n semantica-dataagent create secret generic dataagent-encryption \
  --from-literal=key="$(python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())')"
# Neo4j 密码 Secret 参考 deploy/k8s/neo4j-secret.template.yaml；钉钉登录可选创建 dataagent-dingtalk Secret

# 2. 用引导 Pod 初始化数据库并保存管理员令牌，把源文件放到 /data/source
kubectl apply -f deploy/k8s/app/bootstrap.yaml
kubectl -n semantica-dataagent exec -it dataagent-bootstrap -- semantica-dataagent init
# 未启用钉钉时，还需进入 Pod 执行 semantica-dataagent set-admin-password 设置 Web 登录密码
kubectl -n semantica-dataagent delete pod dataagent-bootstrap

# 3. 部署应用
kubectl apply -k deploy/k8s/app
```

之后在「平台设置」中填写集群内的 Neo4j、Milvus、Embedding 地址和源目录 `/data/source`，配置模型提供方并触发全量构建。日常发布使用 `deploy/k8s/app/release.sh [tag]`，它会构建并推送镜像、更新清单并等待滚动完成。回滚时需先恢复迁移前的数据库备份，再切回旧镜像，因为旧代码不认识新的数据库迁移版本。

> [!IMPORTANT]
> 所有项目共享同一套 Neo4j、Milvus 和 Embedding 服务，按「项目 ID + 知识代」隔离数据。备份时需要同时保留 SQLite 数据库、加密密钥和各项目的源目录 Git 仓库。

## 扩展与开发

### 插件

所有可插拔组件都通过 Python entry point 注册，新增来源或平台无需修改核心代码：

| 扩展点 | 内置实现 | 作用 |
| --- | --- | --- |
| `semantica_dataagent.pullers` | `dtb_ai_gateway` | 从外部数据平台拉取元数据、任务、维度值 |
| `semantica_dataagent.source_adapters` | `canonical` `markdown` `ossie` | 把源目录文件解析为规范数据模型 |
| `semantica_dataagent.task_parsers` | `sql` `dtb` | 从任务中解析上游依赖与字段血缘 |
| `semantica_dataagent.executors` | `dtb_ai_gateway` | 提交、轮询、下载只读查询结果 |
| `semantica_dataagent.agent_runners` | `pi` `claude` `codex` | 在线 Agent 运行器 |
| `semantica_dataagent.trace_sources` | `langfuse` | 对话回顾的对话追踪源 |

本体语义层可以与 [Apache Ossie](docs/adr/0007-ossie-semantic-interchange.md) 双向交换：`ossie` 适配器导入已有语义模型，`semantica-dataagent export-ossie` 导出。

### 接入自己的数据

- **已有指标手册或业务规范**：按示例的 `knowledge/` 目录组织 Markdown。只做文档问答时可创建文档型项目。[示例知识目录](samples/demo/knowledge/)
- **已有数仓元数据**：整理为标准 JSON 与 Markdown 一起构建，或启用 `ossie` 适配器。[数据格式](schemas/README.md) · [本体模型格式](schemas/v2/model/README.md)
- **用文档或历史查询生成知识草稿**：在知识发现中启用对应来源。[发往外部模型的数据](docs/discovery-model-data.md)
- **需要执行查询**：为数仓项目配置查询执行器，其他数据平台通过插件接入。[插件接口](docs/plugins.md)

### 开发文档

| 如果你想…… | 从这里开始 |
| --- | --- |
| 了解术语（知识代、纠错提案、修正覆盖层……） | [术语表](GLOSSARY.md) |
| 了解本体语义层与三分区的设计 | [语义本体化方案](docs/specs/semantic-ontology-refactor.md) |
| 了解文档迁移与结构化独占检索 | [文档迁移设计](docs/specs/document-migration-structured-only.md) |
| 了解知识代、审批分级、自动应用等关键决定 | [架构决策记录](docs/adr/) |
| 了解检索排序与澄清规则 | [融合检索](docs/fusion-search.md) |
| 增加新的元数据来源或查询执行器 | [插件开发](docs/plugins.md) |
| 接入新的在线 Agent | [Runner 接入指南](docs/agents/adding-an-agent.md) |
| 衡量问答和取数质量 | [评测指南](docs/evaluation.md) |
| 部署环境与运维 | [基础设施](docs/infrastructure.md) |
| 编码规范与常见坑 | [开发规范](docs/code-standards.md) · [教训](LESSONS.md) |

常用开发命令：

```bash
uv run --directory backend pytest            # 后端测试
uv run --directory backend ruff check src tests  # 后端静态检查
pnpm --dir web test                          # 前端测试
pnpm --dir web check:types                   # 前端类型与 OpenAPI 契约检查
```

欢迎提交 Issue 或 Pull Request。反馈问答问题时，请附上能复现问题的示例文档、提问和预期依据，方便维护者区分口径、检索和 SQL 校验问题。[GitHub Issues](https://github.com/Jrebel-i/Semantica_DataAgent/issues)

## 许可证

[Apache License 2.0](LICENSE)
