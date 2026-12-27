# Multi-tenancy and authentication

Agent Gateway can serve multiple tenants in one process: each tenant has its own root directory, configuration, memory store, and runtime state; requests resolve a tenant context and use `local` or `jwt` authentication. In multi-tenant deployments, `gateway-edge` and `token-proxy` read the strict tenant table, while memory and scheduler workers are launched per tenant by the supervisor.

## Concepts

| Concept | Description |
| --- | --- |
| Tenant | Composed of `tenant_id`, `user_id`, and `root`; `root` must be a non-empty absolute path rejecting `..` and path escapes; named tenant configuration lives at `<tenant_root>/agent-gateway.yaml` |
| User | Caller or owner within a tenant; resolved from the user claim under JWT |
| Local tenant | `tenant_id` is `local`; used when no tenant table is configured, reading `GATEWAY_HOME` and `GATEWAY_USER_ID`; local environment variables apply only to the local tenant |

Scope ids use three formats:

| Format | Meaning |
| --- | --- |
| `tenant:<tid>` | Tenant-shared scope |
| `tenant_public:<tid>` | Tenant public read-only scope |
| `personal:<slug>` | Personal scope; local tenants use `personal:<user>`, named tenants use `personal:<tenant>:<user>`, and unsafe user names get a hash suffix |

A principal carries readable and writable scope sets; writable scopes must be a subset of readable scopes. Local principals and principals with the `admin` role are administrators; cross-tenant scopes raise `scope_invalid` (400), and unauthorized writes or promotion targets return 403 (`scope_forbidden` or `promotion_denied`).

## Tenant configuration and authentication

Provide multiple tenants as a JSON array in `GATEWAY_TENANTS`, or use the single-tenant variables `GATEWAY_TENANT_ID`, `GATEWAY_TENANT_ROOT`, and `GATEWAY_USER_ID`:

```bash
export GATEWAY_TENANTS='[
  {"tenant_id": "team-a", "user_id": "alice", "root": "/srv/tenants/team-a"}
]'
agent-gateway --serve --service gateway-edge
```

Tenant ids must be unique, and roots must not be equal or nested (checked on real paths, including symlinks). Named tenants must explicitly set `server.auth.mode` in their own YAML and may only use `jwt`; a missing or invalid mode fails closed with 401 `unauthorized`.

Example `<tenant_root>/agent-gateway.yaml`:

```yaml
server:
  mcp: {bind: 127.0.0.1, port: 9001}
  auth:
    mode: jwt
    members: [alice]
    jwt:
      issuer: https://idp.example.com
      audience: agent-gateway
      jwksUrl: https://idp.example.com/.well-known/jwks.json
      algorithms: ["RS256"]
      tenantClaim: tenant_id
```

| Mode | Behavior |
| --- | --- |
| `local` | Default for the local tenant; accepts loopback origins only and no `Authorization` header; non-loopback requests or any non-empty `Authorization` return 401; the principal automatically owns all available scopes and is an administrator |
| `jwt` | Requires `Authorization: Bearer <token>`; verifies `issuer`, `audience`, signature, expiry, and algorithm; the user must appear in `server.auth.members`, and all requests are rejected if the list is missing or empty |

JWT claims: the tenant claim must match the resolved tenant; `scope_ids` (array or comma/whitespace-separated string) gives readable scopes; `writable_scope_ids` defaults to the personal scope only and must be a readable subset, with an explicit empty array meaning read-only; `active_scope_id` must be readable; a `roles` claim containing `admin` grants administrator rights. If the `x-tenant-id` header disagrees with the token tenant claim, the request returns 401 `unauthorized`.

| Configuration key | Default | Description |
| --- | --- | --- |
| `server.auth.jwt.issuer` / `audience` | empty | Expected `iss` and `aud`; required |
| `server.auth.jwt.jwksUrl` / `jwksFile` | empty | JWKS URL (HTTPS, or loopback HTTP only) and local file (must stay inside the tenant root); at least one is required |
| `server.auth.jwt.algorithms` / `clockSkewSeconds` | `["RS256", "ES256"]` / `30` | Allowed JWT algorithms and clock skew tolerance in seconds |
| `server.auth.jwt.tenantClaim` / `userClaim` / `scopeClaim` / `agentClaim` | `tenant_id` / `sub` / `scope_ids` / `agent_id` | Tenant, user, readable scope, and agent claim names |
| `server.auth.jwt.jwksTtlSeconds` / `jwksMaxStaleSeconds` / `jwksMinRefreshSeconds` / `jwksFetchTimeoutSeconds` | `300` / `900` / `60` / `3` | JWKS cache freshness, stale ceiling, minimum refresh interval, and fetch timeout in seconds |

## Members and process roles

`server.auth.members` accepts a YAML list, a comma-separated string, or a mapping keyed by tenant id with `*` as fallback; `["*"]` allows any user. `tenants validate` checks the tenant table, named tenant configuration, and JWT members, printing each tenant's `tenant_id`, `root`, and `members` count, with exit code 2 on failure. `members add`/`remove` atomically update `server.auth.members` in the tenant YAML while preserving its existing form, back up the file as `agent-gateway.yaml.bak` before writing, clear config caches on success, and emit a `members_updated` event.

```bash
agent-gateway tenants validate
agent-gateway members list --tenant team-a
agent-gateway members add --tenant team-a --user alice
agent-gateway members remove --tenant team-a --user alice
```

Process roles:

| Role | Tenant source | Description |
| --- | --- | --- |
| `gateway-edge` / `token-proxy` | Strict tenant table | External entry points resolve a tenant per request and authenticate; the proxy parses tenants per request and isolates usage per tenant root |
| `memory-worker` / `scheduler-worker` | Single tenant | Starting directly with a multi-tenant table exits with code 2 |
| `supervisor` | Strict tenant table or single-tenant variables | Launches memory and scheduler workers per tenant |

```bash
agent-gateway supervisor run --interval 0.5
```

The supervisor launches `memory-worker` and `scheduler-worker` per tenant, injects single-tenant variables and removes `GATEWAY_TENANTS` from child environments, restarts failed children with exponential backoff (0.5 to 30 seconds) without affecting other tenants, and writes runtime state to `<tenant_root>/runtime/<role>.json`.

## Projects and scopes

The project declaration config is fixed at `<project_root>/.agent-gateway/config.json` (version 2 only):

```json
{
  "version": 2,
  "project": {"id": "demo", "name": "Demo Project"},
  "ownership": {"tenant": "team-a", "owner": "alice"},
  "memory": {"scope": "personal:team-a:alice", "retrievalMode": "authorized"}
}
```

- `memory.scope` sets the project's default memory scope (default `personal`); `retrievalMode` is `personal`, `authorized`, or `global`.
- Fields whose names look like secrets are stripped with a warning; for named tenants `ownership.tenant` must match the current tenant or the request returns `project_path_denied`.
- Project state lives at `<tenant_root>/projects/<sha256(realpath)[:16]>/`; the registry is `<tenant_root>/projects.json` and is maintained with `agent-gateway projects register --project-id demo --root /srv/projects/demo` and `agent-gateway projects list --json`.

Promotion copies memories across scopes while preserving audit records and `derived_from` edges. The source scope must be readable and the target scope writable; promoting into `tenant:*` or `tenant_public:*` is allowed only for administrators or local principals:

```bash
curl -sS -X POST http://127.0.0.1:9001/api/memories/promote \
  -H 'Authorization: Bearer <your-jwt>' -H 'x-tenant-id: team-a' -H 'Content-Type: application/json' \
  -d '{"source_scope_id":"personal:team-a:alice","target_scope_id":"tenant:team-a","memory_ids":["mem-001"],"reason":"share with team"}'
```

The response contains `source_scope_id`, `target_scope_id`, `promoted`, `sources`, `skipped`, `audit_ids`, `edges`, and `count`. The equivalent CLI entry uses a local administrator identity:

```bash
agent-gateway memories promote --source-scope personal:team-a:alice \
  --target-scope tenant:team-a --memory-id mem-001 --reason "share with team"
```

## Observability, rate limits, and errors

- `GET /health` includes `tenant_id`, `auth_mode`, `status`, `service`, `ready`, `components`, and `quality` when a tenant resolves.
- `GET /metrics` is filtered to the current tenant and includes `agent_gateway_auth_denied_total{reason}`, `agent_gateway_jwks_age_seconds{source}`, `agent_gateway_rate_limited_total`, `agent_gateway_scope_backfill_remaining`, and component readiness and queue metrics; it exposes no tenant or user high-cardinality labels.
- Expensive REST buckets (`summarize`, `read`, `llm_chat`, `quality_score`, `quality_score_batch`) and MCP methods are rate-limited per principal (120 requests per minute by default); excess requests return 429 `rate_limited` with a `Retry-After` header.

| Scenario | Status | error_code |
| --- | --- | --- |
| Missing or invalid authentication (non-loopback in local mode, `Authorization` sent in local mode, named tenant missing `server.auth.mode`, JWT missing Bearer token) | 401 | `unauthorized` |
| JWT signature, expiry, issuer, audience, algorithm, or claim verification fails | 401 | `invalid_token` |
| `x-tenant-id` disagrees with the token tenant claim | 401 | `unauthorized` |
| Writing an unwritable scope or unauthorized operation | 403 | `scope_forbidden` |
| Non-admin promotion violation | 403 | `promotion_denied` |
| Non-admin calling an admin interface | 403 | `unauthorized` |
| Cross-tenant scope combination | 400 | `scope_invalid` |
| Request exceeds rate limit | 429 | `rate_limited` (with `Retry-After`) |

## Related

- [Memory system](memory.md)
- [Agent Mesh](mesh.md)
- [Scheduled maintenance and summarize](scheduler-and-summarize.md)
- [Quality scoring](quality.md)
- [CLI reference](../cli.md)
- [Configuration reference](../configuration.md)
- [REST API reference](../reference/rest-api.md)
