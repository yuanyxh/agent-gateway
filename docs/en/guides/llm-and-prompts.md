# LLM and prompts

agent-gateway calls upstream models through one shared configuration used by summarization, quality scoring, memory consolidation, anchor profiles, and host chat. Prompts ship with the package and support language selection, user overrides, and hot reload.

## Configure a model

The model name and timeout use the `llm.*` keys, with priority environment variables > `agent-gateway.yaml` > built-in defaults:

| Config key | Default | Environment variable | Description |
| --- | --- | --- | --- |
| `llm.model` | empty | `SUMMARY_MODEL` | Default model name routed by the local model proxy |
| `llm.timeout` | 120 | `AI_LLM_TIMEOUT` | Read timeout in seconds; missing or non-positive values use 120 |

Add the model name to `$GATEWAY_HOME/agent-gateway.yaml` (standalone default: `~/.config/agent-gateway/agent-gateway.yaml`) and configure the provider address and key under the model proxy:

```yaml
llm:
  model: your-model
  timeout: 120
server:
  proxy:
    enabled: true
    providers:
      - name: example
        url: https://llm.example.com/v1
        apiFormat: openai
        apiKey: replace-with-your-key
        models: [your-model]
```

- LLM calls go through the local model proxy at `/raw/v1/chat/completions`, matching `llm.model` against provider `models` or `aliases` and using the provider's configured address and key; `server.proxy` must be enabled.
- An empty `llm.model` fails with a clear not-configured message; a model not matched by any provider returns a 400 error instead of falling back to another provider. Named tenants read `agent-gateway.yaml` from their own tenant root.

## Call the model: `POST /api/llm/chat`

After starting `gateway-edge`, call the model over REST:

```bash
curl -s http://127.0.0.1:9001/api/llm/chat \
  -H 'Content-Type: application/json' \
  -d '{
    "prompt": "Say hello in one sentence.",
    "system": "You are a concise assistant.",
    "label": "quickstart"
  }'
```

A successful response returns the generated text. Failures still return HTTP 200 with a readable error and failure reason.

The request carries the user prompt and an optional system prompt, plus options such as output length limit, thinking toggle, timeout, and background retry; see the [REST API reference](../reference/rest-api.md) for public fields.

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

Common failures include a missing model, an unrouted model, upstream authentication or quota failure, rate limiting, upstream service errors, timeouts or connection errors, and invalid, empty, or truncated responses; the gateway explains the reason in readable form.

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
- Read provider `apiKey` only from provider config or environment variables; never commit it or write it to logs. Call logs record only the call label, failure kind, status code, duration, and retry metadata, not prompts, upstream responses, or keys.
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
