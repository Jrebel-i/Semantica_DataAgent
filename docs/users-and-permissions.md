# 用户、登录与权限

本文说明谁能登录、能做什么，以及如何接入企业账号体系。只想了解产品能做什么的读者请看 [README](../README.md)。

## 登录方式

| 方式 | 适合谁 | 怎么开启 |
| --- | --- | --- |
| **钉钉扫码登录** | 企业内的所有用户 | 配置 `DINGTALK_CLIENT_ID`、`DINGTALK_CLIENT_SECRET`、`DINGTALK_REDIRECT_URI` 三个环境变量即启用。可用 `DINGTALK_ALLOWED_CORP_IDS`（逗号分隔）只允许指定企业 |
| **管理员用户名密码** | 系统管理员，或未启用钉钉时 | `init` 时设置 `DATAAGENT_ADMIN_PASSWORD`，或之后执行 `semantica-dataagent set-admin-password`，至少 8 位 |

- 钉钉用户首次登录时按 unionId 自动建档。平台设置中可以指定新用户的默认角色，但不能是管理类角色。
- Web 会话默认 7 天有效（`DINGTALK_SESSION_TTL_SECONDS`），登出即吊销。
- Web 登录页不接受粘贴令牌。`init` 输出的管理员令牌只用于 API 和 MCP 调用。

### 接入其他企业身份系统

目前内置的外部身份源只有钉钉，**没有认证插件接口**，代码里也没有 OIDC、SAML、LDAP 或可信请求头登录。可选做法：

1. **增加一个 OAuth 提供方**：仿照 [auth_api.py](../backend/src/semantica_dataagent/auth_api.py) 中的钉钉流程实现「发起授权 → 回调换取用户信息 → 匹配或创建用户 → 签发会话」。`oauth_states.provider` 与 `user_sessions.auth_method` 已经是通用字段。
2. **由外部系统管理账号**：调用管理员 API `POST /api/v1/admin/users` 创建用户并签发长期令牌，用 `PUT /api/v1/admin/users/{id}/roles` 设置平台角色。

## 凭据类型

所有 REST 与 MCP 请求都使用 `Authorization: Bearer <token>`。

| 凭据 | 怎么获得 | 用途 |
| --- | --- | --- |
| **Web 会话** `sda_sess_…` | 钉钉登录或管理员密码登录 | 浏览器访问工作台 |
| **用户长期令牌** | `init` 输出的初始管理员令牌，或管理员在「用户管理」签发、重置 | 脚本调用 REST / MCP。明文只显示一次 |
| **MCP 服务账号** `sda_sa_…` | 用户在「MCP 接入」页自助生成，每人同时只有一个有效，再生成会吊销旧的 | 外部 AI 客户端连接 `/mcp/`，只能用于 MCP |
| **Agent 轮次凭据** | 每轮在线对话自动签发 | 锁定到对话、轮次和项目，轮次结束、用户停用或凭据版本变化即失效 |
| **评测凭据** | 评测入口签发 | 只读，绑定项目、知识代和工具白名单 |

管理员密码使用 scrypt 哈希；令牌在库中只存摘要。

## 角色与权限

权限分平台级和项目级两层，用户的有效权限 = 平台角色绑定 ∪ 目标项目角色绑定。平台级角色中的项目权限对所有项目生效。

| 角色 | 层级 | 能力 |
| --- | --- | --- |
| 平台管理员 `platform_admin` | 平台 | 全部权限：用户、角色、平台设置、项目生命周期 |
| 知识库维护者 `knowledge_maintainer` | 平台 | 基础成员权限 + 创建项目、编辑知识、构建、发布、审批纠错、确认变更影响 |
| 项目管理者 `project_manager` | 项目 | 基础成员权限 + 成员管理、项目设置、确认变更影响 |
| 平台用户 `platform_user` | 项目 | 基础成员权限：浏览项目、提问、读知识、看自己的历史、提交纠错 |

- 预置角色每次启动时按代码同步。管理员可以在 `/api/v1/admin/roles` 创建自定义角色，并为每个角色单独配置可用的 MCP 工具白名单。
- 取数、数据源、执行器、知识发现相关权限只对数仓型项目有效。
- 每次请求依次检查：是否授权 → 项目类型是否支持（不支持返回 422）→ 项目是否冻结或归档（写操作返回 409）。后台任务执行时会实时复核发起人权限；定时任务使用专用系统身份。
- 项目管理者只能委派「可委派且不超出自己权限」的角色，每个项目至少保留一个显式管理者。
- 权限点与角色定义的权威来源是 [permissions.py](../backend/src/semantica_dataagent/permissions.py)。

## 个人凭据与数据权限

DataAgent 不代持共享的数仓账号或模型密钥，敏感操作都绑定到具体的人。以下内容在工作台「个人设置」中保存：

| 个人凭据 | 用在哪里 | 未配置时 |
| --- | --- | --- |
| **数据平台密钥**（DTB / AI Gov Dev Key） | 取数、知识发现、数据探活都用发起人本人的密钥，数据权限由数仓平台按个人身份执行 | 提示先保存密钥 |
| **大模型 Key** | 在线对话使用提问者本人的 Key | 无法发起对话 |
| **个人环境变量** | 注入自己的 Agent 会话，系统保留名不可覆盖 | — |

以上密钥，以及模型提供方密钥、Langfuse 密钥等，都用 `DATAAGENT_ENCRYPTION_KEY`（Fernet）加密存储。

> [!CAUTION]
> `DATAAGENT_ENCRYPTION_KEY` 丢失或更换后，已有密文全部无法解密，目前没有轮换工具。请与数据库一同备份。

## MCP 客户端接入

在工作台「MCP 接入」页生成个人服务账号后，页面会给出现成的配置，例如：

```bash
claude mcp add --transport http dataagent http://<后端地址>:8000/mcp/ \
  --header "Authorization: Bearer sda_sa_xxx"
```

Codex 使用 `config.toml` 中的 `[mcp_servers.<name>]`，页面同样会生成。

- **项目选择**：每个 MCP 请求只服务一个项目。用查询参数 `?project=<id>` 或请求头 `X-Dataagent-Project` 指定；不指定时，能访问默认项目就用默认项目，否则只能访问一个项目时用该项目，否则报错并列出可选项目。项目不存在和无权限返回同样的「项目不存在」。
- **工具授权**：每次调用工具都要同时满足工具对应的权限点（例如 `execute_query` 需要 `sql.execute`）和角色的 MCP 工具白名单。
- 本地开发时，前端开发服务器不代理 `/mcp`，请直接连接后端端口。
