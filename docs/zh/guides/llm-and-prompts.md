# LLM 与提示词

agent-gateway 用一个统一的模型配置调用上游大模型，用于摘要、质量评分、记忆整理、锚点画像与宿主对话；提示词随包分发，支持按语言选择、用户覆盖与热重载。

## 配置模型

模型目标由 `llm.*` 决定，优先级为环境变量 > `agent-gateway.yaml` > 内置默认值：

| 配置键 | 默认值 | 环境变量 | 说明 |
| --- | --- | --- | --- |
| `llm.baseURL` | 空 | `SUMMARY_API_URL` | OpenAI 兼容接口的基础地址 |
| `llm.model` | 空 | `SUMMARY_MODEL` | 默认模型名 |
| `llm.apiKey` | 空 | `AI_API_KEY` | 上游 API Key |
| `llm.timeout` | 120 | `AI_LLM_TIMEOUT` | 单次读取超时（秒），非正数按 120 处理 |

在 `$GATEWAY_HOME/agent-gateway.yaml`（独立运行时默认 `~/.config/agent-gateway/agent-gateway.yaml`）中写入：

```yaml
llm:
  baseURL: https://llm.example.com/v1
  model: your-model
  apiKey: replace-with-your-key
  timeout: 120
```

- `llm.baseURL` 去掉末尾 `/` 后拼接 `/chat/completions`，固定按 OpenAI 兼容协议调用；`baseURL` 或 `model` 为空时调用返回 `unconfigured`。
- `llm.apiKey` 为空时不注入鉴权头，上游通常会返回 401 并归类为 `http_auth`；命名租户读取各自根目录下的 `agent-gateway.yaml`。

## 调用模型：`POST /api/llm/chat`

启动 `gateway-edge` 后即可调用模型：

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

成功响应为 `{"ok": true, "text": "..."}`；失败时 HTTP 状态仍为 200，返回错误与失败分类：

```json
{
  "ok": false,
  "error": "llm_unavailable",
  "kind": "unconfigured"
}
```

请求字段：

| 字段 | 默认值 | 说明 |
| --- | --- | --- |
| `prompt` | 必填 | 用户正文 |
| `system` | `""` | 系统提示词，发送前与正文合并 |
| `max_tokens` | `1024` | 最大输出 token；另支持 `temperature`、`timeout`、`extra_body`、`label` |
| `disable_thinking` | `false` | 关闭思考；OpenAI 协议同时发送 `reasoning_effort: none` |
| `background` | `false` | 为 `true` 时启用后台重试策略 |

系统提示词折叠：调用始终只发送一条 `role: user` 消息，不会发送 `role: system`。`system` 非空时与正文合并为单条消息：

```text
---system_prompts
{system}
---system_prompts

---content
{prompt}
---content
```

后台重试与超时：

- 默认只尝试一次；`"background": true` 或后台任务启用重试时总尝试上限为 2 次，仅覆盖瞬时故障（超时、连接/协议错误、429、5xx），间隔约从 0.5 秒起指数退避。
- 读取超时取 `llm.timeout`，连接阶段超时上限为 2 秒；不要在调用方外层叠加自己的重试循环。接口超限返回 HTTP 429 与 `Retry-After`。

常见失败分类（`kind`，完整列表见 `contracts/prompts.json` 的 `llm` 段）：

| 分类 | 含义 |
| --- | --- |
| `unconfigured` | 缺少接口地址或模型名 |
| `http_auth` / `http_quota` / `http_rate_limit` | 上游返回 401/403、402、429 |
| `http_server` | 上游返回 5xx |
| `timeout_read` / `connection` | 超时或连接错误 |
| `invalid_response` / `empty` / `truncated` | 响应非法、内容为空或被长度限制截断 |

## 提示词

内置提示词位于 `agent_gateway/prompts/<lang>/<feature>.md`，提供 `en` 与 `zh-Hans`，基线为 `zh-Hans`。当前语言由 `GATEWAY_LANG` 决定，缺省回退 `zh-Hans`。当前共 28 个提示词，按 `group` 分组：

| group | 消费方 | 说明 |
| --- | --- | --- |
| `translation` | 宿主 | 翻译 |
| `rss` | 宿主 | RSS 标题、摘要与聚合 |
| `memory_summary` | 网关 | 摘要与记忆合并 |
| `memory_brain` | 网关 | 实体、事实、矛盾与网络整理 |
| `memory_anchor` | 网关 | 锚点画像摘要 |
| `quality` | 网关 | 内容质量评分 |
| `other` | 网关 | 通用摘要与用量解析 |

每个提示词文件必须包含 front-matter，`name` 等于文件名，`placeholders` 与正文占位符一致：

```markdown
---
name: translate
group: translation
placeholders: [source, target]
json_keys: []
---
Translate the input text from {source} to {target}.
```

- 用户覆盖文件位于 `<GATEWAY_HOME>/prompts/<feature>.md`（独立运行时默认 `~/.config/agent-gateway/prompts/<feature>.md`），不区分语言，优先级高于内置提示词。
- 覆盖文件非法（front-matter 缺失、占位符不一致、读取失败）时记录错误日志并回退内置模板；`json_keys` 声明输出中要检查的键。
- 长驻进程按租户缓存模板；修改覆盖文件后调用重载接口生效，无需重启（需要管理员身份，只清除当前租户缓存）：

```bash
curl -s -X POST http://127.0.0.1:9001/api/prompts/reload
```

```json
{
  "ok": true,
  "cleared": 1
}
```

提示词清单与指纹以 [`contracts/prompts.json`](../../../contracts/prompts.json) 为准；新增或修改提示词后运行 `agent-gateway --export-contracts` 与 `agent-gateway --check-contracts`，并同步宿主仓库的提示词副本。

## 注意事项

- 模型调用不提供流式响应，`/api/llm/chat` 为一次性请求与响应。
- `apiKey` 只从配置或环境变量读取，不要写入源码、文档或日志。调用日志只记录 `label`、失败分类、状态码、耗时与重试元数据，不记录提示词、上游响应或密钥。
- 提示词正文会发送到上游模型，不要放入真实私人信息。
- 提示词覆盖文件与语言无关；切换 `GATEWAY_LANG` 只影响内置提示词选择。
- 多租户部署中，重载接口只清除调用方所属租户的缓存。

## 相关文档

- [快速开始](../getting-started.md)
- [配置](../configuration.md)
- [REST API 参考](../reference/rest-api.md)
- [文件与日志](../reference/files-and-logs.md)
- [排查](../troubleshooting.md)
- [模型代理](token-proxy.md)
