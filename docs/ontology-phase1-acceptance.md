# 本体层一期验收对照表

范围为 [#421](https://github.com/Jrebel-i/Semantica_DataAgent/issues/421) 和 [#429](https://github.com/Jrebel-i/Semantica_DataAgent/issues/429)。
现场后端证据为 [issue_429.py](../backend/tests/e2e/checks/issue_429.py) 的 `check_ontology_phase1`。一期日志见 `~/wt/sda/scratch/429/acceptance-followup.log`，二期 #435 更新检查后的复验见 `~/wt/sda/scratch/435/acceptance-429.log`。
检查在测试集群 Neo4j、Milvus 和 embedding 上运行一轮全量、六轮增量。源目录使用 #425 夹具副本，覆盖定义取自 #426 和 #429。

| #429 验收项 | 证据 | 本票复验 |
| --- | --- | --- |
| 覆盖层 `concepts` 写入概念和映射 | 第 3 轮在图中读回 `retail-orders`，核对字段和表的 MAPS_TO 端点与属性。分段证据为 `issue_426.py::check_ontology_build` | 是 |
| `maps_to: []` 清空映射，含 Ossie 派生边 | 第 4 轮清空 `sales__orders`，其他概念边逐一比对。第 5 轮省略该键，派生边恢复。覆盖层自建概念清边沿用 #426 | 是 |
| 同 slug 的覆盖层优先 | 第 3 轮只给同义词、描述，核对合并后仅有一个节点，来源为 `overrides`，保留 Ossie 名称和原映射 | 是 |
| 修改概念后随知识代原子切换 | 第 4 轮用同一 SQLite 读快照轮询构建状态和当前代指针，发布后比对两代 Neo4j 节点清单、旧代属性和映射，核对物理节点和边的代隔离 | 是 |
| 旧项目无本体时照常构建 | `issue_426.py::check_ontology_build` 的 legacy 分支使用 `samples/demo`。见 `~/wt/sda/scratch/426/handoff-test.md` | 引用 |
| 指标 Markdown 与检索维持原行为 | 第 2、3 轮复用同一 Ossie 输入，基线覆盖层省略 concepts 和 concept_ref。两种指标、粒度行和旧指标正文均核对，无 concept_ref 的指标只出现在 Markdown，三个固定查询的 `scope=all` 结果集合相等且无本体条目。扣除概念后，embedding 输入数相等。完全无本体的旧项目检索沿用 #426 | 是 |
| Ossie 多 dataset 对应概念数 | 第 1 轮在图中核对 3 个 dataset 对应 3 个 Ossie 概念，ANSI_SQL 指标只出现在 `sales.md`。派生哈希键引用 `issue_425.py::check_ossie_ontology_incremental_build` | 是 |
| 计算字段无 MAPS_TO 边 | 第 1 轮精确匹配全部 3 条派生边及字段标签，目标集合排除 `doubled` | 是 |
| 悬空映射只告警，构建成功 | 第 3 轮核对目标不存在的告警，并验证实际边集合。分段证据为 #426 | 是 |
| 知识页树有「业务术语」 | #428 真实浏览器日志和桌面截图。本票限定运行 `KnowledgePage.test.tsx` | 组件测试 |
| 点击概念显示同义词、映射和指标 | #428 真实浏览器桌面与窄屏详情。本票限定运行 `KnowledgePage.test.tsx` | 组件测试 |
| 「人工」与「Ossie 派生」标签 | #428 真实浏览器桌面截图。本票限定运行 `KnowledgePage.test.tsx` | 组件测试 |
| 纠错页展示 concept 提案 diff | #428 浏览器对抗检查使用 concept 提案响应。本票限定运行 `CorrectionsPage.test.tsx` | 组件测试 |
| `pnpm --dir web check:types` | `~/wt/sda/scratch/429/types.log`，退出 0 | 是 |
| 删除概念计入 `affected_files.entities` | 第 7 轮核对删除哈希、概念节点及 MAPS_TO 和 HAS_METRIC 边。已知行为（#424 设计）：指标进入 `stale_overrides`，节点不产出，Markdown 保留 | 是 |
| 改名产生新哈希并更新节点 | 第 5、6 轮的 `entity_hashes` 仅 `concept:sales__orders` 改变，变更记账含该键，新代名称更新，旧代从代列表移除后，Neo4j 节点和 Milvus 集合均已清理 | 是 |
| Milvus 概念向量与代内图节点一致（#435） | 每轮核对 `scope=concepts` 的向量主键等于概念 ref，且没有指标定义向量。第 2–7 轮的 27 个非本体向量主键与基线完全一致 | 是 |
| 概念 REST 与图一致 | 第 3 轮比对 `GET /api/v1/concepts` 的数量与 ref 集合，并按 #427 的图读取辅助函数核对 `retail-orders` 详情 | 是 |

前端实跑共 2 个文件、68 个用例通过，日志为 `~/wt/sda/scratch/429/frontend.log`。
既有浏览器证据见 `~/wt/sda/scratch/428/handoff-test.md` 的「真实浏览器冒烟与截图所见」及「对抗检查逐条结果」，
对应 `browser-agy-harness.log` 和 `agy/adversarial-console.log`。

## 已知限制

- 同名概念在术语树里无法区分，点击详情可查看各自映射。见 #428 浏览器交接。
- `maps_to` 只能指向当前代的 field 或 table。
- 二期 #435 起，概念同时写入图和当前知识代 Milvus 集合。指标定义仍只入图。
- L2 悬空引用只告警。覆盖层指标引用已删除概念时的已知行为（#424 设计）：指标进入 `stale_overrides`，节点不产出，Markdown 保留。

逐轮验证、变异日志及复现命令见 `~/wt/sda/scratch/429/handoff-dev.md`。
