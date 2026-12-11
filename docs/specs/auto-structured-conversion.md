# 业务文档自动结构化转换（设计稿）

## 0. 一句话

把"业务文档 → 本体语义层"从"LLM 出提案 + 人工逐条审批"改成**全自动生成、多重门禁把关、无人工前置审批**：生成必须遵守可演进的两份规范模板；不合规先自动修复，仍不合规则拒绝落库；通过确定性门禁与独立模型保真校验的条目自动写入语义层；未覆盖的内容登记为待演化项，由后续文档逐步纠正。

## 1. 现状核查

以下每条均已核实到代码位置。

| 断言 | 核实结果 | 证据 |
|---|---|---|
| 抽取链已是"确定性管线 + 单次 LLM 调用 + 服务端后校验" | 成立 | `upload_extraction.py:963-1008`（worker 单锁领页）、`discovery_doc_source.py:1462-1536`（单次调用）、`discovery_doc_source.py:599-874`（候选校验） |
| LLM 调用无结构化输出约束 | 成立 | `knowledge_synthesizer.py:383-505` 只发 system+user，无 `response_format` / `temperature` / `seed` |
| 迁移链只产义务、不写概念 | 成立 | `document_migration.py:426-444`；`docs/specs/document-migration-closure.md:26,126` |
| 规范模板只读，无写入端点 | 成立 | `ontology_graph.py:637-655` 仅 GET；`app.py:642-660` 的 PUT 白名单不含 `ontology_template` / `semantic_template` |
| 生成侧不读模板、不按模板校验 | 成立 | `discovery_doc_source.py`、`document_migration.py`、`concept_stage.py` 均无模板读取 |
| 规范要求的 `validation_failed` 与 `validation_errors` 未实现 | 成立 | `migration_obligations.py:25-36` 只有 `unsettled/expressed/adjudicated`；`db.py:1308-1317` 无该列 |
| 模板要求的业务字段不在可执行 schema 中 | 成立 | `unsupported_dimensions` / `boundary_notes` / `platform_scope` / `time_semantics` / `canonical_sql` / `generation_status` 在 `schemas/v2/semantic_override.schema.json` 中不存在，且 `additionalProperties:false` |
| 概念认证字段是空壳 | 成立 | `concept.schema.json` 无 `certification` / `review_status`；`concept_api.py:117-119,485` 仅透传，恒为 `untracked` |
| 抽取的已知概念上下文在页开始时一次加载、批间不刷新 | 成立 | `discovery_doc_source.py:1253`、`877-1042` |
| 提案 id 与 `chunk_ref` 绑定，无同键唯一约束 | 成立 | `discovery_doc_source.py:316-330`；提案表无 `(project_id, target, status)` 唯一索引 |
| 抽取基准（最新 overrides）与审批基准（已发布代）不一致 | 成立 | `discovery_doc_source.py:1253,1347-1354`；`corrections.py:3395-3398,3505-3540` |
| `conflict` 只落 coverage，不进准入判据 | 成立 | `discovery_doc_source.py:686-693`；`coverage.py:609-625`；`retrieval_gate.py:52-101` |
| 准入只有覆盖率与少数硬条件 | 成立 | `retrieval_gate.py:52-101,190-392` |
| `narrative ≤ 20%` 是准入门禁之一 | 成立 | `coverage.py:32`；`retrieval_gate.py` narrative 分支 |
| 抽取默认只覆盖 `metrics` 分类文档 | 成立 | `discovery_api.py:155-157` |
| 自动生效路由已存在且默认启用 | 成立 | `corrections.py:713-749`（`decide_auto_apply`）；`project_context.py:1939-1950` |
| 七天复核窗口有接口、前端零调用 | 成立 | `auto_apply_review.py:544-598`；`web/src` 无调用 |
| 水位按 `generation` 维度，代清理即失效 | 成立 | `upload_extraction.py:819-830`；迁移 0070 删除水位 Trigger |
| 批内草稿预算 20 条 / 4000 字符，超限静默丢弃 | 成立 | `discovery_doc_source.py:87-88,148-165,1641-1644` |
| 已知概念上下文上限 100 条 | 成立 | `discovery_doc_source.py:1330-1349` |
| 无 token 计量、无 temperature/seed、超时 120s | 成立 | `knowledge_synthesizer.py:81-82,375-380,455-505` |
| 无抽取金标准集、无 P/R/F1、无 LLM-as-judge | 成立 | 全仓检索无命中；`docs/evaluation.md:165` 明确评测不在 CI |
| 条目可追溯缺 `source_obligation_key` | 成立 | `provenance.evidence_refs` 恒为空（`provenance.py:69,125`） |

结论：链路**能跑通**，但自动化所依赖的判据几乎全部缺失——模板不可执行、输出无结构约束、幂等基准错位、冲突无出口、质量不可度量。当前"能自动"只是流程层面能自动，判断层面仍是空的。

## 2. 问题定义

- **P1 规范不可执行**：两份规范是文档，生成侧不读、校验侧不验，字段集与 `schemas/v2` 还不一致。规范与实现存在结构性漂移。
- **P2 人工审批不可扩展**：业务文档数量与形态远超人工审阅能力，逐条审批实际会退化为"批量点通过"，既慢又不构成真实把关。
- **P3 幂等粒度错位**：同一页跨批、跨文档的重复概念无法拦截；提案键与 `chunk_ref` 绑定，重复候选只能靠事后去重兜。
- **P4 冲突无归宿**：跨文档对同一实体的不同描述只记 coverage 处置，既不阻断也不留存，无法被后续证据推翻。
- **P5 质量不可度量**：覆盖率区分不了"抽全"与"抽对"，错误陈述只要 disposition 为 `expressed` 也计入分子。
- **P6 不完整即死锁**：现有门禁以覆盖率阈值为准，文档达不到阈值即不得准入；而真实业务文档大量内容本就不该结构化。

## 3. 目标

1. 规范模板成为**可执行、可演进的契约**：生成侧按激活版本产出，校验侧按激活版本判定，模板变更不阻塞既有条目。
2. 转换全流程自动：生成 → 修复 → 确定性门禁 → 保真校验 → 自动落库，**无人工前置审批**。
3. 放行判据以确定性检查为主，LLM 只承担语义等价判断，且验证模型与生成模型**互相独立**。
4. 不允许"抽全"作为前提：未覆盖内容必须显式登记，并能被后续文档增量纠正。
5. 每条落地条目可回溯到原文的具体句子与文档版本，任何时刻可按文档粒度回滚。
6. 转换质量可量化：以金标准集测出错放率与错拒率。

## 4. 非目标

- 不追求一次抽全；不做全量重抽机制。
- 不改冻结快照不可变、Git 版本化 overrides、CAS 写入的既有约束。
- 不改迁移链（`migrate-documents`）的职责边界：它仍只产义务，不写概念。
- 不引入图片/扫描件/OCR 解析；非 Markdown 文档仍无入口。
- 不做多项目共享的全局模板注册中心；模板仍按项目存 `project_settings`。
- 不改变未来问答链路的读取方式。

## 5. 设计决策

### D1 模板可演进，不冻结

规范模板**不冻结**。维护者可以随时新增字段来承接新的业务含义。模板只需满足三条约定：可追溯改了什么、变更不做兼容、产出与判据同版本。

**D1.1 版本化**

- 模板存 `project_settings`，每条带 `template_version`（项目内单调递增整数）与字段级 `since_version`。
- 每次变更写 `project_audit`（动作 `ontology_template_update` / `semantic_template_update`），记录变更前后 diff 与操作人。
- 每条落库条目记录生成时使用的 `template_version`。

**D1.2 模板变更不做兼容处理**

模板可以随时增删字段、调整必填与枚举。变更后：

- 新产生的条目一律按新版本生成与校验。
- 既有结构化内容**不做兼容读、不做字段回填、不做版本迁移**。需要与新版对齐时，直接从源文档重抽，以源文档为唯一真相源。
- 校验器只认当前激活版本，不存在"多版本并存校验"的分支。

这一条的前提是：本体语义层的结构化内容随时可以由源文档重建。若某份源文档已不可重抽，其既有内容按当前模板重判即可，不保留旧判据。

**D1.3 生成侧与校验侧共用同一版本**

- 生成侧启动时读取激活版本，把该版本的字段清单注入 prompt；产出的 `template_version` 必须等于读取时的版本，否则拒收。
- 校验侧按激活版本判定，只认当前版本。
- 模板变更后在位进程需重新读取模板；未刷新前产出的条目按"版本不符"拒收并重抽，不做兼容。

### D2 文档形态识别与分流

在生成之前增加一层形态识别，按形态选择抽取策略。判定只看形态特征，不需要业务知识；判错的最坏结果是走了次优策略，不会产出错误数据，因此该层不需要保真校验。

| 形态 | 特征 | 策略 | 预期确定性占比 |
|---|---|---|---|
| 数据字典 / 表结构 | 大量表格、字段名列 | 程序化解析 → `tables` / `fields` | ~95% |
| 指标清单 / KPI 说明 | 指标名 + 公式 + 口径 | 程序化解析 + LLM 补语义 | ~70% |
| 制度 / 流程 | 条件-动作句式 | LLM 抽取 + 锚点门 | ~30% |
| 分析报告 / 纪要 | 长叙述 | LLM 全权，保真门权重最高 | ~10% |
| FAQ / 排障 | 问答对 | 显式 `no_slot`，登记理由 | 0（且是正确结果） |

该层取代现有 `doc_source_categories` 的隐式分流（`discovery_api.py:155-157`）——现有实现按分类白名单决定"抽不抽"，粒度粗且不可见。

### D3 生成：结构化输出约束 + 有限修复循环

生成不再依赖 prompt 里的文字规范，改为三层约束：

1. **生成时**：调用带 `response_format`（json_schema 模式），按激活模板生成，不符合 schema 的输出无法返回。
2. **校验时**：模板校验器逐字段判定，产出机器可读的 error list（字段路径 + 违反的规则 + 期望值）。
3. **修复时**：把 error list 原样回喂，最多 2 轮；仍不合规则拒绝落库并记录失败原因。

拒绝是终态，不是"转人工"。失败条目进入重抽队列，由下一页或下次上传触发。

### D4 幂等：会话级 known-set 与唯一键

- 抽取以**文档**为单位维持会话，每批处理完成后把本批新增的 slug 并入会话内 known-set；跨页从 DB 重新加载。解决"第 1 批 create、第 2 批再 create"的重复候选。
- 提案唯一键改为 `(project_id, doc_ref, section_ref, target_key)`，并在提案表加唯一约束；同一键的多批候选合并而非并存。
- **抽取基准与审批基准统一**：两者都以"当前已发布代 + 其上未发布的 overrides"为基底，避免抽取期间的正常审批把整条提案打成 `needs_review`。自动放行场景下这个 409 会变成永久堵塞，必须消除。

### D5 确定性门禁（五道硬门 + 两道软指标）

| 门 | 内容 | 性质 | 失败处置 |
|---|---|---|---|
| **结构门** | 按激活模板的 schema 校验 | 硬门 | 修复循环 ≤2 轮 → 仍败即拒 |
| **锚点门** | `source_quote` 逐字命中原文（容忍换行、全半角、空格差异） | 硬门 | 拒；不允许改写成"大意" |
| **引用门** | 引用的 `table` / `field` / `concept` 存在于物理模型与本体 | 硬门 | 拒（`requires_physical_schema` 已是雏形） |
| **数字门** | 原文出现的阈值、公式、口径数字与条目中的数字逐项相等 | 硬门 | 拒 |
| **变更门** | 与已发布代 diff 的字段集合与幅度；是否触达下游依赖 | 阈值门 | 超阈值走延迟生效 |
| 处置登记率 | 原文各段是否都有 disposition | **软指标** | 未登记段落自动入 `deferred` |
| 覆盖率 | `(expressed + kept_in_doc) / 总段数` | **软指标** | 仅观测，不作准入 |

设计要点：

- **能确定性判的绝不交给 LLM 判**。前四道硬门全部可复算、可重放、可把"为什么拒"原文回给模型。
- **处置门从硬门降级为软指标**（相对现状的 `retrieval_gate` 覆盖率准入）。理由：真实业务文档大量内容本就不该结构化，以覆盖率作硬门会逼模型把叙述硬掰成条目，制造虚假完备。
- **废除 `narrative ≤ 20%` 硬上限**。叙述占比高是文档的正常属性，不是缺陷。改为"叙述必须显式声明 + 可抽样复核"。
- 第⑤道变更门针对会打断下游的情形：`deprecate` 与指标 `expression` 变更风险最高，走延迟生效而非直接放行（复用 `auto_apply_review.py` 的复核窗口能力）。

### D6 保真门：独立模型、条目级、三票

唯一由 LLM 承担的判定环节。生成与验证必须互相独立：不同 provider、不同模型、验证侧看不到生成侧的 `action` / `reason` / `difference`，验证 prompt 不得复用生成 prompt 的措辞。

三票对应三种不同的失败模式，不是重复投票：

| 票 | 问题 | 判"通过"的举证要求 |
|---|---|---|
| 票 1 正向对读 | 原文这句话断言的口径，是否被该条目表达？ | 必须给出原文锚点片段 |
| 票 2 反向对读 | 该条目是否引入了原文没有的断言？ | 判"无"需给出该条目各字段的原文依据 |
| 票 3 回译对齐 | 从该条目重建一句陈述，是否与原文该段等价？ | 必须给出重建句与原文句的对齐点 |

规则：

- **条目级独立上下文**：一条一个请求，不把整篇塞进同一个上下文，避免互相污染。
- **举证责任在放行侧**：判"通过"需要证据，判"不通过"不需要。
- **任一票不通过即拦**，只退回该条目重抽，不退回整篇。
- 每票记录模型标识、prompt 版本、判定与证据，落 `gate_report`。

### D7 演化与纠正机制

既然接受"不完备"，必须同时给出纠正路径，否则不完整会永远不完整。四个机制：

**D7.1 源文档重建**
模板变更后需要对齐的既有内容，直接按当前模板从源文档重抽，不做字段级回填。重抽以文档为单位、可增量，不要求全量重建。

**D7.2 增量重抽**
水位从 `generation` 维度改为 `(doc_path, content_version, chunk_ref)` 维度。文档小改只重抽变化段；代清理不再导致同字节文档重抽。

**D7.3 条目级修正**
后续文档的新证据通过 `update` 动作修正既有条目。现有的三方 diff（document / current / suggested）保留；配合 D4 的基准统一，修正不再被代冲突打断。

**D7.4 冲突持久化**
`conflict` 从"只落 coverage 处置"升级为持久记录：同一 `target_key` 的多个 `source_quote` 并排保存，附各自出处与版本。新证据到来时可以推翻旧结论并把旧结论标为 superseded。冲突不阻塞准入，但必须可查、可裁决、可回溯。

另外，问答反馈链路已存在（`correction_proposals.source` 含 `feedback`），可复用为"用户发现答错 → 反推条目 → 修正"的入口。

### D8 自动放行与可回滚

门禁全过即自动写入，不经人工。但无人审的代价是错误会静默扩散，因此必须同时具备：

- **按文档粒度回滚**：能一键撤回某份文档贡献的全部条目，而不只做条目级 revert。
- **延迟生效**：`deprecate` 与指标 `expression` 变更进入观察窗，窗口内可撤回。
- **判定留痕**：每条放行记录 `gate_report`——哪几道门、哪个模型、几票、什么阈值、什么证据。

### D9 可追溯

每条落库条目 → `source_quote` → `doc_ref` + `section_ref` + `content_version` → 文档版本。

补齐现状缺口：

- `source_obligation_key` 真正写入（规范要求、代码无写入方）。
- `provenance.evidence_refs` 不再恒为空。
- 条目记录 `template_version`（仅供审计追溯，不参与兼容判定）。

## 6. 流程与状态机

### 6.1 主流程

```
文档上传
  ↓
① 形态识别 → 分流（程序化解析 / LLM 抽取 / 显式跳过）
  ↓
② 生成：结构化输出约束 → 校验 → 修复（≤2 轮）
  ↓
③ 确定性门禁：结构 / 锚点 / 引用 / 数字 / 变更
  ↓
④ 保真门：条目级三票对读（独立模型）
  ↓
⑤ 自动放行 → 写 overrides → 构建 → 语义层
  ↓
⑥ 未覆盖段落 → deferred 队列；模板变更 → 源文档重抽；冲突 → 冲突记录
```

### 6.2 条目状态机

```
pending
  → generating
     → invalid          （修复两轮仍不合规，退回重抽）
     → checked          （确定性门禁全过）
        → verifying
           → rejected   （任一票不通过，退回该条目重抽）
           → passed
              → published  （写 overrides + 构建）
```

### 6.3 关键不变式

1. 任何一步失败都有确定性出口：退回重抽或登记 deferred。**系统永不停摆在等人**。
2. 未通过门禁的条目永远不进入 `model/overrides`。
3. 模板变更永不使既有条目变成非法。
4. 放行记录必须能回答"凭什么放行"。

## 7. 契约与数据结构

### 7.1 模板

```
template_version: int            项目内单调递增
field.since_version: int         字段引入版本
field.required_since: int        必填生效版本
field.status: active | deprecated
```

### 7.2 条目

在现有 override entry 之上增加：

```
template_version: int         仅供审计追溯，不参与兼容判定
gate_report: { structure, anchor, reference, numeric, change, fidelity{ tickets[] } }
source: { doc_ref, section_ref, content_version, quote, quote_offset }
```

### 7.3 冲突记录

```
target_key, statement_a{quote, doc_ref, section_ref, version},
statement_b{...}, status: open | adjudicated | superseded,
winner, evidence
```

### 7.4 模型分工

| 角色 | 模型 | 约束 |
|---|---|---|
| 生成 | `deepseek-v4.1-flash-0.4#claude` | 结构化输出、`temperature=0`、error list 回喂 ≤2 轮 |
| 验证 | `glm-5.3-flash#claude` | 条目级、三票、去标注、举证责任在放行侧 |

两个模型均记录实际模型标识与版本，随 `gate_report` 落库。

## 8. 改造点清单

| # | 改造 | 位置 |
|---|---|---|
| 1 | 模板从只读文档 → 可执行 schema + 版本 + 写端点 + 审计 | `ontology_graph.py:637-655`；`app.py:642-660` 白名单 |
| 2 | `invoke_llm_json` 加 `response_format` / `temperature=0` / token 计量 | `knowledge_synthesizer.py:383-505` |
| 3 | 修复循环（error list 回喂，≤2 轮） | `discovery_doc_source.py:_process_batch` |
| 4 | 会话级 known-set + 提案唯一键 `(project_id, doc_ref, section_ref, target_key)` | `discovery_doc_source.py:1253,877-1042,316-330` |
| 5 | 抽取基准与审批基准统一 | `corrections.py:3395-3398,3505-3540` |
| 6 | 数字门、引用门 | `_submit_draft` 校验段 |
| 7 | 保真门（三票、去标注、条目级上下文） | 新增，复用 `invoke_llm_json` |
| 8 | 冲突持久化 | `coverage.py:609-625` 升级 + 新表 |
| 9 | 水位改 `content_version` 维度 | `upload_extraction.py:819-830`；迁移 0070 |
| 10 | `source_obligation_key` 写入 + provenance 打通 | `concept_stage.py`；`provenance.py` |
| 11 | 形态识别与分流 | 新增，替代 `discovery_api.py:155-157` 的隐式分流 |
| 12 | 准入判据调整：覆盖率降为软指标、废除 narrative 硬上限 | `retrieval_gate.py:52-101`；`coverage.py:32` |
| 13 | 自动放行接入门禁结果 + 延迟生效 | `corrections.py:713-749`；`auto_apply_review.py:544-598` |
| 14 | 按文档粒度回滚 | 新增，复用 revisions CAS（`semantic_overrides.py`） |

## 9. 票拆分

```
T1  模板契约与演进      schema 化、版本、写端点、审计、生成/校验同版本
T2  形态识别与分流      分类器 + 策略路由，替代隐式分类白名单
T3  生成与修复          结构化输出、模板校验器、修复循环、幂等会话
T4  确定性门禁与放行    锚点/引用/数字/变更四门，接入自动放行与延迟生效
T5  保真门              三票对读、去标注、条目级上下文、gate_report
T6  演化机制            增量重抽、基准统一、冲突持久化、provenance、按文档回滚
T7  金标准集与度量       5–10 份文档人工标注，测错放率与错拒率
```

依赖：T1 先行；T2 / T3 / T4 可并行；T5 依赖 T3 的产物结构；T6 与 T5 可并行；T7 贯穿全程，结论决定是否对叙述类文档更换生成模型。

## 10. 风险

| 风险 | 说明 | 缓解 |
|---|---|---|
| flash 级生成模型质量天花板 | 叙述类文档抽取质量可能不足 | T7 的错放率按文档形态分组统计；超标则对叙述类换更强模型 |
| 三票判定的实际判别力 | `glm-5.3-flash` 做语义等价判定可能偏宽松 | 窄问题 + 举证责任在放行侧；用金标准集单独测三票的判别力 |
| `deferred` 变垃圾场 | 未覆盖段落大量堆放、无人处理 | 按文档形态与分类统计 deferred 率；超阈值触发重抽规则改进 |
| 自动放行错误静默扩散 | 错误条目被问答与指标当即使用 | 按文档回滚 + 延迟生效 + 变更门拦高影响变更 |
| 抽取规模下的成本与吞吐 | 无 token 计量、worker 串行 | 本次补 token 计量；吞吐按下页为单位观测，不引入并行 worker |

## 11. 未决事项

1. 模板变更的审批权归属：谁能改模板（平台管理员 / 项目维护者 / 两者分级）。
2. `deferred` 队列的清理策略：是否设保留期，到期自动丢弃还是永久保留。
3. 叙述类文档是否从一开始就使用更强生成模型，还是先测后换。
4. 指标 `expression` 变更的延迟生效时长（现复核窗口为七天，是否沿用）。
5. 错放率的放行阈值定在多少（建议 < 2%，需金标准集实测后定）。
