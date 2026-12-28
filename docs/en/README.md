# agent-gateway Documentation

## Getting started

| Document | Audience | Contents |
| --- | --- | --- |
| [Getting started](getting-started.md) | First-time users | Requirements, installation, minimal configuration, startup, and first tool call |
| [Configuration](configuration.md) | Adjusting behavior | Config file locations, precedence, main sections, and examples |
| [CLI reference](cli.md) | Scripts and automation | Top-level options, subcommands, arguments, and exit codes of `agent-gateway` |

## Feature guides

| Feature | Document | Summary |
| --- | --- | --- |
| Memory | [guides/memory.md](guides/memory.md) | Memory layers, lifecycle, writes and recall, snapshot export and restore |
| Memory anchors | [guides/memory-anchors.md](guides/memory-anchors.md) | Entity and self anchors, fact validation, profile summaries, and recall injection |
| Memory graph and neural net | [guides/memory-graph.md](guides/memory-graph.md) | Neurons, synapses, associative expansion, replay, and maintenance |
| Retrieval | [guides/retrieval.md](guides/retrieval.md) | Hybrid retrieval pipeline, multiple recall arms, reranking, and tracing |
| MCP service | [guides/mcp.md](guides/mcp.md) | MCP endpoint, tool access, SSE responses, and client setup |
| LLM and prompts | [guides/llm-and-prompts.md](guides/llm-and-prompts.md) | Shared model calls, failure retries, prompt catalog, and overrides |
| Model proxy | [guides/token-proxy.md](guides/token-proxy.md) | Local Anthropic/OpenAI-compatible proxy, routing, protocol conversion, and usage |
| Claude safety classifier | [guides/classifier-rules.md](guides/classifier-rules.md) | Custom local decision rules for Claude Code safety-classifier requests, conditions, and example configuration |
| Project graph | [guides/project-graph.md](guides/project-graph.md) | Multi-language code index, symbol lookup, impact analysis, and project allowlist |
| Agent Mesh | [guides/mesh.md](guides/mesh.md) | Service cards, message delivery, and peer forwarding between gateways |
| Scheduler and summarize | [guides/scheduler-and-summarize.md](guides/scheduler-and-summarize.md) | Scheduled maintenance tasks, daily summaries, and the memory summary pipeline |
| Quality | [guides/quality.md](guides/quality.md) | Rule gates and LLM scoring engines, scoring profiles, caching, and statistics |
| Web access | [guides/web-access.md](guides/web-access.md) | `read_url` tiered fetching, paywall classification, and multi-engine search |
| Multi-tenant | [guides/multi-tenant.md](guides/multi-tenant.md) | Tenants, local/JWT auth, scope permissions, and membership management |
| Operations | [guides/operations.md](guides/operations.md) | Start and stop, health and logs, backup and restore, migrations, and reconciliation |

## Reference and development

| Document | Contents |
| --- | --- |
| [MCP tools reference](reference/mcp-tools.md) | Parameters, responses, and error codes for every MCP tool |
| [REST API reference](reference/rest-api.md) | REST, MCP, Mesh, and proxy routes |
| [Files and logs](reference/files-and-logs.md) | Locations of config, data, caches, logs, and environment variables |
| [Architecture](architecture.md) | Process roles, dependency boundaries, and data flow |
| [Contracts](contracts.md) | Contract file list, export and verification, and consumer sync |
| [Development](development.md) | Local setup, quality gates, tests, builds, and contribution flow |
| [Troubleshooting](troubleshooting.md) | Common symptoms, diagnostic steps, and fixes |

## Related

- [Project overview README](../../README.md)
- [License](../../LICENSE)
- [Getting started](getting-started.md)
- [Architecture](architecture.md)
- [Contracts](contracts.md)
