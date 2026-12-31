# MCP 工具参考

本文列出 agent-gateway 暴露的全部 25 个静态 MCP 工具的参数、默认值与返回要点，以及动态技能工具。接入步骤、客户端配置与 curl 示例见 [MCP 接入指南](../guides/mcp.md)。

## 端点与结果格式

| 项 | 说明 |
| --- | --- |
| 端点 | `http://127.0.0.1:9001/mcp`，根路径 `/` 等价 |
| 传输 | MCP Streamable HTTP，JSON-RPC 2.0，响应为 SSE 流 |
| 工具结果 | `result.content[0].text` 中的 JSON 文本，未启用 structured output |
| 协议校验 | 请求体必须是 JSON 对象；协议版本不匹配返回 `contract_version_mismatch` |
| 鉴权 | 回环默认免令牌；非回环与多租户规则见[多租户与鉴权](../guides/multi-tenant.md) |

## 工具默认值覆盖

下表是内置默认值，可通过 `server.mcp.toolDefaults` 或 `MCP_TOOL_DEFAULTS` 覆盖，值必须为整数：

| 默认值 | 工具 | 参数 |
| --- | --- | --- |
| `50` | `catch_up` | `limit` |
| `24000` | `catch_up` | `max_chars` |
| `2` | `project_impact` | `depth` |
| `30` | `project_impact` | `limit` |
| `50` | `project_lookup` | `limit` |
| `0` | `read_url` | `max_chars` |
| `6` | `recall` | `limit` |
| `0` | `websearch_engine` | `fetch_top` |
| `5` | `websearch_engine` | `limit` |
| `6000` | `websearch_engine` | `max_chars` |

其余参数的默认值见下方各表。机器可读定义在 [contracts/tools.json](../../../contracts/tools.json)。

## 记忆工具

| 工具 | 必填 | 常用可选参数（默认值） | 用途 |
| --- | --- | --- | --- |
| `remember` | `content` | `visibility=all`、`importance=5`、`agent_id=unknown` | 写入一条持久事实 |
| `remember_batch` | `memories` | `episode_id`、`project_id`（作用于整批） | 批量写入多条事实 |
| `recall` | `keywords` | `query`、`limit=6`、`max_chars=24000`、`include_archived=false`、`include_superseded=false`、`layers`、`agent_id=unknown` | 检索热层、冷层、笔记与锚点 |
| `catch_up` | — | `since_days=3`、`limit=50`、`offset=0`、`max_chars=24000`、`include_superseded=false` | 分页读取近期记忆 |
| `forget` | — | `memory_id`、`point_id`、`layer=hot`（`hot`、`cold`、`all`） | 永久删除记忆或冷层知识 |
| `set_memory_processed` | `memory_ids` | `bit=0`、`value=1` | 设置或清除处理位，幂等 |

`remember` 常用字段：

| 字段 | 必填 | 说明 |
| --- | --- | --- |
| `content` | 是 | 只写事实本身，不混入背景或原因 |
| `context` | 否 | 产生该事实的场景、问题与适用范围 |
| `type` | 否 | 记忆类型，如 `decision`、`preference`、`bug`、`convention` |
| `importance` | 否 | 1 到 10 的重要度，默认 `5` |
| `visibility` | 否 | `all`、`agent-specific`、`user-only`，默认 `all`；`agent-specific` 需传非空 `agent_id` |
| `agent_id` | 否 | 默认 `unknown` |
| `tags` / `confidence` | 否 | 标签数组；置信度默认 `1.0` |
| `source_files` / `source_url` | 否 | 事实涉及的本地文件路径或来源网址 |
| `supersedes` | 否 | 被替代记忆的 ID 列表，旧条目退休而非删除 |
| `protected` | 否 | 默认 `false`；为 `true` 时不会被归档或周维护退休 |
| `disputed_by` | 否 | 争议方记忆 ID 列表 |

其余维度字段 `episode_id`、`project`、`project_id`、`project_path`、`task`、`subsystem`、`task_type`、`ticket`、`language`、`interaction`、`session_id`、`role` 用于分组、过滤与排序；`project_id` 与 `project_path` 必须是已登记项目。`recall` 同样接受这些维度字段，其中 `project_path` 与 `project_id` 决定检索作用域，其余字段用于加权排序。

## 锚点与记忆图工具

| 工具 | 必填 | 常用可选参数（默认值） | 用途 |
| --- | --- | --- | --- |
| `anchor_get` | `anchor` | `refresh=false` | 读取锚点画像、事实、证据、关联画像与摘要 |
| `anchor_list` | — | `query=""`、`limit=20`、`include_implicit=false` | 列出活跃锚点与摘要预览 |
| `memory_get` | `node_id` | — | 读取记忆全文、生命周期状态或归档条目 |
| `memory_graph` | `node_id` | `edge=supersedes`、`direction=both`、`limit=50` | 沿版本、episode、争议、突触等边查图 |
| `memory_expand` | `node_id` | `hops=2`、`limit=20`、`budget=500` | 仅走内存神经图快速扩展 |

- `anchor` 接受锚点实体 ID、规范名或别名；`refresh=true` 异步入队摘要刷新并立即返回当前摘要。
- `memory_graph` 的 `edge` 取 `supersedes`、`episode`、`derived_from`、`disputes`、`relates`、`mentions`、`fact`、`synapse`、`associative`；`direction` 取 `up`、`down`、`both`。
- `memory_expand` 的 `budget` 是单次访问神经元上限，超出时截断结果。

## 项目图与网页工具

| 工具 | 必填 | 常用可选参数（默认值） | 用途 |
| --- | --- | --- | --- |
| `project_lookup` | — | `query`、`path`/`project_id`、`file_path`、`kind`、`limit=50`、`include_callers=false` | 查找符号或文件定义，传 `include_callers=true` 时附带一跳调用者；省略 `query` 返回图概览或文件列表 |
| `project_impact` | `target` | `direction=callers`、`depth=2`、`limit=30`、`includeStale=false`、`path`/`project_id` | 多跳分析调用者或被调用者影响范围 |
| `websearch_engine` | `query` | `limit=5`、`fetch_top=0`、`max_chars=6000`、`engines` | 多引擎搜索，`fetch_top` 最多 3 篇正文 |
| `read_url` | `url` | `max_chars=0`（不限）、`use_proxy=false` | 读取网页并转换为 Markdown |
| `tool_resource` | `parentName`、`path` | — | 读取技能目录下的 `references/` 或 `scripts/` 文件 |
| `usage_cost` | — | `date`（默认所选时区今天）、`timezone`（默认系统当前时区）、`days=0`（默认仅截止日期当天；`N` 从截止日期往前数 `N` 天，含首尾） | 按天或回溯区间查询各上游提供方与模型的用量与计算费用 |

- `project_impact` 的 `direction` 取 `callers`、`callees`、`both`；`target` 可为符号名、`Class.method`、文件路径或 `file:<path>`。
- `read_url` 的 `use_proxy=true` 只在本地提取失败或遇到登录壳时尝试第三方阅读器，仅用于公开、非敏感 URL；付费墙、拦截与渲染层细节见[网页读取与搜索](../guides/web-access.md)。
- 项目图工具返回 `status`（`ok`、`no_match`、`error`）与 `trace_id`，错误码见下方。

## Mesh 工具

| 工具 | 必填 | 常用可选参数（默认值） | 用途 |
| --- | --- | --- | --- |
| `service_list` | — | — | 列出本地与 peer 服务卡 |
| `service_send` | `sender`、`recipient` | `kind=notify`、`payload=""`、`reply_to` | 发送消息，目标离线时立即失败 |
| `service_inbox` | `service_id` | `limit=20` | 读取服务收件箱 |
| `service_start` | `service_id` | — | 请求启动可启动的服务 |
| `service_heartbeat` | `service_id` | `status` | 刷新心跳并可选更新状态 |
| `service_probe` | `service_id` | — | 探测服务是否存活 |
| `service_register` | `name` | `kind=agent`、`transport=directory`、`endpoint=""`、`capabilities=""`、`metadata=""` | 注册或更新服务卡 |
| `service_deregister` | `service_id` | — | 注销服务卡 |

Mesh 工具返回 `ok`、`error_code` 与 `detail`；服务未启用时固定返回 `{"ok": false, "error_code": "mesh_disabled"}`。服务卡状态取 `offline`、`starting`、`ready`、`pending`、`busy`、`blocked`，协议细节见 [Agent Mesh](../guides/mesh.md)。

## 通用参数语义

- 记忆写入类响应使用 `success`；多数查询类与 Mesh 工具使用 `ok`，`recall` 以 `status` 表示结果状态；失败时附 `error` 或 `error_code`，不返回稳定错误码时 `error` 为文本消息。
- `max_chars` 与 `budget` 限制返回体积；超限时 `truncated=true`，附 `truncated_by` 与 `remaining`（分页场景为 `next_cursor`），被裁掉的行不会静默混入结果。
- `node_id`、`memory_id` 与锚点参数只接受合法 ID、锚点名或别名，不接受项目名、文件路径或自由文本。
- `project_id`、`project_path` 与 `path` 只接受已登记项目或登记根目录内的真实路径；未登记、相对路径、`..` 与符号链接越界返回 `project_path_denied`。
- `visibility=agent-specific` 的记忆必须带非空 `agent_id` 才能在对应 Agent 召回；`user-only` 与租户权限关系见[多租户与鉴权](../guides/multi-tenant.md)。
- `recall` 的 `results` 是已确认命中，`candidates` 是未确认入口，`related` 是同 episode 上下文，`anchors` 是匹配到的锚点画像；响应带 `status`、`truncated`、`remaining` 与 `trace_id`。
- 响应体超长或工具失败不会被 SSE 吞掉，调用方应按 `result.content[0].text` 的 JSON 字段判断结果。

## 错误码

常见错误码按领域分组，全部错误码与 HTTP 状态映射以 [contracts/conventions.json](../../../contracts/conventions.json) 为准：

| 领域 | 常见错误码 |
| --- | --- |
| 请求与协议 | `invalid_request`、`rate_limited`、`contract_version_mismatch` |
| 项目空间 | `project_path_denied`、`project_config_invalid` |
| 锚点与记忆 | `anchor_not_found`、`scope_forbidden`、`scope_invalid` |
| 网页读取 | `invalid_url`、`paywall`、`blocked`、`unsupported_site`、`unsupported_format` |
| Mesh | `mesh_disabled`、`target_unknown`、`target_offline`、`delivery_failed`、`invalid_card`、`unauthorized` |
| 其他 | `llm_unavailable`、`internal_error`、`worker_unavailable` |

## 动态技能工具

笔记目录 `MCP/Skills/` 下的 `**/*.md` 与 `SKILL.md` 会注册为无参数动态工具，不进入 [contracts/tools.json](../../../contracts/tools.json) 的静态清单；本地租户使用 `<笔记根目录>/MCP/Skills/`，命名租户绑定活动 scope 时使用 `<笔记根目录>/scopes/` 下的对应目录。

工具名取 front-matter `name`（`-` 转为 `_`），描述取 `description`，仅显式 `enable: false` 时跳过；调用返回技能正文，目录型技能附带文件经 `tool_resource` 读取。文件日志与排障见 [文件与日志](files-and-logs.md)。

## 相关文档

- [MCP 接入指南](../guides/mcp.md)
- [REST API 参考](rest-api.md)
- [记忆与检索](../guides/memory.md)
- [网页读取与搜索](../guides/web-access.md)
- [Agent Mesh](../guides/mesh.md)
