# 文档迁移链路闭环补强（设计稿）

## 0. 一句话

在不新增"全量/按分类迁移入口"的前提下，把现有的"勾选 1..N 篇业务文档 → 迁移到本体语义"从"能提交"补到**可诊断、可恢复、可结算**：上限可配、报错能定位、刷新不丢进度、失败的篇目能单独重跑、迁移结果能进入裁定并对覆盖率生效。

## 1. 现状核查

以下每条均已核实到代码位置。

| 断言 | 核实结果 | 证据 |
|---|---|---|
| 单次请求最多 50 篇，且闭包计入这 50 | 成立 | `backend/src/semantica_dataagent/migration_api.py:981-992`（`max_length=50`）；`document_migration.py:42`（`MAX_DOCUMENTS = 50`） |
| 闭包为 BFS 5 跳、最多 200 次引用查找，超过 50 篇抛错 | 成立 | `document_migration.py:43-48,171-205` |
| 引用形式支持 Markdown 链接与 `[[wiki]]` 链接 | 成立 | `document_migration.py:47-48`（`_WIKI_LINK` 正则） |
| 单篇文档超过 120,000 字符直接失败，不截断 | 成立 | `document_migration.py:45,237-239` |
| 单篇目标正文按 12,000 字符硬切，无换行时 500 字符重叠 | 成立 | `document_migration.py:46,240-248` |
| `execute_task` 逐篇串行调用模型，任一文档失败即整个 run 置 failed | 成立 | `document_migration.py:484-546` |
| 通过 FastAPI `BackgroundTasks` 执行，无取消接口、无任务列表 | 成立 | `migration_api.py:1006,1054-1056`；路由清单见 §6 |
| 前端每 3 秒轮询，600 秒超时；任务状态只存在组件 state | 成立 | `web/src/app/ZonePage.tsx:342-389`；同文件无 `localStorage/sessionStorage` |
| 提交失败时 422 一律显示"请缩小选择范围" | 成立 | `web/src/app/ZonePage.tsx:330-335` |
| `document_migration` 快照被 `active_snapshot` 查询排除 | 成立 | `web/src/app/MigrationPage.tsx:42-44`；`migration_api.py:208-218` |
| 对迁移快照创建终局裁定返回 409 | 成立 | `migration_api.py:823-826`（`Project rulings require a generation snapshot`） |
| 普通业务文档迁移后标签仍显示「未迁移」 | 成立 | `web/src/app/documentMigrationState.ts:8-12`；`document_coexistence.py:33-38,155-174`（coexistence 只覆盖 `document:model/*` 与指标文档） |
| 义务键是文本锚 `sha256(doc_ref + "\x00" + 归一化陈述)` | 成立 | `docs/specs/document-migration-structured-only.md:139,233-235` |
| 迁移链路本身不写 SDAConcept / MAPS_TO | 成立 | `document_migration.py:343-400` 全文无 concept 写入 |
| 分类准入比率为 `(expressed + kept_in_doc) / denominator`，阈值为项目配置 | 成立 | `retrieval_gate.py:66-90`；`project_context.py:650,807-824` |

结论：链路**能跑通**，但有四处断点——上限写死且原因不可分辨、长任务不可恢复、失败不隔离、结果进不了裁定也不反映到状态与覆盖率。

## 2. 问题定义

- **P1 不可诊断**：选 40 篇却失败，用户看不出是"选择超限"还是"闭包顶破 50"，也不知道是哪一篇触发的。
- **P2 不可恢复**：一次请求内文档串行处理，篇数一多就是几十分钟；刷新页面即失去进度入口，服务端重启则任务被标 `incomplete` 且没有任何续跑方式。
- **P3 不隔离**：单篇超长或模型返回不合法，整个任务的已完成部分也会被标 `failed`。
- **P4 不结算**：迁移任务快照被排除在 `active_snapshot` 之外，终局裁定 409，义务只能停在 `unsettled`；普通文档迁移后前端仍显示「未迁移」，用户感知不到「转换成功」。

## 3. 目标

1. 上限可配，超限可定位到具体原因与具体文档。
2. 迁移任务可查询、可恢复，刷新页面不丢进度。
3. 单篇失败不影响其余文档，失败篇目可单独重试。
4. `document_migration` 快照产生的义务可以裁定、可以结算，并对该分类的准入（覆盖率）产生实际作用。
5. 迁移完成后，文档状态正确反映「已迁移 / 待结算 / 已结算」。

## 4. 非目标

- 不做项目级或分类级的"全量迁移"入口；仍然由用户勾选 1..N 篇文档触发。
- 不改抽取链路（见 `document-extraction-reference-recall.md`）。
- 不引入 token 计量与成本核算。
- 不改义务键算法、不改冻结快照不可变、不改审批不可绕过的既有约束。
- 不引入取消接口（本期只做查询与重试；取消需要与 worker 的协作式中断一起设计，见 §11）。

## 5. 设计决策

### D1 上限配置化，并区分"选择数"与"闭包数"

- 新增项目配置 `migration_max_documents`（默认 50，范围 1..500），读取位置与 `structured_coverage_threshold` 一致（`project_context.py` 的键解析模式）。
- 校验顺序：先按 `document_refs` 去重后的条数判断选择是否超限，再做闭包解析；闭包解析结果若超过同一上限，报"闭包超限"，并返回被带入的文档数与根文档数。
- 闭包必须在**解析阶段去重**：同一文档既可能是根也可能被多次引用，只处理一次。现状 `resolve_closure` 已用 `depths` 去重，配置化后不得破坏该性质。
- 为什么用同一个值：让用户只需要理解一个数。分开配置会增加认知负担，且没有证据表明两者需要不同上限。

### D2 结构化错误码，替代统一文案

`POST /migrate-documents` 的失败响应改为携带机器可读 `code` 与 `detail`：

| code | 触发条件 | 前端文案 |
|---|---|---|
| `selection_too_many` | 去重后根文档数 > 上限 | 已选 N 篇，超过上限 M 篇 |
| `closure_too_many` | 根文档 + 闭包 > 上限 | 选择 N 篇，引用闭包带入 K 篇，合计超过上限 M |
| `document_too_large` | 闭包内任一篇 > 120,000 字符 | 文档 X 超过单篇上限，请拆分后再迁移 |
| `no_readable_generation` | 当前没有可读代 | 当前没有可读的知识代，请先完成构建 |
| `storage_unavailable` | 存储/图不可用 | 存储不可用，请稍后重试 |
| `permission_denied` | 缺 `discovery.manage` | 无迁移权限 |

- 422 保留给前两类与 `document_too_large`；403/503 分别对应权限与存储，不再被折叠成同一条文案。
- 前端按 `code` 映射文案，未知 `code` 回退到通用文案并展示 `detail`。

### D3 迁移任务台账

新增表 `document_migration_runs`，与现有 `MigrationManifest`（单任务内的扫描快照）分层：run 是"一次用户提交"，manifest 是"该 run 内的扫描状态"。

字段：

```
document_migration_runs(
  task_id TEXT PRIMARY KEY,
  project_id TEXT NOT NULL,
  generation TEXT,
  status TEXT NOT NULL,        -- queued|running|completed|completed_with_errors|failed
  created_at_ns INTEGER NOT NULL,
  updated_at_ns INTEGER NOT NULL,
  roots_json TEXT NOT NULL,    -- 用户勾选的 refs
  closure_json TEXT NOT NULL,  -- 解析后的闭包（去重）
  total INTEGER NOT NULL,
  processed INTEGER NOT NULL DEFAULT 0,
  failed_json TEXT NOT NULL DEFAULT '[]',   -- [{doc_ref, code, detail}]
  config_snapshot_json TEXT NOT NULL
)
```

新增接口：

- `GET /api/v1/projects/{project_id}/migrate-documents`：返回该项目的 run 列表（按 `created_at_ns` 倒序，分页）。
- `GET /api/v1/projects/{project_id}/migrate-documents/{task_id}`：现有接口，补充 `failed[]` 与 `roots/closure` 计数。

为什么新建表而不复用 `DiscoveryRun`：`DiscoveryRun` 的字段语义是"候选召回/通过数"，被多条链路共用；把迁移 run 的自有状态塞进去会让其它链路的查询带上无关字段。新表只服务迁移，读写都在 `migration_api.py`/`document_migration.py` 内。

### D4 失败隔离与逐篇重试

- `execute_task` 的逐篇循环改为：每篇独立捕获异常，写 `failed_json`，`processed += 1`，继续下一篇。
- run 的终态：全部成功 `completed`；有失败但有成功 `completed_with_errors`；一篇都没成功 `failed`。
- 新增 `POST /api/v1/projects/{project_id}/migrate-documents/{task_id}/retry`：只重跑 `failed_json` 中的文档，生成一个新的 run（复用原 `roots/closure` 与 `config_snapshot`），不修改原 run 的记录。
- 为什么新 run 而不在原 run 上重试：run 记录是审计证据，不应被覆盖；重试天然是一次新提交。

### D5 迁移义务进入裁定与结算

现状断点有两个：`create_adjudication` 对非"代快照"直接 409；`document_migration` 快照被 `active_snapshot` 排除。

采用组合方案：

1. **允许在迁移快照上创建项目级裁定**：放宽 `migration_api.py:823-826` 的类型判断，`document_migration` 快照允许 `scope=project` 的终局裁定（`revoked/merged/non_semantic/empty_category`）。
2. **继承时读取项目级裁定**：义务继承（`inherit_obligations`，核查记录：只读 `source_type` 为空的快照）改为：项目级活动裁定对所有快照类型生效。这样裁定在迁移快照上创建一次，后续知识代继承同一义务键时自动结算。
3. **覆盖率分子不变**：`expressed` 仍只由抽取链路发布的观察产生（`coverage.py:519-536`）；裁定只处理"不该被表达"的义务（撤回/合并/非语义）。两者职责不混。

为什么不做"让迁移链路直接产出概念"：那会把分母和分子混成一条链路，破坏"覆盖率证明完整性"的设计前提（`document-migration-structured-only.md:86`）。迁移链路保持只产义务。

### D6 迁移状态标签由覆盖率与裁定共同驱动

`documentMigrationState` 现状只认 `coexistence`，普通文档永远是「未迁移」。改为三态：

- `pending`：没有对该文档的有效扫描。
- `scanned`：已扫描但所属分类未通过准入（有待结算义务）。
- `settled`：所属分类已 `adopted` 且准入通过。

判定数据来自 `GET /api/v1/projects/{project_id}/migration-snapshot` 已有的分类状态与覆盖率，不新增存储。前端只做映射，不自己推断。

## 6. 接口契约

```
POST /api/v1/projects/{project_id}/migrate-documents
body: {"document_refs": ["document:knowledge/...md", ...]}
200:  {"task_id": "...", "accepted": [...], "skipped": [...],
       "total": 12, "closure": 15}
4xx:  {"code": "selection_too_many|closure_too_many|document_too_large|no_readable_generation",
       "detail": "...", "counts": {"roots": 40, "closure": 12, "limit": 50}}

GET  /api/v1/projects/{project_id}/migrate-documents?limit=20&cursor=...
200:  {"items": [{"task_id","status","total","processed","failed_count","created_at_ns"}]}

GET  /api/v1/projects/{project_id}/migrate-documents/{task_id}
200:  {"task_id","status","progress":{"processed","total"},
       "failed":[{"doc_ref","code","detail"}],
       "counts":{"roots","closure"},"truncated":false}

POST /api/v1/projects/{project_id}/migrate-documents/{task_id}/retry
200:  {"task_id": "<new>"}
409:  原 run 仍在 running，或没有可重试的失败项
```

## 7. 数据模型

见 D3 的 `document_migration_runs`。迁移脚本需同时补索引 `(project_id, created_at_ns DESC)`。

## 8. 变更清单

| 文件 | 改动 |
|---|---|
| `backend/src/semantica_dataagent/document_migration.py` | 上限常量改为读项目配置；`execute_task` 失败隔离；run 记录写入 |
| `backend/src/semantica_dataagent/migration_api.py` | 错误码、列表接口、重试接口、裁定类型放宽 |
| `backend/src/semantica_dataagent/project_context.py` | 新增 `migration_max_documents` 键解析 |
| `backend/src/semantica_dataagent/db.py` | `DocumentMigrationRun` 模型 |
| `backend/src/semantica_dataagent/migration_obligations.py` | 继承读取项目级裁定 |
| `web/src/app/ZonePage.tsx` | 错误码映射；列表与恢复；重试按钮 |
| `web/src/app/documentMigrationState.ts` | 三态推导 |
| `web/src/app/MigrationPage.tsx` | 迁移快照的裁定入口（若保留治理区入口） |

## 9. 拆票

| 票 | 范围 | 依赖 | 验收 |
|---|---|---|---|
| A1 | 上限配置化 + 结构化错误码（后端 + 前端映射） | 无 | 选 51 篇返回 `selection_too_many`；闭包顶破返回 `closure_too_many` 并给出计数 |
| A2 | `document_migration_runs` 表 + 列表/详情接口 + 前端刷新恢复 | A1 | 刷新页面后能重新拿到 running 任务与进度 |
| A3 | 失败隔离 + 逐篇重试 | A2 | 一篇超长失败，其余完成，run 为 `completed_with_errors`；重试只跑失败篇 |
| A4 | 迁移快照裁定放行 + 继承读取 | A2 | 对迁移快照创建项目级裁定成功；后续代继承同键义务自动 `settled` |
| A5 | 迁移状态三态 | A4 | 普通文档迁移并准入后显示「已结算」，准入未通过显示「已扫描」 |

A1/A2 可并行；A3 依赖 A2 的表；A4/A5 依赖 A2。

## 10. 验收项

1. 上限：项目配置改为 3 后，选 4 篇返回 `selection_too_many`，`counts.limit=3`。
2. 闭包：选 2 篇但引用了 3 篇，配置为 3 时返回 `closure_too_many`，`detail` 含具体文档。
3. 单篇超长：闭包中有一篇 >120k，返回 `document_too_large` 且指出该篇；其余文档不被提交。
4. 恢复：提交 5 篇后刷新页面，列表接口返回该 run 且 `progress` 前移；服务端重启后 run 显示 `incomplete` 并允许重试。
5. 隔离：构造一篇必失败的文档，run 终态为 `completed_with_errors`，`failed` 只含该篇。
6. 结算：在迁移快照上创建 `merged` 裁定，构建下一代后该义务为 `settled`，且不进入 `unresolved` 统计。
7. 回归：`document_migration` 快照仍不出现在 `active_snapshot` 的生产读代选择里（读代选择不受本改动影响）。

## 11. 风险与未决

- **并发**：现状 `BackgroundTasks` 无互斥，连续提交两个 run 是否并发执行取决于 AnyIO 线程池。A2 的表可以承载互斥（同项目同时只允许一个 `running`），但要不要限制需要确认。
- **取消**：本期不做。若后续要做，需要一个协作式中断标记，让逐篇循环在篇间检查。
- **裁定入口位置**：A4 之后，迁移结果的裁定放在业务文档区还是治理区（`/migration`）需要产品决定；本 spec 只保证接口可用。
- **上限上限**：1..500 的上界是拍的，若真实分类有上千篇，需要重新评估闭包解析的耗时。
