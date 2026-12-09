# 本体语义数据示例：以「销售额」为例

本文用一个完整的例子说明：结构化的本体语义数据长什么样，一段业务口径文档怎样被整理成结构化知识，以及整理之后系统能多做什么。示例文件都在 [samples/ontology-sales](../samples/ontology-sales/)，能通过项目的格式校验和引用检查（见 [test_ontology_sales_sample.py](../backend/tests/test_ontology_sales_sample.py)）。

[本体语义数据是什么](#本体语义数据是什么) · [原来的文档](#原来的文档) · [整理之后](#整理之后) · [结构化带来的能力](#结构化带来的能力) · [自己动手](#自己动手)

## 本体语义数据是什么

本体语义数据是源目录 `model/` 下的一组 YAML 文件。**一个文件只放一个业务对象**（一张表、一个指标、一个概念域、一组规则），每个对象有全局唯一的 `ref`（例如 `metric:paid_sales`），对象之间只通过 `ref` 互相引用。

| 文件 | 放什么 | 回答什么问题 |
| --- | --- | --- |
| `model/datasets/<库>/<表>.yaml` | 表和字段的业务含义：显示名、同义词、使用说明 | 这个字段是什么意思、业务上叫什么 |
| `model/concepts/<领域>.yaml` | 业务概念、同义词，以及概念对应到哪些表或字段 | 用户说「GMV」，指的是哪个字段 |
| `model/metrics/<分类>/<指标>.yaml` | 一个指标的主口径和各种变体：计算式、必需过滤条件、统计粒度、依赖字段 | 这个数到底怎么算 |
| `model/knowledge/<分类>/<主题>.yaml` | 规则、例外、示例 | 有哪些特殊情况和注意事项 |
| `model/overrides/<id>.yaml` | 对拉取事实的单条修正 | 人工更正某个表、字段或关系 |

每个对象都可以带三类附加信息：

| 附加信息 | 记录什么 |
| --- | --- |
| `provenance` | 每个属性来自哪里（数仓拉取 `dtb` / 文档 `md` / 人工 `human` / 模型 `llm`）、属于哪一层（L0a 物理事实、L0b 算法推断、L1 人类权威、L2 模型推导）、是否经人确认 |
| `state` | 生命周期（在用 / 抑制 / 退役）、可信度（已验证 / 推断 / 过期 / 冲突）、是否处于 7 天复核期 |
| `evidence` | 这个属性出自哪份文档、哪一节、哪几行 |

完整格式见 [schemas/v2/model/README.md](../schemas/v2/model/README.md) 及同目录的 JSON Schema。

## 原来的文档

示例里「销售额」的口径原本写在两篇 Markdown 中。

[sales.md](../samples/ontology-sales/knowledge/metrics/definitions/sales.md)：

> 按支付成功时间归属日期，汇总支付金额；未支付和支付失败订单不计入。全额退款从净支付销售额中扣除。部分退款按实际退款金额扣除，退款发生日与支付日不同……测试订单与内部交易应排除。

[sales_order.md](../samples/ontology-sales/knowledge/metrics/sales_order.md)：

> 下单销售额按订单创建时间汇总订单应付金额，包含尚未支付的订单……两种同名销售额不可直接混用。

人能读懂，但机器很难可靠地判断：统计日期用哪个字段？「不计入」对应什么过滤条件？两种销售额哪个是默认？表结构变了会影响谁？

## 整理之后

```mermaid
flowchart LR
    C["概念 concept:sales_amount<br/>销售额（同义词：成交额、GMV、营收）"]
    M1["指标 metric:paid_sales<br/>支付销售额"]
    M2["变体 metric:paid_sales_ex_coupon<br/>剔除优惠券"]
    M3["指标 metric:order_sales<br/>下单销售额"]
    F1["shop.payments.pay_amount"]
    F2["shop.payments.paid_at"]
    F3["shop.payments.pay_status / is_test"]
    F4["shop.orders.order_amount"]
    F5["shop.orders.created_at"]
    R["规则 sales-refunds<br/>退款扣减、跨日例外、示例"]
    D["原文 sales.md / sales_order.md"]

    C -- "主映射：支付口径" --> F1
    C -- "映射：下单口径" --> F4
    C --> M1
    C --> M2
    C --> M3
    M1 -- "计算" --> F1
    M1 -- "过滤" --> F3
    M1 -- "统计粒度" --> F2
    M3 -- "计算" --> F4
    M3 -- "统计粒度" --> F5
    C -. "出处" .-> D
    M1 -. "出处" .-> D
    R -. "补充说明" .-> M1
```

### 概念：业务说法对应哪些字段

[model/concepts/commerce.yaml](../samples/ontology-sales/model/concepts/commerce.yaml)

```yaml
id: commerce
concepts:
  - ref: concept:sales_amount
    name: 销售额
    synonyms: [成交额, GMV, 营收, 交易额]
    maps_to:
      - ref: field:shop.payments.pay_amount
        is_primary: true
        condition: 支付口径：按支付成功时间统计，只计成功支付
      - ref: field:shop.orders.order_amount
        condition: 下单口径：按下单时间统计，含未支付订单
    references: [document:metrics/definitions/sales.md, document:metrics/sales_order.md]
```

「销售额」明确对应两个字段，并写清各自的适用条件。用户说「GMV」也能精确命中这个概念，不依赖语义相似度去猜。

### 指标：一个口径怎么算

[model/metrics/sales/paid_sales.yaml](../samples/ontology-sales/model/metrics/sales/paid_sales.yaml)（节选）

```yaml
metric:
  ref: metric:paid_sales
  name: 支付销售额
  concept_ref: concept:sales_amount
  expression: SUM(pay_amount)
  dialect: hive
  filters:
    - pay_status = 'SUCCESS'
    - is_test = false
  grain:
    entity_keys: []
    time: {field_ref: field:shop.payments.paid_at, unit: day, timezone: Asia/Shanghai}
  dependencies:
    table_refs: [table:shop.payments]
    field_refs:
      expression: [field:shop.payments.pay_amount]
      filter: [field:shop.payments.pay_status, field:shop.payments.is_test]
      grain: [field:shop.payments.paid_at]
    relationship_refs: []
  evidence:
    - {attribute: expression, doc_ref: document:metrics/definitions/sales.md}
  verified_by_human: true
  state: {lifecycle: active, credibility: verified, review: {status: none}}
variants:
  - ref: metric:paid_sales_ex_coupon
    name: 支付销售额（剔除优惠券）
    expression: SUM(pay_amount - coupon_amount)
    # ……
```

原文中的一句话被拆成了可以被机器检查的几部分：

| 原文 | 结构化字段 |
| --- | --- |
| 按支付成功时间归属日期 | `grain.time`：精确到字段 `paid_at`、按天、北京时间 |
| 未支付和支付失败订单不计入；测试订单应排除 | `filters`：两条必需过滤条件 |
| 汇总支付金额 | `expression`：`SUM(pay_amount)` |
| （原文没写，但对校验至关重要） | `dependencies`：用到了哪些字段，各起什么作用 |
| 出自哪篇文档 | `evidence` |

下单销售额在 [order_sales.yaml](../samples/ontology-sales/model/metrics/sales/order_sales.yaml)，统计粒度用的是 `orders.created_at`。

### 规则：无法写成公式的业务规定

[model/knowledge/sales/refunds.yaml](../samples/ontology-sales/model/knowledge/sales/refunds.yaml)

```yaml
id: sales-refunds
rules:
  - {id: full-refund, kind: rule, content: 全额退款从净支付销售额中扣除。}
  - {id: partial-refund-date, kind: exception, content: 部分退款按实际退款金额扣除；退款发生日与支付日不同，按退款日扣减，不回溯修改支付日的数据。}
  - {id: weekly-example, kind: example, content: 订单周日下单、周一支付成功，计入周一所在周的支付销售额，计入周日所在周的下单销售额。}
```

每条规则都有独立 ID，分为规则、例外、示例三类。构建时会渲染成只读的派生文档参与检索，引用时可以精确到单条规则。

### 表与字段：业务含义和属性来源

[model/datasets/shop/payments.yaml](../samples/ontology-sales/model/datasets/shop/payments.yaml)（节选）

```yaml
  - name: paid_at
    type: timestamp
    comment: 支付成功时间
    display_name: 支付时间
    synonyms: [付款时间, 成交时间]
    provenance:
      attributes:
        type:     {origin: dtb, layer: L0a}                                 # 来自数仓拉取，只能由拉取更新
        comment:  {origin: dtb, layer: L0a}
        synonyms: {origin: llm, layer: L2, verified: true, confidence: 0.9} # 模型补充、人工确认过
```

字段类型、分区这类物理属性只能来自数仓拉取；说明、同义词这类描述可以来自人工、文档或模型，冲突时按「人工 L1 > 模型 L2 > 拉取 L0」择优。

> [!NOTE]
> 真实项目中，表和字段的物理事实通常由拉取器写入 `ossie/<实例>/`，`model/datasets/` 只补充业务含义。示例为了自包含，把物理信息也写在了 `model/datasets/` 中。

## 结构化带来的能力

以用户提问「上周 GMV 多少？」为例：

| 步骤 | 依赖的结构化信息 | 效果 |
| --- | --- | --- |
| 1. 找到概念 | 概念的 `synonyms` | 「GMV」精确命中「销售额」，而不是靠语义相似度猜 |
| 2. 先反问 | 概念下有两个指标，`maps_to.condition` 写着各自的适用条件 | AI 先问「按支付还是按下单？」，每个选项都有出处 |
| 3. 生成 SQL | 指标的 `expression`、`filters`、`grain` | SQL 必须用 `SUM(pay_amount)`、带两条过滤条件、按 `paid_at` 分天统计，可以逐项核对 |
| 4. 绑定口径 | 指标的 `ref` 与内容哈希版本 | 查询计划绑定到 `metric:paid_sales` 的具体版本，口径若在确认前被修改，需要重新规划 |
| 5. 表结构变化 | 指标的 `dependencies` 按用途分组 | 若 `paid_at` 被删除或改了类型，系统知道它是该指标的统计粒度字段，自动把指标标为过期、暂停取数并生成修复建议 |
| 6. 说清来源 | `evidence`、`provenance`、`state` | 能回答「依据哪段原文、谁确认的、现在还可信吗」 |
| 7. 拦住错误 | JSON Schema 与引用检查 | 引用不存在的字段、ID 重复、格式错误时，读取阶段直接失败并报出文件路径 |

构建后，这些文件会成为 Neo4j 中的节点与关系，例如 `(概念)-[:MAPS_TO]->(字段)`、`(概念)-[:HAS_METRIC]->(指标)`、`(指标)-[:DEPENDS_ON {role}]->(字段)`。融合检索、澄清和取数校验都基于这张图，详见 [技术架构](architecture.md)。

## 自己动手

用项目的读取校验流程检查示例（或你自己的源目录）：

```bash
uv run --directory backend pytest tests/test_ontology_sales_sample.py
```

想检查自己写的文件，可以把示例目录复制一份再修改，例如把 `paid_sales.yaml` 中的某个 `field_ref` 改成不存在的字段，读取时就会报告悬空引用及其所在文件。

写 YAML 时注意：行内映射里带逗号的值需要加引号，例如 `type: "decimal(18,2)"`，否则逗号会被当成分隔符，校验会报错。
