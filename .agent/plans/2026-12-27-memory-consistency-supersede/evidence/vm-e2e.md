# VM 隔离端到端实测（2026-12-27）

- 环境：Lume `utility-env`，隔离目录 `/tmp/mem-e2e`，独立 `HOME`/`GATEWAY_HOME`/`GATEWAY_CACHE`/`QDRANT_PATH`/`FASTEMBED_CACHE_PATH`，回环端口 19001/19102；宿主生产数据只读快照复制，未修改宿主生产配置/数据/进程。
- 被测源码：当前工作树 `src/`（含本轮 memory consistency 与状态投影修复）以 `PYTHONPATH` 加载进 VM 既有 Python 3.12 虚拟环境；四角色（memory-worker、scheduler-worker、gateway-edge、proxy）全部启动健康。
- 数据副本：`memory_graph.sqlite`（`integrity_check=ok`，schema v14，13,618 节点：热层 active 9,153 / 冷层 active 1,895 / 热层 superseded 333）、Qdrant 副本、`memory_sync.sqlite`（931M）、`cold_sync.sqlite`、`retrieval_thresholds.json` 与隔离配置。
- 真实模型：仓库配置的远程模型接口实际调用成功；单次一致性判定延迟随候选规模变化，候选 1–7 时约 8–60 秒，候选 63–207 时多批累计最高约 413 秒。

## 结果

1. 生产规模首次写入：候选 207（实体 200 + 向量 8，去重后 207），分 10 批，`truncated=true`、`remaining=220`，`llm_errors=0`；`memory_consistency` 事件含全部必需计数且无正文/查询。
2. 真实任务记忆迭代批量：25 个主题 × 4 轮 = 100 次 `remember` 全部成功（100/100），100 个 `memory_consistency` 事件齐全，`llm_errors=0`；累计候选 452，单个写入最高 66；59 次高置信取代使 59 个旧条目变为 `superseded`（75 个后续迭代中 55 个触发取代；其余为模型判为补充/低置信跳过），图库 `supersedes` 关系边同步生成。
3. 冷层显式取代：写入带冷层 point id 的 `supersedes` 调用成功，返回 `superseded` 目标且无 warnings；后台一致性事件 `candidates=63`、`superseded_hot=17`、`superseded_cold=1`、`skipped_low_confidence=7`、`llm_errors=0`，自动把 17 条旧活跃记忆标为 superseded。停服后核验目标 Qdrant payload：`status=superseded`、`superseded_by` 指向新记忆、`superseded_at` 非空、`processed=2`；`memory_projection_outbox` 对应 `cold status` 行为 `done`。冷层召回默认不返回被取代条目，`include_superseded=true` 时返回且 metadata.status=superseded；图节点状态为 superseded 且存在新→旧 `supersedes` 边。
4. 状态投影修复复测：部分状态投影同步 `superseded_by` 并在恢复 active 时清空；隔离环境下 `memory_get` 读取被取代旧节点得到 `status=superseded` 且 `metadata.superseded_by` 等于取代者 id。
5. 日任务：调度器按计划自动触发 `maintenance.consolidation`（daily），状态 `ok`，耗时约 394 秒；结果 `scored=5000`、`pairs=80`、`edges=80`、`clusters=73`、`compressed=23`、`merged=0`、`replay.stopped=done`；压缩阶段写入 23 条摘要（`already=50` 跳过），真实模型摘要调用 24 次均返回；全程 worker 日志无 ERROR/Traceback。观测到本次副本中 `synapses.vector_unavailable=true`、新突触 0 对（向量中心缺失路径），属既有网络构建降级路径。

## 边界

- VM 未复制 reranker 模型目录，召回日志按既有降级使用 `lexical_vector`；不影响一致性判定、取代持久化与日任务结论。
- 宿主生产 9001/8613 进程未重启、未部署本轮改动；VM 为一次性隔离副本，实测后停止并清理。
