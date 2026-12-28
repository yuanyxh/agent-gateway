# CLI reference

`agent-gateway` provides commands for environment checks, service startup, contract export, runtime status, project graph, and multi-tenant management. After installation, run `agent-gateway` directly; from the workspace source tree, run `PYTHONPATH=src .venv/bin/python -m agent_gateway.cli.minod`.

## Command overview

| Command | Purpose |
| --- | --- |
| `--check` | Checks the config root, config parsing, Python version, state directory, and ports |
| `--serve [--service <role>]` | Starts the service roles enabled by the current config |
| `--export-contracts [--contracts-out <dir>]` | Exports `contracts/*.json` |
| `--check-contracts` | Verifies the repository `contracts/` matches a fresh export |
| `--check-config-schema` | Reports config keys read in source but missing from the schema |
| `runtime status\|health` | Queries gateway health and runtime status |
| `graph index\|status` | Builds or reads the project graph |
| `projects register\|list` | Registers and lists projects |
| `memories promote` | Promotes memories to another scope |
| `usage cleanup` | Trims usage history to current limits and reclaims space |
| `tenants validate` | Validates the tenant table, tenant configs, and members |
| `members list\|add\|remove` | Maintains a tenant's JWT member list |
| `supervisor run` | Supervises per-tenant memory and scheduler workers |
| `classifier validate\|explain\|replay\|test` | Validates, explains, and replays Claude safety classifier rules |

## Global options

| Option | Description | Exit code |
| --- | --- | --- |
| `--check` | Checks the config root, config parsing, Python version, runtime directory, and that ports are free or healthy | 0 on pass, 1 on failure, 2 for invalid tenant |
| `--serve` | Starts service roles; combine with `--service` | See below |
| `--service <name>` | `all` (default), `gateway-edge`, `memory-worker`, `scheduler-worker`, or `proxy` | — |
| `--export-contracts` | Exports all contracts to `--contracts-out` or `./contracts` | 0 |
| `--contracts-out <dir>` | Output directory for `--export-contracts` | — |
| `--check-contracts` | Re-exports in a temp directory and compares byte for byte without modifying files | 0 when equal, 1 when different |
| `--check-config-schema` | Scans config read sites and reports keys missing from the config schema | 0 on pass, 1 on missing keys |

Running with no options prints help and returns exit code `2`.

## Environment check: `--check`

```bash
agent-gateway --check
```

Prints `ok` or `FAIL` per item and ends with `[agent-gateway] check passed` or `failed`. Isolated check example:

```bash
TMP=$(mktemp -d)
GATEWAY_HOME="$TMP" GATEWAY_CACHE="$TMP/cache" QDRANT_PATH="$TMP/qdrant" \
  agent-gateway --check
```

## Start services: `--serve`

```bash
agent-gateway --serve
agent-gateway --serve --service gateway-edge
agent-gateway --serve --service proxy
```

- Start order is `memory-worker` → `scheduler-worker` → `gateway-edge`, with `proxy` started independently. `server.mcp.enabled` controls the first three roles, and `server.proxy.enabled` controls `proxy`.
- Ports come from `server.mcp.port` (default 9001) and `server.proxy.port` (default 8613). When a port is `0` or unset, a free port is chosen automatically and the actual port plus PID are written to `<GATEWAY_HOME>/runtime/<role>.json`.
- Once all roles are ready, services run in the foreground. `Ctrl-C` or any child exiting stops all children and removes state files.
- Returns `1` for an occupied port, readiness timeout, or no enabled role; returns `2` for an invalid tenant context.

## Contracts and config checks

```bash
agent-gateway --export-contracts
agent-gateway --export-contracts --contracts-out contracts
agent-gateway --check-contracts
agent-gateway --check-config-schema
```

The contract list, export boundaries, and consumer sync rules are covered in [Contracts](contracts.md).

## Runtime status: `runtime`

```bash
agent-gateway runtime health --json
agent-gateway runtime status --url http://127.0.0.1:9001 --json
```

| Option | Default | Description |
| --- | --- | --- |
| `--json` | Off | Prints JSON; `health` always prints JSON |
| `--port <n>` | `server.mcp.port` or 9001 | Target port |
| `--url <url>` | `http://127.0.0.1:<port>` | Explicit base URL |
| `--tenant-id <id>` | Empty | Sends the `X-Tenant-Id` header |
| `--token <token>` | `server.mesh.token` | Sends an `Authorization: Bearer` token |

`health` requests `GET /health`, and `status` requests `GET /api/runtime/status`. Returns `0` when the service is available or partially available, and `1` for other failure cases. See the [REST API reference](reference/rest-api.md) for detailed status semantics.

## Project graph: `graph`

```bash
agent-gateway graph index --root /tmp/sample-app --json
agent-gateway graph status --root /tmp/sample-app --json
```

- `--root <dir>`: project root, required; the project must be registered and inside the tenant's allowed paths.
- Both `index` and `status` accept `--json` for raw JSON; otherwise they print `[agent-gateway] graph <action>: {...}`.
- Returns `0` on success, otherwise `1`.

## Projects: `projects`

```bash
agent-gateway projects register --project-id sample-app --root /tmp/sample-app
agent-gateway projects list --json
```

- `register` writes `project_id`, `root`, and `tenant_id` to the tenant's `projects.json`; `list` prints registered projects as tab-separated rows or JSON.
- The local tenant uses the current system user when `GATEWAY_USER_ID` is unset.
- Returns `2` for an invalid path, invalid tenant, or corrupted registry.

## Memory promotion: `memories promote`

```bash
agent-gateway memories promote \
  --source-scope "personal:sample-user" \
  --target-scope "tenant:local" \
  --memory-id 0f8fad5b-d9cb-469f-a165-70867728950e \
  --reason "promote confirmed decision"
```

- `--source-scope` and `--target-scope` are required; `--memory-id` may be repeated; `--reason` is optional.
- Runs as a local admin identity and requires the source scope to be readable and the target scope writable.
- On success prints a promotion summary (including promoted, skipped, and audit information); returns `2` on failure.

## Usage history cleanup: `usage cleanup`

```bash
agent-gateway usage cleanup --dry-run
agent-gateway usage cleanup --tenant sample-team --no-vacuum
```

- By default it cleans the current tenant's usage history: clears saved user input for non-core turns, trims the input preview to 1000 characters and core user input to 2000 characters (ending with `…` when truncated), then reclaims database space; `--no-vacuum` skips space reclamation.
- `--dry-run` only reports without modifying rows or vacuuming. Repeated runs are idempotent, success prints cleanup stats JSON, and an unknown tenant or failure returns `2`.

## Tenant validation: `tenants validate`

```bash
agent-gateway tenants validate
```

Validates the strict tenant table, each tenant root, auth config, and JWT member lists, printing each tenant id, root, and member count; returns `2` when invalid.

## Membership: `members`

```bash
agent-gateway members list --tenant sample-team
agent-gateway members add --tenant sample-team --user alice
agent-gateway members remove --tenant sample-team --user alice
```

- `--tenant <id>` is required; `add` and `remove` also require `--user <id>`.
- `list` prints the current tenant's members. `add` and `remove` atomically update `server.auth.members` in the tenant config, write `agent-gateway.yaml.bak` first, use mode `0600`, and print a success message.
- Returns `2` for an unknown tenant or write failure.

## Tenant supervision: `supervisor run`

```bash
GATEWAY_TENANTS='[{"tenant_id":"sample-team","user_id":"sample-user","root":"/srv/gateway/sample-team"}]' \
  agent-gateway supervisor run --interval 0.5
```

Starts and supervises `memory-worker` and `scheduler-worker` for every tenant in the strict tenant table, restarting with exponential backoff on crashes and writing state to `<tenant root>/runtime/<role>.json`. `--interval` is the supervision loop polling interval in seconds and defaults to `0.5`; an invalid tenant table returns `2`.

## Classifier rule diagnostics: `classifier`

```bash
agent-gateway classifier validate
agent-gateway classifier explain --tool Bash 'ls -la'
agent-gateway classifier test cases.yaml
agent-gateway classifier replay commands.jsonl --limit 100 --show-escalated 5 --json-out replay.json
```

- `validate` loads the current rules (including user `commands` files) and lists active config files plus the policy version; invalid configuration returns `1`.
- `explain` prints the local decision, matched rules, and extracted facts for one action; `--tool` defaults to `Bash`.
- `test` runs YAML case files: the top level is a `cases` list where each item has `name`, `action`, and `expect` (`allow`, `ask`, `escalate`, or `block`), with optional `tool` and `rule`; returns `0` when all pass, otherwise `1`.
- `replay` replays a JSONL file (each line has `command` or `text`, with optional `tool` and `expected`) or a plain-text command file line by line and prints the policy version, timing, decision distribution, allow coverage, rule hits, and escalation reasons; `--limit` caps the count, `--show-escalated` prints escalation samples, and `--json-out` writes JSON stats; it returns `2` when input has `expected` and a false allow occurs (expected `block`, locally `allow`).
- Every subcommand accepts `--user-dir <dir>` to use a specific rule directory; by default it reads built-in rules plus user rules under `<GATEWAY_HOME>/classifier/`, as described in [Claude safety classifier rules](guides/classifier-rules.md).

## Exit code summary

| Exit code | Meaning |
| --- | --- |
| 0 | Success; `runtime` also returns 0 when the service is available or partially available |
| 1 | Check failure, out-of-sync contracts or config schema, occupied port, readiness timeout, `graph` result `ok=false`, or unreachable `runtime` target |
| 2 | Invalid arguments or tenant, missing subcommand, failed `projects`, `memories`, `usage`, `tenants`, or `members` command, or a false allow in `classifier replay` |

## Related

- [Getting started](getting-started.md)
- [Configuration](configuration.md)
- [Operations](guides/operations.md)
- [Multi-tenant and auth](guides/multi-tenant.md)
- [Contracts](contracts.md)
