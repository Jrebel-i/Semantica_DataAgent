# 本体层三期验收对照表

范围为 [#434](https://github.com/Jrebel-i/Semantica_DataAgent/issues/434) 和 [#450](https://github.com/Jrebel-i/Semantica_DataAgent/issues/450)。
现场后端证据为 [issue_450.py](../backend/tests/e2e/checks/issue_450.py)，使用 [#450 夹具](../backend/tests/e2e/fixtures/issue_450/) 的独立源目录副本。
检查使用测试 Neo4j、Milvus 和 embedding。查询历史及大模型输出采用夹具注入。

| #450 验收项 | 证据 | 本票复验 |
| --- | --- | --- |
| Discovery Run 跑完后高频查询涉及的概念出现在 CorrectionsPage 待审批列表 | `check_discovery_queue_and_cooldown` 查运行的 SQL 聚类证据，并在 `GET /api/v1/corrections?project=default` 核对同一条 `concept:<slug>` 提案的 `pending`、`discovery` 状态及来源。组件标签和结构化 diff 见 [CorrectionsPage.test.tsx](../web/src/CorrectionsPage.test.tsx#L1611)，详情证据卡见 [CorrectionsPage.tsx](../web/src/CorrectionsPage.tsx)。 | REST PASS，前端引用组件测试 |
| Markdown 口径文档中的指标定义被抽取为 MetricDefinition 草稿 | `check_markdown_metric_draft` 复用 [#447 检查](../backend/tests/e2e/checks/issue_447.py) 的来源块、候选目标、待审批状态和 L1 断言，补查 `metrics[slug]` 中的方言、表、表达式及指向同次提案中概念草稿的 `concept_ref`。 | PASS |
| 批准后下次构建生效，图里出现对应节点 | `check_approved_discovery_concept_build` 批准一条发现提案，核对 Git 提交中的 `semantic_overrides.yaml`，等自动入队的增量构建成功，再从概念详情读取新 slug 和指向 `field:shop.dwd_orders.amount` 的 MAPS_TO 边。 | PASS |
| 相同草稿在冷却期内不重复入队 | `check_discovery_queue_and_cooldown` 在待审批和驳回后各重提一次，核对 `duplicates_skipped=1`、`proposals_created=0`，列表始终只有原提案。使用隔离项目默认 30 天冷却期。 | PASS |
| 术语页提交的纠错出现在审批列表 | `check_term_correction_appears_in_queue` 核对结构化提交返回 201、原提案出现在待审批列表，以及仅提供文本 `patch` 时返回 422。术语页提交和待审批角标见 [KnowledgePage.test.tsx](../web/src/KnowledgePage.test.tsx#L2170)。 | REST PASS，前端引用组件测试 |
| 无新增独立概念审批 API | 应用关闭 HTTP OpenAPI 路由，故 `check_no_separate_concept_approval_api` 用进程内路由表加现场写方法探测。检查通过 `app.openapi()["paths"]` 确认概念列表和详情的两个 GET 路由存在，且含 `concept` 的路径均无 POST、PUT、PATCH、DELETE。带 `project=default` 探测审批 POST、详情 PUT 和 DELETE，实测分别返回 404、405、405。 | PASS |
| 补充端到端验收中，批准后发布的业务别名能查回 | `check_approved_alias_is_searchable` 在同一项目提交遗漏的业务别名，批准后等增量构建发布新知识代，核对概念详情的 `synonyms`、指向 `field:shop.orders.id` 的 MAPS_TO，以及 `scope=concepts` 的别名命中。 | REST／图 PASS |
| 补充端到端验收中，构建失败时能发现失败且旧知识代继续对外服务 | `check_failed_correction_build_keeps_published_aliases` 用非法的 `fields.json` 触发源读取失败，核对批准已写入 YAML、后续增量构建失败、当前知识代及已发布同义词保持一致。 | REST／图 PASS |
| 补充端到端验收中，从答案引用进入知识详情，并在审批页定位关联构建及状态，以同一项目和原问题复查引用 | #449 的引用深链见 [App.test.tsx](../web/src/App.test.tsx#L1867)。审批后构建追踪与原问题复查缺少提案关联构建、原问题及问答轮次的前端契约和界面。 | 未复验／依赖 #451（待建） |

## 批准与构建

`POST /api/v1/corrections/{id}/approve` 将结构化纠错写入源目录 Git 的 `semantic_overrides.yaml`。审批的 `_finalize` 在默认项目中自动排增量构建。检查在批准前读取最近构建 ID，按 #443 的方式轮询 `GET /api/v1/builds?limit=1`，核对更大的 ID、`build_type=incremental` 和终态。实测由审批自动触发构建，全程未发起手动构建重试。

`BuildView` 缺 `correction_proposal_id`，构建列表也缺按提案过滤的参数。本票在隔离项目中串行审批，以批准前后的构建 ID 确认这次构建的结果。只读详情从 Neo4j 的当前知识代读回概念和映射端点。原问题复查需要 #451 提供提案关联信息及从审批回到原对话的入口。

## 复现

先将夹具复制到本次验收的 scratch 目录，再用 `--source-dir` 指向副本。审批会向副本提交 Git 变更。失败场景会临时改写副本的 `fields.json`，并在检查内恢复。

```bash
export TMPDIR=$HOME/wt/sda/scratch/tmp
mkdir -p "$TMPDIR"
scratch="$HOME/wt/sda/scratch/434"
source_copy=$(mktemp -d "$scratch/issue-450-source.XXXXXXXX")
trap 'rm -rf -- "$source_copy"' EXIT
cp -a backend/tests/e2e/fixtures/issue_450/. "$source_copy/"
uv run --directory backend python tests/e2e/harness.py \
  --scratch "$scratch" --source-dir "$source_copy" \
  --checks tests/e2e/checks/issue_450.py \
  --no-builtin-checks --generation-prefix i450_ \
  --neo4j-password-command "ssh baize@172.16.242.124 kubectl -n semantica-dataagent-test get secret neo4j-auth -o jsonpath='{.data.auth}' | base64 -d | cut -d/ -f2-" \
  --log "$scratch/e2e-450-dev.log"
```

主轮日志为 `.issue-450/rework/e2e-450-rework.log`，7 条检查通过。独立概念审批 API 检查的单独复验日志为 `.issue-450/rework/approval-pass.log`，1 条检查通过。两轮均记录 `checks_ok: true`、`E2E_DONE exit=0`、`cleanup_ok: true`、`neo4j.remaining=0` 和 `milvus.remaining=[]`。
