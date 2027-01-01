# REST API 参考

本文列出 agent-gateway 的 HTTP 接口：`gateway-edge`（默认 `http://127.0.0.1:9001`）提供 MCP、`/api/*`、Mesh 与健康接口，`token-proxy`（默认 `http://127.0.0.1:8613`）提供模型代理与用量接口。文末示例的响应为节选，实际字段因配置与数据而异。

## 通用约定

- 请求与响应均为 UTF-8 JSON；MCP 端点与代理流式响应使用 SSE，`/api/*` 返回单个 JSON 对象。
- 成功响应通常带 `ok: true`；错误响应形如 `{"ok": false, "error_code": "..."}`，部分记忆与旧版接口保留 `{"error": "..."}`。错误码登记在 [contracts/conventions.json](../../../contracts/conventions.json)。
- 回环默认免令牌；非回环部署必须配置 `server.mesh.token`，请求需带 `Authorization: Bearer <token>`。管理接口要求 admin 或 local 身份，多租户规则见[多租户与鉴权](../guides/multi-tenant.md)。
- 高消耗接口按主体限流，超限返回 429 `rate_limited` 与 `Retry-After` 头。
- 分页接口返回 `limit`、`offset`、`count`、`total`、`has_more`、`next_offset`、`next_cursor` 与 `remaining`；字符预算或扫描超限时返回 `truncated` 与 `truncated_by`。
- 时间统一为 UTC RFC3339 毫秒格式；请求可带 `X-Trace-Id`，质量评分与代理响应也在 `X-Trace-Id` 头返回追踪 ID。

## 鉴权与租户声明

- 单租户或本地租户通过 `GATEWAY_TENANT_ID`、`GATEWAY_TENANT_ROOT`、`GATEWAY_USER_ID` 提供租户标识、根目录与用户；多租户通过 `GATEWAY_TENANTS` JSON 数组提供每项的 `tenant_id`、`user_id` 与 `root`。
- `local` 模式只接受回环请求且不携带 `Authorization`；`jwt` 模式要求 `Authorization: Bearer <token>` 并校验签名、签发者、受众、过期与时钟偏差。
- JWT 公开声明：

  | 声明 | 用途 |
  | --- | --- |
  | `tenant_id` | 租户，声明名可由 `server.auth.jwt.tenantClaim` 配置 |
  | `sub` | 用户，可由 `server.auth.jwt.userClaim` 配置 |
  | `agent_id` | 可选，可由 `server.auth.jwt.agentClaim` 配置 |
  | `scope_ids` | 可读 scope，数组或逗号/空白分隔字符串，可由 `server.auth.jwt.scopeClaim` 配置 |
  | `writable_scope_ids` | 可写 scope，缺省仅个人 scope 且必须是可读子集，空数组表示只读 |
  | `active_scope_id` | 活动 scope，必须可读 |
  | `roles` | 包含 `admin` 时为管理员 |

- `x-tenant-id` 请求头存在时必须与令牌中的租户声明一致；认证失败、令牌无效、越权与限流分别返回 401、401、403 与 429。

## 路由索引

### MCP、健康与观测

| Method | Path | 用途 |
| --- | --- | --- |
| GET, POST, DELETE | `/` | MCP Streamable HTTP 端点（与 `/mcp` 等价） |
| GET, POST, DELETE | `/mcp` | MCP Streamable HTTP 端点 |
| GET | `/health` | gateway-edge 健康检查，有效租户上下文下始终返回 200，`status` 为 `ok` 或 `degraded`，并报告 `ready` 与组件；租户上下文无效时返回 400 |

### REST 能力接口

| Method | Path | 用途 |
| --- | --- | --- |
| POST | `/api/prompts/reload` | 清除进程内提示词模板缓存（admin） |
| POST | `/api/summarize` | 对文本执行一次摘要 |
| POST | `/api/read` | 读取网页并转换为 Markdown |
| POST | `/api/llm/chat` | 通过统一 LLM 出口发起对话 |
| POST | `/api/quality/score` | 单篇内容质量评分 |
| POST | `/api/quality/score_batch` | 批量质量评分与统计 |
| GET | `/api/quality/stats` | 读取质量评分统计 |
| GET | `/api/storage/health` | 查询企业存储后端健康与就绪状态（admin） |
| GET | `/api/storage/capabilities` | 查询 13 个存储端口的能力与预算策略（admin） |
| POST | `/api/storage/migrate` | 按游标从本地快照导入并自动备份（admin） |
| POST | `/api/storage/backup` | 按游标分批导出记忆记录（admin） |
| POST | `/api/storage/restore` | 幂等恢复记忆记录并支持游标续跑（admin） |
| POST | `/api/memory/add_knowledge` | 向冷层写入一条知识 |
| GET | `/api/memories/recent` | 分页列出近期记忆 |
| POST | `/api/memories/processed` | 设置或清除记忆处理位 |
| POST | `/api/memories/status` | 更新记忆生命周期状态 |
| GET, POST | `/api/memories/archive` | 查看归档计数，执行归档或回滚（POST 为 admin） |
| GET | `/api/memory/schedules` | 只读查看调度任务状态 |
| GET | `/api/memory/anchor-summaries` | 只读查看锚点摘要队列与缓存状态 |
| POST | `/api/memories/promote` | 将记忆跨 scope 晋升（admin） |
| POST | `/api/memory/network/promote` | 将网络突触跨 scope 晋升（admin） |
| POST | `/api/memory/snapshot/export` | 导出记忆快照到租户根目录内路径 |
| POST | `/api/memory/snapshot/restore` | 校验并恢复记忆快照（admin） |
| POST | `/api/consolidation/run` | 手动触发 daily 或 weekly 整理（admin） |
| GET | `/api/retrieval/stats` | 读取检索 trace 统计与近期样本 |
| POST | `/api/retrieval/rebuild` | 触发检索向量重建（admin） |
| GET | `/api/retrieval/rebuild/status` | 查看重建进度 |
| POST | `/api/retrieval/diagnose` | 对查询执行检索诊断 |
| POST | `/api/retrieval/calibrate` | 标定相关性地板并写入阈值文件（admin） |

### Mesh 路由

| Method | Path | 用途 |
| --- | --- | --- |
| POST | `/mesh/register` | 注册或更新服务卡，仅本机来源 |
| POST | `/mesh/deregister` | 注销服务卡，仅本机来源 |
| POST | `/mesh/send` | 投递 Mesh 消息，必要时转发到 peer |
| POST | `/mesh/heartbeat` | 刷新服务心跳并可选更新状态 |
| GET | `/mesh/services` | 列出本地与可达 peer 的服务卡 |
| GET | `/mesh/services/{service_id}` | 读取单个服务卡 |
| GET | `/mesh/health` | Mesh 网关健康检查 |
| GET | `/.well-known/agent-card.json` | 返回网关自身服务卡 |

### 模型代理路由

| Method | Path | 用途 |
| --- | --- | --- |
| * | `/health` | token-proxy 健康检查 |
| GET | `/usage/summary` | 代理 token 用量汇总，支持 `days` 查询 |
| GET | `/usage/tools` | 代理工具调用计数 |
| GET | `/usage/layers` | 代理请求级用量记录，支持 `level`、`limit`、`offset` |
| * | `/v1/{path:.*}` | 原生 Anthropic/OpenAI 兼容转发入口 |
| * | `/open/{path:.*}` | 旧版别名入口，执行与 `/v1` 相同的改写 |
| * | `/raw/{path:.*}` | 透明转发入口，跳过内容改写，路由、协议转换与用量记录照常 |

## 接口示例

### 记忆写入：`POST /api/memory/add_knowledge`

```bash
curl -sS -X POST http://127.0.0.1:9001/api/memory/add_knowledge -H 'Content-Type: application/json' -d '{"content": "The sample-app API uses cursor pagination.", "importance": 7, "tags": ["api"]}'
```

响应：`{"success": true, "layer": "cold"}`。

请求体可选 `protected: true`，用于防止该条目被自动归档、清理或自动取代。

### 记忆读取：`GET /api/memories/recent`

```bash
curl -sS 'http://127.0.0.1:9001/api/memories/recent?limit=2&offset=0'
```

```json
{"results": [{"id": "a50d6987-781b-4e3b-a08a-36475fc1528d", "memory": "The sample-app API uses cursor pagination.", "metadata": {"importance": 7}}], "count": 1, "total": 12, "offset": 0, "limit": 2, "truncated": true, "has_more": true, "truncated_by": "has_more", "next_offset": 1, "next_cursor": "1", "remaining": 11}
```

### 记忆状态：`POST /api/memories/status`

```bash
curl -sS -X POST http://127.0.0.1:9001/api/memories/status -H 'Content-Type: application/json' -d '{"memory_ids": ["a50d6987-781b-4e3b-a08a-36475fc1528d"], "status": "archived"}'
```

响应：`{"updated": 1, "failed": 0, "retired": 0, "failed_ids": []}`。

### 质量评分：`POST /api/quality/score`

```bash
curl -sS -X POST http://127.0.0.1:9001/api/quality/score -H 'Content-Type: application/json' -d '{"text": "A long-form article body ...", "title": "Example", "profile": "default"}'
```

```json
{"id": "", "ok": true, "score": 82, "dimensions": [], "reasons": ["Clear structure"], "deduction": "", "signals": [], "category": "text", "kind": "article", "form": "article", "gates": {"analysis": true, "mechanism": true, "evidence": true, "value": true}, "types": [], "engine": "rules", "degraded": false, "truncated": false, "cached": false, "error_code": "", "chars": 1200, "elapsed_ms": 35, "trace_id": "rt_<date>_<seq>_<rand>"}
```

### LLM 对话：`POST /api/llm/chat`

```bash
curl -sS -X POST http://127.0.0.1:9001/api/llm/chat -H 'Content-Type: application/json' -d '{"prompt": "Summarize the release notes in one sentence.", "system": "You are concise.", "max_tokens": 256}'
```

响应：`{"ok": true, "text": "The release adds cursor pagination and fixes snapshot restore."}`。失败时返回 `{"ok": false, "error": "llm_unavailable", "kind": "unconfigured"}`；`background: true` 启用后台重试策略。

### 网页读取：`POST /api/read`

```bash
curl -sS -X POST http://127.0.0.1:9001/api/read -H 'Content-Type: application/json' -d '{"url": "https://example.com/article", "max_chars": 4000}'
```

响应包含 `ok`、`id`、`requested_url`、`url`、`title`、`markdown`、`chars`、`truncated`、`tier` 与 `attempts`：

```json
{"ok": true, "id": "0a1b2c3d4e5f6071", "requested_url": "https://example.com/article", "url": "https://example.com/article", "title": "Example Article", "markdown": "# Example Article\n\n...", "chars": 4000, "truncated": true, "tier": "local", "attempts": [{"tier": "local", "status": "ok", "chars": 5200}]}
```

失败时返回 `ok: false`、`error_code`、`failure_kind`、`attempts` 与 `hint`，例如 `paywall` 或 `blocked`。

### 手动整理：`POST /api/consolidation/run`

```bash
curl -sS -X POST http://127.0.0.1:9001/api/consolidation/run -H 'Content-Type: application/json' -d '{"job": "daily", "dry_run": true}'
```

响应包含 `job`、`now` 与整理结果：`{"job": "daily", "now": "2026-12-21T09:00:00", "scored": 0, "pairs": 0, "edges": 0, "clusters": 0, "compressed": {}, "merged": {}, "network": {}, "synapses": {}, "replay": {}}`。

### 检索诊断：`POST /api/retrieval/diagnose`

```bash
curl -sS -X POST http://127.0.0.1:9001/api/retrieval/diagnose -H 'Content-Type: application/json' -d '{"query": "cursor pagination"}'
```

响应包含 `query`、`hot_ready`、`collection`、`points`、`embed_len`、`store_search`、`keyword`、`mem0_search`、`rows`、`floors_path` 与 `floors`：

```json
{"query": "cursor pagination", "hot_ready": true, "collection": "mem0", "points": 120, "embed_len": 384, "store_search": {"hits": 10, "scores": [0.9, 0.8]}, "keyword": {"enabled": true, "hits": 3}, "mem0_search": 10, "rows": [{"score": 0.9, "semantic": 0.8, "archived": false, "status": "active"}], "floors_path": "/path/to/floors.json", "floors": {}}
```

### 快照导出与恢复

```bash
curl -sS -X POST http://127.0.0.1:9001/api/memory/snapshot/export -H 'Content-Type: application/json' -d '{"target_dir": "/var/backups/agent-gateway/snapshot-20261221"}'
curl -sS -X POST http://127.0.0.1:9001/api/memory/snapshot/restore -H 'Content-Type: application/json' -d '{"source_dir": "/var/backups/agent-gateway/snapshot-20261221"}'
```

导出响应：`{"ok": true, "tenant_id": "local", "schema": "agent-gateway/memory-snapshot/v1", "schema_version": 1, "status": "complete", "point_count": 120, "shard_count": 2, "collection_names": ["mem0"]}`。

恢复成功返回 `{"ok": true, "status": "restored", "point_count": 120, "collections": ["mem0"], "reconcile": {"status": "ok"}}`，并含 `source_dir` 等字段；锁冲突等错误返回对应 `error_code`（如 `snapshot_locked`）。

### 提示词重载：`POST /api/prompts/reload`

```bash
curl -sS -X POST http://127.0.0.1:9001/api/prompts/reload
```

响应：`{"ok": true, "cleared": 3}`。

## 相关文档

- [记忆与检索](../guides/memory.md)
- [质量评分](../guides/quality.md)
- [网页读取与搜索](../guides/web-access.md)
- [Token 代理](../guides/token-proxy.md)
- [Agent Mesh](../guides/mesh.md)
- [LLM 与提示词](../guides/llm-and-prompts.md)
- [多租户与鉴权](../guides/multi-tenant.md)
- [运维](../guides/operations.md)
- [MCP 工具参考](mcp-tools.md)
