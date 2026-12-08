# 文档迁移与结构化独占检索（设计稿 v20）

状态：**设计稿 v20，第二十轮评审通过（2026-12-09），待 to-spec**

**v20 修订说明**：十九轮评审确认十八轮 2 条与建议全部解决，补 1 处：

1. `/source-status` 拆开挂起与失败：自动构建关闭挂起报 `pending`+`auto_build_disabled`，实际构建失败报 `failed`+构建错误（D12-7、验收 24）。

以下 v19 修订说明保留作历史。

**v19 修订说明**：十八轮评审确认十七轮 4 条全部解决，补 2 处并采纳 1 条建议：

1. 修订锁效力绑定该键 HEAD 当前值：被人工覆盖后锁失效，D12-7 与 §4 同一判据（D12-7）。
2. `/source-status` 先保留运行中、失败、未构建分支，提交匹配只用于成功构建后的上线状态（D12-7）。
3. §4 文档变更登记改为每次换指针都复核（建议）。

以下 v18 修订说明保留作历史。

**v18 修订说明**：十七轮评审确认十六轮 8 条全部解决，补 4 处：

1. 修订锁在 `auto_applied` 时立即建立，只随上线或撤回解锁；候选作废不解锁（D12-7）。
2. 经验证的会话评测标记也是 `purpose=evaluation` 的来源（D12-2）。
3. `/source-status` 状态按优先级取值，新增 `candidate_pending` 表达同提交重建的候选（D12-7）。
4. 恢复结算适用于每一次换指针，包括首次上线的新代（D12-4/7）。

以下 v17 修订说明保留作历史。

**v17 修订说明**：维护者 2026-12-08 明确项目仍在开发、无真实用户，**不考虑新旧兼容**；十六轮评审 8 条阻塞一并处理：

1. 删除全部兼容条款：v1 令牌过渡期、`kept_in_doc` 兼容读、「非独占行为同现状」类约束；存量代直接要求重建（D2、D12）。
2. 上线差异改用 `Build.source_manifest`；两个提交边界；回滚按服务代复核 stale 与弃用提案（D12-7）。
3. `release` 不再影响候选上线：任何目标构建只要有未上线事项就执行 `go_live`（D12-4/7）。
4. 修订归属：提案级 `unpublished_lock`，以「仍可上线的候选集合」为准解锁（D12-7）。
5. 评测身份与读代分离：`purpose` 由已验证的评测入口传入，绑代本身不代表评测（D12-6）。
6. 设置入口移除 adopted 分类须走 `release`；原文读取按文档分类判定（D12-3b/6）。
7. 源状态只看服务代与真正待上线的候选；上传进度按任务代是否被服务代覆盖判定（D12-7）。
8. 新增只读「拟接管预览」（D12-6）。

以下 v16 修订说明保留作历史。

**v16 修订说明**：十五轮评审确认首次裁定绑定已闭合，单指针方向成立。维护者要求整稿收口（2026-12-09），v16 一次补齐其余全部问题：

1. **独占模式不回退**：`exclusive = (adopted ∪ degraded) ≠ ∅`；最后一个分类降级后不回到旧 rollout；新增 `release(c)` 作为唯一的退出方式（D12-2/4）。
2. **不变式落到写入口**：两个设置写入口在同一写事务内校验；首次接管遇到空列表时按过渡规则处理（D12-3b）。
3. **候选副作用挪到上线边界**：取消提案、写指标 stale、文档下线改在 `go_live` 时执行，按两代原点清单的差异结算；候选作废时标记 `not_published`；最后一个分类降级后的 `switch` 同样执行上线副作用（D12-7）。
4. **评测识别与证据令牌用途**：`is_eval` 以 `bind_generation` 为准；令牌升级到 v2，增加 `purpose`，REST 只接受 `runtime`（D12-6）。
5. **D1 标记与清理**：`d1_marked` 按本次写入判定；首次 `adopt` 与独占 `switch` 都要求带此标记；retention 名额先留给指针（D12-4/5）。
6. **源状态与上传进度**：`/source-status` 增加 `serving_commit` 与 `candidate_commit`；被放弃的候选不计入（D12-7）。
7. **种子退化实测**：`adopt` 前附召回对比（D12-3b）。

以下 v15 修订说明保留作历史。

**v15 修订说明**：十四轮评审确认单指针方向成立；跨代归因、Milvus 扇出已不再适用，主代与 `describe` 四入口已闭合。v15 补齐五处契约：

1. 首次发现的键按 D10-4(2b) 解析裁定（D10-4(5)、D10-5）。
2. 召回可见性统一谓词：文本、向量、图扩展、证据签发共用一个谓词；独占模式下 `hide_docs`/`seed_only_docs` 让位于该谓词，并新增不变式 `structured_categories ⊆ adopted ∪ degraded`（D12-3b）。
3. 候选就绪与上线分工：自动复核计时移到指针切换时；`source_status`、冻结边界、`BuildView`、上传进度区分候选与在服（D12-7）。
4. 评测绑代：`serving_generation` 为唯一读代来源，评测内召回、表详情、SQL、签验共用候选代；降级改为比较后写入（D12-5/6）。
5. D1 标记的存储与写入时机、保护集合优先级与 retention 名额（D12-4/5）。

以下 v14 修订说明保留作历史。

**v14 修订说明（方向调整，维护者 2026-12-09 拍板「构建不推进指针」）**：十三轮评审指出 v12 引入的「独占分类在新构建未复核时继续读旧代」导致按分类分代读取，进而带出跨代向量得分不可比、同 ref 跨代 RRF 累加、证据令牌绑定请求级代（`project_context.py:725-753`）、按代查 Milvus 突破 ADR-0002 每次检索 5 次往返上限等问题。v14 改为：

1. **独占项目的构建不推进指针**：有任一 `adopted` 分类时，新构建发布为候选代；只有全部 `adopted` 分类在候选代通过准入后，才由显式 `adopt`（或 `switch`）推进指针。
2. **每次请求只读指针代**：删除 v12–v13 的分组分代读取（原 D12-3b 分片部分）与多代检索（原 D12-7）；`read_decision` 只决定模式与源文档可读性，不再选代。
3. **保留 v13 已闭合项**：主代即指针、`describe` 四入口传代、`abandon` 统一资格、零候选降级、分类状态门控。
4. **补齐第 1 条三处规则与表详情缺口**（D10-7、D12-6）。

以下 v13 修订说明保留作历史。
关联：spec #683（语义本体化）、ADR-0003（知识代）、ADR-0007（Ossie 交换）、ADR-0009（git 覆盖与纠错）、ADR-0013（统一知识演化）、ADR-0015/0016（分级审批与决策表）
范围：仅 warehouse 型项目；document 型项目不动。

**v13 修订说明**：十二轮评审确认第 3、4 条已闭合，剩三条主阻塞与两条实现旁路。v13 只改这五处：

1. **裁定的唯一写入语义**（D10-1/4/5/6/D5）：`resolved_by` 只存 `adjudication_id`；全系统只有两个写入点——裁定创建时绑定当前活动快照、冻结继承时写新快照。扫描页与复核只能写 `status` 与观察证据，禁止碰 `resolved_by`。首次发现的键在裁定创建时即绑定，不等重冻结。
2. **主代跟随显式切代**（D12-3b）：`generation_main` 优先取指针代（可读且未放弃），仅当指针不可读时才取最新合格代。显式 `switch`/回滚后表列表、详情、结构化召回立即跟随。
3. **分组过滤只排源文档**（D12-3b/6）：`source_doc_allowed(doc) = doc.generated or read_decision(doc.category).source_doc_readable`；派生投影永不因独占被过滤。表详情改为逐条文档判定，废弃整表 `structured_documents` 二选一。
4. **多代检索与归因**（新增 D12-7）：召回按 `(category, generation)` 对查询、过滤在 `LIMIT` 前；Milvus 按代分别查；每条命中记录其实际代，归因不得整批复用 `result.generation`。
5. **`describe` 调用面补全**（D12-6/§4）：补 `query_api._partition_analysis`、`sample_api._table_metadata` 两个线上入口。

---

## 0. 一句话

**md 业务文档是迁移输入，不是运行时知识源。** 逐分类手动跑完整迁移、把陈述结构化进本体并经人工审批发布后，该分类的运行时检索只走结构化数据；源业务文档在该分类退出检索，但结构化规则渲染出的派生投影继续可检索。新增/变更文档走增量（末期交付）。

**独占是逐分类的**：范围 = 项目 `structured_categories`；不在其中的分类保持文档可读。

---

## 1. 现状核查（v17，全部核实到行）

| 断言 | 核实结果 | 证据 |
|---|---|---|
| 迁移页只读覆盖率与冻结矩阵 | 成立 | `MigrationPage.tsx:54,72,139-160,254-264` |
| Disposition 取值 / 优先级 | `conflict(4)>expressed(3)>kept_in_doc(2)>no_slot(1)>deferred(0)` | `coverage.py:29,87-93` |
| 现有 `statement_key` 含 `section_ref` | `identity(section_ref, normalized_text)` | `coverage.py:329` |
| `expressed` 怎么产生 | 仅 `noop`+`definition_basis=="published"`+version+quote | `coverage.py:519-536` |
| 复扫替换该 unit 陈述行 | 先 `delete` 再插入 | `coverage.py:284-322` |
| `record_batch` 已在单事务内 | `BEGIN IMMEDIATE` 写三处 | `coverage.py:262` |
| 准入门槛 / 空分母 | `ratio=(expressed+kept_in_doc)/denominator`；`None→empty_denominator` | `retrieval_gate.py:44-69` |
| 健康项按文档聚合 | `summarize()` 按 doc_ref 计 `unscanned_documents` | `coverage.py:101-107` |
| `/coverage` 只给聚合、默认跟指针 | `GET /coverage→CoverageReport` | `coverage_api.py:15-32` |
| 冻结三态 | `document_authority/frozen/structured_authority` | `source_freeze.py:37-39` |
| sweep 按配置分类+排除 ref | `doc_source_categories`、`published_generated_origins` | `discovery_doc_source.py:961-1010` |
| sweep 出错仍取 next_cursor | 无条件 `cursor=result.next_cursor` | `discovery_runner.py:1389` |
| current_project 默认绑指针 | `values[GENERATION_KEY]=pointer.generation` | `project_context.py:863,898` |
| 构建发布推进指针 | `pointer.generation=generation` | `knowledge.py:2600-2618` |
| 清理只保指针+最新 retention | `keep={pointer}∪最新 retention` | `knowledge.py:2683-2725` |
| 清理有 `deleting` 认领标记 | 是 | `knowledge.py:2705` |
| switch 改变生产读代 | switch 后检索旧代 | `test_generation_window_integration.py:124` |
| switch 在写事务内校验目标 | 是 | `app.py:1128` |
| 评测早返回 | 只读评测凭据覆盖模式 | `project_context.py:669-681` |
| 输入清单 `DOCUMENT_UNITS` | 排除 generated/metrics.md；index 按 section | `coverage.py:36-47` |
| `SDAChunk`/向量无 generated | 是 | `document_stage.py:64-83,110-116` |
| 规则投影 `generated=true` | 是 | `canonical.py:165-178` |
| `describe` 默认绑指针代 | `_project_settings(...)`→`from_values`→`read_graph` | `knowledge.py:3052-3054` |
| **表详情按整表布尔二选一** | `structured_documents` 用 `all(d…)` 整表判定，A/B 同表不可分 | `knowledge.py:3139-3146,3190-3196` |
| **`query_api` 直调 describe** | `_partition_analysis` 无代 | `query_api.py:563-578` |
| **`sample_api` 直调 describe** | `_table_metadata` 无代 | `sample_api.py:104-113` |
| **归因整批复用单代** | `generation=result.generation` 写给每条命中 | `retrieval_attribution.py:121-139` |
| 默认项目不合并 ProjectSetting | 仅非默认项目 `values.update(...)` | `project_context.py:863-892` |
| SQL 取证无过滤、缺证回退 | 是 | `sql_validation.py:186-191,867-885` |
| 原文 HTTP/MCP 共用 | `document_api.py:155-196,289,449`；`skill.py:67-78` | — |
| 水位主键 / 迁移文件 | `(project_id,generation,doc_path,chunk_ref)`；`0070_...` | `db.py:1200-1210` |
| 构建发布事务内启动复核计时 | `publish_auto_reviews` 在发布事务内调用 | `knowledge.py:2632`；`corrections.py:797` |
| 上传抽取按成功构建选代 | `_published_builds` 不看指针 | `upload_extraction.py:471-483` |
| 种子文档末端按 doc_id 删除 | `seed_only_docs` 进候选，融合前删除 | `knowledge.py:3594-3611,3978-3983` |
| retention 名额含指针 | `keep={pointer}` 后补满 retention | `knowledge.py:2683-2700` |

---

## 2. 概念

- **源业务文档**：`knowledge/` 下的 md，`generated=false`。
- **派生投影**：结构化数据渲染的 markdown，`generated=true`，保留可检索。
- **快照 `snapshot_id`**：一次冻结的唯一身份；同代可有多个快照。
- **义务键**：`sha256(doc_ref + "\x00" + 归一化陈述文本)`，与 `section_ref`/`chunk_ref` 解耦。
- **终态裁定**：`revoked/merged/non_semantic`，项目级、永久、可 `reopen`。
- **分类状态**：`pending/adopted/degraded`，独占读的硬门控。
- **服务代**：生产请求只读指针代，评测请求读绑定代；独占项目的新构建只是候选代，经 `adopt`/`switch` 执行 `go_live` 才上线。

---

## 3. 设计决策

### D1 `generated` 下沉到 chunk 与向量元数据

`document_stage.py` 生成 `parts` 时写父文档 `generated`，`add_vectors` 元数据同带。过滤只作用于 `generated=false` 的源文档；派生投影在任何分类状态下都保留（D12-3b）。

### D2 不全局删除处置值

`kept_in_doc`/`no_slot` 不再作为准入结果：准入只认 `expressed` 与终态裁定；manifest 直接升版，不做 v1 兼容读，存量覆盖数据重扫生成。

### D3 完成判据（逐分类，对冻结清单与义务集）

- **(a) 扫描完整**：`有效扫描义务 = {活动快照清单 | kind∈{chunk,section,forced_include}} − {hash_semantic 豁免}`，全部 `scan_state=done`。
- **(b) 义务全兑现**：`effective = obligation_set − adjudicated_removed` 非空，且每项在本代有 `expressed` 观察（前代不算）。
- **(c) 零义务有裁定**：`effective` 为空且有绑定 `(project_id, snapshot_id, category)` 的 `empty_category` 裁定。
- **(d) 义务全结**：本代 `migration_obligations` 每行 `settled`（观察或 `resolved_by`）。

(c)(d) 仅在 (a) 成立时有效。**(b)(d) 的「已裁定」一律读 `resolved_by`**（D10-8）。

### D4 同源清单

扫描、续跑、D3 全部从活动快照的 `migration_units` 读取。

### D5 复核与去向

复核绑发布成功的目标代；切代另开复核；重试绑原目标代。复扫未返回的已知陈述保留待处置（除非已有 `resolved_by`）。`expressed` 只来自目标代有效 `noop`。**复核只写 `status` 与观察证据，不写 `resolved_by`。** 拒绝/撤回/未发布保持待处置并出现在 D9。

### D6 不做 `rule_version` 自动重推

只记录规则指纹；重跑手动，绕过增量跳过。

### D7 统一准入（与 D12 合并）

`migration_admitted(generation)` 见 D11，四个入口全调用。**恢复独占只由显式 `adopt` 触发；失去准入自动降级并告警；自动降级只降不升。**

### D8 跨代增量后置

首期不改水位主键；跨代增量整体留 P3。

### D9 迁移状态接口

```
GET /api/v1/migrations/{snapshot_id}/status
→ { snapshot_id, generation, snapshot_hash, parent_snapshot, overall,
    categories:[{ category, scope, input, obligations, effective, adjudications, status, blockers }],
    read_decision:{ generation, mode, source_doc_readable, reason, category_state } }
```

省略 `category` 的读决策形态见 D12-3b。

### D10 P1 快照、义务集、失败续跑、裁定（契约）

**(1) 五张迁移专用表**

```
migration_manifests(
  project_id, snapshot_id, generation, snapshot_hash,
  parent_snapshot NULL, snapshot_at_ns, categories JSON, exclusions JSON,
  run_id, created_by, state,            -- frozen|scanning|scanned|abandoned|superseded
  admitted_at NULL, superseded_at NULL )

migration_units(
  project_id, snapshot_id, category, doc_ref, unit_ref NULL,
  kind, fingerprint, scan_state, observed_at_ns )

migration_obligations(
  project_id, snapshot_id, doc_ref, obligation_key,
  origin_snapshot,
  status,                               -- unsettled|expressed|adjudicated
  resolved_by NULL )                    -- 仅 adjudication_id，不存观察证据

migration_adjudications(
  project_id, snapshot_id NULL,          -- 终态裁定 snapshot_id 为空（项目级）
  id, category, kind,                    -- empty_category|revoked|merged|non_semantic|hash_semantic
  doc_ref, obligation_key NULL,
  unit_ref NULL, reviewer_id, reason, created_at,
  scope,                                 -- snapshot|project
  active )

migration_generation_state(              -- 代级生命周期，与 manifest 解耦
  project_id, generation,                -- PK
  abandoned_at NULL, abandoned_by NULL, abandon_reason NULL,
  created_at )
```

`migration_generation_state` 独立存在的原因：可读的旧构建可能从未冻结（无 manifest）；同一代可有多个快照；放弃必须对「代」持久。

**(2) 义务键：文本锚**

- `obligation_key = sha256(doc_ref + "\x00" + normalized_text)`；不含 `section_ref`/`chunk_ref`。
- 章节移动、编号变化、chunk 重切不改键。同文档重复陈述折叠为一条（保守）。
- 证据匹配：目标代观察的 `unit_ref` 属于活动快照且 `fingerprint` 一致，且文本一致；`section_ref` 不同不阻断。
- **跨文档移动（doc_ref 变）不自动匹配**：旧键按兜底保留，由维护者用终态裁定结清。

**(3) 重冻结的身份与失效边界**

- 身份 = `snapshot_id`，内容指纹 = `snapshot_hash`；同代多快照，相同输入重冻结产生新 `snapshot_id`、可相同哈希。
- 每代最多一个活动快照；重冻结旧快照 `superseded`，其扫描进度/`empty_category`/`hash_semantic` 按快照失效并留审计。
- 冻结行不可变；`hash_semantic` 只扣有效扫描义务。

**(4) 义务继承：并集 + 冻结时解析**

`obligation_set(G)` 在冻结时写入：

1. **并集继承**：取项目**全部保留快照**的 `migration_obligations` 行，按 `(doc_ref, obligation_key)` 去重。
2. 对每个键，**冻结时**解析初始结算并写入本快照行：
   - a. 任一来源行的 `resolved_by` 指向 `active=true` 的项目级终态裁定 → `settled`，`resolved_by=<id>`；
   - b. 否则，若存在 `active=true`、`scope=project`、`kind∈{revoked,merged,non_semantic}` 且 `(doc_ref, obligation_key)` 匹配的裁定 → `settled`，`resolved_by=<id>`（**首次裁定在此生效**）；
   - c. 否则若来源 `resolved_by` 指向已 `reopen` 的裁定 → `unsettled`；
   - d. 否则 `unsettled`。
3. 加入本代活动快照清单内每个 unit 在本代 `coverage_statements` 已观察到的陈述（文本锚归并）。
4. 加入「unit 已不在清单、但仍未结」的行。
5. **首次发现的键**：扫描页提交时同事务写入本代义务集，初始结算按本节第 2 步的 (2b) 解析：已有同键有效的项目级终态裁定时写 `settled` 与该 `resolved_by`，否则为 `unsettled`。

一旦写入，本快照的 `resolved_by` **不再随裁定表变化**。N 窗口：仅当某义务行在后继快照已有同键副本时才可回收；`migration_obligations` 保留期独立（默认 N ≥ 10）。

**(5) 扫描页原子提交**

同一 SQLite 事务内：① 校验 `snapshot_id`+`run_id`；② 写新发现义务（初始结算按 D10-4(2b) 解析）；③ 合并本页观察；④ 更新已有行的 `status` 与观察证据（已有绑定的 `resolved_by` 保持不变）；⑤ 本页 unit 置 `done`。任一步失败整页回滚、`scan_state=failed`、游标停在本页。

**(6) 合并、可更新、保留未重现项**

按 `(doc_ref, obligation_key)` 合并：新观察更新 `status` 与观察证据（`observed_at_ns` 大者胜）；复扫未返回的已知陈述保留并回到待处置。**复扫与复核只能改 `status` 与观察证据，不得修改 `resolved_by`**：已 `settled(adjudication)` 的行即使本页重新观察到，也保持裁定结算，观察仅入审计。

**(7) 终态裁定的跨代效力、创建绑定与重开**

- **创建即绑定**：`create_adjudication(kind∈{revoked,merged,non_semantic}, doc_ref, obligation_key)` 在**同一写事务**（`BEGIN IMMEDIATE`，与扫描页提交串行；忙等待超时返回 409 可重试，不部分写入）内插入 `active=true, scope=project` 的裁定，并按下列规则绑定：
  - **绑定范围**：项目内**所有代**的活动快照（每代至多一个）中同键的义务行；指针代与候选代一视同仁。
  - **唯一有效裁定**：同一 `(project_id, doc_ref, obligation_key)` 至多一条 `active=true` 的项目级终态裁定（部分唯一索引）；已有有效裁定时创建被拒（409），须先 `reopen` 再裁定。
  - **目标行不存在**：只插裁定、不建义务行；该键日后被扫描首次发现时，扫描页提交同事务按 D10-4(2b) 直接写 `settled` 与该 `resolved_by`。
  - **目标行已绑定**：只可能绑定的是已 `reopen` 的旧裁定（因唯一有效约束）；此时**替换**为新 `id` 并写审计，这是 `resolved_by` 在冻结之外唯一允许被改写的情形。
  因此首次裁定立即对现有活动快照生效，不必等重冻结。
- **永久跨代**：后续冻结按 D10-4(2a/2b) 继承为 `settled`、不计入有效集、不阻塞。
- **审计**：记录 reviewer、时间、理由、原快照。
- **重开**：`reopen` 置 `active=false` 并写审计；**不改任何已冻结快照的 `resolved_by`**；只在下一次冻结的继承解析中回 `unsettled`。
- **作用域**：`empty_category` 与 `hash_semantic` 是**快照级**，重冻结即失效；三类终态裁定是项目级。

**(8) 裁定效力解析（唯一入口）**

```
adjudication_effective(snapshot_id, doc_ref, obligation_key) =
    migration_obligations(snapshot_id, doc_ref, obligation_key).resolved_by

reopen(adjudication_id):
    migration_adjudications[id].active = false        # 写审计
    # 不动 migration_obligations.resolved_by
```

D3(b)(d)、D11 准入、复扫结算、复核晋升**全部**调用该函数；任何代码路径禁止用裁定表 `active` 直接判断某快照是否已结算。

---

### D11 P2 准入契约

**(1) 内部明细**：`admission_detail` 从活动快照 `migration_units` + `coverage_scans` + `migration_obligations`（`resolved_by`）+ 快照级裁定计算，不改公开 `CoverageReport`。

**(2) 准入分母**：只用 `effective(G)`；`summarize()` 与 `/coverage` 保持原口径仅展示。

**(3) 真值表**

| 条件 | 结果 |
|---|---|
| D3 不满足 | 拒绝 |
| D3 满足，旧 gate 无 blocker | 通过 |
| D3 满足，`empty_denominator` | 豁免（仅当 D3(c) 有效裁定） |
| D3 满足，`unscanned_or_incomplete` | 豁免（仅当 `missing_units` 为空且未扫原因 ∈ {`no_unit`,`out_of_scope`,`hash_semantic`}） |
| 两条同时出现 | 各自评估，剩余为空才准入 |
| 其余（`missing_evidence`/`stale_overrides`/`drifted_sections`/`unattributed`） | 拒绝 |

**(4) 冻结三态谓词**

| 冻结状态 | 独占准入 |
|---|---|
| `document_authority`（含无记录） | 拒绝 |
| `frozen` | 允许读；写仍被拦 |
| `structured_authority` | 允许 |
| 读取失败 | 拒绝 |

---

### D12 P2 读决策、分类状态、放弃与原文（契约）

**(1) 分类状态持久化**

`ProjectSetting` 键 `migration_category_state`：

```
{ category: { state: "pending"|"adopted"|"degraded",
              generation, reason, updated_at, updated_by } }
```

- `pending`：从未接管。`adopted`：已显式 `adopt`。`degraded`：曾 `adopted` 后失去准入。
- 只有 `adopt` 能置 `adopted`；准入恢复不自动升回。
- **默认项目不合并 ProjectSetting**（`project_context.py:863-892`）：读取必须显式 `db.get(ProjectSetting, (project_id, "migration_category_state"))`；`adopt` 与自动降级在各自写事务内**重读整行 JSON 后合并**，只改自己那个分类。

**(2) 独占模式、构建发布、读代与用途**

- **独占模式**：`exclusive = (adopted ∪ degraded) ≠ ∅`，最后一个分类降级也不退出；只有 `release` 把 `adopted ∪ degraded` 清空才退出。独占模式下旧 rollout（`project_context.py:1002-1043`）与旧 gate 隐藏判定（`retrieval_gate.py:88`）不参与运行时可见性。
- **构建不推进指针**（`knowledge.py:2600-2640`）：发布事务取得写锁后读 `migration_category_state`；独占模式下新代只作候选，指针不动，`Build.go_live_settled=false`。非独占项目发布即上线，同事务执行 (7) 的 `go_live` 并置 `go_live_settled=true`。
- **读代与用途是两个独立参数**：
  - `read_generation(ctx)`：存在 `bind_generation` 绑定时取绑定代，否则取指针。后台抽取、覆盖率 sweep 也会绑代（`upload_extraction.py:781-788`、`discovery_runner.py:1365-1386`），它们只是读代，不是评测。
  - `purpose(ctx) ∈ {runtime, evaluation}`：只由已验证的评测来源设置为 `evaluation`：MCP 只读评测上下文（`app.py:1996-2012`，可无绑定代）、经验证的会话评测标记（`/conversations/ask` 的 eval 轮次，`conversation_api.py:1564-1577,1775` 登记、`app.py:2015-2034` 的 `resolve_eval_binding` 分支解析，可无绑定代）、REST SQL 评测（`query_api.py:667-679,715-722`）；其余一律 `runtime`。用途与读代独立解析，评测未绑代时读指针但仍不触发降级。
- `read_generation` 不 eligible 时返回 503。`read_decision` 不选代：

```
read_decision(category, g, purpose):
    state = category_state(category)
    may_degrade = purpose == runtime and g == ptr
    if not eligible(g):
        if may_degrade and state == adopted: degrade_cas(category, g)
        return {None, unavailable, false, no_readable_generation}     # 503
    if not exclusive or state not in {adopted}:
        return {g, hybrid_or_configured, true, reason(state)}
    if migration_admitted(g, category): return {g, structured, false, admitted}
    if may_degrade: degrade_cas(category, g)
    return {g, hybrid, true, admission_lost}
```

可见性只由分类状态决定，与设置列表解耦（见 3b 不变式）。

**(3) 状态表**

| 场景 | 读代 | 模式 | 该分类源文档 | reason |
|---|---|---|---|---|
| 读代不可读/已放弃 | 无 | unavailable(503) | 不可达 | `no_readable_generation` |
| 非独占，或分类为 `pending` | 读代 | 配置值 | 可读 | `non_exclusive`/`no_admitted_generation` |
| `adopted` 且读代准入 | 读代 | structured | 不可达 | `admitted` |
| 独占·新构建待上线 | 指针（旧代） | 不变 | 不变 | 候选不在服 |
| `adopted` 失去准入，或 `degraded` | 读代 | hybrid | 可读 + 告警 | `admission_lost` |

**(3b) 召回可见性与设置不变式**

- **不变式（双向）**：独占模式下 `structured_categories = adopted ∪ degraded`。两个设置写入口（`project_api.py:682-689`、`app.py:665-675,830-869`）在同一写事务内重读分类状态并校验合并后的配置：加入 pending 分类返回 409；**移除 adopted/degraded 分类返回 409**，必须走 `release(c)`。`adopt` 在同事务内加入列表，`release` 在同事务内移出。
- **首次接管**：列表为空（旧语义表示全部分类参与）或只含 c 时，首次 `adopt(G,c)` 在同事务内改写为 `[c]` 并审计；含其他分类时返回 409。迁移页在接管前列出将恢复可读的分类，由维护者确认。
- **隐藏集合**：`hidden = {c | read_decision(c, g, purpose).source_doc_readable = false}`，只含在读代上准入的 adopted 分类。每次请求入口算一次，全文、向量、图扩展、证据签发、原文读取共用。
- **统一谓词**：`chunk_visible(n) = coalesce(n.generated,false) OR NOT coalesce(n.category,'') IN $hidden`，与 `excluded_source` 取 AND；全文 WHERE（`knowledge.py:3674-3686`）、Milvus predicate（`:3697-3729`）、图扩展（`:3819-3844`）都在 LIMIT 前应用。
- 独占模式下 `hide_docs` 不移除 `docs` scope；`seed_only_docs` 置空；末端按 `doc_id` 删除（`:3978-3983`）不执行。
- **证据签发**：`_section_pointers`（`:3016-3041`）同一查询返回目标文档 `category/generated` 并按谓词过滤；`_attach_evidence_pointers` 直接签发分支（`:3326-3338`）用同一映射过滤 `knowledge_refs`。不新增存储往返。

**(4) 显式动作与代资格**

```
eligible_generation(g) =
    generation_is_readable(g)
    and not exists(migration_generation_state(g).abandoned_at)
    and (not exclusive or g.d1_marked)
```

- **D1 标记**：`KnowledgeGeneration.d1_marked`（新列，默认 false），发布事务内按本次写入判定：本次写入的全部 chunk 与向量都带 `generated` 时为 true。增量构建也为新代重写全部 chunk 与向量元数据（`knowledge.py:2528-2552`、`document_stage.py:97`、`stage_contract.py:179`）。存量代为 false，接管前直接全量重建。
- `all_admitted(G) = ∀ c ∈ adopted : migration_admitted(G, c)`，在动作的写事务内重读。

| 动作 | 前置 | 效果 |
|---|---|---|
| `adopt(G, c)` | `G.d1_marked`；`eligible(G)`；`migration_admitted(G, c)`；`all_admitted(G)`；满足 (3b) | c 置 `adopted` 并加入列表；G ≠ 指针时执行 `go_live`；审计 |
| `switch(G)` | `eligible(G)`；独占时另需 `G.d1_marked` 与 `all_admitted(G)`，否则 409 | 改指针；**每次实际换指针都按 (7) 结算两代差异（含恢复结算）**；G 的构建 `go_live_settled=false` 时另外消耗候选待办（`pending_auto_reviews`、修订锁），与当前是否独占无关 |
| 回滚 | 同 `switch` | 同 `switch`，按 (7) 的差异结算 |
| `release(c)` | c 为 `adopted` 或 `degraded` | c 置 `pending` 并移出列表；`adopted ∪ degraded` 清空时退出独占；**不处理候选**——候选仍待上线，下次 `switch` 时照常执行 `go_live`；审计 |
| `abandon(G)` | `G ≠ 指针`，非 `deleting` | 写 `abandoned_at`；执行 (7) 的候选作废；审计；不可逆 |

**(5) 原子性、降级与保留**

- 所有动作与准入复核在同一 SQLite 写事务（`BEGIN IMMEDIATE`）内完成。
- **`degrade_cas(c, g)`**：写事务内重读，只有指针仍为 g、c 仍为 `adopted`、且 c 在 g 上仍不准入时才写 `degraded`。只有 `purpose=runtime` 且读代等于指针的请求会调用。
- **保护集合**（先剔除 `abandoned`；指针不可放弃）：
  - `R`：先放入指针，再按 `created_at` 从新到旧补入未放弃的代，补满 retention（与 `knowledge.py:2696-2701` 一致）。
  - `C`：独占模式下，比指针新、eligible、`go_live_settled=false` 的最新一个候选。
  - `B`：独占模式下，比指针旧、eligible 且 `all_admitted` 的最新一个代。
  - `keep = R ∪ C ∪ B`。
- `prune_generations` 在认领写事务内重读代状态、分类状态和指针，重算 `keep` 后写 `deleting`；被认领的候选同事务执行候选作废。认领先提交时，后到的 `switch`/`adopt`/`abandon` 一律拒绝。
- 清理先删 Neo4j 再删 Milvus；半删代标记不可读，重启幂等补删。

**(6) 评测、证据令牌、原文与预览**

- **统一读代**：召回、`describe` 四个入口、SQL 分区（`query_api._partition_analysis`，实际位于评测绑定内时取绑定代）、评测 SQL（`query_api.py:715-722,1049-1056`）、MCP `read_document`（`app.py:1515-1532`）、证据签发与验签都用 `read_generation(ctx)`；任何入口不得硬写指针。
- **证据令牌 v2**：签名载荷 `retrieval-evidence-v2` 增加 `purpose`（`project_context.py:725-776`），签发取 `purpose(ctx)`。验签：REST 文档路由（`document_api.py:150-163,449-478`）固定只接受 `runtime`；MCP 包装层按可信上下文传入期望用途。v1 令牌一律拒绝。
- `structured` 评测采样要求读代满足 D11 且分类为 `adopted`，否则拒绝。评测不改指针，不写分类状态。
- **原文读取按文档分类判定**：`document_api` 的 `purpose=runtime` 读取对目标文档套用 (3b) 的 `chunk_visible`（以文档 `category/generated` 判定）；degraded、pending 分类的源文档可读，读代准入的 adopted 分类源文档不可达。`manual_browse` 走管理入口并需授权，可读所有源文档。独占下 `skill.py` 不对隐藏分类发起签名源文档读取。
- **拟接管预览**（新增，只读）：`preview_adopt(G, c)` 以 `hidden' = hidden(G) ∪ {c}` 计算 c 的审定题与 3–5 个非目标问题的前 5 条，与当前读法对比；不写指针、不写分类状态、不签发证据令牌。首次接管 c 时 c 仍为 pending，普通评测照常按 pending 读取，不受影响。
- `knowledge.describe` 增加独立 `generation` 关键字参数，与 `project_id` 并存；读代不可用时 REST 503、MCP 报错；表不存在 404。
- **表详情逐条判定文档**（`knowledge.py:3084-3196`，含摘要分支）：去掉整表 `structured_documents`，按 (3b) 谓词过滤；`document_count` 与摘要分支同口径；证据指针签发前过滤。

**(7) 候选就绪、上线、回滚与作废**

构建成功只表示「候选就绪」，`go_live` 才算上线。非独占项目在发布事务内直接执行 `go_live`。

**两个提交边界**：

| 边界 | 同一事务内提交 |
|---|---|
| 候选就绪（发布事务） | `KnowledgeGeneration`（含 `d1_marked`）；`Build.status=succeeded`；`Build.source_manifest` 确认；新增/修改文档的抽取任务入队（只产出绑定候选代的提案）；`Build.pending_auto_reviews={concept/metric id: rev}`；`go_live_settled=false` |
| 上线 `go_live(P→G)`（`adopt`/`switch`/回滚事务） | 改指针；按差异结算的下线事件与项目级副作用；`publish_auto_reviews`；修订锁更新；`go_live_settled=true` |

候选就绪事务崩溃后重试不会漏抽取；上线事务崩溃后重试不会漏下线。两者各自可验证。

**差异来源**：使用 P、G 两代构建的 `Build.source_manifest`（条目含 `path/doc_ref/sha256`，`db.py:383`、`knowledge.py:2171-2180`），可表达新增、修改、删除、重命名；不用 `generated_origin_manifest`。任一端清单缺失或删除判断不可信时，沿用现有保护（`knowledge.py:223-252,362-416`）：不登记删除。

**上线副作用**（按 P→G 的差异）：
- 删除/重命名旧路径：取消关联的普通 pending 提案（保留历史）、建立弃用提案、把关联指标标 `stale`（`knowledge.py:1887-1928`、`corrections.py:1997-2034,2085-2097`）。
- 对 G 的构建调用 `publish_auto_reviews`，读 `pending_auto_reviews`；映射为空也调用，以关闭符合条件的 `reverted` 复核；七天复核期从切换时刻起算。
- 上线跳过的中间候选不单独结算，差异直接按 P、G 两端算。

**每次换指针的恢复结算**（`adopt`/`switch`/回滚/首次上线一律适用，不论目标代是否曾在服、`go_live_settled` 取何值）：差异中文档 D 在目标代「新增」或以原路径恢复时：
- 已取消的提案保持取消，不复活（保留历史）。
- 因 D 删除而写入的 `stale`：在同事务内按**当前服务代**重新判定该指标的全部 stale 原因；只有删除原因消失、且没有其他来源的 stale 原因时才清除，其他来源的告警保留。
- 因 D 删除而建立、尚未审批的弃用提案：原因消失时置为 `superseded`；已审批的不动。
- 典型序列：上线删除 D 的 G1 后，在 Git 恢复 D 再构建并首次上线 G2，G1→G2 的差异是新增 D，同样执行上面三条；不限于回滚到曾在服的代。

**修订锁（提案级）**：
- 现有 `ReviewState.status` 只有 `none/pending_review`（`provenance.py:81-85`），不扩展它。新增提案 `gate_report.unpublished_lock = {revision_refs, commit, candidate_builds: [...]}`：自动提案写入 Git（`auto_applied`）时**立即建锁**，此时 `candidate_builds` 可为空；进入某个候选的 `pending_auto_reviews` 时把该构建加入集合（仅用于审计与结算定位）。
- 重叠检查（`corrections.py:761-793`，提交入口 `:1750`、应用入口 `:3536` 同用）在 `include_unpublished` 分支改为：锁存在、修订尚未随任何 `go_live` 上线、**且该键在 HEAD 的当前值仍等于本提案写入的值**时阻塞，与 `candidate_builds` 是否为空无关。这保住 `test_approval_tiering.py:830` 的同键 409 语义。
- 解锁有三种，提交入口与上线结算共用同一判据：(a) 携带该修订的构建 `go_live`，修订进入正常 `auto_review` 流程并删除锁；(b) 提案被撤回且其修订已不在 HEAD；(c) 该键在 HEAD 上已被后续修订（含源目录人工覆盖，`source_directory.py:459`）改成其他值，锁随即失效并审计，人工覆盖优先；此后对 A 的结构化撤回按现有规则报冲突（`corrections.py:3998`），不另做处理。
- 候选作废（`abandon`/清理认领）只从 `candidate_builds` 移除该构建，**不解锁**：修订仍在 Git，下一次构建会再次带上它。
- 被跳过但仍 eligible 的旧候选**仍可上线**（例如回滚到它）；上线时照常结算，不另设「已取代」状态。

**源状态与上传进度**：
- `/source-status`（`auto_build.py:313-365`）新增 `serving_commit`（指针代构建的提交）、`candidate_commit`（保护集合 `C` 中那个候选的提交，可为空）与布尔 `candidate_pending`（`C` 非空）。`state` 判定顺序：先保留现有分支——HEAD 的构建运行中/排队 → `building`/`pending`，自动构建关闭导致批次挂起 → `pending`、`due_in_seconds=null`、`error="auto_build_disabled"`（与 `test_auto_build.py:254`、ADR-0015 挂起语义一致），HEAD 最近一次构建实际失败 → `failed` 并在 `error` 带构建错误（`auto_build.py:346-348`、`code-standards.md:418`、`SourcePage.tsx:43-54`），从未构建 → 现有空态；**只有 HEAD 已有成功构建时**才按提交匹配：等于 `serving_commit` → `effective`（同提交重建出候选时 `candidate_pending=true`），否则等于 `candidate_commit` → `candidate_ready`，否则 `pending`。**删除**「最新成功构建等于 HEAD 即 effective」的回退分支（`:357`）。被放弃、被认领、已上线过的旧代都不会成为 `candidate_commit`。
- **上传进度**按上传任务判定，不比提交：任务记录了 `build_id` 与 `generation`（`upload_extraction.py:243-285`）。该任务文件版本被某个构建覆盖、且该构建的代就是服务代或服务代的后继上线代时显示完成；被候选覆盖但未上线时显示「已构建，待上线」。一次构建合并多次上传时，各任务按自己被覆盖的构建判定（`UploadProgress.tsx:64-69,103-110`）。
- 冻结边界（`source_freeze.py:451`）取 `serving_commit`。
- `BuildView`（`app.py:973`）新增 `generation`、`live`、`go_live_settled`；`/generations` 已有 `current`，不改。
- `test_generation_window_integration.py:124` 的断言属于非独占路径，保留；另补独占窗口用例。

---

## 4. 变更清单

**P1（手动迁移，保持 hybrid）**

| 文件 | 动作 |
|---|---|
| `db.py` + 新迁移 | 5 张迁移表；`migration_obligations` 不级联删；`migration_generation_state` |
| 迁移入口 + `discovery_doc_source.py` | 增 | 活动快照分页；单页原子提交；失败停页；`run_id`+`snapshot_id` 防迟到写 |
| `coverage.py:284-322` | 改 | 文本锚合并 + 可更新 + 保留未重现项 + 不动 `resolved_by` |
| 新模块 | 增 | 文本锚键、并集继承（冻结时解析 `resolved_by`）、`create_adjudication` 绑定、D3、冻结/重冻结/漂移、`reopen`、`adjudication_effective` |
| `coverage.py:519-536` | 增 | 复核绑目标代转 `expressed`，按文本锚+指纹匹配；只写状态与证据 |
| 新路由 | 增 | `GET /migrations/{snapshot_id}/status` |
| `MigrationPage.tsx` | 改 | 状态 + 裁定/复核/重开 |

**P2（独占与回滚）**

| 文件 | 动作 |
|---|---|
| `document_stage.py:64-83,110-116` | 改 | chunk/向量写 `generated` |
| `project_context.py:669-681,863,898,1011-1043` | 改 | `read_generation(ctx)` 与 `purpose(ctx)` 分离；`read_decision` 只定模式与源文档可读性，不选代；分类状态显式读 ProjectSetting |
| `knowledge.py:3139-3196` | 改 | 表详情逐条文档判定，废弃整表布尔 |
| `knowledge.py:2600-2640` | 改 | 取得写锁后读分类状态；独占模式下只提交候选就绪边界（`d1_marked`、`source_manifest`、抽取入队、`pending_auto_reviews`、`go_live_settled=false`），不推进指针、不启动复核；非独占同事务执行 `go_live` |
| `corrections.py:797` | 改 | `publish_auto_reviews` 由 `go_live` 按 `pending_auto_reviews` 调用，空映射也调用 |
| `knowledge.py:1887`、`corrections.py:2085` | 改 | 文档变更登记拆为两个提交边界：候选就绪时入队抽取；`go_live` 时按 P、G 两代 `Build.source_manifest` 差异取消提案、写 stale、建弃用提案；每次实际换指针都按当前服务代复核 stale 与未审批弃用提案（含首次上线的新代） |
| `corrections.py:761-793` | 改 | 重叠检查读提案 `gate_report.unpublished_lock`：修订未随 `go_live` 上线、且该键 HEAD 当前值仍等于提案写入值时阻塞；不扩展 `ReviewState` |
| `project_api.py:666-689`、`app.py:630` | 改 | 设置写入在同一事务内校验双向不变式：加入 pending 或移除 adopted/degraded 均 409；首次接管空列表改写为 `[c]` |
| `retrieval_gate.py:88`、`project_context.py:1002-1043` | 改 | 独占模式下旧 rollout 和旧 gate 不参与运行时可见性 |
| `project_context.py:725-753`、`document_api.py:150-163,449` | 改 | 证据令牌 v2 增加 `purpose`；REST 只接受 `runtime`，MCP 包装层传可信期望用途；v1 一律拒绝；原文读取按目标文档分类套用 `chunk_visible` |
| `auto_build.py:313-365` | 改 | 源状态增加 `serving_commit/candidate_commit` 与 `candidate_ready`；删除 `latest_success` 回退分支 |
| 新只读路由 | 增 | `preview_adopt(G, c)` 拟接管召回对比 |
| `upload_extraction.py:243-285`、`web/src/UploadProgress.tsx:64-110` | 改 | 上传进度按任务的 `build_id/generation` 是否被服务代覆盖判定，区分「已构建，待上线」 |
| `source_freeze.py:451` | 改 | 冻结边界取 `serving_commit` |
| `app.py:973` | 改 | `BuildView` 增 `generation/live/go_live_settled` |
| `knowledge.py:3819-3844,3978-3983` | 改 | 图扩展套用统一谓词；独占模式下跳过末端种子删除 |
| `query_api.py:667-722,1049-1056`、`app.py:1515,1996-2012` | 改 | 统一走 `read_generation(ctx)`；评测入口设置 `purpose=evaluation` |
| `db.py` + 新迁移 | 增 | `KnowledgeGeneration.d1_marked`、`Build.pending_auto_reviews`、`Build.go_live_settled` |
| `test_generation_window_integration.py` | 增 | 补独占窗口用例 |
| `knowledge.py:3547-3618,3674-3742` | 改 | 逐文档按分类判定；过滤写进 Cypher/Milvus 谓词，LIMIT 前生效（单代） |
| `knowledge.py:3016-3041,3315-3338` | 改 | `_section_pointers`/`_attach_evidence_pointers` 增 `allowed_doc_refs`，签发前排除源文档 |
| `knowledge.py:3044-3055` | 改 | `describe` 接受显式 `generation` |
| `table_api.py:274-400` | 改 | 表列表/详情进图前取 `read_generation(ctx)`；503/404 区分 |
| `query_api.py:563-578` | 改 | `_partition_analysis` 传 `read_generation(ctx)`（评测内为绑定代） |
| `sample_api.py:104-113` | 改 | `_table_metadata` 传 `read_generation(ctx)` |
| `app.py:1433-1438` | 改 | MCP `describe_tables` 同上 |
| `retrieval_gate.py` + 新准入 | 改 | D11 |
| `sql_validation.py:186-191` | 改 | 读代 + 逐文档过滤（匹配阶段）+ 策略进缓存键 |
| `concept_api.py`、`document_api.py:155-196,289,449`、`skill.py:67-78` | 改 | 详情/原文用途/指引 |
| `app.py` `switch_generation` + adopt/release/abandon | 改/增 | 独占 409；同事务；目标构建 `go_live_settled=false` 时一律执行 `go_live`；`unavailable→503` |
| `knowledge.py:2683-2725` | 改 | `migration_generation_state` + 认领复核 + abandon 生效 |
| `source_freeze.py` | 读 | 三态谓词接入准入 |

**P3（增量）**：水位改键、上传增量、自动复核，后置。

---

## 5. 分期（已定稿）

- **P1**：快照/文本锚义务集 + 手动分页扫描（单页原子/失败停页/续跑）+ 既有审批/发布 + 人工复核 + D3 + D9。运行时不变。
- **P2**：D1 下沉 + D11 准入 + D12 读决策/分类状态/构建不推进指针/逐文档过滤/abandon/原子性/原文/describe + SQL 边界。前置：ADR-0013。
- **P3**：D8 跨代增量 + 上传增量 + 自动复核。

---

## 6. 已拍板与待决

**已拍板（2026-12-08/09，维护者）**：
1. 裁定权限=项目维护者，经「迁移与冻结」页；记录绑定快照。
2. 独占后原文运行时一律不可达，仅人工浏览（`manual_browse`）。
3. 新内容「上传→增量迁移→可答」显式等待。
4. 终态裁定永久跨代生效；`reopen` 显式重开。

**仍待决（阻塞 P2 前）**：
5. **ADR-0013（2026-12-09 维护者拍板：按分类状态分流）**：跨表业务规则、专题口径、常见问题指南三类纠错提案，目标分类为 `adopted`/`degraded` 时写回结构化条目（本体规则/派生投影来源），不再生成 md diff；`pending` 分类照旧合并进 md 章节。P2 前修订 ADR-0013 并确认本体可表达这三类，不可表达项另开票。

---

## 7. 验收项（随票）

1. D3(b) 本代验证：稳定陈述反复漏提持续阻塞属预期；目标代已发布定义上的有效 `noop` 可结算；漏提继续待处置。
2. 文本锚：章节移动/编号变化/chunk 重切后键不变；同文档重复折叠；跨文档移动产生的旧键靠终态裁定结清。
3. 终态裁定跨代：后代自动排除；`reopen` 后若无新的有效裁定，下一次冻结回 `unsettled`；若已有同键新有效裁定，按 D10-4(2b) 继承新裁定（且 D10-7 已替换现有活动快照的绑定）；同键至多一条有效终态裁定，重复创建 409；`empty_category`/`hash_semantic` 重冻结即失效。
4. **首次裁定即绑定**：键首次以 `unsettled` 入库后创建终态裁定，当前快照立刻 `settled`，不必重冻结；重冻结后新快照继承。构造「其余义务全兑现、该键仅被裁定排除」的样本。
5. **`resolved_by` 写入边界**：扫描页与复核无法改写已绑定的 `resolved_by`；复扫重新观察到已裁定键时状态不变；D3/D11/复扫/复核四处对同一快照结论一致。
6. 并集继承与原子提交：A→B→C 不丢键；N 窗口回收不丢后继副本；页提交前后 D3 不看到半状态；迟到 worker 被拒。
7. 分类状态门控：`pending/degraded` 下任何分支不返回 structured；准入恢复后必须 `adopt`；`admission_lost` 放开源文档并告警。
8. 指针不可读降级：`adopted` 分类遇指针不可读/已放弃 → 503 且状态持久化为 `degraded`；指针恢复后仍 hybrid，直到显式 `adopt`。
9. **逐文档过滤**：A 独占 + B 降级时，A 源文档不返回、A 派生的 `generated` 投影保留、B 源文档可读；过滤在 LIMIT 前生效；显式 `switch`/回滚后表列表、表详情、召回立即跟随指针；指针不可读时 REST 503、MCP 报错而非 404。
10. **表详情逐文档**：同一张表同时关联 A（独占）与 B（可读）文档时，只返回 B 的源文档与两边全部投影；不再整表二选一。
11. **构建不推进指针**：独占项目新构建后指针不动、生产仍读旧代；`adopt` 要求 `all_admitted`；不满足的 `switch`/回滚 409 且指针不变；D1 之前的旧代不能成为独占项目指针；评测采样候选代不改指针；全链路（召回/表详情/证据令牌/归因）只出现读代一个代，生产请求即指针。
12. `abandon` 统一资格：放弃后退出候选、`switch`/`adopt` 与清理保护；不可放弃指针代；无 manifest 的旧代同样可放弃；认领事务内复核。
13. 四表与续跑：`no_unit` 空引用唯一性、首迁、未接管前序、来源不可读、页中途崩溃重试。
14. 读代与降级：无可读代 → 503/`no_readable_generation`；非独占回滚；独占切已准入旧代立即生效；未准入 409 且指针不变；表详情不再因指针不可读而 404。
15. 首次发现即结算：已有有效终态裁定的键，首次扫描页提交时直接 `settled`；后续复扫不改绑定。
16. 召回可见性：独占模式下被隐藏分类的源块不进候选、不当图种子；派生投影在全文、向量、图扩展三路都可召回；`excluded_source` 仍生效；直接签发分支不为隐藏源文档签名；单次检索存储往返不超过 5 次。
17. 候选与上线：独占项目构建后，`/source-status` 报 `candidate_ready`，上传进度显示「已构建，待上线」，自动复核未开始计时；候选删除文档后，生产 SQL 不报 `metric_stale`。`go_live` 按 P、G 两代 `Build.source_manifest` 差异结算，覆盖无投影的手写文档删除、重命名、跳过中间候选；清单缺失时不登记删除。候选就绪事务与上线事务各自崩溃重试，不漏抽取、不漏下线。回滚后已取消提案保持取消；删除导致的 stale 只在没有其他原因时清除；未审批弃用提案置 `superseded`。最后一次 `release` 后 `switch` 到遗留候选仍执行 `go_live`。 删除 D 的 G1 上线后，以恢复 D 的新代 G2 首次上线，删除引起的 stale 解除（无其他原因时）、未审批弃用提案置 `superseded`。
18. 评测身份与读代：MCP 评测（含无绑定代的只读评测）和 REST SQL 评测为 `purpose=evaluation`，召回、表详情、SQL 分区（含 `_partition_analysis`）、证据签验都用读代；后台抽取与覆盖率 sweep 绑代但仍为 `runtime`，不签评测令牌；只有 `purpose=runtime` 且读代等于指针的读取可能触发降级；评测签出的 v2 令牌经 REST 验签被拒，候选上线后仍被拒；v1 令牌一律被拒；评测不写分类状态；切代后迟到的旧请求不会误降级。 `/conversations/ask` 带有效评测标记、省略评测模式头且未绑代时，按 `purpose=evaluation` 读指针，不降级、不签 runtime 令牌。
19. 保留与 D1：`d1_marked=false` 的代不能被首次 `adopt`，独占模式下也不能被 `switch`；放弃的代不受保护；`R` 先放指针再补满名额，名额为 2、指针比两个新代都旧时只保留指针与最新一代；独占时只额外保护一个候选代和一个回滚目标。
20. 独占模式不回退：最后一个 adopted 分类降级后，构建仍不推进指针，旧 rollout 不会重新隐藏它；只有 `adopt` 能恢复独占读，只有 `release` 能退出独占模式。
21. 不变式：独占模式下，从两个设置入口加入 pending 分类、移除 adopted/degraded 分类都返回 409 且状态不变；首次接管遇到空列表时改写为 `[c]` 并审计；列表含其他未接管分类时返回 409。
22. 修订锁：关闭自动构建，同键提案一 `auto_applied` 后尚未构建，提案二返回 409；候选 G1 带修订 r 后被放弃，同键提案仍 409，下一次构建重新带上 r；r 随某次 `go_live` 上线后进入正常复核并解锁；提案撤回且 r 已不在 HEAD 时解锁；r 未上线时经源目录覆盖把该键改成 r2，同键新提案不再 409，提交与上线结算判据一致，A 的撤回报冲突。
23. 拟接管预览：c 仍为 pending 时，`preview_adopt(G, c)` 按 `hidden(G) ∪ {c}` 给出审定题与 3–5 个非目标问题的前 5 条对比，不写指针与分类状态、不签发令牌；普通评测照常按 pending 读取。
24. 源状态与上传进度：HEAD 指向已放弃的最近成功构建、且 HEAD ≠ `serving_commit` 时不报 `effective`（服务代与被放弃的重建候选同为 H0 时仍为 `effective`、`candidate_pending=false`）；更旧且上线过的回滚代不会成为 `candidate_commit`；同提交全量重建出候选时 `state=effective` 且 `candidate_pending=true`；服务代来自 H0、上传 H1 后构建失败时报 `failed` 并展示失败原因，不报 `pending`；关闭自动构建后批次挂起时报 `pending` 且 `error=auto_build_disabled`，重新开启后同一批次被释放；先后上传 A、B 合并为一次构建 B，上线后两次上传都显示完成。
25. 原文读取：A 已准入 adopted、B 为 degraded 时，REST 原文读取 B 的源文档成功，A 的源文档不可达；`manual_browse` 经授权两者都可读。

---

## 8. 与既有 ADR 的关系

- **ADR-0003（知识代）**：**受影响，需修订**。独占项目构建发布只产出候选代，由 `adopt`/`switch`（要求 `all_admitted`）执行 `go_live` 推进指针；非独占项目在发布事务内直接 `go_live`；`abandon` 新增代级生命周期表并改变清理保护集合（含候选代与回滚目标）；`describe` 接受显式代。每次请求仍只读一个代，ADR-0002 的往返预算不变。
- **ADR-0007/0009/0015/0016** 不受影响。
- **ADR-0013** 需修订（§6-5）。
