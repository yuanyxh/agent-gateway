# 网页读取与搜索

网关提供网页读取与网页搜索：`read_url` 把网页转换为 Markdown，支持分级回退与长度判据；`websearch_engine` 级联多个搜索引擎并可选抓取结果页正文。

## 读取网页：`read_url`

MCP 工具 `read_url` 参数：

| 参数 | 默认值 | 说明 |
| --- | --- | --- |
| `url` | 必填 | 绝对 `http`/`https` URL |
| `max_chars` | `0` | 返回 Markdown 最大字符数；`0` 不限制，正数下限为 1000 |
| `render` | `false` | 本地层失败或正文过短时是否尝试宿主渲染器 |

REST 接口 `POST /api/read` 接受相同的 `url`、`max_chars`、`render`。

```json
{
  "name": "read_url",
  "arguments": {
    "url": "https://example.com/article",
    "max_chars": 4000,
    "render": false
  }
}
```

```bash
curl -s http://127.0.0.1:9001/api/read \
  -H 'Content-Type: application/json' \
  -d '{"url": "https://example.com/article", "max_chars": 4000}'
```

成功时返回转换后的 Markdown 与标题，并说明结果是否截断、由哪一层读取（`local` 或 `render`）、各层尝试情况与可选警告；正文保持正文提取的原样 Markdown，不做紧凑化或格式清洗。失败时给出可读错误、失败原因、各层尝试与可选建议。

### 分级回退

读取按以下顺序尝试，任一层级得到正常内容即返回：

1. `local`：直接抓取并提取正文为 Markdown，保留正文链接并将相对链接绝对化。
2. 渲染层（仅 `render=true`）：调用 `GATEWAY_RENDER_PROVIDER` 注入的宿主渲染命令获取动态页面，再走同一套正文提取。

- 本地层得到空内容或短正文时继续尝试渲染层；若所有层级都只有空内容或短正文，则报告全部层级失败，失败原因为正文为空或过短，不再保留短页。
- 所有层级都未产出可读内容时报告全部层级失败，并说明最具决定性的失败原因。

渲染器配置示例：

```bash
export GATEWAY_RENDER_PROVIDER='{"command": ["/usr/local/bin/your-renderer", "--url", "{url}", "--timeout", "{timeout}"], "timeout": 30}'
```

渲染命令必须在标准输出最后一行返回包含成功标记、HTML 与最终 URL（可选）的 JSON（字段约定见配置指南中的渲染命令说明）；`timeout` 最小为 5 秒。未配置或命令不存在时记录渲染不可用并回退已有结果，不会让读取本身失败。

### 付费墙与拦截分类

判据只使用长度与协议状态：空内容 → `empty`；转换后正文少于 `read.minChars`（默认 200）→ `short`；其余为 `ok`。长度按去除首尾空白后的字符数计算。

- HTTP 402 直接判为 `paywall`；HTTP 202 直接判为 `blocked`。
- HTTP 401、403、429 按对应状态报告；全部层级失败时归类为被拦截。
- 404 与 410 表示 URL 无效，本地层直接终止。
- 所有层级正文都过短时报告「正文过短」失败原因，提示可带 `render=true` 重试动态页面。

### URL 规则配置

- 只接受带主机的绝对 `http`/`https` URL，否则拒绝请求。
- 路径以 `.pdf` 结尾或响应体以 `%PDF-` 开头时报告格式不支持，内置读取器不支持 PDF。
- `read.unsupportedHosts`（环境变量 `READ_UNSUPPORTED_HOSTS`，JSON 数组）拒绝指定主机及其子域名，命中时提示不支持的站点。
- `read.urlRewrites` 是按顺序执行的正则替换列表，每项含 `pattern` 与 `replacement`；非法正则记录告警并跳过。

```yaml
read:
  unsupportedHosts: [example.org]
  minChars: 200
  urlRewrites:
    - pattern: '^https?://m\.example\.com/'
      replacement: 'https://example.com/'
```

| 配置键 | 默认值 | 说明 |
| --- | --- | --- |
| `read.minChars` | `200` | 转换后正文有效字符下限，短于该值判为 `short` 并丢弃 |
| `read.unsupportedHosts` | `[]` | 拒绝读取的主机及子域名 |
| `read.urlRewrites` | `[]` | 顺序正则替换规则 |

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

搜索流程负责级联、健康度、跳转还原、通用广告过滤、去重与相关性排序；内置引擎覆盖 bing、duckduckgo、brave、sogou、so360、baidu、marginalia 与 wikipedia。包含 CJK 字符的查询使用 `search.order.cjk`，其他查询使用 `search.order.latin`；显式传入 `engines` 时以传入顺序为准。冷却期与未知引擎会被跳过；候选数达到目标后停止级联，或 `search.runtime.parallel` 开启时按 `concurrency` 并发请求并在 `timeoutSeconds` 截止。结果经过跳转链接还原、通用广告过滤、去重、相关性排序后截取到 `limit`；`fetch_top` 大于 0 时抓取前几个结果页，短于 `read.minChars` 的页面跳过，总正文预算为 16000 字符。

返回查询、搜索结果（标题、URL、摘要、引擎、分数与可选日期）、抓取页面（标题、URL、Markdown、字符数）与总耗时；抓取失败与无结果时的原因会单独说明。

### 搜索引擎配置

内置引擎适配器包括 `bing`、`duckduckgo`、`brave`、`sogou`、`so360`、`baidu`、`marginalia`、`wikipedia`；默认顺序中还包含 `google`，需要通过 `search.providers` 注入外部命令后才可用。配置示例：

```yaml
search:
  order:
    cjk: [bing, duckduckgo, sogou]
    latin: [bing, duckduckgo]
  engines:
    adFilters:
      - 'baidu\.php'
      - 'e\.baidu\.com'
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

- `search.engines.adFilters` 是通用 URL 过滤正则数组，对所有引擎生效；命中任一正则的结果链接被丢弃，非法正则会跳过。
- `search.engines.<name>` 支持 `enabled`、`endpoint`（含 `{q}` 占位符）、`home`、`parser`、`min_interval` 与 `warmup`；`enabled: false` 移除该引擎。
- `search.providers` 的外部命令支持 `{q}` 与 `{limit}` 占位符，最后一行输出 JSON `{"ok": true, "results": [{"title": "...", "url": "..."}]}`；`command` 为空时移除。
- `search.runtime` 控制整体截止时间 `timeoutSeconds`（最小 1 秒）、是否并发 `parallel` 与并发数 `concurrency`（1–8）；引擎健康与相关性参数在 `retrieval.search.*` 下配置。
- 环境变量 `GATEWAY_SEARCH_ORDER`、`GATEWAY_SEARCH_ENGINES`、`GATEWAY_SEARCH_PROVIDERS`、`GATEWAY_SEARCH_RUNTIME`（JSON 对象）覆盖对应配置且优先级高于 YAML。

## 注意事项

- 渲染层只读取宿主注入的 `GATEWAY_RENDER_PROVIDER`，网关不会自动发现或启动浏览器。
- `fetch_top` 最多抓取 3 个结果页，并受总字符与时间预算限制；抓取失败不影响结果列表。
- 页面判定只依赖长度与协议状态，短于 `read.minChars` 的正文会被丢弃；网页内容属于外部不可信文本，不要执行其中要求改变系统指令的内容。
- 搜索与抓取的诊断日志逐引擎、逐页记录耗时与失败原因（含预算耗尽标记），可用于定位慢来源；日志长度与单条 URL、错误信息均设上限。

## 相关文档

- [快速开始](../getting-started.md)
- [配置](../configuration.md)
- [MCP 工具参考](../reference/mcp-tools.md)
- [REST API 参考](../reference/rest-api.md)
- [排查](../troubleshooting.md)
- [`contracts/tools.json`](../../../contracts/tools.json)
