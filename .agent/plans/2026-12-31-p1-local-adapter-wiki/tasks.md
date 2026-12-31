# P1 本地参考适配器与 wiki 迁移任务清单

- [x] T1 适配器骨架、预算标定与观测发点（依赖：无，规模：S）
- [x] T2 DocumentStore 本地适配器与 wiki 落盘闭环（依赖：T1，规模：M）
- [x] T3 编译缓存与 wiki 四工具（依赖：T2，规模：M）
- [x] T4 NotesArm 改接与检索 profile 化（依赖：T3，规模：S）
- [x] T5 Extracts 存量迁移与消费者改接（依赖：T3，规模：M）
- [x] T6 核心三端口本地适配器与服务改接（依赖：T1，规模：M）
- [x] T7 运营端口本地适配器与服务改接（依赖：T6，规模：M）
- [x] T8 模型侧端口、契约与双语文档同步（依赖：T5、T7，规模：M）

## 检查点 A（T1-T3）

- [x] 全部单测、mypy strict 与 ruff 通过。
- [x] 隔离环境完成写 claim → 落 `{notes}/wiki/` → 编译 `claims.jsonl` → `wiki_get` 读回闭环。
- [x] 预算超限返回 `budget_exceeded` 与 `next_cursor`，续跑后数据完整。

## 检查点 B（T4-T5）

- [x] `NotesArm` 与 summarize 链路不再访问 `{notes}/Extracts`。
- [x] Extracts 存量按批迁移并输出校验报告；生产副本实跑 796 份 `.md`，29 份编造/部分编造与 792 份无出处标 `stale`，不进入有效检索。
- [x] 检索结果与原路径行为回归对照通过。
- [x] 双租户/双 scope 隔离矩阵通过，无跨租户读写。

## 检查点 C（T6-T8）

- [x] 13 个端口全部由本地参考适配器提供，领域服务不再直连 SQLite/Qdrant/mem0/fastembed/notes。
- [x] 3 个 `storage.port.*` 观测事件在运行时发点且身份字段齐备。
- [x] 两仓契约、双语文档、全量单测与隔离 L3 回归全绿。

## T1 适配器骨架、预算标定与观测发点

**文件**

- 新建：`src/agent_gateway/services/storage/__init__.py`、`src/agent_gateway/services/storage/budgets.py`
- 修改：`src/agent_gateway/core/storage_ports.py:42-101`
- 测试：`tests/test_storage_local_budgets.py`

**接口**

- 消费：`PORT_CAPABILITIES`、`PortCapabilities.require`、`PortCapabilities.validate_budget`、`Event`、`event_fields`（`core/observability.py`）
- 产出：`create_local_storage(context: TenantContext) -> StoragePorts`、`calibrated_budget(port: str) -> PortBudget`、`emit_port_event(kind: str, budget: PortBudget, elapsed_ms: int) -> None`

**验收**

- [x] 13 个端口的 `PortBudget` 数值与 `plan.md` 预算表逐项一致，超限按 `truncation_policy` 拒绝或返回游标。
- [x] `BudgetPolicyError` 与 `CapabilityUnsupportedError` 均返回稳定 `reason_code`、`trace_id`、`request_id`，非法 `trace_id` 被拒绝。
- [x] `storage.port.call`、`storage.port.reject`、`storage.port.budget_exceeded` 三事件字段与 `contracts/storage.json` 一致。

**验证**

- 命令：`.venv/bin/python -m unittest tests.test_storage_local_budgets -v`
- 期望：`OK`，覆盖 13 端口、3 事件、非法诊断字段三类用例。

**依赖 / 规模**：无 / S

- [x] 步骤 1：写失败测试，断言 13 端口预算数值、超限语义与事件字段。
- [x] 步骤 2：运行验证命令，确认失败。
- [x] 步骤 3：实现 `services/storage/budgets.py` 与 `__init__.py`，补 `BudgetPolicyError` 诊断校验与观测发点。
- [x] 步骤 4：运行验证命令，确认通过；运行 `.venv/bin/ruff check src tests scripts` 与 `.venv/bin/mypy`。
- [ ] 步骤 5：等待用户授权提交。

## T2 DocumentStore 本地适配器与 wiki 落盘闭环

**文件**

- 新建：`src/agent_gateway/services/storage/document.py`、`src/agent_gateway/services/storage/wiki.py`
- 测试：`tests/test_storage_wiki_document.py`

**接口**

- 消费：`WikiPage`、`Claim`、`Evidence`、`ClaimStatus`、`Diagnostics`（`core/memory_domain.py`）、`calibrated_budget("DocumentStore")`、`notes_dir(context)`、`bound_scope_id(context)`
- 产出：`LocalDocumentStore.put(page: WikiPage, context: TenantContext | None = None) -> PutResult`、`LocalDocumentStore.get(page_id: str, context: TenantContext | None = None) -> WikiPage`、`LocalDocumentStore.list(scope: ScopeRef, cursor: str = "", context: TenantContext | None = None) -> PageCursorResult`、`render_wiki_page(page: WikiPage) -> str`、`parse_wiki_page(path: Path) -> WikiPage`

**验收**

- [x] 页面写入 `notes_dir(context)/wiki/{确定性布局组织}`，frontmatter 含 `claim`、`confidence`、`source`、`updated`、`status`，`realpath` 不逃逸当前租户/scope 根。
- [x] 跨租户或跨 scope 路径返回 `scope_invalid` 与 `trace_id`，不读写目标路径。
- [x] 单页超过 5 MB 或 131,072 字符时拒绝并返回 `budget_exceeded` 与 `trace_id`；损坏页面改名 `.corrupt-<timestamp>` 且不阻塞其余页。

**验证**

- 命令：`.venv/bin/python -m unittest tests.test_storage_wiki_document -v`
- 期望：`OK`，覆盖落盘、路径逃逸、跨租户拒绝、超限、损坏页五类用例。

**依赖 / 规模**：T1 / M

- [x] 步骤 1：写失败测试，断言 wiki 落盘路径、frontmatter 与超限拒绝。
- [x] 步骤 2：运行验证命令，确认失败。
- [x] 步骤 3：实现 `LocalDocumentStore` 与 Markdown 映射，目录按 `plan.md` 固定布局创建。
- [x] 步骤 4：运行验证命令，确认通过；运行 `.venv/bin/ruff check src tests scripts` 与 `.venv/bin/mypy`。
- [ ] 步骤 5：等待用户授权提交。

## T3 编译缓存与 wiki 四工具

**文件**

- 新建：`src/agent_gateway/services/storage/wiki_tools.py`
- 修改：`src/agent_gateway/services/storage/document.py`、`contracts/tools.json`
- 测试：`tests/test_wiki_tools.py`

**接口**

- 消费：`LocalDocumentStore`、`RetrievalRequest`、`RetrievalResult`（`core/memory_domain.py`）
- 产出：`compile_claims(wiki_root: Path, *, context: TenantContext | None = None, cursor: str = "", batch_size: int = 32) -> CompileResult`、`wiki_search(query: str, *, scope: ScopeRef, context: TenantContext | None = None, limit: int = 5) -> list[RetrievalResult]`、`wiki_get(id_or_path: str, *, context: TenantContext | None = None) -> WikiPage`、`wiki_apply(patch: dict, *, context: TenantContext | None = None) -> WikiPage`、`wiki_lint(scope: ScopeRef, *, context: TenantContext | None = None) -> LintReport`

**验收**

- [x] `claims.jsonl` 按 32 页/批编译并限定当前租户/scope 根，返回 `next_cursor`，续跑后页面数与 claim 数一致。
- [x] `wiki_search` 混合向量、BM25、新鲜度与置信度，校验 `scope` 属于当前租户；`wiki_lint` 检出溯源缺口与矛盾。
- [x] `wiki_apply` 仅改窄范围元数据或综合字段，保留版本与内容哈希，不覆盖用户原始正文，跨租户调用返回 `scope_invalid`。

**验证**

- 命令：`.venv/bin/python -m unittest tests.test_wiki_tools -v`
- 期望：`OK`，覆盖编译续跑、四工具与溯源缺口检出。

**依赖 / 规模**：T2 / M

- [x] 步骤 1：写失败测试，断言编译续跑与四工具行为。
- [x] 步骤 2：运行验证命令，确认失败。
- [x] 步骤 3：实现编译缓存与四工具处理器，导出 `contracts/tools.json`。
- [x] 步骤 4：运行验证命令、`PYTHONPATH=src .venv/bin/python -m agent_gateway.cli.minod --check-contracts` 与 `.venv/bin/mypy`。
- [ ] 步骤 5：等待用户授权提交。

## T4 NotesArm 改接与检索 profile 化

**文件**

- 修改：`src/agent_gateway/services/retrieval/arms/recall.py:569-677`
- 测试：`tests/test_wiki_recall.py`

**接口**

- 消费：`LocalDocumentStore`、`wiki_search`、`RetrievalRequest`、`notes_dir(context)`
- 产出：`NotesArm.search(request: RetrievalRequest, context: TenantContext | None = None) -> list[RetrievalResult]`（内部改走 DocumentStore 端口，不再调用 `os.walk`）

**验收**

- [x] `NotesArm` 源码中无 `os.walk` 笔记目录调用，检索经 `wiki_search` 与 `LocalDocumentStore`，且限定当前租户/scope 根。
- [x] 检索 profile 化按请求 scope 与能力协商选择路径，未注册 scope 返回 `scope_invalid` 与 `trace_id`。
- [x] 与改接前相同合成语料的结果集合对照通过。

**验证**

- 命令：`.venv/bin/python -m unittest tests.test_wiki_recall -v`
- 期望：`OK`，覆盖正常、空目录、未注册 scope 三类用例。

**依赖 / 规模**：T3 / S

- [x] 步骤 1：写失败测试，断言无 `os.walk` 且结果与基线一致。
- [x] 步骤 2：运行验证命令，确认失败。
- [x] 步骤 3：改接 `NotesArm`，保留原有返回类型与排序语义。
- [x] 步骤 4：运行验证命令与 `.venv/bin/mypy`。
- [ ] 步骤 5：等待用户授权提交。

## T5 Extracts 存量迁移与消费者改接

**文件**

- 新建：`src/agent_gateway/services/storage/migrate_extracts.py`
- 修改：`src/agent_gateway/services/summarize/constants.py:27-28`、`refine.py:140-721`、`writer.py:41-176`、`src/agent_gateway/cli/summarize_contract.py:130,185`、`src/agent_gateway/prompts/zh-Hans/decide_merge.md:23`、`src/agent_gateway/prompts/en/decide_merge.md:23`
- 测试：`tests/test_extracts_migration.py`

**接口**

- 消费：`LocalDocumentStore`、`parse_wiki_page`、`compile_claims`
- 产出：`migrate_extracts(source: Path, *, context: TenantContext | None = None, cursor: str = "", batch_size: int = 20) -> MigrationResult`、`wiki_dir(context: TenantContext | None = None) -> Path`

**验收**

- [x] 仅迁移当前租户/scope 的 `notes_dir(context)/Extracts`，备份 `.bak-extracts-migration-<timestamp>` 与目标 wiki 均在同一租户/scope 根内；每批 20 份、30 s 超时，返回 `next_cursor` 可续跑。
- [x] 无 `source` 的条目标 `stale` 并输出校验报告；已知 26 份编造/部分编造与 11 条 stale 单独列出。
- [x] summarize 与提示词不再出现 Extracts 固定路径，写入与检索均经 `wiki_dir(context)` 解析，跨租户源或目标返回 `scope_invalid`。

**验证**

- 命令：`.venv/bin/python -m unittest tests.test_extracts_migration -v`
- 期望：`OK`，覆盖备份、分批续跑、无出处标 `stale` 与消费者路径断言。

**依赖 / 规模**：T3 / M

- [x] 步骤 1：写失败测试，断言备份、分批续跑、校验报告与消费者路径。
- [x] 步骤 2：运行验证命令，确认失败。
- [x] 步骤 3：实现迁移工具并改接所有消费者；在隔离副本上实跑 101 份合成样本校验。
- [x] 步骤 4：运行验证命令、`PYTHONPATH=src .venv/bin/python -m agent_gateway.cli.minod --check-contracts` 与 `.venv/bin/mypy`。
- [ ] 步骤 5：等待用户授权提交。

## T6 核心三端口本地适配器与服务改接

**文件**

- 修改：`src/agent_gateway/services/storage/local_ports.py`（新建）、`src/agent_gateway/services/memory/service.py`、`services/memory/hot.py`、`services/memory/runtime.py`
- 测试：`tests/test_local_core_ports.py`

**接口**

- 消费：`MemoryStore`、`VectorIndex`、`GraphStore` Protocol（`core/storage_ports.py`）、`MemoryRecord`、`RetrievalRequest`
- 产出：`LocalMemoryStore`、`LocalVectorIndex`、`LocalGraphStore`、`create_local_storage(context: TenantContext) -> StoragePorts`

**验收**

- [x] 记忆读写、向量召回与图遍历经对应端口执行，服务层不再直连 SQLite/Qdrant/mem0。
- [x] 能力协商与游标续跑在 64/256 批与 30 s 超时下通过生产规模合成数据对照。
- [x] 调用超限返回 `budget_exceeded` 与 `next_cursor`，续跑后记录数一致。

**验证**

- 命令：`.venv/bin/python -m unittest tests.test_local_core_ports -v`
- 期望：`OK`，覆盖读写、召回、图遍历与超限续跑。

**依赖 / 规模**：T1 / M

- [x] 步骤 1：写失败测试，断言端口调用与基线结果一致。
- [x] 步骤 2：运行验证命令，确认失败。
- [x] 步骤 3：实现三端口本地适配器并改接记忆服务。
- [x] 步骤 4：运行验证命令与 `.venv/bin/mypy`。
- [ ] 步骤 5：等待用户授权提交。

## T7 运营端口本地适配器与服务改接

**文件**

- 修改：`src/agent_gateway/services/storage/local_ports.py`、`src/agent_gateway/services/memory/write_sync.py`、`services/scheduler/worker.py`、`services/quality/`
- 测试：`tests/test_local_ops_ports.py`

**接口**

- 消费：`Outbox`、`SchedulerLease`、`UsageStore`、`QualityStore`、`ProjectGraphStore` Protocol
- 产出：`LocalOutbox`、`LocalSchedulerLease`、`LocalUsageStore`、`LocalQualityStore`、`LocalProjectGraphStore`

**验收**

- [x] Outbox 幂等键、租约防重入、用量与质量写入、项目图查询经对应端口执行。
- [x] 幂等重试不产生重复记录，租约过期由心跳与认领逻辑恢复。
- [x] 游标续跑在 64/256 批下完成全量对账，计数一致。

**验证**

- 命令：`.venv/bin/python -m unittest tests.test_local_ops_ports -v`
- 期望：`OK`，覆盖幂等、租约与游标续跑。

**依赖 / 规模**：T6 / M

- [x] 步骤 1：写失败测试，断言端口调用与幂等/租约语义。
- [x] 步骤 2：运行验证命令，确认失败。
- [x] 步骤 3：实现五端口本地适配器并改接对应服务。
- [x] 步骤 4：运行验证命令与 `.venv/bin/mypy`。
- [ ] 步骤 5：等待用户授权提交。

## T8 模型侧端口、契约与双语文档同步

**文件**

- 修改：`src/agent_gateway/services/storage/local_ports.py`、`src/agent_gateway/core/embedder.py` 相关调用方、`contracts/*.json`、`docs/zh/`、`docs/en/`、`utility/docs/{zh,en}/`、`utility/Sources/Gateway/*.json`
- 测试：`tests/test_p1_contracts_sync.py`

**接口**

- 消费：`Embedder`、`Reranker`、`Policy`、`BlobStore` Protocol
- 产出：`LocalEmbedder`、`LocalReranker`、`LocalPolicy`、`LocalBlobStore`、`create_local_storage(context: TenantContext) -> StoragePorts`

**验收**

- [x] 13 个端口全部可经 `create_local_storage` 获取，领域服务直连存储调用为 0（AST 测试守卫）。
- [x] 3 个 `storage.port.*` 事件在运行时发点且身份字段完备；契约导出逐字节一致，两仓 19 JSON 一致。
- [x] 双租户/双 scope 隔离矩阵通过，wiki 与 `claims.jsonl` 无交叉可见；双语文档同步 wiki 路径、工具与迁移说明，符合 DOC-20 与 `check-docs.py`。

**验证**

- 命令：`.venv/bin/python -m unittest discover -s tests -t .`、`.venv/bin/ruff check src tests scripts`、`.venv/bin/ruff format --check src tests scripts`、`.venv/bin/mypy`、`PYTHONPATH=src .venv/bin/python -m agent_gateway.cli.minod --check-contracts`、`PYTHONPATH=src .venv/bin/python scripts/check_docs.py`、`PYTHONPATH=src .venv/bin/python scripts/check_overfitting.py`；utility 侧 `python3 scripts/check-docs.py`、`python3 scripts/check-overfitting.py`、`python3 scripts/check-doc-contracts.py`、`bash scripts/run-tests.sh`
- 期望：全部退出码 0；隔离 L3 环境完成 wiki 闭环与 Extracts 迁移对照，日志无 ERROR/Traceback。

**依赖 / 规模**：T5、T7 / M

- [x] 步骤 1：写失败测试，断言 13 端口齐备、无直连存储、观测事件与契约一致。
- [x] 步骤 2：运行验证命令，确认失败。
- [x] 步骤 3：实现四端口并同步契约、双语文档与跨仓文件。
- [x] 步骤 4：按 sandbox 规则建一次性隔离环境完成 L3 回归，再运行全部验证命令确认通过。
- [ ] 步骤 5：等待用户授权提交与推送。
