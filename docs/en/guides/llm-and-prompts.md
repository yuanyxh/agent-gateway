# LLM and prompts

agent-gateway calls upstream models through one shared configuration used by summarization, quality scoring, memory consolidation, anchor profiles, and host chat. Prompts ship with the package and support language selection, user overrides, and hot reload.

## Configure a model

Model targets use the `llm.*` keys, with priority environment variables > `agent-gateway.yaml` > built-in defaults:

| Config key | Default | Environment variable | Description |
| --- | --- | --- | --- |
| `llm.baseURL` | empty | `SUMMARY_API_URL` | Base URL of the OpenAI-compatible API |
| `llm.model` | empty | `SUMMARY_MODEL` | Default model name |
| `llm.apiKey` | empty | `AI_API_KEY` | Upstream API key |
| `llm.timeout` | 120 | `AI_LLM_TIMEOUT` | Read timeout in seconds; missing or non-positive values use 120 |

Add the settings to `$GATEWAY_HOME/agent-gateway.yaml` (standalone default: `~/.config/agent-gateway/agent-gateway.yaml`):

```yaml
llm:
  baseURL: https://llm.example.com/v1
  model: your-model
  apiKey: replace-with-your-key
  timeout: 120
```

- `llm.baseURL` has trailing `/` trimmed and `/chat/completions` appended; calls always use the OpenAI-compatible protocol. If `baseURL` or `model` is empty, calls fail with `unconfigured`.
- If `llm.apiKey` is empty, no auth header is injected and the upstream usually returns 401, classified as `http_auth`. Named tenants read `agent-gateway.yaml` from their own tenant root.

## Call the model: `POST /api/llm/chat`

After starting `gateway-edge`, call the model over REST:

```bash
curl -s http://127.0.0.1:9001/api/llm/chat \
  -H 'Content-Type: application/json' \
  -d '{
    "prompt": "Say hello in one sentence.",
    "system": "You are a concise assistant.",
    "max_tokens": 128,
    "label": "quickstart"
  }'
```

A successful response is `{"ok": true, "text": "..."}`. Failures still return HTTP 200 with an error and failure kind:

```json
{
  "ok": false,
  "error": "llm_unavailable",
  "kind": "unconfigured"
}
```

Request fields:

| Field | Default | Description |
| --- | --- | --- |
| `prompt` | required | User content |
| `system` | `""` | System prompt, folded into the user message before sending |
| `max_tokens` | `1024` | Maximum output tokens; also supports `temperature`, `timeout`, `extra_body`, `label` |
| `disable_thinking` | `false` | Disables thinking; also sends `reasoning_effort: none` for OpenAI |
| `background` | `false` | Enables the background retry policy when `true` |

System prompt folding: every call sends a single `role: user` message and never sends `role: system`. When `system` is non-empty, it is folded with the prompt into one message:

```text
---system_prompts
{system}
---system_prompts

---content
{prompt}
---content
```

Background retry and timeouts:

- Calls attempt once by default. With `"background": true` or a background retry policy, total attempts are capped at 2 and only transient failures are retried (timeouts, connection/protocol errors, 429, 5xx), with exponential backoff starting around 0.5 seconds.
- The read timeout comes from `llm.timeout`; the connect phase is capped at 2 seconds. Do not add another retry loop around the call. Exceeding the rate limit returns HTTP 429 with `Retry-After`.

Common failure kinds (`kind`; full list in the `llm` section of `contracts/prompts.json`):

| Kind | Meaning |
| --- | --- |
| `unconfigured` | Missing endpoint or model |
| `http_auth` / `http_quota` / `http_rate_limit` | Upstream returned 401/403, 402, or 429 |
| `http_server` | Upstream returned 5xx |
| `timeout_read` / `connection` | Timeout or connection error |
| `invalid_response` / `empty` / `truncated` | Invalid response, empty content, or length truncation |

## Prompts

Built-in prompts live in `agent_gateway/prompts/<lang>/<feature>.md` with `en` and `zh-Hans` variants; the baseline is `zh-Hans`. The current language comes from `GATEWAY_LANG`, falling back to `zh-Hans`. There are 28 prompts grouped by `group`:

| Group | Consumer | Description |
| --- | --- | --- |
| `translation` | Host | Translation |
| `rss` | Host | RSS titles, summaries, and digests |
| `memory_summary` | Gateway | Summaries and memory merging |
| `memory_brain` | Gateway | Entities, facts, contradictions, and network consolidation |
| `memory_anchor` | Gateway | Anchor profile summaries |
| `quality` | Gateway | Content quality scoring |
| `other` | Gateway | General summarization and usage parsing |

Each prompt file must include front-matter with `name` equal to the file name and `placeholders` matching the body:

```markdown
---
name: translate
group: translation
placeholders: [source, target]
json_keys: []
---
Translate the input text from {source} to {target}.
```

- User overrides live at `<GATEWAY_HOME>/prompts/<feature>.md` (standalone default: `~/.config/agent-gateway/prompts/<feature>.md`), are language-independent, and take priority over built-in prompts.
- Invalid overrides (missing front-matter, placeholder mismatch, read failure) log an error and fall back to the built-in template; `json_keys` declares output keys to check.
- Long-running processes cache templates per tenant. After editing an override, call the reload endpoint to apply it without restarting (requires an admin identity and only clears the current tenant's cache):

```bash
curl -s -X POST http://127.0.0.1:9001/api/prompts/reload
```

```json
{
  "ok": true,
  "cleared": 1
}
```

The prompt catalog and fingerprints are defined in [`contracts/prompts.json`](../../../contracts/prompts.json). After adding or editing prompts, run `agent-gateway --export-contracts` and `agent-gateway --check-contracts`, and sync the host repository's prompt copies.

## Cautions

- Model calls are not streaming; `/api/llm/chat` is a single request-response call.
- Read `apiKey` only from config or environment variables; never commit it or write it to logs. Call logs record only `label`, failure kind, status code, duration, and retry metadata, not prompts, upstream responses, or keys.
- Prompt bodies are sent to the upstream model; do not include real private information.
- Override files are language-independent; switching `GATEWAY_LANG` only affects built-in prompt selection.
- In multi-tenant deployments, reload clears only the caller tenant's cache.

## Related docs

- [Getting started](../getting-started.md)
- [Configuration](../configuration.md)
- [REST API reference](../reference/rest-api.md)
- [Files and logs](../reference/files-and-logs.md)
- [Troubleshooting](../troubleshooting.md)
- [Model proxy](token-proxy.md)
