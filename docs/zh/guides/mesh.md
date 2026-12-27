# Agent Mesh

Agent Mesh 让同一网关内或跨网关的 Agent 与工作区通过服务卡和消息协作：发送任务、回执结果、查询状态，并在需要时请求拉起目标服务。注册表与收件箱都是文件目录，没有数据库；协议采用“网关即代理”，Agent 只连接所在网关，跨机投递由网关按 `server.mesh.peers` 转发。

## 启用配置

Mesh 配置位于 `agent-gateway.yaml` 的 `server.mesh.*`，并依赖 `gateway-edge` 运行。本地单网关示例（`server.mcp` 缺省监听 `127.0.0.1:9001`）：

```yaml
server: {mesh: {enabled: true, gatewayId: gw-a}}
```

跨机场景需要监听可访问地址、设置共享 token 与对端列表：

```yaml
server:
  mcp: {bind: 0.0.0.0, port: 9001}
  mesh:
    enabled: true
    gatewayId: gw-a
    advertiseUrl: http://192.0.2.10:9001
    token: shared-mesh-token
    heartbeatTtlSeconds: 120
    peers:
      - {name: gw-b, baseUrl: http://192.0.2.11:9002, token: shared-mesh-token}
```

| 配置键 | 默认值 | 说明 |
| --- | --- | --- |
| `server.mesh.enabled` | `true` | 是否启用 Mesh 路由与工具 |
| `server.mesh.gatewayId` | 空 | 网关标识，缺省生成 `gw-<hostname>`（命名租户带哈希前缀）；多租户下必须各租户唯一 |
| `server.mesh.dataDir` | 空 | 服务卡与收件箱目录，缺省 `<tenant_root>/mesh` |
| `server.mesh.token` | 空 | 网关间共享 Bearer token；`bind` 非回环地址时必填 |
| `server.mesh.heartbeatTtlSeconds` | `120` | 心跳有效期配置（秒） |
| `server.mesh.peers` | `[]` | 对端网关列表，每项包含 `name`、`baseUrl`、`token` |
| `server.mesh.advertiseUrl` | 空 | 对外公布地址，用于网关卡与 Host/Origin 允许列表 |

## 快速上手

1. 在网关 A 注册本机服务卡：

```bash
curl -sS -X POST http://127.0.0.1:9001/mesh/register \
  -H 'Content-Type: application/json' \
  -d '{"card":{"id":"demo-agent","name":"demo-agent","kind":"agent","transport":"directory","endpoint":"demo-agent","startable":true}}'
```

`endpoint` 是收件箱根目录下的相对子目录；省略时使用服务 id。响应返回完整卡片，`owner_gateway` 自动填写为当前网关。

2. 发送消息并读取收件箱：

```bash
curl -sS -X POST http://127.0.0.1:9001/mesh/send \
  -H 'Content-Type: application/json' \
  -d '{"message":{"sender":"planner","recipient":"demo-agent","kind":"task","payload":{"task_id":"t-001"}}}'
```

```json
{"name": "service_inbox", "arguments": {"service_id": "demo-agent", "limit": 20}}
```

本机 directory 目标的消息会写入收件箱文件，目标状态改为 `pending`；启动消息改为 `starting`。目标离线且不是启动请求时返回 `target_offline`，响应带 `startable` 提示。

3. 查看服务、心跳与探测：

```bash
curl -sS http://127.0.0.1:9001/mesh/services
```

心跳与探测可通过 MCP 工具 `service_heartbeat`（`{"service_id":"demo-agent","status":"ready"}`）与 `service_probe`（`{"service_id":"demo-agent"}`）完成。跨机转发时，在网关 B 调用 `/mesh/send` 发给网关 A 的服务，网关会到 peer 查找目标并转发，响应带 `forwarded: true`；网关间调用超时为 3 秒，不可达返回 `peer_unreachable`。

## 工具、消息与状态

Mesh 启用时注册 8 个 MCP 工具，结果均为 JSON 字符串；Mesh 关闭时返回 `{"ok": false, "error_code": "mesh_disabled"}`。

| 工具 | 用途 |
| --- | --- |
| `service_list` | 列出本机与 peer 服务卡 |
| `service_register` | 注册或更新服务卡，`name` 作为 id |
| `service_deregister` | 注销服务卡（移入 `.trash`） |
| `service_heartbeat` | 刷新心跳，可更新状态 |
| `service_probe` | 探测服务是否存活 |
| `service_send` | 发送消息，可带 `reply_to` |
| `service_inbox` | 读取本机 directory 收件箱，默认返回最近 20 条 |
| `service_start` | 对 `startable` 服务发送 control 启动消息 |

消息类型 `kind`：`notify`、`task`、`reply`、`control`。`service_start` 以 `sender="gateway"` 发送 `payload={"action":"start"}` 的 `control` 消息，不会直接启动进程；目标已存活且状态不是 `offline` 时返回 `already_running`。

服务状态 `status` 取值：`offline`、`starting`、`ready`、`pending`、`busy`、`blocked`。心跳过期后卡片仍可读到，状态显示为 `offline`；存活判定为 `now - heartbeat_at <= ttl_seconds`。消息 `payload` 为 JSON 对象，序列化后不得超过 65536 字节。

## 服务卡与路由

| 字段 | 说明 |
| --- | --- |
| `id` / `name` | 服务唯一标识（匹配 `^[A-Za-z0-9._-]{1,64}$`）与展示名称，均必填 |
| `kind` | `workspace`、`agent`、`gateway`、`custom`，缺省 `agent` |
| `transport` | `directory` 或 `http`，缺省 `directory` |
| `endpoint` | 投递地址；directory 为收件箱子目录，http 为已配置 peer 同源 URL |
| `capabilities` | 能力标签数组 |
| `status` | 六种状态之一，缺省 `ready` |
| `startable` | 是否允许 `service_start` 拉起，缺省 `false` |
| `ttl_seconds` | 心跳有效期秒数，缺省 `120` |

路由表：

| 方法与路径 | 用途 |
| --- | --- |
| `POST /mesh/register` | 注册或更新服务卡（仅本机来源） |
| `POST /mesh/deregister` | 注销服务卡（仅本机来源） |
| `POST /mesh/send` | 投递或转发消息 |
| `POST /mesh/heartbeat` | 刷新心跳与可选状态 |
| `GET /mesh/services` | 列出服务，`remote=0` 只看本机；默认合并 peer |
| `GET /mesh/services/{service_id}` | 查询单个服务，包含已过期卡片 |
| `GET /mesh/health` | 网关身份检查，返回 `{"ok": true, "gateway": "<gatewayId>"}` |
| `GET /.well-known/agent-card.json` | 当前网关的服务卡（`kind=gateway`、`transport=http`、`capabilities=["mesh"]`） |

收件箱没有独立的 HTTP 读取路由，请使用 MCP 工具 `service_inbox`。注册表容量上限为 500 张卡，满时先清理过期或不可读的卡，仍无空位返回 `registry_full`。

## 安全与限制

- `/mesh/*` 与 `/.well-known/agent-card.json` 共用请求守卫：携带 `Authorization` 时必须匹配 `Bearer <server.mesh.token>`；未携带时仅允许回环来源；配置 `advertiseUrl` 后 `Host` 与 `Origin` 必须匹配允许列表。
- `/mesh/register` 与 `/mesh/deregister` 只接受本机来源，远端请求在解析请求体前返回 401 `unauthorized`。
- 远端发送可携带 `sender_card`，只吸收 `workspace` 或 `agent` 类型、`ttl_seconds` 不超过 300 秒，且不覆盖已有同 id 卡片；directory 卡的 `endpoint` 必须位于收件箱根目录内，http 卡必须与某个 peer 的 `baseUrl` 同源。
- `server.mesh.token` 只用于网关之间的 Mesh 调用，不替代 REST 与 MCP 的租户鉴权（见[多租户与鉴权](multi-tenant.md)）。
- 不保证投递、顺序或持久化；没有自动重试与死信队列。注销或容量清理会把卡片移入 `services/.trash/`；收件箱文件不自动清理。

常见错误码：

| 错误码 | HTTP 状态 | 含义 |
| --- | --- | --- |
| `invalid_card` / `invalid_message` | 400 | 卡片、消息或心跳字段非法 |
| `unauthorized` | 401 | 守卫拒绝或非本机来源注册 |
| `target_unknown` | 404 | 服务不存在或无法定位 |
| `target_offline` | 409 | 目标离线或不可启动 |
| `registry_full` | 409 | 服务卡达到上限且无可清理卡片 |
| `payload_too_large` | 413 | 消息 payload 超过 65536 字节 |
| `invalid_host` / `invalid_origin` | 421 / 403 | Host 或 Origin 不在允许列表 |
| `peer_unreachable` | 502 | peer 不可达或健康探测失败；本地写入失败返回 500 `delivery_failed` |

## 相关文档

- [多租户与鉴权](multi-tenant.md)
- [定时维护与摘要](scheduler-and-summarize.md)
- [MCP 工具参考](../reference/mcp-tools.md)
- [REST API 参考](../reference/rest-api.md)
- [配置参考](../configuration.md)
- [故障排查](../troubleshooting.md)
