---
name: usage_resolver
group: other
placeholders: [response_sample]
json_keys: []
---
分析这份 API 响应 JSON：
{response_sample}

找出 token 用量的准确字段路径，每个值是用点分隔的路径，例如 `usage.input_tokens`。字段不存在时填空字符串。

流式 SSE 响应可能把 usage 嵌套在 `delta` 下（以样例中的实际结构为准），此时输出值为 `delta.usage.input_tokens`

只返回严格可解析的 JSON，禁止输出其他任何内容：
{"input_path":"","output_path":"","cache_read_path":"","cache_write_path":""}
