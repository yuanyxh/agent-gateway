# 文件、目录与环境变量

本文列出 `agent-gateway` 运行时会用到的配置、数据、缓存与日志位置，便于备份、排障与清理。除特别说明外，相对路径都相对于当前租户根目录。

## 根目录

| 变量 | 默认位置 | 内容 |
| --- | --- | --- |
| `GATEWAY_HOME` | `~/.config/agent-gateway` | 可写状态根：配置、数据库、笔记、快照与运行态 |
| `GATEWAY_CACHE` | `~/.cache/agent-gateway` | 可丢弃缓存：日志、模型缓存与诊断产物 |
| `GATEWAY_CONFIG` | `<GATEWAY_HOME>/agent-gateway.yaml` | 覆盖主配置文件路径 |

本地租户的根目录即 `GATEWAY_HOME`；命名租户的根目录由 `GATEWAY_TENANTS` 中每项的 `root` 决定，各自拥有独立的配置与数据。

## 配置与数据

| 路径 | 内容 |
| --- | --- |
| `agent-gateway.yaml` | 租户配置；env 只做覆盖，优先级为 env → YAML → 默认值 |
| `<project_root>/.agent-gateway/config.json` | 项目声明配置，仅接受 `version: 2` 格式 |
| `projects.json`、`projects.lock` | 项目登记表与文件锁 |
| `prompts/<feature>.md` | 用户提示词覆盖文件，语言无关 |
| `notes/` | 笔记目录，默认 `<tenant_root>/notes`，可由 `NOTES_DIR` / `notes.dir` 覆盖 |
| `data/qdrant/` | 本地 Qdrant 目录，可由 `memory.qdrantPath` / `QDRANT_PATH` 覆盖；也可配置 `QDRANT_URL` 使用共享服务 |
| `memory_graph.sqlite` | 记忆图、实体、事实、锚点、摘要与神经元网络投影 |
| `consolidation_state.json` | 整理任务进度状态 |
| `data/memory_sync.sqlite` | 记忆写入意图 outbox 与投影扫描状态 |
| `data/scheduler_state.sqlite` | 调度 worker 持久化的任务状态 |
| `cold_sync.sqlite` | 冷层同步状态 |
| `summarize_last_run`、`summarize.lock` | 摘要节流时间戳与单实例锁 |
| `token_usage.sqlite` | 模型代理用量记录 |
| `tool_output.sqlite` | 模型代理工具输出日志 |
| `retrieval_thresholds.json` | 校准得到的检索相关性下限 |
| `mesh/` | 服务卡与收件箱 |
| `runtime/<service>.json` | 运行中服务状态（`pid`、`port`、`startedAt` 等） |
| `run/<role>.sock` | worker 与 edge 之间的 Unix socket 及运行锁 |
| `snapshots/memory/` | 记忆快照默认目录 |
| `projects/<项目根路径 sha256 前 16 位>/` | 项目级 `graph.sqlite`、`graph.log` 与刷新锁 |

完整的持久化清单、所有者与归档属性见仓库的 `contracts/data.json`。运行中的 SQLite 与 socket 不要手工编辑或直接打包，备份步骤见[运维操作](../guides/operations.md)。

## 缓存与日志

- 嵌入模型缓存默认位于 `<GATEWAY_CACHE>/fastembed`，可由 `FASTEMBED_CACHE_PATH` / `memory.embedder.cacheDir` 覆盖；删除后按需重新下载。
- 日志位于 `GATEWAY_CACHE`，文件名规则为 `<logger>-<role>-<tenant>.log`：`<role>` 来自进程注入的 `GATEWAY_LOG_ROLE`（`gateway-edge`、`memory-worker`、`scheduler-worker`、`token-proxy`），`<tenant>` 为 `local` 或租户 id；未注入角色时省略后缀，例如 `summarize.log`。

| 文件 | 来源 |
| --- | --- |
| `server-<role>-<tenant>.log` | 网关入口、worker 与代理进程主日志 |
| `llm_client-<role>-<tenant>.log` | Python 侧 LLM 调用结构化 JSON 日志（`llm_call_ok`、`llm_call_retry`、`llm_call_failed`） |
| `token_proxy-<role>-<tenant>.log` | 模型代理请求、路由与用量日志 |
| `quality-<role>-<tenant>.log` | 内容质量评分与 `invalid_response` 告警 |
| `graph.log` | 项目图索引日志；有项目根时位于项目状态目录，否则在 `GATEWAY_CACHE` |
| `summarize.log` | 每日摘要任务日志 |
| `<notes_dir>/pipeline_error_log.jsonl` | 摘要流水线错误日志（追加写入，不轮转） |

日志按大小轮转，配置键为 `logging.maxSize`（默认 10 MB）与 `logging.backupCount`（默认 3），可用环境变量 `GATEWAY_LOG_MAX_SIZE`、`GATEWAY_LOG_BACKUP_COUNT` 覆盖。

常用查看命令：

```bash
tail -n 100 "$GATEWAY_CACHE"/server-gateway-edge-local.log
tail -n 100 "$GATEWAY_CACHE"/server-memory-worker-local.log
tail -n 100 "$GATEWAY_CACHE"/llm_client-memory-worker-local.log
```

## 环境变量

| 变量 | 作用 |
| --- | --- |
| `GATEWAY_HOME`、`GATEWAY_CACHE` | 覆盖状态根与缓存根目录 |
| `GATEWAY_CONFIG` | 覆盖主配置文件路径 |
| `GATEWAY_TENANTS` | 多租户表（JSON 数组，每项含 `tenant_id`、`user_id`、`root`） |
| `GATEWAY_TENANT_ID`、`GATEWAY_TENANT_ROOT`、`GATEWAY_USER_ID` | 单租户进程上下文的租户标识、根目录与用户标识 |
| `MCP_PORT`、`MODEL_PROXY_PORT` | 覆盖 `gateway-edge` 与 `token-proxy` 监听端口 |
| `QDRANT_PATH`、`QDRANT_URL`、`QDRANT_API_KEY` | 本地 Qdrant 路径或远程 Qdrant 地址与密钥 |
| `EMBEDDER_MODEL` | 嵌入模型标识 |
| `FASTEMBED_CACHE_PATH` | 嵌入模型缓存目录 |
| `AI_API_KEY`、`SUMMARY_MODEL`、`SUMMARY_API_URL` | LLM 密钥、模型名与接口地址（对应 `llm.*`） |
| `GATEWAY_RENDER_PROVIDER` | `read_url` 渲染 tier 的外部命令配置（JSON） |
| `READ_UNSUPPORTED_HOSTS` | `read_url` 拒绝的站点列表 |
| `RETRIEVAL_TRACE` | 开启检索追踪与 trace 记录 |
| `GATEWAY_LOG_MAX_SIZE`、`GATEWAY_LOG_BACKUP_COUNT` | 日志轮转大小与保留份数 |

- 环境变量只做覆盖：优先级为 env → 租户 `agent-gateway.yaml` → 默认值。命名租户不继承进程级的 `QDRANT_PATH`、`EMBEDDER_MODEL` 等覆盖，请写入各自租户配置。
- 完整变量清单见仓库的 `contracts/env.json`，配置键说明见[配置指南](../configuration.md)。

## 相关文档

- [运维操作](../guides/operations.md)
- [故障排查](../troubleshooting.md)
- [配置指南](../configuration.md)
- [架构说明](../architecture.md)
