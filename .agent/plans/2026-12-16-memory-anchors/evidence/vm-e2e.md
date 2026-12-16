# 记忆锚点 VM 隔离端到端验证（2026-12-16）

级别：L3 端到端（Lume `utility-env` macOS VM + 真实生产数据副本）

## 隔离方式

- 宿主用 SQLite 只读备份 API 复制 `/Users/demo-user/.config/utility/memory_graph.sqlite`（v4，35794 实体 / 12134 记忆 / 141223 边）到 `/tmp` 临时目录，再打包传输到 VM `~/anchors-e2e`。
- 复制生产 `qdrant_data` 到 VM 临时目录；未复制 `agent-gateway.yaml` 与任何凭据，VM 内使用隔离 `GATEWAY_HOME`、`GATEWAY_CACHE`、临时端口 `MCP_PORT=19021`、`AI_API_KEY=sk-dummy`。
- 源码来自当前未提交工作区（`src`、`scripts`、`contracts`），使用 VM 内 venv Python 与已缓存 `jinaai/jina-embeddings-v2-base-zh`。
- 宿主生产库 `memory_graph.sqlite` mtime/size 保持不变（`156377088`，Dec 16 21:47），未产生 `pre-v5-*` / `pre-anchor-*` 文件。

## 结果

1. `--dry-run`（无 `QDRANT_PATH`）成功，输出：
   `{"aliases_added": 39966, "entities_scanned": 35794, "promoted": 200, "demoted": 0, "embeddings_updated": 201, "embeddings_failed": 0, "default_anchor": "a47d4814-6a4e-5be6-a989-9da9705bf2d3", "merged_self_entities": 1, "dry_run": true}`
2. 真实回填（21.0s）摘要与 dry-run 各计数完全一致，生成 `memory_graph.pre-anchor-backfill-20261216220627.sqlite`（v4 备份）与 `memory_graph.pre-v5-20261216220627.sqlite`。
3. 第二次真实运行幂等：`aliases_added=0, promoted=0, demoted=0, merged_self_entities=0, embeddings_updated=0`。
4. 回填后检查：`user_version=5`，活跃锚点 201（200 自动晋升 + 1 隐式自我），隐式锚点 1，别名 39972，201 个锚点均写入 `jinaai/jina-embeddings-v2-base-zh` 向量，`anchor_profile("我")` 规范名为 `用户`，查询 `"我在DemoDistrict"` 精确解析到 `用户 / 我 / alias`。
5. VM 内启动真实 MCP 服务（`127.0.0.1:19021`，SSE）并通过 HTTP JSON-RPC 调用：
   - `tools/list` 含 `anchor_get` 与 `anchor_list`。
   - `anchor_list(limit=3)` 返回 3 条活跃锚点（`.env.production`、`.gitignore`、`/Applications/Utility.app`）。
   - `anchor_get("我")` 返回 `ok=true`，规范名 `用户`，全量事实 356、证据记忆 129、related 3（无数量上限）。
   - `recall(keywords=["DemoDistrict"], query="我在DemoDistrict", max_chars=24000)` 返回 `status=ok`、3 条普通结果，并在 `anchors` 中注入自我锚点（`name=用户, matched_alias=我, match_kind=alias`），预算裁剪后 facts=8。
   - 服务日志无 ERROR/Traceback（见 `vm-mcp-server.log`）。

## 清理

- VM 内临时目录移至 `~/.Trash/anchors-e2e-*`，MCP 进程已停止；`utility-env` 已 `lume stop`。
- 宿主 `/tmp/anchors-vm-e2e.*` 移至 `~/.Trash`。
