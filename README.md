# agent-gateway

English | [简体中文](README.zh.md)

[![CI](https://github.com/demo-user/agent-gateway/actions/workflows/ci.yml/badge.svg)](https://github.com/demo-user/agent-gateway/actions/workflows/ci.yml)
[![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-blue.svg)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

A self-contained AI capability layer for desktop agents and local tooling: durable memory, retrieval, code intelligence, web access, content quality scoring, and a model gateway — exposed through MCP tools, HTTP, and generated JSON contracts.

It runs standalone as a Python service or as a subprocess of a larger host. Hosts integrate through MCP, HTTP, and `contracts/*.json` rather than importing internals.

> Status: 0.1.0. The public surface is usable, but interfaces may change between minor releases.

## Highlights

- **Memory** — hot, cold, and archive layers with lifecycle states, consolidation, snapshots, anchors, and a memory graph.
- **Retrieval** — dense, lexical, notes, and associative recall fused into one pipeline with reranking and tracing.
- **Model gateway** — Anthropic/OpenAI-compatible token proxy with provider routing, protocol conversion, and usage accounting.
- **Code intelligence** — tree-sitter project graph for symbols, callers, and impact analysis.
- **Web access** — page-to-Markdown reading with fallbacks, paywall classification, and multi-engine search.
- **Content quality** — rule-based hard gates plus LLM scoring profiles, caching, and statistics.
- **Agent Mesh** — file-backed service cards and message delivery between gateways.
- **Multi-tenant** — tenant roots, scopes, local/JWT auth, membership, rate limiting, and metrics.

## Requirements

- Python 3.12 or newer on Windows, macOS, or Linux.
- A writable local directory for configuration, data, caches, and logs.
- No Node.js or JavaScript runtime.

## Install

```bash
git clone https://github.com/demo-user/agent-gateway.git
cd agent-gateway
python -m venv .venv
# Windows PowerShell: .venv\Scripts\Activate.ps1
# macOS / Linux: . .venv/bin/activate
pip install -e ".[proxy,memory,server]"
```

## Quick start

Create a configuration root and a minimal config file:

```bash
mkdir -p ~/.config/agent-gateway
export GATEWAY_HOME="$HOME/.config/agent-gateway"
```

```yaml
# ~/.config/agent-gateway/agent-gateway.yaml
server:
  mcp:
    enabled: true
  proxy:
    enabled: false

memory:
  qdrantPath: ~/.config/agent-gateway/data/qdrant

notes:
  dir: ~/notes
```

Check and start:

```bash
agent-gateway --check
agent-gateway --serve
```

The service listens on `http://127.0.0.1:9001` (`/mcp` and `/`). Verify with `curl -s http://127.0.0.1:9001/health`, then point an MCP client at `http://127.0.0.1:9001/mcp`.

## Documentation

Full documentation: [English](docs/en/README.md) · [简体中文](docs/zh/README.md)

- [Getting started](docs/en/getting-started.md)
- [Configuration](docs/en/configuration.md)
- [CLI](docs/en/cli.md)
- [Guides](docs/en/README.md#guides)
- [Reference](docs/en/README.md#reference-and-development)
- [Troubleshooting](docs/en/troubleshooting.md)

## License

MIT. See [LICENSE](LICENSE).
