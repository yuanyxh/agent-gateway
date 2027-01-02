# 模型代理

模型代理（Token Proxy）是只监听 `127.0.0.1` 的本地反向代理，兼容 Anthropic 与 OpenAI 协议，负责模型路由、协议转换、请求与响应改写以及用量记录。

## 启用

1. 在 `agent-gateway.yaml` 中开启代理并配置上游提供方：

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

2. 启动代理服务（安装时需要 `proxy` extra）：

```bash
agent-gateway --serve --service proxy
```

- 仅在 `server.proxy.enabled` 为 `true` 时启动；未开启时命令输出 `nothing to serve` 并退出码 1。
- 未配置任何 provider 时退出码 1；租户或鉴权配置非法时退出码 2。
- 固定绑定 `127.0.0.1`；端口取 `server.proxy.port`（默认 `8613`），本地租户可用 `MODEL_PROXY_PORT` 覆盖。

3. 验证存活：`curl -s http://127.0.0.1:8613/health` 返回正常状态。

## 客户端接入

代理提供三类入口路径：

| 入口 | 说明 |
| --- | --- |
| `/v1/*` | 协议原生入口，例如 `/v1/messages`、`/v1/chat/completions` |
| `/open/*` | 兼容入口，剥离 `/open/` 后按 `/v1` 处理，适合旧客户端配置 |
| `/raw/*` | 透明入口，跳过内容改写，路由、协议转换与用量记录照常 |

将客户端 Base URL 指向代理：

```bash
# Anthropic 协议客户端
export ANTHROPIC_BASE_URL=http://127.0.0.1:8613/open/v1

# OpenAI 协议客户端
export OPENAI_BASE_URL=http://127.0.0.1:8613/v1
```

使用原生入口转发一次 Anthropic 请求：

```bash
curl -s http://127.0.0.1:8613/v1/messages \
  -H 'Content-Type: application/json' \
  -H 'anthropic-version: 2023-06-01' \
  -d '{
    "model": "your-model",
    "messages": [{"role": "user", "content": "Say hello in one sentence."}]
  }'
```

模型发现接口 `GET /v1/models`（或 `/open/v1/models`）返回所有 provider 声明的模型：携带 `anthropic-version` 头返回 Anthropic 结构，携带 `Authorization: Bearer ...` 返回 OpenAI 结构，两者都没有时回退 Anthropic 结构；没有配置模型时返回占位模型 `unknown`。

## 路由规则

代理按请求体中的 `model` 决定路由目标：

| 优先级 | 条件 | 选中的 provider | 上游模型 | 路由原因 |
| --- | --- | --- | --- | --- |
| 1 | 命中某个 provider 的 `aliases` | 该 provider | 改写为别名目标 | 命中别名 |
| 2 | 命中某个 provider 的 `models` | 该 provider | 保持请求值 | 命中模型列表 |
| 3 | 都未命中 | `providers[0]` | 该 provider 的 `models[0]` | 默认使用首个 provider |

开启 `server.proxy.strictRouting` 后，优先级 3 不再回退：经请求策略覆盖后实际用于路由的 `model` 未命中任何 provider 的 `aliases` 或 `models` 时返回 400 错误，不会向上游转发；本地分类器直接裁决并返回响应的请求不受严格路由限制。别名与模型命中仍按上表优先级正常路由；内部请求头 `X-Gateway-Internal-Route: strict` 仍可对单次请求强制严格路由。

- 别名优先于模型名匹配：别名与某个 `models` 条目同名时按别名路由。
- `aliases` 的目标必须属于同一 provider 的 `models`，否则该别名会被忽略。
- 配置了 `apiKey` 时按协议替换鉴权头（OpenAI 用 `Authorization: Bearer`，Anthropic 用 `x-api-key`）；为空时透传客户端自带的密钥头。
- 用量记录分别保存客户端请求的模型与实际发往上游的模型。

## 协议与改写

| 能力 | 行为 |
| --- | --- |
| 规则注入 | 请求对应笔记目录的 `MCP/System_Prompts.md` 存在时，把规则块写入每条真实用户消息（含 Responses `input` 中的用户文本项，插入位置固定且幂等以保持缓存前缀稳定）；`/raw` 与跳过改写的请求不注入；文件缺失时记录告警且不注入 |
| 协议转换 | 客户端协议与 provider 的 `apiFormat` 不一致时双向转换请求与响应（含 SSE 流）；支持 `anthropic`、`openai` 与 `responses`（OpenAI Responses API），路径在 `v1/messages`、`v1/chat/completions`、`v1/completions` 与 `v1/responses` 间互转；跨协议时工具结果中的非文本内容（如延迟加载工具引用）降级为文本说明，图片按目标协议映射，生成上限与思考配置按目标协议字段转换，目标协议没有等价能力的内容（如部分思考块、排序采样参数、停止序列）在转换中省略；消息块按原顺序输出、工具调用紧跟配对的工具结果以保持上游缓存前缀稳定，消息列表中的 `system` 角色按目标协议映射而不丢弃，发往 Responses 上游的请求携带会话级稳定缓存键（`/raw` 与跳过改写的请求除外，客户端已提供缓存键时保留原值） |
| 流式响应 | 请求 `stream: true` 时以 SSE 转发；协议转换开启时按行转换事件 |
| 错误响应 | 上游 HTTP ≥400 原样透传，不参与协议转换；协议转换的流式响应若上游返回错误事件或流在没有任何内容与用量时结束，向客户端返回明确的错误事件而不是空回复；OpenAI 上游因工具调用与推理强度参数不兼容而拒绝时，单次重试并将推理强度降为 none |
| 工具输出去重 | 同一会话中内容字节完全相同的工具结果（含 Responses 的工具调用结果），第二次起替换为短提示并指向首次调用，保留第一份；由 `toolOutputDedup` 控制 |
| Shell 输出瘦身 | 仅作用于 shell 类工具输出（含 Responses 的工具调用结果）：超长内容保留头尾并插入截断标记、无损压缩 JSON、折叠重复行、按命令规则裁剪；由 `outputFilter` 控制 |
| 响应注记 | 在最终文本回复末尾追加一行改写摘要与模型名，直通与协议转换后的 Anthropic、OpenAI 与 Responses 响应均支持；上下文 token 超过 `contextWarnTokens` 时提示新开会话；配置 `pricing` 后在首段模型名后显示当前上游提供方与模型的当天费用（如 `deepseek-flash - 已使用 33.51¥`）；首段模型名使用客户端请求中实际命中的原始模型名（别名或模型名，且请求模型未被策略改写），未命中回退到默认提供方或请求模型被策略改写时使用实际发往上游的模型名；下一轮请求自动剥离该行（含 Responses `input` 历史） |
| 客户端分类器请求 | 由 `classifierAdapters` 按适配器识别；未命中本地规则时跳过内容改写，把模型覆盖为 `classifierModel`，按适配器配置关闭思考、调整 `max_tokens` 下限并按 `response` 解析裁决，异常时重试一次，仍无法得到有效裁决时按保守策略返回拦截裁决 |
| 客户端文本识别 | `clientText` 声明续写前缀、摘要前缀与注入标签，用于用量解析 |

响应注记不会追加在工具调用轮、错误响应、`/raw`、分类器请求以及本身就是单个 JSON 对象的回复上。

`clientText` 的 `replaceDefaults`（环境变量中为 `replace_defaults`）默认为 `false`，把自定义条目追加到内置列表；设为 `true` 时替换内置列表。

规则文件按请求对应笔记目录解析：本地租户为 `<笔记根目录>/MCP/System_Prompts.md`；命名租户绑定活动 scope 时为 `<笔记根目录>/scopes/` 下对应 scope 目录的 `MCP/System_Prompts.md`，否则为 `<笔记根目录>/MCP/System_Prompts.md`。

## 本地分类器规则

由适配器识别的客户端安全分类请求（默认内置 Claude Code 适配器）先在本地按共享规则判定，不引入本地模型：

- 明确安全的只读动作直接返回放行结果，不请求上游，也不消耗 token。
- 明确危险的动作（如递归删除根目录或家目录、直接写块设备、Fork 炸弹）直接返回拦截结果与分类。
- 其余动作把请求改写为精简提示词后交上游模型判断：去掉客户端自带的大段配置提示词，只保留待审动作与最近几行上下文，并收紧输出上限；适配器将 `request.rewritePrompt` 设为 `false` 时跳过精简改写，直接发送客户端原始请求；分类请求按适配器 `request.temperature` 设置采样温度（默认 0）；适配器将 `request.localOnly` 设为 `true` 时本地规则引擎全量接管，未命中、升级/询问、动作无法提取或本地引擎异常均按默认拦截分类返回拦截裁决，不请求上游模型（默认 `false`）。
- 上游裁决在重试后仍无法解析、被拒绝或缺少有效结果时，按保守策略返回拦截裁决（最大严重度与适配器的默认拦截分类），不把无效结果透传给客户端；拦截裁决缺少分类或分类不符合 `categoryPattern` 时回退默认拦截分类。
- 本地规则或插件出错时原样转发请求，不改变原有行为。

内置规则随安装包发布，可在用户目录 `<GATEWAY_HOME>/classifier/` 覆盖或扩展。修改后自动热加载；配置非法时保留上一版并在日志中报告原因。本地直接放行或拦截的请求在用量中记为 0 token、费用 0，不计入未计价；日志只记录判定、规则与策略版本等元数据，不记录命令正文、对话内容或密钥。

适配器字段、规则目录结构、判定条件、优先级规则与示例配置见[安全分类器规则](classifier-rules.md)；校验、解释与回放命令见[命令行参考](../cli.md)。

## 配置

| 配置键 | 默认值 | 环境变量 | 说明 |
| --- | --- | --- | --- |
| `server.proxy.enabled` | `false` | 无 | 是否启动代理服务（仅主机侧 YAML 可写） |
| `server.proxy.port` | `8613` | `MODEL_PROXY_PORT`（仅本地租户） | 监听端口 |
| `server.proxy.providers` | `[]` | `MODEL_PROXY_PROVIDERS`（JSON） | provider 列表 |
| `server.proxy.classifierModel` | `""` | `MODEL_PROXY_CLASSIFIER_MODEL` | 分类器请求覆盖模型 |
| `server.proxy.classifierAdapters` | `[]` | `MODEL_PROXY_CLASSIFIER_ADAPTERS`（JSON） | 安全分类器适配器列表 |
| `server.proxy.clientText` | `{}` | `MODEL_PROXY_CLIENT_TEXT`（JSON） | 客户端文本前缀与注入标签 |
| `server.proxy.outputFilter` | `{}` | `MODEL_PROXY_OUTPUT_FILTER`（JSON） | shell 输出瘦身 |
| `server.proxy.toolOutputDedup` | `true` | `MODEL_PROXY_TOOL_OUTPUT_DEDUP` | 重复工具输出去重 |
| `server.proxy.responseAnnotationEnabled` | `true` | `MODEL_PROXY_RESPONSE_NOTE` | 响应注记开关 |
| `server.proxy.strictRouting` | `false` | `MODEL_PROXY_STRICT_ROUTING` | 严格路由：未命中别名或模型时返回 400 错误，不回退首个提供方 |
| `server.proxy.contextWarnTokens` | `300000` | `MODEL_PROXY_CONTEXT_WARN` | 上下文提示 token 线 |
| `server.proxy.pricing` | `{}` | 无 | 按上游提供方与模型的计费公式与单字符币种符号；每条规则需含 `provider`，缺少 `provider` 的旧规则会被忽略 |

- provider 字段在 YAML 中使用 `apiFormat`、`apiKey`，在环境变量 JSON 中使用 `api_format`、`api_key`；其余为 `name`、`url`、`models`、`aliases`。
- `outputFilter` 未设置 `maxBytes` 时使用内置上限 8000 字节，`formatCompress` 默认开启，`foldRepeatedLines` 默认关闭；`rules` 可声明 `command`、`subcommand`、`maxBytes`、`dropLines`、`keepLines`。
- 上游超时：总超时 300 秒、连接 10 秒、读取 120 秒；503 或连接阶段失败最多重试 2 次（间隔 0.5 秒），响应开始写回客户端后不再重试；请求体上限 64 MiB。

## 用量

代理按请求记录模型、路由原因、输入/输出 token、工具名与延迟，并提供只读接口：

```bash
curl -s 'http://127.0.0.1:8613/usage/summary?days=7'
curl -s 'http://127.0.0.1:8613/usage/tools?days=7'
curl -s 'http://127.0.0.1:8613/usage/layers?level=core&limit=20&offset=0'
```

- `/usage/summary` 返回所选区间的输入、输出与缓存读取 token 汇总及请求计数，`days` 参数接受 1–90，默认 7。
- MCP 工具 `usage_cost` 按天或回溯区间返回各上游提供方与模型的用量与计算费用，`date` 默认所选时区的今天，`timezone` 默认系统当前时区且可传 IANA 时区名，`days` 默认 `0` 仅查询截止日期当天、`N` 表示从截止日期往前数 `N` 天到截止日期（含首尾）；未配置公式的模型标记为未计价；响应中附带请求归因，按请求类型、工具与会话给出请求数分布（各取前 10，其余合并为其他）；会话标识按租户、用户、scope 与 agent 区分。
- `/usage/tools` 按 `days`（1–90，默认 7）统计工具调用次数，旧记录单独统计。
- `/usage/layers` 按 `level`（`core`、`process`、`other`，默认 `core`）分页返回明细，支持 `limit` 与 `offset`。
- 用量记录中的输入预览总长上限 1000 字符、核心轮次用户输入总长上限 2000 字符（单条消息仍按 200/500 字符截取，超限以 `…` 结尾）；只有核心完成轮次保存用户输入，其余轮次留空。历史记录可用 `agent-gateway usage cleanup` 幂等裁剪并回收空间。
- 工具输出日志保留未过滤的原始工具输出（不做客户端标签或注入规则剥离）；目前没有过滤步骤，因此不会额外保存一份过滤前原文；同时记录同一会话上一响应结束到本次请求到达的间隔（客户端工具执行加往返开销）。

用量数据库位于租户根目录的 `token_usage.sqlite`，工具输出记录位于 `tool_output.sqlite`；位置、保留期与日志见[文件与日志](../reference/files-and-logs.md)。

## 缓存率预警

当天按模型累计缓存命中率；当请求数达到 `server.proxy.cacheAlert.minRequests`、距该模型当天首次请求达到 `server.proxy.cacheAlert.warmupMinutes` 且缓存率不高于 `server.proxy.cacheAlert.thresholdPct`（默认 90%）时，在最终文本回复的注记第一段追加 `(缓存率<=90%)`，并向 macOS 应用发送一次通知（同一预警在冷却期内不重复弹窗）。未稳定或统计查询失败时不显示该段，也不阻塞代理响应；未配置计价因子时该段仍会显示。

## 常见问题

| 现象 | 原因与处理 |
| --- | --- |
| 返回 503，提示代理未配置 | 未配置任何 provider，检查 `server.proxy.providers` 或 `MODEL_PROXY_PROVIDERS` |
| 启动输出 `nothing to serve` | `server.proxy.enabled` 未设为 `true` |
| 启动提示 `MODEL_PROXY_PROVIDERS not set` | provider 列表为空或环境变量 JSON 非法 |
| 返回 502，提示上游错误 | 上游超时或连接失败；检查 `url`、网络与上游状态 |
| 上游临时 500 自动恢复 | 仅幂等请求（GET/HEAD/OPTIONS 或策略允许响应重试）在未输出响应前最多退避重试 2 次；同一 provider 在 60 秒内按客户端请求累计失败 5 次会临时熔断并返回 502，冷却 30 秒后自动探测恢复 |
| 返回 401 认证失败 | `local` 模式拒绝非空 `Authorization` 请求头；OpenAI 风格客户端改用 `jwt` 模式 |
| 返回 413 | 请求体超过 64 MiB |
| 请求落到默认 provider | `aliases` 目标不在该 provider 的 `models` 中，别名被忽略 |
| 响应末尾没有注记 | `/raw`、分类器请求、工具调用轮或单个 JSON 对象回复不追加注记 |

## 限制与相关文档

- 代理只监听回环地址 `127.0.0.1`，不要暴露到公网；未配置 `apiKey` 时不会注入鉴权头；用量统计依赖上游可解析的 usage 字段。
- 多租户与鉴权遵循 `server.auth.*`。

相关文档：[配置](../configuration.md)、[LLM 与提示词](llm-and-prompts.md)、[REST API 参考](../reference/rest-api.md)、[文件与日志](../reference/files-and-logs.md)、[排查](../troubleshooting.md)、[`contracts/proxy.json`](../../../contracts/proxy.json)。
