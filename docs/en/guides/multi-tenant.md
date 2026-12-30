# Multi-tenancy and authentication

Agent Gateway can serve multiple tenants in one process. Each tenant has its own root directory, configuration, memory store, and runtime state; requests resolve a tenant context and use `local` or `jwt` authentication.

In multi-tenant deployments, `gateway-edge` and `token-proxy` read the strict tenant table, while memory and scheduler workers are launched per tenant by the supervisor.

## Concepts

| Concept | Description |
| --- | --- |
| Tenant | Composed of `tenant_id`, `user_id`, and `root`; `root` must be a non-empty absolute path rejecting `..` and path escapes; named tenant configuration lives at `<tenant root>/agent-gateway.yaml` |
| User | Caller or owner within a tenant; resolved from the user claim under JWT |
| Local tenant | `tenant_id` is `local`; used when no tenant table is configured, reading `GATEWAY_HOME` and `GATEWAY_USER_ID`; local environment variables apply only to the local tenant |

Scope ids use three formats:

| Format | Meaning |
| --- | --- |
| `tenant:<tid>` | Tenant-shared scope |
| `tenant` + `_public:<tid>` | Tenant public read-only scope |
| `personal:<slug>` | Personal scope; local tenants use `personal:<user>`, named tenants use `personal:<tenant>:<user>`, and unsafe user names get a hash suffix |

A principal carries readable and writable scope sets; writable scopes must be a subset of readable scopes. Local principals and principals with the `admin` role are administrators; cross-tenant scope combinations return 400, and unauthorized writes or promotion into an unwritable target return 403.

Named-tenant notes are stored per bound active scope. Note retrieval, dynamic skills, and model-proxy rule injection use the matching scope directory beneath `<notes root>/scopes/`, and scopes never read or write each other's files.

The local tenant never adds a scope directory and always uses `<notes root>/`. Named-tenant calls without a bound scope also use `<notes root>/`; the daily summarize process binds no active scope, so its output and error log live in `<notes root>/`.

## Tenant configuration and authentication

Provide multiple tenants as a JSON array in `GATEWAY_TENANTS`, or use the single-tenant variables `GATEWAY_TENANT_ID`, `GATEWAY_TENANT_ROOT`, and `GATEWAY_USER_ID`:

```bash
export GATEWAY_TENANTS='[
  {"tenant_id": "team-a", "user_id": "alice", "root": "/srv/tenants/team-a"}
]'
agent-gateway --serve --service gateway-edge
```

Tenant ids must be unique, and roots must not be equal or nested (checked on real paths, including symlinks). Named tenants must explicitly set `server.auth.mode` in their own YAML and may only use `jwt`; a missing or invalid mode fails closed with 401.

Example `<tenant root>/agent-gateway.yaml`:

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

JWT claims enforce tenant and scope boundaries:

| Claim | Rule |
| --- | --- |
| Tenant | Must match the resolved tenant |
| Readable scope | Name configured by `server.auth.jwt.scopeClaim`; accepts an array or a comma/whitespace-separated string |
| Writable scope | Defaults to the personal scope only, must be a readable subset; an explicit empty array means read-only |
| Active scope | Must be readable |
| `roles` | Containing `admin` grants administrator rights |

Claim names are listed in the [REST API reference](../reference/rest-api.md). If the `x-tenant-id` header disagrees with the token tenant claim, the request returns 401.

| Configuration key | Default | Description |
| --- | --- | --- |
| `server.auth.jwt.issuer` / `audience` | empty | Expected `iss` and `aud`; required |
| `server.auth.jwt.jwksUrl` / `jwksFile` | empty | JWKS URL (HTTPS, or loopback HTTP only) and local file (must stay inside the tenant root); at least one is required |
| `server.auth.jwt.algorithms` / `clockSkewSeconds` | `["RS256", "ES256"]` / `30` | Allowed JWT algorithms and clock skew tolerance in seconds |
| `server.auth.jwt.tenantClaim` / `userClaim` / `scopeClaim` / `agentClaim` | `tenant_id` / `sub` / `scope_ids` / `agent_id` | Tenant, user, readable scope, and agent claim names |
| `server.auth.jwt.jwksTtlSeconds` / `jwksMaxStaleSeconds` / `jwksMinRefreshSeconds` / `jwksFetchTimeoutSeconds` | `300` / `900` / `60` / `3` | JWKS cache freshness, stale ceiling, minimum refresh interval, and fetch timeout in seconds |

## Members and process roles

`server.auth.members` accepts a YAML list, a comma-separated string, or a mapping keyed by tenant id with `*` as fallback; `["*"]` allows any user.

`tenants validate` checks the tenant table, named tenant configuration, and JWT members, printing each tenant's id, root, and member count, with exit code 2 on failure.

`members add`/`remove` atomically update `server.auth.members` in the tenant YAML while preserving its existing form, back up the file as `agent-gateway.yaml.bak` before writing, clear config caches on success, and log the member update.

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

The supervisor launches `memory-worker` and `scheduler-worker` per tenant, injects single-tenant variables, and removes `GATEWAY_TENANTS` from child environments.

Failed children restart with exponential backoff (0.5 to 30 seconds) without affecting other tenants. Runtime state is written to `<tenant root>/runtime/<role>.json`.

## Projects and scopes

The project declaration config is fixed at `<project root>/.agent-gateway/config.json` (version 2 only):

```json
{
  "version": 2,
  "project": {"id": "demo", "name": "Demo Project"},
  "ownership": {"tenant": "team-a", "owner": "alice"},
  "memory": {"scope": "personal:team-a:alice", "retrievalMode": "authorized"}
}
```

- `memory.scope` sets the project's default memory scope (default `personal`); `retrievalMode` is `personal`, `authorized`, or `global`.
- Fields whose names look like secrets are stripped with a warning; for named tenants `ownership.tenant` must match the current tenant or the request is denied.
- Project state lives at `<tenant root>/projects/<sha256(realpath)[:16]>/`; the registry is `<tenant root>/projects.json` and is maintained with `agent-gateway projects register --project-id demo --root /srv/projects/demo` and `agent-gateway projects list --json`.

Promotion copies memories across scopes while preserving audit records and source relations. The source scope must be readable and the target scope writable; promoting into tenant-shared or public read-only scopes is allowed only for administrators or local principals:

The REST request body provides the source scope, target scope, memory id list to promote, and a reason; fields are shown in the [REST API reference](../reference/rest-api.md).

The response returns the promoted count, promoted and skipped memories, audit record ids, relations, and source records. The equivalent CLI entry uses a local administrator identity:

```bash
agent-gateway memories promote --source-scope personal:team-a:alice \
  --target-scope tenant:team-a --memory-id mem-001 --reason "share with team"
```

## Observability, rate limits, and errors

- `GET /health` returns the tenant id, authentication mode, service status, readiness, components, and quality-scoring status when a tenant resolves.
- `GET /metrics` is filtered to the current tenant and includes authentication denials, JWKS age, rate limiting, remaining scope backfill, and component readiness and queue metrics; it exposes no tenant or user high-cardinality labels.
- Log lines, retrieval traces, usage, and cost records carry tenant, user, active scope, and agent attribution; users within one tenant can be filtered by identity. The local tenant is attributed to `local` without user-level filtering; historical rows without tenant attribution are backfilled to `local` on migration, and other unattributed rows are excluded from every tenant's usage report.
- Expensive REST endpoints (summarize, web read, LLM chat, quality scoring, and similar) and MCP methods are rate-limited per principal (120 requests per minute by default); excess requests return 429 with a `Retry-After` header.

Common failure cases:

- Missing or invalid authentication returns 401: non-loopback origin, `Authorization` sent in local mode, named tenant missing `server.auth.mode`, or JWT missing a Bearer token.

  Failed JWT signature, expiry, issuer, audience, algorithm, or claim verification also returns 401, as does an `x-tenant-id` header disagreeing with the token tenant claim.

- Writing an unwritable scope or an unauthorized operation returns 403; non-admin promotion or calling an admin interface returns 403.
- Cross-tenant scope combinations return 400.
- Requests exceeding the rate limit return 429 with a `Retry-After` header.

## Related

- [Memory system](memory.md)
- [Agent Mesh](mesh.md)
- [Scheduled maintenance and summarize](scheduler-and-summarize.md)
- [Quality scoring](quality.md)
- [CLI reference](../cli.md)
- [Configuration reference](../configuration.md)
- [REST API reference](../reference/rest-api.md)
