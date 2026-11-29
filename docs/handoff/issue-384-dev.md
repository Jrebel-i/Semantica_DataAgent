# #384 开发交接

基线 `fd77248`。上一轮 HEAD `58d96e0fb592dc50a43bb52436e110ef60e02fbb`；本轮返工代码与交接初稿提交 `2c4a023`，其上的交接补记提交即当前 HEAD（`git log -1 --format=%H`）。

- `58d96e0fb592dc50a43bb52436e110ef60e02fbb` 测试: 保留预设快照回退验证的断言信号 (#384)
- `25735a1828b31cb6f919b1fda32753a52cc80cf2` 知识发现: 修补审计预设快照和列可读性检查 (#384)
- `b4fd6d6cda4be4d410a2d4324aba61991ba46ce5` 知识发现: 新项目可使用受控的 DTB 查询审计预设 (#384)

## 改动摘要

- `project_context.py` 的 `DISCOVERY_PRESETS`、`discovery_config` 和写入函数集中维护查询源映射、版本和过滤。新项目在 `project_api.py:create_project_record` 的事务中写入 DTB 预设和版本 1。没有预设行的项目按隐式 Doris 预设解析。
- `discovery_filters.py` 提供 API、项目设置反序列化、运行前共用的值校验。每个列表最多 20 项，字符串最多 256 字符，整数限制在 JSON 安全整数范围内。空值运算符的第三项必须是 `null`。显式 `[]` 用于清空对应列表。额外过滤项之间取 AND。
- `discovery_executor.py:build_query_history_sql` 使用 SQLGlot AST。DTB 预设应用固定的分区和错误条件。错误字段为 NULL 或长度为零时保留，仅空白的字段排除。调用方为 NULL 时保留，来源名单逐字比较，区分大小写并保留前后空白。名单本身拒绝全空白项。完整的生成 SQL 仍走现有只读守卫。
- `discovery_api.py:put_project_discovery_config` 在一笔事务内清理切换预设前的覆盖、校验、保存并审计。`discovery_runner.py:create_discovery_run` 给新快照标记版本。旧运行快照继续可读。
- `discovery_api.py:check_project_discovery_history` 和 `discovery_executor.py:check_query_history_readable` 在保存 DTB 预设后供项目管理员主动检查，使用该项目的执行器与请求人现有个人授权，限一行和五秒，结果只包含配置投影各列的空值标志。返回明确的可读、空窗、无权限、缺表、超时或其它失败结论，失败时提示管理员改选 Doris。
- `DiscoveryPanel.tsx` 的 `handlePresetChange`、`saveConfig`、`checkHistory` 同步预设、JSON 列表输入及检查按钮。`web/contract/openapi.json` 和 `web/src/api.ts` 同步本票契约。

## 自审

用 `git diff fd77248...HEAD` 对照通用规则、项目规范、LESSONS、A1 和第 2 节。两路审查发现版本化快照只检查列表时，异常预设可去掉分区和错误条件；只读探针只投影常量时无法验证配置列；项目设置在 API 和创建逻辑内直接操作。第二个提交验证预设名及类型、逐列投影空值标志，并把设置读写收拢到 `project_context.py`。探针自己的超时提示沿用 executor 的分类，FK 探活继续沿用既有异常映射。

损坏的过滤配置通过 GET、运行和探针入口返回 422 或拒绝 SQL；管理员可用配置 PUT 提交有效过滤覆盖，或显式切换预设来修复。发现表单在首次读取损坏配置时显示错误并禁用保存，以免用初始表单覆盖已保存设置。界面内恢复属于后续改进。

## 验证记录

以下命令均在 #384 worktree 中执行。脚本 `.scratch/test384` 使用 Python 3.12、已有锁定依赖的本地副本、worktree 内 HOME 和 TMPDIR、临时 SQLite 和 HTTP MockTransport。

| 命令或检查 | 退出码与结果 |
| --- | --- |
| `env -i PATH=/usr/bin:/bin TZ=UTC bash .scratch/test384 backend/tests/test_discovery_executor.py backend/tests/test_discovery_config_api.py --tb=short` | 0，105 通过，见 `.scratch/green384-postreview.log`。 |
| 上述两文件加 `-k 'invalid_preset or readability'` | 0，8 通过，含本轮指定的四个失败。修复前 `-k 'invalid_preset or (readability and readable)'` 退出 1，三例 `DID NOT RAISE DiscoverySqlValidationError`，一例探针投影缺少 `IS NULL` AST。 |
| `TZ=Pacific/Honolulu` 下运行 executor 文件，限定 `-k 'partition_boundary or versioned_history or literal_filters'` | 0，7 通过。最终测试夹具调整后，UTC 单跑版本化快照 5 项通过。 |
| `bash .scratch/web384 vitest run src/DiscoveryPanel.test.tsx` | 0，6 通过。基线副本单跑 `-t 'DTB audit filters'` 退出 1，预设选项断言得到 null。 |
| `bash .scratch/test384 backend/tests/test_project_context_guard.py tests/test_agents_size.py tests/test_data_ignore.py --tb=short` | 1，11 通过，`test_project_level_reads_only_use_the_context_entry` 因 `task_stage.py:158,188` 的 `__sda_unqualified__` 前缀失败。在 `git archive fd77248` 的副本对该文件独立运行同样报错，8 通过，见 `.scratch/base384-guard.log`。 |
| `ruff check` 和 `ruff format --check` 对改动的发现模块和测试 | 0。另行检查 `project_api.py` 时当前和基线都报告既有 `Setting` 未用导入（F401）。 |
| `bash .scratch/web384 prettier --check src/DiscoveryPanel.tsx src/DiscoveryPanel.test.tsx src/i18n.ts` | 0。 |
| `bash .scratch/py384 -m semantica_dataagent.openapi`，核对快照增量及 `openapi-typescript` 再生成后 `cmp` | 0，本票新增路径及所有模型与运行时契约一致。基线快照已有 eval-token 两路径、两模型及表详情的 catalog 参数漂移，范围外。 |
| `bash .scratch/web384 tsc --noEmit --incremental false` | 2。同一锁定依赖副本下基线也是 2，182 个诊断位置及错误码完全相同，三条文案仅因 i18n 类型属性数增加而变化。 |
| `git diff --check fd77248...HEAD` | 0。 |

### Red / Green 与回退

- 初始 Red 退出 1，17 个预期行为失败，包括预设缺失、过滤未生效、未显式写入预设，以及配置 API 拒绝新契约。可读性五组初始 Red 退出 1，路由返回 404。修复后定向套件上述条目均通过。
- 完整回退补丁在 `.scratch/issue-384-rollback.patch`，方向为基线至最终实现，保留新增测试和校验模块。对副本使用 `git apply -R .scratch/issue-384-rollback.patch`。等价复验用 `fd77248` 归档副本加当前测试和新校验模块，导入路径指向副本，禁用字节码写入。预期 27 个行为断言失败，见 `.scratch/rollback384-final.log`。
- Break check 在隔离副本移除错误谓词，`test_dtb_audit_query_selects_only_eligible_rows_across_partition_boundary` 因缺少 `error_message IS NULL` 节点失败，退出 1。版本化快照移除预设校验时，缺失、未知和非字符串三组都未抛出预期异常。

### agy 定向复验

先在副本只跑以下保护行为，随后用本节命令跑两个相关后端文件与表单测试，复用依赖并避免为红测重复跑守护和前端全量。

- `test_dtb_audit_query_selects_only_eligible_rows_across_partition_boundary`：回退时预设缺失。单独去掉任何分区边界、end、错误和来源过滤，对应 AST 谓词或 SQLite 入选行断言失败。前桶、下一桶、切点前一秒和纯空白错误均排除，NULL 与空字符串错误保留。
- `test_history_sql_rejects_invalid_extra_filters`、`test_history_sql_uses_literal_filters_and_empty_exclusions`：移除过滤拒绝逻辑后非法列、运算符、值、自由片段和越界参数不再抛出校验异常。移除合法过滤后 WHERE 缺少字面量节点。引号和反斜线按字符串往返。
- `test_versioned_history_snapshot_rejects_lost_filters`、`test_versioned_history_snapshot_rejects_invalid_preset`：放行缺失过滤键或异常预设后，预期异常断言变红。
- `test_dtb_audit_preset_is_pinned_at_project_creation`、`test_discovery_filter_switch_round_trip_and_rejects_corrupt_settings`、`test_discovery_config_rejects_invalid_filters_without_saving`：检查数据库设置、API 重读和有效 SQL，损坏读拒绝，Doris 切回后 SQL 与原有效范围一致。部分输入负例在基线也因未知字段返回 422，需在保留新契约情况下放行校验来做针对性变异。
- `test_dtb_audit_readability_is_bounded_and_never_falls_back`：缺路由 404。去掉列投影、扩大来源、增加请求次数或误分类，分别由 AST、提交数、响应类别断言捕获。权限、缺表及超时提示 Doris，成功空窗保留 DTB 选择。
- 前端 `DTB audit filters round trip and checking the saved source reports denial`：旧表单找不到新增选项。绿测还能核对 PUT JSON、检查 POST 以及保留用户选择。

## 返工（review 后）

本段对应 review 提出的 5 条必改。工作区未提交改动来自上一轮中断会话，本轮只补齐与修正，未重写整文件。

### 1. 损坏发现配置不再破坏模型解析

- `knowledge_synthesizer.resolve_llm_provider` 的 `source_type=="discovery"` 分支捕获 `DiscoveryFilterConfigError`，按未配置发现专用 provider 处理并回落到系统默认；取数侧的 `build_query_history_sql` 仍拒绝损坏配置。
- 新增 `test_corrupt_discovery_filters_only_block_query_history`：配置损坏前解析到项目 provider；把 `discovery_extra_filters` 写成非法 JSON 后 `project_context.discovery_config` 与 `build_query_history_sql` 都抛错，而 `resolve_llm_provider` 回落到系统默认 provider。
- 按 LESSONS 核对 `discovery_config` 其它调用方：`discovery_api._read_discovery_config` 捕获并转 422；`check_project_discovery_history` 捕获并转 422 加 Doris 提示；`_trigger_discovery_run_for_scope` 在带 provider 覆盖读配置处用 `_read_discovery_config`、运行创建处捕获 `DiscoveryFilterConfigError` 转 422；`discovery_runner.create_discovery_run` 让异常上抛由 API 转 422（运行被拒绝）；`get_project_discovery_config`/`put` 走 `_read_discovery_config`。没有发现需要静默吞掉的其它调用方。

### 2. permission_denied 分类

- 保留 `dtb_executor._poll_error_category` 与 `failure_diagnostics.DTB_CATEGORIES` 新增的 `permission_denied`，直连 DTB 与 AI Gov 网关共用。
- `docs/code-standards.md`「查询执行失败诊断与目录限定」补全 category 允许集合与 `permission_denied` 的完整匹配形态（固定前缀、可省略 `@'<host>'`、三段字符集与 1–128 长度限制、缺后缀/多后缀/超长均降级 unknown），并重申原始 `errorMessage` 不外泄。
- 消费方核对：`safe_dtb_category` 禁止集合外取值；`query_api` 只经 `safe_dtb_category`/`safe_query_stage` 写入 `plan_data.execution_failure`；`conversation_api` 的 `failure_details/failure_label` 用 `KNOWN_CATEGORIES` 白名单；前端不渲染 category（`EventView.data` 是自由对象，聊天只在 `turn.error` 展示固定文案）；`openapi.json`/`api.ts` 的 `permission_denied` 是发现检查枚举，不属本分类；遥测 `_ERROR_CATEGORIES` 是另一套工具错误码，与 DTB category 无关。因此新增值不会被当作未知值渲染或拒绝。
- 测试：`test_failure_diagnostics.py` 在线执行路径的完整形态归 `wait/permission_denied`，响应与日志都不含原始文本；不完整和超长（+513 空白）仍为 `unknown`。新增 `test_dtb_ai_gateway.py::test_gateway_poll_permission_shape_is_bounded` 覆盖 AI Gov 网关的同一完整/不完整/超长形态。

### 3. 文档

- 「查询历史挖掘」补齐 `dtb_execute_query_audit` 预设细节、`extra_filters` 运算符范围与三处校验（API 保存、持久化反序列化、执行前，另说明模型解析的降级）、`exclude_sources` 语义、`/discovery-config/check` 的五种状态、一行五秒、不自动回退数据来源。

### 4. 可读性检查失败提示

- `check_project_discovery_history` 对 400/401/422/503 保留原状态码，detail 改为固定提示加“管理员可改选 Doris 审计日志预设”，不再转发 `exc.detail`；配置损坏与未选 DTB 预设的 422 也带同一提示。
- 新增参数化测试 `test_readability_check_http_failures_suggest_doris` 覆盖四种状态：保留状态码、含提示、不含合成上游原文、保存的预设不变。

### 5. 前端 422 修复

- `DiscoveryPanel` 在 `GET` 返回 422 时按损坏配置处理：加载默认/预设模板（`supportsFilters` 放开），`savedConfig` 置空、进入 `repairing`，保存按钮在选定预设后启用；保存成功清空 `repair`。触发运行在 `repairing` 时禁用。
- 新增 `DiscoveryPanel.test.tsx` 用例：422 后显示错误、按钮禁用、预设下拉为空且提供“DTB 查询审计表”，选预设后可保存，PUT 带预设模板字段。

### 本轮验证记录

运行环境：worktree 内 `backend/.venv`（`uv` 安装锁定依赖）与 `web/node_modules`；未连接真实业务、Langfuse 或生产。

| 命令 | 退出码与结果 |
| --- | --- |
| `cd backend && uv run pytest tests/test_discovery_executor.py tests/test_discovery_config_api.py tests/test_failure_diagnostics.py tests/test_knowledge_synthesizer.py tests/test_dtb_ai_gateway.py -q -p no:cacheprovider` | 0，154 passed |
| 同上，仅 `tests/test_knowledge_synthesizer.py` | 0，9 passed |
| `cd backend && uv run pytest tests/test_dtb_ai_gateway.py -q` | 0，8 passed |
| `cd backend && uv run pytest tests/test_project_context_guard.py -q -p no:cacheprovider` | 1，8 passed、1 failed：`test_project_level_reads_only_use_the_context_entry`，`task_stage.py:158,188` 的 `__sda_unqualified__`，为任务书标注的基线既有失败 |
| `cd web && pnpm exec vitest run src/DiscoveryPanel.test.tsx` | 0，7 passed |
| `cd web && pnpm exec prettier --check src/DiscoveryPanel.tsx src/DiscoveryPanel.test.tsx src/i18n.ts` | 0 |
| `cd backend && uv run ruff format --check`（改动的发现模块与测试共 6 文件） | 0 |
| `cd backend && uv run ruff check`（同 6 文件） | 1，2 处 `I001` 均在 `test_discovery_config_api.py` 的既有 import 块，`HEAD` 版本同样报告 2 处，不属本票新引入 |

### Red check 与 Break check

- Red（新增网关用例）：`SDA384_SRC=.../.scratch/rollback384-src/backend/src bash .scratch/py384 -m pytest backend/tests/test_dtb_ai_gateway.py -k permission_shape` → 1 failed：完整形态被回退实现归为 `unknown`，断言失败（非 ImportError），2 passed（不完整/超长负例）。恢复实现后同一选择器 3 passed。
- 上一轮已有 Red：`.scratch/rework384-red.log` 记录 5 个断言失败（模型解析异常、四种可读性提示），`.scratch/rework384-web-red.log` 记录表单用例断言失败。
- Break check 沿用上一轮 `.scratch/break384.log`：移除错误谓词后 `test_dtb_audit_query_selects_only_eligible_rows_across_partition_boundary` 断言失败。

### Not run

- 全量后端/前端测试未运行（任务书禁止），仅运行点名文件。
- `test_project_context_guard.py` 的 `test_project_level_reads_only_use_the_context_entry` 未修复，属基线既有失败。
- 前端 `tsc --noEmit` 全量有基线既有类型诊断（含未本票文件），未逐条修复；`DiscoveryPanel.tsx`/`i18n.ts` 无新增诊断。
- 真实 Hive/Doris、真实网关权限报错格式、`day_num` 时区与分区类型、5 秒超时行为均未验证，留待 #398。
- `web/contract/openapi.json` 与 `web/src/api.ts` 同时被 #397 修改，合并时可能需要 rebase 后重新生成；本轮未再生成契约文件（发现检查枚举已在上一轮写入）。

## 同类位置和范围

- 搜索 `DISCOVERY_PRESETS`、`DISCOVERY_SETTING_KEYS`、`discovery_config(`、`build_query_history_sql`、`resolve_discovery_dtb_runtime`、`_poll_error_category`、`DiscoveryPresetTemplate` 和 `config_snapshot`。更新配置及快照生成、查询和检查、前端契约及表单。没有改现有执行器调用签名。
- `dtb_executor.py` 与 AI Gov 网关复用错误分类接缝，新增严格匹配的权限类别。保留共享执行的超时行为，探针单独展示其结果。
- `knowledge_synthesizer.py` 的发现配置调用只读取模型配置，仍走项目上下文。 `fk_probing.py`、知识合成、提案审批和历史模板挖掘均无需改动。旁路前端测试夹具继续兼容无过滤字段的旧响应。
- GitHub CLI 使用隔离 HOME 查询时缺少认证。工单标题、正文与验收依据使用任务中附带的原文及本地 A1 计划。已提交的 #386 改动位于 `query_history_miner.py`，未与本票相交。#389、#392、#397 属于各自 worktree。

## 未决风险和未验证项

- D3 需要确认 Hive 审计表的 `day_num` 时区（是否 UTC 的 `YYYYMMDD` 字符串）与分区类型，且 `request_time` 与分区时区一致。当前只用隔离行集验证相邻桶和秒级边界。真实 Hive/Doris 下需要核实分区裁剪、时间精度、字符串比较与来源分布，留待 #398。
- 权限分类验证使用完整 `SELECT command denied ... for table ...` 形式的合成夹具，缺表使用仓库已经识别的 DTB 形态。真实权限报错格式、空窗响应结构与列级授权行为留待 #398 验证。其他网关错误显示通用失败提示。检查的五秒预算约束本地等待，网关是否继续运行请求留待 #398 验证。
- 全量测试、真实业务、Langfuse 和生产系统按任务边界未执行。无需数据库迁移。切换 Doris 预设由管理员显式保存。
- 若旧应用回滚覆盖本应用版本，旧代码无法解释新项目已写入的 DTB 预设。需要回退测试行为时使用所附补丁。真实部署回退应由管理员先评估已保存配置。

## 建议 skills

- `tdd` 用于 agy 定向红绿与变异复验。
- `code-review` 用于按规范与 A1 票面复核。
- `handoff` 用于接续记录 D3 的真实环境核验证据。
