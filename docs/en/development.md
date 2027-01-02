# Development Guide

This guide is for contributors to `agent-gateway`. It covers local setup, quality gates, local hooks, test layout, contract synchronization, and the contribution workflow. Read [Architecture](architecture.md) and [Cross-Repository Contracts](contracts.md) first.

## Environment Setup

```bash
python3 -m venv .venv
.venv/bin/pip install -e ".[dev,proxy,memory,server]"
.venv/bin/pip install ruff build
git config core.hooksPath .githooks
```

- Python 3.12 or newer is required. On macOS the system `python3` may be an old Xcode version; always use `.venv/bin/python`.
- The `dev` extra includes mypy and pip-audit; `proxy`, `memory`, and `server` provide model proxy, vector memory, and HTTP/MCP runtime dependencies. The `memory` extra pulls in spaCy through `mem0ai[nlp]`, and `requirements.lock` records the full resolution.
- Use `PYTHONPATH=src` when running workspace code to avoid loading an old installed copy; the CLI entry is `agent-gateway` (`agent_gateway.cli.minod:main`).

## Quality Gate Commands

| Check | Command |
| --- | --- |
| Format check | `.venv/bin/ruff format --check src tests scripts` |
| Lint | `.venv/bin/ruff check src tests scripts` |
| Type check | `.venv/bin/mypy` |
| Unit tests | `PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -t .` |
| Anti-overfitting check | `PYTHONPATH=src .venv/bin/python scripts/check_overfitting.py`; add `--include-ignored --p0-only --repo <dir>` to scan ignored directories for P0 privacy findings |
| Docs check | `PYTHONPATH=src .venv/bin/python scripts/check_docs.py` (structure, links, bilingual symmetry, contract coverage, and DOC-20 internal identifier allowlist) |
| Contract check | `PYTHONPATH=src .venv/bin/python -m agent_gateway.cli.minod --check-contracts` |
| Config schema check | `PYTHONPATH=src .venv/bin/python -m agent_gateway.cli.minod --check-config-schema` |
| Contract export | `PYTHONPATH=src .venv/bin/python -m agent_gateway.cli.minod --export-contracts` |
| Build | `.venv/bin/python -m build` |
| Runtime self-check | `agent-gateway --check` |
| Outdated packages | `.venv/bin/pip list --outdated` |
| Vulnerability scan | `.venv/bin/pip-audit` (record degradation when not installed) |

`mypy` is configured in `[tool.mypy]` of `pyproject.toml`: `strict = true` over `src`, `tests`, and `scripts`, with local overrides only for `yaml`, `mem0`, `jieba`, and `onnxruntime`. The isolated self-check uses temporary directories and never reads the machine's real configuration or data:

```bash
TMP=$(mktemp -d)
env -u GATEWAY_CONFIG GATEWAY_HOME="$TMP" GATEWAY_CACHE="$TMP/cache" QDRANT_PATH="$TMP/qdrant" \
  PYTHONPATH=src .venv/bin/python -m agent_gateway.cli.minod --check
```

## Local Hooks

After enabling `git config core.hooksPath .githooks`, commits run:

- `pre-commit`: calls `.githooks/run_checks.py`, running `ruff format --check src tests scripts`, `ruff check src tests scripts`, `mypy`, `scripts/check_overfitting.py`, `scripts/check_docs.py`, `scripts/check_ports.py`, `tests/test_platform_guard.py`, `--check-contracts`, and `--check-config-schema`, plus an `--include-ignored` scan when `tests/eval/` exists. The private denylist is read from `<home>/.config/utility/overfitting-denylist.txt` (override with `GATEWAY_OVERFITTING_DENYLIST`) and never checked into the repository.

  It prefers tools under `.venv/bin/` and falls back to system commands.

- `commit-msg`: calls `.githooks/run_checks.py --commit-msg`, checking that the first line matches `type(scope): summary`, with allowed types `feat`, `fix`, `refactor`, `test`, `docs`, `chore`, `perf`, and `build`; `Merge ...`, `Revert ...`, `fixup! ...`, and `squash! ...` are allowed as-is.

## Continuous Integration

`.github/workflows/ci.yml` runs the same entry point `python .githooks/run_checks.py --all --build` on `ubuntu-latest`, `macos-latest`, and `windows-latest`.

It covers formatting, lint, type check, overfitting check, docs check, platform guard, contracts and config schema checks, full `unittest discover`, and `python -m build`. Windows jobs do not rely on bash hooks.

GitHub Actions may be disabled by the maintainer; the same local command is the source of truth.

## Test Layout and Running Tests

Tests live in `tests/` and are organized by domain, with `tests/graph/`, `tests/eval/`, and `tests/bruteforce/` subdirectories:

- Auth, tenants, and permissions: `test_auth_jwt.py`, `test_tenant_context.py`, `test_tenant_supervisor.py`, `test_principal_scope.py`, `test_scope_write_permissions.py`.
- Memory, projection, and migration: `test_memory_graph.py`, `test_memory_projection.py`, `test_memory_snapshot.py`, `test_memory_scope.py`, `test_memory_archive_relocate.py`, `test_schema_v13_migration.py`.
- Anchors, summaries, and retrieval: `test_anchors.py`, `test_anchor_validation.py`, `test_anchor_recall.py`, `test_anchor_auto_rejudge.py`, `test_anchor_summary.py`, `test_retrieval_pipeline.py`, `test_recall_latency.py`, `test_lexical_arm.py`.
- External capabilities and interfaces: `test_read_service.py`, `test_llm_client_stability.py`, `test_llm_routing.py`, `test_token_proxy.py`, `test_quality_engines.py`, `test_summarize_storage.py`, `test_mesh_router.py`, `test_server_rest.py`, `test_mcp_tool_dispatch.py`.
- Contracts and boundaries: `test_architecture.py`, `test_config_reload_guard.py`, `test_contracts.py`, `test_contracts_sync.py`, `test_extended_contracts.py`, `test_packaging_deps.py`.

Run a single test module:

```bash
PYTHONPATH=src .venv/bin/python -m unittest tests.test_contracts
PYTHONPATH=src .venv/bin/python -m unittest tests.test_architecture tests.test_config_reload_guard
PYTHONPATH=src .venv/bin/python -m unittest discover -s tests/graph -t .
```

Never run `python tests/test_x.py` directly: tests rely on `unittest` discovery and `PYTHONPATH=src`, and running bare files fails imports or uses the wrong workspace.

Three guard suites protect architecture and packaging:

| Suite | Guard |
| --- | --- |
| `tests/test_architecture.py` | AST checks for dependency direction and config access boundaries |
| `tests/test_config_reload_guard.py` | Forbids module-level config/tenant/path snapshots and config values as default arguments |
| `tests/test_packaging_deps.py` | Guards wheel extras and mypy configuration |

## Contract Sync Workflow

When changing config keys, external interfaces, failure kinds, prompts, or persistent data files:

1. Update the single source (such as `core/config_schema.py`, route specs, MCP registries, or prompt files).
2. Run `--export-contracts` to regenerate `contracts/*.json` and `manifest.json`.
3. Run `--check-contracts` and `--check-config-schema` to confirm nothing is missing.
4. Update README in both languages, `docs/{zh,en}`, and `CLAUDE.md`; keys exposed to the host configuration surface also need syncing in the host repository.
5. Run the full quality gate, including `scripts/check_docs.py` and contract tests.

See the change synchronization table in [Cross-Repository Contracts](contracts.md) for the exact files and exports per change type. Never edit `contracts/*.json` by hand.

## Engineering Rules Summary

- **Original content input**: LLM calls, quality scoring, grouping, contradiction, merging, and evaluation must use the original body text, never display fields such as `title` or `snippet`; truncation must name a budget and mark `truncated` or `degraded`.
- **Anti-overfitting**: no fitted thresholds without evaluation evidence and no vendor model names; examples use synthetic neutral data and placeholder paths; false positives are registered via `scripts/overfitting-whitelist.json` or `overfit-allow:` comments; private terms and production samples stay in untracked local config or outside the repository.
- **Type boundaries**: configuration, REST/MCP, snapshot, and mesh/proxy inputs go through `JsonValue`, `BoundaryError`, and `require_*` in `core/types.py`; no unexplained `cast(Any)`, `type: ignore`, or dynamic access.
- **Upgrade in one step**: replace old implementations directly; keep no legacy paths, compatibility switches, or fallback config items.
- **Prompt rules**: prompts live in `src/agent_gateway/prompts/<lang>/` with a `group` in front-matter; after edits or additions, re-export `contracts/prompts.json` and sync host copies.
- **Credentials and privacy**: keys come only from `agent-gateway.yaml` or controlled env vars and never enter source, logs, or commits; real private data must not be committed; prefer moving deletions to the trash.
- **Documentation rules**: one H1 per page, no skipped heading levels, language-tagged code fences, valid links, directory symmetry, and typography rules; sync README, `docs/{zh,en}`, `CLAUDE.md`, and contracts with relevant changes.
- **Internal-field check for human docs (DOC-20)**: `scripts/check_docs.py` scans `README.md`, `README.zh.md`, `docs/zh/`, and `docs/en/` for lowercase identifiers with underscores.

  The allowlist is derived only from public contracts:

  | Contract | Allowed identifiers |
  | --- | --- |
  | `contracts/tools.json` | Tool names and input parameters |
  | `contracts/prompts.json` | Prompt keys, groups, placeholders, public front-matter keys |
  | `contracts/config.json` | Config keys, environment variables, field aliases |

  `reference/mcp-tools.md` and `reference/rest-api.md` additionally allow public interface fields, error codes, and status values from `contracts/api.json`, `contracts/tools.json`, and `contracts/conventions.json`. Filenames and paths are skipped by shape.

  It also rejects non-reference pages whose response or status text (such as "response contains/returns" or "status returns") lists multiple backticked field names in a row, reporting `DOC-20`.

Any violation reports `path:line` with a `DOC-20` hint and a non-zero exit code. Implementation details belong in Agent docs or code comments.

## Contribution Workflow and Checklist

1. Create a short-lived branch from main (such as `feat/<task-slug>` or `fix/<task-slug>`); one commit does one thing and avoids unrelated refactors or formatting.
2. Write a failing test first, then implement the change and run the full quality gate.
3. Update tests, contracts, both README languages, `docs/{zh,en}`, and `CLAUDE.md`.
4. Get explicit approval before committing, pushing, merging, or rewriting history; use `type(scope): summary` for commit messages and explain why and impact in the body.
5. Do not commit temporary environments, dependency directories, local configs, credentials, or verification data.

Before opening a pull request:

- [ ] The change is focused and commit messages follow the format.
- [ ] New or changed behavior has tests, and fixes have regression tests.
- [ ] `ruff format --check src tests scripts`, `ruff check src tests scripts`, and `.venv/bin/mypy` pass.
- [ ] `PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -t .` passes.
- [ ] `scripts/check_overfitting.py` and `scripts/check_docs.py` pass.
- [ ] If contracts changed, `--export-contracts`, `--check-contracts`, and `--check-config-schema` ran and generated files are committed.
- [ ] Documentation, both README languages, `CLAUDE.md`, and cross-repository contracts are synced.
- [ ] The isolated `--check` and `python -m build` pass.
- [ ] No credentials, private data, temporary environments, or unrelated artifacts are committed.

## License

This project is licensed under MIT; see [LICENSE](../../LICENSE) in the repository root. Contributing means you agree to publish your changes under the MIT license; reviews focus on code and facts.

## Related Documentation

- [Architecture](architecture.md)
- [Cross-Repository Contracts](contracts.md)
- [Operations](guides/operations.md)
- [Troubleshooting](troubleshooting.md)
- [Configuration Guide](configuration.md)
