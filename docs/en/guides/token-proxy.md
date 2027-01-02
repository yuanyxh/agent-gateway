# Model proxy

The model proxy (Token Proxy) is a local reverse proxy bound to `127.0.0.1` that speaks both Anthropic and OpenAI protocols. It handles model routing, protocol conversion, request and response rewrites, and usage accounting.

## Enable it

1. Enable the proxy and configure providers in `agent-gateway.yaml`:

```yaml
server:
  proxy:
    enabled: true
    port: 8613
    classifierModel: your-classifier-model
    providers:
      - name: example
        url: https://api.example.com/v1
        apiFormat: anthropic
        apiKey: sk-provider-key
        models: [your-model, your-fast-model]
        aliases:
          example/your-model: your-model
```

2. Start the proxy service (install the `proxy` extra first):

```bash
agent-gateway --serve --service proxy
```

- It starts only when `server.proxy.enabled` is `true`; otherwise the command prints `nothing to serve` and exits with code 1.
- It exits with code 1 when no provider is configured and with code 2 when tenant or auth configuration is invalid.
- It always binds `127.0.0.1`. The port comes from `server.proxy.port` (default `8613`); local tenants can override it with `MODEL_PROXY_PORT`.

3. Check health: `curl -s http://127.0.0.1:8613/health` reports healthy status.

## Connect a client

The proxy exposes three entry prefixes:

| Entry | Description |
| --- | --- |
| `/v1/*` | Protocol-native entry, such as `/v1/messages` and `/v1/chat/completions` |
| `/open/*` | Compatibility entry; `/open/` is stripped and handled as `/v1` |
| `/raw/*` | Transparent entry; skips content rewrites while routing, protocol conversion, and usage logs still apply |

Point the client base URL at the proxy:

```bash
# Anthropic-protocol clients
export ANTHROPIC_BASE_URL=http://127.0.0.1:8613/open/v1

# OpenAI-protocol clients
export OPENAI_BASE_URL=http://127.0.0.1:8613/v1
```

Send an Anthropic request through the native entry:

```bash
curl -s http://127.0.0.1:8613/v1/messages \
  -H 'Content-Type: application/json' \
  -H 'anthropic-version: 2023-06-01' \
  -d '{
    "model": "your-model",
    "messages": [{"role": "user", "content": "Say hello in one sentence."}]
  }'
```

Model discovery `GET /v1/models` (or `/open/v1/models`) returns every model declared by configured providers.

The response shape follows the request headers: `anthropic-version` selects the Anthropic shape, `Authorization: Bearer ...` selects the OpenAI shape, and the Anthropic shape is the fallback. With no configured models it returns the placeholder model `unknown`.

## Routing rules

The proxy routes by `model` in the request body:

| Priority | Condition | Selected provider | Upstream model | Route reason |
| --- | --- | --- | --- | --- |
| 1 | Matches a provider's `aliases` | That provider | Rewritten to the alias target | Alias match |
| 2 | Matches a provider's `models` | That provider | Requested value unchanged | Model list match |
| 3 | No match | `providers[0]` | Its `models[0]` | Default first provider |

When `server.proxy.strictRouting` is enabled, priority 3 no longer falls back: the model actually routed after request-policy overrides matching no provider's `aliases` or `models` returns a 400 error and is not forwarded upstream; requests answered directly by the local classifier short-circuit are unaffected. Alias and model matches still route by the priorities above; the internal request header `X-Gateway-Internal-Route: strict` can still enforce strict routing per request.

- Aliases take precedence over model names: when an alias equals a `models` entry, routing uses the alias.
- An alias target must belong to the same provider's `models`, otherwise the alias is ignored.
- When a provider has `apiKey`, the proxy replaces the auth header by protocol (OpenAI `Authorization: Bearer`, Anthropic `x-api-key`); when empty, the client's own auth header passes through.
- Usage records store both the requested model and the actual upstream model.

## Protocols and rewrites

| Capability | Behavior |
| --- | --- |
| Rule injection | When `MCP/System_Prompts.md` exists in the request's notes directory, the rule block is inserted into every real user message (including user text items in Responses `input`, at a fixed idempotent position to keep the cache prefix stable); `/raw` and rewrite-skipped requests are not injected; a missing file logs a warning and skips injection |
| Protocol conversion | Converts requests and responses (including SSE streams) in both directions when client protocol and provider `apiFormat` differ; see [Protocol details](#protocol-details) |
| Streaming | `stream: true` responses are forwarded as SSE; event lines are converted when protocol conversion is active |
| Error responses | Upstream HTTP >=400 is passed through unchanged; see [Protocol details](#protocol-details) |
| Tool output dedup | Byte-identical tool results within a session (including Responses tool call outputs) are replaced from the second occurrence with a short hint pointing at the first; the first copy is kept; controlled by `toolOutputDedup` |
| Shell output slimming | Applies only to shell-like tool outputs (including Responses tool call outputs): long output keeps head and tail around a truncation marker, JSON is losslessly compressed, repeated lines can be folded, and per-command rules can trim output; controlled by `outputFilter` |
| Response annotation | Appends one line with the model and rewrite summary to the final text reply for direct and protocol-converted Anthropic, OpenAI, and Responses responses; adds a context warning and today's cost when configured; the line is stripped from the next request, including Responses `input` history |
| Client classifier requests | Matched by `classifierAdapters`; overrides the model with `classifierModel`, applies adapter settings, parses verdicts, retries malformed replies once, and falls back to a blocking verdict |
| Client text hints | `clientText` declares continuation prefixes, summary prefixes, and injected tags for usage parsing |

### Protocol details

Protocol conversion supports `anthropic`, `openai`, and `responses` (OpenAI Responses API), mapping paths among `v1/messages`, `v1/chat/completions`, `v1/completions`, and `v1/responses`.

- Non-text tool result content (such as deferred tool references) is degraded to explanatory text, and images map to the target protocol.
- Output limits and thinking settings map to target protocol fields; capabilities without a target equivalent (such as part of the thinking blocks, ranking sampling parameters, and stop sequences) are omitted.
- Message blocks are emitted in their original order and each tool call is immediately followed by its paired tool result to keep the upstream cache prefix stable; `system` role messages inside the message list map to the target protocol instead of being dropped; Responses requests carry a session-stable cache key unless rewrites are skipped or the client already supplies one.
- Upstream HTTP >=400 is passed through unchanged and never converted. A converted streaming response that receives an upstream error event or ends without content or usage sends an explicit error event instead of an empty reply.
- When an OpenAI upstream rejects function tools combined with a non-none reasoning strength, the proxy retries once with the reasoning strength set to none.
- With `pricing` configured, the annotation shows today's cost for the actual upstream provider and model after the model name in the first segment (e.g. `deepseek-flash - 33.51¥ used today`); the leading model name is the originally requested model that matched (alias or model name, with no policy rewrite), or the actual upstream model when the request fell back to the default provider or the request model was rewritten by a policy; when context tokens exceed `contextWarnTokens`, it suggests a new session.

Response annotations are not appended to tool-call turns, error responses, `/raw`, classifier requests, or replies that are a single JSON object.

For `clientText`, `replaceDefaults` (`replace_defaults` in environment JSON) defaults to `false`, appending custom entries to built-in lists; `true` replaces the built-in lists.

The rule file follows the request's notes directory: the local tenant uses `<notes root>/MCP/System_Prompts.md`; named tenants with a bound active scope use `MCP/System_Prompts.md` inside the matching scope directory beneath `<notes root>/scopes/`, otherwise `<notes root>/MCP/System_Prompts.md`.

## Local classifier rules

Client classifier requests (identified by adapters; the bundled host config includes a Claude Code adapter) are evaluated locally against rules first, without a local model:

- Clearly safe read-only actions return an allow result directly with no upstream request and no token usage.
- Clearly dangerous actions (such as recursive removal of a root or home directory, raw writes to block devices, or a fork bomb) return a block result and category directly.
- Everything else is rewritten into a short prompt for the upstream model: the client's large configuration prompt is removed, only the action under review and a few recent context lines remain, and the output limit is reduced.

  - `request.rewritePrompt: false` skips the compact rewrite and sends the client's original request instead.
  - `request.localOnly: true` lets the local rule engine handle every matched request; unmatched, escalate/ask, missing-action, or engine-error cases return a block verdict with the default block category without calling the upstream model (default `false`).
  - `request.temperature` sets classifier sampling temperature (default `0`).
- If the upstream verdict remains unparseable, is refused, or yields no valid result after retry, the gateway returns a conservative blocking verdict (maximum severity and the adapter's default block category) instead of passing the invalid response through.

  A blocking verdict with a missing or invalid category falls back to the default block category.

- If local rules or plugins fail, the original request is forwarded unchanged.

Built-in rules ship with the package and can be overridden or extended in the user directory `<GATEWAY_HOME>/classifier/`. Changes reload automatically; invalid configuration keeps the previous version and reports the reason in the log.

Requests allowed or blocked locally are recorded with 0 tokens and zero cost and are not counted as unpriced. Logs keep only metadata such as decision, rule, and policy version, never command text, conversation content, or secrets.

See [Safety classifier rules](classifier-rules.md) for adapter fields, directory layout, conditions, priority rules, and example configuration, and the [CLI reference](../cli.md) for validate, explain, and replay commands.

## Configuration

| Config key | Default | Environment variable | Description |
| --- | --- | --- | --- |
| `server.proxy.enabled` | `false` | none | Whether to start the proxy service (host YAML only) |
| `server.proxy.port` | `8613` | `MODEL_PROXY_PORT` (local tenant only) | Listen port |
| `server.proxy.providers` | `[]` | `MODEL_PROXY_PROVIDERS` (JSON) | Provider list |
| `server.proxy.classifierModel` | `""` | `MODEL_PROXY_CLASSIFIER_MODEL` | Model override for classifier requests |
| `server.proxy.classifierAdapters` | `[]` | `MODEL_PROXY_CLASSIFIER_ADAPTERS` (JSON) | Safety-classifier adapter list |
| `server.proxy.clientText` | `{}` | `MODEL_PROXY_CLIENT_TEXT` (JSON) | Client text prefixes and injected tags |
| `server.proxy.outputFilter` | `{}` | `MODEL_PROXY_OUTPUT_FILTER` (JSON) | Shell output slimming |
| `server.proxy.toolOutputDedup` | `true` | `MODEL_PROXY_TOOL_OUTPUT_DEDUP` | Duplicate tool output dedup |
| `server.proxy.responseAnnotationEnabled` | `true` | `MODEL_PROXY_RESPONSE_NOTE` | Response annotation toggle |
| `server.proxy.strictRouting` | `false` | `MODEL_PROXY_STRICT_ROUTING` | Strict routing: unmatched aliases/model return a 400 error instead of falling back to the first provider |
| `server.proxy.contextWarnTokens` | `300000` | `MODEL_PROXY_CONTEXT_WARN` | Context warning token line |
| `server.proxy.pricing` | `{}` | none | Per-upstream-provider-and-model pricing formulas and single-character currency symbol; each rule needs `provider`, and old rules missing `provider` are ignored |

- Provider fields use `apiFormat` and `apiKey` in YAML and `api_format` and `api_key` in environment JSON; the others are `name`, `url`, `models`, and `aliases`.
- When `outputFilter` omits `maxBytes`, a built-in limit of 8000 bytes applies; `formatCompress` is on by default and `foldRepeatedLines` is off by default. `rules` may declare `command`, `subcommand`, `maxBytes`, `dropLines`, and `keepLines`.
- Upstream timeouts are 300 seconds total, 10 seconds connect, and 120 seconds read. Upstream 503 and connection-phase failures retry at most 2 times with a 0.5 second delay; once the response starts streaming to the client no retry occurs. The request body limit is 64 MiB.

## Usage

The proxy records model, route reason, input/output tokens, tool names, and latency per request and exposes read-only endpoints:

```bash
curl -s 'http://127.0.0.1:8613/usage/summary?days=7'
curl -s 'http://127.0.0.1:8613/usage/tools?days=7'
curl -s 'http://127.0.0.1:8613/usage/layers?level=core&limit=20&offset=0'
```

- `/usage/summary` returns input, output, and cache-read token totals plus request counts for the selected range; the `days` parameter accepts 1–90 and defaults to 7.
- The `usage_cost` MCP tool returns daily or lookback-range usage and computed cost per upstream provider and model.

  - `date` defaults to today in the selected timezone; `timezone` defaults to the current system timezone with an optional IANA name.
  - `days` defaults to `0` for the end date only; `N` counts back `N` days from the end date inclusive.
  - Models without a formula are marked unpriced.
  - Request counts are grouped by request type, tool, and session (top 10 each, remaining grouped as other); session identity includes tenant, user, scope, and agent dimensions.
- `/usage/tools` counts tool calls over `days` (1–90, default 7); older records are counted separately.
- `/usage/layers` pages through detail records by `level` (`core`, `process`, or `other`; default `core`) with `limit` and `offset`.
- Usage records cap the input preview at 1000 characters and core-turn user input at 2000 characters in total (per-message caps stay 200/500; over-limit values end with `…`).

  Only completed core turns store user input; other turns leave it empty. Historical rows are trimmed idempotently by `agent-gateway usage cleanup`, which also reclaims space.

- The tool output log keeps the unfiltered raw tool output (no client-tag or injected-rule stripping); there is currently no filtering step, so no separate pre-filter copy is stored.

  It also records the gap from the previous response end to this request arrival in the same session (client tool execution plus round-trip overhead).

Usage data lives in `token_usage.sqlite` in the tenant root and tool output in `tool_output.sqlite`. See [Files and logs](../reference/files-and-logs.md) for locations, retention, and logs.

## Cache rate alerts

Daily cache hit rate is tracked per model. Once the model reaches `server.proxy.cacheAlert.minRequests` requests and `server.proxy.cacheAlert.warmupMinutes` minutes since its first request today, a rate at or below `server.proxy.cacheAlert.thresholdPct` (default 90%) appends `(cache<=90%)` to the first segment of the response note and posts one macOS app notification (deduplicated during the cooldown). Unstable samples or failed queries omit the segment without affecting the response; the segment also appears when no pricing factor is configured.

## Troubleshooting

| Symptom | Cause and fix |
| --- | --- |
| 503, proxy not configured | No provider configured; check `server.proxy.providers` or `MODEL_PROXY_PROVIDERS` |
| Startup prints `nothing to serve` | `server.proxy.enabled` is not `true` |
| Startup fails with `MODEL_PROXY_PROVIDERS not set` | Provider list is empty or the environment JSON is invalid |
| 502, upstream error | Upstream timeout or connection failure; check `url`, network, and upstream health |
| Transient upstream 500 recovers automatically | Only idempotent requests (GET/HEAD/OPTIONS or policies allowing response retries) get up to 2 backoff retries before a response body starts; 5 client-request failures from one provider within 60 seconds trip a temporary circuit that returns 502 and probes recovery after a 30-second cooldown |
| 401 authentication failure | `local` mode rejects a non-empty `Authorization` header; use `jwt` mode for OpenAI-style clients |
| 413 response | Request body exceeds 64 MiB |
| Request routed to the default provider | The alias target is not in that provider's `models`, so the alias was ignored |
| No annotation at the end of a reply | `/raw`, classifier requests, tool-call turns, and single JSON object replies never get one |

## Limits and related docs

- The proxy binds loopback `127.0.0.1` only; do not expose it publicly. Without a provider `apiKey` no auth header is injected; usage accounting relies on parseable usage fields in upstream responses.
- Multi-tenant auth follows `server.auth.*`.

Related docs: [Configuration](../configuration.md), [LLM and prompts](llm-and-prompts.md), [REST API reference](../reference/rest-api.md), [Files and logs](../reference/files-and-logs.md), [Troubleshooting](../troubleshooting.md), [`contracts/proxy.json`](../../../contracts/proxy.json).
