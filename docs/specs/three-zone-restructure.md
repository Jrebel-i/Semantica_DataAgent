# 三分区导航重构设计稿

**状态**：草稿（待拆票）  
**日期**：2026-12-09  
**背景**：现有四分区（本体语义层 / 知识文档 / 数据源 / 合并视图）对用户认知负担过重；合并视图与「本体区」边界模糊；数据源区的 L0a 表/字段显示（#810）与本体区重叠。用户决策：三分区 + 底部治理，不保留合并视图作为顶级入口。

---

## 1. 目标架构

### 1.1 三个工作区

| 区 | 路由前缀 | 中文标签 | 职责 |
|----|----------|----------|------|
| A | `/documents` | 业务文档 | 查看、新增业务 md 文档；带迁移状态标记 |
| B | `/datasource` | 数据源 | DTB ossie 物理事实；实例/拉取/构建操作；物理层次图 |
| C | `/model` | 本体语义 | 迁移后的结构化语义数据；概念/指标图；概念→表映射图 |

### 1.2 导航变化

**移除**：`/effective`（合并视图）从 topRailItems 删除，不再作为独立一级入口。  
**保留**：`/chat`（对话）不变。  
**底部**：inbox / projects / settings 不变。

```
topRailItems（新）：
  对话   /chat
  业务文档 /documents
  数据源  /datasource
  本体语义 /model
```

### 1.3 合并视图去向

合并视图（`KnowledgePageView` + 三组 `buildKnowledgeTree`）的**只读综合浏览**能力可以作为 C 区（`/model`）内的一个可切换视图保留，不单独占导航槽。具体形态由拆票时决策（可以是 `/model/effective` 子路由，或 C 区首页的「合并模式」开关）。

---

## 2. 各区详细设计

### 2.1 区 A：业务文档（`/documents`）

**定位**：所有业务 md 文件的查看与录入入口，包括已迁移的和未迁移的。

**内容**：
- 按分类浏览文档树（现有 `/documents` ZonePage 文档组）
- 文档 Markdown 正文渲染（`/api/v1/document`，现已实现）
- 迁移状态标记：每个文档旁显示 `DocumentView.state`（`pending / active / superseded / abandoned`）
- 新增文档上传入口（现在在数据源区；迁到此处），支持选择现有分类或输入新分类名（新分类自动在源目录 `knowledge/` 下建目录）
- 保留「阅读视图 / 源码行号」切换
- **迁移触发入口（2026-12-09 裁决）**：文档列表选中未迁移（`pending`）文档后出现「迁移到语义层」按钮。选单个文档是文档级迁移，框选/全选分类自然等价于分类级批量迁移，无需两套机制。触发后 agent 自主解析该文档的引用闭包、读取 DTB L0a 相关表/字段，LLM 处理生成对应 `SDAConcept`/`MAPS_TO`。`/migration` 独立路由降级为 A 区内嵌子页，不再单独占导航；B 区冻结快照保留用于全量重建场景。

**不包含**：
- DTB ossie 文件树（属于 B 区）
- 概念、指标等结构化对象（属于 C 区）

**现有路由**：`/documents`，`ZonePage zone="documents"` —— 保留，扩充迁移状态显示。

**与现状的差异**：
- 把上传 md 的入口从数据源区迁移到此处
- 在文档列表里加迁移状态列/标签

---

### 2.2 区 B：数据源（`/datasource`）

**定位**：DTB 拉取链路的操作台与物理事实浏览。每天可能更新，属于事实数据，不经大模型加工。

**内容**：
- 实例列表与拉取面板（`PullsPanel`，现有）
- 拉取历史、快照差异（现有）
- ossie 文件树浏览（现有 `/source?instance=...`）
- **新增：物理层次图**：`实例 → 数据库/表 → 字段` 的层次结构图，用 `@xyflow/react` 渲染，不经 Neo4j，直接从 ossie yaml 或 L0a 接口构建。图节点可展开/折叠，只读。
- L0a 表/字段**详情页**（`/datasource/tables/:db/:table`，现有路由）

**L0a 表/字段的归属**：  
#810 把 L0a 的「表与字段」列表挪到了 C 区（`/model/tables`）。在三分区架构下，这个决策需要**部分回退**：
- C 区保留「表与字段」列表（现有实现），作为「概念→表」映射的入口（映射上下文中查表）
- B 区**新增**物理层次图（独立于 C 区的映射视图），展示原始物理结构，不显示映射关系
- 两者不重复：B 区的图是拓扑浏览工具，C 区的列表是语义映射工具

**操作类入口**（写操作都在此区）：
- 发起拉取
- 冻结快照
- 构建（`BuildPage`）
- 发现面板（`DiscoveryPanel`）

---

### 2.3 区 C：本体语义（`/model`）

**定位**：业务 md 迁移后的结构化语义数据，基于 A（文档）和 B（DTB 事实）推理产出。用 UI 渲染成图，不直接按文件展示。

**二级分区**（现有 `ModelSection` 类型，保留）：

| 路由 | 标签 | 内容 |
|------|------|------|
| `/model/tables` | 表与字段 | L0a 表列表 + 列表/图切换（OntologyGraph）；图只显示有概念映射的表，弱化叶节点（字段级）|
| `/model/concepts` | 概念 | 概念列表 + 概念详情 |
| `/model/metrics` | 指标 | 指标列表（待接线） |
| `/model/overrides` | 覆盖 | 覆盖层（待接线） |
| `/model/knowledge` | 知识 | 派生文档浏览（待接线） |

**图设计（OntologyGraph 现有实现，调整范围）**：

- **概念图**（`/model/tables` 切图视图）：
  - 节点类型：`SDAConcept`（主节点）、`SDATable`（映射表，弱化显示）
  - 只显示有 `MAPS_TO` 边的表节点（即「映射表弱化叶节点」用户决策）
  - 未映射的表不出现在此图中（它们在 B 区物理图里可见）
  - 字段节点默认折叠，展开时显示有映射的字段

- **B 区物理层次图**（新增组件）：
  - 节点类型：实例 → 数据库 → 表 → 字段（纯物理层次，不含概念节点）
  - 数据来源：ossie yaml 或 `GET /api/v1/tables`（L0a 接口）
  - 不显示映射关系，不依赖 Neo4j generation 筛选

---

## 3. 路由变化汇总

| 现有路由 | 新路由 | 变化说明 |
|----------|--------|----------|
| `/effective` | 移除 | 不再作为顶级入口 |
| `/` → `/effective` | `/` → `/documents` | 默认落地页改为业务文档 |
| `/knowledge` | 重定向 → `/documents` | 历史别名 |
| `/documents` | 保留 | A 区 |
| `/datasource` | 保留 + 新增物理图 | B 区 |
| `/datasource/tables/:db/:t` | 保留 | B 区表详情 |
| `/model` | 保留 | C 区 |
| `/model/tables` | 保留，调整图过滤逻辑 | C 区表/概念图 |
| `/source` | 保留（ossie 文件树） | B 区实例深链 |

---

## 4. 组件影响范围

| 组件/文件 | 变化 |
|-----------|------|
| `web/src/App.tsx` `topRailItems` | 删除 effective 项，4→3+chat |
| `web/src/app/routes.ts` | 默认路由从 `/` → effective 改为 → documents；删 effective zone |
| `web/src/app/AppContent.tsx` | 删 effective case |
| `web/src/app/ZonePage.tsx` | A 区加迁移状态列；B 区新增物理图面板 |
| `web/src/App.tsx` `secondRailItems` | 删除 effective 的二级导航逻辑 |
| `web/src/i18n.ts` | 新增「业务文档」标签，调整 hint 文案 |
| `OntologyGraph.tsx` | 新增「只显示已映射表」过滤选项 |
| 新组件 `PhysicalHierarchyGraph.tsx` | B 区物理层次图（新建） |
| `EffectivePage.tsx` | 保留但降级为内嵌组件（供 C 区可选复用） |

---

## 5. 已裁决事项（2026-12-09）

1. **合并视图去向**：作为 C 区子路由 `/model/effective`，可独立分享链接。✅
2. **A 区新增文档**：支持新增 — 需新增上传 md 文档到源目录的前端入口与后端接口。✅
3. **B 区物理图数据来源**：后端 `/api/v1/tables` L0a 接口（已有），避免前端解析 yaml。✅
4. **`/model/knowledge`（知识子区）**：本轮去掉，不保留占位。✅

---

## 6. 拆票（已裁决）

依赖顺序：T1 → T2/T5 可并行 → T3/T4 可并行（T3 依赖 T1）→ T6

| 票 | 标题 | 范围 | 依赖 |
|----|------|------|------|
| T1 | 导航瘦身：删 effective 顶级入口，默认路由改 /documents | 前端，App.tsx/routes.ts/AppContent.tsx | 无 |
| T2 | A 区：/documents 文档列表加迁移状态标记 | 前端 ZonePage + 可能后端接口扩展 | T1 |
| T3 | A 区：新增上传 md 文档入口与后端接口 | 前端上传组件 + 后端写入源目录接口 | T1 |
| T4 | B 区：新建物理层次图组件（实例→数据库→表→字段） | 前端新建 PhysicalHierarchyGraph，接 /api/v1/tables | T1 |
| T5 | C 区：OntologyGraph 只显示已映射表（MAPS_TO 过滤） | 前端 OntologyGraph.tsx | T1 |
| T6 | C 区：合并视图降级为 /model/effective 子路由 | 前端 AppContent/routes/ZonePage，EffectivePage 复用 | T1 |
| T7a | A 区：文档级迁移后端接口（闭包解析 + L0a 查询 + LLM 编排） | 后端新接口，写 candidate 代 | T1 |
| T7b | A 区：文档级迁移前端（多选 + 操作栏 + 进度轮询） | 前端，依赖 T7a 接口稳定 | T7a |

T1 可立即派发；T2/T3/T4/T5/T6 均依赖 T1，互不依赖可并行（ZonePage.tsx 热点，T2/T4/T6 同时改需划区域）；T7a 依赖 T1，T7b 依赖 T7a。

---

## 8. 勘察补充（工作流核实后追加）

- **`refs.ts` 只定义三个引用分区**（`RefZone = "datasource" | "documents" | "model"`，`web/src/refs.ts:8`），合并视图不在引用系统内——移除 `/effective` 顶级入口不会破坏引用跳转，field 引用本来就重定向到 `/model/tables/…`（`EffectivePage.tsx:27-34`）。
- **默认落地页**：现在 `/` 与旧 `/knowledge` 都解析到 effective（`routes.ts:45,52-56`），改造需把 `/` 改指 `/documents`，`/knowledge` 重定向到 `/documents`。
- **document 型项目的降级逻辑要保留**：document 项目下 model/datasource 区显示不可用、rail 入口置灰（`ZonePage.tsx:526-535`、`App.tsx:573-575`）；改造后此逻辑仅剩 model 区（B、C 区对 document 项目同样不可用）。
- **合并视图二级导航只有一项**（`App.tsx:673-687`），降级为 C 区子路由时只需删这段专用逻辑。
- **合并视图与本体区共享底层件**（InspectorPanel、ModelObjectDetail、Markdown、TableScroll），降级不需要动这些组件。

### 设计方案交叉修正（wf_d82fea29-403 设计阶段，2026-12-09）

- **T5（#836）改为后端过滤**：`ontology_graph.py._load_overview_nodes` 有 LIMIT，前端过滤会让未映射表占满 LIMIT、被映射表被挤出。必须后端 Cypher 加 `WHERE EXISTS { MAPS_TO }` **先过滤后排序再 LIMIT**；缺省行为不变。附处理：mapped=only 时概念→字段边成为 hidden_edges 应丢弃；total_nodes 口径注明。
- **T4（#835）改为新建聚合接口**：`/api/v1/tables` 不暴露 `source_files`（实例维度只在 SDATable 属性里），新建 `GET /api/v1/datasource-graph`（实例→数据库→表，字段展开走现有表详情接口）；B 区有实例时现有 OntologyGraph kinds=table 语义图由物理层级图取代。
- **T2（#833）状态判定**：优先级 lifecycle=retired → 已废弃；coexistence 存在 → 已迁移；其余按 DocumentView.state（KnowledgePageView.tsx:671-683 实况）。
- MAPS_TO 只从 SDAConcept 出发指向 SDATable/SDAField（concept_stage.py:361-369）；HAS_FIELD 关系存在（knowledge.py:2537/3325/3361）。
- Cypher 结构改动须真实 Neo4j 验证 + 真实规模（1,816 表）测 EXISTS 性能（code-standards 现行规则）。

## 7. 源码依据

- `web/src/App.tsx:600–638` — `topRailItems` 现有 5 项定义
- `web/src/app/routes.ts:44–110` — ROUTES 表与 `zoneOf()`
- `web/src/app/ZonePage.tsx:31` — `ZoneId` 类型
- `web/src/app/ZonePage.tsx:847–881` — tableBrowser / OntologyGraph 切换
- `web/src/app/EffectivePage.tsx:55–62` — readOnly 传递
- `web/src/knowledge/buildTree.tsx:185–265` — 合并视图三组树
- `web/src/i18n.ts:70–77` — 分区标签与 hint
- `backend/src/semantica_dataagent/source_directory.py:986` — `ossie/<instance_id>/` 路径
- `backend/src/semantica_dataagent/plugins.py:16` — `OSSIE_MODEL_ROOT`
- `docs/architecture.md:236–240` — 源目录与 ossie 位置文档
