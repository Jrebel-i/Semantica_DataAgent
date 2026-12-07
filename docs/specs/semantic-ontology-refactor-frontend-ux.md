# 语义本体化改造 — 前端交互设计（探测产出）

> 来源：2026-12-07 只读探测 workflow（4 个独立 agent：现状盘点、痛点核对、交互设计、约束检查），未修改任何文件。
> 用途：T17b/T23/T24 及后续前端票的任务书输入；契约缺口由对应后端票承接（见第 7 节）。

## 1. 结论与信息架构


### 结论先说
三区不是把现有菜单改名，而是把「可写性归属」变成界面上第一眼可见的东西：同一条事实在三个区各有一处权威落点，第四处（合并视图）只叠加不可写。现有多数页面可以留骨架，改动集中在 `App.tsx` 的导航/路由分派、`KnowledgePage.tsx` 的树与详情、`CorrectionsPage.tsx` 的审批面板三处；新写的自有组件只有方案 §8.6 点名的三个（层脊、来源刻度、检查器），其余一律复用。

### ## 一、导航与信息架构

### 1.1 层脊取代现有 primary rail
现有主轨是 `web/src/App.tsx` 的 `topRailItems`（第 538–576 行，`PrimaryGroupId = "chat" | "knowledge" | "data" | "projects" | "settings"`），顺序是问答/知识库/数据/项目/设置，靠图标和文字区分，`workbench.css` 里 `.primary-rail` 在 1024px 以下压到 60px。新结构：

- 脊上方一格：**问答**（不属于任何层，保留为入口）。
- 脊主体（顺序按 §8.6 图示，越上越抽象）：**本体语义层** · **知识文档** · **数据源**。当前层用 2px 松绿竖条（`#2F5D50`），三层位置永不移动，切换只换竖条与内容。
- 脊下方一格：**合并视图**（灰虚线描边 + 三色细线小图标，标记为"叠加结果，不可编辑"）。
- 脊底部：治理队列（`/inbox`，带待复核徽标）、项目、设置。

连同现有 `context-pane` 中间列一起看：`App.tsx` 的 `middleGroups`（第 533–690 行）在三个区内退化为**区内二级目录**（数据源=实例树；文档=分类树；本体=datasets/metrics/concepts/knowledge/overrides 五类）。这正好对上 §8.6 的"内容区：列表 / 对象详情 / 阅读视图 / 仲裁"。

### 1.2 路由（可深链、带 project、带 rev）
| 区 | 路由 | 主内容 |
|---|---|---|
| 问答 | `/chat`、`/chat/<id>#turn-N` | 不变 |
| 合并视图 | `/effective?ref=<ref>&project=<id>` | 只读有效模型（默认落地页，接替今天的 `/knowledge`） |
| 本体语义层 | `/model`、`/model/:kind/:id?rev=` | 条目浏览、条目详情（属性/版本链/裁决/反向引用/影响面） |
| 知识文档 | `/documents`、`/documents/:category`、`/documents/:category/*docPath?rev=` | 分类、阅读视图、纠错、迁移状态 |
| 数据源 | `/datasource`、`/datasource/:instance`、`/datasource/tables/:db/:table` | 实例、拉取历史、快照差异、L0a/L0b、提异议 |
| 治理 | `/inbox`、`/migration`、`/builds`、`/search` | 复核与仲裁、迁移与冻结、构建与四边界、检索调试 |

工程约束（必须改，否则撑不住）：`App.tsx` 第 693–900 行的内容分派是约 200 行嵌套三元 + `path === "..."` 精确比较，`activeGroup`（504–528）和 `middleGroups`（533–690）各是一段 if/else。新增 10 个以上带参数的路由必须改成路由表 + 前缀匹配；`isFill`（792 行）目前只认 `/knowledge`，`page-content--fill` / `.page-fill`（`workbench.css:242/245`）要支持三区页面。`App.test.tsx` 用可访问名断言 "知识库"/"构建与数据"（如 753 行 `findByRole("link", { name: "知识库" })`），改名会连带改这批测试。

### 1.3 跨区跳转：一个解析器，不各页各写
新增 `web/src/refs.ts`：`parseRef(ref)` 拆出 `{kind, id, rev}`、`zoneOf(kind)`、`hrefFor(ref, {project, rev, from})`。跳转规则：

- `dataset/table/field` → 数据源区对象页（物理事实与推断）；同一对象在合并视图有只读叠加页，在本体层有语义条目页，三处通过"区条"互相跳。
- `metric/concept/knowledge/relationship/override` → 本体语义层条目页。
- `document` → 文档区阅读视图（`?rev=`）。
- 未知 kind、非法百分号编码 → 不跳转，降级成文本 + 复制 ref（迁移期新旧引用并存，不能把老引用判成坏引用）。

三个必须先修的坑（否则所有带 rev 的引用都会错）：
1. `web/src/paths.ts:1` 的 `isKnowledgeDetailRef` 只认 `concept|document|field|table`，新 kind 全部落到"不可跳"。
2. `web/src/tableDetail.ts:97` 的 `tablePartsFromRef` 按 `.` 切分且不剥 `@rev`，`table:db.tbl@3` 会解析出 `name = "tbl@3"`，随后详情接口 404 或被误判为目录歧义。
3. `web/src/chat/citations.ts:73` 的 `citationLabel` 把 `@rev` 当值的一部分，标签会显示 `amount@3`；`citationKey`（143 行）的去重也会因 rev 不同而重复。

反向导航（条目 → 引用它的回答）在 T18 落地前没有数据源：`Turn.citations` 现在是对回复文本的正则扫描（`web/src/chat/citations.ts:29`），且生成的契约 `web/contract/openapi.json` 里没有任何 usage/attribution 路径。此时该分区显示"未接线"，不要用当前会话列表凑数。

### ## 二、交互硬约束（"便捷性"落成可验收的条目）
1. **键盘**：列表 ↑↓ 移动、Enter 进详情、`/` 聚焦搜索、`g` 后按 1/2/3 切三区、Esc 关检查器、仲裁页 1–4 直接四选一、`y`/`n` 采纳/拒绝。
2. **一个动词一个词**：冻结/解冻、回滚到上一版、提纠错（文档）/提异议（表与推断）、采用/保留/合并/挂起。按钮文字与提示文字同词，不允许"确认提交"这种泛动词。
3. **检查器常驻，不弹窗**：来源、版本、状态、反向引用、影响面必须在右栏，不占页面跳转。现状 `web/src/chat/ContextDrawer.tsx` 已经是非模态右栏（`.chat-layout` 的第三列，`workbench.css:1116` 的 `248px | 1fr | 340–410px`），直接升级而不是新写。
4. **默认落地即有事可做**：进区就选中一个可读对象（`KnowledgePage.tsx` 的 `autoSelect` 首行行为已有），空项目时才显示空态。
5. **状态先于装饰**（§8.6 原则 1）：冻结/退役/无权限的入口一律置灰并当场写原因，不允许"点了才报错"。现有 `App.tsx` 的 `forbidden` 统一 Alert 只写"无权限访问"，三区下要改成带原因的说明 + 下一步（申请权限、切项目、等解冻）。
6. **深链可分享**：每个对象可"复制链接"，含 project 与 rev；粘上就打开同一处。注意 `App.tsx` 的 `navigateToKnowledge` 已经带 `project` 参数，新 `hrefFor` 必须继承这个约定，否则复发 #225 那类"切换项目后拿旧项目的对象去新项目请求"。
7. **四态是默认而非补丁**：列表必有 空/加载/失败/无权限，并且失败要能重试、切换作用域要清搜索词（`KnowledgeConcepts.tsx` 的 `useKnowledgeConcepts` 已经返回 `firstPageFailed`/`moreFailed`/`retryFirstPage`/`showMore`，新列表沿用同一返回形状）。
8. **视觉落地**（§8.6）：色板进 `workbench.css` 的 `:root` token 或主题层；状态用 1px 描边印章 + 文字 + 形状三编码；来源刻度全产品只此一个反复出现的符号。

两个必须先答的落地问题：
- **CJK 字体**：`web/src/fonts/plex.css` 只打了 IBM Plex Sans/Mono 的 **latin 400/600** 子集，中文现在回落 `fonts/noto-sans-sc.css`。§8.6 写"IBM Plex Sans SC"，要么补 CJK 字形，要么明确 CJK 面用 Noto Sans SC 并写进文档。阅读视图要的 `LXGW WenKai` **未随包**（`web/src/fonts/` 下没有），T17a 需加子集 + 许可证 + 更新 `fonts/README.md`。
- **深色主题冲突**：§8.6 说"暗色留待后续"，但产品现在已有深色（`App.tsx` 的 `antThemeConfig` 两支 926 行起、`workbench.css:98` 的 `:root[data-theme="dark"]`、脊底部切换按钮 1110 行）。新页面若强制浅色会与全站切换打架；若跟随，则四个状态色必须在暗底重校准。另外 `web/src/typography.test.ts` 断言 `:root` 里的 `--font-serif` 字符串，阅读字体应另起 `--font-reading`，不要塞进 `--font-serif`。

### ## 三、页面清单
见 pages 字段（15 页，逐页列关键组件与复用）。

### ## 四、方案和契约缺口（做不下去就要先开票，不要前端硬编）
1. **裁决记录无读取接口**：生成契约里没有任何 adjudication 路径，`ProposalView` 只有 `patch/original/diff/gate_report`。仲裁页的"对象级 diff（属性 × 候选 × 裁决原因）"必须由 T4 补 `GET /api/v1/adjudications?fact_ref=`（或把 `candidates[]/winners/rejected_reasons` 塞进 `ProposalView`）。
2. **冻结无接口**：契约无 freeze 路径，后端只有项目级布尔 `project_context.project_is_frozen`（`backend/src/semantica_dataagent/project_context.py:1236`，判的是 archived/deleting）。类别级三态冻结（§6）要等 T16；在它之前 `/migration` 只能做只读预览 + 置灰按钮并写明"冻结接口未就绪"。
3. **属性级 layer 缺失**：`FieldView.origin` 只有 `dtb|md|human|llm`，`TableView.origin` 是实体级。来源刻度要的三格（L0a/L0b/L1/L2）推不出来，需要 T4 增字段（或至少区分 L0a/L0b），否则刻度只能降级成两格并标"推断层未分离"。
4. **列表分页**：`/api/v1/tables` 无分页参数（只有 database/search/view/project），真实仓 1,816 表 4.65 万字段时该接口曾到 7.8MB（LESSONS 已记）；`/api/v1/corrections` 无 status 参数，`CorrectionsPage.tsx:814–825` 是全量取回前端过滤；`/api/v1/concepts` 有 page/page_size 但无状态过滤。T17b 的"1,816 表列表不卡"要么补服务端分页，要么明写虚拟列表 + 现有 `tableLimits` 窗口化（`KnowledgePage.tsx:54` 的 `TABLE_PAGE_SIZE=100`）为唯一手段。
5. **权限与角色不一致**：`/api/v1/coverage` 的门槛是 `discovery.manage`（`coverage_api.py:12`），不是"管理员角色"。迁移页的可见性必须按真实权限串（`App.tsx` 的 `hasProjectPerm`/`hasPlatformPerm`），不能按 `role === "admin"`。
6. **共用组件的选择状态只有一份**：三区 + 检查器同时要"当前选中对象"，现有 `KnowledgePage.tsx` 用 `selection/readingDocState/conceptSelection` 三个 state 加一个 `navigation` 计数器防迟到响应；扩到三区前要收敛成单一 selection（含 zone 与 project），否则会出现"列表已切、检查器还显示上一个对象"。
7. **document 型项目**：方案 §0.3 只动 warehouse。document 项目进三区时"数据源/本体语义层"应显示**不可用并说明原因**（不是空白、不是 404），文档区保持现有上传与阅读流程。

### ## 五、分批建议与既有票的对应
- T17a（主题层 + 三个自有组件）：`--paper/--face/--ink/--quiet/--line/--primary/--trusted/--inferred/--stale/--conflict` token 与 antd `ConfigProvider` 映射，`LayerSpine`、`ProvenanceTicks`、`InspectorPanel`、`StatusStamp`、`RefLink` 五件（后两件是原子的），单测用表驱动 + 正反例（含未知 kind、未知状态、rev 剥离）。
- T17b（三区页面 + 合并视图）：`App.tsx` 路由表与脊、`refs.ts`、`/effective` 以 `KnowledgePage.tsx` 为底座剥离可写动作、数据源三页、`/model` 两页。
- T21（确定性阅读视图）：`Markdown.tsx` 是纯函数但无内容哈希，需补"同版本同输出 + 哈希"，以及 `?rev=` 还原。
- T22（退役手写入口 + 分歧提示）：分歧条幅要同时出现在列表行与详情，且文档区与合并视图共用同一判定，不能各显示各的。
- T18 / T16 / T4：分别是反向导航、冻结、裁决记录的前置，未落地时对应分区显示"未接线/未就绪"并写原因，不用假数据填充。

## 2. 五条主流程

### 正向与反向导航：提问 → 引用 → 条目 → 对象 → 关联对象

- **参与者**：业务方、数据方、管理员（只读路径对全员开放）
- **步骤**：
  1. 在 /chat 提问并得到回答，回答下方 CitationList 每个 chip 显示区图标 + 状态印章（active/stale/retired/conflicted），retired 的 chip 直接写“该依据已退役”。入口：web/src/chat/CitationList.tsx、web/src/chat/citations.ts
  1. 点击 chip 不跳页，右栏检查器就地展开（改自 web/src/chat/ContextDrawer.tsx）：来源刻度（L0a/L1/L2 三点，点开证据链：doc_ref + 行区间 + evidence_token）、当前版本与 generation、状态、反向引用、影响面。转换由新 refs.ts 的 parseRef/hrefFor 完成，剥掉 @rev 后再交给 tablePartsFromRef
  1. 检查器内两个出口：“在合并视图打开”（/effective?ref=...&project=...，只读叠加，顶部三色细线写明不可编辑）与“打开条目”（/model/:kind/:id?rev=...，看版本链与裁决记录）。被引用对象若属数据源区（表/字段物理事实）则给“查看物理事实与推断”
  1. 在合并视图点某属性，展开“为什么最终是这个值”：当前生效值、候选值、被拒理由、build_id（依赖 T4 的裁决记录读取接口）
  1. 点关联对象（concept.maps_to、关系两端表、指标 dependencies、相关文档）沿同一解析器跳转，跨区时由区条标明来源区与目标区，返回时回到原选中对象
  1. 在条目页“引用它的回答”列出检索命中归因（依赖 T18），点击回到 /chat#turn-N 的那一轮
- **状态（空/加载/失败/无权限/冻结/退役/分歧/部分迁移）**：
  - 空：回答未产生 refs 时整个引用区不渲染，不留空标题
  - 加载：检查器保留上一对象内容并整体置灰 + 骨架，避免闪烁与误读
  - 失败：引用读取 404/403/超时 → “该引用不可读” + 复制 ref + 打开合并视图兜底重试
  - 无权限：项目无读权限或 document 型项目 → 引用降级为纯文本 + 复制，不出现跳转假按钮
  - 已冻结：读取不受限；检查器显示“该类别已冻结（源提交 abc1234）”并把提纠错/回滚置灰并写原因
  - 已退役：state=retired → “该依据已退役”，给“查看历史版本”（?rev=）与“查看承接条目”，历史版本只读渲染
  - 存在分歧：conflicted → 并列双栏（文档值 | 条目值 | 生效值），不默认选边，给“去仲裁”
  - 部分迁移：同一事实同时命中 document: 与条目 ref → 合并展示并显式标注“迁移中，两处不一致”（§8.5），不允许两边各显示各的
- **风险与既有坑**：
  - @rev 未剥离：web/src/tableDetail.ts:97 的 tablePartsFromRef 会把 table:db.tbl@3 解析成 name=tbl@3；web/src/chat/citations.ts:73 的 citationLabel 会显示 amount@3，citationKey 也会因 rev 不同而重复去重失败
  - web/src/paths.ts:1 的 isKnowledgeDetailRef 只认 concept|document|field|table，新 kind 全部落到“不可跳转”，跨区跳转对大多数对象失效
  - 跳转丢 project：新 hrefFor 若不带 project，会复发历史上“切换项目后用旧对象请求新项目”的 404（LESSONS 记录过同类）
  - 检查器与列表各自持有选中态（现为 KnowledgePage.tsx 的 selection/readingDocState/conceptSelection 三份），三区扩用前必须收敛为单一 selection，否则列表已切、检查器仍显示上一对象
  - 迁移期新老引用并存（document:cat/path#chunk-N），双向映射未建时不能把老引用判为失效，否则历史回答的引用整片变红

### 业务方阅读派生文档并提交纠错

- **参与者**：业务方（项目 member，是否可写由 knowledge.edit 与类别冻结态共同决定）
- **步骤**：
  1. /documents 进入文档区：分类列表显示文档数、派生/手写标记、该类别迁移状态（未开始/进行中/已冻结/结构化为权威）与未扫描文档数。分类数据沿用 /api/v1/categories（含 403 retrieval_mode_forbidden 的静默降级处理）
  1. /documents/:category 打开文档列表，逐篇显示 path、generated 标记、最后版本；点开进阅读视图
  1. 阅读视图 /documents/:category/*docPath?rev= 确定性只读渲染：16px/1.75、行宽 ≤68 字符、阅读字体单列（--font-reading），顶部给内容哈希与版本选择；可切“原文行号视图”（复用 KnowledgePage 的 raw line 分支）
  1. 发现错误 → “提纠错”打开 CorrectionDraftDrawer：LLM 起草 patch → 人工改 → 提交，给出提案 id 与去向（knowledge_doc / ossie_model / historical_ticket），并链到该提案在 /inbox 的位置
  1. 若该类别已冻结：入口置灰并写明冻结源提交与“新增修改走解冻或转为结构化条目”，不给点了才报错的路径。冻结是否成立仍由后端三原语守卫判定（§6），前端置灰只是体验
  1. 提交成功后页面内回显提案状态；状态跨页面可见靠提案列表刷新，不靠本地 state
- **状态（空/加载/失败/无权限/冻结/退役/分歧/部分迁移）**：
  - 空：该分类没有文档 → 空态给“上传文档 / 查看该类别迁移进度”两个动作，而不是空白
  - 加载：列表骨架行 + 阅读视图先出标题与路径、正文进度条，不整页白屏
  - 失败：文档读取失败给重试；上传失败保留已选文件与分类，不清空表单
  - 无权限：member 无 knowledge.edit → 阅读可，纠错按钮置灰并写明需要什么权限、找谁申请
  - 已冻结：只读 + 冻结条幅（源提交、冻结时间、可读/不可写），上传与纠错双置灰
  - 已退役：文档被判为叙述退役 → 只读 + 指向承接条目；历史版本仍可渲染
  - 存在分歧：同一事实在文档与条目不一致时，阅读视图顶部固定条幅（§8.5），列出不一致的属性并可跳到条目
  - 部分迁移：分类内部分文档已迁移 → 列表用两种标记区分，进度条分段；未迁移文档不显示假的“已结构化”
- **风险与既有坑**：
  - generated 文档不可直改，现有规则散在调用点（KnowledgePage.tsx 传给 CorrectionDraftDrawer 的 allowDirectEdit 排除了 generated/relationship/concept），新页面若另写一套就会绕过
  - 冻结只在前端置灰不构成边界：source upload、_apply_proposal、revert 三个底层原语才是守卫点，前端必须与后端 409 的文案对齐，不能自造“已冻结”提示
  - 纠正后的状态刷新：现有 proposalStatus 只在当前页提示，跨页（/inbox）需要共享刷新或主动失效，否则用户以为没提交上
  - 阅读视图的“确定性”没有前端保障：Markdown.tsx 是纯函数渲染但没有内容哈希与版本绑定，T21 前不能对外承诺“同版本同输出”

### 数据方查看表/字段语义、L0a/L0b 并提异议

- **参与者**：数据方（有 build.run 或 knowledge.edit 的项目成员；只读对全员）
- **步骤**：
  1. /datasource 选实例（或从合并视图的“查看物理事实”跳来），进 /datasource/tables/:db/:table
  1. 上半区 L0a 物理事实：字段名/类型/分区/维度样本，只读，标注“仅来自拉取器，L1 不能改写”（§3.1）
  1. 下半区 L0b 算法推断：推断主键、JOIN 与方向、血缘、基数，附 l0b_inference_fingerprint 与观测范围/完整性；被 L1 suppress 或 replace 的推断显式划掉并指向覆盖它的条目
  1. 语义面板显示“当前生效语义来自条目 model/datasets/<db>/<table>.yaml”，给条目 ref、状态印章与跳转链接；若表只有 L0 没有 L1 条目，标“语义未迁移”，刻度只亮 L0
  1. “提异议”→ CorrectionDraftDrawer，target 填条目 ref（不是表 ref），destination 选 ossie_model / semantic_override；若异议针对 L0b 推断本身，走 suppress/replace 请求
  1. 提交后回到该表，显示“有 N 条待复核异议”并可跳到 /inbox 对应条目
- **状态（空/加载/失败/无权限/冻结/退役/分歧/部分迁移）**：
  - 空：实例无表或快照为空 → “该实例尚未拉取到表”，给“触发拉取”入口（有权限时）
  - 加载：字段表先出表头与行数，正文渐进；1,816 表规模下不整页等待
  - 失败：表详情歧义（AmbiguousTableError）沿用现有目录选择器；接口失败给重试 + 保留上次快照并标“数据陈旧”
  - 无权限：无 pull/build 权限 → 只读，拉取与重拉按钮置灰并说明
  - 已冻结：物理事实可读（§6 明确不拦读取），覆盖语义的条目若已冻结则提异议置灰 + 原因
  - 已退役：表在最新快照消失 → retired 印章 + 最后观测时间 + 指向退役条目，不直接删掉历史
  - 存在分歧：L1 与 L0b 冲突 → 并列显示推断值与条目值 + 裁决记录入口；不静默取一方
  - 部分迁移：表有 L0 无 L1 → 刻度只有 L0 实心、语义区写“未迁移”；有 L0+L1 无文档 → 文档刻度空心并可提“补充文档”
- **风险与既有坑**：
  - 来源刻度做不出来：契约里 FieldView.origin 只有 dtb|md|human|llm，TableView.origin 是实体级，L0a/L0b/L1/L2 四层无法从现有字段推出，必须 T4 增 layer 字段，否则只能降级两格并如实标注
  - 真实载荷：/api/v1/tables 无分页参数，曾在真实仓到 7.8MB；列表必须服务端分页或沿用 KnowledgePage 的 tableLimits 窗口化（TABLE_PAGE_SIZE=100），否则 T17b 的“列表不卡”验收不成立
  - 异议 target 若填成表 ref 会写到 L0a（物理属性只允许来自 L0a，§3.1），必须由后端在入口校验并在 UI 只提供条目 ref
  - 推断指纹与覆盖标记要成对出现：只显示“已覆盖”不显示被覆盖的推断值与指纹，数据方无法判断该不该提异议

### 管理员处理待复核队列与冲突仲裁（对象级 diff，四选一）

- **参与者**：管理员（项目权限 correction.review；只读摘要对项目成员开放）
- **步骤**：
  1. /inbox 顶部摘要条：今日自动生效数、待复核数、审阅率、当前配额与是否被收紧（T20）。摘要按 auto_applied/复核态/日期过滤，点数字直接筛列表
  1. 队列默认按 write_locked 到期时间排序；每行显示 fact_ref、属性、候选数、来源刻度、进入复核窗口的时刻与到期时间。复核窗口起点绑定“实际生效的 generation 切换时刻”，不是提交时刻
  1. 打开仲裁：对象级 diff 表（属性 | 当前生效值 | 候选 A | 候选 B | 来源与刻度 | 裁决原因），替代现在的 YAML 文本 diff；同一属性多候选时逐行展开
  1. 四选一（键盘 1–4）：①采用候选 ②保留当前生效 ③逐属性混合（打开编辑合并，反复用同一编辑区）④挂起为 conflicted（不做决定，转人工/等证据）。每个选项都写明下一步会发生什么
  1. 提交后服务端单一裁决入口生成 revision；UI 必须区分三种返回：已应用但待构建生效 / 转人工 needs_review（后端已用 status=needs_review 表达，见 corrections.py:2372 与 CorrectionsPage.tsx:990 的现有处理）/ 被守卫拒绝（冻结等）
  1. 回滚：条目页或队列“回滚到上一版”生成新 revision；有有效反向依赖时后端拒绝自动回滚，UI 列出依赖条目并转人工（§5.4）
- **状态（空/加载/失败/无权限/冻结/退役/分歧/部分迁移）**：
  - 空：没有待复核 → “今天没有待复核变更”，给“查看上次摘要”而不是空列表
  - 加载：列表骨架 + 摘要条占位，不出现 0 值闪变（0 与未加载必须可区分）
  - 失败：接口失败保留下次可重试；409 冲突 → 转人工，保留完整上下文与已填的合并内容，不丢输入
  - 无权限：无 correction.review → 队列不可见或只读摘要，动作全部置灰并说明所需权限
  - 已冻结：队列可读，应用动作被守卫拦；UI 当场置灰并写冻结源提交，不让用户先点后报错
  - 已退役：候选指向已退役条目 → 显示“依据已退役”，禁止应用到退役条目，给承接条目链接
  - 存在分歧：本页的主场景；并列展示、不选边，选边必须由人显式点四选一之一
  - 部分迁移：同一 fact_ref 在文档与条目两处都有值时，仲裁表追加“文档值”列并标注迁移状态，避免只看到条目侧就下判断
- **风险与既有坑**：
  - 四选一没有数据：契约里没有裁决记录读取路径（无 adjudicat 前缀），ProposalView 只有 patch/original/diff/gate_report，candidates[]/winners/rejected_reasons 拿不到，对象级 diff 无法渲染，必须先由 T4 补接口
  - 四选一若只在前端拼 patch，第二次决定会覆盖第一次（同键 write_locked 的语义要求服务端裁决），必须走单一裁决入口
  - 批量采纳要逐条绑定各自的 revision，不能共享同一 commit，否则回滚会把整批一起带走
  - 状态语义易混淆：现有 auto_applied 与 approved 的分歧取决于 reviewer_id 是否存在（corrections.py:1869–1877），UI 必须按“是否人工决定 + 是否已切代”两个维度展示，不能只显示一个绿色标签

### 迁移进度查看与类别冻结

- **参与者**：管理员（冻结与解冻）、业务方与数据方（只读进度）
- **步骤**：
  1. /migration 打开类别矩阵：每类别显示分母、expressed / kept_in_doc / deferred / no_slot / conflict 计数、reconciled_statement_ratio、unscanned_documents，数据来自 /api/v1/coverage（coverage_api.py，权限为 discovery.manage）
  1. 读进度：进度条分段（已表达 / 保留为叙述 / 待处理 / 已驳回），「待处理」不计完成；kept_in_doc 占比超 20% 上限的类别标红并禁止冻结（§7.1）
  1. 冻结前置检查面板：将要绑定的源提交、相对冻结清单的增量（新增/修改/删除）、未扫描文档数（>0 禁止）、当前 conflict 数（>0 禁止）。任一项不满足时冻结按钮置灰并逐条写原因
  1. 确认冻结：二次确认（输入类别名或勾选），原子记录冻结归属 + 原文版本 + 承接条目，并断言源仍为该提交；源已前进则提示先重算增量
  1. 冻结后：三区所有写入口置灰并写明冻结源提交；读取、重建、重试、候选构建读取保持可用（§6）
  1. 四边界条常驻本页：源冻结提交 / 构建成功且 generation 已切换（对查询生效）/ 构建失败（旧代继续服务，提案可重试）/ auto_build 关闭的长期停留告警
- **状态（空/加载/失败/无权限/冻结/退役/分歧/部分迁移）**：
  - 空：必需分母为 0 → 明确显示“必需分母为空，不得产生通过结论”，禁止显示 100%
  - 加载：矩阵先出类别骨架，数字逐格填充；切换项目时清空旧矩阵并显示加载中
  - 失败：coverage 读取失败保留上次快照并标“数据陈旧（时间）”，不把失败读成 0
  - 无权限：非 discovery.manage → 只读进度，冻结/解冻按钮置灰并说明所需权限
  - 已冻结：显示冻结源提交、冻结人、时间，动作切换为“解冻”并二次确认；解冻后提示需要重建
  - 已退役：类别被判退役则从“可冻结集合”移除，历史记录保留可查，不能出现在待冻结列表里
  - 存在分歧：该类别 conflict 计数 >0 → 禁止冻结并直接链到 /inbox 的对应仲裁项
  - 部分迁移：deferred>0 或 unscanned_documents>0 → 进度按分段展示并写“未完成”，不合并成一个百分比
- **风险与既有坑**：
  - 契约无冻结接口：openapi.json 里没有任何 freeze 路径，后端只有项目级布尔 project_is_frozen（判 archived/deleting，project_context.py:1236），类别级三态冻结要等 T16；在此之前本页只能只读预览，按钮置灰并写“冻结接口未就绪”
  - 权限按角色写错：/api/v1/coverage 的门槛是 discovery.manage，管理员角色不一定具备；可见性必须按真实权限串判断（App.tsx 的 hasProjectPerm），否则管理员看到 403
  - 分母口径变化会让历史百分比整体跳变（T14 改分母），界面需显示“清单提交 / 口径版本”，否则用户会以为数据坏了
  - 冻结文案不能复用“项目已归档”：现有 _existing_project_is_frozen（pull_service.py:64）是项目级语义，类别级冻结必须另起文案与状态源
  - 冻结绑定源提交后源前进是常态，UI 若不提示“增量已变化”，用户会在冻结记录与当前源不一致时找不到原因

## 3. 页面清单（15 页）

### /chat（问答，保留现有路由与布局）

- **目的**：提问、看回答、从引用进入条目与对象；是三个区共同的入口，本身不是任何一个层。
- **关键组件**：
  - CitationList 升级：每个 chip 加区图标 + 状态印章（active/stale/retired/conflicted），retired 直接写“该依据已退役”
  - RefLink（新）：统一 ref 解析后的可点链接，未知 kind 降级为文本 + 复制
  - InspectorPanel（新，常驻右栏）：来源刻度、版本与 generation、状态、反向引用、影响面
  - “打开合并视图 / 打开条目 / 查看物理事实”三个出口按钮，按 ref kind 显示其一或两个
  - 回答内 ref 的 rev 显示与复制链接（含 project 与 rev）
- **复用**：
  - `web/src/ChatPage.tsx`
  - `web/src/chat/CitationList.tsx`
  - `web/src/chat/citations.ts（citationLabel/mergeCitations/citationsFromRefs，需先剥 @rev）`
  - `web/src/chat/ContextDrawer.tsx（已在 .chat-layout 的第三列，非模态，作为检查器底座）`
  - `web/src/chat/TurnBlock.tsx（turn 锚点 turn-N 已支持深链）`
  - `web/src/Markdown.tsx`
  - `web/src/paths.ts（isKnowledgeDetailRef 需扩 kind）`

### /effective（只读合并视图，默认落地页，接替今天的 /knowledge）

- **目的**：三层叠加后的有效模型：面向所有人可读、不可写，回答“现在系统当真的是什么”。
- **关键组件**：
  - 三色细线 header：标明“这是叠加结果，不可编辑”，并显示当前 generation
  - 复用现有分组树：文档 / 表（按仓库分层）/ 业务术语，各组带数量与失败态
  - 只读对象详情：表（字段、关系、关联文档、血缘）、概念（maps_to、指标、证据）、文档（渲染）
  - 来源刻度列：每个字段行与断言旁三点 L0a/L1/L2，点开证据链
  - WhyValue 抽屉：某属性为什么是这个值（当前值/候选/被拒理由/build_id）
  - 迁移提示：对象同时有文档与条目且不一致时固定条幅
- **复用**：
  - `web/src/KnowledgePage.tsx（整页作为底座，去掉全部写动作）`
  - `web/src/KnowledgeConcepts.tsx（KnowledgeConceptDetail 与 useKnowledgeConcepts）`
  - `web/src/tableDetail.ts（loadTableDetail、AmbiguousTableError、summaryFromDetail）`
  - `web/src/ColumnLineage.tsx`
  - `web/src/TaskLineage.tsx`
  - `web/src/DimensionStatus.tsx`
  - `web/src/Markdown.tsx`
  - `web/src/TableScroll.tsx`
  - `web/src/ProjectSelector.tsx（useProjects、storedProject）`

### /datasource（数据源区总览）

- **目的**：DTB 拉的实例与健康度：哪些实例在拉、最近一次成没成、快照是否完整；这区只有拉取器可写。
- **关键组件**：
  - 实例卡列表：plugin_id、display_name、enabled、schedule_cron、last_table_count、drop_threshold、secret_configured
  - blocked 拉取预警条：按实例取最新一条 blocked，写 skipped_reason 与影响
  - 健康汇总：最近拉取时间、失败数、表数变化
  - 每实例的“进入实例 / 查看最近构建 / 触发拉取”三个动作（按权限置灰）
- **复用**：
  - `web/src/PullsPanel.tsx（latestBlockedPulls、STATUS_COLORS、triggerTypeLabel）`
  - `web/src/SourcePage.tsx（source-status-bar 状态条、auto-build 开关、快速构建）`
  - `web/src/StatusPage.tsx（healthz 依赖状态）`
  - `web/src/ProjectSelector.tsx`
  - `web/src/TableScroll.tsx`

### /datasource/:instance（实例详情：拉取历史、快照差异、L0 覆盖）

- **目的**：看清这个实例每一次拉取带回了什么、和上一次比多了少了什么、有多少是推断而非观测。
- **关键组件**：
  - 拉取历史表：status、trigger_type、tables/tasks、commit、build_id、warnings、error
  - 快照差异：新增/消失的表、字段类型变化、行数突变，按表分组
  - L0b 推断指纹列：l0b_inference_fingerprint 变化即表示推断层动过（与 L1 编辑无关）
  - 观测范围与完整性：覆盖到的库/表、跳过的库（database_exclude）
  - “重新拉取 / 重试失败拉取 / 查看构建”动作
- **复用**：
  - `web/src/PullsPanel.tsx`
  - `web/src/DiffViewer.tsx（配合 web/src/diffParser.ts）`
  - `web/src/SourcePage.tsx（版本历史与 diff 的交互形态）`
  - `web/src/TableScroll.tsx`
  - `web/src/httpErrors.ts`

### /datasource/tables/:db/:table（表与字段的物理事实与推断）

- **目的**：数据方的主战场：区分“观测到的”与“猜出来的”，看清哪些语义来自人、哪些来自模型，并对不认同的地方提异议。
- **关键组件**：
  - L0a 面板：字段名/类型/分区/维度样本/维度超限标记，注明“仅拉取器写入”
  - L0b 面板：推断主键、JOIN 与方向、血缘、基数，附推断指纹与观测时间；被 suppress/replace 的推断划掉并指向覆盖条目
  - 语义来源条：当前生效语义的条目 ref、状态印章、跳转“打开条目”
  - 来源刻度（字段级）+ 覆盖标记（该字段被 L1 覆盖 vs 原样推断）
  - “提异议”按钮 → CorrectionDraftDrawer，destination 限定 ossie_model / semantic_override
  - 待复核异议计数与跳转 /inbox
- **复用**：
  - `web/src/KnowledgePage.tsx（表详情三段：字段表、fk-relationship-list、血缘）`
  - `web/src/tableDetail.ts`
  - `web/src/ColumnLineage.tsx`
  - `web/src/chat/CorrectionDraftDrawer.tsx（target 指向条目 ref）`
  - `web/src/discoveryEvidence.ts（证据与探测表现）`
  - `web/src/TableScroll.tsx`

### /model（本体语义层：条目浏览）

- **目的**：按 model/ 的聚合根浏览条目（表语义、指标、概念、知识规则、约束注解），一眼看出谁的证据强、谁的复核未了。
- **关键组件**：
  - 五类目录树：datasets / metrics / concepts / knowledge / overrides，对应 §2 的文件粒度
  - 条目列表：ref、display_name、状态印章、来源刻度、待复核徽标、所属类别
  - 筛选：生命周期（active/suppressed/retired）、可信度（verified/inferred/stale/conflicted）、复核态、来源
  - “为什么这个值”快捷入口与复制链接
  - 首页失败 / 翻页失败两态与重试
- **复用**：
  - `web/src/KnowledgeConcepts.tsx（useKnowledgeConcepts 的分页与 firstPageFailed/moreFailed/retryFirstPage/showMore）`
  - `web/src/ProjectSelector.tsx`
  - `web/src/TableScroll.tsx`
  - `web/src/paths.ts + 新 refs.ts`

### /model/:kind/:id（条目详情：属性、版本链、裁决、反向引用、影响面）

- **目的**：单条事实的完整账本：谁写的、依据什么、第几版、还算不算数、改了会影响谁。
- **关键组件**：
  - 属性表：属性 | 值 | origin | verified | layer（L0a/L0b/L1/L2），每格可点开证据
  - revision 时间线：supersedes_rev 链、每版摘要、回滚入口（回滚=新 revision）
  - 对象级 diff：与上一版 / 与待应用候选逐属性对比，并列出被拒候选与理由
  - 反向引用区：引用它的回答与查询（T18 未落地时显示“未接线”）
  - 影响面：依赖它的指标、概念、关系，以及“回滚将被拒”的依赖列表
  - 动作区：提纠错、回滚到上一版、重试/撤回提案；冻结时全部置灰并写原因
- **复用**：
  - `web/src/DiffViewer.tsx + web/src/diffParser.ts（需新增对象级（按属性）diff 模式）`
  - `web/src/chat/CorrectionDraftDrawer.tsx`
  - `web/src/TableScroll.tsx`
  - `web/src/httpErrors.ts`
  - `web/src/BuildPage.tsx 的构建/代次链接（生效需构建成功并切代）`

### /documents（知识文档区：分类与迁移状态）

- **目的**：业务方的入口：有哪些分类、哪些文档还没搬成条目、哪些已经冻结不能再改。
- **关键组件**：
  - 分类表：分类名、文档数、派生/手写构成、迁移状态、未扫描文档数、该类别覆盖率摘要
  - 上传入口（冻结时置灰并写原因）
  - 迁移进度列：已表达 / 保留为叙述 / 待处理 / 已驳回（来自 /api/v1/coverage 的 counts 与 denominator）
  - 分类内检索与“只看未迁移”过滤
- **复用**：
  - `web/src/SourcePage.tsx（FileTree、上传、预览、appendOnly 模式）`
  - `web/src/KnowledgePage.tsx 的分类拉取（含 403 retrieval_mode_forbidden 静默处理）`
  - `web/src/coverage 对应契约 CoverageReport/CategoryCoverage`
  - `web/src/ProjectSelector.tsx`
  - `web/src/TableScroll.tsx`

### /documents/:category/*docPath（阅读视图，确定性只读）

- **目的**：把派生文档当“可追溯的读物”呈现：同版本同输出、可回溯历史版本、可当场提纠错。
- **关键组件**：
  - 确定性渲染正文：16px/1.75、行宽 ≤68 字符、阅读字体（--font-reading 单独一支）
  - 内容哈希 + 版本选择（?rev=），历史版本可还原
  - 原文行号视图切换、章节锚点与锚点哈希
  - 分歧条幅：与条目不一致时固定显示（§8.5）
  - “提纠错”入口（generated 文档走提案，不能直改）
- **复用**：
  - `web/src/Markdown.tsx（需补内容哈希与版本绑定）`
  - `web/src/KnowledgePage.tsx 的文档阅读分支（raw line 视图、generatedReadOnly 标记）`
  - `web/src/SourcePage.tsx（版本历史与 diff）`
  - `web/src/chat/CorrectionDraftDrawer.tsx`

### /inbox（待复核与冲突仲裁）

- **目的**：管理员的日常工作台：今天自动生效了什么、谁要人看、冲突怎么定。
- **关键组件**：
  - 摘要条：今日自动生效 / 待复核 / 审阅率 / 配额与是否收紧（T20）
  - 队列列表：fact_ref、属性、候选数、刻度、write_locked 到期倒计时
  - 对象级 diff 表（属性 | 当前生效 | 候选 A | 候选 B | 来源 | 裁决原因），取代 YAML 文本 diff
  - 四选一动作条：采用候选 / 保留当前 / 逐属性混合 / 挂起为 conflicted（键盘 1–4）
  - 回滚与依赖列表、被守卫拒绝的原因展示
  - 批量采纳（逐条独立 revision）
- **复用**：
  - `web/src/CorrectionsPage.tsx（列表 + 详情 + gate_report 展示 + approve/reject/revert 的现有语义，含 status=needs_review 的处理）`
  - `web/src/DiffViewer.tsx、web/src/diffParser.ts`
  - `web/src/chat/CorrectionDraftDrawer.tsx（合并编辑）`
  - `web/src/httpErrors.ts（409 文案）`
  - `web/src/ProjectSelector.tsx`

### /migration（迁移进度与类别冻结）

- **目的**：回答“这个类别能不能冻结、冻结后能不能切、切了会不会被回退”，并把四个边界摆在同一屏。
- **关键组件**：
  - 类别矩阵：分母、expressed/kept_in_doc/deferred/no_slot/conflict、reconciled_statement_ratio、unscanned_documents
  - 20% 上限指示与超限禁用
  - 冻结前置检查面板：源提交、增量清单、未扫描数、conflict 数逐条断言
  - 冻结/解冻确认（绑定源提交 + 二次确认）
  - 四边界条：源冻结提交 / 构建成功且已切代 / 构建失败（旧代继续服务）/ auto_build 关闭的长期停留告警
- **复用**：
  - `/api/v1/coverage 契约（coverage_api.py，权限 discovery.manage）`
  - `web/src/BuildPage.tsx（generations 与构建状态）`
  - `web/src/SourcePage.tsx（ProjectSourceStatus：state/due_in_seconds/last_build_id/source_commit/auto_build）`
  - `web/src/TableScroll.tsx`
  - `web/src/ProjectSelector.tsx`

### /builds（构建与代次，保留并补四边界）

- **目的**：谁把哪个源提交变成了哪一代；失败时代次仍服务的可见性。
- **关键组件**：
  - 构建表、统计、日志、generations 表（现有）
  - 四边界条与“旧代仍在服务”提示
  - 从冻结记录/提案跳到对应构建
- **复用**：
  - `web/src/BuildPage.tsx`
  - `web/src/TaskLineage.tsx（表级血缘）`
  - `web/src/TableScroll.tsx`
  - `web/src/TableLineage`

### /search（检索调试，保留）

- **目的**：定位“为什么这个词命中了这张表/这个条目”，并暴露歧义，作为三区的诊断入口。
- **关键组件**：
  - 命中列表：score、sources（exact/fulltext/vector/graph/alias）、confidence、ambiguity_refs
  - 概念命中块与“按该口径提问”
  - 命中 ref 直接跳对应区（走 refs.ts）
- **复用**：
  - `web/src/SearchPage.tsx`
  - `web/src/chat/citations.ts（citationLabel/citationDisplayName）`
  - `web/src/paths.ts`
  - `web/src/ProjectSelector.tsx`

### /projects、/users、/settings、/status（保留现有管理页）

- **目的**：不改业务语义，只把“知识治理”子导航拆回三区与 /inbox，避免同一动作两处入口。
- **关键组件**：
  - 现有页面原样
  - 导航重挂：构建进 /builds，复核与仲裁进 /inbox，迁移与冻结进 /migration，检索调试留在 /search
  - 权限串校验沿用 hasProjectPerm / hasPlatformPerm
- **复用**：
  - `web/src/ProjectsPage.tsx`
  - `web/src/UsersPage.tsx`
  - `web/src/PlatformSettings.tsx`
  - `web/src/PersonalSettingsPage.tsx`
  - `web/src/McpAccessPage.tsx`
  - `web/src/App.tsx（permission helpers 与 ConfigProvider 主题）`

## 4. 现状盘点摘要

**前端现状盘点（web/：React 19 + antd 6.3.4 + Vite 8 + Vitest，无路由库，58 个测试文件）**

前端是单页工作台：无路由库、页面各自手写 fetch、全站共用一套自研 Markdown 渲染器、App.tsx 用约 190 行嵌套三元分发页面。App.tsx 1371 行同时管路由/导航/权限/主题；KnowledgePage 1531 行把文档树、表树、概念列表塞进同一个两栏布局；纠错是文件 patch 模型。契约来自后端 OpenAPI 快照 web/contract/openapi.json（136 条路径），生成 src/api.ts（12264 行），check-types 逐字节校验漂移。对照方案第 2/3/8 节有六处硬阻塞：(1) Markdown.tsx 标题不生成 id、完全不读 DocumentView.sections（后端 SectionView 已给 ref/section_path/section_ordinal/line_start/line_end/anchor_sha256），章节锚点与大纲做不了；(2) 引用解析写死六种前缀并丢弃 #chunk-N，与 <kind>:<id>@<rev>、统一前缀、generation、四态状态不兼容；(3) 只有 chat/knowledge/data/projects/settings 五组导航，三分区加只读合并视图不存在，数据源 UI 散在 ProjectsPage/PullsPanel/BuildPage/DiscoveryPanel；(4) 没有条目 revision、自动应用、复核窗口、回滚、裁决记录、反向引用、影响面；/coverage、/query-audit、/impact/entities/{ref}/acknowledge 有契约但零调用；(5) 8.6 要 IBM Plex Sans SC + LXGW WenKai、层脊 + 常驻检查器 + 来源刻度，现只打包拉丁 Plex、Noto Sans SC、Newsreader 且明确不打包中文字体；文档写 antd 5 而实际是 antd 6；workbench.css 有 208 处 .ant-* 覆盖、三份样式测试按精确选择器断言；(6) 页面用 101 处本地 type 旁路契约，新实体落地需统一走 generated 类型。可复用：DiffViewer/diffParser、TableScroll、ProjectSelector/useProjects、UploadProgress、TableLineage/ColumnLineage、CorrectionDraftDrawer 骨架、ContextDrawer（检查器雏形）、i18n 机制（zh/en 各 1249 键，测试强制一致）、check-types。

## 5. 痛点核对：新交互必须避免重犯的既有坑

**Semantica_DataAgent 前端交互（web/）在语义本体化改造前的现状、已知坑与新交互必须规避的误区**

结论先说：现有前端在"小数据 + mock"上是达标的（分页/代际/迟到响应这些坑大多已修过一次），但真实量级（1,816 表 / 4.65 万字段 / 全量列表接口）和"错误态 ≠ 空态"这两条主线仍然薄弱，且"点了才报错"的模式仍在多个页面存在。新交互必须避免重犯的 10 条：(1) 列表请求失败绝不能渲染成 0 个/0 条（LESSONS #489 已踩过，但 KnowledgePage 数据表分组、CorrectionsPage/HistoricalTicketsPage 指标卡今天仍在犯）；(2) 切换项目/分区必须同时清空搜索词、选中项、分页与筛选，并用请求代际或 AbortController 丢弃迟到响应（#225/#489 的教训，现有实现有正确样板可抄）；(3) 所有列表必须服务端分页/虚拟滚动并给总数，禁止"一次拉 1,816 行再前端 slice"和"只返回 5 条却不告诉用户"；(4) 搜索必须防抖、显式展示 top-N 截断，403/冻结/只读要区分成可理解的状态而不是"加载失败"；(5) 错误态、空态、无匹配、权限不足、项目已归档、写入锁定必须是五种不同呈现，各自带可执行的下一步（重试/申请权限/去恢复）；(6) 写操作按钮必须在渲染前按 ProjectView.permissions + project.status（active/archived/deleting）+ 复核窗口 write_locked 置灰并给出原因，不能靠点击后 403 兜底；(7) 引用必须带 rev + generation 和三态（active/stale/retired/conflicted），失效引用要能落到历史版本，不能只显示 ref 字符串；(8) 轮询只在有运行中任务时开启，且轮询失败要显式标记"数据可能过期"，不能静默保留上一次状态；(9) 大量字段/长文档渲染必须虚拟化或按需展开，Markdown 需 memo，避免流式回答时全量重解析；(10) 新增契约（分区、lifecycle、复核窗口、反向引用归因）要同步进 openapi 生成类型并让前端页面消费，不能出现"后端已返回 origin/verified_by_human 但界面从不显示"的情况。

## 6. 约束检查与三项硬前置建议

**可用性与工程约束检查（只读）：前端现状 vs《语义本体化改造方案 v4》第 2/3/8 节**

结论：方案把 8.6 写成了"视觉规范 + 三个新组件 + antd token 映射"，但真实规模（1,816 表 / 4.65 万字段 / 上万条目）下卡点不在样式，而在三件事：现有接口没有分页/字段级/版本过滤（`/api/v1/tables` 只有 database/search/view，`view=summary` 已到 7.8MB、只能后端模糊匹配 name 并返回全量）；全站没有统一的"作用域键"（项目+代+条目 revision），现有并发保护是各页各写一套 `projectGeneration` ref，知识页详情请求只能"取消不更新"，而同名表名无法当作身份，详情缓存 `detailCache` 永不失效；迁移期双轨在 UI 上没有任何"生效方"标注，旧 `origin/class/verified_by_human` 反而比新的三方状态更显眼。三项建议作为硬前置写进方案：① 新增一个作用域上下文（project × generation × revision），所有请求带上并由服务端校验，界面拒绝渲染跨作用域结果；② 列表/搜索一律服务端分页 + 键集游标 + 精确字段匹配 + 计数接口，前端只做虚拟渲染；③ 高风险操作统一"预览 → 输入对象名确认 → 结果回执（构建/代/生效边界）"三件套。可访问性基础好（antd + 现有 TableScroll role/region、aria-current、role=alert/status，16 处）；国际化已成型（i18n 中英键一致守护），新增文案进 i18n.ts 即可，不算新增范围。最容易做成"能点但不好用"的五处：多列表头点击排序（实际只按名排序）、检查器"影响面"（无接口、推断依赖）、反向引用（现在 citations 是正则扫回复、无 rev）、复核摘要"已读/错过"（无批量、无通知渠道）、合并视图只读（无固定切换位，用户以为可编辑）。
