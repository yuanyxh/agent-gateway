# 生产记忆体根因治理与恢复实施计划

**目标：** 查清并闭环 notes git 提交链、冷层来源路径、anchors 混维、12-25 神经元收缩/停更、consolidation 与 IPC 抖动、expand 延迟六条根因链，恢复日维护与检索性能。

**背景：** 2027-01-02 五维只读诊断发现冷层 1971 条 `source_file` 全失效、anchors 265 条混维、neurons 停更且 573 分量、`expand` p50 由 596ms 升至 3065ms、consolidation 60 error/7 ok；六路并行只读排查已定位全部直接触发链与本轮回归。

**架构：** 先恢复数据面一致性（git 链、冷层路径、锚点维度），再修维护进程事件循环与预算（非抢占长任务 + 看门狗容错），随后恢复神经元分组与连通性，最后做 expand 埋点 A/B 与索引/查询裁剪。全程先在副本演练、备份后写生产。

**技术栈：** Python 3.12、agent-gateway 四角色（gateway-edge / memory-worker / scheduler-worker / token-proxy）、Qdrant local（`knowledge_base_jinazh768`）、SQLite WAL（`memory_graph.sqlite` v14、`memory_sync.sqlite`）、Utility.app Swift 健康看门狗。

**计划状态：** 待批准

**依据：** 五维诊断记忆 `0a121729-4472-4f94-92c8-7c004aee11fc`；六路只读根因报告（2027-01-02）；`CLAUDE.md` 常驻约束 3/5/6/15/16/17；`docs/zh/architecture.md`、`docs/zh/contracts.md`；`.agent/plans/2027-01-02-projection-scan-prune-perf.md`。

## 非目标

- 不在本计划内执行提交、推送、生产部署或生产写操作（用户 /goal 未授权；每次写前单独确认）。
- 不重写 notes 仓 git 历史，不删除 `.bak-*` 迁移快照（项目规则：删除改移废纸篓；历史重写须用户授权）。
- 不把 `fact_embeddings` 铺到全部 56160 条 fact 边（代码证明 `select_relevant` 只消费 `anchor_worthy=1` 的 416 条，现覆盖 416/416）。
- 不改 12-25 之前的历史神经元/边，不补造历史 weekly 神经元数据。

## 全局约束

- 所有生产写前执行 `VACUUM INTO` 一致性备份（Qdrant 停服后整目录复制，禁止运行期 `cp` SQLite、禁止手动 `VACUUM` Qdrant 存储）。
- 一律使用绝对路径；私有路径由 `agent-gateway.yaml` 的 `notes_dir` 与 `~/` 展开，不硬编码个人目录。
- 逻辑改动同步 `docs/zh/`、`docs/en/` 与 `contracts/*.json`；面向人文档遵守 DOC-20（不暴露内部表/列/字段）。
- 不变量与依赖方向 `core/ ← services/* ← services/mcp/` 由 `tests/test_architecture.py` 守卫；配置键变更走 `core/config_defaults.py` + `core/config_schema.py`。
- 删除一律先移动到废纸篓；回滚以备份文件替换或外科式 `UPDATE` 还原，不写「恢复原状」。
- 每次写操作后跑只读一致性与门禁验证，退出码与证据级别如实记录。

## 复杂度追踪

| 违反项 | 为什么必须 | 更简单方案为何不行 |
|---|---|---|
| `CLAUDE.md` 16：逻辑改动同步中英文档与契约 | 新增一致性限流/预算与维护游标配置会改配置键和观测事件 | 仅改代码会导致 `check-contracts` 与 `check-docs.py` 失败 |
| `privacy.md`：计划不得硬编码个人目录 | 计划文件在 git 跟踪目录内 | 写死主目录会把个人路径带入提交历史 |

## 假设

- 假设生产运行实例仍以 `personal:<user_id>` 作为个人 scope、`net:personal:<user_id>` 作为默认网络；若已切到 `tenant:local`，T6 需先核对 `networks` 表与 `memory_nodes.owner_scope_id` 再决定映射方向。
- 假设 notes 仓无远端（`git remote -v` 为空）；若已添加远端，T1 的推送步骤需用户单独确认目标。
- 假设 01-02 17:00 后 `summarize` 仍出现 `AGGREGATE_JSON` 超时；若已自行恢复，T1 的 LLM 超时治理降为观察项。

## 取舍

| 决策 | 代价 | 什么证据会让我改主意 |
|---|---|---|
| 跟踪 `wiki/`，忽略 `.wiki-cache/` | 放弃 12.6 MB 编译缓存的版本化；每次全量编译会改脏工作区但已忽略 | 若出现无法从 `wiki/` 重建的缓存字段，则改为跟踪缓存 |
| 冷层只回填 `source_file` 不改 point UUID | 保留历史 ID；若旧 `cold_sync` 重放会以新 UUID 建重复点 | 出现重复点时需在业务层解耦 `source_file` 与确定性 ID |
| 849 条冷层 stale 与 50 条 wiki claims stale 均保留 | 不清理历史失效标记；50 条 Review 溯源缺口仍存在 | 若用户要求补齐 13 份 Review 溯源，则单独纳入 git 并重跑 reconcile |
| 一致性检查限流而非完全关闭 | 保留矛盾判定能力；后台判定频率下降 | A/B 显示限流后 `expand` 无改善时，改为定时低频批量模式 |
| 先修事件循环同步写 + 预算可执行，再看是否需要独立 maintenance-worker | 短期不新增进程与内存开销；若 400s 长任务仍拖垮 `/health`，需追加进程隔离 | 观测窗内看门狗误杀归零则不新增进程 |
| 不铺开 fact 嵌入全量 | 放弃 44473 条 `anchor_worthy=0` 边的向量；若未来扩大 `anchor_worthy` 口径则需 136 MB / 58 分钟回填 | `select_relevant` 开始消费 `anchor_worthy=0` 边 |

## 交付分档

| 阶段 | 范围 | 交付标准 |
|---|---|---|
| MVP | T1–T3、T4、T6 | 数据面路径/维度/版本一致，maintenance 预算可执行，神经元分组恢复消费新 episode |
| 完整版 | T1–T10 | 看门狗误杀与 recall 30s 超时归零，连通性改善，expand 有细分埋点与 A/B 结论 |
| 增强 | T11（可选） | 独立 maintenance-worker 进程隔离；仅在 MVP+完整版观测后仍抖动时启用 |

## 存储与迁移

| 场景 | 行为 |
|---|---|
| 首次运行（无数据文件） | 不涉及新增库；备份目录带 UTC+8 时间戳 |
| 有旧格式数据 | 冷层 1971 条 `source_file` 按 T0/T1/T2 三级映射更新 1868 条；3 条 anchors 384→768 维；`daily-state.json` 兼容现有 `cursor="6"`、`version=4` |
| 数据文件解码失败 | 备份后以 `PRAGMA integrity_check` / Qdrant snapshot 恢复，损坏文件改名为 `.corrupt-<timestamp>` 并记日志 |
| 旧版本程序写回 | `refresh_anchor_embedding` 增维度断言，拒绝写混维；`migrate_network` 严禁以 `personal:<user_id>` 上下文产生 `personal:<user_id>:ep_*` 重复前缀；回填后不重放旧 `cold_sync` 队列 |
| 旧版本读到新数据 | 新 `source_file` 为绝对路径，旧消费方按 `os.path.isabs` 直接可读；768 维锚点旧版 `_fuzzy_matches` 模型/维度过滤均通过；`daily-state.json` 新游标字段旧版忽略并可续跑 |

## 性能与资源预算

| 项 | 上限 | 超限行为与续跑 | 验收基线 |
|---|---|---|---|
| `cluster_compress` 单批 | 20 cluster / 120s | 批次边界停批，写 `next_cursor` 与 `budget_exceeded`；下轮 daily 从 `cursor` 续跑，直到 `status=ok` | 4/4 次 `budget_exceeded` → 0 |
| daily 维护总预算 | 300s（IPC `LONG_TIMEOUT_S=600`） | 阶段边界截断并置 `truncated=true`；`daily-state.json` 留存 cursor，下轮续跑 | 401s / 356s → ≤300s |
| 维护 phase 同步写 | 每 cluster 一次 `asyncio.to_thread` 让出 | 单 cluster >15s 记 WARNING 并停止下一批；返回部分结果 + 游标并记 `truncated` | `/health` 探针 1.2s 不超时 |
| 看门狗容错 | 连续 3→5 次失败（~10s） | 第 5 次 SIGTERM，1s 后 SIGKILL；重启后 `daily-state.json` 续跑 | 54 个强杀窗口 → 0 误杀 |
| 后台一致性并发 | 5→2 worker，队列 1000，去抖按 memory_id | 队列满关闭协程并告警；写入突发延迟合并，不丢已落库记忆 | 判定 LLM 日均并发 2.1–3.25 → ≤1 |
| 一致性候选与超时 | candidateMax 200→50，单批 30→60s，总预算 120s | 预算前移，超截止停止取候选与写回；记 `truncated` 与 `budget_exceeded` | `judged=0` 事件 5 次 → 0 |
| 关联展开只读连接 | 每次 recall ≤1 次写连接（仅 `buffer.writeback`） | 写锁等待 >2s 放弃写回并记 WARNING；下次 recall 补写，不阻塞检索 | `database is locked` → 0 |
| `score_members` 规模 | 激活神经元 ≤30，Qdrant retrieve ≤2 批 | 超出按分数截断并标 `truncated`；每轮 recall 重新计算，无状态续跑 | `expand_breakdown.associated` p50 2.9–5.4s → ≤1s |
| `migrate_network` 分页 | 500 节点/批，单轮 ≤10 批（5000 节点） | 到批数上限返回 `next_cursor`；下轮 daily 续跑直至覆盖 11384 active 节点 | 12-25 后新增 691 节点被消费 |
| 孤立补边 | 200 神经元/轮，最多 4 轮（≤800） | 单轮 >180s 停批，保留已写边；下轮按 `oldest` 续跑，幂等 `ON CONFLICT` | 孤立 566 → ≤100 |

## 文件结构

| 文件 | 动作 | 职责 |
|---|---|---|
| `<notes_dir>/.gitignore` | 修改 | 追加 `.wiki-cache/`、补 `.bak-*` 末尾换行 |
| `src/agent_gateway/services/summarize/aggregate.py` | 修改 | 首轮批次失败降级为更小批次，避免 `AGGREGATE_JSON` 中断自动提交链 |
| `src/agent_gateway/services/memory/anchor_embeddings.py` | 修改 | `_refresh_anchor_embedding` 增加维度断言，防混维复发 |
| `src/agent_gateway/services/maintenance/runner.py` | 修改 | 协作式预算检查与游标续跑 |
| `src/agent_gateway/services/maintenance/registry.py` | 修改 | `cluster_compress` 20 cluster/批与预算对齐 |
| `src/agent_gateway/services/memory/consolidate.py` | 修改 | `compress_clusters` 同步写移出事件循环、单 cluster 超时 |
| `src/agent_gateway/services/maintenance/adapters/daily.py` | 修改 | `migrate_network` 游标分页与正确 scope 上下文 |
| `src/agent_gateway/services/memory/hot.py` | 修改 | 一致性并发 5→2、按 memory_id 去抖、候选 50、单批 60s、预算前移 |
| `src/agent_gateway/services/memory/network.py` | 修改 | `neuron_of_many` 合并 N+1，读路径传 `readonly=True` |
| `src/agent_gateway/services/memory/buffer.py` | 修改 | `read` 传 `readonly=True`，`writeback` 保留写连接并加超时 |
| `src/agent_gateway/services/memory/graph_index.py` | 修改 | 重建锁 + TTL 30→120s |
| `src/agent_gateway/services/retrieval/arms/associative.py` | 修改 | 内部 10 段计时、激活上限 30、两阶段 Qdrant retrieve |
| `src/agent_gateway/services/retrieval/arms/recall.py` | 修改 | `expand_breakdown.associated_detail` 透传 |
| `Sources/MCP/PythonDaemon.swift` | 修改 | 看门狗连续失败阈值 3→5（需 utility 仓授权） |
| `core/config_defaults.py`、`core/config_schema.py`、`contracts/*.json`、`docs/{zh,en}/` | 修改 | 新预算/限流配置键与观测契约、双语文档同步 |
| `tests/` 对应测试文件 | 修改/新建 | 各任务回归测试 |

## 依赖图

```mermaid
flowchart TD
    T1[T1 notes git 与 AGGREGATE_JSON] --> T2[T2 冷层 source_file 回填]
    T2 --> T3[T3 anchors 3 条重算与维度断言]
    T3 --> CP1[检查点 A 数据面一致]
    T4[T4 compress_clusters 线程化与预算可执行] --> T5[T5 看门狗容错与 IPC 解耦]
    CP1 --> T4
    T5 --> CP2[检查点 B 维护闭环]
    CP2 --> T6[T6 神经元分组 scope 与分页恢复]
    T6 --> T7[T7 孤立补边与小分量桥接]
    T7 --> T8[T8 fact 嵌入增量维护]
    T8 --> CP3[检查点 C 图结构恢复]
    CP3 --> T9[T9 关联臂细分埋点与固定 fixture A/B]
    T9 --> T10[T10 一致性限流与关联路径裁剪]
    T10 --> CP4[检查点 D 延迟达标]
    CP4 --> T11[T11 可选 maintenance-worker 进程隔离]
```

## 改动后架构图

```mermaid
flowchart TD
    subgraph Online["在线检索路径（gateway-edge）"]
        Recall["recall / expand_episodes"] --> Expand["_EXPAND_POOL 4 线程"]
        Expand --> Assoc["associative_expand（10 段计时）"]
        Assoc -->|"只读连接"| GraphRO["memory_graph.sqlite WAL"]
        Assoc -->|"≤2 批 retrieve"| Cold["Qdrant knowledge_base + mem0"]
        Assoc -->|"唯一写连接"| Buf["activation_buffer.writeback"]
    end

    subgraph Offline["后台维护路径（memory-worker）"]
        Sched["scheduler-worker"] -->|"IPC 30s/600s"| Ipc["IpcServer"]
        Ipc --> Daily["maintenance.runner 游标+预算"]
        Daily --> Compress["compress_clusters 20/批"]
        Compress -->|"asyncio.to_thread"| Cpu["同步 SQLite/embedding 写"]
        Daily --> Migrate["migrate_network 500/批 personal scope"]
        Daily --> Orphans["_sweep_orphans / bridge_components"]
        Ipc --> Health["/health 存活探针 <50ms"]
    end

    subgraph Background["后台一致性（memory-worker）"]
        Remember["remember / remember_batch"] --> Queue["_contradiction_queue 1000 去抖"]
        Queue --> Workers["_contradiction_worker ≤2"]
        Workers -->|"候选 50 / 单批 60s / 总 120s"| Judge["LLM 判定 + 写回"]
    end

    Watchdog["Utility.app 看门狗 连续 5 次失败"] -->|"只判存活"| Health
    Health -.->|"就绪快照独立，不触发强杀"| GraphRO
    Judge -.->|"限流后竞争面缩窄"| Cold
    Migrate --> GraphRO
    Orphans --> GraphRO
```

## 任务

### 任务 1：notes git 提交链与聚合超时闭环

**文件**

- 修改：`<notes_dir>/.gitignore`
- 修改：`src/agent_gateway/services/summarize/aggregate.py:23-59,113-119`
- 测试：`tests/test_summarize_aggregate.py`（按现有命名核对）

**接口**

- 消费：`_run_aggregate_v2(memories)`、`git_commit(notes_dir, message)`、`write_error_log(code="AGGREGATE_JSON")`
- 产出：首轮失败降级后 `_run_aggregate_v2` 返回非空分组；`.gitignore` 忽略 `.wiki-cache/`

**验收**

- [ ] `git check-ignore -v .wiki-cache/claims.jsonl` 命中新增规则，`wiki/MEMORY.md` 不被忽略
- [ ] 首轮聚合超时时自动拆半重试，`AGGREGATE_JSON` 不再阻断 `sediment.py:181 git_commit`
- [ ] 13 份 `Review/` 未追踪来源纳入 git，`claims.jsonl` 50 条 stale 可经 reconcile 消除（若用户选择补齐）

**验证**

- 命令：`cd ~/Documents/selfdata/projects/agent-gateway && .venv/bin/python -m pytest tests/test_summarize_aggregate.py -q`
- 命令：`cd <notes_dir> && git status --short | awk '{print $1}' | sort | uniq -c`（提交后期望 `0 ?? / 0 D / 0 M`）

**依赖 / 规模**：无 / M

- [ ] 步骤 1：确认 797 D 与 `wiki/` 796 页 + `wiki/Rules` 14 文件的对应关系，核对 `MCP/Skills` 7 删除文件去向
- [ ] 步骤 2：修改 `.gitignore` 提交忽略规则，再单独提交迁移（需用户明确授权）
- [ ] 步骤 3：写首轮降级失败测试，跑 pytest 确认失败
- [ ] 步骤 4：实现聚合批次降级，重跑 pytest 通过
- [ ] 步骤 5：次日 17:00 后复查 `<notes_dir>/pipeline_error_log.jsonl` 无新增 `AGGREGATE_JSON`

### 任务 2：冷层 1971 条 source_file 路径回填

**文件**

- 修改：Qdrant collection `knowledge_base_jinazh768` payload（通过 `QdrantClient.set_payload`）
- 新建：隔离回填脚本与只读报告（脚本放 `scripts/`，报告放 `.agent/plans/.../evidence/`）

**接口**

- 消费：`migration-report.json` 的 `items[].rel_path → target_path`、`migrate_extracts._page_for` 的 sha256[:12] 规则
- 产出：每 point 的新 `source_file = <notes_dir>/wiki/syntheses/<slug>-<digest>.md`

**验收**

- [ ] T0 精确 1861 + T1 大小写归一 1 + T2 slug 唯一回退 6 = 1868 条回填成功，T3 测试临时路径 1 条默认跳过，T4 无对应 102 条单列报告
- [ ] `alive_source` 由 0 升到 1868，`total=1971` 与 `stale=849` 不变，向量与 `source_memory_ids` 字节不变
- [ ] 幂等键 `(scope_id, old_source_file, sha1(content))` 重跑更新数为 0

**验证**

- 命令：只读统计脚本（见「验证命令」节）回填前后对比，期望 `total 1971 / stale 849 / alive_source 1868`
- 命令：`sqlite3 -readonly .../knowledge_base_jinazh768/storage.sqlite "PRAGMA integrity_check;"` → `ok`

**依赖 / 规模**：T1 / M

- [ ] 步骤 1：停 Qdrant，整目录复制 collection 到带时间戳备份目录
- [ ] 步骤 2：副本演练 T0/T1/T2 映射与幂等键，输出逐条报告
- [ ] 步骤 3：`QdrantClient.set_payload` 按 100 点/批合并写 `source_file`，不重放旧 `cold_sync`
- [ ] 步骤 4：重跑只读统计验证幂等与向量不变

### 任务 3：anchors 3 条 384 维重算与维度断言

**文件**

- 修改：`src/agent_gateway/services/memory/anchor_embeddings.py:119-160`
- 测试：`tests/test_anchor_embedding.py:117-141`

**接口**

- 消费：`refresh_anchor_embedding(entity_id, db_path)`、`StorageLayout.from_config(...).embedder_dims`
- 产出：3 条指定 `entity_id` 的 `embedding` 为 3072B（768 维 float32），`embedding_model='jinaai/jina-embeddings-v2-base-zh'`

**验收**

- [ ] `SELECT length(embedding), embedding_model, count(*) FROM anchors GROUP BY 1,2` 仅剩 1 行 `3072|jinaai/jina-embeddings-v2-base-zh|265`
- [ ] 3 条 `status='merged'` 与 `metadata.merged_into` 保持不变，其余 262 条字节不变
- [ ] `_refresh_anchor_embedding` 维度不符时拒绝写库并记 WARNING 的回归测试通过

**验证**

- 命令：`cd ~/Documents/selfdata/projects/agent-gateway && .venv/bin/python -m pytest tests/test_anchor_embedding.py -q`
- 命令：`sqlite3 -readonly ~/.config/utility/memory_graph.sqlite "PRAGMA integrity_check;"` → `ok`

**依赖 / 规模**：T2 / S

- [ ] 步骤 1：`VACUUM INTO` 备份并记录 3 条原始 BLOB 哈希
- [ ] 步骤 2：在库副本上调用 `refresh_anchor_embedding` 演练，断言 3 条变 3072B、262 条未变
- [ ] 步骤 3：显式 `EMBEDDER_MODEL=jinaai/jina-embeddings-v2-base-zh` 对生产执行 3 条定点更新
- [ ] 步骤 4：加维度断言与回归测试；禁用 `--force` 全量回填

### 任务 4：compress_clusters 线程化与维护预算可执行

**文件**

- 修改：`src/agent_gateway/services/memory/consolidate.py:445-524,800-811`
- 修改：`src/agent_gateway/services/maintenance/runner.py:180-248`
- 修改：`src/agent_gateway/services/maintenance/registry.py:24-32,73-80`
- 测试：`tests/test_maintenance_protocol.py`、`tests/test_maintenance_state_budget.py`、`tests/test_memory_consolidate.py`

**接口**

- 消费：`PhaseSpec.budget_seconds`、`daily-state.json` 的 `cursor/version`、`llm_client.achat(..., retry=BACKGROUND_RETRY)`
- 产出：每 20 cluster 一批返回 `next_cursor`；预算点协作式停止并置 `truncated=true` / `budget_exceeded`

**验收**

- [ ] `compress_clusters` 内 `_cluster_scope`/`_uncovered_members`/`_write_memory`/`graph.add_edges` 全部在 `asyncio.to_thread` 执行
- [ ] 300s 预算内不再出现 392s 单 phase 与 `truncated at cursor 6`；`daily-state.json` 收敛到 `status=ok`
- [ ] `pytest -q tests/test_maintenance_protocol.py tests/test_maintenance_state_budget.py tests/test_memory_consolidate.py` 全绿

**验证**

- 命令：`cd ~/Documents/selfdata/projects/agent-gateway && .venv/bin/python -m pytest tests/test_maintenance_protocol.py tests/test_maintenance_state_budget.py tests/test_memory_consolidate.py -q`
- 命令：部署观测窗内 `tail -20 ~/.cache/utility/maintenance-memory-worker-local.log` 无 `budget_exceeded`

**依赖 / 规模**：T3 / L

- [ ] 步骤 1：写预算抢占与线程化失败测试，跑 pytest 确认失败
- [ ] 步骤 2：把同步写包装进 `asyncio.to_thread`，保持短事务边界与 `busy_timeout`
- [ ] 步骤 3：`runner.py` 每 cluster/批检查截止时间，超预算写 `next_cursor` 与 `truncated`
- [ ] 步骤 4：`registry.py` 调整 `cluster_compress` 批大小与预算值，使其与 `LONG_TIMEOUT_S=600` 对齐
- [ ] 步骤 5：全量门禁后单独部署，观测一个完整日维护周期

### 任务 5：看门狗容错与 IPC 健康探针解耦

**文件**

- 修改：`Sources/MCP/PythonDaemon.swift:3-28,625-715`（utility 仓）
- 修改：`src/agent_gateway/services/rest/routes.py:496-580`
- 测试：utility Swift 单测 + `tests/test_ipc_health.py`

**接口**

- 消费：`service.health` 快照、`HEALTH_PROBE_BUDGET_S=1.2`、`HealthWatch.recordFailure()`
- 产出：存活探针 `<50ms` 仅验证事件循环响应；就绪探针独立，不参与看门狗强杀判定

**验收**

- [ ] 连续 4 次探针超时不重启，第 5 次触发 SIGTERM + 1s SIGKILL
- [ ] `worker disconnected`（既有 73 次）与 `request cancelled`（既有 11 次）在观测窗内不再由 `/health degraded` 触发
- [ ] `ipc request timed out: tool.recall` 在维护窗口内归零

**验证**

- 命令：`cd ~/Documents/selfdata/projects/utility && swift build && ./scripts/run-tests.sh`
- 命令：注入 4 次探针超时沙箱验证不重启，5 次触发重启

**依赖 / 规模**：T4 / M

- [ ] 步骤 1：拆分 `/health` 存活与就绪路径，看门狗只判存活
- [ ] 步骤 2：Swift 阈值 3→5，补沙箱注入测试
- [ ] 步骤 3：独立观测窗核对看门狗事件与 recall 30s 超时

### 任务 6：神经元分组 scope 与分页恢复

**文件**

- 修改：`src/agent_gateway/services/maintenance/adapters/daily.py:60-69`
- 修改：`src/agent_gateway/services/memory/network_build.py:275-341,142-154`
- 测试：`tests/test_memory_network_migrate.py`、`tests/test_multitenant_scope_matrix.py`

**接口**

- 消费：`memory_nodes.owner_scope_id` / `visibility_scope_id`、`TenantContext`、`migrate_network(apply=True, limit=500, cursor=...)`
- 产出：daily `phase_synapse_build` 以 `personal:<user_id>` 上下文消费 11384 active 节点并返回 `next_cursor`

**验收**

- [ ] `synapse_build.migrated` 不再全 0，12-25 后新增 691 个带 `episode_id` 的 active 节点被消费
- [ ] 不产生 `personal:<user_id>:ep_*` 重复前缀神经元，`COUNT(DISTINCT neurons.updated_at)` 不再冻结在 12-25
- [ ] `pytest -q tests/test_memory_network_migrate.py tests/test_multitenant_scope_matrix.py` 全绿

**验证**

- 命令：`cd ~/Documents/selfdata/projects/agent-gateway && .venv/bin/python -m pytest tests/test_memory_network_migrate.py tests/test_multitenant_scope_matrix.py -q`
- 命令：`sqlite3 -readonly ~/.config/utility/memory_graph.sqlite "SELECT max(created_at), count(*) FROM neurons WHERE created_at > '2026-12-25T14:18:43';"`（期望 >0）

**依赖 / 规模**：T5 / M

- [ ] 步骤 1：`VACUUM INTO` 备份；核对 `networks` 表与 `owner_scope_id` 映射方向
- [ ] 步骤 2：把 daily 的 `tenant:local` 上下文改为与 `memory_nodes` 一致的个人 scope，并传 `limit=500` + 游标
- [ ] 步骤 3：在库副本演练 10 批，断言无重复前缀、无神经元删除
- [ ] 步骤 4：生产观测一个日维护周期，确认 `phase_synapse_build` 与 `reconcile_network` 行为

### 任务 7：孤立神经元补边与小分量桥接

**文件**

- 修改：复用 `src/agent_gateway/services/memory/consolidate.py:846-893`、`network_build.py:1475-1584`，配置 `orphanSweep: 200`、`orphanLlmPairs: 40`
- 测试：`tests/test_orphan_sweep.py`、`tests/test_bridge_components.py`

**接口**

- 消费：`orphan_neurons(limit=200, member_max=1, order='oldest')`、`write_synapses`、`bridge_components` + `write_bridges`
- 产出：带 `metadata.run` 标记的补边记录，支持按标记回滚

**验收**

- [ ] 孤立神经元由 566 降到 ≤100，573 个连通分量显著收敛，最大分量占比 ≥89%
- [ ] 不调用 `reconcile_network` 作为补边手段；补边幂等（`ON CONFLICT` 只重激活 archived）
- [ ] 图库 `PRAGMA integrity_check` 为 `ok`，悬空边为 0

**验证**

- 命令：`cd ~/Documents/selfdata/projects/agent-gateway && .venv/bin/python scripts/memory_brain_eval.py --db ~/.config/utility/memory_graph.sqlite`（按脚本实际参数核对）
- 命令：只读连通分量统计脚本对比前后

**依赖 / 规模**：T6 / M

- [ ] 步骤 1：备份并记录基线拓扑（566 孤立、572 分量、最大 4883）
- [ ] 步骤 2：按 200/轮跑 `_sweep_orphans`（最多 4 轮，单轮 >180s 停批并续跑）
- [ ] 步骤 3：用已存 768 维 centroid 跑 `bridge_components`（无 LLM）
- [ ] 步骤 4：复测拓扑与 recall gold 集，确认虚假联想未升

### 任务 8：fact 嵌入增量维护

**文件**

- 修改：复用 `scripts/backfill_fact_embeddings.py` 与 `fact_relevance.py:595-688`
- 测试：`tests/test_fact_relevance.py`

**接口**

- 消费：`memory_edges WHERE type='fact' AND valid_to IS NULL AND anchor_worthy=1`
- 产出：`fact_embeddings` 覆盖全部 eligible 边（现 416/416）

**验收**

- [ ] `backfill_fact_embeddings.py --apply` dry-run `pending=0`；新晋 `anchor_worthy=1` 的边在日维护中自动补齐
- [ ] 5 条失效残留向量不参与 `select_relevant`，单列清理报告

**验证**

- 命令：`cd ~/Documents/selfdata/projects/agent-gateway && .venv/bin/python scripts/backfill_fact_embeddings.py`（默认 dry-run）
- 命令：只读 SQL 统计 eligible 边与 `fact_embeddings` 交集

**依赖 / 规模**：T7 / S

- [ ] 步骤 1：只读核对 eligible 416 与`fact_embeddings` 交集、5 条残留
- [ ] 步骤 2：把增量回填接入日维护或定期脚本，按 `text_hash` 幂等
- [ ] 步骤 3：明确不做 56160 全量铺开的理由（代码证明 + 代价 171MB/73min）

### 任务 9：关联臂细分埋点与固定 fixture A/B

**文件**

- 修改：`src/agent_gateway/services/retrieval/arms/associative.py:368-441`、`recall.py:1027-1113`
- 测试：`tests/test_associative_recall.py`、`tests/test_recall_latency.py`

**接口**

- 消费：`_timed_expand(name, timings, func, *args, **kwargs)`
- 产出：`expand_breakdown.associated_detail` 含 `embed/hard_seeds/soft_seeds/buffer_read/spread/attractor/buffer_writeback/members_query/qdrant_retrieve/activations/score`

**验收**

- [ ] 2027-01-02 的 21 条 `expand_breakdown` 查询作为串行 fixture，输出优化前后 p50/p90 与命中集合
- [ ] 细分计时能把 ~2–3s 归因到具体子步骤，且与 `associated` 总耗时误差 <5%

**验证**

- 命令：`cd ~/Documents/selfdata/projects/agent-gateway && .venv/bin/python -m pytest tests/test_associative_recall.py tests/test_recall_latency.py -q`
- 命令：`PYTHONPATH=src python scripts/eval_retrieval.py --gold tests/eval/datasets/annotation_round1.jsonl --endpoint http://127.0.0.1:9001/mcp --tool recall --limit 10`

**依赖 / 规模**：T8 / S

- [ ] 步骤 1：在 `associative_expand` 内分阶段计时并透传 trace
- [ ] 步骤 2：抽取 21 条固定查询 fixture（含原始 `scope_id`），串行跑基线
- [ ] 步骤 3：保存基线数据供 T10 A/B 对比

### 任务 10：一致性限流与关联路径裁剪

**文件**

- 修改：`src/agent_gateway/services/memory/hot.py:107-108,2042,2511-2667,2695-2712`
- 修改：`src/agent_gateway/services/memory/network.py:590,623,959`、`buffer.py:132-158`、`graph_index.py:230-260`、`attractor.py:57`
- 修改：`core/config_defaults.py`、`core/config_schema.py`、`contracts/*.json`、`docs/{zh,en}/`
- 测试：`tests/test_memory_consistency.py`、`tests/test_associative_recall.py`

**接口**

- 消费：`spawn_contradiction_check(coro)`、`_MAX_CONTRADICTION_TASKS`、`CONSISTENCY_TOTAL_BUDGET_S`、`CONSISTENCY_BATCH_TIMEOUT_S`
- 产出：一致性并发 ≤2、候选 50、单批 60s；关联路径仅 `buffer.writeback` 使用写连接

**验收**

- [ ] 同一批 21 条查询串行复测 `expand_breakdown.associated` p50 ≤1s（基线低并发 2918ms / 全量 5425ms）
- [ ] `judged=0` 一致性事件归零、`database is locked` 归零，gold 集 Recall@5 不劣化
- [ ] `check-contracts`、`check-config-schema`、`check_docs.py`、`check-overfitting.py` 全绿

**验证**

- 命令：`cd ~/Documents/selfdata/projects/agent-gateway && .venv/bin/python -m pytest tests/test_memory_consistency.py tests/test_associative_recall.py -q`
- 命令：`agent-gateway --check-contracts && agent-gateway --check-config-schema && python scripts/check_docs.py && python scripts/check-overfitting.py`

**依赖 / 规模**：T9 / L

- [ ] 步骤 1：一致性并发 5→2、按 memory_id 去抖、候选 200→50、单批 30→60s、预算检查前移
- [ ] 步骤 2：A/B 复测确认因果后，关联路径读连接全部传 `readonly=True`
- [ ] 步骤 3：`graph_index` 加重建锁、TTL 30→120s，消除 4 线程惊群
- [ ] 步骤 4：`score_members` 激活上限 200→30、两阶段 Qdrant retrieve、`neuron_of_many` 合并 N+1
- [ ] 步骤 5：跑全量门禁与同批查询复测，同步中英文档与契约

### 任务 11（增强，可选）：独立 maintenance-worker 进程隔离

**文件**

- 修改：`src/agent_gateway/services/scheduler/jobs.py:62-67`、`services/memory/worker_rpc.py:376-392`、`cli/minod.py`
- 测试：`tests/test_scheduler_regression.py`

**接口**

- 消费：四角色启动清单与 `runtime/*.json` 状态文件
- 产出：`maintenance.*` 由独立进程执行，与 online recall / health 不共享事件循环

**验收**

- [ ] 模拟 400s consolidation 期间 `/health` 持续 200 ok、recall 无 30s 超时
- [ ] 四角色启动/停止/重启幂等，无共享资源残留

**验证**

- 命令：`cd ~/Documents/selfdata/projects/agent-gateway && .venv/bin/python -m pytest tests/test_scheduler_regression.py -q`

**依赖 / 规模**：T10 / L

- [ ] 步骤 1：仅当 T4+T5 观测窗内仍出现看门狗误杀时启动本任务
- [ ] 步骤 2：新增进程编排与角色状态文件，同步 utility 宿主清单
- [ ] 步骤 3：VM 沙箱长任务注入验证后部署

## 检查点

### 检查点 A（T1–T3）

- [ ] notes 工作树 `0 ?? / 0 D / 0 M`，`.wiki-cache/` 已忽略，`AGGREGATE_JSON` 不再阻断提交
- [ ] 冷层 `alive_source=1868`、`total=1971`、`stale=849`；anchors 仅 3072B jina 265 条

### 检查点 B（T4–T5）

- [ ] 一个完整日维护周期 `status=ok`、无 `budget_exceeded`；看门狗误杀与 recall 30s 超时归零

### 检查点 C（T6–T8）

- [ ] 12-25 后出现新 `neurons.created_at`，孤立 ≤100，eligible fact 嵌入 100%

### 检查点 D（T9–T10）

- [ ] 细分埋点落 trace；同批 21 条查询 associated p50 ≤1s，gold 集精度不劣化，全门禁 rc=0

## 未覆盖输入类

| 输入或条件 | 期望行为 | 对应测试任务 |
|---|---|---|
| 聚合首轮 LLM 读取超时（128s > 120s） | 拆小批次重试，不写 `AGGREGATE_JSON` 并继续后续自动提交 | T1 |
| 冷层 `source_file` 已迁移或非预期路径 | 跳过并记 `already_migrated`，绝不覆盖 | T2 |
| `refresh_anchor_embedding` 返回维度 ≠ 768 | 拒绝写库并记 WARNING | T3 |
| 维护 phase 超预算但正在执行 LLM | 当前 cluster 完成后在批边界停批，写游标与 `truncated` | T4 |
| 看门狗连续 4 次探针失败 | 不重启；第 5 次重启 | T5 |
| daily 以 `tenant:local` 上下文读 `personal:<user_id>` 节点 | 显式映射或报错，不静默空转 | T6 |
| `graph_index` 30s 边界 4 线程同时过期 | 一线程重建，其余复用旧索引 | T10 |

## 验证命令（统一只读口径）

```bash
# 冷层来源路径
python3 -c 'import pickle,io,sqlite3,os; P=os.path.expanduser("~/.config/utility/data/qdrant_data/collection/knowledge_base_jinazh768/storage.sqlite") if os.path.exists(os.path.expanduser("~/.config/utility/data/qdrant_data/collection/knowledge_base_jinazh768/storage.sqlite")) else os.path.expanduser("~/Documents/selfdata/database/qdrant_data/collection/knowledge_base_jinazh768/storage.sqlite"); c=sqlite3.connect("file:"+P+"?mode=ro",uri=True); U=type("U",(pickle.Unpickler,),{"find_class":lambda s,m,n: type("S",(),{})()}); rows=[U(io.BytesIO(b)).load().__dict__["__dict__"]["payload"] for (b,) in c.execute("select point from points")]; print("total",len(rows),"stale",sum(1 for r in rows if r.get("stale") is True),"alive_source",sum(1 for r in rows if os.path.isfile(str(r.get("source_file","")))))'

# 锚点维度与状态
sqlite3 -readonly ~/.config/utility/memory_graph.sqlite "SELECT length(embedding), embedding_model, count(*) FROM anchors GROUP BY 1,2; SELECT status, count(*) FROM anchors GROUP BY status; PRAGMA integrity_check;"

# 神经元与图连通
sqlite3 -readonly ~/.config/utility/memory_graph.sqlite "SELECT count(*), count(DISTINCT updated_at), max(created_at) FROM neurons; SELECT status, count(*) FROM synapses GROUP BY status;"

# 一致性/看门狗/IPC 事件
grep -c '\[memory\] consistency' ~/.cache/utility/server-memory-worker-local.log
grep -c 'Health watchdog declared process unhealthy' ~/.cache/utility/debug.log
grep -c 'ipc request timed out: tool.recall' ~/.cache/utility/server-gateway-edge-local.log*
grep -c 'database is locked' ~/.cache/utility/server-memory-worker-local.log*
```

## 风险与回滚

| 风险 | 影响 | 缓解 | 回滚 |
|---|---|---|---|
| `set_payload` 改 `source_file` 后旧 `cold_sync` 重放生成重复点 | 冷层点重复 | 回填后不重放旧队列；记录幂等键清单 | 从 collection 备份目录整体恢复（停 Qdrant 后替换目录） |
| `migrate_network` 以错误 scope 复发 `personal:<user_id>:ep_*` 重复神经元 | 神经元翻倍 | 副本演练 + 前缀断言门禁 | 用 `VACUUM INTO` 备份替换主库，原库移废纸篓 |
| `compress_clusters` 线程化加剧 SQLite 写锁 | 维护变慢 | 每线程独立连接 + 短事务 + `busy_timeout` | 恢复同步实现（git checkout 改动文件）并重跑门禁 |
| 扩大看门狗阈值后真实死锁恢复变慢 | 故障窗口 6s→10s | 存活探针仍 <50ms、第 5 次仍强杀 | 改回 `PythonDaemon.swift` 阈值 3 并重新打包 |
| 关联路径裁剪降低 Recall@5 | 召回质量下降 | T9 固定 fixture + gold 集 A/B | 逐项回退 `score_members` 上限/只读连接，重跑 A/B |
| notes 自动 `git add -A` 误提交 `.wiki-cache/` | 12.6 MB 编译缓存入库 | T1 先提交 `.gitignore` 忽略规则 | 新提交后用 `git revert` 撤销，不 rewrite 历史 |

## 开放问题

- 无。所有设计问题已在只读排查期解决；执行授权在下方批准记录逐项确认。

## 批准记录

- 状态：待批准
- 批准人：
- 批准时间：
- 执行前需分别确认的授权：T1 的 notes git 提交、T2/T3 的生产数据写、T4–T10 的代码改动与部署、T11 的新增进程。
