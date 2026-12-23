# 锚点画像关联展开与摘要任务清单

- [x] T1 schema v10 与迁移备份（依赖：无，规模：M）
- [x] T2 3 跳只读关联画像展开（依赖：T1，规模：M）
- [x] T3 独立分组提示词与增量摘要核心（依赖：T1，规模：L）
- [x] T4 `anchor_get` 返回摘要/关联画像与 `refresh`（依赖：T2、T3，规模：M）
- [x] T5 `anchor_list` 摘要预览与状态（依赖：T4，规模：S）
- [x] T6 触发式刷新 worker、写入/访问触发与观测（依赖：T3、T4，规模：L）
- [x] T7 回填 CLI 与状态统计（依赖：T3，规模：S）
- [x] T8 gateway 契约与文档同步（依赖：T5、T6、T7，规模：M）
- [x] T9 utility 同步与验证（依赖：T8，规模：M）

## 检查点 A（T1-T4）

- [x] gateway 相关单测与全量 unittest 通过
- [x] `anchor_get` 返回 3 跳 `related_profiles`、增量 `summary`、状态字段；`refresh=true` 异步入队
- [x] 回滚演练：v9 库副本升级生成 `pre-v10` 备份且备份可恢复

## 检查点 B（T5-T9）

- [x] gateway 全量校验 + contracts/prompts 校验通过
- [x] utility `run-tests.sh`、`check-contracts.py`、`e2e-settings.sh` 通过
- [x] 隔离环境 L3：写入触发后台刷新、访问缺失/过期触发且不阻塞、`/api/memory/anchor-summaries` 与日志可观测、无 ERROR 与隐私泄漏

## T1 schema v10 与迁移备份

**文件**

- 修改：`src/agent_gateway/core/storage.py:22,25-93`
- 修改：`src/agent_gateway/services/memory/store.py:42-254,588-603`
- 修改：`src/agent_gateway/services/memory/backup.py:93-103`
- 测试：`tests/test_anchor_summary.py`（迁移用例）

**接口**

- 产出：`storage.MEMORY_SCHEMA_VERSION = 10`；`storage.MEMORY_SCHEMA_MIGRATIONS` 追加 `{"version": 10, "kind": "table", "tables": ["anchor_summaries"], "description": "cached LLM summaries per anchor", "backup": "pre-v10"}`；`store.SCHEMA` 追加 plan.md 的 `anchor_summaries` DDL（含 `facts_snapshot`）；`backup_before_upgrade` 覆盖 10。

**验收**

- [x] 新建库 `PRAGMA user_version=10` 且存在 `anchor_summaries` 表与主键 `(anchor_id, lang)`
- [x] 复制 v9 库执行 `store.connect` 生成 `<stem>.pre-v10-<stamp>.sqlite`、表创建、原有 `memory_edges`/`anchors` 行数不变
- [x] 同日二次打开不重复生成 pre-v10 备份

**验证**

- 命令：`cd /Users/demo-user/Documents/demo-workspace/projects/agent-gateway && PYTHONPATH=src .venv/bin/python -m unittest tests.test_anchor_summary -v`
- 期望：PASS

**依赖 / 规模**：无 / M

- [x] 步骤 1：在 `tests/test_anchor_summary.py` 写失败测试，断言 v10 版本号、表存在、v9 副本迁移后备份文件存在
- [x] 步骤 2：运行验证命令确认失败
- [x] 步骤 3：修改 `storage.py`、`backup.py`、`store.py` 实现 v10
- [x] 步骤 4：运行验证命令确认通过
- [x] 步骤 5：运行 `PYTHONPATH=src .venv/bin/agent-gateway --export-contracts` 更新 `contracts/data.json`
- [ ] 步骤 6：提交（用户批准后）

## T2 3 跳只读关联画像展开

**文件**

- 修改：`src/agent_gateway/services/memory/anchors.py:878-1073`
- 修改：`src/agent_gateway/services/mcp/server_memory.py:554-578`
- 测试：`tests/test_anchor_related_profiles.py`

**接口**

- 模块常量：`RELATED_MAX_HOPS = 3`、`RELATED_MAX_NODES = 30`、`RELATED_MAX_FACTS = 60`、`RELATED_FACTS_PER_ANCHOR = 10`。
- 产出：`related_anchor_profiles(entity_id: str, *, max_anchors: int, max_hops: int = RELATED_MAX_HOPS, max_nodes: int = RELATED_MAX_NODES, max_facts: int = RELATED_MAX_FACTS, max_facts_per_anchor: int = RELATED_FACTS_PER_ANCHOR, db_path: str | None = None) -> dict[str, Any]`，返回 `{"profiles": [{"entity_id","name","kind","depth": 1..3,"via_path": [{"edge_id","direction":"out"|"in","predicate","from_entity_id","to_entity_id"}],"facts": [...],"truncated": bool,"remaining": int}], "truncated": bool, "remaining": int}`。
- 产出：`anchor_profile(..., include_related_profiles: bool = False, related_max_hops: int = RELATED_MAX_HOPS)`；为 True 时附加 `related_profiles`、`related_profiles_truncated`、`related_profiles_remaining`。
- 消费：`_handle_anchor_get` 传 `include_related_profiles=True`；`recall_anchors` 保持默认 False。

**验收**

- [x] BFS 最多 3 跳，只经 active 锚点（`memory_edges.type='fact'`、`valid_to IS NULL`、`anchor_worthy=1`、另一端 `anchors.status='active'`），visited 防环，排除起点自身
- [x] 每个邻居仅 1 条代表边（`supports DESC, edge_id ASC`），`direction`/`from_entity_id`/`to_entity_id` 与 `via_path` 完整链路正确；确定性顺序（按 depth、supports DESC、edge_id ASC、entity_id ASC）
- [x] 达到每跳 fanout、全局节点 30、全局事实 60 或单邻居 10 条事实时返回 `truncated`/`remaining`，不静默丢弃；全程不写库

**验证**

- 命令：`cd /Users/demo-user/Documents/demo-workspace/projects/agent-gateway && PYTHONPATH=src .venv/bin/python -m unittest tests.test_anchor_related_profiles -v`
- 期望：PASS

**依赖 / 规模**：T1 / M

- [x] 步骤 1：写失败测试（合成 A→B→C→D 四层链验证 3 跳、环、out/in 方向、非 active 跳过、全局与局部截断）
- [x] 步骤 2：运行确认失败
- [x] 步骤 3：实现 `related_anchor_profiles` 并接入 `anchor_profile`
- [x] 步骤 4：运行确认通过；确认 `recall_anchors` 输出不含 `related_profiles`
- [ ] 步骤 5：提交（用户批准后）

## T3 独立分组提示词与增量摘要核心

**文件**

- 新建：`src/agent_gateway/prompts/zh-Hans/anchor_summary.md`、`src/agent_gateway/prompts/en/anchor_summary.md`
- 修改：`src/agent_gateway/llm/client.py`（新增 `model_identity()`）
- 新建：`src/agent_gateway/services/memory/anchor_summary.py`
- 测试：`tests/test_anchor_summary.py`

**接口**

- 提示词 front-matter：`name: anchor_summary`、`group: memory_anchor`、`placeholders: [anchor_name, existing_summary, facts_text, removed_edge_ids]`、`json_keys: [sections]`；正文必须包含四个占位符。
- 输出 schema：`{"sections":[{"title":"...","points":[{"text":"...","edge_ids":[1,2]}]}]}`。全量模式 `existing_summary`/`removed_edge_ids` 为空串，输出全部要点；增量模式 `existing_summary` 为本地清理后的旧 sections JSON、`facts_text` 为 delta 事实，只输出新增/更新要点，每个新要点至少引用一个 delta `edge_id`，所有 `edge_ids` 必须属于（已清理旧 sections ids ∪ delta ids）；不固定维度标题清单，无事实/无 delta 返回空 `sections`。
- 模块常量：`SUMMARY_PROMPT_BUDGET = 24000`、`PREVIEW_MAX_CHARS = 120`、`AUTO_REFRESH_BASE_BACKOFF_SECONDS = 3600.0`、`AUTO_REFRESH_MAX_BACKOFF_SECONDS = 86400.0`。
- 产出函数：
  - `summary_facts(anchor_id: str, *, db_path: str | None = None) -> list[dict[str, Any]]`：复用 `anchors.anchor_profile(anchor_id, max_related=0, db_path=...)` 的 facts，过滤 `evidence_count > 0`。
  - `fact_line(fact: dict) -> str`；`facts_snapshot(facts) -> list[dict]`（字段 `edge_id,predicate,object,category,slot,polarity`）；`facts_hash(snapshot) -> str`（sha256）。
  - `delta_snapshot(old_snapshot: list[dict], current: list[dict]) -> dict[str, Any]`：返回 `{"added": [...], "changed": [...], "removed_ids": [...], "snapshot": [...]}`（按 edge_id 对齐 `fact_line` 比较）。
  - `prune_sections(sections, removed_ids) -> list[dict]`：本地移除失效 edge_id，删除空 point/section。
  - `parse_summary_sections(raw: str, allowed_ids: set[int], *, required_any_of: set[int] | None = None) -> list[dict] | None`。
  - `merge_incremental(existing_sections, new_sections, allowed_ids) -> list[dict]`：删除被新要点覆盖（edge_ids 为子集）的旧要点，追加去重后的新要点，丢弃无有效 edge_id 的要点。
  - `generate_summary(anchor_id: str, *, force: bool = False, trigger: str = "access", db_path: str | None = None) -> dict[str, Any]`：按 `lang=prompt_loader.current_lang()`；无事实写入空 sections 且不调 LLM；未配置 LLM 返回 `{"ok": False, "error_code": "llm_unconfigured"}` 不写库；有旧 `content`+`facts_snapshot`+`status != error` 且非 force → 走增量（仅删除时零 LLM 本地剪枝；delta 超预算串行分块累计合并），否则全量；全部块成功才 upsert `status='ok'`、`content`、`facts_snapshot`、`facts_hash`、`model=llm_client.model_identity()`、`prompt_sha256`（对 `prompt_loader.prompt(...)` 零输入渲染取 sha256）、`fact_count`、`attempts=0`、`next_retry_at=None`；失败保留旧 content 并写 `status='error'`、`attempts+1`、`next_retry_at` 指数退避；返回含 `mode/delta_*/chunks/llm_calls/latency_ms`。
  - `summary_view(anchor_id: str, *, facts: list[dict] | None = None, db_path: str | None = None) -> dict[str, Any] | None`：返回 `{"sections","stale","status","attempts","last_error_code","updated_at","fact_count","generating"}`；`stale` 判定 `facts_hash`/`model`/`prompt_sha256` 不匹配或 `status='error'`。
  - `preview_text(summary_view: dict) -> tuple[str, bool]`。

**验收**

- [x] 解析器丢弃 `edge_ids` 为空/不在 allowed 集合的要点；增量要点无 delta id 丢弃；非法 JSON 返回 `None`
- [x] 500 条合成事实全量产生多块且全部 `edge_id` 保留；新增 3 条 + 删除 2 条时只送 3 条 delta 且失效要点被本地清理；纯删除零 LLM 调用
- [x] 哈希/模型/提示词一致且 `force=False` 不调用 LLM；LLM 异常不覆盖旧 content 并写退避

**验证**

- 命令：`cd /Users/demo-user/Documents/demo-workspace/projects/agent-gateway && PYTHONPATH=src .venv/bin/python -m unittest tests.test_anchor_summary -v`
- 期望：PASS

**依赖 / 规模**：T1 / L

- [x] 步骤 1：写失败测试（monkeypatch `llm_client.is_configured/chat/model_identity`）覆盖全量、增量、纯删除、分块、缓存命中、失败降级
- [x] 步骤 2：运行确认失败
- [x] 步骤 3：写双语提示词与 `anchor_summary.py` 核心、`model_identity()`
- [x] 步骤 4：运行确认通过；确认 `prompt_loader.prompt` 渲染与 front-matter 占位符检查通过
- [ ] 步骤 5：提交（用户批准后）

## T4 `anchor_get` 返回摘要/关联画像与 `refresh`

**文件**

- 修改：`src/agent_gateway/services/mcp/server_tools.py:376-380`
- 修改：`src/agent_gateway/services/mcp/server_tool_schema.py:413`、`src/agent_gateway/core/tool_text.py:58`、`TOOL_DESCRIPTIONS`
- 修改：`src/agent_gateway/services/mcp/server_memory.py:554-578`
- 测试：`tests/test_anchor_related_profiles.py`、`tests/test_anchor_summary.py`、`tests/test_mcp_tool_schema_parity.py`

**接口**

- 消费：`anchor_summary.generate_summary`、`anchor_summary.summary_view`、`anchor_profile(include_related_profiles=True)`。
- 产出：`anchor_get(anchor, refresh: bool = False)`；响应 `anchor` 增 `related_profiles`、`related_profiles_truncated`、`related_profiles_remaining`、`summary`（无缓存为 null）；`summary` 含 `status/stale/generating/attempts/last_error_code/updated_at/fact_count/sections`；`refresh=true` 仅调用 `schedule_refresh([entity_id], trigger="refresh_param", force=True)` 不等待 LLM；响应顶层增 `summary_refresh_requested: bool`。

**验收**

- [x] 无缓存 `summary=null`；`refresh=true` 返回当前缓存并 `summary_refresh_requested=true`（不等待、不调用 LLM 同步生成）
- [x] `related_profiles` 来自本地 3 跳查询，响应带截断/剩余标记
- [x] `test_mcp_tool_schema_parity`、现有 anchor 相关测试通过，工具契约含 `refresh` 可选参数与英文文案

**验证**

- 命令：`cd /Users/demo-user/Documents/demo-workspace/projects/agent-gateway && PYTHONPATH=src .venv/bin/python -m unittest tests.test_anchor_summary tests.test_anchor_related_profiles tests.test_mcp_tool_schema_parity -v`
- 期望：PASS

**依赖 / 规模**：T2、T3 / M

- [x] 步骤 1：写失败测试，断言 `refresh` 参数、summary/related_profiles 字段与异步入队行为
- [x] 步骤 2：运行确认失败
- [x] 步骤 3：实现工具参数、文案、handler 接入
- [x] 步骤 4：运行确认通过
- [ ] 步骤 5：提交（用户批准后）

## T5 `anchor_list` 摘要预览与状态

**文件**

- 修改：`src/agent_gateway/services/memory/anchors.py:1076-1137`
- 修改：`src/agent_gateway/services/mcp/server_memory.py:581-598`
- 测试：`tests/test_anchor_summary.py`

**接口**

- 产出：`list_anchors` 每行增 `summary_preview: str | None`、`summary_truncated: bool`、`summary_stale: bool | None`、`summary_generating: bool`、`summary_status: str | None`、`summary_updated_at: str | None`；无摘要时 `summary_preview=None`、`summary_stale=None`、`summary_generating=false`。
- 消费：`anchor_summary` 的哈希与 `preview_text`；一次性查询列表中锚点的合格事实计算 `facts_hash`；对缺失/stale 且可重试锚点调用 `schedule_refresh(..., trigger="access")`，不调 LLM 同步生成。

**验收**

- [x] 有有效摘要时返回首要点截断预览（≤120 字符 + `summary_truncated`）
- [x] 事实变化或模型/提示词变化后 `summary_stale=true`，旧预览仍返回
- [x] `anchor_list` 不触发同步 LLM 调用（monkeypatch 断言 0 次），仅入队缺失/stale

**验证**

- 命令：`cd /Users/demo-user/Documents/demo-workspace/projects/agent-gateway && PYTHONPATH=src .venv/bin/python -m unittest tests.test_anchor_summary -v`
- 期望：PASS

**依赖 / 规模**：T4 / S

- [x] 步骤 1：写失败测试断言预览与状态字段、stale 判定与访问兜底入队
- [x] 步骤 2：运行确认失败
- [x] 步骤 3：实现批量摘要读取与预览/状态字段
- [x] 步骤 4：运行确认通过
- [ ] 步骤 5：提交（用户批准后）

## T6 触发式刷新 worker、写入/访问触发与观测

**文件**

- 修改：`src/agent_gateway/services/memory/anchor_summary.py`（队列/worker/触发/状态快照）
- 修改：`src/agent_gateway/services/memory/entities.py:41-49`、`src/agent_gateway/services/memory/anchor_rejudge.py:411-488`、`src/agent_gateway/services/memory/anchors.py:418,512`（promote 通知）
- 修改：`src/agent_gateway/services/mcp/server.py`（启动/关闭 worker、注册路由）、`src/agent_gateway/services/mcp/server_rest_spec.py`、`src/agent_gateway/services/memory/...` handler
- 修改：`src/agent_gateway/cli/api_contract.py`（路由契约声明）
- 测试：`tests/test_anchor_summary.py`（触发/队列/观测用例）

**接口**

- 常量：`REFRESH_QUEUE_MAX = 64`、`REFRESH_CONCURRENCY = 2`。
- 产出：
  - `schedule_refresh(anchor_ids: list[str], *, lang: str = "", trigger: str = "access", force: bool = False) -> int`：过滤 active 锚点、按 `(anchor_id, lang)` 去重（排队/in-flight/退避未到点）、队满丢弃并计数；无事件循环或 worker 未启动时只记 debug/返回 0。
  - `start_refresh_worker() -> None` / `stop_refresh_worker() -> None`：在 `serve` 启动时调用、关闭时取消任务；worker 单任务消费队列，`asyncio.Semaphore(2)` + `asyncio.to_thread(anchor_summary.generate_summary, ..., trigger=...)`。异常退出自动重启一次并 warning。
  - `on_anchor_facts_changed(entity_ids: Iterable[str], *, db_path: str | None = None) -> None`：解析 active 锚点 id 并入队（`trigger="write"`）。
  - `refresh_status_snapshot() -> dict[str, Any]`：返回 `{"queue": {"size","max","dropped","enqueued","completed","failed","deduped"},"inflight": [...]}`；`db_summary_stats(db_path) -> dict` 返回 `{"rows","ok","error","stale","missing","oldest_stale_updated_at"}`。
  - 订阅点：`entities._refresh_changed_anchors` 在刷新 embedding 后调用 `on_anchor_facts_changed`；`anchor_rejudge` 应用结果后收集受影响 `from_id` 调用；`anchors.promote_entity/auto_promote` 新锚点调用。
- 观测：每次生成写结构化日志 `[anchor_summary] refresh`（plan.md「可观测性」字段，不含正文）；`/api/memory/anchor-summaries` 返回 `refresh_status_snapshot()` + `db_summary_stats()`；访问侧在 summary 缺失/stale 且到点时入队 `trigger="access"`。

**验收**

- [x] 写入触发：`store_facts` / `apply_rejudge_outcomes` / `promote_entity` 变更后入队并后台生成，写入路径不被阻塞；无事件循环时零异常
- [x] 访问兜底：`anchor_get`/`anchor_list` 发现缺失/stale 入队且响应带 `generating=true`，二次访问在 worker 完成后返回新摘要
- [x] 去重/in-flight/队满/失败退避/异常重启有测试；`/api/memory/anchor-summaries` 与日志字段正确且不含事实正文

**验证**

- 命令：`cd /Users/demo-user/Documents/demo-workspace/projects/agent-gateway && PYTHONPATH=src .venv/bin/python -m unittest tests.test_anchor_summary -v`
- 期望：PASS

**依赖 / 规模**：T3、T4 / L

- [x] 步骤 1：写失败测试（事件循环 + monkeypatch LLM）覆盖写入触发、访问兜底、去重、队满、失败退避、状态接口与日志无正文
- [x] 步骤 2：运行确认失败
- [x] 步骤 3：实现队列/worker/触发函数与各钩子接入、路由注册
- [x] 步骤 4：运行确认通过；确认 `consolidate.py` 未被修改
- [ ] 步骤 5：提交（用户批准后）

## T7 回填 CLI 与状态统计

**文件**

- 新建：`scripts/backfill_anchor_summaries.py`
- 测试：`tests/test_anchor_summary.py`（CLI 用例）

**接口**

- 参数：`--db <path>`（必填）、`--apply`、`--force`、`--limit N`（默认 20，1..200）、`--cursor <entity_id>`、`--anchor <name_or_id>`、`--status`。
- 行为：默认 dry-run 只读列出待生成（缺失/stale/`--force` 全量）锚点计数与 `next_cursor`；`--apply` 首写前调用 `memory_backup.backup_database(db, "pre-anchor-summary")` 生成 `<stem>.pre-anchor-summary-<stamp>.sqlite`，按 `entity_id ASC` 游标分批触发/调用增量生成（复用 `generate_summary(trigger="cli")`），输出 JSON `{"processed","succeeded","failed","next_cursor","remaining","backup"}`；`--status` 只输出 `db_summary_stats`；幂等。

**验收**

- [x] dry-run / `--status` 不写库、不调 LLM、不产生备份
- [x] `--apply` 生成备份并幂等（二次运行无候选）；增量与全量模式按事实差异正确选择
- [x] `--cursor` 分页覆盖全部候选且 `remaining` 正确递减；`--anchor` 只处理指定锚点

**验证**

- 命令：`cd /Users/demo-user/Documents/demo-workspace/projects/agent-gateway && PYTHONPATH=src .venv/bin/python -m unittest tests.test_anchor_summary -v`
- 期望：PASS

**依赖 / 规模**：T3 / S

- [x] 步骤 1：写失败测试断言 dry-run/apply/游标/幂等/status
- [x] 步骤 2：运行确认失败
- [x] 步骤 3：实现脚本
- [x] 步骤 4：运行确认通过
- [ ] 步骤 5：提交（用户批准后）

## T8 gateway 契约与文档同步

**文件**

- 修改（导出生成）：`contracts/prompts.json`、`contracts/tools.json`、`contracts/data.json`、`contracts/api.json`
- 修改：prompts 契约 groups 来源（`cli/contracts.py` 或 prompts 导出器）、`README.md`、`README.zh.md`、`CLAUDE.md`、`.agent/decisions.md`、`.agent/status.md`

**接口**

- 消费：T5-T7 全部产物。

**验收**

- [x] `--export-contracts` 后 `contracts/prompts.json` 的 `groups` 含 `memory_anchor` 且 `prompts` 含 `anchor_summary`（placeholders 四项、json_keys `[sections]`），总数 25
- [x] `contracts/tools.json` 的 `anchor_get` 含 `refresh`；`contracts/data.json` schema_version=10 且 `backup_versions` 含 `pre-v10`；`contracts/api.json` 含 `GET /api/memory/anchor-summaries`
- [x] 文档更新 v10、增量摘要/触发式刷新/观测接口/独立分组/3 跳关联；`check-prompts-contract.py`、`check-overfitting.py` 通过

**验证**

- 命令：`cd /Users/demo-user/Documents/demo-workspace/projects/agent-gateway && PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -t . && ruff check src tests scripts && ruff format --check src tests scripts && python3 scripts/check-prompts-contract.py && python3 scripts/check-overfitting.py`
- 期望：全量 PASS、0 findings

**依赖 / 规模**：T5、T6、T7 / M

- [x] 步骤 1：导出契约并核对 diff
- [x] 步骤 2：更新双语文档与决策/状态记录
- [x] 步骤 3：运行验证命令确认通过
- [ ] 步骤 4：提交（用户批准后）

## T9 utility 同步与验证

**文件**

- 新建：`Sources/Gateway/prompts/zh-Hans/anchor_summary.md`、`Sources/Gateway/prompts/en/anchor_summary.md`
- 修改：`Sources/Gateway/prompts.json`、`Sources/Gateway/tools.json`、`Sources/Gateway/data.json`、`Sources/Gateway/api.json`
- 修改：`Sources/Core/PromptCatalog.swift:73-79,144-184`（`knownGroups` 增 `memory_anchor`、`localizedGroupTitle` 与 `localizedName` 增分支）
- 修改：`Sources/Resources/zh-Hans.json`、`Sources/Resources/en.json`、生成 `Sources/Core/L10nKeys.swift`
- 修改：`.claude/CLAUDE.md`、`.claude/docs/architecture/memory-brain.md`、`.agent/status.md`

**接口**

- 消费：T8 导出的 contracts 与提示词文件。
- 产出：`PromptGroup(id: "memory_anchor", order: 45, runtime: .gateway)`；`localizedGroupTitle` 增 `case "memory_anchor": L10n.Settings.promptGroupMemoryAnchor`；`localizedName` 增 `case "anchor_summary": L10n.Settings.promptNameAnchorSummary`；双语 l10n 新增分组与提示词名称。

**验收**

- [x] `Sources/Gateway/prompts/`、`prompts.json`、`tools.json`、`data.json`、`api.json` 与 gateway 仓逐字节一致
- [x] 设置页提示词模板列出 25 个提示词、`anchor_summary` 位于「记忆锚点」独立分组并显示本地化名称；文档「24 个提示词」更新为 25、schema 更新为 v10
- [x] `python3 scripts/gen-l10n.py --check`、`python3 scripts/check-contracts.py`、`bash scripts/run-tests.sh`、`bash scripts/e2e-settings.sh` 通过

**验证**

- 命令：`cd /Users/demo-user/Documents/demo-workspace/projects/utility && python3 scripts/gen-l10n.py --check && python3 scripts/check-contracts.py && bash scripts/run-tests.sh && bash scripts/e2e-settings.sh`
- 期望：全部退出码 0

**依赖 / 规模**：T8 / M

- [x] 步骤 1：同步契约与提示词副本
- [x] 步骤 2：更新 PromptCatalog 与双语 l10n，运行 `python3 scripts/gen-l10n.py`
- [x] 步骤 3：更新文档并运行验证命令确认通过
- [ ] 步骤 4：提交（用户批准后）
