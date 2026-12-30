# Project graph

The project graph statically parses code repositories with tree-sitter and stores symbol definitions and call relationships in SQLite.

Through the MCP tools `project_lookup` and `project_impact`, agents can find definitions, callers, and callees and assess change impact instead of relying only on text search.

## Get started

### Register a project

`project_lookup`, `project_impact`, and graph indexing accept only projects registered for the current tenant:

```bash
agent-gateway projects register --project-id sample-app --root /tmp/sample-app
agent-gateway projects list
```

Registration prints the registered project details. The registry lives in `projects.json` in the tenant root; registering the same `project_id` again replaces its root. You can also declare read-only entries through the `projects` list in the tenant's `agent-gateway.yaml`.

Requests for unregistered projects, relative paths, paths containing `..`, symlink escapes, or a mismatched named-tenant owner are rejected.

### Build the index

```bash
agent-gateway graph index --root /tmp/sample-app --json
agent-gateway graph status --root /tmp/sample-app --json
```

`graph index` prints the build result and counts for files, symbols, and edges; `graph status` reports whether the index is current plus build metadata, and reports a missing index when the database does not exist. The command exits with code 0 on success and 1 otherwise.

### Project declaration config

Create `.agent-gateway/config.json` in the project root to scope indexing, restrict languages, and declare metadata. Only version 2 is accepted:

```json
{
  "version": 2,
  "project": {"id": "sample-app", "name": "Sample App"},
  "ownership": {"tenant": "local"},
  "memory": {"scope": "personal", "retrievalMode": "personal"},
  "graph": {
    "includes": ["src/**"],
    "excludes": ["**/*.gen.py"],
    "languages": ["python", "typescript"]
  }
}
```

| Field | Default | Description |
| --- | --- | --- |
| `version` | must be `2` | Any other value is treated as no config |
| `project.id` / `project.name` | empty string | Project identifier and display name |
| `ownership.tenant` | empty string | Named tenants require this to match the tenant id |
| `memory.scope` | `personal` | Default memory scope for the project |
| `memory.retrievalMode` | `personal` | `personal`, `authorized`, or `global` |
| `graph.includes` | `[]` | gitignore-style globs to include; empty includes all |
| `graph.excludes` | `[]` | globs to exclude; empty excludes nothing |
| `graph.languages` | `[]` | Project language whitelist; empty falls back to `graph.languages`, then all built-in parsers |

- Fields whose keys look like credentials (`token`, `secret`, `password`, `authorization`, `apiKey`, `api_key`, `credential`, and similar) are removed and logged; never put keys in project config.
- Unknown fields are preserved. Changes apply automatically. If the JSON is corrupt or the version is not 2, the whole file is treated as missing.

### State directory

The graph database, logs, and locks live under the tenant root, by default at `<tenant root>/projects/<first 16 chars of project root hash>/`, containing `graph.sqlite`, `graph.log` (JSON Lines), and `refresh.lock`.

The legacy location `<project root>/.agent-gateway/graph.sqlite` is neither read nor migrated; rebuild the graph after upgrading.

The `.agent-gateway/` directory in a project root only holds the declaration config `config.json`. See [Files and logs](../reference/files-and-logs.md) for more file details.

## Supported languages

| Extension | Language id |
| --- | --- |
| `.py` | `python` |
| `.swift` | `swift` |
| `.js`, `.jsx`, `.mjs`, `.cjs` | `javascript` |
| `.ts`, `.tsx` | `typescript` |
| `.java` | `java` |
| `.kt`, `.kts` | `kotlin` |
| `.vue` | `vue` |
| `.m`, `.h` | `objc` |

Indexing performs static symbol parsing only and never executes code. Hidden directories (names starting with `.`) and common package-manager dependency, build, and cache directories are skipped. Files larger than 1 MiB are skipped and logged.

## Query examples

Both tools require a project selected by `project_id` or a registered absolute `path`; `project_id` wins when both are given. Queries do not scan the project directory.

### `project_lookup`

Locate a symbol or file definition; pass `include_callers=true` to include one-hop caller context:

```json
{
  "name": "project_lookup",
  "arguments": {
    "project_id": "sample-app",
    "query": "greet",
    "kind": "function",
    "limit": 20
  }
}
```

- Omitting `query` and `file_path` returns a graph overview (files, symbols, edges, language distribution, build time); omitting `query` but passing `file_path` lists files matching that path.
- Returns a match status and result list; each item gives the symbol name, kind, file location, line range, and caller count, plus main callers when `include_callers=true`; a file match spans line 1 through the last line of the file.

### `project_impact`

Find callers and callees of a symbol, method, or file to assess change impact:

```json
{
  "name": "project_impact",
  "arguments": {
    "project_id": "sample-app",
    "target": "greet",
    "direction": "callers",
    "depth": 2,
    "limit": 30,
    "includeStale": false
  }
}
```

- `target` accepts a symbol name, `Class.method`, a file path, or `file:<path>`; `direction` is `callers` (default, incoming edges), `callees` (outgoing edges), or `both`; `depth` is the maximum hop count, default 2.
- Set `includeStale` to `true` to include edges marked stale after their source file changed.

Returns impact groups, totals, truncation and stale flags, coverage, and build time. Groups are ranked by resolver confidence, truncated results include a hint, and same-name candidates are listed alongside.

MCP queries schedule one background refresh for registered projects (starting after about 30 seconds) without blocking. For immediate results after editing files, run `agent-gateway graph index --root <path>`.

## Configuration

| Config key | Default | Environment variable | Description |
| --- | --- | --- | --- |
| `graph.stateDir` | empty string | `GATEWAY_PROJECT_DIR` | Project state directory; must be a relative path under the tenant root; empty uses `projects/<hash>` |
| `graph.languages` | `[]` | none | Global language whitelist used when project `graph.languages` is empty; empty uses all built-in parsers |
| `projects` | `[]` | none | Tenant-level project entries merged into the project whitelist |

`graph.stateDir` and `GATEWAY_PROJECT_DIR` reject absolute paths, `..` escapes, and symlink escapes.

## Cautions

- Unregistered paths, relative paths, out-of-bounds paths, and named-tenant ownership mismatches are rejected. `path` may be any absolute subpath of a registered root, but it resolves to the registered root.
- The graph covers only statically resolvable symbols and references; dynamic references, reflection, and multi-hop re-exports are not covered. Results indicate confidence through their resolver and coverage annotations.
- Files with syntax errors may be parsed only partially and are reflected in the statistics; parse failures do not abort the whole build.
- Project config files with a version other than 2, corrupt JSON, or credential-like fields are ignored or cleaned; check the logs after setup.
- The language extension mapping is defined in [`contracts/graph.json`](../../../contracts/graph.json).

## Related docs

- [Getting started](../getting-started.md)
- [Configuration](../configuration.md)
- [Architecture](../architecture.md)
- [MCP tools reference](../reference/mcp-tools.md)
- [Files and logs](../reference/files-and-logs.md)
