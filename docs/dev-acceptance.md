# Dev 验收手册

## 适用场景与前置条件

用于在 dev 验收冷启动发现、三态演化或 D2 基线冻结。确认目标为 `semantica-dataagent` 命名空间和对应项目，默认项目为 `default`。数仓侧仅使用维护者确认的只读账号、审计源和受控取数窗口。开始前确认活跃知识代、构建队列及自动调度状态，约定验收时段内的并发操作。

dev 的每项写操作都须经维护者授权。开场填写文末清单，逐项记录项目、作用范围、预期副作用、清理责任人，以及需要保留的证据。部署、全局内容采集、批准产生的构建和空窗运行可能推进的水位都包含在授权范围内。`--yes` 用于确认已经获得授权。

使用维护者授权的管理员令牌。历史验收从集群主机读 `dataagent-admin` Secret 的 `.data.token`，访问方式见下方速查。关闭 shell 跟踪，避免 `curl -v`，验收结束后在当前 shell 执行 `unset DATAAGENT_TOKEN`。如单独签发临时令牌，由清理责任人撤销并核对。

## API 速查

**核对日期 2026-12-01、镜像 `ced0807`。** 下表的 `{P}` 为 `/api/v1/projects/default`。切换项目时替换项目路径，纠错与构建列表使用 `?project=<项目 ID>`。

| 方法和路径 | 请求与核对字段 |
| --- | --- |
| `GET/PUT {P}/discovery-config` | `preset`、源表和列映射、`extra_filters`、`exclude_sources`、`lookback_days`、`max_queries`、`min_frequency`、`provider_id`、`model`、`schedule_enabled`。GET 的 `presets` 是只读预设目录。 |
| `POST/GET {P}/discovery/runs`、`GET {P}/discovery/runs/{id}` | POST 返回 202 和运行 `id`，可用 `lookback_days`、`max_queries`、`top_templates` 覆盖单次运行。查看 `status`、`queries_fetched`、`proposals_created`、`proposals_merged`、`duplicates_skipped`、`l1_rejected`。按需在受控界面核对候选决策。 |
| `GET/PUT {P}/evolution/config` | `enabled`、追踪源、调度、演化 provider/model、`max_traces_per_run`。GET 的 `capture_content_enabled`、`last_trace_timestamp` 为只读，追踪源密钥只显示掩码。 |
| `POST/GET {P}/evolution/runs`、`GET {P}/evolution/runs/{id}` | POST 返回 202 和运行 `id`，可传 `since`、`until`、`max_traces`、`provider_id`、`model`。关注 `status`、`trace_total`、`no_content_count`、`conversations_after_filter`、`proposals_generated`、`proposals_created`、`stop_reason`。 |
| `GET /api/v1/corrections`、`GET /api/v1/corrections/{id}` | `id`、`status`、`source`、`target_kind`。覆盖键来自 `structured_patch` 的 `tables`、`fields`、`relationships`、`metrics`。 |
| `POST /api/v1/corrections/{id}/reject`、`/approve`、`/revert` | 拒绝待批提案记录 `reviewed_at`。批准待批提案写入源目录，返回 `status` 和 `commit_sha`，自动入队增量构建。撤回先核对提案和源提交，由维护者授权。 |
| `GET /api/v1/builds` | `id`、`status`、`build_type`、`source_commit`。可在列表按 `id` 续查，或按 `source_commit` 匹配批准结果。 |
| `POST /api/v1/conversations/ask` | `question`、`project`，可选 `agent`、`provider_id`、`model`。从 SSE `conversation` 事件提取 `conversation_id`、`turn_id`，等待 `done`。 |
| `GET/PUT /api/v1/settings` | 内容采集是全局 Setting `langfuse_capture_content`，只接受字符串 `"true"` / `"false"`，例如 `{"values":{"langfuse_capture_content":"false"}}`。GET 只提取所需键；冷启动还需记录本项目的 `proposal_suppression_cooldown_days`。 |

## Dev 部署顺序

1. 记录当前部署镜像和迁移版本。取待验 master 提交的短 SHA，本机 WSL 无 Docker 时在授权的集群主机用应用 Dockerfile 构建 `dataagent-app:<master 短 sha>`。按基础设施文档的构建和推送方式发布到 `172.16.242.124:31640`；该 registry 使用 HTTP（insecure）、无认证。[DataAgent 应用和会话 Pod](infrastructure.md#dataagent-应用和会话-pod)
2. 将 `IMAGE` 设为完整镜像地址，执行 `kubectl -n semantica-dataagent set image deployment/dataagent "dataagent=$IMAGE"`，再用 `kubectl -n semantica-dataagent rollout status deployment/dataagent --timeout=10m` 等待就绪。
3. 查 `healthz` 并确认 HTTP 200。核对应用启动日志中的 `version before:`、`version after:` 与目标镜像的迁移头。历史镜像 `ced0807` 的版本前后均为 `0054`，每次部署按当前镜像重核。需要回滚时按基础设施文档处理镜像和数据库备份。[升级与回滚](infrastructure.md#dataagent-应用和会话-pod)

## 一行命令速查

以下使用 Bash、curl 和 jq。先设 `DATAAGENT_BASE_URL`（历史地址 `http://172.16.242.124:31630`）、`CLUSTER_SSH`（维护者提供的集群 SSH 目标），在 shell 执行 `set +x` 和 `set -o pipefail`。鉴权头经标准输入交给 curl，无需把令牌放入 curl 参数。

- 取令牌，保存在当前 shell 环境变量中。

  ```bash
  if DATAAGENT_TOKEN=$(timeout 20 ssh -o ConnectTimeout=5 -o BatchMode=yes "$CLUSTER_SSH" 'kubectl -n semantica-dataagent get secret dataagent-admin -o jsonpath="{.data.token}" | base64 -d') && [[ -n "$DATAAGENT_TOKEN" ]]; then export DATAAGENT_TOKEN; else unset DATAAGENT_TOKEN; printf '%s\n' '读取管理员令牌失败' >&2; fi
  ```

- 查健康状态和迁移版本。

  ```bash
  curl -fsS -o /dev/null -w '%{http_code}\n' "${DATAAGENT_BASE_URL:?}/healthz"
  kubectl -n semantica-dataagent logs deployment/dataagent -c dataagent | awk '/^version (before|after): /'
  ```

- 查构建列表。设置 `BUILD_ID` 后可从同一列表核对该构建的状态。

  ```bash
  printf 'Authorization: Bearer %s\n' "${DATAAGENT_TOKEN:?}" | curl -fsS --header @- "${DATAAGENT_BASE_URL:?}/api/v1/builds?project=default" | jq '[.[] | {id,status,build_type,source_commit}]'
  printf 'Authorization: Bearer %s\n' "${DATAAGENT_TOKEN:?}" | curl -fsS --header @- "${DATAAGENT_BASE_URL:?}/api/v1/builds?project=default&limit=200" | jq -e --arg id "${BUILD_ID:?}" '.[] | select((.id | tostring) == $id) | {id,status,build_type,source_commit}'
  ```

- 发起受控对话（写入）。示例只涉及虚构对象，输出仅含会话和轮次 ID 及结束事件。

  ```bash
  printf 'Authorization: Bearer %s\n' "${DATAAGENT_TOKEN:?}" | curl -fsSN --max-time 300 --header @- -H 'Content-Type: application/json' -H 'Accept: text/event-stream' -d '{"project":"default","question":"仅讨论虚构例子：月球邮局把纸星星计为一枚纪念章，请用一句话复述，不调用工具。"}' "${DATAAGENT_BASE_URL:?}/api/v1/conversations/ask" | awk '/^event: / {ev=$2; if (ev=="done" || ev=="error") print "{\"event\":\"" ev "\"}"} ev=="conversation" && /^data: / {sub(/^data: /,""); print}' | jq -c '{event,conversation_id,turn_id} | with_entries(select(.value != null))'
  ```

- 批准提案（写入）。确认 `PROPOSAL_ID` 为已获批准授权的完整 ID。成功后自动入队增量构建。

  ```bash
  printf 'Authorization: Bearer %s\n' "${DATAAGENT_TOKEN:?}" | curl -fsS --header @- -X POST "${DATAAGENT_BASE_URL:?}/api/v1/corrections/${PROPOSAL_ID:?}/approve?project=default" | jq '{id,status,commit_sha}'
  ```

## 三条验收链路

### 冷启动发现

1. **快照。** 用 `python3 scripts/dev_acceptance.py snapshot --out "$SNAPSHOT"` 保存项目两份可回写配置（指定新文件）。记录有效冷却天数、待批提案 ID、来源和覆盖键数、最近运行、构建与当前活跃代。预先确认历史窗口、筛选条件和模型，尽量让取数上限覆盖受控窗口，避免 LIMIT 抽样频次抖动。待批合并可能改写已有提案，使用维护者划定的受控提案范围。
2. **写入。** 如需调整发现配置，按授权提交 PUT。对同一受控窗口连续执行 `python3 scripts/dev_acceptance.py run discovery --body "$DISCOVERY_BODY"`。请求固定来源、筛选、模型与运行预算，`DISCOVERY_BODY` 为 JSON 对象。逐条拒绝已获授权且证据可比的测试提案，保留拒绝时间与证据计数，在冷却期内同口径重跑。随后以更大的 `lookback_days` 和足以覆盖扩窗的上限再跑一轮。运行会写入发现运行、候选决策，可能创建或合并待批提案。可选评测草稿也会写入，按授权决定是否启用。
3. **判通过。** 同期重跑核对 `proposals_created`、`proposals_merged`、`duplicates_skipped` 与实际待批条目。相同覆盖键已有 pending 时应去重，部分重叠且补充新键时可并入已有 pending，核对原 ID。拒绝后在冷却期内，以旧提案的文本相似度和证据增长口径判断同证据是否被抑制。扩窗后逐条核对新来源、命中数或调用方数，并区分有效新增证据与文本判据允许的措辞差异。覆盖键相同的已拒提案仍可能因措辞差异被放行。证据不可比时记录为待复验。
4. **恢复。** 写前再次快照，对照开场配置。若范围内两份项目配置均可回写，执行 `python3 scripts/dev_acceptance.py restore --from "$SNAPSHOT" --yes`，随后重读核对；如只授权恢复发现配置，用对应 API 或工作台执行。逐条拒绝本次遗留的待批测试提案。`proposals --status pending --source discovery --reject-all-pending --yes` 的范围是该项目下全部匹配项，只有清理清单覆盖全部匹配项且约定没有并发新增时使用。已有提案的合并内容由责任人按开场记录核销。运行、候选和拒绝记录按约定保留。

### 三态演化

1. **快照。** 记录项目的 `enabled`、调度、追踪源、`last_trace_timestamp`，全局 `langfuse_capture_content` 的原值、`capture_content_enabled` 的生效值，以及原有提案和构建。全局采集影响所有项目，维护者先协调时段和流量，窗口内只发无业务内容的受控对话。
2. **写入。** 用 `PUT {P}/evolution/config` 设 `{"enabled":true}`，用 Settings PUT 把内容采集设为 `"false"`，并 GET 核对。先用确认无 trace 的时间窗触发演化，再发起一轮虚构对话，等待结束和 trace 到达后，用单独的时间窗验证无内容。把全局采集设为 `"true"` 并核对，再发起一轮虚构对话，用另一个明确窗口验证有内容。为每个窗口设置 UTC 的 `since` / `until` 和合适的 `max_traces`，执行 `python3 scripts/dev_acceptance.py run evolution --body "$EVOLUTION_BODY"`。这会产生会话、trace、运行记录，可能推进水位并创建待批提案。
3. **判通过。** 分别核对下表。窗口有杂入流量、扫描不完整或 trace 尚未到达时，先确认证据再判定。

   | 窗口 | 预期 |
   | --- | --- |
   | 无 trace | `trace_total=0`，`stop_reason=no_traces`。 |
   | 有 trace 无内容 | `trace_total>0`、`no_content_count>0`、`conversations_after_filter=0`，`stop_reason=no_content`。 |
   | 有内容 | `conversations_after_filter>0`，纯受控窗口的 `no_content_count=0`。核对提案生成和 L1 计数。虚构内容没有可采纳提案时，可返回 `no_proposals`。 |

4. **恢复。** 记录恢复前的两项开关值及水位。用项目配置 PUT 恢复 `enabled`，用 Settings PUT 恢复全局采集原有效值，GET 核对两处开关与 `capture_content_enabled`。按授权处理测试会话、trace 和遗留提案，核销临时令牌，保留约定的运行证据。水位无法通过配置回写回退，清单记录前后值和保留原因。

### D2 基线冻结

1. **快照。** 记录当前活跃代、最近构建和源提交、待批队列、题集版本及评测设置。由维护者选定一条待批提案，或授权在工作台新建一条与目录元数据一致、覆盖键不与已有待批提案重叠的人工提案。选定两个尚未使用的报告目录，约定验收期间暂停其他同项目构建。
2. **写入。** 提案仍为 `pending` 时在应用 Pod 冻结基线，核对生成的冻结记录，然后用上面的命令批准，等批准自动入队的增量构建变成 `succeeded`，核对其 `source_commit` 和发布代，再运行配对复测。冻结与复测使用同一题集和设置。以下变量分别为完整提案 ID、构建 ID，以及 `/data/projects/default/eval/` 下两个新报告目录。操作会生成评测报告，修改提案状态和源目录，并写入构建记录和知识代。[批准前冻结评测](evaluation.md#批准前冻结评测)

   ```bash
   kubectl -n semantica-dataagent exec deployment/dataagent -c dataagent -- /app/backend/.venv/bin/semantica-dataagent eval --project default --questions /data/projects/default/eval/questions.yaml --freeze-proposal "${PROPOSAL_ID:?}" --report "${BEFORE_REPORT:?}"
   kubectl -n semantica-dataagent exec deployment/dataagent -c dataagent -- /app/backend/.venv/bin/semantica-dataagent eval --project default --questions /data/projects/default/eval/questions.yaml --baseline "${BEFORE_REPORT:?}" --build-id "${BUILD_ID:?}" --report "${AFTER_REPORT:?}"
   ```

3. **判通过。** 冻结记录的代、提案和题集对应批准前快照，目标构建成功，配对报告使用目标构建并记录正确的归因、可比题数和回归情况。若归因为「不可单独归因」，确认其他构建或配置变更后重做受控链路。可比题为 0 时只确认链路跑通，准确率回归待有可比题后判断。
4. **恢复。** 记录恢复前的提案、构建与活跃代。按授权保留已入库的正确元数据，或由维护者执行撤回并核对新增构建及其发布代。清理剩余待批测试提案、临时令牌和临时会话，按约定保留 Pod 内报告，必要时由责任人回收报告目录。共享记录只摘录汇总结果。

## 需维护者授权的写操作清单

| 类别 | 本次操作与范围 | 维护者授权 | 开场快照 | 清理责任人和方法 | 恢复前快照 | 清理结果 |
| --- | --- | --- | --- | --- | --- | --- |
| 开关 | 项目配置、调度、全局采集 | 待填 | 原值 | 待填 | 当前值 | 重读核对 |
| 令牌 | 读取、临时签发或撤销 | 待填 | 用途、权限和令牌 ID | 待填 | 仍有效的临时令牌 ID | 已撤销或环境变量已清除 |
| 运行 | 发现、演化、受控对话和评测 | 待填 | 窗口、最近运行与会话元数据 | 待填 | 本次 ID、状态与产物位置 | 清理或保留原因 |
| 提案 | 新建、合并、拒绝、批准或撤回 | 待填 | 来源、状态、覆盖键数、ID | 待填 | 本次 ID、状态 | 逐条记最终状态 |
| 构建 | 镜像部署、批准入队及知识代发布 | 待填 | 镜像、迁移版本、队列、活跃代 | 待填 | 本次镜像、构建 ID、提交与代 | 实际部署与活跃代 |
| 水位 | 演化扫描推进 | 待填 | `last_trace_timestamp` | 待填 | 运行后的水位 | 最终值、保留原因 |

## 常见坑

- 发现配置路径是 `/discovery-config`；演化配置路径是 `/evolution/config`。照速查表拼接项目路径。
- 完整扫描的空窗也可能推进 `last_trace_timestamp`，水位不会回退。记录 UTC 窗口和前后值，运行超时时用输出的完整 run ID GET 对应运行详情，确认现状后再决定是否重跑。
- 批准会自动入队增量构建。D2 先在提案待批时冻结，再批准、等待发布，最后配对。
- 应用 Pod 内使用 `/app/backend/.venv/bin/semantica-dataagent`。Neo4j 通知日志量大，查进度时筛选已知阶段标记，例如用 `grep -v 'Neo.ClientNotification'` 去掉通知行后再提取所需字段。
- 快照保存两处配置 API 的可回写非密钥字段，文件权限为 `0600`。恢复前核对目标地址、快照项目和键差异，两次配置 PUT 可能部分完成，失败时逐份重读后再处理。追踪源插件发生变化时，由维护者恢复插件和凭据。
- 日志与交接只记录所需的 ID、状态、计数与结论，禁止记录 Key、令牌、SQL 原文、补丁正文或对话正文。脚本只保留已知固定摘要，其他自由文本以短提示代替，详细诊断在受控工作台内完成。
