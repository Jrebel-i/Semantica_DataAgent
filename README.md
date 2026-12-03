# Semantica DataAgent

Semantica DataAgent 是面向数据团队的开源数仓问答工具。它把指标文档、表结构和数仓任务 SQL 放进同一个可检索的知识库。分析师可以在 Web 工作台追问一个指标的口径和出处，工程师也可以通过 MCP 在自己的 AI 客户端里查字段、追血缘、校验 SQL。

[工作原理](#系统如何回答一个问题) · [快速开始](#快速开始) · [电商示例数据](samples/demo/) · [接入自己的数据](#接入自己的数据) · [开发文档](#开发与贡献)

## 从一个销售额问题开始

> 一笔订单周日下单，周一支付。这笔销售额算在哪一周？

按仓库示例里的**下单销售额**，应付金额归到周日所在周，未支付订单也计入。按**支付销售额**，支付金额归到周一所在周，只有成功支付才计入。一张报表如果只写了“销售额”，就需要先确认采用哪种口径。你可以直接打开两份定义，对照日期和金额的取法。[下单销售额](samples/demo/knowledge/metrics/sales_order.md) · [支付销售额](samples/demo/knowledge/metrics/definitions/sales.md)

沿着同一个问题，还可以继续往下查：

| 想弄清楚什么 | 可以让 DataAgent 做什么 |
| --- | --- |
| “部分退款怎么扣？依据在哪一段？” | 找到指标文档中的退款规则，引用对应章节。 |
| “订单表和明细表用哪个字段关联？” | 查看 `shop.orders` 的字段字典，结合表关系和上游任务 SQL 查找连接依据。 |
| “这段 SQL 漏了日期分区吗？” | 对照已接入的元数据检查表名、列名、分区过滤和 JOIN 条件。 |
| “文档里的口径过期了，怎么改？” | 从问答中提交纠错提案，由维护者审阅，再将修改写回 Git 管理的知识源。 |

## 系统如何回答一个问题

### 团队的资料怎样变成可查的知识？

指标手册解释“销售额怎么算”，字段字典写明“哪个字段是支付时间”，数据加工 SQL 记录“这张表从哪里来”。团队为项目构建知识库时，系统保留这些资料的出处，并建立两种互补的索引。

```mermaid
graph TD;
    A["指标手册与业务文档"] --> C["读取项目资料并保留出处"];
    B["表结构、字段和加工 SQL"] --> C;
    C --> D["解析文档、表字段和上下游关系"];
    D --> E["Neo4j：按名称、原文和关系查找"];
    D --> F["Milvus：按相近的含义查找"];
    E --> G["构建成功，项目知识库可供查询"];
    F --> G;
```

例如，用户说“实付金额”，语义检索可以帮忙找到措辞不同的“支付销售额”。如果接着问这个金额来自哪张表，系统还可以沿表和任务之间的关系找到加工 SQL，让读者对照原文判断。

### 用户提问后，系统怎样决定下一步？

```mermaid
graph TD;
    A["用户在工作台或自己的 AI 客户端提问"] --> B["在有权访问的项目中检索资料"];
    B --> C["读取相关指标定义、字段和任务 SQL"];
    C --> D["口径有歧义：请用户选定统计方式"];
    D --> E["按选定口径处理问题"];
    C --> E;
    E --> F["解释指标：给出答案并引用原文"];
    E --> G["查询金额：生成 SQL 并校验字段和关联条件"];
    G --> H["向用户展示查询计划，等待确认"];
    H --> I["用户确认后，由执行器查询业务数据库"];
    I --> J["返回结果摘要和下载入口"];
```

问“周日下单、周一支付，销售额算哪一周”，工作台可以引用两份定义，分别解释下单周和支付周。追问“上周的销售额是多少”时，如果口径仍不明确，Agent 可以先问“按下单还是按支付统计？”选定支付口径后，在已配置查询执行器的项目里，用户可以先看查询计划，确认统计日期和金额字段，再执行取数。

如果读者发现退款规则已经过期，还可以在对话中提交纠错提案。维护者审阅后将修订写回知识源，下一次构建会把新口径纳入检索。

## 快速开始

下面用仓库自带的电商资料构建一个数仓项目。示例问答读取文档和元数据，无需业务数据库账号。完整体验需要准备以下环境。

| 用途 | 需要准备 |
| --- | --- |
| 运行应用 | Linux 或 WSL、Git、Python 3.12、uv、Node.js 22 或 24、pnpm 10 |
| 构建和检索知识 | Neo4j、Milvus 2.5+、提供 OpenAI 兼容接口的 Embedding 服务 |
| 在 Web 中问答 | Docker，以及在线 Agent 可访问的对话模型服务和凭据 |

### 1. 安装依赖并准备示例目录

在仓库根目录执行。知识源使用仓库外的独立目录，后续纠错也会写回那里。

```bash
uv sync --directory backend --locked
pnpm --dir web install --frozen-lockfile
docker build -t semantica-dataagent-agent-runner:1.2.2 deploy/agent-runner

demo_source=$(mktemp -d "${TMPDIR:-/tmp}/semantica-demo.XXXXXX")
cp -R samples/demo/. "$demo_source/"
echo "$demo_source"
```

记下最后输出的路径，稍后填入工作台的「源目录」。长期使用时请为知识源选择持久目录。

### 2. 启动工作台

在同一终端初始化应用。首次运行会生成本地加密密钥，`init` 会输出管理员登录令牌，请保存该令牌。

```bash
mkdir -p data
export DATAAGENT_DB_PATH="$PWD/data/app.db"
if [ ! -f data/fernet.key ]; then
  (umask 077 && uv run --directory backend python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())' > data/fernet.key)
fi
export DATAAGENT_ENCRYPTION_KEY="$(cat data/fernet.key)"
uv run --directory backend semantica-dataagent init
uv run --directory backend semantica-dataagent serve
```

另开终端，在仓库根目录启动前端，然后打开终端打印的本地地址，用管理员令牌登录。

```bash
pnpm --dir web dev
```

### 3. 构建知识并提问

1. 在「平台设置」填写 Neo4j、Milvus、Embedding 的连接信息和 Embedding 模型名，将源目录设为上面输出的绝对路径。
2. 配置在线 Agent 的模型提供方、凭据和对话模型。知识构建使用 Embedding 模型，工作台对话使用这里选择的对话模型。
3. 选择默认数仓项目「业务数据」，使用 `canonical` 和 `markdown` 源适配器，在构建页面发起全量构建。
4. 构建成功后打开「问答」，输入 **“下单销售额和支付销售额分别按哪一天统计？请引用两份定义。”** 点击回答中的引用，对照示例里的两种口径。

要在自己的 AI 客户端里使用同一份知识，打开工作台的「MCP 接入」页面，按该页说明配置项目和访问令牌。本地后端的 Streamable HTTP 端点默认为 `http://127.0.0.1:8000/mcp/`。

## 接入自己的数据

- **已有指标手册或业务规范**：按示例的 `knowledge/` 目录组织 Markdown。只做文档问答时可创建文档型项目，按团队划分知识范围。[示例知识目录](samples/demo/knowledge/)
- **用文档生成知识草稿**：数仓项目可在知识发现中启用文档来源。[发往外部模型的数据](docs/discovery-model-data.md)
- **已有数仓元数据**：将表、字段、任务和依赖整理为标准 JSON，与 Markdown 一起构建。已有 Apache Ossie 语义模型的团队也可以启用 `ossie` 适配器。[数据格式](schemas/README.md) · [样例文件](samples/demo/)
- **需要执行查询**：为数仓项目配置查询执行器及相应凭据。Agent 可以先提出查询计划，经用户确认后执行。仓库内置 DTB AI Gateway 执行器，其他数据平台可以通过 Python 插件接入。[插件接口](docs/plugins.md)

## 开发与贡献

后端使用 Python 和 FastAPI，前端使用 React。Neo4j 存储表、字段、关系和全文索引，Milvus 提供向量检索，SQLite 保存项目配置、会话和审批记录。Web 工作台和外部 MCP 客户端共享同一套项目知识。

| 如果你想…… | 从这里开始 |
| --- | --- |
| 了解检索结果如何排序、何时需要澄清 | [融合检索](docs/fusion-search.md) |
| 增加新的元数据来源或查询执行器 | [插件开发](docs/plugins.md) |
| 接入新的在线 Agent | [Runner 接入指南](docs/agents/adding-an-agent.md) |
| 衡量问答和取数质量 | [评测指南](docs/evaluation.md) |
| 了解一次构建如何上线、知识纠错如何回写 | [架构决策记录](docs/adr/) |

欢迎提交 Issue 或 Pull Request。反馈问答问题时，请附上能复现问题的示例文档、提问和预期依据，方便维护者区分口径、检索和 SQL 校验问题。[GitHub Issues](https://github.com/Jrebel-i/Semantica_DataAgent/issues) · [开发规范](docs/code-standards.md)

## 许可证

[Apache License 2.0](LICENSE)
