# 三档检索模式与 A→C 直连（设计稿）

## 0. 一句话

把检索面从现在的两档半（docs/hybrid/structured）改成产品上明确的三档——**A+B（RAG 知识库）/ A+B+C（迁移过渡）/ B+C（最终形态）**；同时打通 **A→C**：概念可以直接由业务文档推断出来，不依赖 B，物理映射退化为可选属性，这样 DTB 每天变化不会改写知识内容。

## 1. 现状核查

| 断言 | 核实结果 | 证据 |
|---|---|---|
| 现有模式枚举是 `docs / hybrid / structured`，默认 `hybrid` | 成立 | `project_context.py:645,661-665`；配置键 `knowledge_retrieval_mode`（`:648`） |
| `docs` 模式会把所有 scope 强制改写为 docs | 成立 | `knowledge.py:3861-3862`；测试 `test_retrieval_modes.py:259-262` |
| `hybrid` 模式 scope 原样使用，`all` 展开为六类 | 成立 | `knowledge.py:3877-3888` |
| `structured` 只禁显式 docs scope，`all` 仍含 docs | 成立 | `knowledge.py:3863-3864,3878`；隐藏只针对独占分类（`:3220-3226`） |
| 请求级模式覆盖只对只读评测凭据生效 | 成立 | `mcp_context.py:42-43`；`project_context.py:672-683` |
| 项目进入独占（有 adopted/degraded 分类）后，请求模式被忽略 | 成立 | `migration_category_state.py:344-353` |
| 评测已支持同题同代多模式配对 | 成立 | `eval_paired.py:491-493,216-292` |
| 概念 schema 只要求 `ref` + `name`，`maps_to` 可选 | 成立 | `schemas/v2/concept.schema.json:80-101,104` |
| 无映射概念可通过覆盖层校验并写入 SDAConcept | 成立 | `semantic_overrides.py:2077`（只拒缺 name）；`concept_stage.py:286-299,363-370` |
| 悬空映射只告警，不删除概念 | 成立 | `concept_stage.py:143-171` |
| 无物理表时知识发现直接失败 | 成立 | `discovery_runner.py:1580-1593` |
| 指标提案强制要求 `concept_ref` + `table/tables` 并校验物理列 | 成立 | `discovery_doc_source.py:253-270` |
| `document` 型项目禁止概念浏览与发现运行 | 成立 | `concept_api.py:157-158`；`discovery_api.py:706-707`；`semantic_overrides.py:2456-2460` |

结论：B+C 的骨架已经有了，缺的是**产品语义上的三档**和**A→C 的写入路径**。

## 2. 目标

1. 三档模式成为明确的产品配置：`rag`（A+B）、`hybrid`（A+B+C）、`structured`（B+C）。
2. 每档模式的 scope 白名单固定、可测，不再出现"某档模式里混进不该有的层"。
3. 模式可以跟随迁移状态自动推进，也可以手动锁定。
4. A→C：文档抽取可以产出**无物理映射的概念**，A-only 项目也能形成 C。
5. B 的变化只影响映射关系，不改写 C 的内容与证据。

## 3. 非目标

- 不做检索模式的 UI 开关（本票只到配置与接口；前端可后补）。
- 不把 A+B / B+C 的对比做成产品能力；对比走离线评测（见 D5）。
- 不改变迁移链路的义务模型与覆盖率门槛。
- 不要求指标也能脱离 B（指标本质上依赖物理列，见 D7）。
- 不做向量库或图存储的改造。

## 4. 设计

### D1 三档模式的语义

| 模式 | 含义 | 允许的 scope | 禁止的 scope |
|---|---|---|---|
| `rag` | A+B：原始 RAG 知识库 | `docs`、`tables`、`fields`、`tasks` | `concepts`、`metrics` |
| `hybrid` | A+B+C：迁移过渡期 | 六类全部 | 无 |
| `structured` | B+C：最终形态 | `tables`、`fields`、`tasks`、`concepts`、`metrics` | `docs` |

- 删除现有 `docs` 模式（只查文档）。项目仍在开发期、无真实用户，按"不做新旧兼容"处理，配置写入直接迁移到 `rag`。
- `all` 的展开按模式走：`rag` 展开为四类，`hybrid` 六类，`structured` 五类（不含 docs）。
- `rag` 与 `hybrid` 是包含关系：`hybrid = rag + concepts + metrics`。

### D2 scope 策略实现位置

新增一个纯函数 `allowed_scopes(mode) -> frozenset`，放在 `knowledge.py` 或独立小模块，`search_knowledge` 在展开 `all` 与校验显式 scope 时都走它。任何请求了禁止 scope 的调用返回 403（沿用 `RetrievalForbidden`），错误信息带模式名与允许列表。

为什么抽成纯函数：现在 scope 展开散在 `knowledge.py:3877-3888` 与各分支判断里，三档模式一多就会分叉；纯函数可以表驱动测试，每个模式一行用例。

### D3 `structured` 下 docs 彻底退出 `all`

现状 `structured` 的 `all` 仍含 docs（只过滤独占分类）。改为：`structured` 的 `all` 不含 docs；`read_document` 只接受带签名证据的调用（沿用现有 `evidence_token` 机制）。

这条会改变现有行为，影响面：

- 非独占分类的文档不再被 `all` 召回；如果仍有未迁移分类，说明项目不该设在 `structured`，应设 `hybrid`。
- 与 `document-migration-structured-only.md:88`「非独占分类保持文档可读」的表述冲突。**以本文为准**：那是逐分类的过渡规则，`structured` 是项目级终态；过渡期用 `hybrid`。

### D4 模式跟随迁移状态

项目配置新增 `knowledge_mode_policy: manual | follow_migration`，默认 `follow_migration`：

- 没有任何 `adopted` 分类 → `rag`；
- 有 `adopted` 但未全部准入 → `hybrid`；
- 全部准入 → `structured`。

`manual` 时以项目配置为准，用于评测与特殊场景。计算出的有效模式写入 `read_decision` 的返回值，前端可展示"当前模式"但不可在页面里直接切（切模式属于项目设置）。

为什么不直接自动切：模式变化会改变检索面，静默切换会让同一问题在两次问答里命中不同数据；`follow_migration` 的推进点绑定在"分类状态变化"这个显式事件上，可解释。

### D5 评测三档配对（离线，不进产品）

`eval_paired` 的模式列表从三档旧值改为 `rag / hybrid / structured`，配对比较改为：

- `rag → hybrid`：加 C 的增益；
- `hybrid → structured`：去掉 A 后的损失/增益；
- `rag → structured`：端到端对比，即用户要的 A+B vs B+C。

这三组只在评测凭据下生效，不改变项目配置。现有配对报告结构（逐题 baseline/candidate、通过率差、澄清率差）直接复用。

### D6 A→C：无物理映射的概念

要让"A 推断出 C"成立，需要放开三处：

1. **概念抽取不依赖物理表**：`discovery_runner` 在 catalog 为空时不再整体失败；概念类抽取照常执行，指标类抽取跳过并记录原因 `requires_physical_schema`。
2. **概念允许 `maps_to` 为空**：schema 已允许；`_concept_mapping_gate_errors` 在无映射时已 `continue`（`discovery_runner.py:936-969`），不需要改；需要补的是 API 与展示把"未绑定"作为一等状态。
3. **项目类型放开**：`document` 型项目允许只读浏览概念、允许概念抽取运行；写覆盖仍受原限制。

数据模型：概念记录新增派生字段 `mapping_state ∈ {mapped, unmapped, dangling}`：

- `mapped`：所有 `maps_to` 目标都存在；
- `unmapped`：`maps_to` 为空；
- `dangling`：有映射但目标不存在（现有告警升格为状态）。

该字段可由构建时计算，不必新增存储列；API 返回时计算即可。

### D7 指标仍然依赖 B

指标定义包含 SQL 表达式与物理列，没有 B 就无法校验。因此：

- A-only 项目不产生指标；指标提案以 `requires_physical_schema` 拒绝，进入可查看的拒绝记录；
- 检索侧 `metrics` scope 在无指标时返回空，不报错；
- 等 B 接入后，可用同一批 A 证据重新生成指标提案。

### D8 B 变化不影响 C 的内容

这是用户要的核心性质。落地规则：

- C 的概念正文、名称、同义词、证据（`HAS_EVIDENCE` 指向 A 的 chunk）**只来自 A**；
- B 只提供 `maps_to` 的目标；B 重建或每日拉取后，目标不存在则概念标记 `dangling`，**不删除、不改写**；
- 提供"重新绑定"提案：把 dangling 的映射指向新目标，必须经审批，不自动应用；
- 构建时的 `apply_overrides` 只覆盖被显式修改的属性，不做"以 B 为准"的全量重写。

### D9 模式与迁移的交互

- `rag` 下迁移照常可跑；迁移产出义务，不直接改模式。
- 分类准入后，`follow_migration` 会把模式推到 `hybrid`；全部准入推到 `structured`。
- 模式回退：准入丢失（`admission_lost`）时退回 `hybrid` 并保留文档可读，沿用现有降级逻辑。

## 5. 配置与契约

```
knowledge_retrieval_mode: rag | hybrid | structured      # 默认 follow 计算值
knowledge_mode_policy: manual | follow_migration         # 默认 follow_migration

GET /api/v1/projects/{p}/retrieval
  -> { mode, policy, effective_mode, active_categories }

概念 API 增加派生字段：
  mapping_state: mapped | unmapped | dangling
  无映射概念返回 maps_to: []
```

## 6. 拆票

| 票 | 范围 | 依赖 | 验收 |
|---|---|---|---|
| R1 | 三档枚举与 `allowed_scopes` 纯函数；`all` 按模式展开；删除 `docs` 模式 | 无 | 每档模式的 scope 白名单有表驱动测试 |
| R2 | `structured` 下 docs 退出 `all`；`read_document` 仅接受证据 | R1 | structured 下 `all` 不返回文档；裸读 403 |
| R3 | `knowledge_mode_policy` 与有效模式计算 | R1 | 无 adopted → rag；部分 → hybrid；全部 → structured |
| R4 | 评测三档配对更新 | R1 | `eval-exec --retrieval-mode paired` 跑 rag/hybrid/structured 并出三组比较 |
| R5 | A→C 概念抽取（空 catalog 放行、无映射概念、document 型项目放开只读） | 无 | A-only 项目能产出并浏览概念；指标以原因拒绝 |
| R6 | `mapping_state` 与 dangling 重绑提案 | R5 | B 重建后概念正文不变，映射标记 dangling；重绑需审批 |

R1 是其它票的基础；R5 可与 R1-R4 并行。

## 7. 验收项

1. `rag`：`search_knowledge(scope=all)` 返回 docs/tables/fields/tasks，不返回 concepts/metrics。
2. `hybrid`：六类都返回。
3. `structured`：`all` 不返回 docs；显式 `scope=docs` 返回 403；`read_document` 无证据 403。
4. 跟随迁移：新项目 `rag`；一个分类准入后 `hybrid`；全部分类准入后 `structured`；准入丢失回退 `hybrid`。
5. 评测：同一题集、同一代，三档各跑一次并生成三组配对报告。
6. A-only：上传并抽取一篇含业务规则的文档，产出的概念无 `maps_to`、`mapping_state=unmapped`，可在 C 区浏览；同批指标提案被拒且原因可见。
7. B 变化：重建 B 后，C 的概念正文与证据不变；原映射目标消失的标记 `dangling`。
8. 回归：现有 `hybrid` 行为与改动前一致（除 `docs` 枚举改名）。

## 8. 风险与未决

- **删除 `docs` 模式**会影响测试与评测命令的既有取值；按"无真实用户、不做兼容"处理，但需要在同一票里全量替换，避免半套。
- **`unmapped` 概念可能污染检索**：概念检索会召回它们，但没有物理落点；需要在结果里标注，并确认查询规划不会把它们当作可执行概念。
- **指标缺失**：A-only 项目的 C 只有概念没有指标，问答侧指标类问题会退化到文档检索；这是预期，但要在 UI 上说明。
- **模式自动推进**：`follow_migration` 在准入变化时切换检索面，需确认不会与正在进行的评测/会话冲突；建议在切换时记录一条审计事件。
- **未决**：`document` 型项目放开概念后，项目类型是否还需要区分 `document` / `warehouse`，还是改为"能力开关"；这会影响权限与导航。
