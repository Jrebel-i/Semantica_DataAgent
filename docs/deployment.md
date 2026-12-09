# 部署与启动

本文说明如何在本机跑起 DataAgent，以及如何部署到 Kubernetes。集群环境、端口和运维细节见 [基础设施](infrastructure.md)。

[环境要求](#环境要求) · [本地启动](#本地启动) · [环境变量](#环境变量) · [在线 Agent 沙箱](#在线-agent-沙箱) · [Kubernetes 部署](#kubernetes-部署) · [备份与升级](#备份与升级)

## 环境要求

| 用途 | 需要准备 |
| --- | --- |
| 运行应用 | Linux 或 WSL、Git、Python 3.12、[uv](https://docs.astral.sh/uv/)、Node.js 22 或 24、pnpm 10 |
| 构建和检索知识 | Neo4j 5（Community 即可）、Milvus 2.5+、OpenAI 兼容接口的 Embedding 服务；可选 Rerank 服务 |
| 在线问答 | Docker（运行 Agent 沙箱），以及 Agent 可访问的大模型服务（Anthropic Messages / OpenAI Completions / OpenAI Responses 兼容） |
| 可选 | Langfuse（对话回顾）、数据平台执行器凭据（取数） |

## 本地启动

下面用仓库自带的电商示例 [samples/demo](../samples/demo/) 构建一个数仓项目。示例问答只读文档和元数据，不需要业务数据库账号。以下命令都在仓库根目录执行。

### 1. 准备外部依赖

已有可跳过。以下为本地开发示例：

```bash
# Neo4j
docker run -d --name sda-neo4j -p 7474:7474 -p 7687:7687 \
  -e NEO4J_AUTH=neo4j/change-me-please neo4j:5.26-community

# Milvus standalone（官方脚本）
curl -sfL https://raw.githubusercontent.com/milvus-io/milvus/master/scripts/standalone_embed.sh -o standalone_embed.sh
bash standalone_embed.sh start

# Embedding（OpenAI 兼容 /embeddings 接口，示例用 infinity + bge-m3）
docker run -d --name sda-embedding -p 7997:7997 \
  michaelf34/infinity:0.0.77-cpu v2 --model-id BAAI/bge-m3 --port 7997
```

### 2. 安装依赖并准备示例源目录

```bash
uv sync --directory backend --locked
pnpm --dir web install --frozen-lockfile
docker build -t semantica-dataagent-agent-runner:1.2.2 deploy/agent-runner

demo_source=$(mktemp -d "${TMPDIR:-/tmp}/semantica-demo.XXXXXX")
cp -R samples/demo/. "$demo_source/"
echo "$demo_source"
```

源目录必须位于本仓库之外，后续纠错也会写回那里。记下输出的路径；长期使用请选择持久目录。

### 3. 初始化并启动后端

```bash
mkdir -p data
export DATAAGENT_DB_PATH="$PWD/data/app.db"
if [ ! -f data/fernet.key ]; then
  (umask 077 && uv run --directory backend python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())' > data/fernet.key)
fi
export DATAAGENT_ENCRYPTION_KEY="$(cat data/fernet.key)"
export DATAAGENT_ADMIN_PASSWORD='change-me-please'   # Web 登录用，至少 8 位

uv run --directory backend semantica-dataagent init   # 执行数据库迁移、创建 admin，打印一次性管理员令牌
uv run --directory backend semantica-dataagent serve  # 默认监听 127.0.0.1:8000
```

- `init` 只能在空库上执行一次，输出的令牌用于 API / MCP 调用，请保存。之后修改密码可执行 `semantica-dataagent set-admin-password`。
- `serve` 启动时会自动迁移数据库；迁移前会备份为 `<db>.bak-<时间戳>`，只保留最近 3 份。

### 4. 启动前端

另开终端：

```bash
pnpm --dir web dev
```

打开终端打印的地址，用用户名 `admin` 和上面设置的密码登录。开发服务器只代理 `/api` 和 `/healthz`；MCP 客户端请直接连接后端 `http://127.0.0.1:8000/mcp/`。

### 5. 配置并构建知识

1. 「平台设置」：填写 Neo4j（如 `bolt://127.0.0.1:7687`）、Milvus（如 `http://127.0.0.1:19530`）、Embedding 地址（如 `http://127.0.0.1:7997`）和模型名，源目录填上面输出的绝对路径。
2. 配置在线 Agent 的模型提供方和对话模型；在「个人设置」保存你自己的大模型 Key。
3. 选择默认数仓项目「业务数据」，启用 `canonical` 和 `markdown` 源适配器，在构建页面发起全量构建。
4. 构建成功后打开「问答」，输入 **“下单销售额和支付销售额分别按哪一天统计？请引用两份定义。”** 点击回答中的引用，对照示例里的两种口径。

## 环境变量

| 变量 | 说明 |
| --- | --- |
| `DATAAGENT_DB_PATH` | **必填**，SQLite 文件路径 |
| `DATAAGENT_ENCRYPTION_KEY` | **必填**，Fernet 密钥，用于加密所有密钥类配置 |
| `DATAAGENT_LISTEN` | 监听地址，默认 `127.0.0.1:8000` |
| `DATAAGENT_ADMIN_PASSWORD` | `init` / `set-admin-password` 使用的管理员密码 |
| `DATAAGENT_PUBLIC_URL` | Agent 沙箱访问 MCP 的基地址，默认从监听地址推导 |
| `DATAAGENT_STATIC_DIR` | 生产环境由后端托管前端构建产物的目录 |
| `DATAAGENT_AGENT_MODE` | 在线 Agent 运行方式：`sandbox`（默认，Docker 隔离）、`k8s`（每轮一个 Pod）、`local`（本机进程，无隔离，仅限可信调试） |
| `DATAAGENT_AGENT_ROOT` / `DATAAGENT_PROJECTS_ROOT` | Agent 工作目录 / 非默认项目源目录根路径 |
| `DATAAGENT_AGENT_CPUS` / `DATAAGENT_AGENT_MEMORY` | 每个 Agent 沙箱的资源上限，默认 2 核 / 2g |
| `DINGTALK_*` | 钉钉登录配置，见[用户、登录与权限](users-and-permissions.md) |
| `GATEWAY_AGENT_KEY` | 历史查询挖掘使用的数据网关密钥（可选） |

Neo4j、Milvus、Embedding、Rerank、源目录等连接信息不走环境变量，由管理员在「平台设置」中保存（对应 `PUT /api/v1/settings`），完整键列表见[开发规范](code-standards.md)中的「运行应用」。

## 在线 Agent 沙箱

工作台里的每一轮对话都在独立沙箱中运行 pi、Claude Code 或 Codex，只能通过带轮次凭据的 MCP 访问知识：

- **Docker 模式**：容器挂在内部网络，只能经中继访问模型服务和 MCP 端点，资源受限，启动时清理孤儿容器。需要先构建 `deploy/agent-runner` 镜像。
- **K8s 模式**：每轮在会话命名空间创建一个 Pod，非 root、只读根文件系统、丢弃全部 capability；初始化容器设置 iptables 默认拒绝，只放行模型服务和 MCP，始终拦截内网、环回和云元数据地址。

## Kubernetes 部署

清单位于 [deploy/k8s](../deploy/k8s/)：

| 清单 | 内容 |
| --- | --- |
| `deploy/k8s/app/` | 应用镜像 Dockerfile（前端构建 + Python 运行时 + kubectl）、单副本 Deployment + 20Gi PVC + NodePort Service、会话命名空间、仅限会话命名空间的 RBAC、会话 NetworkPolicy、发布脚本 `release.sh` |
| `deploy/k8s/dev.yaml` 等 | Neo4j 5.26 Community 与 Milvus 2.5 StatefulSet |
| `deploy/k8s/embedding.yaml` / `rerank.yaml` | infinity + bge-m3 / bge-reranker-v2-m3，模型文件 SHA-256 校验通过才启动 |
| `deploy/k8s/langfuse/` | Langfuse 及其 Postgres、ClickHouse、Redis、MinIO |
| `deploy/agent-runner/` | 在线 Agent 运行镜像（pi、Claude Code、Codex） |

### 首次安装

```bash
# 1. 创建加密密钥 Secret（不要覆盖已有密钥）
kubectl -n semantica-dataagent create secret generic dataagent-encryption \
  --from-literal=key="$(python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())')"
# Neo4j 密码 Secret 参考 deploy/k8s/neo4j-secret.template.yaml；钉钉登录可选创建 dataagent-dingtalk Secret

# 2. 用引导 Pod 初始化数据库并保存管理员令牌，把源文件放到 /data/source
kubectl apply -f deploy/k8s/app/bootstrap.yaml
kubectl -n semantica-dataagent exec -it dataagent-bootstrap -- semantica-dataagent init
# 未启用钉钉时，还需进入 Pod 执行 semantica-dataagent set-admin-password 设置 Web 登录密码
kubectl -n semantica-dataagent delete pod dataagent-bootstrap

# 3. 部署应用
kubectl apply -k deploy/k8s/app
```

之后在「平台设置」中填写集群内的 Neo4j、Milvus、Embedding 地址和源目录 `/data/source`，配置模型提供方并触发全量构建。

### 日常发布

```bash
deploy/k8s/app/release.sh [tag]
```

脚本会打包当前提交、在构建机上构建并推送镜像、更新清单、执行 `kubectl apply -k` 并等待滚动完成，最后检查 `/healthz`。构建机、镜像仓库、部署机等可通过环境变量覆盖，见脚本头部。Agent 运行镜像需要单独构建和推送。

## 备份与升级

> [!IMPORTANT]
> 所有项目共享同一套 Neo4j、Milvus 和 Embedding 服务，按「项目 ID + 知识代」隔离数据。备份时需要同时保留 **SQLite 数据库、加密密钥、各项目的源目录 Git 仓库**。Neo4j 与 Milvus 中的数据都可以从源目录重建。

- 升级时 `serve` 会自动迁移数据库并先做备份。
- 回滚时需先恢复迁移前的数据库备份（同时删除 `-wal` / `-shm` 文件），再切回旧镜像，因为旧代码不认识新的数据库迁移版本。
