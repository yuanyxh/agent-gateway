# 多租户与鉴权

Agent Gateway 支持单进程服务多个租户：每个租户拥有独立的根目录、配置文件、记忆库与运行态；请求按租户上下文解析并选择 `local` 或 `jwt` 认证。多租户部署时，`gateway-edge` 与 `token-proxy` 读取严格租户表，记忆与调度 worker 由监督进程按租户拉起。

## 概念

| 概念 | 说明 |
| --- | --- |
| 租户 | 由 `tenant_id`、`user_id` 与 `root` 组成；`root` 必须是非空绝对路径，拒绝 `..` 与越界路径；命名租户配置位于 `<tenant_root>/agent-gateway.yaml` |
| 用户 | 租户内的调用者或所有者，JWT 场景下由用户声明解析 |
| 本地租户 | `tenant_id` 固定为 `local`；未配置租户表时使用，读取 `GATEWAY_HOME` 与 `GATEWAY_USER_ID`；本地环境变量只对本地租户生效 |

scope 标识支持三类格式：

| 格式 | 含义 |
| --- | --- |
| `tenant:<tid>` | 租户共享 scope |
| `tenant_public:<tid>` | 租户公开只读 scope |
| `personal:<slug>` | 个人 scope；本地租户形如 `personal:<user>`，命名租户形如 `personal:<tenant>:<user>`，用户名含不安全字符时追加哈希后缀 |

主体（Principal）包含可读 scope 集合与可写 scope 集合；可写必须是可读子集。本地主体与带 `admin` 角色的主体拥有管理权限；跨租户 scope 抛出 `scope_invalid`（400），越权写入或提升目标返回 403（`scope_forbidden` 或 `promotion_denied`）。

## 租户配置与认证

多租户列表通过 `GATEWAY_TENANTS` 以 JSON 数组提供，或使用单租户变量 `GATEWAY_TENANT_ID`、`GATEWAY_TENANT_ROOT`、`GATEWAY_USER_ID`：

```bash
export GATEWAY_TENANTS='[
  {"tenant_id": "team-a", "user_id": "alice", "root": "/srv/tenants/team-a"}
]'
agent-gateway --serve --service gateway-edge
```

租户 id 不得重复，root 不得相同或互相嵌套（按真实路径判断，包含符号链接）。命名租户必须在自己的 YAML 中显式声明 `server.auth.mode`，且只能使用 `jwt`；缺失或非法时按失败关闭返回 401 `unauthorized`。

`<tenant_root>/agent-gateway.yaml` 示例：

```yaml
server:
  mcp: {bind: 127.0.0.1, port: 9001}
  auth:
    mode: jwt
    members: [alice]
    jwt:
      issuer: https://idp.example.com
      audience: agent-gateway
      jwksUrl: https://idp.example.com/.well-known/jwks.json
      algorithms: ["RS256"]
      tenantClaim: tenant_id
```

| 模式 | 行为 |
| --- | --- |
| `local` | 本地租户缺省模式；只接受回环来源，不携带 `Authorization`；非回环或携带非空 `Authorization` 都返回 401；主体自动拥有全部可用 scope 且视为管理员 |
| `jwt` | 要求 `Authorization: Bearer <token>`；校验 `issuer`、`audience`、签名、过期与算法；用户必须出现在 `server.auth.members` 名单中，缺失或为空时全部拒绝 |

JWT 声明：租户声明必须与解析出的租户一致；`scope_ids`（数组或逗号/空白分隔字符串）给出可读 scope；`writable_scope_ids` 缺省只包含个人 scope 且必须是可读子集，显式空数组表示只读；`active_scope_id` 必须可读；`roles` 包含 `admin` 时拥有管理权限。请求头 `x-tenant-id` 与 token 中的租户声明不一致时返回 401 `unauthorized`。

| 配置键 | 默认值 | 说明 |
| --- | --- | --- |
| `server.auth.jwt.issuer` / `audience` | 空 | 期望的 `iss` 与 `aud`，必填 |
| `server.auth.jwt.jwksUrl` / `jwksFile` | 空 | JWKS 地址（仅 HTTPS 或回环 HTTP）与本地文件（须留在租户 root 内），至少填一个 |
| `server.auth.jwt.algorithms` / `clockSkewSeconds` | `["RS256", "ES256"]` / `30` | 允许的 JWT 算法与时钟偏差容忍秒数 |
| `server.auth.jwt.tenantClaim` / `userClaim` / `scopeClaim` / `agentClaim` | `tenant_id` / `sub` / `scope_ids` / `agent_id` | 租户、用户、可读 scope 与 agent 声明名 |
| `server.auth.jwt.jwksTtlSeconds` / `jwksMaxStaleSeconds` / `jwksMinRefreshSeconds` / `jwksFetchTimeoutSeconds` | `300` / `900` / `60` / `3` | JWKS 缓存新鲜期、陈旧上限、最小刷新间隔与拉取超时（秒） |

## 成员管理与进程角色

`server.auth.members` 支持 YAML 列表、逗号分隔字符串，或以租户 id 为键、`*` 为回退键的映射；`["*"]` 表示允许任意用户。`tenants validate` 校验租户表、命名租户配置与 JWT 成员，输出每个租户的 `tenant_id`、`root` 与 `members` 数量，失败退出码为 2；`members add`/`remove` 原子更新租户 YAML 的 `server.auth.members`，保持原有写法，写入前备份为 `agent-gateway.yaml.bak`，成功后清理配置缓存并输出 `members_updated` 事件。

```bash
agent-gateway tenants validate
agent-gateway members list --tenant team-a
agent-gateway members add --tenant team-a --user alice
agent-gateway members remove --tenant team-a --user alice
```

进程角色：

| 角色 | 租户来源 | 说明 |
| --- | --- | --- |
| `gateway-edge` / `token-proxy` | 严格租户表 | 外部入口按请求定位租户并鉴权；代理按请求解析租户并按租户 root 隔离用量 |
| `memory-worker` / `scheduler-worker` | 单租户 | 多租户表下直接启动会以退出码 2 结束 |
| `supervisor` | 严格租户表或单租户变量 | 为每个租户拉起记忆与调度 worker |

```bash
agent-gateway supervisor run --interval 0.5
```

监督进程为每个租户启动 `memory-worker` 与 `scheduler-worker`，子进程环境注入单租户变量并移除 `GATEWAY_TENANTS`；子进程异常退出时按指数退避重启（0.5 秒到 30 秒），租户之间互不影响，运行状态写入 `<tenant_root>/runtime/<role>.json`。

## 项目与 scope

项目声明配置固定为 `<project_root>/.agent-gateway/config.json`（仅版本 2）：

```json
{
  "version": 2,
  "project": {"id": "demo", "name": "Demo Project"},
  "ownership": {"tenant": "team-a", "owner": "alice"},
  "memory": {"scope": "personal:team-a:alice", "retrievalMode": "authorized"}
}
```

- `memory.scope` 决定项目的默认记忆 scope（缺省 `personal`）；`retrievalMode` 取 `personal`、`authorized` 或 `global`。
- 键名形如密钥的字段会被剥离并记录告警；命名租户的 `ownership.tenant` 必须与当前租户一致，否则返回 `project_path_denied`。
- 项目状态位于 `<tenant_root>/projects/<sha256(realpath)[:16]>/`；登记表是 `<tenant_root>/projects.json`，用 `agent-gateway projects register --project-id demo --root /srv/projects/demo` 与 `agent-gateway projects list --json` 维护。

跨 scope 复制记忆使用 promotion，保留审计与 `derived_from` 边。源 scope 必须可读、目标 scope 必须可写；目标是 `tenant:*` 或 `tenant_public:*` 时仅管理员或本地主体可调用：

```bash
curl -sS -X POST http://127.0.0.1:9001/api/memories/promote \
  -H 'Authorization: Bearer <your-jwt>' -H 'x-tenant-id: team-a' -H 'Content-Type: application/json' \
  -d '{"source_scope_id":"personal:team-a:alice","target_scope_id":"tenant:team-a","memory_ids":["mem-001"],"reason":"share with team"}'
```

响应字段包含 `source_scope_id`、`target_scope_id`、`promoted`、`sources`、`skipped`、`audit_ids`、`edges` 与 `count`。CLI 等价入口使用本地管理员身份：

```bash
agent-gateway memories promote --source-scope personal:team-a:alice \
  --target-scope tenant:team-a --memory-id mem-001 --reason "share with team"
```

## 观测、限流与错误

- `GET /health` 在租户解析成功时返回 `tenant_id`、`auth_mode`、`status`、`service`、`ready`、`components` 与 `quality` 等字段。
- `GET /metrics` 按当前租户过滤，包含 `agent_gateway_auth_denied_total{reason}`、`agent_gateway_jwks_age_seconds{source}`、`agent_gateway_rate_limited_total`、`agent_gateway_scope_backfill_remaining` 以及组件就绪与队列指标；不使用租户或用户高基数标签。
- 高消耗 REST 桶（`summarize`、`read`、`llm_chat`、`quality_score`、`quality_score_batch`）与 MCP 方法按主体限流（缺省每分钟 120 次）；超限返回 429 `rate_limited` 并带 `Retry-After` 头。

| 场景 | 状态码 | error_code |
| --- | --- | --- |
| 认证缺失或模式非法（非回环、携带 `Authorization` 的本地模式、命名租户缺少 `server.auth.mode`、JWT 缺少 Bearer token） | 401 | `unauthorized` |
| JWT 签名、过期、签发者、受众、算法或声明校验失败 | 401 | `invalid_token` |
| `x-tenant-id` 与 token 租户声明不一致 | 401 | `unauthorized` |
| 写入不可写 scope 或越权操作 | 403 | `scope_forbidden` |
| 非管理员的 promotion 越权 | 403 | `promotion_denied` |
| 非管理员调用管理接口 | 403 | `unauthorized` |
| 跨租户 scope 组合 | 400 | `scope_invalid` |
| 请求超过限流 | 429 | `rate_limited`（带 `Retry-After`） |

## 相关文档

- [记忆系统](memory.md)
- [Agent Mesh](mesh.md)
- [定时维护与摘要](scheduler-and-summarize.md)
- [质量评分](quality.md)
- [CLI 参考](../cli.md)
- [配置参考](../configuration.md)
- [REST API 参考](../reference/rest-api.md)
