# 故障排查

本文按现象列出常见故障的检查方法与处理动作。排查前先确认服务状态与最近日志：

```bash
agent-gateway --check
agent-gateway runtime health --json
agent-gateway runtime status --json
curl -sS http://127.0.0.1:9001/api/runtime/status
```

状态文件位于 `<tenant_root>/runtime/`，日志位于 `GATEWAY_CACHE`，位置与命名见[文件与日志参考](reference/files-and-logs.md)。多租户或 JWT 模式下，诊断请求需要携带 `Authorization: Bearer <token>` 与匹配的 `X-Tenant-Id`。启停与备份流程见[运维操作](guides/operations.md)。

## 启动与健康

| 现象 | 原因与检查 | 处理 |
| --- | --- | --- |
| 启动失败或端口占用 | `--serve` 输出 `port <port> is already in use`；用 `agent-gateway --check` 与 `lsof -nP -iTCP:9001 -sTCP:LISTEN` 确认占用者 | 停止旧进程，或修改 `server.mcp.port` / `server.proxy.port`；`--check` 仅在占用端口的 `/health` 健康时放行 |
| 输出 `nothing to serve` | `server.mcp.enabled` 与 `server.proxy.enabled` 都为 false | 至少启用一个；代理还需配置 provider，否则记录 `startup_failed` 并退出 1 |
| 健康失败或 `ready=false` | `/health` 中 `components.memory_worker` / `scheduler_worker` 为 unavailable；检查 `<tenant_root>/run/*.sock` 与对应 `server-*.log` | 重新拉起 worker；修复 `QDRANT_*`、`EMBEDDER_MODEL`、磁盘权限或存储锁后重启。`runtime health` 对 `partial` 仍返回 0，以 `ready` 字段为准 |
| 命名租户启动退出 2 | 租户表重复/嵌套/根目录重叠，或命名租户缺少 `server.auth.mode` | 运行 `agent-gateway tenants validate` 定位；命名租户显式配置 `local` 或 `jwt` |
| 角色反复重启 | 日志出现 `supervisor_worker_exited` 或 PID 频繁变化；本地 Qdrant 同一目录被多个进程打开 | 按日志中的 `exit_code`、`startup_failed`、`tenant_invalid` 修复；停止占用本地 Qdrant 的脚本或重复服务 |

## 配置与嵌入

| 现象 | 原因与检查 | 处理 |
| --- | --- | --- |
| 配置解析失败 | YAML 语法错误、非有限数、循环 alias 或非字符串 key 会被拒绝并抛出 `BoundaryError` | 修正 `agent-gateway.yaml`；日期/时间会转为 ISO 字符串；运行 `agent-gateway --check` 验证 |
| 未登记配置键 | `--check-config-schema` 列出源码读取但未登记的键 | 在 `core/config_schema.py` 登记键、owner 与默认值，默认值进入 `core/config_defaults.py`，再运行 `--export-contracts` |
| 项目配置被拒绝 | `.agent-gateway/config.json` 非 v2 或包含敏感键；日志 `project_config_invalid` / `project_config_secret_rejected` | 使用 `version: 2` 并移除 token、secret、apiKey 等敏感字段 |
| 嵌入模型切换后检索差或维度不匹配 | 新旧向量空间不一致；日志出现嵌入身份不一致，或快照返回 `snapshot_embedder_mismatch` | 停止写入，先 `scripts/memory_centroids.py --dry-run` 再执行重算质心，然后 `POST /api/retrieval/rebuild` 并用 `GET /api/retrieval/rebuild/status` 确认；用 `POST /api/retrieval/diagnose` 查看 `hot_ready`、`embed_len`、`store_search` |

## 认证与权限

| 现象 | 原因与检查 | 处理 |
| --- | --- | --- |
| 401 `unauthorized`（local 携带 token） | `local` 模式仅允许回环请求且不接受 `Authorization`；日志 `auth_denied` 且 `reason=unexpected_authorization` | 移除请求头；非回环来源记录 `local_non_loopback` |
| 401 `invalid_token`（JWT） | 验签、过期或 claims 不合法；日志 `invalid_token`、`jwks_fetch_failed`、`jwks_stale`；指标 `agent_gateway_jwks_age_seconds` | 核对 `server.auth.jwt` 的 `issuer`、`audience`、`jwksUrl`、`algorithms`、claim 名与时钟偏差；`x-tenant-id` 与令牌声明不一致记录 `tenant_mismatch` |
| JWT 租户启动或请求失败，提示 members 缺失 | JWT 模式必须配置 `server.auth.members`，缺失按失败关闭 | `agent-gateway members list --tenant <id>` 查看，`members add --tenant <id> --user <id>` 添加 |
| 403 `scope_forbidden` / `promotion_denied` / `project_path_denied` | 目标 scope 不在 `writable_scope_ids`，接口需要 admin 或 local，跨 scope 权限不足，或项目路径未登记/越界 | 在签发侧授予可写 scope；管理接口使用 admin 身份；用 `agent-gateway projects list --json` 核对登记表 |
| 429 `rate_limited` | 高消耗或管理接口超过限流，响应带 `Retry-After`；指标 `agent_gateway_rate_limited_total` | 按 `Retry-After` 退避重试，拆分批量请求或降低并发，排查循环调用客户端 |

## 记忆、迁移与检索

| 现象 | 原因与检查 | 处理 |
| --- | --- | --- |
| 快照 `snapshot_locked` / `snapshot_incomplete` | 本地 Qdrant 被运行服务占用，或导出因超时/中断未完成；用 `snapshot validate --source-dir <目录>` 与 `manifest.json` 确认 | 停止占用进程后重试离线命令，或改用 REST 端点；对同一 `target_dir` 重新导出续跑直到 `status=complete`；`snapshot_point_mismatch` 需重新导出完整快照 |
| 迁移中断或 `scope_backfill_remaining` 大于 0 | 检查 `/metrics` 与 `migration_*` 日志；确认 `memory_graph.pre-*` 备份存在 | 用 `scripts/migrate_memory_scope.py --db <path> --apply --cursor <next_cursor>` 续跑；冷层用 `migrate_cold_scope.py`；不要用旧版本读已迁移库，也不要手改 schema 表 |
| 投影队列持续增长 | `queue.remaining` / `quarantine` 上升，或对账返回 `busy` | 运行 `scripts/reconcile_memory_projection.py --dry-run` 后 `--apply --limit 100`；确认主存储可达；扫描租约过期前等待，不要删除 `data/memory_sync.sqlite` |
| 检索结果不理想 | 用 `POST /api/retrieval/diagnose` 与 `GET /api/retrieval/stats` 查看命中与下限；检查 `MCP_SYNONYMS` / `server.mcp.synonyms` | 调整 `retrieval.*` 配置；用 `scripts/calibrate_thresholds.py --gold <标注集> --write` 校准（与服务的 `GATEWAY_HOME` 一致）；查看 `POST /api/retrieval/rebuild` |
| 锚点画像缺失或摘要未刷新 | 未判定事实计入 `unjudged_count`；`GET /api/memory/anchor-summaries` 中 `queue.skipped` 可能因退避或 LLM 未配置 | 确认调度 worker 运行与 LLM 已配置；必要时 `scripts/backfill_memory_facts.py --rejudge-anchors --dry-run`、`scripts/backfill_anchor_summaries.py --apply` |

## 功能模块

| 现象 | 原因与检查 | 处理 |
| --- | --- | --- |
| 提示词修改后不生效 | `prompt_loader` 在进程内缓存模板 | 调用 `curl -sS -X POST http://127.0.0.1:9001/api/prompts/reload`（需 admin 或 local），检查覆盖文件位置与 front-matter 的 `group` |
| 质量评分失败 | 返回 `circuit_open`、`llm_unavailable`、`invalid_response`、`no_engine` 等；日志搜索 `quality invalid_response` | 检查 `quality.*` 配置、LLM 目标与超时；`invalid_response` 记录 `reason`（如 `evidence_unverified`）与 attempt，不记录正文；熔断冷却后重试 |
| `read_url` 失败 | `failure_kind` 为 `paywall`（订阅墙，本地 tier 直接终止）、`blocked`（普通拦截，代理 tier 也失败）或 `renderer_unavailable`（渲染命令未配置/失败） | 核对 `read.unsupportedHosts`、`read.urlRewrites` 与 `GATEWAY_RENDER_PROVIDER`；付费墙站点无法绕过；渲染失败时应回退原有 tier，检查命令日志 |
| Mesh 报错 | `target_unknown`（无卡片）、`target_offline`（offline 或心跳过期）、`unauthorized`（缺少或错误 token）、`peer_unreachable` | 用 `service_list` / `service_probe` 确认卡片与心跳；`/mesh/*` 配置 `server.mesh.token` 后必须携带 Bearer；`service_send` 不重试，由调用方决定重发 |
| `summarize` 提前退出 | 锁被持有（`summarize.lock`）、距上次成功不足 6 小时（`summarize_last_run`）、未配置 `AI_API_KEY` 或无可处理记忆 | 等待前一实例结束；检查 `AI_API_KEY`、排除标签与质量门；查看 `<notes_dir>/pipeline_error_log.jsonl` 与 `summarize*.log` |

## 相关文档

- [运维操作](guides/operations.md)
- [文件与日志参考](reference/files-and-logs.md)
- [配置指南](configuration.md)
- [多租户指南](guides/multi-tenant.md)
- [架构说明](architecture.md)
