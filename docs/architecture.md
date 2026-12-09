# 技术架构

本文面向开发者和运维，讲清楚知识从进入系统到被召回的完整链路。不熟悉技术细节的读者请先看 [README](../README.md)。

[整体架构](#整体架构) · [技术选型与理由](#技术选型与理由) · [分层与模块](#分层与模块) · [部署拓扑](#部署拓扑) · [后台任务与故障恢复](#后台任务与故障恢复) · [代码结构](#代码结构) · [知识来源](#知识来源) · [存储](#存储) · [构建](#构建) · [召回](#召回) · [自动演化](#自动演化) · [扩展点](#扩展点)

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

所有知识先落到 Git 源目录，构建把它编译成一代只读的检索数据（Neo4j + Milvus）。Agent 只通过 MCP 工具读取当前代，并受校验门禁约束。任何改进都以「纠错提案」的形式回写源目录，再触发构建。

| 组成 | 技术 | 职责 |
| --- | --- | --- |
| 后端 | Python 3.12、FastAPI、SQLAlchemy/Alembic、sqlglot | REST API、MCP 服务、构建流水线、检索、SQL 校验与执行、调度 |
| 前端 | React 19、antd 6、Vite | 工作台：问答、知识浏览、构建、审批、迁移、平台设置 |
| 在线 Agent | pi / Claude Code / Codex（runner 插件） | 每轮对话在隔离沙箱（Docker 或 K8s Pod）中运行，只能通过 MCP 访问知识 |
| 知识存储 | Git、Neo4j 5、Milvus 2.5+、Embedding/Rerank 服务 | 见[存储](#存储) |
| 应用数据 | SQLite（WAL） | 项目、用户、会话、提案、构建、代指针、审计等状态 |

知识按**项目**隔离，项目之间互不可见、互不检索。**数仓型项目**支持表、字段、血缘、维度值、SQL 校验与取数；**文档型项目**只做文档检索、阅读和澄清。

## 技术选型与理由

| 决定 | 选择 | 理由 | 放弃的方案 | 记录 |
| --- | --- | --- | --- | --- |
| 知识正本放哪里 | 每个项目一个独立的 Git 仓库 | 天然具备版本、作者、Diff 与回滚；修正覆盖层与拉取产物分目录存放，不会被下一次拉取覆盖；检索存储可以完全重建 | 把修正存在应用数据库表里（无法统一回滚、不自包含） | [ADR-0004](adr/0004-corrections-via-approved-proposals.md)、[ADR-0009](adr/0009-git-backed-semantic-overrides-and-correction-policy.md) |
| 检索存储 | Neo4j（结构、关系、全文）+ Milvus（向量），两者只用 ID 对应 | 图谱适合表、字段、血缘、概念映射的遍历；向量库负责语义召回。不做跨库事务，任一侧失败则整次构建失败、下次重跑 | Neo4j + Fuseki + Milvus 三库并做跨库原子发布（维护与延迟负担重） | [ADR-0002](adr/0002-neo4j-plus-milvus-without-cross-store-release.md) |
| 构建不停服与回滚 | 知识代 + 单一服务指针 | Neo4j Community 只有一个库，用代标记隔离；Milvus 每代一个集合；切代和回滚只改指针。增量构建也写完整新代，避免原地修改失败后停在半更新状态 | 带 CAS 的多存储版本发布；增量原地先删后写 | [ADR-0003](adr/0003-knowledge-generations.md)、[ADR-0012](adr/0012-pluggable-pullers-and-entity-incremental-build.md) |
| 应用数据库 | SQLite（WAL）+ Alembic | 单副本部署、无需额外数据库服务；并发写入用 `BEGIN IMMEDIATE` 事务保证状态机与认领的原子性；升级前自动备份 | — | [开发规范](code-standards.md) |
| 知识接口 | 在 FastAPI 上自建 Streamable HTTP MCP | Semantica 自带的 MCP 只走 stdio、没有鉴权、连不上 Neo4j 和 Milvus，也没有表结构、SQL 校验等工具。Semantica 只作为库使用；在线 Agent 和外部客户端连同一个 MCP | 直接使用 semantica-mcp | [ADR-0001](adr/0001-own-mcp-server-over-semantica-mcp.md) |
| 在线 Agent 安全 | 每轮一个临时容器或 Pod，只放行模型网关与 MCP | Agent 像本地使用一样不限工具次数和时长，安全由隔离保证：拿不到宿主机文件、源目录和密钥 | 设置调用次数与时长预算 | [ADR-0005](adr/0005-agent-isolation-instead-of-budgets.md) |
| 数据接入 | 规范数据模型 + Python entry point 插件，参数用 JSON Schema 声明 | 核心不绑定公司业务，面向开源；前端按插件声明自动生成配置表单；每个项目可挂多个拉取实例 | 核心代码内置公司特有格式与任务解析 | [ADR-0006](adr/0006-pluggable-ingestion-for-open-source.md)、[ADR-0012](adr/0012-pluggable-pullers-and-entity-incremental-build.md) |
| 语义模型交换 | Apache Ossie 作为导入导出标准，不改变存储边界 | 与其他语义工具互通；计算字段渲染为派生文档，避免被当作物理列写进 SQL；导出不调用大模型猜测 | 引入新的语义查询引擎 | [ADR-0007](adr/0007-ossie-semantic-interchange.md) |
| 知识演化 | 五类来源统一为纠错提案；L1 静态校验 + 分级路由 + 事后复核 | 一套管线承载审批、审计与回滚；低风险新增自动生效以减少审批噪音，修改已有定义有更严格的门禁与 7 天复核 | 本地轨迹表 + 重型候选代自动合入（1,800+ 表规模下耗时过高）；一律人工审批 | [ADR-0013](adr/0013-unified-llm-knowledge-evolution-and-trace-source.md)、[ADR-0015](adr/0015-tiered-approval-and-ontology-auto-apply.md)、[ADR-0016](adr/0016-automatic-application-decision-table.md) |
| 运行时知识源 | 数仓型项目逐分类迁移到结构化知识，接管后只读结构化数据 | 同一口径只有一份、可机器校验、可精确回滚 | 文档与结构化长期并存 | [文档迁移设计](specs/document-migration-structured-only.md) |

## 分层与模块

后端是单个 FastAPI 进程，按职责分为五层。下表列出每层的主要模块（路径相对 [backend/src/semantica_dataagent](../backend/src/semantica_dataagent/)）。

```mermaid
flowchart TB
    subgraph ACCESS["接入层"]
        REST["REST API<br/>*_api.py"]
        MCPS["MCP 服务<br/>mcp_contract / mcp_project / mcp_context"]
        AUTH["认证与权限<br/>auth / permissions"]
    end
    subgraph APP["应用层"]
        CONV["对话与 Agent 编排<br/>conversation_api / session_runtime / *_runner"]
        QRY["查询与取数<br/>query_api / plan_gate / sql_validation"]
        CORR["纠错与演化<br/>corrections / evolution_* / discovery_*"]
        MIG["文档迁移<br/>migration_* / coverage / retrieval_gate"]
    end
    subgraph KNOW["知识层"]
        BLD["构建<br/>knowledge.run_build / stages / *_stage"]
        SRCH["检索<br/>knowledge 融合检索 / knowledge_fulltext / rerank_client"]
        GEN["知识代与项目上下文<br/>project_context / knowledge"]
        IMP["变更影响<br/>change_impact_*"]
    end
    subgraph INGEST["摄入层"]
        PULL["拉取<br/>pull_service / pull_instances / dtb_*"]
        ADP["源适配器<br/>canonical / markdown / ossie_source"]
        SDIR["源目录与覆盖<br/>source_directory / semantic_overrides / revisions"]
    end
    subgraph INFRA["基础设施层"]
        DB["SQLite 模型与迁移<br/>db / migrations"]
        EMB["Embedding 客户端与缓存<br/>embedding_client / embedding_cache"]
        SBX["Agent 沙箱<br/>agent_sandbox / k8s_sandbox"]
        PLG["插件加载<br/>plugins"]
    end
    ACCESS --> APP --> KNOW --> INGEST --> INFRA
```

| 层 | 职责 | 主要模块 |
| --- | --- | --- |
| **接入层** | HTTP 路由、MCP 协议、认证、权限判定、项目解析 | `app.py`（应用装配与生命周期）、`*_api.py`（20 余个 REST 路由模块）、`mcp_contract.py`、`mcp_project.py`、`auth.py`、`auth_api.py`、`permissions.py`、`project_types.py` |
| **应用层** | 面向用户的业务流程 | 对话：`conversation_api.py`、`ask_api.py`、`session_runtime.py`、`pi_runner.py` / `claude_runner.py` / `codex_runner.py`；取数：`query_api.py`、`plan_gate.py`、`sql_validation.py`、`clarification.py`；演化：`corrections.py`、`correction_draft.py`、`gaps.py`、`evolution_runner.py`、`discovery_runner.py`、`query_history_miner.py`、`fk_probing.py`、`upload_extraction.py`、`auto_apply_review.py`、`proposal_suppression.py`；迁移：`migration_*.py`、`coverage.py`、`retrieval_gate.py`、`adjudications.py`、`adoption_preview.py`；评测：`eval*.py` |
| **知识层** | 构建流水线、检索、知识代管理、变更影响 | `knowledge.py`（构建编排、融合检索、代管理）、`stages.py` 与 `table_stage.py` / `dimension_stage.py` / `document_stage.py` / `concept_stage.py` / `task_stage.py`、`relationships.py`、`knowledge_fulltext.py`、`project_context.py`、`build_queue.py`、`auto_build.py`、`change_impact_*.py`、`retrieval_attribution.py`、`provenance.py` |
| **摄入层** | 把外部来源变成源目录中的文件，再解析为规范数据模型 | `pull_service.py`、`pull_instances.py`、`dtb_ai_gateway.py`、`dtb_ossie.py`、`dtb_snapshot.py`、`canonical.py`、`markdown.py`、`ossie_source.py`、`sql_tasks.py`、`dtb_tasks.py`、`column_lineage.py`、`source_directory.py`、`semantic_overrides.py`、`revisions.py`、`source_freeze.py` |
| **基础设施层** | 持久化、外部服务客户端、沙箱、插件机制 | `db.py`、`migrations/`、`embedding_client.py`、`embedding_cache.py`、`rerank_client.py`、`agent_sandbox.py`、`k8s_sandbox.py`、`plugins.py`、`crypto.py`、`telemetry.py`、`trace_sources.py` |

## 部署拓扑

```mermaid
flowchart LR
    subgraph CLIENT["客户端"]
        BR["浏览器"]
        AIC["外部 AI 客户端"]
    end

    subgraph APPNS["应用（单副本）"]
        API["DataAgent 进程<br/>FastAPI + 静态前端 + MCP"]
        PVC[("持久卷<br/>SQLite / 源目录 Git / 会话归档")]
    end

    subgraph SESS["会话沙箱（每轮一个）"]
        AGT["Agent 容器或 Pod<br/>pi / Claude Code / Codex"]
    end

    subgraph DATA["共享检索与模型服务"]
        NEO[("Neo4j")]
        MIL[("Milvus")]
        EMB["Embedding 服务"]
        RER["Rerank 服务"]
    end

    subgraph EXT["外部服务"]
        LLM["大模型服务"]
        DTB["数据平台网关"]
        LF["Langfuse"]
        DT["钉钉开放平台"]
    end

    BR -- "HTTPS：REST / 静态页面" --> API
    AIC -- "MCP（服务账号）" --> API
    API --- PVC
    API -- "创建与回收" --> AGT
    AGT -- "MCP（轮次凭据）" --> API
    AGT -- "仅放行模型地址" --> LLM
    API --> NEO
    API --> MIL
    API --> EMB
    API --> RER
    API -- "拉取元数据 / 执行查询" --> DTB
    API -- "上报与拉取对话" --> LF
    API -- "OAuth 登录" --> DT
    API -- "纠错草稿、演化归纳" --> LLM
```

- **应用是单副本有状态服务**：SQLite、源目录 Git 仓库和会话归档都在同一个持久卷上，K8s 使用 `Recreate` 策略滚动。
- **Agent 与应用隔离**：Agent 只能访问 MCP 端点和模型服务，访问知识必须带轮次凭据，且只能访问当前项目。Docker 模式经中继容器出网，K8s 模式由 Pod 内 iptables 默认拒绝。
- **检索与模型服务共享**：所有项目共用 Neo4j、Milvus 和 Embedding，数据按「项目 ID + 知识代」隔离；Milvus 每代一个集合。
- **服务地址可运行时修改**：Neo4j、Milvus、Embedding、Rerank 的地址保存在平台设置中，不需要重启。

部署命令见 [部署与启动](deployment.md)，集群环境见 [基础设施](infrastructure.md)。

## 后台任务与故障恢复

应用启动时（`app.py` 的 `lifespan`）先执行一轮恢复，再启动常驻的后台任务。所有后台任务的状态都持久化在 SQLite 中，进程被杀后可以从断点继续。

| 后台任务 | 作用 |
| --- | --- |
| 构建队列 `build_queue` | 消费持久化的构建任务；不同项目并行、同一项目串行 |
| 防抖构建 `auto_build.pending_build_scheduler` | 上传、纠错批次到期后合并为一次构建 |
| 定时构建 `project_context.start_schedule` / `build_cron_scheduler` | 按项目配置的间隔或 Cron 触发构建 |
| 拉取调度 `instance_pull_scheduler` | 按拉取实例配置定时拉取数仓元数据 |
| 演化调度 `evolution_scheduler` | 按项目配置定时运行对话回顾 |
| 知识发现 `discovery_dispatcher` / `discovery_scheduler` | 执行与调度历史查询发现 |
| 上传抽取 `upload_extraction.run_worker` | 构建发布后从新上传的文档抽取修改建议 |
| 自动生效复核 `auto_apply_review.run_worker` | 生成自动生效修改的每日摘要、统计复核情况，并按审阅率收紧自动生效配额 |
| 会话清理 | 定期清理过期的 Web 会话 |

启动恢复项：同步预置角色；恢复项目与项目删除；清理孤儿沙箱容器与中断的对话轮次；把中断的构建标记失败并清理未发布的知识代；补完或回滚中断的提案应用与回滚（基于源目录 `.git/` 下的 journal）；把中断的演化与知识发现运行标记为未完成；恢复中断的拉取。

## 代码结构

```text
Semantica_DataAgent/
├── backend/
│   ├── src/semantica_dataagent/   # 后端全部代码，按上面的分层组织（扁平模块）
│   │   └── migrations/versions/   # Alembic 数据库迁移
│   ├── tests/                     # 后端单元、集成与 e2e 测试
│   └── pyproject.toml             # 依赖与插件 entry point 声明
├── web/
│   ├── src/                       # React 页面与组件（*Page.tsx 对应工作台各页面）
│   └── contract/openapi.json      # 后端 OpenAPI 契约，前端类型由它生成
├── schemas/                       # 源目录文件格式：v1/v2 规范数据、v2/model 本体模型、ossie
├── skills/                        # 在线 Agent 使用的检索技能说明（数仓型 / 文档型）
├── samples/demo/                  # 电商示例源目录
├── eval/                          # 示例评测题集与报告
├── deploy/                        # 应用与 Agent 镜像、K8s 清单、Langfuse
├── scripts/                       # 基础设施检查、DTB 样本、压测与验收脚本
├── tests/                         # 仓库级守护测试
└── docs/                          # 设计、ADR、规范与运维文档
```

## 知识来源

| 来源 | 内容 | 怎么进入源目录 |
| --- | --- | --- |
| **数仓元数据拉取** | 库表、字段、类型、分区、任务 SQL、上下游依赖、维度表码值 | 拉取器插件按项目配置定时或手动拉取，写入 `ossie/<实例>/` 与 `pulls/<实例>/` 并提交 Git。内置 DTB AI Gateway 拉取器 |
| **标准元数据文件** | 表、字段、任务、血缘、外键、维度值的 JSON/CSV/XLSX，或 Apache Ossie 语义模型 | 上传或直接放入源目录，格式见 [schemas/README.md](../schemas/README.md) |
| **业务文档** | 指标口径说明、业务规则、FAQ、操作指南（Markdown） | 上传到 `knowledge/<知识类>/`。在数仓型项目中它是迁移输入，见[文档迁移设计](specs/document-migration-structured-only.md) |
| **演化来源** | 用户纠错、知识缺口、对话回顾、历史查询挖掘、上传文档抽取 | 一律生成纠错提案，经校验和分级审批后写回源目录，见[自动演化](#自动演化) |

> [!NOTE]
> 进入知识库的真实数据**只有维度表码值**。业务事实表的数据行永远不会落盘；数据探活只保留重合率等聚合统计。

### 源目录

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

## 存储

### 三个区与合并视图

| 区 | 目录 | 放什么 | 谁能写 |
| --- | --- | --- | --- |
| **数据源** | `ossie/`、`pulls/` | 从数仓拉取的物理事实，以及算法推断的主外键、JOIN、血缘 | 只有拉取器。人和模型不能直接改写，有异议通过覆盖修正 |
| **本体语义层** | `model/` | 概念、同义词、指标与口径变体、表关系、使用约束、业务规则 | 审批流或分级自动生效通道，每次修改产生新修订 |
| **知识文档** | `knowledge/` | 业务方写的 Markdown | 业务维护者；已接管的知识类不再接受文档写入 |

只读的**合并视图**展示三区叠加后当前生效的知识，并能查看每个值的候选、采纳结果和理由。合并按**属性级来源**裁决：物理属性（类型、分区、列）只能来自数据源；描述性属性（说明、显示名、同义词、使用约束）按 `人类权威 L1 > 模型推导 L2 > 拉取事实 L0` 择优，每个属性记录 `origin` 与 `verified`。设计细节见[语义本体化方案](specs/semantic-ontology-refactor.md)，`model/` 下各类文件的完整示例见[本体语义数据示例](ontology-example.md)。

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
- 已接管文档的项目里，新构建先登记为**候选代**，通过准入检查、维护者确认后才上线。

见 [ADR-0003](adr/0003-knowledge-generations.md)。

## 构建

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

- **规范数据模型**：所有来源先被转换成统一形态，构建只认这一种形态。新增数据来源只需写一个源适配器。
- **任务解析**：用 sqlglot 解析 SQL、Hive、Spark、Doris 及 DTB shell 任务，展开临时视图，得到表级上游依赖和字段级血缘。解析失败只降级，不中断构建。
- **派生文档**：结构化规则、Ossie 计算字段和指标表达式会渲染成 `generated=true` 的只读文档参与检索，避免把计算列当物理列写进 SQL。
- **文档切分**：Markdown 按标题切节、按约 900 字符切块，保留行号以便引用精确定位；名为 `db.table.md` 的文档会自动挂到同名表。
- **增量与全量**：增量构建同样写出完整新代，但用实体哈希检测变化并复用 Embedding 缓存。没有成功全量、配置变化、上次全量失败、变更比例超阈值、增量失败时自动回退全量。构建任务持久化排队：不同项目并行，同一项目串行。
- **变更影响分析**：每次拉取后对比前后两次提交，区分新增列、注释变化等静默变化，以及删列、类型不兼容、分区键变化、任务 SQL 逻辑变化等破坏性变化。受影响的指标被标为 `stale`，暂停自动取数，直到修复提案生效或维护者确认。是否停用由规则确定，模型只负责生成修复提案。

## 召回

### 问答流程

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

详细规则见 [融合检索](fusion-search.md)。

### MCP 工具

Web 工作台的在线 Agent 和外部 AI 客户端使用同一个 MCP 端点 `/mcp/`，工具集按项目类型过滤：

| 类别 | 工具 | 文档型项目 |
| --- | --- | --- |
| 检索与阅读 | `search_knowledge` `list_categories` `read_category_index` `read_document` | ✓ |
| 结构化知识 | `read_concept` `read_metric` `describe_tables` `lookup_dim_values` `get_lineage` `read_task_sql` `find_join_path` | |
| SQL 与取数 | `validate_sql` `sample_table_data` `propose_query` `execute_query` | |
| 交互与反馈 | `request_clarification` `report_knowledge_gap` `propose_correction` | ✓ |
| 其他 | `get_capabilities` `ask_dataagent` | 仅 `get_capabilities` |

Agent 的标准检索流程写在 [skills/dataagent-retrieval/SKILL.md](../skills/dataagent-retrieval/SKILL.md)：索引地图只用于定位、不能当证据；有歧义必须澄清并停下；最终交付的 SQL 必须是通过 `validate_sql` 的那一版；回答末尾附引用。

### SQL 校验与取数门禁

| 关卡 | 检查内容 |
| --- | --- |
| `validate_sql` | 基于当前代快照检查语法、表、字段（含歧义与近似建议）、分区约束，以及每个 JOIN 是否有依据：显式外键、字段血缘、文档中的连接条件为强证据，表级血缘、同名键为弱证据 |
| 只读约束 | 只接受单条 `SELECT` / `WITH`，拒绝 DML、DDL、`INTO` |
| 计划门禁 | 把 SQL 绑定到已发布指标，绑定不到或有多解时要求显式声明；指标为 `stale` 或待分析时拒绝；JOIN 基数未知或有扇出风险时阻断 |
| 执行前复核 | 用户确认后，在同一事务内再次检查指标版本、健康状态和项目修订号，再以 CAS 认领执行；确认超时（默认 30 分钟）需重新规划 |
| 数据权限 | 执行时使用提问者本人保存的数据平台凭据，DataAgent 不代持共享账号 |

### 文档接管后的召回

已接管的知识类里，源 Markdown（`generated=false`）在 Neo4j 与 Milvus 两侧都被过滤，结构化规则渲染的派生文档（`generated=true`）照常参与检索。某知识类失去准入条件时自动降级为文档可读并告警，只降不升，恢复需要维护者重新接管。见[文档迁移设计](specs/document-migration-structured-only.md)。

## 自动演化

```mermaid
flowchart LR
    subgraph SRC["触发来源"]
        A1["交互式纠错"]
        A2["知识缺口"]
        A3["对话回顾"]
        A4["历史查询发现"]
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
```

| 来源 | 实现 |
| --- | --- |
| 交互式纠错 | 对话纠错抽屉或 Agent 的 `propose_correction`。系统加载检索上下文与默认模型，自动定位目标并生成 Git Diff 或结构化补丁 |
| 知识缺口 | Agent 通过 `report_knowledge_gap` 登记，管理员确认后可补充描述生成提案 |
| 对话回顾 | 演化运行按项目定时或手动按时间窗，从对话追踪源插件（内置 `langfuse`）拉取脱敏人机消息，不含工具明细与查询结果 |
| 历史查询发现 | 知识发现运行读取查询日志，字面量脱敏、模板指纹聚类后由模型归纳；可选用触发人个人凭据做受控数据探活来验证外键 |
| 上传文档抽取 | 构建发布后按段落抽取，带水位，可续跑 |

分级路由的完整规则见 [ADR-0015](adr/0015-tiered-approval-and-ontology-auto-apply.md)、[ADR-0016](adr/0016-automatic-application-decision-table.md) 与[语义本体化方案 §5](specs/semantic-ontology-refactor.md)：

- **自动生效**：非 Markdown 来源、只追加新概念 / 同义词 / 映射、L1 通过。单批次最多 50 个概念条目（`ontology_auto_apply_batch_limit`），超出整体转人工。
- **自动生效 + 复核期**：修改已验证定义，须通过机器校验且不减少已有断言；改变有效行为需行为评估；指标 SQL 改写需候选代回归通过。切代后进入 7 天复核期，同键写锁。
- **人工审批**：Markdown、外键、Ossie 模型、歧义术语、修改推断条目、红线变更、项目冻结期间的任何变更。

回滚按覆盖键在最新 YAML 上生成反向修订，不依赖整提交 `git revert`；目标键已被后续修改或仍被指标引用时返回 409 转人工。被回滚的提案进入抑制冷却池。项目可通过 `ontology_auto_apply_enabled` 关闭自动生效。

## 扩展点

所有可插拔组件通过 Python entry point 注册，新增来源或平台无需修改核心代码。接口说明见[插件开发](plugins.md)。

| 扩展点 | 内置实现 | 作用 |
| --- | --- | --- |
| `semantica_dataagent.pullers` | `dtb_ai_gateway` | 从外部数据平台拉取元数据、任务、维度值 |
| `semantica_dataagent.source_adapters` | `canonical` `markdown` `ossie` | 把源目录文件解析为规范数据模型 |
| `semantica_dataagent.task_parsers` | `sql` `dtb` | 从任务中解析上游依赖与字段血缘 |
| `semantica_dataagent.executors` | `dtb_ai_gateway` | 提交、轮询、下载只读查询结果 |
| `semantica_dataagent.agent_runners` | `pi` `claude` `codex` | 在线 Agent 运行器，见 [Runner 接入指南](agents/adding-an-agent.md) |
| `semantica_dataagent.trace_sources` | `langfuse` | 对话回顾的对话追踪源 |

本体语义层可以与 [Apache Ossie](adr/0007-ossie-semantic-interchange.md) 双向交换：`ossie` 适配器导入已有语义模型，`semantica-dataagent export-ossie` 导出。
