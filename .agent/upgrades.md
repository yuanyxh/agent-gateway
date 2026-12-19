# 依赖升级

最近扫描：2026-11-03
命令：`pip list --outdated`
范围：直接依赖、运行时与工具链

## 候选项

| 包或运行时 | 当前到最新 | 变更类型 | 推荐 |
| --- | --- | --- | --- |
| anyio | 4.15.1 到 4.16.0 | 次要 | 下批；随 server extra 回归 |
| openai | 3.37.0 到 3.42.1 | 次要 | 下批；传递依赖，随 mem0/fastembed 验证 |
| pip | 26.1.2 到 26.3 | 次要 | 下批；工具链 |
| protobuf | 6.33.6 到 7.36.2 | 主要 | 暂缓；传递依赖，主版本需单独验证 |
| huggingface_hub | 1.33.0 到 2.4.0 | 主要 | 暂缓；影响 fastembed 缓存与离线安装 |
| tree-sitter | 0.25.2 到 0.26.0 | 次要 | 暂缓；项目上限 `>=0.25,<0.26`，需同步语法包 |
| 其余补丁项 | 见扫描输出 | 补丁 | 下批批量；失败即回滚 |

## 决策

| 日期 | 事项 | 决策 | 依据 |
| --- | --- | --- | --- |
| 2026-11-03 | 本轮依赖 | 延后 | 仅完成基座升级；依赖批次需用户确认后执行 |

## 规则

- 记录扫描命令与日期；不得把记忆中的版本当作当前版本。
- 优先检查安全修复；高危公告不得静默延后。
- 一次只推荐一批升级；主要版本必须附风险说明并取得用户确认。
- 已采纳的推荐进入计划或待办；本文件只记录候选项与决策，不记录执行步骤。
- 每批升级后与发布前重新扫描。

## 数据升级说明

- schema v7 升级旧 `memory_graph.sqlite` 后，历史活跃事实边的 `anchor_worthy` 保持 NULL，不会自动回填。部署后先运行 `scripts/backfill_memory_facts.py --db <memory_graph.sqlite> --rejudge-anchors --dry-run`，确认后去掉 `--dry-run` 执行（脚本会先用 `VACUUM INTO` 备份，支持 `--cursor` 续跑）。
- 未执行前：锚点画像、`anchor_list` 与锚点召回不展示这些事实，只计入 `unjudged_count`；普通非锚点召回与事实冲突处理仍可用；首次召回与启动日志会告警 NULL 占比，不会自动写库。
- 启用 `EMBEDDER_DOC_PREFIX` 或 `EMBEDDER_QUERY_PREFIX` 的部署升级后，热层此前写入的向量未带前缀；部署后需调用 `POST /api/retrieval/rebuild` 且 `target=hot` 重建热索引。两者均未启用的部署不受影响。
- `server.mcp.bind` 设为非回环地址时，应配置 `server.mesh.advertiseUrl` 为远程客户端访问的基址（必须带 `http://` 或 `https://`，缺 scheme 会被忽略并启动告警）；未配置会启动告警。携带有效 `server.mesh.token` 的请求在 MCP（`/`、`/mcp`）、REST 与 mesh 路由均按合法 Host 放行，但仍严格校验 Origin；回环非法 Host/Origin 仍拒绝。首启或每轮 summarize 会告警 `cold_sync.sqlite` 中的冷同步/关键词死信。
