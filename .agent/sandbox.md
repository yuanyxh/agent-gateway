# Sandbox

- Level: process.
- Reason: Python 服务可在独立 venv 与临时 GATEWAY_HOME/GATEWAY_CACHE 下运行，无需容器。
- Isolated: 数据、端口、缓存、外部服务凭据。
- Limits: 上游模型与 MCP 客户端需 mock 或显式 allowlist，否则外联不可控。
- Last run: not executed.

## 2026-12-22 实体合并候选治理端到端隔离实测

- Level: process；临时 `HOME`/`GATEWAY_HOME`/`GATEWAY_CACHE`/`QDRANT_PATH`，合成 SQLite 与合成实体；`PYTHONPATH=src` 指向工作区；无生产配置、无凭据、无网络调用。
- 路径与结果（L3 隔离进程实测，退出码 0）：
  - `review_entity_merges.py`：`summary`、`list`（kind/分页/分数过滤）、`approve`（阻断候选先拒绝后 `--allow-blocked` 放行、低置信批准迁移 alias/mention）、`reject`、`reject-blocked`（预演 matched=2/updated=0，`--apply` updated=2）全部通过。
  - `resolve_entity_async`：高置信自动合并 1 次 LLM、二次调用 0 次 LLM；高置信非同一实体写 `rejected/not_same_entity`；阻断原因写 `rejected/type_mismatch` 且 0 次 LLM。
  - `backfill_memory_facts.py --merge-entities`：沙箱 `llm_client.is_configured()=False`，写入 `judge_unavailable` 候选，二次运行不新增行（L2/L3）。
  - 生产库指纹前后一致：size 222425088、mtime_ns 1797948726839065922、sha256 前缀 `cea53b92b2dcaf68`。
- 限制：`approve` 使用 `--no-refresh-embedding` 避免嵌入模型加载与外联；LLM 判定用 mock；未启动 MCP/HTTP 服务。
- 2026-12-22 复审修复后复跑：缺失 `--db` 退出码 1 且不创建文件；`approve`/`reject`/`reject-blocked --apply` 各生成 `memory_graph.pre-merge-review-*.sqlite` 备份（共 5 个）；只读查询改只读连接；`backfill` 二次运行 `candidates=0`、无新增行；隔离实测 `E2E_RESULT PASS`、生产指纹未变。
- 拆除：临时目录随 `TemporaryDirectory` 退出清理；无仓库内测试产物。
