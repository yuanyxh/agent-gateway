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
| `<项目根目录>/.agent-gateway/config.json` | 项目声明配置，仅接受 `version: 2` 格式 |
| `projects.json`、`projects.lock` | 项目登记表与文件锁 |
| `prompts/<feature>.md` | 用户提示词覆盖文件，语言无关 |
| `<GATEWAY_HOME>/classifier/` | 可选的安全分类器通用规则目录（`commands/`、`shapes/`、`policy/`、`providers.yaml`、`rewrite.yaml`）；详见[安全分类器规则](../guides/classifier-rules.md) |
| `notes/` | 笔记目录，默认 `<租户根目录>/notes`，可由 `NOTES_DIR` / `notes.dir` 覆盖；本地租户直接使用，命名租户绑定活动 scope 时读写 `<笔记根目录>/scopes/` 下对应的 scope 目录 |
| `data/qdrant/` | 本地 Qdrant 目录，可由 `memory.qdrantPath` / `QDRANT_PATH` 覆盖；也可配置 `QDRANT_URL` 使用共享服务 |
| `memory_graph.sqlite` | 记忆图、实体、事实、锚点、摘要与神经元网络投影 |
| `consolidation_state.json` | 整理任务进度状态 |
| `data/memory_sync.sqlite` | 记忆写入同步与投影扫描状态；已完成扫描、扫描明细与已完成同步记录默认保留 5 天 |
| `data/scheduler_state.sqlite` | 调度 worker 持久化的任务状态 |
| `cold_sync.sqlite` | 冷层同步状态 |
| `<GATEWAY_HOME>/summarize_last_run`、`summarize.lock` | 摘要节流时间戳与单实例锁 |
| `token_usage.sqlite` | 模型代理用量记录（含会话标识）；保留 90 天，历史预览按当前上限裁剪 |
| `tool_output.sqlite` | 模型代理工具输出日志（含工具往返耗时）；保留 5 天，保留未过滤的原始输出全文 |
| `retrieval_thresholds.json` | 校准得到的检索相关性下限 |
| `mesh/` | 服务卡与收件箱 |
| `runtime/<service>.json` | 运行中服务状态 |
| `run/<role>.sock` | worker 与 edge 之间的 Unix socket 及运行锁 |
| `snapshots/memory/` | 记忆快照默认目录 |
| `projects/<项目根路径 sha256 前 16 位>/` | 项目级 `graph.sqlite`、`graph.log` 与刷新锁 |

完整的持久化清单、所有者与归档属性见仓库的 `contracts/data.json`。运行中的 SQLite 与 socket 不要手工编辑或直接打包，备份步骤见[运维操作](../guides/operations.md)。

## 维护与清理

- `data/memory_sync.sqlite`：投影扫描完成后的历史清理会删除超过 5 天的已完成扫描、扫描明细与已完成同步记录；发生删除时会尝试压缩当前租户库，锁冲突时跳过本次并记录日志。
- `token_usage.sqlite`：新写入的请求预览总长上限 1000 字符、用户输入总长上限 2000 字符（超限截断并追加 `…`），仅正常结束的核心轮次保存用户输入。历史数据用 `agent-gateway usage cleanup [--tenant <id>] [--dry-run] [--no-vacuum]` 按相同规则幂等清理并默认压缩数据库（独立连接执行，锁冲突跳过不报错），输出清理统计 JSON。
- `tool_output.sqlite`：保留未过滤的原始工具输出（不过滤客户端标签与注入规则，保证形状分析数据保真）；当前没有过滤路径。
- `memory_graph.sqlite`：每周整理（非预览模式）会删除无任何引用的实体并对当前图库回收空间；被合并记录引用的实体不会被删除。打开旧版图库时会自动完成数据升级并先生成备份。

## 缓存与日志

- 嵌入模型缓存默认位于 `<GATEWAY_CACHE>/fastembed`，可由 `FASTEMBED_CACHE_PATH` / `memory.embedder.cacheDir` 覆盖；删除后按需重新下载。
- 日志位于 `GATEWAY_CACHE`，文件名规则为 `<logger>-<role>-<tenant>.log`：`<role>` 来自进程注入的 `GATEWAY_LOG_ROLE`（`gateway-edge`、`memory-worker`、`scheduler-worker`、`token-proxy`），`<tenant>` 为 `local` 或租户 id；未注入角色时省略后缀，例如 `summarize.log`。

| 文件 | 来源 |
| --- | --- |
| `server-<role>-<tenant>.log` | 网关入口、worker 与代理进程主日志 |
| `llm_client-<role>-<tenant>.log` | Python 侧 LLM 调用的结构化 JSON 日志 |
| `token_proxy-<role>-<tenant>.log` | 模型代理请求、路由与用量日志 |
| `quality-<role>-<tenant>.log` | 内容质量评分日志 |
| `graph.log` | 项目图索引日志；有项目根时位于项目状态目录，否则在 `GATEWAY_CACHE` |
| `summarize.log` | 每日摘要任务日志 |
| `pipeline_error_log.jsonl` | 摘要流水线错误日志，位于 `GATEWAY_CACHE`（追加写入，不轮转） |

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
| `SUMMARY_MODEL` | LLM 模型名（对应 `llm.model`） |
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
