# 三分区前端重构：一区一数据源（设计稿）

## 0. 一句话

把「业务文档 / DTB 数据 / 本体语义」三个区在**数据边界**上真正切开：每个区只读自己那一层，跨层只在独立的只读「合并视图」里出现；同时重做业务文档区的布局与交互，让它适合阅读和批量操作，而不是继续在 `ZonePage.tsx` 里堆内联 JSX。

## 1. 现状核查

| 断言 | 核实结果 | 证据 |
|---|---|---|
| 三区共用同一个 `ZonePage` 组件，按 `zone` 分支渲染 | 成立 | `web/src/app/AppContent.tsx:149-157`；`web/src/app/ZonePage.tsx:49` |
| 业务文档区是内联实现，没有独立组件 | 成立 | `ZonePage.tsx:1916-2470`；全文件无 `DocumentTree`/`DocumentViewer` |
| 文档阅读区被限高为 320px、12px 等宽字体 | 成立 | `web/src/workbench.css:2336-2348`（`max-height:320px; font:12px/1.65 var(--font-mono)`） |
| 文档树固定 280px、恒展开、无折叠状态 | 成立 | `workbench.css:6774`；`ZonePage.tsx:2017-2030` |
| 文档列表只有文件名与迁移标签，无日期/大小/章节数 | 成立 | `ZonePage.tsx:2085-2090`；`document_api.py:32-35`（`DocumentSummary` 仅 ref/path/coexistence） |
| 文档区文案硬编码，搜索框复用「搜索知识」 | 成立 | `ZonePage.tsx:1920,1973,2166,2176,2206`；`i18n.ts:140` |
| 数据源区的「源文件」页面列出整个源仓库 | 成立 | `SourcePage.tsx:218` 调 `/api/v1/source/files` 不带目录参数；`app.py:2777-2786` 无目录参数；`source_directory.py:751-768` 递归全量 |
| `DatasourceSummary` 自己过滤了 `ossie/`、`pulls/`，但「浏览源文件」链接指向全仓库浏览器 | 成立 | `DatasourceSummary.tsx:61`；`:114-116` |
| 本体语义区的图默认包含 DTB 表节点 | 成立 | `ontology_graph.py:56,88-90`（`DEFAULT_KINDS=('table','concept','metric')`）；`:196-200`（`UNION ALL MATCH (n:SDATable)`） |
| 本体语义区的表列表直接调 `/api/v1/tables` | 成立 | `useTablePage.ts:99`；`ZonePage.tsx:1543`（`tableBrowser(true)`） |
| 「只显示已映射表」只影响计数，不影响列表 | 成立 | `ZonePage.tsx:501-532` |
| 指标/覆盖/知识三个子页未接线 | 成立 | `ZonePage.tsx:1665-1684`（`modelSectionNotWired`） |
| 样式是单文件原生 CSS + antd，存在两套 token | 成立 | `workbench.css` 6833 行，`:1-65` 蓝色系；`web/src/theme/tokens.ts:4-15` 绿灰系；`theme/theme.css` 未被 `main.tsx` 引入 |
| 合并视图是只读的跨层视图 | 成立 | `EffectivePage.tsx:36-60`；`i18n.ts:123,310` |

## 2. 目标

1. 三个区各自只显示一层数据，默认视图里不出现其它层的目录、表或文档。
2. 业务文档区可读、可筛、可批量操作，阅读区适合长文。
3. 本体语义区只显示概念、指标、覆盖、知识；物理映射只在概念详情里作为只读引用出现。
4. 跨层的唯一入口是「合并视图」，且保持只读。
5. 三个区共用一套视觉 token 与基础组件，不再各写一套样式。

## 3. 非目标

- 不重做整体导航与工作台骨架（`primary-rail` 64px + `context-pane` 236px 保持不变）。
- 不改后端数据模型与构建流水线。
- 不引入新的设计系统或组件库；在现有 antd + 原生 CSS 上收敛。
- 不改合并视图的只读语义。
- 不做检索模式的 UI（见 `retrieval-modes-and-a-to-c.md`）。

## 4. 设计

### 4.1 信息架构

| 区 | 名称 | 数据边界 | 写操作 |
|---|---|---|---|
| A | 业务文档 | `knowledge/**/*.md` | 上传、新建分类、迁移 |
| B | **DTB 数据**（原「数据源」） | `ossie/`、`pulls/` + 表/字段/维度/拉取历史 | 触发拉取、冻结 |
| C | 本体语义 | `model/` 概念/指标/覆盖/知识 | 提案审批（治理区） |
| — | 合并视图 | A+B+C 只读叠加 | 无 |
| — | 治理区 | 迁移、裁定、构建、纠错 | 各自领域 |

导航文案同步修改：`zoneDatasource` 从「数据源」改为「DTB 数据」，提示语改为「DTB 拉取的表、字段与维度值」。

### 4.2 A 区：组件拆分与布局

**组件树**（新建 `web/src/documents/`）：

```
DocumentBrowser            // 三栏容器 + 状态编排
├── CategoryTree           // 分类树，可折叠，含计数与全选
├── DocumentList           // 当前分类下的文档列表
│   ├── DocumentFilters    // 搜索、迁移状态、排序
│   └── DocumentRow        // 复选框、路径、状态、元数据
├── DocumentReader         // 阅读区
│   ├── DocumentHeader     // 路径、状态、操作
│   ├── DocumentToc        // 由标题生成
│   └── Markdown           // 复用现有组件
└── MigrationBar           // 已选数量 + 迁移/取消
```

**布局**：分类树 240px（可折叠到 0）+ 文档列表 320px + 阅读区自适应。移除 `.documents-grid` 的 280px 写死与 10px 圆角，改用断点：≤1200px 时列表与阅读区二选一（列表点击后进入阅读），≤700px 单列。

**阅读区**：去掉 `max-height:320px` 与等宽字体；正文用正文字体、行高 1.7、最大宽度约 72 字符；标题生成 TOC，右侧或顶部固定；代码块保留等宽。

**列表字段**：路径、分类、迁移状态、更新时间、大小、章节数。前三个现有；后三个需要后端在 `DocumentSummary` 补充（见 §5）。

**交互**：

- 搜索：输入防抖 200ms，先客户端过滤，分类与文档都命中；
- 筛选：迁移状态（pending / migrated / retired）、分类；
- 排序：路径、更新时间；
- 多选：复选框 + Shift 连选，仅 pending 可选；批量迁移条固定在底部；
- 键盘：树节点上下键移动、左右键折叠/展开、Enter 打开；
- 空状态：无文档 → 上传 CTA；无匹配 → 清除搜索；无权限 → 现有 `ListState` forbidden 态。

**文案**：全部走 `i18n.ts`，删除硬编码；搜索 placeholder 改为文档专用键，不再复用 `searchKnowledge`。

### 4.3 B 区：改名与源文件 scope

1. 导航与页面标题改为「DTB 数据」。
2. `SourcePage` 请求 `/api/v1/source/files` 时固定传 `prefix=ossie/&prefix=pulls/`（可重复参数），只列这两类目录。
3. `DatasourceSummary` 的「ossie 文件」卡片不再统计 `pulls/`；「浏览源文件」链接带上同一组 prefix，指向已过滤的视图。
4. 源文件浏览器增加按实例过滤（`pulls/<instance_id>/`、`ossie/<instance_id>/`），与拉取历史对齐。
5. 表、字段、维度值、物理层次图、拉取历史保持在 B 区，不改数据源。

### 4.4 C 区：只显示本体

1. `ontology-graph` 默认 `kinds` 改为 `('concept','metric')`，`_load_overview_nodes` 不再 `UNION ALL MATCH (n:SDATable)`。
2. 移除 C 区的表列表视图（`tableBrowser(true)` 分支）；`/model/tables` 不再作为兼容入口，直接 404 或重定向到 `/model` 并提示「物理表请在 DTB 数据区查看」。
3. 物理映射改为概念详情里的只读引用：列出 `maps_to` 的目标表/字段，点进去跳转 B 区对应表。无映射的概念显示「未绑定物理对象」。
4. `include_documents` 保持默认 `false`；「显示来源文档」保留为可选开关，用于证据追溯。
5. 指标、覆盖、知识三个子页：优先接线；本期未接线的先隐藏导航项，不留空白页。接线优先级：指标 > 覆盖 > 知识。

### 4.5 样式与共享组件

- 以 `workbench.css:1-65` 的变量为准，把 `theme/tokens.ts` 的绿灰值并入，或反过来；**只保留一套**。落地时以现有测试 `workbenchStyles.test.ts` 与 `typography.test.ts` 的断言为准，避免重构挂测试。
- 新增最小共享组件：`PageHeader`、`SearchInput`、`EmptyState`、`StatusTag`、`SplitPane`。不建完整组件库。
- 空状态统一：废弃两套实现，统一用 `ListState` 的 Empty 分支或 `.empty-state`，二选一。

## 5. 接口契约

```
GET /api/v1/source/files?project=<p>&prefix=ossie/&prefix=pulls/
  -> ["ossie/...", "pulls/..."]        # prefix 可重复；缺省保持现状（全量）

GET /api/v1/ontology-graph?project=<p>&kinds=concept,metric&include_tables=false
  -> 默认不含 SDATable；include_tables=true 时才并入（供合并视图/调试）

GET /api/v1/categories?project=<p>
  DocumentSummary 增加：size_bytes, updated_at, section_count
```

- `prefix` 与 `include_tables` 都是可选参数，缺省行为保持现状，避免一次性打断其它调用方。
- `DocumentSummary` 新字段由 `document_api.list_categories` 补充；旧字段不变。

## 6. 拆票

| 票 | 范围 | 依赖 | 验收 |
|---|---|---|---|
| F1 | 三区数据边界（后端）：`source/files` prefix、`ontology-graph` 默认去表、C 区移除表列表 | 无 | B 区源文件不含 `knowledge/`；C 区图与列表都不含 DTB 表 |
| F2 | 改名与文案：数据源→DTB 数据，A 区文案 i18n 化 | 无 | 中英文案完整；无硬编码中文 |
| F3 | A 区组件拆分与三栏布局 | F2 | `documents/` 组件独立；`ZonePage` 不再内联文档 JSX |
| F4 | A 区检索/筛选/排序/多选/键盘/元数据（含后端 `DocumentSummary` 扩展） | F3 | 搜索防抖；状态筛选；Shift 连选；元数据展示 |
| F5 | 阅读区修复与 token 统一 | F3 | 正文可长文阅读；三区圆角/字体一致；样式测试通过 |
| F6 | C 区未接线页面：指标/覆盖/知识接线或隐藏 | 无 | 导航无空白页；已接线页面有数据源 |

F1/F2/F6 可并行；F3 依赖 F2；F4/F5 依赖 F3。

## 7. 验收项

1. **B 区边界**：打开 `/source`，文件树只出现 `ossie/` 与 `pulls/`，不出现 `knowledge/`、`model/`。
2. **C 区边界**：打开 `/model`，图里只有概念与指标节点；无表节点；导航无「表」项。
3. **A 区边界**：打开 `/documents`，只出现 `knowledge/` 下文档；不出现 `ossie/` 或 `pulls/` 文件。
4. **阅读体验**：打开一篇 3000 字以上文档，正文不被压进 320px 框，无横向滚动，TOC 可跳转。
5. **批量迁移**：筛选 pending 后 Shift 连选 10 篇，底部条显示数量，提交后进入既有轮询。
6. **空状态**：空分类显示上传 CTA；搜索无结果显示清除入口。
7. **合并视图**：仍只读，仍能叠加 B 表 + 文档 + 语义条目。
8. **回归**：三区路由、深链 `/documents/<path>`、`/model?focus=` 均可用。

## 8. 风险与未决

- **组件拆分范围**：`ZonePage.tsx` 已 2474 行，A 区拆出后 B/C 仍在同文件；是否顺势拆 B/C 需要评估，避免一次改动过大。
- **未接线页面**：指标/覆盖/知识三个页面缺列表接口，隐藏是权宜；接线需要后端补 `/api/v1/metrics`、`/api/v1/overrides` 列表契约。
- **token 统一**：两套变量并存已久，替换会影响全站视觉，需逐页截图对比。
- **`DocumentSummary` 扩展**：`size_bytes/updated_at` 是否要对所有文档实时计算（大仓库下 `os.stat` 成本）需要确认；可先在列表页按需拉取。
