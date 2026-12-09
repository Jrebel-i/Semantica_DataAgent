# 本体图视图与 L0a 挪位（spec #683 追加批）

> 状态：草稿 v1（2026-12-09）。来源：维护者要求「Ossie 不直接显示文件，渲染成图；L0a 表/字段挪到本体组下；本体语义层用图结构化显示」。三项此前未进入 `semantic-ontology-refactor-frontend-ux.md` 与 T17b（#701），本稿补齐。

## 1. 已定决策（维护者 2026-12-09 确认「按推荐」）

| # | 决策 | 说明 |
|---|---|---|
| D1 | L0a **只改显示位置，不改可写性归属** | 本体组新增「表与字段」一级，作为本体图底层节点，标注「物理事实 · 来自拉取器 · 只读」；写入、拉取历史、快照差异仍在数据源区（§3.1「物理属性只能来自 L0a」不变） |
| D2 | 图以**表为主节点**，字段默认折叠、按需展开 | 1,816 表 / 4.65 万字段不得一次全展开 |
| D3 | Ossie 与本体**复用同一个图组件** | Ossie 图只显示 L0a 物理结构 + L0b 推断关联；原文降级为次级入口「查看源文件」 |
| D4 | 追加批 3 张票，按标准流程推进 | 子 agent 用 GLM / DeepSeek（维护者 2026-12-09 指定） |

## 2. 现状（2026-12-09 核对）

- 知识页树三组并列：`group:docs` / `group:tables` / `group:concepts`（`web/src/knowledge/buildTree.tsx:183-265`），表与字段单独成组。
- Ossie：源文件页文件树 + `<pre>` 原文（`web/src/SourcePage.tsx:813-885`），另有 YAML/JSON 导出下载。
- 本体对象详情：属性表 + Markdown（`web/src/app/ModelObjectDetail.tsx:215-290`），无图。
- 图能力：`@xyflow/react` 12.10.1 已在 `ColumnLineage.tsx`、`TaskLineage.tsx` 使用。
- 后端图接口：仅以单表为中心的 `/api/v1/table-lineage`、`/api/v1/column-lineage`（`task_api.py:130-170`），按 `generation` 隔离、`knowledge.read` 鉴权；**无本体整体节点-边接口**。

## 3. 图模型

**节点**

| kind | 来源标签 | 层 | 默认 |
|---|---|---|---|
| `table` | `SDATable` | L0a | 显示 |
| `field` | `SDAField` | L0a | 折叠在表内，点开展开 |
| `concept` | `SDAConcept` | L1/L2 | 显示 |
| `metric` | `SDAMetricDefinition` | L1/L2 | 显示 |

**边**

| kind | 来源关系 | 含义 |
|---|---|---|
| `has_field` | `HAS_FIELD` | 表 → 字段（仅展开时） |
| `maps_to` | `MAPS_TO` | 概念 → 表/字段 |
| `depends_on` | `DEPENDS_ON`（指标→字段）、`HAS_METRIC`（概念→指标） | 指标依赖 |
| `lineage` | `PRODUCES` / `READS`（经任务折叠为表→表） | 血缘 |
| `join` | `RELATES_TO`（L0b 推断关联） | 带方向与基数；被 L1 suppress 的画虚线并标注 |

每个节点和边带 `ref`、`layer`（L0a/L0b/L1/L2）、`status`（active/stale/retired/conflicted），点击进现有检查器。

## 4. 后端接口（票 G1）

`GET /api/v1/ontology-graph`

- 参数：`focus`（ref，可空）、`depth`（1–3，默认 1）、`kinds`（节点类型过滤）、`expand`（需展开字段的表 ref 列表）、`limit`（默认 200，上限 500）
- 无 `focus` 时返回概览：按度数取前 `limit` 个表 + 全部概念/指标中与之相连者
- 返回：`{ generation, nodes[], edges[], truncated: bool, total_nodes, hidden_edges, focus_found }`。`total_nodes` 是 kind/focus/limit 过滤前的全量节点数；`hidden_edges` 统计只有一个端点在返回节点里的边；`truncated` 在节点超过 `limit`、单表字段超过 300、或 `hidden_edges > 0` 时为 true；前端提示「仅显示前 N 个」。`focus` 未命中时返回空图且 `focus_found=false`，`depth` 只在有 `focus` 时生效
- 约束：所有 Cypher 带 `generation`（`test_graph_query_generation_guard` 覆盖）；`knowledge.read`；声明进权限清单；OpenAPI 快照同步

## 5. 前端（票 G2、G3）

**G2 本体组重组 + L0a 挪位**

- 本体区二级目录改为：表与字段（L0a，只读标注） / 概念 / 指标 / 覆盖 / 知识
- 「表与字段」复用现有表列表与表详情，写动作按钮不出现，给「去数据源区提异议」出口
- 知识页 `group:tables` 移入本体组；文档组不动

**G3 通用图组件 `OntologyGraph`**

- 基于 `@xyflow/react`，抽取 `ColumnLineage`/`TaskLineage` 的节点与连线写法
- 布局：分层（概念/指标在上，表在下），不新增布局依赖；若实测分层不可读再评估 elkjs
- 接入两处：本体区「图视图」切换（列表 ⇄ 图）、数据源区 Ossie 实例页默认图视图（原文入口降为次级）
- 交互：点击节点进检查器；双击表展开字段；聚焦某节点时只拉其邻域（`focus` + `depth`）
- 状态：加载骨架、失败可重试、空图（「该代暂无本体数据，先发起构建」）、截断提示，四态不混
- 键盘：节点可 Tab 聚焦，Enter 打开检查器；`prefers-reduced-motion` 关闭平移动画

## 6. 验收

- 1,816 表合成载荷下概览图首屏 ≤ 2s、拖拽不卡；字段展开单表 ≤ 300 字段不卡
- 切换项目/代清空图状态并丢弃迟到响应
- 截断与空图、失败、权限不足四态各有呈现
- L0a 节点在本体区不出现任何写入口
- 守护测试：生成隔离守护、权限清单守护覆盖新接口

## 7. 依赖与顺序

G1 → G3；G2 可与 G1 并行。生产 `ossie/` 已清空，Ossie 图需维护者重新构建后才有数据，验收用合成载荷。
