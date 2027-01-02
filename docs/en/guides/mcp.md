# MCP Access and Usage

The MCP endpoint is the Streamable HTTP interface that agent-gateway exposes to AI agent clients, bundling memory, retrieval, anchors, project graph, web, and Mesh tools. Start the service first as described in [Getting started](../getting-started.md) and confirm that `gateway-edge` is ready.

## Connect

The endpoint is `http://127.0.0.1:9001/mcp`; the root path `/` is equivalent. The protocol is MCP Streamable HTTP with JSON-RPC 2.0 calls and SSE responses.

Add the endpoint to your MCP client configuration:

```json
{
  "mcpServers": {
    "agent-gateway": {
      "url": "http://127.0.0.1:9001/mcp"
    }
  }
}
```

If you change `server.mcp.bind` or `server.mcp.port`, update the host and port in the URL. When the host assigns a port dynamically, read the actual port from the runtime file.

With `curl`, always send `Accept: application/json, text/event-stream`. List the tools:

```bash
curl -sS http://127.0.0.1:9001/mcp \
  -H 'Content-Type: application/json' \
  -H 'Accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}'
```

The response is an SSE event whose tool definitions live in `result.tools`. Selected common tools carry `_meta: {"anthropic/alwaysLoad": true}` (the `MCP_ALWAYS_LOAD_TOOLS` allowlist covers roughly 89% of recent built-in and Mesh tool calls; dynamic skill tools are not hardcoded) so Claude Code loads them upfront instead of searching; other tools and MCP clients that do not support this extension are unaffected:

```text
event: message
data: {"jsonrpc":"2.0","id":1,"result":{"tools":[{"name":"remember","description":"...","inputSchema":{...},"_meta":{"anthropic/alwaysLoad":true}}]}}
```

When calling a tool, the result is JSON text inside `result.content[0].text`:

```bash
curl -sS http://127.0.0.1:9001/mcp \
  -H 'Content-Type: application/json' \
  -H 'Accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"remember","arguments":{"content":"The sample-app API uses cursor pagination.","context":"Chosen during the API design review.","type":"decision"}}}'
```

```text
event: message
data: {"jsonrpc":"2.0","id":2,"result":{"content":[{"type":"text","text":"{...}"}]}}
```

## Tool Categories

| Category | Tool and purpose | Tool and purpose |
| --- | --- | --- |
| Memory | `remember`: store one durable fact with optional context, sources, and importance | `remember_batch`: store several facts at once |
| Memory | `recall`: search memories, anchors, and related items across layers | `catch_up`: page through recent memories by day range |
| Memory | `forget`: permanently delete a memory or cold knowledge item | `set_memory_processed`: set or clear a processed bit |
| Anchors | `anchor_get`: read one anchor profile, facts, evidence, and summary | `anchor_list`: list active anchors with summary previews |
| Memory graph | `memory_get`: read a memory body and lifecycle status by ID | `memory_graph`: walk version, episode, and other edges |
| Memory graph | `memory_expand`: quickly expand associated memories along the neuron graph | — |
| Project graph | `project_lookup`: locate a symbol or file definition | `project_impact`: analyze multi-hop impact of a change |
| Web | `websearch_engine`: search multiple engines and optionally fetch page text | `read_url`: read a URL and convert it to Markdown |
| Resource | `tool_resource`: read a skill's reference file or script | — |
| Usage | `usage_cost`: query daily or lookback-range usage and computed cost per provider and model | — |
| Mesh | `service_list`: list local and peer service cards | `service_send`: send a message to a service |
| Mesh | `service_inbox`: read a service inbox | `service_start`: ask a startable service to start |
| Mesh | `service_heartbeat`: refresh a heartbeat and status | `service_probe`: check whether a service is alive |
| Mesh | `service_register`: register or update a service card | `service_deregister`: remove a service card |

See the [MCP tools reference](../reference/mcp-tools.md) for full arguments and defaults.

## Examples

A `remember` argument block that keeps the fact separate from its context:

```json
{
  "content": "The project uses SwiftPM for dependencies and packs releases with pack.sh",
  "context": "Confirmed while inspecting the build script",
  "importance": 7,
  "tags": ["build", "release"]
}
```

A `recall` argument block that combines keywords with a natural-language query:

```json
{
  "keywords": ["release", "pack script"],
  "query": "Which script does the release flow use?",
  "limit": 6
}
```

Response notes:

- `remember` returns the memory id, layer, and whether the write was deduplicated; query tools return retrieval status and result groups, distinguishing confirmed semantic hits, lexical or related hits only, unconfirmed candidates, and no results.
- Recall result status distinguishes confirmed semantic hits, lexical or related hits only, unconfirmed candidates only, and no results; lexical or related hits only are not confirmed semantic matches.
- Failures include a readable error message; common failures include a missing anchor, invalid arguments, or a disabled service.
- `max_chars` and `budget` bound the response; when exceeded, results are trimmed with a hint about how many remain and why. Follow the hint to raise the budget or narrow the query.
- The trace identifier in the response correlates with server logs; project graph tools also provide tracing information.

## Tool Defaults

Some argument defaults can be overridden with `server.mcp.toolDefaults` in the configuration file or the `MCP_TOOL_DEFAULTS` environment variable. Values replace the built-in default wholesale and must be integers:

```yaml
server:
  mcp:
    toolDefaults:
      recall:
        limit: 8
      catch_up:
        max_chars: 16000
```

The equivalent environment form is `MCP_TOOL_DEFAULTS='{"recall":{"limit":8},"read_url":{"max_chars":12000}}'`. Built-in defaults are listed in the [MCP tools reference](../reference/mcp-tools.md).

Restart `gateway-edge` after changing the setting; invalid JSON or non-integer values are ignored and logged.

## Dynamic Skill Tools

Every `**/*.md` file and `SKILL.md` under the notes directory's `MCP/Skills/` registers as a parameterless dynamic tool.

- **Local tenant**: `<notes.dir>/MCP/Skills/`
- **Named tenant with a bound active scope**: `MCP/Skills/` inside the matching scope directory beneath `<notes.dir>/scopes/`

- The tool name comes from front-matter `name` (`-` becomes `_`), falling back to the filename; the description comes from `description`; only an explicit `enable: false` skips registration.
- The skill body is the tool result and is re-read on each call. A directory skill registers only `SKILL.md`; its `references/`, `agents/`, and `scripts/` files are read through `tool_resource` by path.

## Authentication and Network

Loopback access needs no token. Non-loopback deployments must set `server.mesh.token` or the service refuses to start.

Non-local requests to `/mcp`, REST, and `/mesh/*` must send `Authorization: Bearer <token>`. For `local` and JWT modes in multi-tenant deployments, see [Multi-tenant and authentication](multi-tenant.md).

## Related

- [MCP tools reference](../reference/mcp-tools.md)
- [REST API reference](../reference/rest-api.md)
- [Memory and retrieval](memory.md)
- [Agent Mesh](mesh.md)
