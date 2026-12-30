# Anthropic Messages ↔ OpenAI Chat Completions 协议差异与转换策略

> 2026-12-30。依据：官方协议结构 + 对上游中转站（gpt-6.3-astra 路由）的直连实测（地址与凭据不入库）。
> 实现对应当前 `services/proxy/protocols/`（`ir.py` / `anthropic.py` / `openai.py` / `convert.py` / `extract.py` / `base.py`）。

## 协议与适配层结构

- `ir.py`：协议无关中间表示（`Request` / `Message` / `Part` / `Tool` / `ToolChoice` / `ThinkingConfig` / `Response` / `Usage` / 流式事件）。
- `base.py`：`ProtocolAdapter` 接口与注册表；请求/响应双向转换走 `source → IR → target`，流式走 `decoder → IR 事件 → encoder`；格式启发式、路径前缀与跨协议路径映射也由适配器声明。
- 新增协议：实现 `ProtocolAdapter`（`request_to_ir`/`request_from_ir`/`response_to_ir`/`response_from_ir`/流式 decoder+encoder/usage 映射/SSE 提取/路径与检测）并 `register()`；调用方无需改动。
- `proxy_rule_injection.py`：从协议转换层拆出的规则注入/剥离（非协议知识）。

## 差异清单

| 领域 | Anthropic Messages | OpenAI Chat Completions | 转换策略 |
| --- | --- | --- | --- |
| 路径 | `/v1/messages`（`count_tokens` 无等价） | `/v1/chat/completions`、`/v1/completions` | 双向映射 `messages ↔ chat/completions`、`completions → messages`；`count_tokens` 原样转发 |
| 认证/版本头 | `x-api-key` + `anthropic-version` | `Authorization: Bearer` | 按 provider 协议替换；OpenAI→Anthropic 缺失版本头补默认值 |
| system | 顶层 `system`：字符串或 text block 数组 | `messages` 中 `role=system/developer` | 互转：Anthropic→OpenAI 合并成 system 消息；OpenAI 多条 system/developer 合并为顶层 system 文本 |
| 输出上限 | `max_tokens` 必填 | `max_tokens`（弃用）/ `max_completion_tokens` | Anthropic→OpenAI 输出 `max_completion_tokens`；OpenAI→Anthropic 优先读 `max_completion_tokens` 再读 `max_tokens`，缺省 4096 |
| 停止序列 | `stop_sequences` 数组 | `stop` 字符串或数组 | 统一为数组互转 |
| 思考/推理 | `thinking` block：`enabled+budget_tokens` / `disabled` | `reasoning_effort`：`none/low/medium/high/minimal`（无原生 thinking 字段） | Anthropic→OpenAI 仅输出 `reasoning_effort`（不写 `thinking` 字段）：disabled→`none`，budget ≤1024→low、≤4096→medium、其余 high；OpenAI→Anthropic 由 effort 推导 budget（minimal 512/low 1024/medium 4096/high 8192，默认 2048），并裁剪到 `max_tokens-1` 以内 |
| 思考内容块 | 响应/流中 `thinking`/`redacted_thinking` block | Chat Completions 无标准等价；部分实现有 `reasoning_content` | Anthropic→OpenAI 响应/流丢弃 thinking 块；OpenAI 响应的非标准 `reasoning_content` 不映射回 Anthropic thinking（缺少签名，回传会被上游拒绝），仅在文档标注 |
| 工具定义 | `{name, description, input_schema}` | `{type:function, function:{name, description, parameters}}` | 互转；非 function 工具跳过 |
| 工具选择 | `tool_choice`：`auto/any/tool/none`，`disable_parallel_tool_use` | `tool_choice`：`auto/required/{type:function,function:{name}}/none`，顶层 `parallel_tool_calls` | 双向映射；`disable_parallel_tool_use ↔ parallel_tool_calls=false` |
| 工具调用 | assistant `tool_use` block（`id/name/input` 对象） | assistant `tool_calls`（`id/type/function/arguments` JSON 字符串） | `input` 与 `arguments` JSON 字符串互转；解析失败按 `{}` 处理 |
| 工具结果结构 | user 消息内 `tool_result` block（`tool_use_id`） | 独立 `role=tool` 消息（`tool_call_id`）；必须紧跟 assistant tool_calls | OpenAI→Anthropic 连续多条 tool 消息合并为一条 user 消息的多个 `tool_result`；Anthropic→OpenAI 按 tool_result 顺序生成 tool 消息，其后文本/图片另起 user 消息 |
| 工具结果内容块 | text / image / document / tool_reference / search_result 等 | content parts 支持 text / image_url / input_audio / refusal / audio / file（实测中转站路由仅接受 text 与 image） | 非 text/image 块降级为文本说明，不原样透传：`tool_reference` → `[tool loaded: <tool_name>]`；`document` → 标题/文本占位；其它 → `[<type> block]`；图片互转 base64/data URL；OpenAI 未知 part 同理降级 |
| 图片块（用户） | `image.source`: base64（media_type/data）或 url | content part `image_url.url`：data URL 或 http URL | 双向互转；纯文本消息保持字符串形态 |
| 停止原因 | `stop_reason`：`end_turn/tool_use/max_tokens/stop_sequence/content_filter/...` | `finish_reason`：`stop/tool_calls/function_call/length/content_filter` | 单一映射表（`mapping.py`）：stop→end_turn、tool_calls/function_call→tool_use、length→max_tokens、content_filter；反向按表；未知值分别回退 `end_turn`/`stop` |
| 用量 | `input_tokens` 不含缓存；`cache_read_input_tokens`、`cache_creation_input_tokens` 单列 | `prompt_tokens` 含缓存；`prompt_tokens_details.cached_tokens`、兼容 `prompt_cache_hit_tokens` | IR 采用 Anthropic 语义；换算：OpenAI→Anthropic `input=prompt-cached`；Anthropic→OpenAI `prompt=input+cache_read+cache_creation`；流式记账保留上游原始 usage（`record_body`） |
| 流式协议 | 命名事件 SSE（message_start/content_block_start/delta/stop/message_delta/message_stop） | `data:` JSON chunk + `[DONE]` + `stream_options.include_usage` | 解码为 IR 事件（text/thinking/tool start/args/finish/usage）后按目标协议编码；OpenAI→Anthropic 在工具调用名称到达后发出 `content_block_start`，缓冲此前参数 |
| 无等价字段 | `top_k`、`metadata` 等 | `response_format`、`service_tier` 等 | 转换时省略（不伪造） |

## 上游实测记录（2026-12-30）

- Anthropic `/v1/messages` + `tool_result` 含 `tool_reference` → 400 `unsupported_tool_result`："OpenAI-compatible routes support text and image tool results"（流式/非流式、thinking disabled 均复现）。
- OpenAI `/v1/chat/completions` + `role=tool` content 数组含 `tool_reference` → 400 "Invalid value: 'tool_reference'. Supported values are: 'text', 'image_url', 'input_audio', 'refusal', 'audio', and 'file'."。
- OpenAI `/v1/chat/completions` + `role=tool` 纯文本 + `max_completion_tokens` → 200；改用 `max_tokens` → 400 提示仅支持 `max_completion_tokens`。
- 某上游模型在 `/v1/chat/completions` 带 function tools 时要求 `reasoning_effort` 为 `none`（缺省或非 none 均 400，提示改用 `/v1/responses` 或 `reasoning_effort='none'`）；proxy 在 400 错误体命中该提示时单次重试并改为 `reasoning_effort='none'`（日志 `proxy_retry reason=reasoning_effort_tools`）。
- Anthropic 格式直通上游时 `tool_reference` 是否合法取决于上游；原生 Anthropic 依赖该块展开延迟加载工具定义，故转换层仅在跨协议转换时降级，不改写同协议直通请求。


## 边界与实现约定（2026-12-30 审查修复后）

- legacy `function_call`：请求 assistant 消息、非流式响应与流式 `delta.function_call` 均转为 `tool_use`/`tool_calls`（无 id 时使用合成 id `call_legacy`），与 `finish_reason=function_call → tool_use` 映射一致。
- 未知停止原因：转换层给客户端的值必须是合法枚举（OpenAI 未知 finish reason 回退 `end_turn`，Anthropic 未知 stop reason 回退 `end_turn`）；流式记账 `record_body` 保留 Anthropic 上游原始 stop reason，SSE usage 提取对 OpenAI 未知 finish reason 原样保留。
- 流式工具调用：OpenAI 上游的 `name` 晚到或缺失时，在 `finish_reason` 到达时冲刷未启动的工具块（空 name + 已缓冲参数），不丢参数；tool index 规范化为整数（接受数字字符串）。
- 不可信 JSON：bool 不当作数值（`temperature`/`top_p`/`budget_tokens` 忽略或走默认）；坏 `arguments` JSON 回退 `{}`；OpenAI 非 `type=function` 工具跳过；`refusal` 仅在无正文时作为文本回退；多条 system/developer 文本以换行合并。

## OpenAI Responses API（`/v1/responses`）适配约定（2026-12-30）

- 请求：顶层 `instructions`（system）、`input`（字符串或 item 数组：`message` 的 `input_text`/`output_text`/`input_image`、`function_call`、`function_call_output`）、扁平 `tools[{type:function,name,description,parameters}]`、`max_output_tokens`、`reasoning:{effort}`、`parallel_tool_calls`；无 `stop` 等价字段（省略）。
- 响应：`output` item 数组（`reasoning` summary、`message` 的 `output_text`、`function_call` 的 `call_id/name/arguments`）；完成态 `status=completed|incomplete`，截断在 `incomplete_details.reason=max_output_tokens`（映射 `max_tokens`）、`content_filter`；usage 为 `input_tokens`（含缓存）、`input_tokens_details.cached_tokens`、`output_tokens`。
- 流式：命名 SSE 事件 `response.created`、`response.output_item.added/done`、`response.output_text.delta`、`response.function_call_arguments.delta`、`response.reasoning_summary_text.delta`、`response.completed/incomplete`，无 `[DONE]`；解码器兼容缺失 delta 时由 `output_item.done` 补齐文本/参数。
- 配置：provider `apiFormat: responses` 使用 `Authorization: Bearer` 鉴权，路径在 `v1/messages`/`v1/chat/completions`/`v1/completions`/`v1/responses` 间互转；直连 Responses client 跳过内容改写（规则注入/瘦身/去重/注记），仅路由、转换与记录。
- 上游实测（2026-12-30 15:24）：中转站 `/v1/responses` 已可用，真实上游 `tools + reasoning(effort low, summary auto)` 非流式与流式均 200（经部署版代理 apiFormat=responses 的 Anthropic 客户端实测返回 pong、SSE message_start/text_delta/message_stop）；但 `/v1/chat/completions` 带 tools 即使显式 `reasoning_effort: none` 仍 400，该模型使用工具时需走 `apiFormat: responses`。
