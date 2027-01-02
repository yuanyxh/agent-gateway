# Getting started

This guide walks you from installation to a running agent-gateway instance, a health check, and your first MCP tool call. It is written for developers and integrators getting started.

## Requirements

- Python 3.12 or newer on Windows, macOS, or Linux, with the ability to create a virtual environment.
- A writable local directory for configuration, Qdrant data, caches, and logs; optional MCP client or `curl`; no Node.js is required.

## Install

Install from source into a virtual environment:

```bash
git clone https://github.com/demo-user/agent-gateway.git
cd agent-gateway
python -m venv .venv
# Windows PowerShell: .venv\Scripts\Activate.ps1
# macOS / Linux: . .venv/bin/activate
pip install -e ".[proxy,memory,server]"
```

The `proxy`, `memory`, and `server` extras provide dependencies for the model proxy, vector memory, and MCP/HTTP services; install only what you need. Hosts usually distribute the package as a wheel:

```bash
python -m build
pip install dist/agent_gateway-*.whl
```

The wheel ships prompts and locale files, so a host can install it into an isolated virtual environment and launch service roles by module name without copying the source tree. See [Contracts](contracts.md) for the entry list.

## Minimal configuration

`GATEWAY_HOME` defaults to `~/.config/agent-gateway`, and the config file is `$GATEWAY_HOME/agent-gateway.yaml` (set `GATEWAY_CONFIG` to use another file). The cache and log root `GATEWAY_CACHE` defaults to `~/.cache/agent-gateway`.

On macOS / Linux:

```bash
mkdir -p ~/.config/agent-gateway
export GATEWAY_HOME="$HOME/.config/agent-gateway"
```

On Windows PowerShell:

```powershell
$env:GATEWAY_HOME = "$env:APPDATA\agent-gateway"
New-Item -ItemType Directory -Force -Path $env:GATEWAY_HOME
```

Write a minimal config:

```yaml
server:
  mcp:
    enabled: true
    bind: 127.0.0.1
    port: 9001
```

- `server.mcp.enabled: true` starts `memory-worker`, `scheduler-worker`, and `gateway-edge`; the MCP/REST port defaults to `9001`, and the model proxy defaults to `8613`.
- When `memory.qdrantPath` and `notes.dir` are empty, they derive `<GATEWAY_HOME>/data/qdrant` and `<GATEWAY_HOME>/notes`; the first start downloads the embedding model into the cache directory.
- Keep API keys out of version-controlled files and supply them through environment variables such as `MODEL_PROXY_PROVIDERS`.

## Check the environment

```bash
agent-gateway --check
```

Example output:

```text
  ok    config root: /home/demo/.config/agent-gateway
  ok    python 3.12.7 (need >= 3.12)
[agent-gateway] check passed
```

Exit code `0` means every check passed; any failure returns a non-zero code. `--check` only inspects the environment and does not start services.

## Start services

```bash
agent-gateway --serve
```

`--service` accepts `all` (default), `memory-worker`, `scheduler-worker`, `gateway-edge`, or `proxy`. `all` starts only enabled roles: `server.mcp.enabled` controls the first three roles, and `server.proxy.enabled` controls `proxy`. If both are off, the exit code is `1`.

Services run in the foreground; press `Ctrl-C` to stop them and clean up child processes. When a port is `0` or unset, a free port is chosen automatically and the actual port plus process state are written to `<GATEWAY_HOME>/runtime/`.

## Verify the service

From another terminal, request the health endpoint:

```bash
curl -s http://127.0.0.1:9001/health
```

```json
{"status": "ok", "service": "mino-brain", "ready": true, "tenant_id": "local"}
```

A ready health check means both the memory and scheduler workers are available. You can query the same endpoint with `agent-gateway runtime health --json`.

## Connect an MCP client

The MCP endpoint is `http://127.0.0.1:9001/mcp`; the root path `/` is equivalent. Add it to your MCP client configuration:

```json
{"mcpServers": {"agent-gateway": {"url": "http://127.0.0.1:9001/mcp"}}}
```

If `server.mcp.bind` is not a loopback address, you must also configure `server.mesh.token` and send `Authorization: Bearer <token>` with requests; otherwise the service refuses to start.

## First tool call

MCP clients complete the initialization handshake automatically. With `curl`, send JSON-RPC 2.0 requests directly to `/mcp` and include `Accept: application/json, text/event-stream`; responses stream as SSE. A client can list tools with `tools/list`, then call `remember` to store an example memory:

```bash
curl -sS http://127.0.0.1:9001/mcp \
  -H 'Content-Type: application/json' \
  -H 'Accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"remember","arguments":{"content":"The sample-app API uses cursor pagination.","context":"Chosen during the sample-app API design review.","type":"decision"}}}'
```

The tool result is JSON text in `result.content[0].text`:

```json
{"success": true, "memory_id": "a50d6987-781b-4e3b-a08a-36475fc1528d", "layer": "hot", "deduped": false}
```

After writing, search with `recall` using keywords such as `["sample-app", "pagination"]`; wait until the health check reports ready before calling tools. See the [MCP tools reference](reference/mcp-tools.md) for every tool.

## Enable the model proxy and LLM (optional)

Memory summaries, anchor summaries, and quality scoring need an LLM. Override the model name and timeout with `SUMMARY_MODEL` and `AI_LLM_TIMEOUT`, or write `llm.model` and `llm.timeout`.

LLM calls are routed through the local model proxy, so enable `server.proxy` and configure at least one provider whose `models` or `aliases` contains `llm.model`:

```yaml
llm:
  model: 'your-model'
  timeout: 120
server:
  proxy:
    enabled: true
    port: 8613
    providers:
      - name: example
        url: 'https://api.example.com/v1'
        apiFormat: openai
        apiKey: 'sk-provider-key'
        models: [your-model]
```

Keep provider keys only in `server.proxy.providers` (or the matching environment JSON), not in version-controlled files; external clients point their model base URL at `http://127.0.0.1:8613`. See [LLM and prompts](guides/llm-and-prompts.md) and [Model proxy](guides/token-proxy.md).

## Related

- [Configuration](configuration.md) and [Feature guides](README.md#feature-guides)
- [CLI reference](cli.md) and [Operations](guides/operations.md)
- [MCP service](guides/mcp.md) and [Troubleshooting](troubleshooting.md)
