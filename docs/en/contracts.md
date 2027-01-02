# Cross-Repository Contracts

`contracts/` defines the protocols and data structures `agent-gateway` promises to external consumers.

This page is for gateway maintainers and host developers who consume the contracts. It covers the contract list, export and verification commands, single sources of truth, and the change synchronization workflow.

## Who Reads Contracts and Why

- Consumers (hosts, servers, and external integrations) read only `contracts/*.json` and never scan `src/` to infer config keys, routes, tools, or data files; source refactors must not break consumers.
- `agent-gateway` exports and commits contract files, and consumers negotiate using the top-level version (currently 1). Reject unknown versions and ask the user to upgrade instead of guessing fields.
- `contracts/` contains generated files; never edit them by hand. Every change goes through single sources plus export commands, and `--check-contracts` verifies byte-for-byte equality.
- `manifest.json` lists the 19 contract files with names, filenames, and versions in a fixed order; the manifest itself is generated and verified too.

## Contract List

| Order | Name | File | Purpose |
| --- | --- | --- | --- |
| 1 | `env` | `env.json` | Environment variables used by source and standalone launch environments |
| 2 | `entries` | `entries.json` | Host-launchable entries by module name (edge, workers, proxy, summarize, graph indexer, snapshot) |
| 3 | `graph` | `graph.json` | Project graph protocol, language support, and status constants |
| 4 | `data` | `data.json` | Persistent data file list (owner, kind, archive flag) and schema migration table |
| 5 | `prompts` | `prompts.json` | Prompt list, languages, groups, fingerprints, and LLM transport constants |
| 6 | `conventions` | `conventions.json` | Global protocol version, error codes, status enums, and cross-repo constants |
| 7 | `config` | `config.json` | Config keys, owners, writable scope, env mappings, and defaults |
| 8 | `api` | `api.json` | REST, Mesh, and proxy routes, methods, error codes, and health endpoints |
| 9 | `tools` | `tools.json` | MCP tool names, input schemas, and error codes |
| 10 | `graph-protocol` | `graph-protocol.json` | Graph query and indexing protocol, state directories, and path resolution rules |
| 11 | `runtime` | `runtime.json` | Runtime state file fields and service port specification |
| 12 | `memory` | `memory.json` | Memory schema version, snapshot validation fields, and memory constants |
| 13 | `proxy` | `proxy.json` | Model proxy routes, protocol conversion, usage, and config contract |
| 14 | `quality` | `quality.json` | Quality scoring input, output fields, form enums, and log fields |
| 15 | `summarize` | `summarize.json` | Daily summary config, pipeline stages, and error fields |
| 16 | `mesh` | `mesh.json` | Mesh cards, messages, routes, error codes, and status mappings |
| 17 | `observability` | `observability.json` | Observability channels, event fields, privacy constraints, traces, and error vocabulary |
| 18 | `storage` | `storage.json` | Narrow-waist domain contracts, 13 capability-defined storage ports, calibrated local reference adapter budgets, diagnostics, and observability declarations |
| 19 | `maintenance` | `maintenance.json` | Unified maintenance protocol phase categories, phase and adapter registry, budgets, error codes, and events |

Every contract file carries top-level version 1 and stays under 256 KB (262144 bytes); JSON uses UTF-8, 2-space indentation, and a trailing newline. `observability.json` centralizes logging and observability conventions for all services, and other contracts derive their log fields from it.

## Export and Verification

Run from the repository root so the workspace source is used:

```bash
PYTHONPATH=src .venv/bin/python -m agent_gateway.cli.minod --export-contracts
PYTHONPATH=src .venv/bin/python -m agent_gateway.cli.minod --export-contracts --contracts-out contracts
PYTHONPATH=src .venv/bin/python -m agent_gateway.cli.minod --check-contracts
PYTHONPATH=src .venv/bin/python -m agent_gateway.cli.minod --check-config-schema
```

- `--export-contracts [--contracts-out DIR]` writes generated files, defaulting to `./contracts`.
- `--check-contracts` re-exports into a temporary directory and compares byte-for-byte with `contracts/` without modifying committed files; missing, differing, or extra files return non-zero.
- `--check-config-schema` scans source and reports config keys that are read but missing from `core/config_schema.py`.

## Single Sources of Truth

| Source module | Holds |
| --- | --- |
| `core/conventions.py` | `CONTRACT_VERSION`, file and env var names, error code registry, status enums, and observability security constants (standard library only) |
| `core/storage.py` | Persistent file list `DATA_FILES`, memory schema version and migration table, snapshot directory |
| `core/config_schema.py` and `core/config_defaults.py` | All config keys, owners, env mappings, defaults; retrieval, search, and quality defaults |
| `services/rest/spec.py` (`routes.py` holds edge handlers) | REST route specifications and edge handlers |
| `services/mesh/api.py` | Mesh routes and error-code-to-HTTP-status mapping |
| `services/proxy/proxy_routes_spec.py` | Model proxy routes |
| `services/memory/snapshot.py` | Snapshot schema, shard and validation field lists, and CLI constants |
| `core/prompt_catalog.py` and `src/agent_gateway/prompts/` | Prompt list, groups, fingerprints, and baseline language checks |
| `core/llm_contract.py` | LLM failure kinds, retry constants, HTTP status classes, and system prompt folding templates |
| `core/observability.py` | Observability channels, event fields, privacy vocabulary, controlled trace fields, and error vocabulary |
| `cli/contracts.py` | Contract list, manifest, entry list, export, and byte-for-byte verification entry |
| `core/storage_ports.py` and `services/storage/budgets.py` | Capability negotiation, failure semantics, calibrated budgets, and port event emission for all 13 ports |

## Change Synchronization Checklist

| Change type | Must update | Export and verification |
| --- | --- | --- |
| Config key | `core/config.py` accessor; register key, type, owner, env, and default in `core/config_schema.py`; put defaults in `core/config_defaults.py`; host-facing keys also update host config surfaces | Re-export `config.json`; `--check-config-schema`; `--check-contracts`; bilingual docs |
| HTTP route | `services/rest/spec.py`, `services/mesh/api.py`, or `services/proxy/proxy_routes_spec.py` and the real handler; `cli/api_contract.py` metadata; register new error codes in `core/conventions.py` first | Re-export `api.json` and `conventions.json`; route-spec/handler consistency tests |
| MCP tool | Tool handlers and shared registry; schema and error codes in `cli/tools_contract.py` | Re-export `tools.json`; tool registration tests |
| Error code | Register the namespace and HTTP status in `core/conventions.py` first, then use it in routes, tools, or modules | Re-export `conventions.json` and contracts referencing it |
| Data file | `DATA_FILES` and archive flags in `core/storage.py`; host archive manifest | Re-export `data.json`; host archive sync |
| Memory snapshot | Manifest, validation fields, and REST fields in `services/memory/snapshot.py` | Re-export `memory.json`, `data.json`, `api.json`; snapshot round-trip tests |
| Prompt | Packaged `prompts/<lang>/` files and front-matter `group`; `core/prompt_catalog.py`; LLM constants | Re-export `prompts.json`; sync host prompt copies |
| Host entry | Synchronous `main()`; entry list in `cli/contracts.py` | Re-export `entries.json`; entry contract tests |
| Anchor judgment and memory retrieval | Tri-state judgment, validation gates, automatic rejudge, recall, and hot-layer writes | Re-export `memory.json`; rerun anchor and recall regressions |
| LLM transport | Failure kinds, retries, and folding templates in `core/llm_contract.py`; client callers | Re-export the `llm` section of `prompts.json`; transport stability tests |
| Quality scoring | Engine registration and field validation in `services/quality/engines.py`; `cli/quality_contract.py` | Re-export `quality.json`; quality contract tests |
| Auth and permissions | `core/auth.py`, `core/principal.py`, `core/access.py`, `core/rate_limit.py`, and error codes | Re-export `conventions.json`, `api.json`; auth and permission tests |
| Schema migration | Migration table and backup semantics in `core/storage.py`; `services/memory/store.py`; migration scripts | Re-export `data.json`, `memory.json`; migration and backup tests |
| Project config and graph protocol | `core/project_config.py`, `core/project_registry.py`, `core/project_paths.py`, graph parsers, and constants | Re-export `graph-protocol.json`, `conventions.json`, `graph.json`; project config tests |
| Storage ports and wiki | `core/storage_ports.py`, the 13 local reference adapters in `services/storage/`, budget calibration and event emission, wiki persistence and claim compilation | Re-export `storage.json`, `tools.json`, `observability.json`; dual-tenant isolation matrix and port contract tests |

**Shared gate:** when external contracts, config keys, failure kinds, prompts, or error codes change, update README in both languages, `docs/{zh,en}`, `CLAUDE.md`, and affected contracts in the same change.

Pass `ruff`, `mypy`, the full test suite, `check_overfitting.py` (including the `--include-ignored` scan of `tests/eval/` with the local private denylist), `check_docs.py`, `--check-contracts`, `--check-config-schema`, and the isolated `--check`.

## Documentation Check Script

`scripts/check_docs.py` runs in local hooks and CI to verify:

- Relative links resolve without breakage and cross-language links point to the right path.
- Documentation directories are symmetric with identical file names.
- Each page has exactly one H1, no skipped heading levels, no duplicate headings, language-tagged code fences, no trailing whitespace, and blank lines around headings, tables, lists, and code blocks.
- `reference/mcp-tools.md` covers every tool in `contracts/tools.json`; `reference/rest-api.md` covers every route in `contracts/api.json`; `docs/{zh,en}/README.md` links to every document in that language tree; the root READMEs point to their language entry points.

Run it with:

```bash
PYTHONPATH=src .venv/bin/python scripts/check_docs.py
```

Exit code 0 means pass; non-zero indicates link, structure, or coverage problems.

## Consumer Conventions

- Read only `contracts/*.json` and negotiate on the top-level version; do not scan source at runtime to infer contracts.
- Compare the order and versions in `contracts/manifest.json` before updating; when verification reports differences, let this repository re-export instead of patching generated files.
- Contracts use UTF-8, 2-space indentation, and a trailing newline; error codes must have a namespace and HTTP status mapping in `conventions.json`.
- Host archiving, config writing, and prompt copies use `contracts/data.json`, `contracts/config.json`, and `contracts/prompts.json` as their only inputs; after gateway contracts change, consumers rerun their own contract checks and tests.
- Reject unknown top-level versions and prompt for an upgrade.

## Related Documentation

- [Architecture](architecture.md)
- [Development Guide](development.md)
- [Configuration Guide](configuration.md)
- [Operations](guides/operations.md)
- [Contract manifest](../../contracts/manifest.json)
