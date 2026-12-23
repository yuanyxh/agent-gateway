# 项目状态

## 当前目标

2026-12-23 架构收敛阶段 3 性能与一致性清理（agent-gateway，未提交；阶段 4-5 待逐阶段计划审核）：`anchor_facts.py` 新增批量事实加载与单条 CTE 批量锚点解析（保留 entity_id/name/alias 语义与空 token 键），`anchor_summary_store.py` 新增批量 `summary_views`、单连接 `db_summary_stats` 与统一 `_coerce_sections`，`anchor_relations.py` 抽出 `iter_neighbor_edges` 共享邻居 SQL，`anchors.list_anchors` 改批量读取并只对有主语证据事实的缺失/stale 锚点入队，`anchor_summary_refresh.schedule_access` 复用 active 查询。验证：gateway 全量 1624 tests OK（skipped=1）、ruff/format/mypy 414 files/overfitting 547 files 0；查询预算 trace：`anchor_list` 4/6 次、`db_summary_stats` 3 次、`summary_views` 3 次（注入 1 次）、`summary_facts_batch` 2 次；独立 review 首轮 2 应修 + 1 建议已修复，复审可合并 0 findings；隔离 L3（真实服务+mock LLM+合成 v10 200 锚点/500 事实库）health、`anchor_list` 29.8ms、`anchor_get` 7.7ms、状态接口 11.0ms 及 db stats 一致、仅 object 锚点不入队、主语缺失锚点刷新成功、日志无 ERROR/Traceback 与隐私标记、SIGTERM 139.5ms（rc=-15）、临时环境已清理；阶段 3 计划/任务/总纲检查点 C 与架构文档已勾选更新。2026-12-23 22:51 已部署 Utility 1.3.30 并只读核验：app wheel 与生产 mcp-venv 各 207 个 `.py` 与源仓逐文件 sha256 一致，进程 utility 61925 / Token Proxy 61963 / MCP 61964 于 22:51 启动，9001 与 8613 `/health` 正常，`GET /api/memory/anchor-summaries` 返回队列与 DB 统计正常，server.log/debug.log 尾部无 ERROR/Traceback。
2026-12-23 架构收敛阶段 2 状态显式化（已随 Utility 1.3.29 部署核验并提交，阶段 3-5 待逐阶段计划审核）：`AnchorSummaryRefreshRuntime` 取代刷新模块全局状态，按 `(db_path, anchor_id, lang)` 去重、daemon 线程执行、contextvar 绑定（ASGI/后台任务/写入钩子 no-op）、`stop()` ≤1s 忽略迟到结果；`due_for_access` 过滤退避与 LLM 未配置并统计 `queue.skipped`，API 契约双仓同步；review 发现的归档 `run_in_executor` contextvar 丢失已改 `asyncio.to_thread` 并补回归测试；gateway 1615 tests OK（skipped=1）、ruff/format/mypy 413 files/overfitting 546 files 0 通过；utility run-tests 266 tests 0 failures 9/9、check-contracts 16 项、overfitting 556 files 0；隔离 L3 真实服务+mock LLM：health、状态接口 skipped、退避跳过、访问与显式刷新、SIGTERM 0.149s 退出、server.log 无 ERROR/Traceback。

2026-12-23 架构收敛阶段 1 模块收敛（已随 Utility 1.3.28 部署核验并提交，阶段 2-5 待逐阶段计划审核）：拆分 `anchors.py`（→ `anchor_facts`/`anchor_relations`/`anchor_recall`/`anchor_embeddings`）、`anchor_summary.py`（移除并拆为 `anchor_summary_{store,generate,refresh}`）、`server_memory.py`（→ `server_anchor_tools`/`server_recall_tools`，共享 `HANDLERS`/`register` 移入 `server_utils`）、`server.py`（→ `server_rest_api`/`server_app`，`serve()` 仅保留 refresh worker 生命周期并委托 `run_server()`）；规划落盘 utility `.agent/plans/2026-12-23-architecture-convergence/stages/01-module-convergence/`。验证：gateway 全量 1598 tests OK（skipped=1）、ruff/format/mypy/overfitting 通过；utility check-contracts 16 项、check-overfitting 通过；独立 review 4 项（调度任务丢失、脚本旧属性、测试 patch 目标、基线技能数）已修复复跑；隔离 L3（临时 HOME/端口/合成 v10 库 + mock LLM）health、24 工具、`anchor_get`/`anchor_list`/`recall` 字段与摘要刷新通过，应用日志无 ERROR/Traceback、优雅关闭（uvicorn 0.58 重抛信号导致退出码 -15，已记录）。已随 Utility 1.3.28 部署核验（生产 mcp-venv 207 个 .py 与源逐文件一致、9001/8613 健康、日志无 ERROR/Traceback）并提交。

2026-12-23 锚点关联画像与画像摘要（agent-gateway + utility，未提交）：实现 schema v10 `anchor_summaries` 与 pre-v10 备份、`anchor_get` 3 跳只读关联 `related_profiles`、双语 `anchor_summary`（`memory_anchor` 分组）增量重算与失败退避、写入/访问触发单 worker 队列、可观测字段/日志/`GET /api/memory/anchor-summaries`/CLI 回填，不新增配置键、摘要不进 recall。Review 修复：截断 JSON 拒绝、分块 allowed_ids 收窄、增量 changed 事实旧要点剪枝、BFS 延迟节点不重复计数、serve 退出停 worker、取消时 inflight 清理与 force 升级/重排、摘要读取 best-effort 降级、批量前状态接口与 N+1 待后续优化。验证：gateway 1594 tests OK（skipped=1）、ruff/mypy/overfitting 通过；utility 266 tests 0 failures、9/9 checks、e2e-settings 通过、check-contracts 16 项、prompts 25/6、gen-l10n 728 keys；隔离 L3（临时 HOME/端口/合成 v9 库 + mock LLM）检查 health、v10 迁移与可恢复备份、3 跳关联、访问兜底/强制增量刷新、anchor_list 预览、CLI --status、状态 API、日志无事实正文全部通过；生产数据未触碰。

2026-12-23 两仓重复代码收敛 T1-T10（agent-gateway + utility，已获授权提交推送）：`core/config_defaults.py` 统一检索/搜索/质量默认值（schema 与运行时共用），图解析器共享 `services/graph/parsers/common.py`，SQLite 备份统一 `services/memory/backup.py`（源库存在校验、`once+full_name` 去重、`store.connect` 迁移备份统一调用），快照/实体 reopen/MCP 参数别名与热层守卫/契约字段常量/LLM 同步异步重试循环收敛，utility 新增 `FileSupport`/`PromptPlaceholders` 与 `scripts/contract_cli.py`，gateway 新增 `scripts/_common.py` 收敛 6 个运维脚本。独立审查修复备份 helper 边界问题；gateway 全量 unittest 1567 tests OK（skipped=1）、mypy 397 files、ruff、契约/配置 schema/overfitting 通过；utility run-tests 266 tests/9 checks、e2e-isolated/e2e-settings、契约与 overfitting 通过；已随 Utility 1.3.26 部署核验（生产 venv 25 个模块、48 提示词、16 契约一致，9001/8613 健康，日志无错误）。文档已同步：utility `build.md`/`overview.md`/`status.md`，gateway `CLAUDE.md`/`docs/contracts.md`/README 双语/`status.md`。

2026-12-23 记忆锚点相关性本地化（agent-gateway + utility，未提交）：彻底移除锚点相关性 LLM 判定链路（`_judge_relevant_facts`/LRU/冷却、`anchor_relevance` 提示词、`MEMORY_ANCHORS_RECALL_RELEVANCE`、5 个 `memory.anchors.relevance.*` 配置键与 schema 键；生产配置无旧键）；新增 `services/memory/fact_relevance.py` 本地混合方案：`split_terms` 字面覆盖率、schema v9 `fact_embeddings` 持久化 fact 级嵌入（按 `EMBEDDER_MODEL` 身份/维度与文本哈希失效、懒回填分批 64、只读诊断不写库）、画像先验与核心槽位 `residence`/`spouse` 最多 3 条直带、前 20 条经本地 `bge-reranker-base-int8` 重排并保留正分至多 `maxFacts`，reranker 不可用/异常降级 `lexical_vector`/`lexical_profile`；`CrossEncoderReranker.score_pairs` 复用；`recall` 固定返回 `anchors_relevance`（engine/degraded/逐候选各阶段分数/计数与分阶段 latency），日志 `[anchors] relevance` 不含查询与事实正文；新增 `scripts/backfill_fact_embeddings.py`（默认只读 dry-run、`--apply` 前 `VACUUM INTO` 备份、`--force`/`--limit`、幂等）；schema v9 迁移启动 `pre-v9` 备份，`contracts/data.json` `backup_versions` 动态派生；contracts/config/prompts 与 utility 同步（提示词 24）。Review 修复：核心直带被 limit 截断时的 `limit_remaining`/`facts_remaining`/stage 口径、`pre-v9` 契约、无效/重复 edge_id 跳过向量缓存、`persist_vectors` 尊重 touch/评测冻结、文档残留与测试缺口。验证：gateway 全量 1555 tests OK（skipped=1）、mypy 194 files Success、ruff 438 files/check、`--check-contracts`/`--check-config-schema`/overfitting 522 files 0 findings；utility `swift build`、`run-tests.sh` 263 tests/9 checks、`e2e-settings.sh`、contracts 16 项/7 生成器/24 提示词均通过。VM `utility-env` L3 隔离实测（复制生产 v8 库 + Qdrant + 模型，dummy key 无外联，mock LLM 0 请求）：dry-run 404/404 只读不改库；启动迁移 v9 + `pre-v9` 备份；首次 self recall 懒回填 40 条（anchor 3.26s、总 3.96s），二次嵌入 0 条且选择稳定（anchor 0.54s、总 2.58s）；回填 apply 364 条后 404/404、哈希全匹配、幂等、备份 `pre-fact-embeddings-*`；质量样本 9 条（2 锚点，含事实文本查询）top1 4/9 vs 基线 2/9、topK 9/9 vs 9/9、reranker 9/9、anchor p50 607ms/p95 698ms、总 p50 2.62s/p95 3.42s；重复 6 次选择稳定、anchor p50 422ms；reranker 缺失降级 `lexical_vector` kept 8；日志 0 ERROR/Traceback、`[anchors] relevance` 摘要无隐私泄漏。补充探测：仅谓词短查询 topK 6/9、1 次空选择（严格正分阈值导致），作为实测边界记录。VM 实测全程未触碰生产库（实测前后 mtime 2026-12-23 09:57:24/size 224575488 保持不变；任务收尾按规则记录 4 条记忆产生的正常写入除外），VM 临时目录与宿主 staging 已移入废纸篓、VM 已停、端口无残留。2026-12-23 10:54 已随 Utility 1.3.25 部署核验：9001/8613 健康、新进程 10:54:02；生产 venv 193 个 `.py`、17 份契约、48 个提示词（24×2）与源码/仓库逐字节一致且无 `anchor_relevance`；生产库自动迁移 v9（备份 `pre-v9-20261223105406.sqlite`、`integrity_check=ok`），首次 recall 懒回填 40 条（哈希全匹配、dims=768、model 单一），当前 40/404、364 待懒回填或 `--apply` 预热；生产 recall 返回 `anchors_relevance`（reranker、degraded=false、ready 40/missing 0、二次及复核调用 embedded=0、anchor latency ~100-165ms、总 ~1.73-1.93s）；部署后日志 0 ERROR/Traceback、0 旧 judge 文本、0 LLM 调用，`[anchors] relevance` 5 条；`skipped 10 anchor embeddings` 告警为部署前既有（历史 171 次）。

2026-12-23 冷层空正文闭环（agent-gateway，未提交）：`memory_graph.sqlite` 冷层节点 `metadata.fact` 缺失 1,021 条（active 1,018 + archived 3；12-02 记录 1,023 条），根因是 `link.record_cold_memory` 在 2026-11-09 `a86ce6c` 之前未写入 `fact`，2026-11-10 起新增 817 条全部正常；新增 `scripts/backfill_cold_fact.py`（只读复制冷层 Qdrant、`payload.content` 回填、默认 dry-run、`--apply` 前 `shutil.copy2` 备份 `<db>.bak-<时间戳>`、按 `point_id`/`legacy_ids` 匹配、跳过已有 `fact`）与 `tests/test_cold_fact_backfill.py`；生产回填 `updated=1021`（备份 `memory_graph.sqlite.bak-20261223091357`），复跑 dry-run `already_complete=1838, to_update=0, missing_in_qdrant=0`、`pragma integrity_check=ok`、9001 `/health` ok；定向单测 2 tests OK、ruff format/check 与 mypy 通过；未提交、未推送。

2026-12-22 记忆召回延迟优化（agent-gateway，未提交、已随 Utility 1.3.24 部署验证）：定位全链路根因——trace 管线 p50 3.7s/p95 5.5s 中重排 CPU 占 1.4~2.4s、扩展固定 0.7s；完整工具 p50 8.2s/p95 11.7s 比 trace 多 3~7s 来自 `_touch_hot_access` 经 mem0 `update` 对每条热层结果重新嵌入全文（单条 155/620 字实测 334/1349ms）并 upsert。改为 Qdrant payload `set_payload` 直写（无嵌入、过滤身份键、UTC `updated_at`；无 `vector_store` 直接失败，不回退 `hot.update`）、mem0 `search` 复用共享查询嵌入缓存、重排线程 4→min(8,CPU)（12 条 1610→851ms，4/8 线程输出 maxdiff=0）、锚点阶段与管线并发、扩展四路子阶段 4 线程并发；长度分桶实测批宽改变重排分数已回退。验证：定向与全量 1547 tests OK（skipped=1）、ruff format/check 435 files、mypy 386 files Success、check_overfitting 519 files 0 findings、`--check`/`--check-config-schema` ok；2026-12-23 部署核验：生产 venv 192 个 `.py` 与源一致、包内 17 契约一致、9001/8613 健康、部署后日志无错误；warm recall trace 2,540 ms / handler 2,548 ms / hidden 8 ms（部署前 12-22 61 次 trace p50 3,760 ms、hidden p50 4,279 ms），首次冷启动 handler 5,732 ms（含嵌入模型加载），rerank 436 ms、expand 686 ms（并行后未见下降），p95 待更多真实样本。计划 `.agent/plans/2026-12-22-recall-latency.md`。

2026-12-22 LLM 调用稳定性改造 + 移除 `general.httpTimeout`/`general.httpRetryCount`（agent-gateway + utility，未提交；用户要求 review 与端到端 VM 隔离验证）：Python `llm/client.py` 与 Swift `OpenAIClient` 双协议层统一 `FailureKind`/`LLMFailureKind` 传输/HTTP 分类、总尝试 ≤2 且仅后台开启的 `RetryPolicy`（400/401/402/403 不重试）、按 `llm.timeout` 动态读取 + connect 2s 分阶段超时、结构化 JSON 日志（`llm_client.log` 与宿主 `[llm]`）；记忆后台调用点移除 8s/60s/90s 硬编码并接 `BACKGROUND_RETRY`，relevance 保留 2.5s 短超时并新增 30s 失败冷却（`memory.anchors.relevance.failureCooldownSeconds`）；`/api/llm/chat` 支持 `background` 并通过 `chat_result` 保留截断/空内容旧成功语义、失败返回 `kind`；summarize 外层 JSON 重试环路保持单次 transport attempt（无外层调用点下沉 `BACKGROUND_RETRY`），宿主 `MCPClient.chatTransportTimeout` 覆盖后台 2 次尝试；重导并同步 `contracts/{api,config,env,prompts}.json` 与 Swift 生成契约；两仓 README/CLAUDE/架构/计划/决策文档与配置删除同步。验证：gateway 1508 tests OK（skipped=1）、mypy 381 source files Success、ruff 430 files/check、overfitting 514 files 0 findings、`--check-contracts` 与 config schema ok；utility `swift build -c release`、262 tests、9/9 检查、e2e-settings 125/125；VM `utility-env` L3 隔离实跑：utility `UTILITY_VM_E2E_OK`、gateway 定向 64 tests OK、契约校验 ok（依赖覆盖层按锁对齐）、mock 上游 7 场景 `GATEWAY_MOCK_E2E_OK`；L3 真实 GUI/真实 LLM 未执行；已随 Utility 1.3.20 部署核验（9001/8613 健康、生产 venv 22/22 修改模块与源码哈希一致、bundle 契约一致、日志无错误）；用户已授权提交推送。

2026-12-22 两仓静态类型安全改造（agent-gateway 侧）已完成全仓 mypy strict 收口与复核修复，未提交：`pyproject.toml` 的 `[tool.mypy]` 覆盖 `src`、`tests`、`scripts`（`strict=true`、`mypy_path=src`、`explicit_package_bases=true`），移除全局 `ignore_missing_imports`，仅对第三方无 stub 的 `yaml`/`mem0`/`jieba`/`onnxruntime` 设局部 overrides；`cast(Any)` 与 `type: ignore` 扫描为 0；复核修复 `config_loader` 日期节点转 ISO 字符串、`require_object` 递归 JSON 校验、`token_proxy` 测试状态隔离、脚本本地导入与门禁文档（`.agent/profile.yaml`、`environment.md`、PR 模板）。验证：`.venv/bin/mypy` 380 source files Success；ruff format 429 files/check 通过；全量 unittest 1487 tests OK（skipped=1）；overfitting 513 files 0 findings；`--check-contracts`、`--check-config-schema`、`pip check`、`git diff --check` 通过；VM `utility-env` 隔离端到端（349 定向 tests 27.5s OK、契约/schema/隔离 check、边界探针 `BOUNDARY_PROBE_OK`，输出 `GATEWAY_VM_E2E_OK`），VM 临时文件与临时密钥已清理、VM 已停。随 Utility 1.3.19 部署核验：应用包 17 契约与 `contracts/` 逐字节一致，wheel 与生产 venv 各 191 个 `.py` 与源码一致，三处 50 个提示词一致，constraints 含 mcp 2.4.0/pydantic 2.14.4/tree-sitter 0.27.0/trafilatura 2.4.0，9001/8613 健康，真实 recall/project_lookup 成功；改动由用户明确授权提交推送。

2026-12-21 Mesh 任务 d270231d302247978638b485ba0ba586（agent-gateway 侧）已完成文档契约核对与全量门禁，用户已明确授权按逻辑拆分提交并推送 origin master：同步 README 双语、CLAUDE.md、docs/contracts.md、.agent/status.md、.agent/decisions.md、.agent/upgrades.md、.agent/domains/AI 能力网关.md，覆盖 16 契约 + manifest、anchor_worthy 三态与自动重判、旧告警自动重判提示、quality invalid_response 安全日志、mem0ai[nlp] 与 spaCy 打包依赖；`PYTHONPATH=src .venv/bin/python -m agent_gateway.cli.minod --check-contracts` 与 `--check-config-schema` 均通过。完整门禁结果：ruff format --check 427 files、ruff check 通过、隔离全量 unittest 1462 tests OK（skipped=1）、check_overfitting 511 files 0 findings、check-contracts/config schema 通过、隔离 `--check` 通过。未修改 utility 仓。

2026-12-21 Mesh 任务 645151cb914d43298ee0b508b95b1c61（agent-gateway 侧）已完成：修正 1.3.17 仍残留的旧告警文案。`services/memory/anchors.py` recall 侧与 `services/mcp/server.py` 启动侧均改为 `[anchors] anchor_worthy is NULL for X/Y active fact edges (ratio=...); automatic rejudge will process them with bounded retry/backoff`，不再提示手动运行 `backfill_memory_facts.py --rejudge-anchors`；`server.py` 抽出 `_warn_unjudged_facts` 统一文案；同步 `tests/test_stage4_review_fixes.py` 断言（recall 与启动告警均不含脚本提示）及 `.agent/upgrades.md`、`.agent/status.md`、`.agent/decisions.md`、`CLAUDE.md` 可选手动批量表述。验证：定向 `test_stage4_review_fixes/test_anchor_worthy_flow/test_anchor_recall` 53 tests OK；隔离全量 1462 tests OK（skipped=1）；ruff format 427 files/check、overfitting 511 files 0 findings、`--check-contracts`、`--check-config-schema`、隔离 `--check` 均通过；未提交、未推送、未改 utility 仓、未写生产库。

2026-12-21 Mesh 任务 e9717b05fea648ffb465c376ed00dfee（agent-gateway 侧）已完成：补齐 `anchor_validation._resolve` 三态判定缺口——显式 `anchor_worthy=0` 或任一必需 gate 显式为 0 返回 0；`anchor_worthy=1` 且全部必需 gate 为 1、理由非空、来源文本非空返回 1；`anchor_worthy=1` 但 gate 缺失/None、理由为空、来源文本为空、响应结构不完整（以及 `anchor_worthy` 缺失/未知）返回 NULL 交自动重判；`apply_fact`/`apply_columns` 共用同一逻辑。固定必需 gate 列表 `REQUIRED_GATES`；提示词与既有判定标准不变。新增/更新 `tests/test_anchor_validation.py`、`tests/test_anchor_auto_rejudge.py`（写侧与重判侧参数化覆盖缺失 gate、None gate、空理由、缺来源、显式 gate=0、完整通过）、`tests/test_anchor_worthy_flow.py` 校验夹具补齐全部 gate；同步 README 双语与 CLAUDE.md 语义说明。验证：定向 47 tests OK（test_anchor_auto_rejudge/test_anchor_validation/test_fact_backfill）；隔离全量 1461 tests OK（skipped=1）；ruff format/check 通过；overfitting 通过；contracts、config schema 与隔离 check 通过；未提交、未推送、未改 utility 仓、未写生产库。

2026-12-21 Mesh 任务 4f19663ab99d4d9b99eda38e0ccfbbc6（agent-gateway 侧）已完成：把 `anchor_worthy IS NULL` 重判从人工脚本改为写入侧闭环 + 自动、有界、可重试、无饥饿的后台维护。新增 `services/memory/anchor_rejudge.py` 集中服务端常量（`AUTO_REJUDGE_MAX_EDGES=80`、`AUTO_REJUDGE_BATCH_SIZE=40`、`AUTO_REJUDGE_CONCURRENCY=2`、`AUTO_REJUDGE_TIMEOUT=60.0`、`AUTO_REJUDGE_BASE_BACKOFF_SECONDS=3600.0`、`AUTO_REJUDGE_MAX_BACKOFF_SECONDS=86400.0`、`CLASSIFY_TIMEOUT=60.0`）与重试键 `anchor_rejudge_attempts`/`anchor_rejudge_next_at`，提供共享 `classify_batch`/`classify_rows`/`apply_classifications`/`apply_rejudge_outcomes` 与 `run_auto_rejudge`；`consolidate.consolidation_scheduler` 小时 tick 调用自动重判（DB 操作经 `asyncio.to_thread`，无待判或 LLM 未配置不调用，失败保持 NULL、指数退避、新边优先、成功清理重试键且不覆盖其他 metadata）；`anchor_validation.validate_parsed_facts` 对省略 `anchor_worthy`、true 缺理由、校验不可用/未知/异常保留 NULL 且不进入画像/召回；`scripts/backfill_memory_facts.py --rejudge-anchors` 复用同一服务实现并保留游标分页与 `VACUUM INTO` 备份；新增 `tests/test_anchor_auto_rejudge.py` 14 例并更新 `tests/test_anchor_validation.py` 失败闭合断言；同步 README 双语、`CLAUDE.md`、`.agent/domains/AI 能力网关.md`、`.agent/decisions.md`（原 2026-12-19 D3 标记 superseded）与状态。验证：定向 93 tests OK；隔离全量 1459 tests OK（skipped=1）；ruff format 427 files / check 通过；check_overfitting 511 files 0 findings；`--check-contracts`、`--check-config-schema`、隔离 `--check` 通过；隔离真实调度 tick E2E 将合成 NULL 边判为 0 并写 `anchor_judged=true`；未提交、未推送、未改 utility 仓、未写生产库。

2026-12-21 Mesh 任务 017d788110de4ca586cc863763f954d3（agent-gateway 侧）已完成：`pyproject.toml` 的 `memory` extra 改为 `mem0ai[nlp]>=2.2,<3.0`，`pip install -e ".[proxy,memory,server]"` 稳定解析 spacy 3.8.21（新增 16 个传递依赖，无既有版本漂移）；`.venv` 已验证 `import spacy` 3.8.21、`import mem0` 2.2.1、`spacy.blank("en")` 与 `pip check`；`requirements.lock` 按 `.venv` 重新冻结为 156 包（新增 17 行 spacy 依赖）；`quality/engines.py` 的 `LLMEngine.evaluate` 为 `json_not_object`、`missing_json_keys`（含缺失键名）、`invalid_fields`（含具体字段名）、`evidence_unverified`（含 gate 名）记录 `reason` 与 `attempt/attempts` 安全日志，不输出用户正文或原始响应，保留原重试/错误码/契约；新增质量日志与打包依赖回归测试。全量 1445 tests OK（skipped=1，隔离 GATEWAY_HOME/QDRANT_PATH/GATEWAY_CACHE）、ruff format(425 files)/check、check_overfitting 509 files 0 findings、`--check-contracts`/`--check-config-schema`/隔离 `--check` 均退出 0，wheel METADATA 含 `mem0ai[nlp]<3.0,>=2.2; extra == 'memory'`；未提交、未推送、未修改 utility 仓。

2026-12-21 跨仓协议化收尾（agent-gateway 侧，任务 2a246448de6c457a8df34bc5b38788c9）已完成：配置文件名/环境变量单一来源收口到 `core/conventions.py` 的 `CONFIG_FILE_NAME`/`CONFIG_FILE_ENV`/`GATEWAY_HOME_ENV`/`GATEWAY_CACHE_ENV`——`core/storage.py` 移除 `AGENT_GATEWAY_CONFIG_FILE` 并在 `DATA_FILES` 使用 `CONFIG_FILE_NAME`，`core/config_loader.py` 直接引用 `CONFIG_FILE_NAME`/`CONFIG_FILE_ENV`，`core/config_schema.py` 契约使用两常量，`cli/runtime_contracts.py` 的 `paths.config_file` 由 `CONFIG_FILE_NAME`/`CONFIG_FILE_ENV`/`GATEWAY_HOME_ENV` 生成，`core/paths.py` 共用 env/default 常量，源码已无散落的 `agent-gateway.yaml`/`GATEWAY_CONFIG` 字面量；新增 `docs/contracts.md`（所有权与依赖边界、16 契约与 manifest 顺序、导出/校验命令、变更同步清单与门禁、`contract_version`/256 KB 约束、单一来源常量、消费方只读契约不扫源码），CLAUDE.md 架构边界与 README 双语已链接。重导 contracts/ 无差异；全量 1440 tests OK（skipped=1，隔离 GATEWAY_HOME/QDRANT_PATH）、ruff format(424 files)/check、check_overfitting 508 files 0 findings、`--check-contracts`/`--check-config-schema`/隔离 `--check` 均退出 0；未提交、未推送、未修改 utility 仓。

2026-12-21 跨仓协议化 P9 最终审查与回归（agent-gateway 侧，含 248a 跨仓配置缺口）已完成：两轮审查发现并修复——快照续跑在热层目录缺失时按空库续跑、分片按 `\n` 解析避免 U+2028/U+2029 拆行、失败快照重导先归档旧目标到 `.trash` 再重建、`_swap_paths` 异常事务回滚、校验补齐顶层 shard 列表/`collection_names`/点数与 shard 字段、续跑校验现有分片 sha/计数、恢复 batch_size 校验与 400 状态、`snapshot_status` 增 `failed`、API restore 错误码补 `snapshot_incomplete`、`archive.intervalHours: 0` 调度器直接 disabled 不再紧循环、2 个 `core.config` 注释/重复读取清理、quality 契约不调用运行时 health、`env.json` 扫描补齐 standalone env、移除 `check_overfitting.py` 的 utility 私有 denylist 默认路径；248a：`server.proxy.clientAccel/clientText` YAML 适配器将 `replaceDefaults`/`replace_defaults` 映射为 `replace_defaults`，`ClientAccel`/`ClientText` 暴露该字段，schema/契约同步。新增/更新回归测试；全量 1439 tests OK（skipped=1，隔离 GATEWAY_HOME/QDRANT_PATH）、ruff format/check、check_overfitting 507 files 0 findings、`--check-contracts`/`--check-config-schema`/隔离 `--check` 全退出 0；未提交、未推送、未读取 utility 仓或宿主配置/数据。

2026-12-21 跨仓协议化 P5+P6+P7+P8（agent-gateway 侧）已完成并收口：新增 `contracts/memory.json`、`proxy.json`、`quality.json`、`summarize.json`、`mesh.json` 并扩展 `data.json`/`prompts.json`/`runtime.json`/`conventions.json`/`config.json`/`api.json`；新增记忆快照导出/校验/恢复模块与离线 CLI（`services/memory/snapshot.py`，entries 键 `memorySnapshot`，归档目录 `snapshots/memory`，锁/超时/点数/身份错误码登记 conventions），新增调度只读状态 `/api/memory/schedules` 与 `/api/memory/snapshot/export|restore`；P8 配置收口为统一 `core.config` accessor（env→yaml→default，默认路径派生，settings 不再因缺 env 抛错，proxy_config/env_builder 共用入口）；embedder 已知模型目录、prompt sha256、runtime 固定标识/健康期望/readySignals、read_attempt `truncated` 已写入契约。新增 `tests/test_memory_snapshot.py`、`test_extended_contracts.py`、`test_config_unified.py`，全量 unittest、ruff format/check、check_overfitting、契约导出/自检/配置 schema 自检/隔离 check 均通过；未提交、未推送、未读取 utility 仓或宿主配置/数据。

2026-12-21 跨仓协议化 P2+P3+P4（agent-gateway 侧）已完成：新增 `core/config_schema.py`（覆盖全部配置读取键 361 个，含 `search.*` 全部键与 `_YAML_FALLBACKS` 映射、owner/writable_by/shared、约束与默认值；`discover_config_keys()`/`unregistered_config_keys()` 与 `--check-config-schema` 检出未登记键），导出 `contracts/config.json`、`contracts/api.json`（36 条 HTTP 路由，覆盖 MCP REST/mesh/proxy 与 health/SSE 例外）、`contracts/tools.json`（24 个静态 MCP 工具，从真实 MCPServer 注册内省，错误码全部登记 conventions，默认值同源 `arg_default`）、`contracts/graph-protocol.json`（JSONL 操作/响应字段、reason 码、项目 config.json 与 stateDir 规则）与 `contracts/runtime.json`（`runtime/<service>.json`、健康/端口/轮询字段）；新增路由规格模块 `services/mcp/server_rest_spec.py`、`services/proxy/proxy_routes_spec.py` 并让 `services/mesh/api.py` 与 `server.py`/`token_proxy.py` 由规格建路由；移除 `services/graph/analysis.py` 的 `.utility` 遗留跳过与 `tests/test_no_host_coupling.py` 白名单；`conventions.py` 登记 `skipped_large` reason；新增 `tests/test_config_contract.py`、`tests/test_api_contract.py`、`tests/test_tools_contract.py`、`tests/test_runtime_contracts.py`，更新 `tests/test_contracts_sync.py` 与文档。验证：全量 1399 tests OK（skipped=1，隔离 GATEWAY_HOME/QDRANT_PATH）、ruff format 413 files、ruff check 通过、check_overfitting 491 files 0 findings、contracts 导出 11 文件（最大 config.json 187708 bytes，均 ≤256KB）、`--check-contracts`/`--check-config-schema`/隔离 `--check` 均退出 0。未提交、未推送、未读取 utility 仓或宿主配置/数据。

2026-12-21 跨仓协议化 P1「全局协议」（agent-gateway 侧）已完成：新建 `core/conventions.py`（错误码命名空间注册表与 HTTP 状态映射、成功/错误信封、分页/截断校验、UTC RFC3339 毫秒时间、trace_id 校验/生成、contract_version 检查、健康状态枚举、配置优先级、命名/序列化与安全/健康/锁原子写/日志协议常量），导出 `contracts/conventions.json` 并列入 manifest（6 个契约）；接入 `core/trace_context.py`、`core/log_utils.py`、`services/mcp/server_rest.py`、`services/mcp/server.py`、`services/mcp/server_memory.py`、`services/mesh/{models,api,tools,registry}.py`、`services/quality/types.py`、`services/read/read_service.py`、`services/graph/{indexer,tools}.py`、`services/proxy/proxy_models.py`；新增 `tests/test_conventions.py`，更新 `tests/test_contracts_sync.py`、README 双语与 CLAUDE 契约。验证：全量 1361 tests OK（skipped=1，临时隔离 GATEWAY_HOME/QDRANT_PATH）、ruff format 403 files、ruff check 通过、check_overfitting 476 files 0 findings、`--check-contracts` / `--export-contracts --contracts-out contracts` 后 `--check-contracts` 均退出 0。未提交、未推送、未读取 utility 仓或宿主配置/数据。

2026-12-21 跨仓协议化 P0（agent-gateway 侧）已完成：`cli/contracts.py` 新增 `CONTRACT_VERSION = 1`、每个契约文件顶层 `contract_version: 1`（保留 graph `schema_version: "1"`）、固定顺序 `manifest.json` 与不写已提交文件的 `check_contracts()`；`cli/minod.py` 新增 `--check-contracts`（ok/差异明细，返回 0/1）；重新导出 contracts/；新增 `tests/test_contracts_sync.py` 并扩展 `tests/test_no_host_coupling.py` 禁止 `Sources/Gateway`、`../utility`；README 双语与 CLAUDE 契约同步。验证：定向 10 tests OK、全量 1349 tests OK（skipped=1）、ruff format 401 files、ruff check 全过；未提交、未推送、未读取 utility 仓。

2026-12-21 归档条目物理迁出热层已完成（按用户修正：不做开关、默认始终开启）：归档 pass 每次无条件把热层归档点复制到同存储 `<hot>_archive` collection、校验 payload 后删除热层点；`memory_get`、状态设置/恢复、supersede、processed 位与 purge 均感知归档层，恢复 active 时带向量搬回热层并自愈双份残留；`GET /api/memories/archive` 返回 `{hot_archived, archive_points}`，`POST /api/memories/archive` 仅接受 `{"action":"run"}` 或 `{"action":"rollback"}`（rollback 全部失败返回 500）；无配置文件键、无开关字段。未提交。隔离全量 1345 tests OK（skipped=1）、ruff 400 files、overfitting 460 files 0 findings、check/contracts 通过；Lume VM utility-env 实跑 remember→status archived→run 默认迁出→memory_get→恢复 active→recall→再次归档 run→重启持久化→rollback→再 run 全通。生产已随 utility 1.3.15 部署（15:27 打包、15:30 启动，包内 wheel 含 `rollback_relocated`/`archive_collection_name` 与 `/api/memories/archive`，无 `archive_relocate` 键）。

2026-12-21 孤儿包 jusText 3.0.2 移除已完成：确认 `.venv` 无非 extra 反向依赖、`src`/`tests`/`scripts` AST 扫描无 import、`project_lookup` no_match；将 `justext` 包目录（含 `__pycache__`）与 `justext-3.0.2.dist-info` 整体移入 `~/.Trash/justext-removal-20261221-094843/`（未用 pip uninstall）；移除后 `.venv/bin/pip check` 通过、`python -c "import justext"` 失败（ModuleNotFoundError）、trafilatura 2.4.0 真实 `extract_article` 正常（保留标题并绝对化相对链接）、unittest 1332 OK（skipped=1）、ruff format/check 399 files、check_overfitting 458 files 0 findings、隔离 `--check` 与 contracts diff 退出码 0；未触碰宿主生产 venv 与 utility `Sources/Gateway/constraints.txt`；1.3.12 部署后宿主会话已同步生产 venv 并移除 jusText，utility constraints 待下次打包刷新；未提交、未推送。

2026-12-21 主版本/上限阻断项追加升级已完成：按顺序逐项安装并验证 huggingface_hub 2.8.0、posthog 8.19.1、cryptography 51.0.1、sse-starlette 4.0.1、flatbuffers 26.12.11、tree-sitter 0.27.0（`pyproject.toml` 约束改为 `>=0.27,<0.28` 并以 `pip install --no-deps -e .` 刷新元数据）；每项均通过全量 unittest 1332 OK（skipped=1）、ruff format/check（399 files）、check_overfitting（458 files 0 findings）、隔离 `--check`、contracts diff、pip check 与 pip-audit（0 漏洞），并完成 fastembed 离线嵌入/顺序维度、mem0 初始化与遥测禁用、PyJWT RS256/ES256、真实 MCP SSE 启停与 24 工具、onnxruntime/fastembed/rerank（3 tests OK）、graph 137 tests + graph index 专项验证；protobuf 6.33.6 被 mem0ai 2.2.1 `protobuf<7.0.0` 阻断、tokenizers 0.23.3 被 fastembed 0.10.0 `tokenizers<1.0` 阻断、jusText 3.0.2 为孤儿保持不动；无失败与回滚，未提交、未推送、未触碰生产 venv 与生产数据。

2026-12-21 开发环境非破坏性依赖升级已完成：按批 1（安全补丁 filelock 4.7.0、lxml-html-clean 0.4.8、lxml 6.2.1）、批 2（补丁 PyYAML 6.0.5、numpy 2.5.5、pydantic 2.14.4、pydantic_core 2.50.5、qdrant-client 1.20.1 及补丁传递依赖，新增 python-dotenv 1.2.4）、批 3（次要 httpx 0.29.0、mcp/mcp-types 2.4.0、uvicorn 0.58.0、starlette 1.11.2、trafilatura 2.4.0、fastembed 0.10.0、backports.zstd 1.9.0 及次要传递依赖，新增 pydantic-settings 2.16.4）精确版本安装到 `.venv`；posthog 7.x、cryptography 50.x、sse-starlette 3.x、flatbuffers 25.x、huggingface_hub 1.x、protobuf 6.x、tokenizers 0.x、tree-sitter 0.26.x、jusText 3.x 保持原版本。每批后全量 unittest 1332 OK（skipped=1）、ruff format/check（399 files）、check_overfitting（458 files 0 findings）、隔离 `--check` 与 contracts diff（退出码 0）、`pip check` 均通过；批 3 专项验证 fastembed 384 维/顺序、qdrant-client 本地存储、trafilatura 2.4 `extract_article` 与真实 MCP server 启停/工具列表通过；`pip-audit` 0 漏洞。未提交、未推送、未触碰生产 venv 与生产数据；无失败批次与回滚。

2026-12-19 任务 29（剩余工作区路径占位清理）已完成：将 3 个计划文档与 1 个测试中的旧工作区目录名替换为 `demo-workspace`（共 12 处，测试断言仍通过）；将 `scripts/check_overfitting.py` 第 23-24 行两条具体路径正则合并为通用模式 `(?:~|\$HOME)/Documents/(?!demo-workspace(?:/|\b))`，保留对用户主目录 `Documents` 下个人路径的检测且不误报已替换的 `demo-workspace` 文档，同时消除扫描器自身误报；按 `git ls-files -co --exclude-standard` 扫描全部文本文件（不限扩展名，492 路径中 491 个文本文件）确认映射源词与旧工作区目录名残留 0；utility 默认/扩展词表扫描 P0 均由 2/3 降至 0（P2=60 不变，退出码 1 由既有 P2 导致）；全量 unittest 1314 OK（skipped=1）、ruff format/check、仓库 check_overfitting、隔离 `--check` 与 contracts diff 退出码均 0；未提交、未改历史、未主动写生产。

2026-12-19 任务 28（工作树私人信息替换为合成占位）已完成：按用户提供的映射顺序扫描当前工作树 tracked+untracked 文本文件，共替换 21 个文件（原命中 22 个，含扫描器自身 regex 1 个保留未动）；同步 `src/agent_gateway/services/mcp/server.py` 的 `SERVER_NAME="demo-mcp"` 与注释、`tests/test_memory_episode.py` 的合成项目值、README 双语、`pyproject.toml`、`LICENSE` 与计划文档/证据文档；未提交、未改 Git 历史、未写生产，已有未提交改动保留。utility 扫描默认词表 P0 由 91 降至 2，扩展词表 P0=3，均来自 `scripts/check_overfitting.py` 第 23-24 行自身检测 regex，属扫描器自身误报；`scripts/check_overfitting.py` regex 按要求未改；全量 unittest、ruff format/check、check_overfitting、隔离 `--check` 与契约 diff 全部通过。

2026-12-19 任务 27（锚点命题类型补强：一次性对象反应与议题主张排除）已完成代码、提示词、合成回归与文档同步；未提交、未写生产。在 `anchor_validate` 双语提示词、`facts.py` 共享 schema 及 `fact_classify`/`entity_extract`/`contradiction` 必要处补充：来源描述主体在特定语境下对某个具体对象、主题或事项的一次性反应、顾虑、计划、判断、评价或选择属于情境句或当前状态，不得由单次对象语境自行升级为“持久”“长期”或“一贯”属性，除非来源直接以跨情境的一般属性或倾向陈述它而非针对当时对象；主体针对某个具体议题、对象或事项提出的观点、理论、概念、原则或设计主张属于议题内容或情境句，即使写成某人认为、理念、长期原则、偏好或标准，也不得由单次分享或讨论语境升格为一般性倾向；长期职责或关系即使限定在具体项目、组织或关系范围或带有起止时间仍可为持久属性，纯当前项目分工或任务归属仅指当次任务中的临时分工与归属；保持 26b 环境清单不含来源直接陈述的长期个人持有/使用物、分件列举仍可成立等通用原则；未写入生产产品名、对象名、场景短语或逐样本反例，新增合成中性回归（对具体对象的单次反应/顾虑 false；直接陈述长期一般倾向 true）。

- 2 个新鲜 `VACUUM INTO` 只读副本验证：27a `examined=86/judged=81/true=48/false=33/unknown=5/failed=0`，环境工具边 false、长期职责含起始边及分件个人器材 true，但第 11 条否定证据被 1 条具体议题设计主张事实引用；27b `examined=86/judged=81/true=41/false=40/unknown=5/failed=0`，13 条否定证据在 self 锚点 active true 引用全部为 0，目标环境工具边与一次性对象反应边均为 false，常住地、家庭、雇主、职业、使用器材、各分件个人器材、主力设备、长期职责含起始边全部 true，开放新维度合成测试 true；按 2 副本上限停止调参并如实记录
- 全量 unittest、ruff format/check、check_overfitting、隔离 `--check` 与契约 diff 全部通过（退出码 0）；提示词/schema/测试/文档已确认无生产数据或逐样本反例；`scripts/overfitting-whitelist.json` 未改动
- utility 提示词副本同步清单：`Sources/Gateway/prompts/{zh-Hans,en}/{fact_classify,entity_extract,contradiction,anchor_validate}.md`（8 个文件，未改 utility 仓）

2026-12-19 任务 26（锚点通用原则补强：环境上下文排除与长期职责/关系细节）已完成代码、提示词、合成回归与文档同步；未提交、未写生产。在 `anchor_validate` 双语提示词、`facts.py` 共享 schema 及 `fact_classify`/`entity_extract`/`contradiction` 必要处补充：机器/系统/配置/操作环境中的软件、工具、终端或设备现状、可用性或清单，以及从场景/操作/问题处理上下文归纳工具使用，属于外部环境上下文而非主体画像，不得因“仅/使用/长期”或对象存在于主体环境判 true，环境清单不含来源直接陈述的主体个人持有物，个人持有物以多项并举、分件或规格细节陈述仍属持久属性，只有来源核心直接以主体自身长期属性/偏好/持有物为陈述重点且非机器或场景现状或操作记录才可满足；长期职责或关系本身及其起止时间、归属等关系细节属持久属性组成部分，不因日期、项目或关系名称自动判为情境句，纯当前项目分工或任务归属仍排除；不写入具体工具名、生产样本或逐样本反例，新增合成中性回归（环境工具现状 false；含日期/项目名称的长期职责与关系 true）。

- 2 个新鲜 `VACUUM INTO` 只读副本验证：26a `examined=86/judged=81/true=35/false=46/unknown=5/failed=0`，13 条否定证据 active true 引用为 0、环境工具边 false、长期职责含起始边 true，但分件个人器材 3 条 false；26b `examined=86/judged=81/true=44/false=37/unknown=5/failed=0`，环境工具边 false、个人器材含分件及 2 条长期职责 true，但剩余第 8 条否定证据被 1 条任务背景事实引用、另有 1 条长期职责起始边 false，分件与偏好等存在模型解释波动；按 2 副本上限停止调参并如实记录剩余
- 全量测试、ruff format/check、check_overfitting、隔离 `--check` 与契约 diff 全部通过；提示词/schema/测试/文档已确认无生产数据或逐样本反例；`scripts/overfitting-whitelist.json` 未改动
- 验证命令与退出码见本轮回执；utility 提示词副本同步清单：`Sources/Gateway/prompts/{zh-Hans,en}/{fact_classify,entity_extract,contradiction,anchor_validate}.md`（8 个文件，未改 utility 仓）

2026-12-19 任务 25（锚点通用原则补强：二手引用与具体对象/职责）已完成：在 `anchor_validate` 双语提示词、共享 schema 及 fact/entity/contradiction 必要处补充二手引用规则（转述/引用其他记忆、记录、标签或他人结论，或把偏好/评价作为当次任务背景、依据、理由引用的，不构成当前来源直接陈述，source_direct 与 source_about_subject 为 false），以及长期持有或使用的具体个人对象、长期职责本身可为画像属性且具体性、单件、并列列举或非聚合表述不构成否定理由的通用原则；外部环境、工具、设备、账号、平台或项目状态的配置、标识、清单、归属或操作记录继续排除；未加入任何生产样本或逐样本反例；新增合成中性回归（任务记录中二手引用偏好 false；来源直接陈述长期个人物品/职责 true），测试仅测字段契约/门控/行为；全量 1314 tests OK（skipped=1），ruff format/check、check_overfitting、隔离 check 与契约 diff 通过；未提交、未写生产。

- 在 2 个新鲜 `VACUUM INTO` 生产只读副本验证，最终 25b `/tmp/gw-anchor-rejudge25b/memory_graph.sqlite`：`examined=86`、`judged=81`、`true=44`、`false=37`、`unknown=5`、`failed=0`、`remaining=0`；第 9 条否定证据已清零（对应事实为 false，理由为任务中二手转述），13 条否定证据中 12 条 active true 引用为 0，剩余第 13 条仍被 1 条 active true 事实引用（模型将环境工具状态视为长期个人工具使用）；常住地、家庭关系、雇主、职业、使用器材、各分件个人器材、主力设备均 true，长期职责 2 条 true、1 条职责起始边 false；按 2 副本上限停止调参并如实记录
- 提示词/schema/测试及本次修订文档已扫描无生产样本/逐样本反例；`scripts/overfitting-whitelist.json` 未改动

2026-12-19 任务 24（锚点提示词/共享 schema 泛化判定树重写）已完成：删除生产样本短语与逐样本反例，提示词与共享 schema 仅保留来源性质→命题类型→归属→脱离语境画像价值通用判定树；测试仅保留字段/占位符契约、门控解析、失败闭合、分块、写入与回填接入及合成中性行为回归；全量 1313 tests OK（skipped=1），ruff format/check、check_overfitting 0 findings、隔离 check 与契约 diff 通过；未提交、未写生产。

- 在 3 个新鲜 `VACUUM INTO` 生产只读副本上限内验证，最终副本 `/tmp/gw-anchor-rejudge24c/memory_graph.sqlite`：`examined=86`、`judged=81`、`true=37`、`false=44`、`unknown=5`、`failed=0`、`remaining=0`；13 条用户否定证据中 12 条在 self 锚点 active true 事实中的引用为 0，剩余 1 条为任务语境中引述的偏好，模型仍按一般性偏好接受；常住地、家庭关系、雇主、职业、使用器材、主力设备等关键真事实为 true；部分单件个人器材与职责边被模型以外部环境/项目归属判为 false；已按上限停止调参，剩余项如实记录回执
- `scripts/overfitting-whitelist.json` 未新增压制项；提示词/共享 schema/测试已扫描无生产样本或逐样本反例
- utility 提示词副本同步清单：`Sources/Gateway/prompts/{zh-Hans,en}/{fact_classify,entity_extract,contradiction,anchor_validate}.md`（8 个文件，未改 utility 仓）

2026-12-19 任务 21-23（记忆锚点来源校验与画像门控）已完成：`anchor_validation` 严格校验 `subject_bound`、`session_independent`、`source_direct`、`source_about_subject`、`personal_attribute`、`stable_general`、`profile_value` 与非空来源文本/`anchor_reason`，任一缺失/为假/未知/异常 fail-closed；来源记忆 title/context/fact 纳入独立复核，写入与回填重判路径读取来源、分块不截断；共享 schema 与双语提示词保持开放判据、无维度或关键词白名单；任务 21-23 阶段全量测试、ruff format/check、check_overfitting、隔离 check 与契约 diff 均通过；未提交、未写生产。

2026-12-19 任务 20（锚点事实来源记忆校验）已完成：`anchor_validate` 输入加入来源记忆 `title/context/fact`，新增 `source_direct` 门控（须同时 `subject_bound=1`、`session_independent=1`、`source_direct=1` 且理由非空）；`backfill_memory_facts.py` 按 edge `metadata.evidence` 读取 `memory_nodes`，写入路径 `entities.store_facts`/`validate_parsed_facts` 支持调用方传入 memory text 或按 `db_path+memory_id` 读取 `memory_nodes`，来源缺失/校验失败失败闭合；大输入按字符预算分批不截断；全量 1310 tests OK，ruff/overfitting 通过；未写生产、未提交。

- 提示词同步 `facts.py` schema 与 `{zh-Hans,en}/{fact_classify,entity_extract,contradiction,anchor_validate}.md`：强调来源核心直接陈述主体持久画像属性；保持维度开放、不新增白名单、不按 category 过滤
- 回归覆盖合成情境与通用属性判定、`source_direct` 门控与缺失来源失败闭合，大输入分批不截断
- `tests/test_anchor_validation.py` 现 17 例；utility 提示词副本清单仍为 `{zh-Hans,en}/{fact_classify,entity_extract,contradiction,anchor_validate}.md`
- 生产只读 dry-run（`--rejudge-anchors --anchor self --active-only --anchor-worthy-only --dry-run --limit 0`）：当前 `examined=86`、`remaining=0`、`truncated=false`、`backup=null`，未写生产

2026-12-19 任务 19（提示词漏网收紧）已完成：`facts.py` 共享 schema 与 `fact_classify`/`entity_extract`/`contradiction`/`anchor_validate` 双语提示词明确只有对主体自身客观状态的陈述才可为 true，指令/要求/规则/规范/风格约束/对助手行为要求即使长期重复也为 false，记忆系统/图谱/数据库元数据（别名归一化、内部标识、存储/签名身份等）为 false；新增 2 例回归（含合成指令/风格与内部元数据漏网 + 正向新维度）；全量 1304 tests OK，ruff/overfitting 通过；未写生产、未提交。

- 未新增任何维度/属性/关键词白名单，不按 category 过滤；`anchor_validate` 与 `fact_classify` 保持开放判据
- 同步 README 双语、CLAUDE 契约、状态与决策记录；utility 提示词副本同步清单仍为 `{zh-Hans,en}/{fact_classify,entity_extract,contradiction,anchor_validate}.md`
- `tests/test_anchor_validation.py` 现 11 例

2026-12-19 任务 18（任务 17 审查修复）已完成：rejudge 失败批次也失败闭合清除旧 `anchor_worthy` 与 metadata 旧 `anchor_reason`；全量 1302 tests OK，ruff/overfitting 通过；未写生产、未提交。

- `backfill_memory_facts.py`：`_run_rejudge_anchors` 对 `_classify_batch` 返回 `ok=False` 的批次同样写入 override（SQL `anchor_worthy=NULL`、`anchor_reason=''`），并清空 metadata 中旧 `anchor_worthy`/`anchor_reason`、置 `anchor_judged=false`；`_apply_classifications` 在 override 且理由为空时 pop 旧 `anchor_reason`
- `anchor_validation.py`：校验结果缺失/异常时 `_resolve` 返回空理由并失败闭合；未配置校验器写入路径同步清空理由
- 新增回归：初始分类批次异常/失败清空旧 true 与 metadata；validation 返回 `None`/坏 JSON 同样清空；`--anchor-worthy-only` 过滤与统计保持正确
- `tests/test_anchor_validation.py` 现 9 例；全量 1302 tests OK（skipped=1）、ruff format/check 通过、check_overfitting 447 files 0 findings

2026-12-19 任务 17（锚点强相关判定开放化与独立校验）已完成代码、提示词、回归测试与文档同步；未提交、未推送、未写生产，生产 368 条重判待确认。

- `facts.py` 共享 schema 与 `fact_classify`/`entity_extract`/`contradiction` 双语提示词删除允许维度/属性类别枚举，改为开放判据并明确任务决定/指令/临时规则/代码配置细节/一次性产出为 false；`anchor_worthy` 不再与 `category` 绑定
- 新增 `anchor_validate` 双语提示词与 `services/memory/anchor_validation.py`：对初次判 true 的候选独立复核主体绑定、会话独立与理由；写入路径 `entities.store_facts` 与 `backfill_memory_facts.py --rejudge-anchors` 接入，校验不可用/异常/缺失时失败闭合；`fact_columns` 要求 true 具备非空 `anchor_reason`
- `backfill_memory_facts.py` 增加 `--active-only`、`--anchor-worthy-only` 以精确重判生产 self 活跃 368 条；dry-run/执行命令见回执
- 新增 `tests/test_anchor_validation.py` 7 例，全量 1300 tests OK（skipped=1）、ruff format/check 通过、check_overfitting 447 files 0 findings
- utility 提示词副本待同步：`Sources/Gateway/prompts/{zh-Hans,en}/{fact_classify,entity_extract,contradiction,anchor_validate}.md`

2026-12-19 任务 15（迁移误合并 P0 修复）已完成代码、回归测试并通过只读生产 dry-run 复核；未提交、未写生产。

- `self_migration._candidate_ids` 收紧为只认 anchors `implicit=1`/`role=self` 或实体 name 规范化命中 user_id/显式 alias/保留名 `self`/v7 旧规范自我名（用户、我、user，大小写归一覆盖 User）；不再按任意 `entity_aliases` 旧别名 `my/me/i/自己` 泛扫
- 新增回归：name=`item_jianhuo_me.xml`、alias=`my` 不进入候选；name 为 用户/我/User/self、user_id 与显式 alias 命名的实体被识别并合并
- 生产库只读 `--dry-run` 候选 4 个（含隐式自我锚点与若干历史别名，不含无关文件实体），dry-run 前后生产库 mtime/size 不变
- 全量 1293 tests OK（skipped=1）、ruff format/check 通过、check_overfitting 443 files 0 findings

2026-12-19 任务 13（任务 12 review 修复）已完成代码、测试与文档同步；未提交、未推送、未写生产，待用户确认。

- `SELF_ENTITY_ID` 改由 `LEGACY_SELF_ENTITY_NAME` 经 `entities.entity_id` uuid5 推导，源码无 UUID 字面量；测试断言与旧规则一致
- 运行期 `anchors.py` 已移除 legacy 代词词表与 ensure 打标，只按 role/source 判定；v7 旧行分类冻结常量集中在 `self_migration.py` 并保持迁移幂等
- CJK 单字 self_ref 改用通用分词边界（`jieba` 懒加载，`memory` extra；缺失回退 Unicode 脚本边界），补 `私立学校` 不命中、`私は学生です` 命中回归
- 全量 1292 tests OK（skipped=1），ruff format/check、check_overfitting 443 files 0 findings、契约无差异、隔离 `--check` 通过

2026-12-19 任务 12（自我锚点跨语种泛化）已完成代码、提示词、迁移脚本、测试与文档同步；未提交、未推送、未写生产，生产需回填/迁移待用户确认。

- 自我锚点改为模型驱动契约：`entity_extract` 双语提示词与共享 schema 定义 `role="self"` 与保留名 `self`，任意语言第一人称表面形式保留为 aliases，代码按角色归一，不再用中英文代词词表作为通用契约
- schema v8 增加 `anchors.role` 与 `entity_aliases.role/source`；规范名改为 `self`，保留兼容旧数据的稳定实体 ID；仅 `role=self_ref` 别名参与召回，泛化标签/身份名只保留精确解析
- 新增 `scripts/migrate_memory_self.py`：合并既有分裂自我锚点（含 `User`、当前 `--user-id`/`GATEWAY_USER_ID` 与显式 `--alias`），保留 `VACUUM INTO` 备份、只读 dry-run、`--limit/--cursor` 分批游标与幂等；实体归并原地更新别名归属，不先删后插
- 新增 `tests/test_self_anchor_language.py` 4 例（多语种抽取归一与召回、旧别名角色与泛化词不误触发、迁移 dry-run/分页/备份/幂等）；全量 1291 tests OK（skipped=1）、ruff、check_overfitting 443 files 0 findings、契约无差异、隔离 `--check` 通过
- 生产库只读查询仍为 schema v7 且存在多个历史分裂自我锚点，需执行迁移脚本；生产未写入

2026-12-19 任务 9（gateway-task7-review P2-1 与 P3 修复）已完成代码、回归测试与文档口径同步；未提交、未推送、未写生产，待用户确认。

- P2-1：MCP `/`、`/mcp` 的 SDK TransportSecuritySettings 校验关闭，Host/Origin 统一由 `remote_token_middleware` 执行；token+LAN Host 可 initialize，无 token 拒绝，evil Origin 403，loopback 非法 Host/Origin 仍拒绝
- P3：advertiseUrl 缺 scheme 告警并忽略；`_hot_source_path` 探测前校验 `meta.json`；kw_fail 连续 3 次转终态死信；启动与 summarize 每轮告警冷同步/关键词死信；consolidation 自动归档按 all-source stale；unknown reconcile 3 次后清理并告警
- 新增 `tests/test_stage8_review_fixes.py` 11 例；状态/决策与 README 双语、`.agent/upgrades.md` 已更新

2026-12-19 任务 7（postfix review P0/P1/P2/P3 修复）已完成代码、回归测试、双语文档与隔离全量验证；未提交、未推送、未写生产，待用户确认。

- P0-1/P1-1/P2-6 rebuild：冷启动与 mem0 `create_col` 别名感知；冷 source 优先配置模型活跃别名 backing，`__rebuild_` 仅排除非活跃候选；单索引默认参数支持临时集合就地重建，支持每轮复用同一 client
- P2-1/P2-5/P3-4 summarize：区分 `kw_fail`（可重试）与 `kw_empty`（终态），全 kw_fail 零产出不标 processed；pending 冷同步第 5 次转死信并告警，空 `source_memory_ids` 不再全局阻断；`fallback_dropped` 保留新写入并计 completed
- P2-2/P2-4：启动与每 1800s 重放 `pending_reconciles`，成功清账失败保留；自动 retention 归档仅全部 source 非 active 才标记冷摘要 stale
- P2-3：有效 token 通过时放行合法 Host（Origin 仍校验）；非回环绑定未配 `server.mesh.advertiseUrl` 启动告警，README 双语与 `.agent/upgrades.md` 已补说明
- P3-1/P3-3/P3-2/P3-5：README 双语补测试入口 `PYTHONPATH=src` 与 `-t .` 要求、前缀部署升级后 `rebuild target=hot`；recent 分页与 evidence 全量保留决策记入 `.agent/decisions.md`
- 新增 `tests/test_stage7_review_fixes.py` 14 例回归；全量 1277 tests OK（skipped=1），ruff format/check、check_overfitting 438 files 0 findings、契约无差异、隔离 `--check` 通过

2026-12-19 阶段 4/5 完成 diff review 剩余 P0/P1/P2/P3 修复与回归测试；未提交，待用户确认。

- rebuild 按真实 collection/目录排除 target/临时名/别名推导 source，hot target 由请求 model_id tag 决定，首次替换以备份集合回滚并返回 source/target
- v7 显式 `functional=0` 与历史多值槽（preference 等）保持多值，slot 关闭/合并/reconcile 统一走 `is_functional`；旧库 `anchor_worthy=NULL` 仅告警与统计，不自动回填（已被 2026-12-21 D1 自动重判取代）
- summarize 冷层失败写待重试账本并阻止 processed，终态跳过（too_short/too_low_quality/kw_fail）不阻塞；entities 重开/恢复按活跃证据重算 supports 并归档 closed/superseded 标记
- 回环绑定同样强制信 Host/Origin；`/api/memories/recent` 改为真实 scroll 分页并容错坏时间戳；测试隔离无条件覆盖外部生产路径并支持直接测试脚本入口；overfitting P0 不可 allow 压制且源码/配置模型名走白名单契约

2026-12-19 阶段 3 完成深度 review P0/P1 修复（3 P0 + 9 P1）与回归测试；未提交，待用户确认。

2026-12-19 完成过拟合收尾、锚点强关联与记忆修正（schema v7）；未提交，待用户确认。

- 锚点事实改为开放描述 + `anchor_worthy`/`anchor_reason`/`functional`，读取只展示 `anchor_worthy=1`，未判定计入 `unjudged_count`
- `remember(supersedes)`/矛盾流程同步关闭仅由退休记忆支撑的 fact 边；同槽或 functional predicate 冲突关闭旧边并 `contradicts+1`
- 新增 `scripts/reconcile_memory_facts.py`，`backfill_memory_facts.py --rejudge-anchors` 支持游标分页与断点续跑
- 未同步项：utility 仓 `Sources/Gateway/prompts/` 副本（本阶段禁止跨仓修改）

2026-12-18 进行双仓清理：死代码/死架构去除、文档整理、README 重写。

- 已移除：legacy `scanner/`（AST + `ast-js`）及 `astExtractor` 入口契约、`services/mcp/search_constants.py`、`anchors._legacy_merge_anchors`、`graph.remove_episode_edges`、`network.all_synapses`、`network_build.sync_episode_updates`、`mesh.transport.Transport` 协议、`quality.types.CONTENT_TYPES`、旧兼容层 `core/config_compat.py` / `core/env_compat.py` / `.utility` 项目路径回退（含 `GATEWAY_CONFIG_FORMAT`、`UTILITY_*` 与 `MODEL_PROXY_SKILL_DEDUP` 别名）以及 `tests/test_config_compat.py`
- 契约重新导出：`contracts/entries.json` 去掉 `astExtractor`，`contracts/env.json` 去掉 `PATH`；utility `Sources/Gateway/` 同步
- 保留：`services/retrieval/observe.py`、`services/summarize/api.py`（及 `tests/test_service_api.py`）、`mesh.transport.Transport` 协议等预留扩展接口
- 文档：CLAUDE.md、environment/domain/memory 索引与 README 双语同步；配置只读 `agent-gateway.yaml`，旧 `config.yaml` / `UTILITY_*` 兼容已移除

## 下一步

1. 生产剩余 127 个单成员候选无合格边，随后续日任务孤立补扫自然重试
2. 分组只由写入侧 `episode_id` 决定；LLM split/merge 治理已于 2026-11-28 彻底移除，不恢复

## 最近完成

- 2026-12-22 生产实体合并候选清理（已授权写入，Utility 1.3.22 部署后）：先备份 `memory_graph.pre-merge-review-20261222223150.sqlite` 再 `reject-blocked --apply` 拒绝 4303 条阻断候选；再备份 `memory_graph.pre-judge-unavailable-20261222223203.sqlite` 重判 260 条 `judge_unavailable`（134 条规则阻断拒绝、55 条高置信不同拒绝、44 条转低置信、5 条自动合并并标 approved、1 条源已合并补拒）；最终候选 1673（全为低置信）、`judge_unavailable=0`、`blocked=0`、`rejected=4516`、`auto=263`、`approved=5`、`rollback=26`。另修复重试 `judge_unavailable` 转自动合并时未把原候选标 approved 的缺陷（`merge_entities(mark_merge_id=...)` 与回填接线），全量 1535 tests OK；该修复尚未部署到生产 wheel。
- 2026-12-22 实体合并候选治理（未提交）：`entity_merge.py` 新增确定性阻断原因与高置信非同一实体写 `decision='rejected'`（`BLOCKED_MERGE_REASONS`/`record_merge_rejection`），候选去重与加载跳过已拒绝/已判定配对，仅 `judge_unavailable` 重试；新增 `merge_candidate_summary`/`list_merge_candidates`/`approve_merge_candidate`/`reject_merge_candidate`/`reject_blocked_candidates` 与 CLI `scripts/review_entity_merges.py`（`summary`/`list`/`approve`/`reject`/`reject-blocked [--apply]`），审查 CLI 写前自动 `VACUUM INTO` 备份、只读命令走只读连接、缺库报错不建库、`approve` 与候选状态同事务并支持已合并恢复；`backfill_memory_facts.py` 同步拒绝语义与跳过已处理配对、修复 `judge_unavailable` 重试计数；新增 `tests/test_review_entity_merges.py`；文档同步 `utility/.claude/docs/architecture/memory-brain.md` 与 `.agent/sandbox.md`；全量 1535 tests OK（skipped=1）、ruff、mypy 385 files、overfitting 518 files 0 findings；隔离端到端实测 `E2E_RESULT PASS`。
- 2026-12-22 关联臂宽泛查询 A/B 复测完成（L3 隔离副本）：取 2026-12-18~22 真实 recall trace 30 条宽泛查询，两臂独立克隆生产 `GATEWAY_HOME`+Qdrant（`MEMORY_NEURON_EVAL_FREEZE=1`、`RECALL_RERANK=0`、`--user-id demo-user`），`scripts/memory_brain_ab.py` 各跑 30 条 0 错误；两臂主结果 30/30 完全一致；related 关闭 67 → 开启 165（新增 121 条）；121 条全部盲审判定（含 3 条人工补判）：强 55 / 弱 56 / 不相关 10，强相关率 45.5%（强+弱 91.7%，噪声 8.3%）；上下文 127540→166263 字符（+30%）；延迟 p50 995→1610 ms、p95 6383→5292 ms（p95 未升高）；结论维持 `memory.neuron.enabled=true`（当前默认/生产已 true，不改配置）；产物 `tests/eval/memory_ab/2026-12-22-broad/{queries.jsonl,arm_off.jsonl,arm_on.jsonl,verdicts.json,judgement.md,report.md}`（gitignored）；隔离副本已移入废纸篓。
- 2026-12-22 基座种子升级 1.8.0 → 1.9.0（14:33 UTC+8）：变更文件 `.agent/rules/engineering.md`（ENG-03 改为「强类型检查」并替换为种子最新规则/禁止/验证三行；ENG-07 后追加 ENG-08「程序化检测」三行，正文与种子逐字一致，其余规则与项目定制不变）、`.agent/profile.yaml`（`seed_version` 1.8.0 → 1.9.0）、`.agent/status.md`（本记录）。跳过项：`protocols/zh/*`、`adapters/zh/*` 属种子协议/适配器层，未复制进项目。冲突：无。回退依据：本次提交 diff（将 `engineering.md` 的 ENG-03 恢复原「类型检查」标题与三行、删除 ENG-08 节，`profile.yaml` 的 `seed_version` 写回 1.8.0，并还原本记录即可回到 1.8.0）。`verify-instantiation.sh`：0 errors / 0 warnings（exit 0），无新增 error/warning。
- 2026-12-21 基座种子升级 1.7.3 → 1.8.0（16:14 UTC+8）：`.agent/profile.yaml` 的 `seed_version` 更新为 1.8.0，旧单值 `agent.platform: claude-code` 迁移为 `agent.platforms: [claude-code]`；10 个技能权威正文迁至 `.agent/skills/<name>/SKILL.md`，`.claude/skills/<name>/SKILL.md` 改为保留 `name`/`description` 的薄指针；项目无 `.claude/rules` 路径规则入口，无路径规则迁移；协作规则新增 COL-09 共享 agent 基线，`init` 技能同步 1.8.0 的共享权威与薄入口要求，`CLAUDE.md` 加载策略技能行改为权威技能经薄入口读取；新增 `requirements.lock` 并声明 `stack.lockfile` 以清零既有 warning。跳过：`protocols/zh/*`、`adapters/zh/*` 属种子协议/适配器层，未复制进项目；未生成的 `ship` 技能不新增；路径规则迁移因项目无入口跳过。冲突：无。回退依据：本次提交 diff（删除 `.agent/skills/` 与 `requirements.lock`，恢复 `.claude/skills/` 正文与 profile 的 `platform`/`lockfile`/`seed_version`、`collaboration.md`/`init`/`CLAUDE.md` 对应行即可回到 1.7.3）。`verify-instantiation.sh`：0 errors / 0 warnings（exit 0）；规则超行处理：本次无超行规则（最长 `documentation.md` 119 行，`collaboration.md` 新增 COL-09 后 73 行，`protocolization.md` 49 行），未删除有效约束。
- 2026-12-21 基座种子升级 1.7.2 → 1.7.3（15:50 UTC+8）：新增 `.agent/rules/protocolization.md`（PRO-01 至 PRO-06，已剥离种子 frontmatter，并加入 `.agent/rules/core.md` 索引），`build`/`review` 技能规则读取加入 `protocolization.md` 并保留项目既有定制，`.agent/profile.yaml` 的 `seed_version` 更新为 1.7.3。跳过：`protocols/zh/protocol.md` 属种子仓库协议层模板，按任务要求不复制进项目；冲突：无（新规则此前不存在，技能仅增量追加规则读取项）。回退依据：本次提交 diff 与 1.7.2 基线（删除 `protocolization.md`、还原 `build`/`review` 规则读取列表与 `core.md` 索引行、`seed_version` 写回 1.7.2）。`verify-instantiation.sh` 结果：0 errors / 1 warnings（既有 `.agent/profile.yaml: stack.lockfile is not declared`）；本次仅 agent 资产变更，未跑全量测试。
- 2026-12-21 基座种子升级 1.7.1 → 1.7.2：新增规则 `.agent/rules/generalization.md`（GEN-01 至 GEN-09 反过拟合与泛化规则）并加入 `.agent/rules/core.md` 索引，`build`/`review` 技能接入读取；本地既有 `.agent/rules/overfitting.md` 保留。`verify-instantiation.sh` 1 error（既有：`.agent/rules/documentation.md` 超 120 行）/ 1 warning（既有：stack.lockfile 未声明）；未提交。
- 2026-12-21 移除孤儿包 jusText 3.0.2：确认无引用后整体移入 `~/.Trash/justext-removal-20261221-094843/`，全套验证通过并更新 backlog/upgrades/decisions/status；当时未触碰生产 venv 与 utility constraints，后由 1.3.12 部署后同步生产 venv 并移除 jusText。
- 2026-12-21 主版本依赖追加升级完成：huggingface_hub 2.8.0、posthog 8.19.1、cryptography 51.0.1、sse-starlette 4.0.1、flatbuffers 26.12.11、tree-sitter 0.27.0（pyproject `>=0.27,<0.28`）；6 项逐项全量验证与专项冒烟通过，protobuf/tokenizers 上游阻断与 jusText 孤儿保持；详见 `.agent/plans/2026-12-21-major-dependency-upgrade.md` 与 `.agent/upgrades.md`。
- 2026-12-19 任务 13 完成：`SELF_ENTITY_ID` 由 `LEGACY_SELF_ENTITY_NAME` 经 `entities.entity_id` uuid5 推导（源码无 UUID 字面量）；运行期移除 legacy 代词词表与 ensure 打标，v7 旧行分类冻结常量集中在 `self_migration.py` 并保持迁移幂等；CJK 单字 self_ref 用通用分词边界（缺失回退 Unicode 脚本边界）并补 `私立学校`/`私は学生です` 回归；`tests/test_self_anchor_language.py` 现 4 例（任务 12 时实际 3 例，报告口径修正），全量 1292 tests OK（skipped=1）、ruff 386 files、overfitting 443 files 0 findings、契约无差异、隔离 `--check` 通过。
- 2026-12-19 任务 12 完成：自我锚点跨语种泛化（role=self 提示词与 schema 契约、schema v8、canonical self、alias role/source、role=self_ref 召回过滤、`scripts/migrate_memory_self.py` 幂等迁移与分批游标）；新增 `tests/test_self_anchor_language.py` 4 例；全量 1291 tests OK（skipped=1）、ruff 386 files 通过、overfitting 443 files 0 findings、契约无差异、隔离 `--check` 通过。
- 2026-12-19 任务 9 完成：P2-1 MCP `/`、`/mcp` 由 `remote_token_middleware` 统一做 Host/Origin（SDK TransportSecuritySettings 关闭二次拦截），新增 token+LAN Host/initialize、无 token、evil Origin 与 loopback 回归；P3 advertiseUrl 缺 scheme 告警忽略、`_hot_source_path` meta 预检、kw_fail 3 次死信与成功清账、死信启动/每轮告警、consolidation all-source stale、unknown reconcile 3 次清理说明；新增 `tests/test_stage8_review_fixes.py` 11 例。全量 1288 tests OK（skipped=1）、ruff 通过、overfitting 439 files 0 findings、契约无差异。
- 2026-12-19 任务 7 完成：postfix review 全部 P0/P1/P2 与可落地 P3 修复（alias 重启、冷重建 source/就地重建、kw_fail 语义、reconcile 重放、远程 Host/token 与 advertiseUrl、冷摘要 stale 全部 source 判定、冷同步死信与空 source、fallback_dropped 终态、测试入口/前缀升级文档）；新增 `tests/test_stage7_review_fixes.py` 14 例。全量 1277 tests OK（skipped=1）、ruff 全过、overfitting 0 findings、契约无差异、隔离 `--check` 通过；生产指纹在全量验证前后一致。
- 2026-12-19 阶段 4/5 完成：rebuild 源/目标推导与可恢复替换、v6→v7 多值槽回填与显式 functional=0、summarize 冷同步待重试账本与终态跳过、entities 重开/恢复活跃证据、实体合并证据重建与受影响 subject 全覆盖、summarize/archive/hot reconcile 待重试与告警、回环 Host/Origin 与 mesh 受信校验、recent scroll 分页与坏时间戳容错、anchors recall 截断原因/剩余量拆分、anchor_worthy NULL 告警与 README/升级文档、测试无条件隔离与直接入口守卫、check_overfitting P0 allow/源码配置模型白名单；新增 `tests/test_stage4_review_fixes.py` 29 例回归。未执行生产回填。
- 2026-12-19 阶段 3 完成：writer 目录/路径归属与排他创建、rebuild 临时集合安全替换与 source 推导、mesh 所有 transport/注册/absorb/inbox 校验与精确 peer origin、远程 Host/Origin 校验、summarize 合法跳过与失败组区分、冷层同步失败可重试、forget 重算/真实错误、archive 分页/扁平 metadata/事实与冷 stale、fact evidence 全量与重开保留、嵌入前缀统一、Qdrant 锁安全清理；全量 1234 tests、ruff、overfitting 434 files、契约导出通过。
- 2026-12-19 阶段 2 完成：过拟合脚本/测试收尾；锚点强关联（schema v7、开放事实描述、`anchor_worthy` 过滤、相关性选择与 truncated/remaining）；记忆修正（supersede 清理、冲突关闭、reconcile 脚本、重判回填）；全量 1197 tests、ruff、overfitting、契约导出与隔离 MCP E2E 通过。
- 2026-12-19 架构整改完成：依赖方向（core 不 import services、领域不 import mcp）、配置入口 `core.config.raw`、数据文件契约 `core/storage.py` + `contracts/data.json`（含 mesh/summarize_last_run/runtime，archive 标记）、神经元质心 `ModelSpec.identity`（tag:维度[:前缀摘要]）与无 tag 旧库维度校验、`tests/test_architecture.py` 导入解析加固；全量 1172 tests、ruff、契约导出通过。
- 2026-12-18 记忆事实 v6 与锚点迭代完成：schema v6、`facts.py`、`entity_merge.py`、锚点过滤/相关性、提示词与 utility 副本一致；生产全量 fact 分类 18182 条、新增活跃 fact 边 23102 条、活跃 fact 19102→42207；全量 1173 tests、ruff、契约导出通过。
- 2026-12-16 质量评分 `kind`/`category`/`types`、`read_url` 付费墙失败分类与文档契约同步。
- 2026-12-11 下线知识卡片；记忆网络零活跃成员清理（12-08）；定向补边与关联臂 A/B（12-07）。
- 2026-11-29 下线 project_notes 整链；tools/list 剩 14 个内置工具（另加 mesh 工具与动态 skill）。

## 已知问题

- 2026-12-19 13:15 运行旧 retention 测试时默认 `GATEWAY_HOME` 触发生产 `memory_graph.sqlite` v7 迁移（备份 `memory_graph.pre-v7-20261219131504.sqlite`）；任务 4/5 全程隔离后复核生产库 mtime/size/sha256 不变（`43ec1f5c...`），生产配置 sha256/size 不变；配置 mtime 变为 13:34:50 但内容哈希未变。
- 旧生产库 `anchor_worthy` 为 NULL 时已由 `consolidation_scheduler` 小时 tick 自动有界重判（`anchor_rejudge.run_auto_rejudge`，失败保持 NULL 并指数退避重试；手动 `scripts/backfill_memory_facts.py --rejudge-anchors` 仅作可选批量恢复）；未判定前事实不计入锚点画像/列表/锚点召回，只计入 `unjudged_count`，首次 recall 与启动日志告警并提示自动重判；本任务未写生产或执行回填。
- 关联检索臂默认开启与 `retrieval-no-fitted-thresholds` 规则存在待评测项（见 `.agent/decisions.md`）。
- 网络层部分阈值仍在代码常量，未全部走 `retrieval.*` 配置。
- `pip-audit` 已入 dev extras；`stack.lockfile: none` 为既有校验 warning。
- `rerank` 依赖模型缓存目录存在；缺失时 `get_reranker()` 返回 `None` 并退回融合排序。

## 最近验证

| 时间 | 命令 | 结果 |
| --- | --- | --- |
| 2026-12-22 | LLM 稳定性改造 + review 修复 | gateway 1508 tests OK（skipped=1）、mypy 381 source files Success、ruff 430 files/check、overfitting 514 files 0 findings、contracts/config schema ok；VM 定向 64 tests OK、mock 7 场景 `GATEWAY_MOCK_E2E_OK`；Utility 1.3.20 部署核验通过 |
| 2026-12-21 | jusText 移除后 `.venv/bin/pip check` / `python -c "import justext"` / trafilatura `extract_article` 冒烟 | pip check 无破损；import 失败 ModuleNotFoundError；extract_article 保留标题与绝对化链接正常 |
| 2026-12-21 | jusText 移除后 unittest/ruff/overfitting/隔离 check/contracts diff | 1332 tests OK（skipped=1）；ruff 399 files；overfitting 458 files 0 findings；check 与 contracts diff 退出码 0 |
| 2026-12-21 | 主版本 6 项逐项全量验证（unittest/ruff/overfitting/隔离 check/contracts diff/pip check/pip-audit） | 每项均 1332 tests OK（skipped=1）、ruff 399 files、overfitting 458 files 0 findings、check/diff 0、pip check 通过、audit 0 漏洞 |
| 2026-12-21 | 主版本专项冒烟（fastembed 离线缓存嵌入、mem0 初始化+遥测禁用、PyJWT RS256/ES256、真实 MCP SSE、fastembed/onnxruntime/rerank、tree-sitter 解析与 graph index/graph 137 tests） | 全部通过；无失败与回滚 |
| 2026-12-21 | `PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -t .`（基线/批1/批2/批3） | 每批均 1332 tests OK（skipped=1）；隔离 GATEWAY_HOME/QDRANT_PATH |
| 2026-12-21 | `.venv/bin/ruff format --check src tests scripts` / `ruff check` | 399 files 已格式化，All checks passed |
| 2026-12-21 | `PYTHONPATH=src .venv/bin/python scripts/check_overfitting.py` | 458 files, 0 findings |
| 2026-12-21 | 隔离 `agent-gateway --check` / `--export-contracts` + `diff -r contracts` | check passed，exit 0；contracts 无差异（每批） |
| 2026-12-21 | 批 3 专项冒烟（fastembed 0.10.0 缓存模型、qdrant-client 1.20.1 本地存储、trafilatura 2.4.0 `extract_article`、真实 MCP server 启停与 `tools/list` 24 工具） | 全部通过；未写生产 |
| 2026-12-21 | `.venv/bin/pip-audit` / `pip check` | No known vulnerabilities found（本地包跳过）；无破损依赖 |
| 2026-12-19 | `PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -t .` | 1314 tests OK（skipped=1），含任务 25 合成中性回归；隔离执行 |
| 2026-12-19 | `.venv/bin/ruff format --check src tests scripts` / `ruff check` | 390 files formatted，All checks passed |
| 2026-12-19 | `PYTHONPATH=src .venv/bin/python scripts/check_overfitting.py` | 447 files, 0 findings |
| 2026-12-19 | 隔离 `GATEWAY_HOME=<tmp> agent-gateway --check` / `agent-gateway --export-contracts` + `diff -r contracts` | check passed，exit 0；contracts 无差异 |
| 2026-12-19 | 2 个新鲜生产只读副本 `VACUUM INTO` 后 `--rejudge-anchors --anchor self --active-only --anchor-worthy-only --limit 0 --classify-batch 40 --concurrency 2` | 最终 25b：examined=86, judged=81, true=44, false=37, unknown=5, failed=0；第 9 条否定证据清零，12/13 引用 0、剩余 1 条；关键真事实多数 true；生产库前后 sha256/mtime 不变 |
| 2026-12-19 | `PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -t .` | 1313 tests OK（skipped=1）；隔离执行 |
| 2026-12-19 | `.venv/bin/ruff format --check src tests scripts` / `ruff check` | 390 files formatted，All checks passed |
| 2026-12-19 | `PYTHONPATH=src .venv/bin/python scripts/check_overfitting.py` | 447 files, 0 findings |
| 2026-12-19 | 隔离 `GATEWAY_HOME=<tmp> agent-gateway --check` / `agent-gateway --export-contracts` + `diff -r contracts` | check passed，exit 0；contracts 无差异 |
| 2026-12-19 | 3 个新鲜生产只读副本 `VACUUM INTO` 后 `--rejudge-anchors --anchor self --active-only --anchor-worthy-only --limit 0 --classify-batch 40 --concurrency 2` | 最终 24c：examined=86, judged=81, true=37, false=44, unknown=5, failed=0；13 条否定证据 12 条引用 0、剩余 1 条；关键真事实多数 true，部分单件个人器材/职责 false；生产库前后 sha256/mtime 不变 |
| 2026-12-19 | `PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -t .` | 1310 tests OK（skipped=1），含任务 20 新增 6 例；隔离执行 |
| 2026-12-19 | 生产只读 `--rejudge-anchors --anchor self --active-only --anchor-worthy-only --dry-run --limit 0` | examined=86，remaining=0，truncated=false，未写生产 |
| 2026-12-19 | `.venv/bin/ruff format --check src tests scripts` / `ruff check` | 390 files formatted，All checks passed |
| 2026-12-19 | `PYTHONPATH=src .venv/bin/python scripts/check_overfitting.py` | 447 files, 0 findings |
| 2026-12-19 | `PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -t .` | 1304 tests OK（skipped=1），含任务 19 新增 2 例；隔离执行 |
| 2026-12-19 | `.venv/bin/ruff format --check src tests scripts` / `ruff check` | 390 files formatted，All checks passed |
| 2026-12-19 | `PYTHONPATH=src .venv/bin/python scripts/check_overfitting.py` | 447 files, 0 findings |
| 2026-12-19 | `PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -t .` | 1302 tests OK（skipped=1），含任务 18 新增 2 例；隔离执行 |
| 2026-12-19 | `.venv/bin/ruff format --check src tests scripts` / `ruff check` | 390 files formatted，All checks passed |
| 2026-12-19 | `PYTHONPATH=src .venv/bin/python scripts/check_overfitting.py` | 447 files, 0 findings |
| 2026-12-19 | `PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -t .` | 1300 tests OK（skipped=1），含任务 17 新增 7 例；隔离执行 |
| 2026-12-19 | `.venv/bin/ruff format --check src tests scripts` / `ruff check` | 390 files formatted，All checks passed |
| 2026-12-19 | `PYTHONPATH=src .venv/bin/python scripts/check_overfitting.py` | 447 files, 0 findings |
| 2026-12-19 | 生产只读 `--rejudge-anchors --anchor self --active-only --anchor-worthy-only --dry-run --limit 0` | examined=368，remaining=0，truncated=false，未写生产 |
| 2026-12-19 | `PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -t .` | 1291 tests OK（skipped=1），含任务 12 新增 4 例；隔离执行 |
| 2026-12-19 | `.venv/bin/ruff format --check src tests scripts` / `ruff check` | 386 files formatted，All checks passed |
| 2026-12-19 | `PYTHONPATH=src .venv/bin/python scripts/check_overfitting.py` | 443 files, 0 findings |
| 2026-12-19 | 隔离 `GATEWAY_HOME=<tmp> agent-gateway --check` / `--export-contracts` | check passed；contracts 无差异（临时目录移到废纸篓） |
| 2026-12-19 | `PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -t .` | 1288 tests OK（skipped=1），含任务 9 新增 11 例；隔离执行 |
| 2026-12-19 | `.venv/bin/ruff format --check src tests scripts` / `ruff check` | 383 files formatted，All checks passed |
| 2026-12-19 | `PYTHONPATH=src .venv/bin/python scripts/check_overfitting.py` | 439 files, 0 findings |
| 2026-12-19 | 隔离 `GATEWAY_HOME=<tmp> agent-gateway --check` / `--export-contracts` | check passed；contracts 无差异（临时目录移到废纸篓） |
| 2026-12-19 | `PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -t .` | 1277 tests OK（skipped=1），含任务 7 新增 14 例；验证前后生产指纹一致 |
| 2026-12-19 | `.venv/bin/ruff format --check src tests scripts` / `ruff check` | 382 files formatted，All checks passed |
| 2026-12-19 | `PYTHONPATH=src .venv/bin/python scripts/check_overfitting.py` | 438 files, 0 findings |
| 2026-12-19 | 隔离 `GATEWAY_HOME=<tmp> agent-gateway --check` / `--export-contracts` | check passed；contracts 无差异（临时目录移到废纸篓） |
| 2026-12-19 | `PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -t .` | 1263 tests OK（skipped=1），含阶段 4/5 新增 29 例；隔离执行，生产库 mtime/size/sha256 不变 |
| 2026-12-19 | `.venv/bin/ruff format --check src tests scripts` / `ruff check` | 381 files formatted，All checks passed |
| 2026-12-19 | `PYTHONPATH=src .venv/bin/python scripts/check_overfitting.py` | 437 files, 0 findings |
| 2026-12-19 | `GATEWAY_HOME=<tmp> QDRANT_PATH=<tmp> agent-gateway --check` / `--export-contracts` | check passed；contracts 无差异（临时目录移到废纸篓） |
| 2026-12-19 | `PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -t .` | 1234 tests OK（skipped=1），标准命令与测试隔离后指纹复核不变 |
| 2026-12-19 | `.venv/bin/ruff format --check src tests scripts` / `ruff check` | 379 files formatted，All checks passed |
| 2026-12-19 | `PYTHONPATH=src .venv/bin/python scripts/check_overfitting.py` | 434 files, 0 findings |
| 2026-12-19 | `GATEWAY_HOME=<tmp> QDRANT_PATH=<tmp> agent-gateway --check` | check passed |
| 2026-12-19 | `--export-contracts --contracts-out <tmp>` | 与 `contracts/` 无差异 |
| 2026-12-19 | `PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -t .` | 1197 tests OK（skipped=1） |
| 2026-12-19 | `PYTHONPATH=src .venv/bin/python scripts/check_overfitting.py` | 433 files, 0 findings |
| 2026-12-19 | 隔离 MCP E2E（临时 HOME/端口/合成库） | `remember`/`supersedes`/`anchor_get`/`anchor_list`/`recall` 通过，旧事实关闭、混合证据保留、生产库未变 |
| 2026-12-19 | `PYTHONPATH=src .venv/bin/agent-gateway --export-contracts --contracts-out <tmp>` | 与 `contracts/` 无差异 |
| 2026-12-19 | `.venv/bin/ruff format --check src tests scripts` / `ruff check` | 通过 |
| 2026-12-19 | `--export-contracts` | contracts 重导出（含 data.json） |
| 2026-12-19 | 隔离 server smoke（临时 HOME/端口 19877） | `/health` ok、initialize ok、tools/list 24 工具 |
| 2026-12-18 | `PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -t .` | 1163 tests OK |
| 2026-12-18 | `.venv/bin/ruff format --check src tests scripts` | 368 files formatted |
| 2026-12-18 | `.venv/bin/ruff check src tests scripts` | 通过 |
| 2026-12-18 | `--export-contracts` | 契约已重导出 |
