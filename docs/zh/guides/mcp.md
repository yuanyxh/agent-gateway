# MCP 接入与使用

MCP 端点是 agent-gateway 向 AI Agent 客户端暴露的 Streamable HTTP 接口，集中提供记忆、检索、锚点、项目图、网页与 Mesh 工具。开始前请先按[快速开始](../getting-started.md)启动服务，并确认 `gateway-edge` 已就绪。

## 连接服务

端点地址为 `http://127.0.0.1:9001/mcp`，根路径 `/` 等价。协议为 MCP Streamable HTTP，工具调用使用 JSON-RPC 2.0，响应以 SSE 流返回。

把端点加入 MCP 客户端配置：

```json
{
  "mcpServers": {
    "agent-gateway": {
      "url": "http://127.0.0.1:9001/mcp"
    }
  }
}
```

修改 `server.mcp.bind` 或 `server.mcp.port` 后，替换 URL 中的主机与端口；端口由宿主动态分配时，以运行文件中的实际端口为准。

用 `curl` 验证时必须带 `Accept: application/json, text/event-stream`。列出全部工具：

```bash
curl -sS http://127.0.0.1:9001/mcp \
  -H 'Content-Type: application/json' \
  -H 'Accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}'
```

响应是 SSE 事件，工具定义位于 `result.tools`：

```text
event: message
data: {"jsonrpc":"2.0","id":1,"result":{"tools":[{"name":"remember","description":"...","inputSchema":{...}}]}}
```

调用工具时，工具结果是 `result.content[0].text` 中的 JSON 文本：

```bash
curl -sS http://127.0.0.1:9001/mcp \
  -H 'Content-Type: application/json' \
  -H 'Accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"remember","arguments":{"content":"The sample-app API uses cursor pagination.","context":"Chosen during the API design review.","type":"decision"}}}'
```

```text
event: message
data: {"jsonrpc":"2.0","id":2,"result":{"content":[{"type":"text","text":"{\"success\": true, \"memory_id\": \"a50d6987-781b-4e3b-a08a-36475fc1528d\", \"layer\": \"hot\", \"deduped\": false}"}]}}
```

## 工具分类

| 分类 | 工具与用途 | 工具与用途 |
| --- | --- | --- |
| 记忆 | `remember`：写入一条持久事实，可附背景、来源与重要度 | `remember_batch`：批量写入多条事实 |
| 记忆 | `recall`：分层检索记忆、锚点与关联条目 | `catch_up`：按天数分页拉取近期记忆 |
| 记忆 | `forget`：永久删除记忆或冷层知识 | `set_memory_processed`：设置或清除处理位 |
| 锚点 | `anchor_get`：读取锚点画像、事实、证据与摘要 | `anchor_list`：列出活跃锚点及摘要预览 |
| 记忆图 | `memory_get`：按 ID 读取记忆全文与状态 | `memory_graph`：沿版本、episode 等边查询关系 |
| 记忆图 | `memory_expand`：沿神经图快速扩展关联记忆 | — |
| 项目图 | `project_lookup`：查找符号或文件定义与调用者 | `project_impact`：多跳分析变更影响范围 |
| 网页 | `websearch_engine`：多引擎搜索并抓取结果正文 | `read_url`：读取 URL 并转换为 Markdown |
| 资源 | `tool_resource`：读取技能附带的参考文件或脚本 | — |
| Mesh | `service_list`：列出本地与 peer 服务卡 | `service_send`：向指定服务发送消息 |
| Mesh | `service_inbox`：读取服务收件箱 | `service_start`：请求启动可启动的服务 |
| Mesh | `service_heartbeat`：刷新服务心跳与状态 | `service_probe`：探测服务是否存活 |
| Mesh | `service_register`：注册或更新服务卡 | `service_deregister`：注销服务卡 |

各工具的完整参数与默认值见 [MCP 工具参考](../reference/mcp-tools.md)。

## 调用示例

`remember` 的参数块，事实与背景分开填写：

```json
{
  "content": "项目使用 SwiftPM 管理依赖，发布通过 pack.sh 打包",
  "context": "排查构建脚本时确认",
  "importance": 7,
  "tags": ["build", "release"]
}
```

`recall` 用关键词加一句自然语言查询检索：

```json
{
  "keywords": ["发布", "打包脚本"],
  "query": "发布流程使用哪个脚本",
  "limit": 6
}
```

响应要点：

- `remember` 返回 `success`、`memory_id`、`layer` 与 `deduped`；查询类工具通常带 `ok`，`recall` 返回 `status`、`results`、`candidates`、`related`、`anchors` 与 `count`。
- `status` 可能是 `ok`、`weak_match`、`candidates_only`、`empty` 或 `no_match`；`weak_match` 只表示词面或相关命中，`candidates_only` 是未确认候选。
- 失败响应带 `error` 或 `error_code`，例如 `{"ok": false, "error_code": "anchor_not_found"}`；Mesh 工具固定返回 `ok`、`error_code` 与 `detail`。
- `max_chars` 与 `budget` 是返回预算；超限时 `truncated` 为 `true`，并给出 `remaining`（或 `next_cursor`）与 `truncated_by`，按提示提高预算或收窄查询。
- `trace_id` 可用于关联服务端日志；项目图工具同样返回 `status` 与 `trace_id`。

## 工具默认值覆盖

部分参数默认值可由配置项 `server.mcp.toolDefaults` 或环境变量 `MCP_TOOL_DEFAULTS` 覆盖，同名参数按整值覆盖且只接受整数。配置文件示例：

```yaml
server:
  mcp:
    toolDefaults:
      recall:
        limit: 8
      catch_up:
        max_chars: 16000
```

等价环境变量为 `MCP_TOOL_DEFAULTS='{"recall":{"limit":8},"read_url":{"max_chars":12000}}'`。内置默认值见 [MCP 工具参考](../reference/mcp-tools.md)。修改配置后重启 `gateway-edge` 生效；非法 JSON 或非整数会被忽略并写入错误日志。

## 动态技能工具

`<notes.dir>/MCP/Skills/` 下的 `**/*.md` 与 `SKILL.md` 会注册为无参数动态工具：

- 工具名取 front-matter 的 `name`（`-` 转为 `_`），缺省用文件名；描述取 `description`；仅显式 `enable: false` 时不注册。
- 技能正文即工具返回值，每次调用重新读取文件；目录型技能只注册 `SKILL.md`，其 `references/`、`agents/` 与 `scripts/` 由 `tool_resource` 按路径读取。

## 鉴权与网络

回环地址默认免令牌；非回环部署必须配置 `server.mesh.token`，否则服务拒绝启动。非本机来源访问 `/mcp`、REST 与 `/mesh/*` 均需携带 `Authorization: Bearer <token>`。多租户模式下的 `local` 与 JWT 鉴权见[多租户与鉴权](multi-tenant.md)。

## 相关文档

- [MCP 工具参考](../reference/mcp-tools.md)
- [REST API 参考](../reference/rest-api.md)
- [记忆与检索](memory.md)
- [Agent Mesh](mesh.md)
