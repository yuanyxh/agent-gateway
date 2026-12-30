# Agent Mesh

Agent Mesh lets agents and workspaces collaborate within one gateway or across gateways through service cards and messages: sending tasks, returning results, checking status, and requesting that a target service be started. The registry and inboxes are file directories with no database.

The protocol uses a gateway-as-proxy model: agents connect only to their own gateway, and cross-machine delivery is forwarded by the gateway according to `server.mesh.peers`.

## Enable Mesh

Mesh settings live under `server.mesh.*` in `agent-gateway.yaml` and require `gateway-edge` to be running. Local single-gateway example (`server.mcp` listens on `127.0.0.1:9001` by default):

```yaml
server: {mesh: {enabled: true, gatewayId: gw-a}}
```

For cross-machine use, listen on a reachable address and configure a shared token and peer list:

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

| Configuration key | Default | Description |
| --- | --- | --- |
| `server.mesh.enabled` | `true` | Whether Mesh routes and tools are enabled |
| `server.mesh.gatewayId` | empty | Gateway identifier; defaults to `gw-<hostname>` (named tenants include a hash prefix) and must be unique per tenant in multi-tenant mode |
| `server.mesh.dataDir` | empty | Service card and inbox directory; defaults to `<tenant root>/mesh` |
| `server.mesh.token` | empty | Shared Bearer token between gateways; required when `bind` is non-loopback |
| `server.mesh.heartbeatTtlSeconds` | `120` | Heartbeat validity configuration in seconds |
| `server.mesh.peers` | `[]` | Peer gateway list; each entry has `name`, `baseUrl`, and `token` |
| `server.mesh.advertiseUrl` | empty | Public address used for the gateway card and Host/Origin allowlists |

## Quick start

1. Register a local service card on gateway A:

```bash
curl -sS -X POST http://127.0.0.1:9001/mesh/register \
  -H 'Content-Type: application/json' \
  -d '{"card":{"id":"demo-agent","name":"demo-agent","kind":"agent","transport":"directory","endpoint":"demo-agent","startable":true}}'
```

`endpoint` is a relative subdirectory under the inbox root and defaults to the service id. The response returns the full card with the owning gateway filled in as the current gateway.

2. Send a message and read the inbox:

```bash
curl -sS -X POST http://127.0.0.1:9001/mesh/send \
  -H 'Content-Type: application/json' \
  -d '{"message":{"sender":"planner","recipient":"demo-agent","kind":"task","payload":{"subject":"t-001"}}}'
```

```json
{"name": "service_inbox", "arguments": {"service_id": "demo-agent", "limit": 20}}
```

Messages to a local directory target are written as inbox files and set the target status to `pending` (`starting` for a start message). If the target is offline and the message is not a start request, the call is rejected with a hint about whether the target can be started.

3. Inspect services, heartbeat, and probe:

```bash
curl -sS http://127.0.0.1:9001/mesh/services
```

Heartbeat and probing are also available as MCP tools: `service_heartbeat` (`{"service_id":"demo-agent","status":"ready"}`) and `service_probe` (`{"service_id":"demo-agent"}`).

For cross-gateway forwarding, calling `/mesh/send` on gateway B for a service on gateway A makes the gateway look up the target on peers and forward; the response marks it as forwarded. Gateway-to-gateway calls time out after 3 seconds and return an error when unreachable.

## Tools, messages, and status

When Mesh is enabled, 8 MCP tools are registered and their results are JSON strings; when Mesh is disabled, tool calls fail with a message that Mesh is not enabled.

| Tool | Purpose |
| --- | --- |
| `service_list` | List local and peer service cards |
| `service_register` | Register or update a service card; `name` is used as the id |
| `service_deregister` | Deregister a service card (moved to `.trash`) |
| `service_heartbeat` | Refresh heartbeat and optionally update status |
| `service_probe` | Probe whether a service is alive |
| `service_send` | Send a message, optionally with `reply_to` |
| `service_inbox` | Read a local directory inbox; returns the latest 20 messages by default |
| `service_start` | Send a control start message to a `startable` service |

Message `kind` values: `notify`, `task`, `reply`, `control`. `service_start` sends a start control message as the gateway; it does not start a process directly and reports that the target is already running when it is alive with a status other than `offline`.

Services are offline, starting, ready, pending, busy, or blocked. Expired cards remain readable and show as offline; liveness means the time since the latest heartbeat is within the heartbeat TTL. Message `payload` is a JSON object and must not exceed 65536 bytes when serialized.

## Service cards and routes

A service card must provide a unique id (matching `^[A-Za-z0-9._-]{1,64}$`) and a display name. Optional fields:

| Field | Values and default |
| --- | --- |
| `kind` | `workspace`, `agent`, `gateway`, `custom`; default `agent` |
| `transport` | `directory` (inbox subdirectory) or `http` (same-origin address on a configured peer); default `directory` |
| `endpoint` | Delivery endpoint |
| `capabilities` | Capability tags |
| `status` | Initial status; default `ready` |
| `startable` | Whether `service_start` may start it; default `false` |
| Heartbeat TTL | Seconds before a silent service is considered stale; default `120` |

Routes:

| Method and path | Purpose |
| --- | --- |
| `POST /mesh/register` | Register or update a service card (local origins only) |
| `POST /mesh/deregister` | Deregister a service card (local origins only) |
| `POST /mesh/send` | Deliver or forward a message |
| `POST /mesh/heartbeat` | Refresh heartbeat and optional status |
| `GET /mesh/services` | List services; `remote=0` returns local only, and peers are merged by default |
| `GET /mesh/services/{service_id}` | Look up one service, including expired cards |
| `GET /mesh/health` | Gateway identity check returning `{"ok": true, "gateway": "<gatewayId>"}` |
| `GET /.well-known/agent-card.json` | Service card of the current gateway (`kind=gateway`, `transport=http`, `capabilities=["mesh"]`) |

There is no separate HTTP route for reading an inbox; use the MCP tool `service_inbox`. The registry caps at 500 cards; when full it first prunes expired or unreadable cards and rejects registration if no slot frees up.

## Security and limits

- `/mesh/*` and `/.well-known/agent-card.json` share a request guard: when `Authorization` is present it must match `Bearer <server.mesh.token>`; when absent only loopback origins are allowed; with `advertiseUrl` configured, `Host` and `Origin` must match the allowlists.
- `/mesh/register` and `/mesh/deregister` accept local origins only; remote requests return 401 before parsing the body.
- Remote sends may carry a sender card; only `workspace` or `agent` cards are accepted, their TTL is capped at 300 seconds, and an existing card with the same id is never overwritten.
- A directory card's `endpoint` must stay inside the inbox root; an http card must share an origin with a configured peer's `baseUrl`.
- `server.mesh.token` is used only for gateway-to-gateway Mesh calls and does not replace tenant authentication for REST or MCP (see [Multi-tenancy and authentication](multi-tenant.md)).
- Delivery, ordering, and persistence are not guaranteed; there is no automatic retry or dead-letter queue. Deregistering or capacity pruning moves cards to `services/.trash/`. Inbox files are not cleaned automatically.

Common failure cases:

- Invalid card, message, or heartbeat fields return 400; authentication failure or non-local registration returns 401.
- A missing or unresolvable service returns 404; an offline or non-startable target, or a full registry, returns 409.
- A message over 65536 bytes returns 413; a Host or Origin outside the allowlist returns 421 or 403.
- An unreachable peer or failed health probe returns 502; a local write failure returns 500. Responses include a readable reason.

## Related

- [Multi-tenancy and authentication](multi-tenant.md)
- [Scheduled maintenance and summarize](scheduler-and-summarize.md)
- [MCP tools reference](../reference/mcp-tools.md)
- [REST API reference](../reference/rest-api.md)
- [Configuration reference](../configuration.md)
- [Troubleshooting](../troubleshooting.md)
