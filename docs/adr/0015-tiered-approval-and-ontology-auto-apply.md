# 分层审批例外与本体层自动生效、结构化回滚

Status: accepted

## 背景

[ADR-0013](0013-unified-llm-knowledge-evolution-and-trace-source.md) 第 3 条把三路知识演进统一收口为“经 L1 静态校验后一律进入人工审批”。该规则保证了语义层零污染，但纯本体新增（新概念、无冲突同义词追加、无歧义映射）具有新增、可逆、不改变既有定义的特点，若也逐条人工审批，冷启动和演化会产生大量低风险审批噪音。

本 ADR 是对 ADR-0013 第 3 条的**有限修订**，不是全面取消审批。它只允许满足严格条件的纯本体新增自动生效，并为自动生效结果补充可审计、可恢复的结构化回滚。

## 决策

### 1. 审批例外范围

以下操作仍强制人工审批，红线不变：

- `metric_definition` 等语义层定义；
- 修改、删除或替换任何已批准定义；
- Markdown 来源产出的提案；
- 外键关系、Ossie 模型和知识文档；
- 术语歧义、映射未知或不唯一、同一映射命中多个物理目标；
- 已确认知识缺口发起的纠错、命中抑制或冷却池的提案；
- 项目冻结，或项目开关 `ontology_auto_apply_enabled=false`。

仅当提案是非 Markdown 来源、目标为 `overrides/semantic_overrides.yaml`、L1 校验通过，并且只追加新概念/同义词/映射时，才允许以 `approval_tier=auto`、`approval_origin=auto_l1` 自动提交。提交前必须重新读取当前有效代与最新 YAML，确认例外条件仍然成立；不成立则降级人工，不写半成品。

自动生效仍沿用 `CorrectionProposal` 的既有字段：`auto_applied` 记录是否由自动路径写入，`approval_tier` 记录路由档位，`approval_origin` 记录来源，`batch_id` 关联同批构建。实现与验证见 #595；本 ADR 不复制其完整路由矩阵。

### 2. 八级路由摘要

#595 在提案提交边界按以下优先级路由，详细矩阵以 #595 实现和开发交接文档为准：

1. L1 失败、重复活跃提案、冷却期或统一 `blocks_retry` 抑制：拒绝，不产生新行。
2. 项目冻结或 `ontology_auto_apply_enabled=false`：人工。
3. Markdown 文档、外键关系、语义层 `metric_definition`：人工。
4. 修改/删除任何已批准定义：人工。
5. 术语或映射歧义：人工。
6. 已确认知识缺口发起的纠错：人工。
7. 纯本体新增且未超配额：自动生效。
8. 超过批次配额：人工。

### 3. 批量配额

- 全局设置 `ontology_auto_apply_batch_limit` 控制一次运行/批次可自动生效的概念条目数，默认 `50`。计数单位是概念条目，不是提案数或 YAML 行数。
- 项目级开关 `ontology_auto_apply_enabled` 默认启用；显式关闭时全部路由到人工。
- 超过配额不会丢弃提案，而是整体降级人工审批。配额按运行证据或当前防抖批次的预留成员累计，避免拆成多个提案绕过限制。

### 4. 回滚与抑制

- 对带 `structured_patch` 的 YAML 覆盖提案，回滚按覆盖键在**最新 YAML** 上生成反向提交，只撤销该提案写入的键/同义词/映射。同一文件中的相邻异键编辑保持不变，因此不再依赖 `git revert` 的整提交文本逆放。
- 若目标键当前值不等于该提案写入后的快照，说明已被后续提案修改，返回 `409` 并要求管理员手工处理，不做自动合并。
- 若回滚会删除概念键，而当前有效代中仍有指标通过 `concept_ref` 或依赖信息引用该概念，返回 `409`，错误中列出引用方；解除引用后才可重试。
- 结构化回滚与既有 Git 回滚共用 `.git/dataagent-revert-<id>.json` journal 与 `recover_reverting()` 入口。journal 记录覆盖键、目标文件、提案前/后值快照和反向提交信息；反向提交成功但 SQLite 收尾前宕机时，恢复入口补完状态。重复恢复或同键已不存在按成功处理。
- 无法结构化的提案类型（Markdown 文档、Ossie、无 `structured_patch` 的旧路径）继续使用既有 `git revert` 路径；分流判据是提案是否带可解析的 `structured_patch` 且属于语义覆盖类目标。
- 回滚成功后在原提案的 `gate_report.proposal_suppression` 写入显式抑制标记，同时把提案置为 `reverted`、记录 `revert_commit_sha` 与 `reverted_at`，并把自动生效提案的 `auto_applied` 翻为 `false`。显式标记用于审计和说明抑制来源；实际冷却仍由 `proposal_suppression.duplicate_pool()` 依据 `reverted_at` 与项目冷却配置计算，二者共享同一行，不新增第二套判定逻辑。

## 影响

- 纯本体新增可以低延迟进入知识库，但仍受来源、项目开关、歧义、配额、抑制和 L1 门禁约束。
- 所有自动生效结果均可通过结构化反向提交精确撤回，不会因同文件相邻编辑而产生 Git 冲突。
- 语义层定义、删除与修改仍保持 ADR-0013 的人工红线；本 ADR 只暂停其中“纯本体新增也必须人工”的单一限制。
- 回滚后的重提继续使用现有项目级冷却池；显式抑制标记不改变 `proposal_suppression` 的判定逻辑。

## 相关

- [ADR-0013：统一大模型归纳的知识演进闭环、可插拔对话追踪源与人工审批收口](0013-unified-llm-knowledge-evolution-and-trace-source.md)
- #595：分层审批路由、本体层自动生效与批次构建追溯
- #596：结构化语义回滚、回滚后抑制与本文档
