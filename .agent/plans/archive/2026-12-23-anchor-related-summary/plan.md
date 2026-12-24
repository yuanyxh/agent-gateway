# 锚点画像关联展开与摘要实施计划

**目标：** `anchor_get` 返回最多三跳的只读关联画像与缓存的 LLM 增量摘要，`anchor_list` 带摘要预览与生成状态，画像可读、结论可追溯 `edge_id`、刷新被触发且可观测。
**背景：** 2026-12-17 记忆事实迭代计划增强档剩余「跨锚点推理（补全画像能力）」与「锚点摘要（便于人工维护画像）」。当前 `anchor_profile` 只返回单锚点原始事实清单，`related` 仅有名称与谓词（`anchors.py:979-1028`），数百条碎片化事实难以人工阅读，也看不到关联锚点画像。
**架构：** 跨锚点只读关联展开在 `anchors.py` 内沿显式 fact 边做有界 BFS（最多 3 跳、仅经 active 锚点，无 LLM、不写库）；摘要由 `anchor_summary.py` 调用 `llm_client` 与双语 `anchor_summary` 提示词增量生成（delta 事实送 LLM 合并、失效要点本地清理，仅无旧摘要/旧摘要不可解析时全量），按 `facts_hash`/模型/提示词哈希缓存到 schema v10 `anchor_summaries` 表；刷新为触发式（写入侧事实变更入队 + 访问侧缺失/stale 兜底入队，后台单 worker 队列消费），并提供响应字段、结构化日志与状态 HTTP/CLI 观测。
**技术栈：** Python ≥3.12、SQLite WAL、mcp 2.3.0、现有 `llm_client` 与 `prompt_loader`；无新增第三方依赖。
**计划状态：** 已批准（用户 2026-12-23 确认「开始」）
**依据：** 用户 2026-12-23 两轮决策（第一轮：只读关联展开、LLM 离线摘要+缓存、`anchor_get`/`anchor_list` 暴露、不注入 recall、不做管理界面；第二轮：改为触发式刷新且写入触发 + 访问兜底、三跳关联、增量重算、摘要独立分组、增加可观测性）；`agent-gateway/.agent/plans/archive/2026-12-17-memory-fact-iteration/plan.md:68`；`anchors.py:878-1137,1430-1467`；`entities.py:41-49,598-744,1035-1057`；`anchor_rejudge.py:411-525`；`store.py:184-254,588-603`；`backup.py:93-103`；`contracts/prompts.json`、`contracts/tools.json`、`contracts/api.json`。

## 修订记录

| 版本 | 日期 | 修改人 | 内容 |
|---|---|---|---|
| v1 | 2026-12-23 | Agent | 初版（1 跳关联、全量分块摘要、consolidation 小时 tick 刷新、提示词归入 `memory_brain`） |
| v2 | 2026-12-23 | 用户决策 / Agent 落盘 | 刷新改为触发式（写入触发 + 访问兜底，移除 consolidation 小时 tick）；三跳关联；摘要增量重算；摘要独立分组 `memory_anchor`；增加可观测性（响应字段、结构化日志、状态 HTTP/CLI）；`anchor_get(refresh=true)` 改异步入队不阻塞 |

## 非目标

- 不回写或生成新的 `memory_edges` fact 边；跨锚点只做只读展开（用户 2026-12-23 选择）。
- 摘要不注入 `recall`，不改变 `recall_anchors`/`fact_relevance` 相关性链路（用户 2026-12-23 选择）。
- 不做锚点管理界面（用户 2026-12-23 确认不需要）。
- 摘要不做跨锚点 LLM 结论，只基于当前锚点 `anchor_worthy=1` 且有证据的事实。
- 不接入 `consolidation_scheduler` 小时 tick（用户 2026-12-23 改：触发式刷新）。
- 不新增 `memory.anchors.*` 配置键与 utility 设置项（本计划决定：沿用 `anchor_rejudge.py` 的模块常量模式；代价见取舍）。

## 全局约束

- LLM 调用只走 `agent_gateway.llm.client`（`is_configured`/`chat`），提示词只经 `prompt_loader.prompt("anchor_summary", anchor_name=..., existing_summary=..., facts_text=..., removed_edge_ids=...)`。
- 新提示词双语 `src/agent_gateway/prompts/{zh-Hans,en}/anchor_summary.md`，front-matter `name: anchor_summary`、`group: memory_anchor`、`placeholders: [anchor_name, existing_summary, facts_text, removed_edge_ids]`、`json_keys: [sections]`；`group: memory_anchor` 为独立分组，需更新 gateway prompts 契约 groups 与 utility `PromptCatalog.knownGroups`/分组标题 l10n；逐字节同步 utility `Sources/Gateway/prompts/`；提示词总数 24→25，同步文档中「24 个提示词」表述。
- schema 升 v10：`storage.MEMORY_SCHEMA_VERSION=10`、`storage.MEMORY_SCHEMA_MIGRATIONS` 加 version 10 条目（`backup: pre-v10`）、`backup.backup_before_upgrade` 循环扩为 `range(5, 11)`、`store.SCHEMA` 加 `anchor_summaries` 表；`contracts/*.json` 只经 `--export-contracts` 生成，不手改。
- 摘要只重述输入事实，每个要点必须引用至少一个输入 `edge_id`；增量返回的要点至少引用一个 delta `edge_id`；任一解析/校验失败整次不写库并保留旧摘要。
- 触发队列只在 MCP `serve` 进程内运行：`serve` 启动时拉起 worker、退出时取消；无事件循环的脚本/线程写入只记录通知日志，依赖 `facts_hash` 失效在下次访问或 CLI 兜底。
- 刷新失败只 warning + 行内退避（`attempts`/`next_retry_at`），不打断写入路径、MCP 工具响应与调度循环。
- 观测数据（响应字段、日志、状态接口）不得包含事实正文、来源记忆正文或用户查询原文。
- 代码注释、日志、内部错误消息、测试名用英文；提示词按语言目录；计划/文档用中文。
- 测试只用合成中性数据，禁止真实用户事实进入仓库；删除文件移入废纸篓。
- gateway 验证：`PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -t .`、`ruff check src tests scripts`、`ruff format --check src tests scripts`、`PYTHONPATH=src .venv/bin/agent-gateway --export-contracts`、`python3 scripts/check-prompts-contract.py`、`python3 scripts/check-overfitting.py`。
- utility 验证：`bash scripts/run-tests.sh`、`bash scripts/e2e-settings.sh`、`python3 scripts/check-contracts.py`、`python3 scripts/gen-l10n.py --check`。

## 复杂度追踪

无。

## 假设

- 假设 `prompt_loader.current_lang()`（`prompt_loader.py:100`）返回当前语言（`zh-Hans`/`en`），摘要行 `lang` 存该值；若不成立改用 `core.l10n.resolved_language()`。
- 假设 `llm_client.is_configured()`（`client.py:277`）可判 LLM 可用，`llm_client.chat` 同步调用与 `anchor_validation.py:193` 相同；后台 worker 用 `asyncio.to_thread` + `asyncio.Semaphore`；模型标识由新增公开函数 `llm_client.model_identity() -> str` 提供（无配置返回空串）。
- 假设 MCP `serve`（`server.py`）有明确启动/关闭生命周期可挂 worker 与取消任务，`api_memory_*` 路由可注册新只读端点。
- 假设所有锚点事实写入/失效最终经 `entities._refresh_changed_anchors`（`entities.py:41-49`）、`anchor_rejudge.apply_rejudge_outcomes/_apply_auto_outcomes`（`anchor_rejudge.py:411-488`）与 `anchors.promote_entity/auto_promote`；遗漏路径由访问侧 `facts_hash` 兜底。

## 取舍

| 决策 | 代价 | 什么证据会让我改主意 |
|---|---|---|
| 跨锚点有界 BFS 最多 3 跳、仅经 active 锚点、每跳 fanout 复用 `recall.maxRelated`、全局节点 ≤ 30、总事实 ≤ 60 | 3 跳组合受限时截断，需看 `remaining` | 真实使用常被截断且用户要求更大范围时，升为配置键并分页 |
| 摘要缓存放 schema v10 `anchor_summaries` 表（含 `facts_snapshot` 供增量 diff） | 需升 v10 迁移与 `pre-v10` 备份 | 迁移异常或需要独立文件导出时改为文件存储 |
| 增量重算：delta = 新增/文本变化 facts 送 LLM + 本地清理失效 edge_id；无旧摘要/旧快照/解析失败才全量 | 增量合并逻辑复杂，旧要点文本不被重写 | 增量摘要质量差或合并冲突多时改为全量重算或 LLM 重写全文 |
| 触发式刷新无定时兜底 | 写入时进程已退出或队列满被丢弃的刷新，要等下次访问/CLI | 观测显示大量长期 stale 时，加启动补刷或低频兜底任务 |
| 不新增配置键，用模块常量（`RELATED_MAX_HOPS=3`、`RELATED_MAX_NODES=30`、`RELATED_MAX_FACTS=60`、`RELATED_FACTS_PER_ANCHOR=10`、`SUMMARY_PROMPT_BUDGET=24000`、`REFRESH_QUEUE_MAX=64`、`REFRESH_CONCURRENCY=2`、退避 3600→86400s、`PREVIEW_MAX_CHARS=120`） | 调参需改代码发版 | 用户要求可调时升级为 gateway 原生 `memory.anchors.*` 键并同步契约 |
| 独立分组 `memory_anchor`（不并入 `memory_brain`） | 需同步 gateway prompts 契约 groups、utility knownGroups 与双语分组标题 | 用户要求改回或合并分组时调整 |
| `anchor_get(refresh=true)` 异步入队，不等待 LLM | 调用后不会立即拿到新摘要，需后续访问或查看 `generating` | 用户要求同步返回时改成请求内等待并受 `llm.timeout` 约束 |

## 交付分档

| 阶段 | 范围 | 交付标准 |
|---|---|---|
| MVP | T1-T4 | v10 迁移 + 3 跳关联展开 + 增量摘要核心与独立分组提示词 + `anchor_get` 返回 summary/related_profiles 与状态 |
| 完整版 | T5-T9 | `anchor_list` 预览、触发式后台 worker 与写入/访问触发、观测日志与状态接口、CLI 回填、gateway 契约文档、utility 同步与验证 |
| 增强 | 后续 | 超过 3 跳的可分页关联、摘要更多轮增量合并策略、摘要独立持久化导出 |

## 存储与迁移

| 场景 | 行为 |
|---|---|
| 首次运行（无数据文件） | `store.SCHEMA` 建 `anchor_summaries`，`PRAGMA user_version=10` |
| 有旧格式数据（v9 及以下） | `backup_before_upgrade` 先 `VACUUM INTO <stem>.pre-v10-<stamp>.sqlite`（同日一次），`executescript(SCHEMA)` 建新表，`PRAGMA user_version=10`；旧表与数据不变 |
| 数据文件解码失败 | `content` 或 `facts_snapshot` 解析失败只 warning 并视作无摘要/无旧快照，不删行；下次触发全量刷新覆盖 |
| 旧版本程序写回 | v9 程序看到 `version=10 > SCHEMA_VERSION=9` 不迁移，正常写 `memory_edges` 等旧表，不碰 `anchor_summaries`；已写摘要保留 |
| 旧版本读到新数据 | v9 程序忽略 `anchor_summaries`（无字段冲突、不破坏数据）；停 gateway 后用 `cp <db>.pre-v10-<stamp>.sqlite <db>` 回滚，摘要可再生 |

`anchor_summaries` DDL：

```sql
CREATE TABLE IF NOT EXISTS anchor_summaries (
  anchor_id TEXT NOT NULL,
  lang TEXT NOT NULL,
  content TEXT,
  facts_snapshot TEXT NOT NULL DEFAULT '[]',
  facts_hash TEXT NOT NULL DEFAULT '',
  model TEXT NOT NULL DEFAULT '',
  prompt_sha256 TEXT NOT NULL DEFAULT '',
  fact_count INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL DEFAULT 'ok',
  last_error TEXT NOT NULL DEFAULT '',
  attempts INTEGER NOT NULL DEFAULT 0,
  next_retry_at TEXT,
  updated_at TEXT NOT NULL,
  PRIMARY KEY (anchor_id, lang)
);
```

## 性能与资源预算

| 项 | 上限 | 超限行为 | 超限后续跑与完整性 | 验收基线 |
|---|---|---|---|---|
| 关联展开 | 最多 3 跳；每个锚点每跳邻居 ≤ `recall.maxRelated`（默认 3）；全局节点 ≤ 30；每邻居事实 ≤ 10；全局事实 ≤ 60 | BFS 停止扩展，返回 `truncated=true`、`remaining`（未访问合格邻居数）、每 profile 的 `truncated`/`remaining` | 调用方缩短查询或经 `anchor_get` 查看单个相邻锚点原始画像 | 合成 10 倍数据下本地查询 < 300ms |
| 摘要单次输入 | 24000 字符/块（对齐 `VALIDATION_PROMPT_BUDGET`） | delta 事实按 `profile_sort_key` 稳定排序后分块，块间串行（工作 sections 逐步合并），不丢块 | 响应/日志带 `chunks` 与 `delta_*` 计数 | 合成 500 条事实产生多块且全部 `edge_id` 保留 |
| 单次 LLM 调用 | 走 `llm.timeout` 配置；不额外重试 | 记录 warning，不写库，保留旧摘要并保持 stale | 行内 `attempts`/`next_retry_at` 指数退避（3600s 起，上限 86400s），下次触发且到点才重试 | 失败后旧 content 不变、`next_retry_at` 正确 |
| 触发队列 | 容量 64，并发 ≤ 2，按 `(anchor_id, lang)` 去重（排队与 in-flight 均不重复入队） | 队满丢弃本次入队并累加 `dropped` 计数与 warning（不阻塞写入/访问响应） | 该锚点仍保持 stale，下次访问/写入或 CLI 补刷 | 连续 100 次写入触发只产生 ≤ 64 排队 + 8 去重 |
| 后台 worker | 单 worker 任务，`serve` 启动拉起、关闭取消 | 任务异常退出自动重启一次并 warning；不重试则该进程靠下次启动 | 失败项依赖 stale 判定与下次访问入队 | 异常后 worker 存活、计数可观测 |
| CLI 回填 | `--limit` 默认 20、最大 200；`--cursor` | 返回 `next_cursor`、`remaining`、`processed` | 按游标续跑直到 `remaining=0` | 两次运行不重复不遗漏 |
| `anchor_list` 摘要预览 | 每条首要点截到 120 字符 | 行内 `summary_truncated=true`，不调 LLM | 完整摘要经 `anchor_get` 获取 | 单行摘要文本 ≤ 1KB |
| `anchor_get(refresh=true)` | 仅入队，不等待 LLM | 队满时返回 `summary_refresh_requested=false` | 可再次调用或等访问兜底 | 工具响应不受队满阻塞 |

## 可观测性

- 结构化日志 `[anchor_summary] refresh` 字段：`anchor_id`、`lang`、`trigger`（`write`/`access`/`refresh_param`/`cli`）、`result`（`ok`/`skipped`/`failed`/`queue_full`/`deduped`）、`mode`（`full`/`incremental`）、`facts_total`、`delta_added`、`delta_changed`、`delta_removed`、`chunks`、`llm_calls`、`latency_ms`、`error_code`；不含任何事实正文与查询。
- MCP 响应字段：`anchor_get.anchor.summary` 增 `status`（`ok`/`pending`/`error`）、`stale`、`generating`、`attempts`、`last_error_code`；`anchor_get` 顶层增 `summary_refresh_requested`；`anchor_list` 行增 `summary_preview`、`summary_stale`、`summary_generating`、`summary_status`。
- 只读状态接口 `GET /api/memory/anchor-summaries`：返回 `{"ok": true, "queue": {"size","max","dropped","enqueued","completed","failed","deduped"}, "inflight": ["<anchor_id>"], "db": {"rows","ok","error","stale","missing"}}`；注册到 `server.py` 路由表、`server_rest_spec.py`、`cli/api_contract.py` 并导出到 `contracts/api.json`。
- CLI `scripts/backfill_anchor_summaries.py --status --db <path>` 输出 DB 侧统计（rows/ok/error/stale/missing/oldest_stale_updated_at）。

## 文件结构

| 文件 | 动作 | 职责 |
|---|---|---|
| `src/agent_gateway/core/storage.py` | 修改 | schema 版本 10 与迁移清单 |
| `src/agent_gateway/services/memory/store.py` | 修改 | `anchor_summaries` DDL（含 `facts_snapshot`） |
| `src/agent_gateway/services/memory/backup.py` | 修改 | `pre-v10` 升级前备份 |
| `src/agent_gateway/services/memory/anchors.py` | 修改 | 3 跳关联画像 BFS、summary 注入、list 预览、promote 触发通知 |
| `src/agent_gateway/services/memory/anchor_summary.py` | 新建 | 快照/delta/分块/增量合并/LLM/校验/缓存/触发队列/worker/观测 |
| `src/agent_gateway/prompts/{zh-Hans,en}/anchor_summary.md` | 新建 | 增量摘要提示词（group `memory_anchor`） |
| `src/agent_gateway/llm/client.py` | 修改 | 新增 `model_identity()` |
| `src/agent_gateway/services/memory/entities.py` | 修改 | `_refresh_changed_anchors` 追加摘要触发通知 |
| `src/agent_gateway/services/memory/anchor_rejudge.py` | 修改 | 重判写库后收集受影响锚点并触发通知 |
| `src/agent_gateway/services/mcp/server_tools.py` | 修改 | `anchor_get` 增 `refresh` 参数（异步入队） |
| `src/agent_gateway/services/mcp/server_memory.py` | 修改 | 两个工具 handler 返回新字段、访问兜底入队、注册状态路由回调 |
| `src/agent_gateway/services/mcp/server_tool_schema.py` | 修改 | 工具描述更新 |
| `src/agent_gateway/core/tool_text.py` | 修改 | `param.refresh` 文案 |
| `src/agent_gateway/services/mcp/server.py` | 修改 | 启动/关闭刷新 worker、注册 `/api/memory/anchor-summaries` |
| `src/agent_gateway/services/mcp/server_rest_spec.py`、`src/agent_gateway/cli/api_contract.py` | 修改 | REST 路由登记与契约声明 |
| `scripts/backfill_anchor_summaries.py` | 新建 | 摘要回填 CLI（含 `--status`） |
| `tests/test_anchor_summary.py`、`tests/test_anchor_related_profiles.py` | 新建 | 回归测试（含增量/触发/观测/3 跳） |
| `utility/Sources/Gateway/prompts/...`、`prompts.json`、`tools.json`、`data.json`、`api.json` | 修改 | 契约与提示词副本同步 |
| `utility/Sources/Core/PromptCatalog.swift`、`utility/Sources/Resources/{zh-Hans,en}.json`、`utility/Sources/Core/L10nKeys.swift` | 修改 | `memory_anchor` 分组与提示词显示名 |
| `README.md`、`README.zh.md`、`CLAUDE.md`、utility `.claude/CLAUDE.md`、`.claude/docs/architecture/memory-brain.md` | 修改 | 文档契约同步（v10、分组、接口、观测） |

## 依赖图

```mermaid
flowchart TD
    T1[T1 schema v10] --> T3[T3 增量摘要核心与提示词]
    T1 --> T2[T2 3跳关联展开]
    T3 --> T4[T4 anchor_get 返回 summary 与 refresh]
    T2 --> T4
    T4 --> T5[T5 anchor_list 预览与状态]
    T3 --> T6[T6 触发式刷新 worker 与观测]
    T4 --> T6
    T3 --> T7[T7 CLI 回填与状态]
    T6 --> T8[T8 gateway 契约与文档]
    T5 --> T8
    T7 --> T8
    T8 --> T9[T9 utility 同步与验证]
```

## 任务

任务明细与可勾选步骤见 `tasks.md`：T1 schema v10、T2 3 跳只读关联展开、T3 独立分组提示词与增量摘要核心、T4 `anchor_get` 接入与观测字段、T5 `anchor_list` 预览与状态、T6 触发式刷新 worker + 写入/访问触发 + 状态接口与日志、T7 CLI 回填与状态、T8 gateway 契约与文档、T9 utility 同步与验证。

## 检查点

- 检查点 A（T1-T4 后）：gateway 单测通过；`anchor_get` 返回 3 跳 `related_profiles` 与增量 `summary` 及状态字段；`refresh=true` 异步入队；降级/增量/全量行为有测试。
- 检查点 B（T5-T9 后）：gateway 全量校验与 utility `run-tests`/`check-contracts`/`e2e-settings` 通过；隔离环境 L3 验证写入触发刷新、访问兜底、`/api/memory/anchor-summaries` 观测与日志无 ERROR。

## 未覆盖输入类

| 输入或条件 | 期望行为 | 对应测试任务 |
|---|---|---|
| 锚点不存在 | 保持现有 `anchor_not_found` | T4 |
| 锚点无合格事实 | 摘要 `{"sections": []}`、`fact_count=0`、不调用 LLM | T3 |
| 仅事实被移除/失效（delta 无新增） | 本地清理失效要点与空 section，不调用 LLM，更新哈希与快照 | T3 |
| 旧行无 `facts_snapshot`/解析失败 | 走全量重算 | T3 |
| 事实超 24000 字符 | delta 分块串行增量合并，全部 `edge_id` 保留 | T3 |
| LLM 未配置/超时/返回非法 JSON/要点引用非法 edge_id/增量要点无 delta id | 不写库，保留旧摘要，返回 stale/error，写退避 | T3/T4/T6 |
| 同一锚点并发触发 | `(anchor_id, lang)` 去重与 in-flight 保护，单行 upsert | T6 |
| 触发队列满 | 不阻塞并记录 `queue_full`，下次触发/访问/CLI 补刷 | T6 |
| 写入路径无事件循环（脚本/CLI） | 只记录通知，不启动 worker；依赖 facts_hash 与后续访问/CLI | T6 |
| 3 跳图中成环/重复边/非 active 锚点/无事实邻居 | visited 防环、每邻居取代表边、跳过非 active、空事实邻居返回空列表 | T2 |
| 3 跳过全局节点/事实上限 | 返回 `truncated=true` 与 `remaining`，不静默丢弃 | T2 |
| 锚点非 active | 后台/CLI 跳过 | T6/T7 |

## 风险与回滚

| 风险 | 影响 | 缓解 | 回滚 |
|---|---|---|---|
| v10 迁移或备份失败 | memory_graph 不可用 | 单事务 + `VACUUM INTO` pre-v10；测试覆盖 v9→v10 | 停 gateway，`cp <db>.pre-v10-<stamp>.sqlite <db>` 后重启 |
| 增量合并产生重复/丢失要点或引用不存在事实 | 画像被误导 | 解析校验 `edge_id`、增量要点必须引用 delta id、替换被覆盖要点、失败保留旧摘要；不进 recall | `sqlite3 <db> "DELETE FROM anchor_summaries;"` 并回退提示词文件后重新生成 |
| 写入钩子异常影响 `remember`/重判主路径 | 写入失败或延迟 | 钩子全部 try/except warning、只入队不等待；测试断言主路径不受影响 | `git checkout -- src/agent_gateway/services/memory/entities.py src/agent_gateway/services/memory/anchor_rejudge.py src/agent_gateway/services/memory/anchors.py`（保留 T2/T3 成果时用 git 分文件回退） |
| worker 异常退出或队列堆积 | 摘要长期 stale | 异常自动重启一次 + warning；队列有界、丢弃计数可观测；访问兜底与 CLI 补刷 | 关闭钩子（`serve` 不启动 worker）或 `git checkout -- src/agent_gateway/services/mcp/server.py` 中 worker 启动片段 |
| 独立分组/新提示词/新 REST 路由使契约或设置页失败 | utility 打包/设置页/API 契约异常 | T8 同步 prompts/tools/api 契约，T9 同步 Swift 分组与 l10n，跑 `check-contracts.py`、`run-tests.sh`、`e2e-settings.sh` | 回退 utility 侧 `Sources/Gateway/prompts.json`、`prompts/anchor_summary.md`、`api.json`、`PromptCatalog.swift` 与 l10n 改动（`git checkout -- <files>`） |
| 3 跳响应过大/参数不兼容 | 客户端超时或 schema 测试失败 | 全局节点/事实上限 + 截断/剩余标记；`refresh` 为可选参数默认 false 且仅入队 | 将 `RELATED_MAX_HOPS` 改回 1（改常量）并重新导出契约；移除 `refresh` 参数回退 handler |
| 观测接口/日志泄露隐私 | 隐私违规 | 日志与接口只输出计数/id/状态，不含事实正文；测试断言日志无合成事实文本 | 回退状态路由与日志字段（`git checkout --` 对应文件） |

## 开放问题

- 无。用户 2026-12-23 已确认：只读关联展开、LLM 离线摘要+缓存、`anchor_get`/`anchor_list` 暴露、不注入 recall、不做管理界面、触发式刷新（写入触发+访问兜底）、三跳关联（仅经 active 锚点）、增量重算、独立分组 `memory_anchor`、增加可观测性。

## 批准记录

- 状态：已批准
- 批准人：用户
- 批准时间：2026-12-23（UTC+8）
