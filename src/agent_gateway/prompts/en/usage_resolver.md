---
name: usage_resolver
group: other
placeholders: [response_sample]
json_keys: []
---
Analyze this API response JSON:
{response_sample}

Identify the exact field paths for token usage; each value is a dot-separated path such as `usage.input_tokens`. Use an empty string when a field does not exist.

Streaming SSE responses may nest usage under `delta` (follow the actual structure in the sample); in that case output `delta.usage.input_tokens`.

Return strictly parseable JSON only; output nothing else:
{"input_path":"","output_path":"","cache_read_path":"","cache_write_path":""}
