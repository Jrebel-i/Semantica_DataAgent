# 取数评测

评测命令面向数仓型项目，沿用 `semantica-dataagent eval-exec`。题集文件只放在本地或部署机（默认在 `data/eval/`，不入仓库），测试和文档不能引用真实题集的业务内容。

## 题集格式

题集是 YAML 列表，也可以写成 `{questions: [...]}`。每道题原有字段保持不变：

| 字段 | 含义 |
| --- | --- |
| `id` | 题号，题集内唯一 |
| `question` | 用户原话 |
| `expected_tables` / `expected_fields` | 期望命中的表和字段 |
| `caliber` | 业务口径 |
| `reference_sql` | 业务确认过的参考 SQL |
| `notes` / `dialect` / `clarify` | 可选；`dialect` 默认 `hive` |

#235 新增三个字段：

| 字段 | 默认值 | 含义 |
| --- | --- | --- |
| `category` | `未分类` | 覆盖统计用的题型分类 |
| `split` | `dev` | `dev` 或 `holdout`，由拆分命令写入 |
| `answer_confirmed` | `true` | 参考答案是否经业务确认；`false` 的题默认排除，显式开启只采集时才运行 |

旧题集缺少 `category`、`split`、`answer_confirmed` 时按“未分类、dev、已确认”运行，不需要改文件。新题如果答案还没经过业务确认，必须显式写 `answer_confirmed: false`。

示例：

```yaml
- id: q1
  question: 最近一年有多少订单？
  expected_tables: [shop.orders]
  expected_fields: [shop.orders.id]
  caliber: 订单数按订单编号去重，按 dt 过滤
  reference_sql: SELECT COUNT(DISTINCT id) FROM shop.orders WHERE dt >= '2025-01-01'
  category: 指标口径
  answer_confirmed: true
  split: dev
```

## 拆分开发集与留出集

```sh
semantica-dataagent eval-split --questions data/eval/questions.yaml
```

默认按 `category` 分层，用固定种子 `235` 和默认留出比例 30% 拆分（40 题时是 28 / 12），把 `split` 写回原文件。写回先写临时文件再原子替换，重复执行同一份题集得到相同结果。

常用参数：

- `--seed 235`：固定随机种子。
- `--holdout-ratio 0.3`：按比例计算留出题数。
- `--holdout-size 12`：直接指定留出题数，其余为 dev。
- `--dev-size 28`：直接指定开发集题数，其余为 holdout。

`--dev-size` 与 `--holdout-size` 同时给出时必须正好等于题数。固定种子和题集内容不变时，拆分结果可复现；调整题集后应重新检查每个 `category` 在两侧都有代表题。

## 运行评测

默认只跑开发集，并且每道题只跑一遍：

```sh
semantica-dataagent eval-exec \
  --questions data/eval/questions.yaml \
  --report "$HOME/wt/sda/scratch/eval/baseline" \
  --base-url http://127.0.0.1:8000 \
  --web-url https://dataagent.example.com \
  --token DATAAGENT_TOKEN \
  --agent pi --provider-id <provider> --model <model> \
  --max-queries 200
```

- `--split dev`：默认；只跑开发集。
- `--split holdout`：显式跑留出集，只在发版验收时使用。
- `--split all`：调试用；会同时跑两套题。
- `--repeat 3`：同一道题跑 3 遍，每遍新开一个对话。判对错只看多数判定：可比较遍数（`equal` 或 `different`）必须超过总遍数的一半；其中 `equal` 超过可比较遍数的一半算对，正好一半算平局（按答错计入 `tie`），否则算错。波动使用三态：所有遍都有可比较结果且一致时为 `stable`；至少两个可比较结果不同（即使其余遍不可比）时为 `volatile`；没有可比较结果，或只有一种可比较结果但其余遍不可比时，为 `unknown`。`unknown` 单独汇总，不能写成“不波动”或“稳定”。参考 SQL 正常执行时，`--repeat 1` 的 `equal`、`comparable` 和 `consistency_rate` 与升级前一致；参考 SQL 失败、跳过或可比较遍数不足一半的题在任何 repeat 下都归为 `uncomparable`。
- `--only q1,q2`：只跑指定题号，保留部署后的快速冒烟用法；题号必须在当前 `split` 且未被排除。
- `--web-url https://dataagent.example.com`：浏览器可访问的外部前端**站点根地址**，用于生成根路径 `/chat/<conversation_id>` 会话深链接。它只接受 `http(s)://host[:port]`（可带一个结尾 `/`），不能包含路径前缀、凭据、查询参数或片段。当前前端只识别根路径 `/chat/<id>`，没有验证过的反向代理子路径部署支持，因此 `https://dataagent.example.com/workbench` 会被明确拒绝，不会静默生成打不开的 `/workbench/chat/<id>`。它是独立参数，不从 `--base-url`、`DATAAGENT_PUBLIC_URL` 或监听地址推导；省略时报告仍写对话 id，但不会猜测链接。`eval-report` 也接受 `--web-url`，可给旧报告补链接；旧报告里的 `web_url` 若带路径前缀，重算时会明确报错，需要传入站点根地址修正。
- `--expected-categories a,b,c`：覆盖默认的期望题型列表（维度值筛选、时间语义、口径歧义、合法空结果、多表 Join）。
- `--max-queries`：按“题数 ×（repeat + 参考 SQL 一遍）”估算，默认 40。默认 28 道 dev 题跑 1 遍需要 56，跑 3 遍需要 112；跑完整开发集时要显式提高，例如 `--max-queries 200`。`--only` 冒烟保持默认即可。
- `--skip-reference`：不执行参考 SQL，此时所有题都是 `uncomparable`，不进一致率分母。与 `--collect-unconfirmed` 一起使用时，参考 SQL 一律不发送到执行接口。
- `--collect-unconfirmed`（别名 `--collect-only`）：显式采集 `answer_confirmed=false` 的题，保留每遍对话 id、工具调用、生成 SQL 和执行状态。必须同时给出 `--skip-reference`，否则在任何网络请求前拒绝。默认关闭，已确认题的默认运行方式不变。

会话深链接使用站点根路径下的 `/chat/<conversation_id>`；当前前端只识别根路径，不支持带路径前缀的反向代理部署。页面用当前登录身份请求 `/api/v1/conversations/{id}`，后端继续校验会话所有权，项目访问沿用现有规则；未登录时先登录，无权限的会话不会显示。打开 `/` 或 `/chat` 仍是新对话，行为不变。

未确认答案的题默认被排除，不计入任何指标，并在报告的 `excluded_unconfirmed` 和 Markdown“未确认答案”一节列出。它们仍会出现在“全部题集”覆盖统计里，用来判断题型是否存在；报告用 `question_set_coverage.includes_unconfirmed=true` 明确标注这一点，同时用 `confirmed_coverage_gaps` 单独给出已确认题缺失的题型。

开启 `--collect-unconfirmed --skip-reference` 后，所选 `split` 内的未确认题会实际运行，但题目保留 `answer_confirmed=false` 并标记 `collect_only=true`、`uncomparable_reason=answer_confirmed=false`。它们计入 `questions`、`runs`、`question_set_coverage`、`coverage` 和运行范围统计，但不进入 `equal`、`comparable`、`consistency_rate`、正确率或已确认题分母，`comparable_runs` 恒为 0。未确认题的参考 SQL 不发送到执行接口，因此不计算 `missing_condition_columns`、`condition_incomplete` 或参考列数。仅采集的未确认题收到澄清时不会自动把题集的 `caliber` 发回 agent：该口径尚未经过业务确认，回传会缩小题意并污染真实基线。报告仍保留该遍收到澄清的事实、`conversation_id`、已有 `tool_calls` 和无 SQL 状态。已确认题保持原有行为，收到澄清后自动发送经确认的口径追问。允许在 `eval-report` 中依据执行轨迹、工具调用等独立证据填写人工观察分类，但它写入独立的 `observed_failure_category` / `observed_failure_evidence`，不写入 `failure_category`，不进入已验证失败分类汇总，也不代表答案正确或错误。留出集仍要显式 `--split holdout`，只采集开发集时不会运行或泄露留出题内容。

参考 SQL 本身失败、或可比较遍数没有超过一半的题，`result` 为 `uncomparable`：不算错题，不进 `equal` / `comparable` / `consistency_rate` 的分母，并在 `excluded_uncomparable` 和 Markdown“不可比题目”一节单独列出。

报告同时写 `<report>.json` 和 `<report>.md`。JSON 顶层包含 `split`、`only`、`repeat`、`collect_unconfirmed`、`collected_unconfirmed`、`web_url`、`expected_categories`、`metrics`、`excluded_unconfirmed`、`excluded`、`excluded_uncomparable`、`failure_reasons`、`failure_categories`、`observed_failure_categories`、`coverage`、`evaluation_coverage`、`question_set`、`question_set_coverage`、`coverage_gaps`、`confirmed_coverage_gaps`、`scope_coverage_gaps`、`unconfirmed_only_categories` 和 `questions`。每道题包含 `answer_confirmed`、`collect_only`、实际 SQL、参考 SQL、逐遍的 `runs`（对话 id、外部链接 `conversation_url`、工具调用序列、实际 SQL、`sql_source`、`final_query`、agent 与参考执行状态、一致性结果），以及 `equal_runs`、`comparable_runs`、`result`（`correct` / `wrong` / `tie` / `uncomparable`）、`correct`、`volatility`（`stable` / `volatile` / `unknown`）、`volatile`（未知时为 `null`）、`volatility_reason`、`uncomparable_reason`、`failure_category`、`observed_failure_category` / `observed_failure_evidence`、`clarification_received` / `clarification_received_runs` 和 `clarification_followed_up` / `clarification_followed_up_runs`。每遍 `runs` 也分别记录 `clarification_received`、`clarification_followed_up`、`sql_source` 和 `final_query`。题目级的 `comparison` / `consistency` / `summary` 和展示用 SQL 取多数判定对应的第一遍，不再固定取第一遍。

核心指标只有一套多数口径：

- `equal`：多数判定为对的题数，等于 `correct`。
- `comparable`：可比较遍数超过一半的题数，是一致率分母。
- `consistency_rate`：`equal / comparable`；不再提供按第一遍计算的 `majority_consistency_rate`。
- `uncomparable`：参考 SQL 失败、参考 SQL 被跳过、已确认题可比较遍数不足一半，或未确认题仅采集的题数。
- `volatile`：已证明结果波动的题数，只计 `volatility=volatile`；不能把 `unknown` 当作稳定。
- `volatility_unknown`：没有足够可比较证据、无法判断是否波动的题数；与 `volatile` 分开汇总。

执行与澄清类指标的单位写进字段名或在本节固定：

- `execution_success` / `execution_total` / `execution_success_rate`：按遍统计，分母是实际发起了执行的遍数（有 SQL 的遍）。
- `clarified` / `clarified_runs`：兼容旧报告保留的字段，语义等同“收到澄清”，不要据此推断是否真的发送了自动追问；新代码和报告请优先使用下面的显式字段。
- `clarification_received` / `clarification_received_runs`：至少一遍收到澄清的题数 / 收到澄清的遍数。
- `clarification_followed_up` / `clarification_followed_up_runs`：至少一遍实际发送了自动追问的题数 / 实际发送自动追问的遍数。仅采集的未确认题收到澄清后不自动回传题集口径，因此为 0；已确认题保持旧的自动追问行为。
- `via_plan` / `via_plan_runs`：至少一遍实际观测到 `query_plan` 事件的题数 / 遍数。它记录计划路径事实，不表示最终 SQL 一定来自计划；最终采用来源看 `sql_source`。
- `no_sql` / `no_sql_runs`：至少一遍没有 SQL 的题数 / 没有 SQL 的遍数。
- `sql_source`（逐遍；题目级取展示遍）：被采用的最终业务 SQL 来源，取值为 `done` 或 `query_plan`；没有最终业务 SQL 时为 `null`。
- `final_query`：该遍（题目级取展示遍）是否产出了最终业务查询。
- `condition_incomplete` / `condition_incomplete_runs`：至少一遍缺参考 SQL 条件列的题数 / 缺条件列的遍数；仅采集的未确认题恒为 0。
- `confirmed_questions` / `collected_only_questions` / `collected_only_runs`：仅在开启 `--collect-unconfirmed` 时出现，分别表示参与计分的已确认题数、仅采集题数和仅采集遍数；`questions` 与 `runs` 包含仅采集部分。

Markdown 主表的“收到澄清”和“自动追问”两列分别对应上述字段，逐题明细和逐遍明细也分开显示，不会把收到澄清写成已追问。旧报告没有显式字段时，渲染回退到旧 `clarified` 的追问语义。

澄清与候选 SQL 的先后顺序决定最终性。澄清之后出现的 `done` SQL 只用于探查：报告把该遍记为 `sql=null`、`agent_sql=false`、`final_query=false`、`sql_source=null`，不调用执行接口。澄清之后出现、且服务端正常结束的 `query_plan` 是明确形成的计划，会保留并执行，记为 `sql_source=query_plan`、`final_query=true`；已确认题自动追问的第二轮再次出现“澄清→计划”时同样保留。澄清之前出现、且澄清后没有新计划的 `query_plan` 不作为最终答案。同一流先出现 `query_plan`、后出现 `done` 时，最终 SQL 采用 `done`（`sql_source=done`），但 `via_plan` 仍为 true，保留计划路径事实。

已确认题收到澄清后仍按原有流程自动追问；仅采集的未确认题不自动回填题集口径。`error` 事件或流读取异常出现时，即使此前已经收到最终候选 SQL，也会丢弃该 SQL，不发起执行。没有最终 SQL 的遍仍按 `no_sql` 统计。旧报告缺少 `final_query` 时按未知显示，不根据 SQL 是否存在推断最终性；旧 SQL 仍原样保留用于诊断。

覆盖统计分成三层，避免 `--only` 或只跑一个 split 时把别的题误报成缺失：

- `question_set_coverage`：全部题集（含留出集和未确认题）按 `category`、`split`、`answer_confirmed` 汇总。它只有计数，不包含题目内容或参考 SQL，不会泄露留出题答案。`includes_unconfirmed=true` 表示未确认题只参与“题型是否存在”的判断。
- `coverage` / `evaluation_coverage`：本次 `--split` + `--only` 实际评测范围的逐类结果，用于计算答对、答错、平局、不可比、已证明波动和波动未知；`failure_categories` 只统计已验证题，仅采集题的人工观察单独放在 `observed_failure_categories`，并继续以 `collect_only` 计数出现，但不影响答对与一致率分母。
- `coverage_gaps`：期望题型在**全部题集**中题数为 0 的类别，对应“题集缺少的题型”。某类题存在但全部答错不算覆盖缺口。
- `confirmed_coverage_gaps`：期望题型在**已确认题**中题数为 0 的类别，反映可用题集的缺口。
- `scope_coverage_gaps`：期望题型在**本次评测范围**中题数为 0 的类别。只用于说明这一轮没覆盖，不等于题集缺失。
- `unconfirmed_only_categories`：只有未确认题、尚无可用参考答案的题型。

题集里也不要为凑覆盖而补造题目。旧报告没有 `question_set` 元数据时，`eval-report` 会用报告里的已评测题目回退计算，并把 `question_set_coverage.source` 标为 `report_questions`、`includes_unconfirmed=false`。

## 失败归因与合并

失败分类固定为：

- 选错表
- 选错字段
- 口径错
- 取值错
- 时间语义错
- Join / 粒度错
- 该澄清没澄清
- 不该澄清却澄清
- 题目本身有问题

分类由人看过报告后填写。可以在一个 YAML 映射里写题号到分类：

```yaml
q1: 选错表
q2: 口径错
```

也可以写成对象列表，并为仅采集题附上独立证据：`[{id: q1, failure_category: 选错表}, {id: u1, failure_category: 口径错, evidence: "第 2 遍 agent status=succeeded，工具调用显示..."}]`。然后合并回报告并重算汇总：

```sh
semantica-dataagent eval-report \
  --report "$HOME/wt/sda/scratch/eval/baseline" \
  --categories "$HOME/wt/sda/scratch/eval/categories.yaml"
```

命令会更新 JSON 里的每题分类，重算 `failure_categories`、`observed_failure_categories`、`coverage` 和 `metrics.classified/unclassified`，并重写 Markdown。未知题号、不在枚举里的分类和非法 `evidence` 类型会直接拒绝。已确认题写入 `failure_category`；`collect_only=true` 的未确认题写入 `observed_failure_category`，有 `evidence` 时同时写入 `observed_failure_evidence`，`failure_category` 保持为空。Markdown 把后者单列为“仅采集题人工观察（答案未验证）”，明确它不是参考 SQL 验证出的结果判定，不进入正确率、结果一致率、可比较题或已确认题分母。修正分类时重复执行同一命令即可，后一次给出的值覆盖旧值；把某题写成空值可清空该题分类及观察证据。

检查点时按 `coverage` 和 `failure_categories` 查看已确认题“每类错误占几题”，`observed_failure_categories` 只用于仅采集题的独立观察，二者不能相加，也不能把观察分类当成已验证错误数。这是人工归因流程，不依赖 Langfuse 里的内容，也不在 CI 中自动运行。

## 批准前冻结评测

在待验提案仍待批时，从评测所用项目的应用数据库读取当前活跃代。冻结和配对的 `--report` 都指定一个新目录。

```sh
semantica-dataagent eval --project warehouse-a --questions data/eval/questions.yaml \
  --freeze-proposal PROPOSAL_ID --report data/eval/campaign-before

semantica-dataagent eval --project warehouse-a --questions data/eval/questions.yaml \
  --baseline data/eval/campaign-before --build-id BUILD_ID \
  --report data/eval/campaign-after
```

- 同一批次可重复指定 `--freeze-proposal`。等目标 Build 成功并发布新代后再配对。若另一个 Build 已切换活跃代，仍使用保留的目标代评分。冻结目录的 `baseline.json` 记录代、提案、版本和产物哈希。`scores.enc` 由应用密钥加密，配对时使用同一应用密钥读取。留出集只在共享报告中显示汇总。
- 显式 `--generation` 可用于单次 `eval`，读取该项目保留的已构建知识代。冻结和配对命令从项目与 Build 记录推导代。
- 两次运行使用同一份题集和设置。加 `--agent pi --model MODEL` 时，每题三遍，并使用 `DATAAGENT_EVAL_ADMIN_TOKEN` 取得服务端代绑定标记。Agent MCP 的常规身份仍由 `DATAAGENT_EVAL_MCP_TOKEN` 或由服务端签发的项目限定临时评测凭据提供。冻结评测的 MCP 使用知识读取和临时澄清，结果准确率一栏标注是否完成独立数据验证。
- 配对表按两端都有可比较结果的题计算变化。源提交含多个批准提案时使用批次归因。出现其他同项目构建、来源无法核实或构建配置变化时，报告保守标注「不可单独归因」。

## 业务文档段落基线评测

用于对固定项目、固定知识代的 `docs` 检索记录段落级基线（`semantica-dataagent eval-docs`），支持多条可接受段落、分类过滤、`top_k < 5` 与无答案题单独统计，以及正文 `content_hash` 锚点漂移检测。业务评测题集同样只放在仓库外（如 `data/eval/`），仓库内 `eval/demo/` 只保留基于 `samples/demo/knowledge/` 的合成最小样例。

### 段落标注格式

标注文件为 YAML 对象，顶层与逐题字段如下：

| 层级 | 字段 | 必填 | 含义 |
| --- | --- | --- | --- |
| 顶层 | `project` | 是 | 目标项目 id（无空白非空字符串） |
| 顶层 | `generation` | 是 | 锚定的知识代名称（无空白非空字符串） |
| 顶层 | `questions` | 是 | 非空题目列表 |
| 顶层 | `notes` | 否 | 可选说明 |
| 题目 | `id` | 是 | 题号，题集内唯一、无空白非空字符串 |
| 题目 | `question` | 是 | 用户业务问题 |
| 题目 | `acceptable_passages` | 是 | 可接受段落列表；无答案题必须显式写为空列表 `[]` |
| 题目 | `category` | 否 | 传递给 `docs` 检索的分类过滤条件；省略或 `null` 表示不过滤 |
| 题目 | `top_k` | 否 | 单题检索条数上限（`1`–`100`）；省略时使用 `--top-k`（默认 `5`） |
| 题目 | `notes` | 否 | 可选备注 |
| 段落 | `doc_id` | 是 | 文档引用（如 `document:metrics/definitions/sales.md`） |
| 段落 | `ref` | 是 | 段落引用（如 `document:metrics/definitions/sales.md#chunk-6`），同题内不可重复 |
| 段落 | `content_hash` | 是 | 段落正文 `content` 的 UTF-8 SHA-256 64 位十六进制摘要 |

示例见仓库内的合成最小样例 [eval/demo/docs_questions.yaml](../eval/demo/docs_questions.yaml) 与对应离线候选快照 [eval/demo/docs_candidates.json](../eval/demo/docs_candidates.json)（覆盖单答案、多可接受段落、分类过滤、`top_k < 5`、排名靠后、未召回与无答案题）。

### 运行基线回放

1. **离线回放（固定候选快照，不连接存储与 embedding）**：

```sh
uv run --directory backend semantica-dataagent eval-docs \
  --questions ../eval/demo/docs_questions.yaml \
  --candidates ../eval/demo/docs_candidates.json \
  --report "$HOME/wt/sda/scratch/eval-docs/demo"
```

2. **在线回放（针对已构建的项目与知识代执行 `docs` 检索，并可导出冻结候选快照供后续配对对照）**：

```sh
uv run --directory backend semantica-dataagent eval-docs \
  --questions data/eval/docs_questions.yaml \
  --project default \
  --generation demo_v1 \
  --top-k 5 \
  --save-candidates "$HOME/wt/sda/scratch/eval-docs/frozen-candidates.json" \
  --report "$HOME/wt/sda/scratch/eval-docs/baseline"
```

常用参数：

- `--project` / `--generation`：可选覆盖标注里的项目或知识代（例如知识代重建后加 `--generation <新代>` 复核段落 `content_hash` 是否漂移）。离线 `--candidates` 回放时要求候选快照与目标项目、知识代一致。
- `--top-k`：默认检索条数（`1`–`100`，默认 `5`）；单题显式配置了 `top_k` 时以单题为准。
- `--save-candidates`：按实际 `top_k` 召回预算捕获**最终融合后、重排前**候选前缀（保留前 30 条及完整的 top_k 返回窗口，实际条数受召回结果限制），原子保存为含 `candidate_stage="post_fusion_pre_rerank"`、`rerank_applied=false` 与逐题原始 `top_k` 的冻结快照（含 `project`、`generation`、`doc_id`、`ref`、`content_hash`、`content`、`section`、`score`、`sources`），供重排对照安全复用同一批未重排融合基线。
- `--strict-content-hash`：开启后，若命中段落 `ref` 的正文哈希与标注 `content_hash` 不一致或缺少正文，则不计为命中。默认模式仍按 `ref` 计算命中并在报告中明确标记漂移以便重建后复核。

### 指标与单独统计口径

- **可回答题核心指标（仅统计 `acceptable_passages` 非空且实际 `top_k >= 5` 的题目）**：
  - `fusion_prefix_coverage` / `window_coverage`（`candidate_coverage`）：分别度量融合前缀（前 30 条）与返回窗口（`[:top_k]`）内至少命中 1 条可接受段落的题数占比（均输出显式分子/分母）。
  - `Hit@5`：前 5 条内至少命中 1 条可接受段落的题数占比（输出显式分子/分母）。
  - `MRR`：首个命中可接受段落排名的倒数均值，未命中记 `0`（输出显式分子/分母）。
- **`top_k < 5` 查询单独统计**：放入独立的 `top_k_lt_5` 汇总块（报告其 `candidate_coverage` 与 `MRR`，`Hit@5` 记为 `N/A`），绝不进入 `Hit@5` 或主可回答 `MRR` 分母。
- **无答案题单独统计**：`acceptable_passages: []` 放入独立的 `unanswerable` 汇总块（记录召回至少 1 段题数、零召回题数及逐题有序 `ref` 供人工审阅），绝不进入任何可回答题分母。
- **哈希漂移检测**：若命中段落的 `content_hash` 与标注锚点不一致（或 `doc_id` 冲突），会在 `drift` 汇总、`results` 逐题记录与 Markdown“正文哈希漂移（需复核标注）”一节中显式标出。

### 成对对照评测与单项目灰度验收（`eval-docs-compare`）

`eval-docs-compare` 要求输入的候选快照显式声明 `candidate_stage="post_fusion_pre_rerank"` 与 `rerank_applied=false`，在**同一批未重排融合候选快照**上成对对比基线顺序与重排顺序，并直接复用在线重排输入构造（`rerank_client.rerank_docs_candidates` → `rerank_client.build_rerank_inputs`：`section + content`、省略 `path`、按固定 tokenizer 优先保留正文并确定性裁剪）。

1. **运行离线成对对照评测**：

```sh
uv run --directory backend semantica-dataagent eval-docs-compare \
  --questions ../eval/demo/docs_questions.yaml \
  --candidates ../eval/demo/docs_candidates.json \
  --non-target-questions ../eval/demo/docs_non_target_questions.yaml \
  --non-target-candidates ../eval/demo/docs_non_target_candidates.json \
  --key-questions doc01,doc02 \
  --rerank-url https://rerank.example.com \
  --rerank-model bge-reranker-v2-m3 \
  --min-hit5-delta 0.0 \
  --max-p95-ms 800 \
  --p95-metric model_http \
  --max-fallback-rate 0.05 \
  --exact-table-status pass \
  --exact-table-note "pytest tests/test_business_table_recall.py" \
  --report "$HOME/wt/sda/scratch/eval-docs/compare"
```

关键参数与 fail-closed 门禁预算（任意必需项缺失、未运行、无有效样本或未达标均返回 `hold` / `rollback`，不会误判为 `pass`）：

- `--key-questions id1,id2`（或题集内 `key_question: true`）：必须锁定至少 1 道关键口径题；默认开启 `--require-key-questions-pass`，任一关键题退步判 `rollback`，未退步但仍未命中或未提供关键题判 `hold`。
- `--non-target-questions` / `--non-target-candidates`：必须抽查 3～5 个非目标主题（合成演示样例见 [docs_non_target_questions.yaml](../eval/demo/docs_non_target_questions.yaml) 与 [docs_non_target_candidates.json](../eval/demo/docs_non_target_candidates.json)），要求对照实际生效且无异常排位下降。
- `--exact-table-status` / `--exact-table-note`：必须为 `pass` 且附本次验收证据说明（`uv run --directory backend pytest tests/test_business_table_recall.py -q`）。
- `--min-hit5-delta`（默认 `0.0`，要求 `Hit@5` 严格提升）、`--max-p95-ms`、`--p95-metric`（`model_http` 或 `end_to_end`，默认 `model_http`）、`--max-fallback-rate`（回退率上限，按 `fallback_count / total_rerank_attempts` 计算）。

2. **报告输出（`<prefix>.json` 与 `<prefix>.md`）**：

- `metrics`：可回答且 `top_k >= 5` 子集上的 `fusion_prefix_coverage`、`sent_batch_coverage`、`window_coverage`（`candidate_coverage`）、`Hit@5`、`MRR` 及显式分子/分母与差值；`top_k < 5` 与无答案题单独统计。
- `reliability`：`gate_p95_metric`、`p95_ms` / `mean_ms`、`model_http_p95_ms` / `model_http_mean_ms`、`end_to_end_p95_ms` / `end_to_end_mean_ms`、`fallback_rate`，以及按 `rerank_status`（`applied` / `fallback` / `skipped` / `off`）与 `rerank_reason` 的计数分布。
- `results`：逐题 `baseline_refs` vs `rerank_refs`、首命中排名与 `rank_delta`、变化分类（`improved` / `regressed` / `unchanged` / `unanswerable`）与关键题通过状态。
- `rollout_gate`：输出 `pass` / `hold` / `rollback` 结论与 6 项逐条门禁检查清单，并在 Markdown 附单项目灰度与回滚记录模板。

3. **单项目灰度与回滚验收流程**：

1. **锁定离线基线**：业务方与平台方共同锁定审定留出题集、关键题清单、`P95` 与回退率预算，先运行 `eval-docs-compare` 与 `test_business_table_recall.py`，确认门禁结论为 `pass`（`Hit@5` 提高、关键题 0 退步、非目标主题与查表回归通过、耗时与回退率达标）。
2. **单项目灰度开启**：仅对**一个**获准的 `warehouse` 类型项目在项目设置中显式开启 `docs` 重排（其余项目保持关闭），记录该项目 `id`、知识代 `generation`、策略指纹与开启时间。
3. **灰度观察与核验**：在观察窗口内核对请求级结构化日志/度量中的 `status`（`applied` / `fallback` / `skipped`）、`elapsed_ms` P95 与回退率，并抽检线上 `docs` 检索与 MCP 分页游标一致性。
4. **扩围或即时回滚**：若 `Hit@5`、关键题、查表回归、P95 或回退率任一项不达标，立即关闭该项目的重排开关即可恢复融合顺序并记录回滚结论；全部达标后再评估扩大灰度范围。

## 三档配对评测（#646）

使用业务已审定的题集。配对模式默认用 `--split holdout` 选出 SQL 留出题，段落题集只传已批准进入本轮评测的文件。演示 SQL 题集沿用历史格式，未逐题标注 split，以下命令显式用 `all` 跑维护者指定的演示集。

```sh
semantica-dataagent eval-exec \
  --questions eval/demo/questions.yaml \
  --docs-questions eval/demo/docs_questions.yaml \
  --docs-questions eval/demo/docs_non_target_questions.yaml \
  --split all --retrieval-mode paired --repeat 3 \
  --project default --generation <待发布候选代> \
  --base-url http://127.0.0.1:8000 --token DATAAGENT_TOKEN \
  --agent pi --provider-id <provider> --model <model> \
  --max-queries 500 --report "$HOME/wt/sda/scratch/issue-646/paired"
```

- `paired` 运行三档。也可以传 `docs`、`hybrid` 或 `structured` 采样单档。`--only` 可以同时选 SQL 和段落题号。配对模式默认重复 3 遍，预算上限按基线代与候选代的所有档合计估算。
- `--generation` 是待发布候选代。基线代和候选代各用独立的限代评测凭据跑同一组题：检索走各自的 `generation`，SQL 规划、指标版本核验和表目录读取也绑定各自的代。候选代等于当前发布代时仍会再跑一遍，作为「同代重跑」自检；只有阈值、零回归、可比性和五要素齐全才退出 0。
- 报告五要素是基线代、候选代、候选源提交、实际检索模式和执行环境。任一项缺失都不产生通过结论；临时候选代没有关联 Build 时 `source_commit` 为空，会以 `缺少源提交` 阻断，不能用当前源 HEAD 冒充。
- REST 问答与 SQL 执行沿用原有鉴权。每轮由管理员签发并撤销一个限项目、限 generation、限只读工具的评测凭据。runner 使用它读取知识。问答拒绝没有有效评测凭据的显式采样，生产模式和灰度名单由原设置接口管理。
- SQL 规划仍校验发布指针没有移动；候选代评测通过 `X-Dataagent-Eval-Baseline-Generation` 说明本次基线，发布指针变化时拒绝规划。执行认领时用保存的 `evaluation_generation` 校验候选代自己的指标版本，同时保留发布代 revision token 的变更检测。每档结束后复查发布代、检索设置和最新设置版本，并复查候选代记录未变化。历史代重跑需要先在隔离环境发布该快照。重跑时使用相同的报告元数据，并保持 SQL 数据、重排配置和模型服务环境一致。会话 ID、耗时和模型实际输出可以变化。

### 报告字段和分母

| 字段 | 含义 |
| --- | --- |
| `schema_version`, `metadata`, `evidence` | 报告版本、项目、基线代、候选代、基线/候选源提交、实际检索模式 `actual_mode`、执行环境、检索设置及其摘要、最新设置版本指纹（没有历史时为 null）、采样策略摘要、runner / provider / model、重复次数、题集 SHA-256、所选题号和 `candidate_read`。`evidence` 固定列出五要素，缺项进入阻断原因。 |
| `release_gate` | 发布判定及原因。`passed` 只在可比、全部阈值与零回归满足且五要素齐全时为真；`blockers` 区分空分母、不可比、指标回退、零回归失败和证据缺失，并决定 stderr 与退出码。`diagnostic_blockers` 只记录基线三档诊断原因，不参与发布判定。`source` 为 `candidate_double_read` 时是候选代双读结论；同代重跑保留 `same_generation_rerun`。 |
| `modes.<mode>.questions` | 原 exec 报告结构。每题有题级判定和各遍回答文本、SQL、执行状态及结果对比、引用、工具调用和澄清信息。 |
| `modes.<mode>.passage_questions` | 段落题的可接受段落、每遍引用和判定。评分类型 `citation_ref_match`。精确引用任一金标段落 ref 才算该遍命中。引用事件没有段落正文哈希，回答正文和标注代可用于人工核对。无金标段落的题保留运行记录，排除出通过率分母。 |
| `modes.<mode>.paired_metrics` | 通过率分母是所选确认 SQL 题和有金标段落的题。只有题级正确计入分子，含未通过及不可比题的总分母固定。澄清率分母是全部运行次数。引用构成分母是全部引用出现次数，`other` 包括表、字段等，零分母的比率为 null。稳定性统计重复结果，单次或证据不足归为 unknown。 |
| `comparisons` | 候选减基线。包含基线三档诊断对、实际模式的 `published_to_candidate`，以及其余各档的 `published_<mode>_to_candidate`。题级通过变化以 0/1 判定换算成百分点。通过率下限为 −1.0 个百分点，澄清率增幅上限为 +2.0 个百分点。`thresholds_met` 分别列出是否达标，`comparability` 列出不可比题。 |
| `comparisons.*.zero_regression` | 基线组通过的题号全集及题数。候选组未通过的子集列入 `regression_ids`，需要为空。基线没有通过题时，`met` 为 null。 |
| `sample_coverage` | 三个现有演示题集里，`nt01`–`nt04` 的金标来自操作文档，对应文档独有场景。多来源冲突、指标版本与 JOIN 例外没有经确认的对应样本。多个可接受段落不证明来源冲突，常规 JOIN 不算例外。只列本次选中的覆盖题。 |

JSON 保留各档原始结果，Markdown 提供逐题、逐遍和退化矩阵。演示段落标注的原始 generation 也记录在元数据里，便于核对金标来源。新增题仍走草稿和业务审定流程。
