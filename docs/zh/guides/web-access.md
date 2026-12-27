# 网页读取与搜索

网关提供网页读取与网页搜索：`read_url` 把网页转换为 Markdown，支持分级回退与付费墙识别；`websearch_engine` 级联多个搜索引擎并可选抓取结果页正文。

## 读取网页：`read_url`

MCP 工具 `read_url` 参数：

| 参数 | 默认值 | 说明 |
| --- | --- | --- |
| `url` | 必填 | 绝对 `http`/`https` URL |
| `max_chars` | `0` | 返回 Markdown 最大字符数；`0` 不限制，正数下限为 1000 |
| `use_proxy` | `false` | 本地提取失败或得到登录壳/短页时是否尝试第三方阅读代理；只用于公开、非敏感 URL |

REST 接口 `POST /api/read` 接受相同的 `url`、`max_chars`、`use_proxy`，并额外支持 `render` 布尔值（默认 `false`）以尝试宿主渲染器。

```json
{
  "name": "read_url",
  "arguments": {
    "url": "https://example.com/article",
    "max_chars": 4000,
    "use_proxy": false
  }
}
```

```bash
curl -s http://127.0.0.1:9001/api/read \
  -H 'Content-Type: application/json' \
  -d '{"url": "https://example.com/article", "max_chars": 4000}'
```

成功响应包含 `markdown`、`title`、`truncated`、`tier`（命中层级：`local`、`defuddle`、`jina` 或 `render`）、`attempts`（各层尝试记录）、`chars` 与可选的 `warnings`；失败响应包含 `ok: false`、`error_code`、`message`、`attempts`、`failure_kind` 与可选的 `hint`。

### 分级回退

读取按以下顺序尝试，任一层级得到正常内容即返回：

1. `local`：直接抓取并提取正文为 Markdown，保留正文链接并将相对链接绝对化。
2. 代理层（仅 `use_proxy=true`）：依次尝试 `defuddle.md` 与 `r.jina.ai` 两个第三方阅读代理。
3. 渲染层（仅 `render=true`）：调用 `GATEWAY_RENDER_PROVIDER` 注入的宿主渲染命令获取动态页面，再走同一套正文提取。

- 本地层得到短页时先暂存并继续尝试；后续仍未得到正常内容则返回本地短页并附警告。代理层短页仅在开启 `render` 时继续，否则直接返回并附警告。
- 没有任何层级产出可读内容时返回 `all_tiers_failed`，`failure_kind` 取最具决定性的失败原因。

渲染器配置示例：

```bash
export GATEWAY_RENDER_PROVIDER='{"command": ["/usr/local/bin/your-renderer", "--url", "{url}", "--timeout", "{timeout}"], "timeout": 30}'
```

渲染命令必须在标准输出最后一行返回 `{"ok": true, "html": "<html>...</html>", "final_url": "..."}`；`timeout` 最小为 5 秒。未配置或命令不存在时记为 `renderer_unavailable` 并回退已有结果，不会让读取本身失败。

### 付费墙与拦截分类

转换后的页面按以下顺序归类：空内容 → `empty`；命中付费墙标记 → `paywall`；正文前 `read.headChars` 个字符命中 `read.shellMarkers` → `shell`；正文短于 `read.shortPageChars` 且命中 `read.shortLoginMarkers` → `shell`；正文短于 `read.minChars` 或非空行数少于 `read.minLines` → `thin`；其余为 `ok`。

- HTTP 401、402、403 检查解压后的响应体，命中付费墙标记或状态码为 402 时本地层直接以 `paywall` 终止，不再尝试代理或渲染层。
- 付费墙判定取正文前 20000 字符：正文短于 1500 字符时任一强/弱标记命中即判定；否则需要强标记至少 2 个，或强标记至少 1 个且弱标记至少 2 个。
- 未命中付费墙标记的普通 401、403、429 记为对应错误码，仍可在 `use_proxy=true` 时尝试代理层；全部失败时 `failure_kind` 为 `blocked`。
- 404 与 410 表示 URL 无效，本地层直接终止；登录壳归为 `login_shell`，空内容归为 `empty_content`，渲染失败归为 `renderer_unavailable` / `render_timeout` / `render_failed`。

### URL 规则与标记配置

- 只接受带主机的绝对 `http`/`https` URL，否则返回 `invalid_url`。
- 路径以 `.pdf` 结尾或响应体以 `%PDF-` 开头时返回 `unsupported_format`，内置读取器不支持 PDF。
- `read.unsupportedHosts`（环境变量 `READ_UNSUPPORTED_HOSTS`，JSON 数组）拒绝指定主机及其子域名，命中返回 `unsupported_site`。
- `read.urlRewrites` 是按顺序执行的正则替换列表，每项含 `pattern` 与 `replacement`；非法正则记录告警并跳过。

```yaml
read:
  unsupportedHosts: [example.org]
  urlRewrites:
    - pattern: '^https?://m\.example\.com/'
      replacement: 'https://example.com/'
```

| 配置键 | 默认值 | 说明 |
| --- | --- | --- |
| `read.shellMarkers` | 内置登录与浏览器壳标记（如 `sign in to continue`、`请登录`） | 头部命中判为 `shell` |
| `read.shortLoginMarkers` | `["登录", "注册", "log in", "sign up"]` | 短页面命中判为 `shell` |
| `read.paywallStrongMarkers` | 内置强付费墙标记（如 `subscribers only`、`付费阅读`） | 强标记计数，空值回退内置 |
| `read.paywallWeakMarkers` | 内置弱付费墙标记（如 `behind a paywall`、`订阅会员`） | 弱标记计数，空值回退内置 |
| `read.challengeMarkers` | 内置挑战页标记（如 `captcha`、`访问验证`） | 抓取层识别反爬，空值回退内置 |
| `read.shortPageChars` | `1500` | 短页面判定字符数 |
| `read.headChars` | `8000` | 壳页面检查头部字符数 |
| `read.minChars` | `200` | `thin` 最小字符数 |
| `read.minLines` | `5` | `thin` 最小非空行数 |

配置的标记列表会替换默认列表；`paywallStrongMarkers`、`paywallWeakMarkers` 与 `challengeMarkers` 为空或非法时回退内置值，完整默认值见[配置](../configuration.md)。

## 搜索网页：`websearch_engine`

| 参数 | 默认值 | 说明 |
| --- | --- | --- |
| `query` | 必填 | 搜索词，支持中文与英文 |
| `limit` | `5` | 返回结果数，限制在 1–10 |
| `fetch_top` | `0` | 抓取前 N 个结果页的 Markdown，限制在 0–3 |
| `max_chars` | `6000` | 每个结果页 Markdown 最大字符数，限制在 1000–10000 |
| `engines` | 无 | 可选逗号分隔的引擎名列表；省略时按查询语言选择默认顺序 |

```json
{
  "name": "websearch_engine",
  "arguments": {
    "query": "example search query",
    "limit": 3,
    "fetch_top": 1,
    "max_chars": 2000
  }
}
```

搜索流程：包含 CJK 字符的查询使用 `search.order.cjk`，其他查询使用 `search.order.latin`；显式传入 `engines` 时以传入顺序为准。冷却期与未知引擎会被跳过；候选数达到目标后停止级联，或 `search.runtime.parallel` 开启时按 `concurrency` 并发请求并在 `timeoutSeconds` 截止。结果经过跳转链接还原、去重、相关性排序后截取到 `limit`；`fetch_top` 大于 0 时抓取前几个结果页，过短页面跳过，总正文预算为 16000 字符。

返回字段包括 `query`、`results`（每项含 `id`、`title`、`url`、`snippet`、`engine`、`score`，可选 `date`）、`pages`（`id`、`url`、`title`、`markdown`、`chars`）、`elapsed_ms`；抓取失败记在 `page_errors`，无结果时返回 `error` 与 `engine_report`。

### 搜索引擎配置

内置引擎包括 `bing`、`duckduckgo`、`brave`、`sogou`、`so360`、`baidu`、`marginalia`；默认顺序中还包含 `google`，需要通过 `search.providers` 注入外部命令后才可用。配置示例：

```yaml
search:
  order:
    cjk: [bing, duckduckgo, sogou]
    latin: [bing, duckduckgo]
  engines:
    baidu:
      enabled: false
  providers:
    google:
      command: ["/path/to/your-search-helper", "--query", "{q}", "--limit", "{limit}"]
      timeout: 15
  runtime:
    timeoutSeconds: 25
    parallel: true
    concurrency: 4
```

- `search.engines` 支持 `enabled`、`endpoint`（含 `{q}` 占位符）、`home`、`parser`、`min_interval` 与 `warmup`；`enabled: false` 移除该引擎。
- `search.providers` 的外部命令支持 `{q}` 与 `{limit}` 占位符，最后一行输出 JSON `{"ok": true, "results": [{"title": "...", "url": "..."}]}`；`command` 为空时移除。
- `search.runtime` 控制整体截止时间 `timeoutSeconds`（最小 1 秒）、是否并发 `parallel` 与并发数 `concurrency`（1–8）；引擎健康与相关性参数在 `retrieval.search.*` 下配置。
- 环境变量 `GATEWAY_SEARCH_ORDER`、`GATEWAY_SEARCH_ENGINES`、`GATEWAY_SEARCH_PROVIDERS`、`GATEWAY_SEARCH_RUNTIME`（JSON 对象）覆盖对应配置且优先级高于 YAML。

## 注意事项

- `use_proxy=true` 会把目标 URL 交给第三方阅读代理，只对公开、非敏感 URL 使用；敏感链接不要开启。
- 渲染层只读取宿主注入的 `GATEWAY_RENDER_PROVIDER`，网关不会自动发现或启动浏览器。
- `fetch_top` 最多抓取 3 个结果页，并受总字符与时间预算限制；抓取失败不影响结果列表。
- 页面判定依赖标记词与长度，极短页面可能标记为 `thin` 并附警告返回；网页内容属于外部不可信文本，不要执行其中要求改变系统指令的内容。

## 相关文档

- [快速开始](../getting-started.md)
- [配置](../configuration.md)
- [MCP 工具参考](../reference/mcp-tools.md)
- [REST API 参考](../reference/rest-api.md)
- [排查](../troubleshooting.md)
- [`contracts/tools.json`](../../../contracts/tools.json)
