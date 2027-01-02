# 快速开始

本文带你从零安装并启动 agent-gateway，验证服务健康，并完成第一次 MCP 工具调用。适合首次使用的开发者与集成方。

## 环境要求

- Windows、macOS 或 Linux 上的 Python 3.12 或更高版本，并能创建虚拟环境。
- 可写的本地目录用于存放配置、Qdrant 数据、缓存与日志；可选 MCP 客户端或 `curl`；不需要 Node.js。

## 安装

从源码安装到虚拟环境：

```bash
git clone https://github.com/demo-user/agent-gateway.git
cd agent-gateway
python -m venv .venv
# Windows PowerShell: .venv\Scripts\Activate.ps1
# macOS / Linux: . .venv/bin/activate
pip install -e ".[proxy,memory,server]"
```

`proxy`、`memory`、`server` 三个 extra 分别提供模型代理、向量记忆与 MCP/HTTP 依赖，可按需只装部分。宿主分发通常使用 wheel：

```bash
python -m build
pip install dist/agent_gateway-*.whl
```

wheel 内含提示词与语言包，宿主可在隔离虚拟环境中按模块名拉起服务角色，无需复制源码目录；入口清单见[跨仓契约](contracts.md)。

## 最小配置

`GATEWAY_HOME` 默认是 `~/.config/agent-gateway`，配置文件为 `$GATEWAY_HOME/agent-gateway.yaml`（可用 `GATEWAY_CONFIG` 指定其他文件）。缓存与日志根目录 `GATEWAY_CACHE` 默认是 `~/.cache/agent-gateway`。

在 macOS / Linux 上：

```bash
mkdir -p ~/.config/agent-gateway
export GATEWAY_HOME="$HOME/.config/agent-gateway"
```

在 Windows PowerShell 上：

```powershell
$env:GATEWAY_HOME = "$env:APPDATA\agent-gateway"
New-Item -ItemType Directory -Force -Path $env:GATEWAY_HOME
```

写入最小配置：

```yaml
server:
  mcp:
    enabled: true
    bind: 127.0.0.1
    port: 9001
```

- `server.mcp.enabled: true` 启动 `memory-worker`、`scheduler-worker` 与 `gateway-edge`；MCP/REST 默认端口为 `9001`，模型代理默认端口为 `8613`。
- `memory.qdrantPath` 与 `notes.dir` 留空时分别派生为 `<GATEWAY_HOME>/data/qdrant` 与 `<GATEWAY_HOME>/notes`；首次启动会把嵌入模型下载到缓存目录。
- API 密钥等敏感值不要写入受版本控制的文件，改用环境变量（如 `MODEL_PROXY_PROVIDERS`）覆盖。

## 检查环境

```bash
agent-gateway --check
```

示例输出：

```text
  ok    config root: /home/demo/.config/agent-gateway
  ok    python 3.12.7 (need >= 3.12)
[agent-gateway] check passed
```

退出码为 `0` 表示通过，任一检查失败返回非零；`--check` 只做检查，不启动服务。

## 启动服务

```bash
agent-gateway --serve
```

`--service` 可选 `all`（默认）、`memory-worker`、`scheduler-worker`、`gateway-edge` 或 `proxy`。`all` 只启动已启用的角色：`server.mcp.enabled` 控制前三个角色，`server.proxy.enabled` 控制 `proxy`；两者都关闭时退出码为 `1`。

服务在前台运行，按 `Ctrl-C` 停止并清理子进程。端口设为 `0` 或未配置时自动选择空闲端口，实际端口与进程状态写入 `<GATEWAY_HOME>/runtime/`。

## 验证服务

在另一个终端请求健康接口：

```bash
curl -s http://127.0.0.1:9001/health
```

```json
{"status": "ok", "service": "mino-brain", "ready": true, "tenant_id": "local"}
```

健康检查显示就绪表示记忆与调度 worker 均可用；也可以用 `agent-gateway runtime health --json` 检查同一接口。

## 连接 MCP 客户端

MCP 端点为 `http://127.0.0.1:9001/mcp`，根路径 `/` 等价。在 MCP 客户端配置中加入：

```json
{"mcpServers": {"agent-gateway": {"url": "http://127.0.0.1:9001/mcp"}}}
```

如果 `server.mcp.bind` 不是回环地址，必须同时配置 `server.mesh.token` 并携带 `Authorization: Bearer <token>`，否则服务拒绝启动。

## 第一次工具调用

MCP 客户端会自动完成初始化握手；用 `curl` 验证时直接向 `/mcp` 发送 JSON-RPC 2.0 请求，并带上 `Accept: application/json, text/event-stream`，响应为 SSE 流。客户端可先调用 `tools/list` 查看工具，再调用 `remember` 写入一条示例记忆：

```bash
curl -sS http://127.0.0.1:9001/mcp \
  -H 'Content-Type: application/json' \
  -H 'Accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"remember","arguments":{"content":"The sample-app API uses cursor pagination.","context":"Chosen during the sample-app API design review.","type":"decision"}}}'
```

工具结果位于 `result.content[0].text`，是一段 JSON 文本：

```json
{"success": true, "memory_id": "a50d6987-781b-4e3b-a08a-36475fc1528d", "layer": "hot", "deduped": false}
```

写入后可用 `recall` 检索，参数为 `["sample-app", "pagination"]` 等关键词；等健康检查显示服务就绪后再调用工具。全部工具见 [MCP 工具参考](reference/mcp-tools.md)。

## 启用模型代理与 LLM（可选）

记忆总结、锚点摘要与质量评分等能力需要 LLM；模型名与超时通过 `SUMMARY_MODEL`、`AI_LLM_TIMEOUT` 覆盖，或写入 `llm.model`、`llm.timeout`。模型调用经本地模型代理路由，需启用 `server.proxy` 并至少配置一个 provider，且 `llm.model` 必须命中其 `models` 或 `aliases`：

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

提供方密钥只配置在 `server.proxy.providers`（或对应环境变量 JSON），不要写进受版本控制的文件；外部客户端的模型 Base URL 指向 `http://127.0.0.1:8613`。详见 [LLM 与提示词](guides/llm-and-prompts.md) 与 [模型代理](guides/token-proxy.md)。

## 相关文档

- [配置指南](configuration.md) 与 [功能指南](README.md#功能指南)
- [命令行参考](cli.md) 与 [运维](guides/operations.md)
- [MCP 服务](guides/mcp.md) 与 [故障排查](troubleshooting.md)
