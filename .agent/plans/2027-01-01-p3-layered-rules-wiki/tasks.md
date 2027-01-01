# P3 分层规则沉淀与 wiki 三种检索模式任务清单

- [x] T1 Claim 模型与编解码扩展（依赖：无，规模：S）
- [x] T2 规则文件读取与规则 claim 编译（依赖：T1，规模：M）
- [x] T3 存量 claims 默认值迁移（依赖：T1，规模：M）
- [x] T4 wiki_search 接入三种检索模式（依赖：T1，规模：M）
- [x] T5 规则权威裁决与有效期过滤（依赖：T2、T4，规模：M）
- [x] T6 契约同步与双语文档（依赖：T3、T5，规模：M）
- [x] T7 隔离 E2E 与性能/回滚验证（依赖：T6，规模：M）

## 检查点 A（T1-T4，MVP）

- [x] 全量单测、ruff、mypy、check_docs、check_overfitting 全绿
- [x] 合成数据上规则 claim 编译与 personal/authorized/global 三种模式均通过，观测事件与四项身份字段断言通过，可独立回滚

## 检查点 B（T5-T7，完整版）

- [x] 7128 条存量 claims 迁移 0 错误、可续跑、备份可回滚；六类故障注入有确定 `reason_code`
- [x] 两仓契约逐字节一致，隔离 E2E 输出 `P3_RULES_E2E_OK`，`trace_id` 全链路可串，10 倍数据 P95 在预算内

---

### T1 Claim 模型与编解码扩展

**文件**

- 修改：`src/agent_gateway/core/memory_domain.py:174-183`
- 修改：`src/agent_gateway/services/storage/wiki.py:83-127`
- 测试：`tests/test_p3_claim_authority.py`

**接口**

- 消费：`Claim`、`ClaimStatus`、`Evidence`、`Diagnostics`（`core/memory_domain.py`）
- 产出：`Claim(..., authority: str = "page", valid_from: str = "", valid_until: str = "")`；`_encode_claim(claim: Claim) -> dict[str, Any]` 输出三字段；`_decode_claim(raw: dict[str, Any], body: str = "") -> Claim` 对缺字段补固定默认值 `authority="page"`、`valid_from=""`、`valid_until=""`

**验收**

- [x] 新字段序列化后经 `parse_wiki_page` 往返一致，空有效期表示无期限
- [x] 缺三字段的旧格式 claim 解码后得到固定默认值，不抛异常
- [x] `authority` 仅接受 `"page"` 或规则层级 id（≤32 字符），非法值拒绝并记 `scope_invalid`

**验证**

- 命令：`PYTHONPATH=src .venv/bin/python -m unittest tests.test_p3_claim_authority`
- 期望：OK，3 项新增测试通过

**依赖 / 规模**：无 / S

- [x] 步骤 1：写失败测试，断言旧格式解码补默认值、新字段往返一致
- [x] 步骤 2：运行验证命令确认失败
- [x] 步骤 3：扩展 `Claim` 与 `_encode_claim` / `_decode_claim`，固定默认值与格式校验
- [x] 步骤 4：运行验证命令确认通过

### T2 规则文件读取与规则 claim 编译

**文件**

- 新建：`src/agent_gateway/services/storage/wiki_rules.py`
- 消费：`src/agent_gateway/services/summarize/summary_rules.py:44-49,203,365-380`
- 测试：`tests/test_p3_claim_authority.py`

**接口**

- 消费：`rule_levels(context) -> tuple[RuleLevel, ...]`、`_load_rules_entries(level) -> tuple[list[dict[str, Any]], Path]`、`skills_rules_dir() -> Path`
- 产出：`compile_rules_to_wiki(rules_root: Path, wiki_root: Path, *, context: Any = None, cursor: str = "", batch_size: int = 32, trace_id: str = "") -> CompileResult`，把每个层级的 `norms_<level>.md` 条目转成 `wiki/Rules/norms_<level>.md` 页面上的 claim，带 `scope`、层级 `authority`、空有效期、指向规则文件的 `source` 与 `evidence`

**验收**

- [x] 规则文件不存在或为空时返回空规则 claim，不写半截规则页、不影响存量 wiki
- [x] 单文件 >5 MB 时拒绝加载并返回 `truncated=true` 与 `remaining_bytes`，按条目偏移游标续跑
- [x] 同一规则文件重复编译幂等，页面 `content_hash` 与 claim 数不变

**验证**

- 命令：`PYTHONPATH=src .venv/bin/python -m unittest tests.test_p3_claim_authority`
- 期望：OK，规则编译 3 项测试通过

**依赖 / 规模**：T1 / M

- [x] 步骤 1：写失败测试覆盖空规则文件、5 MB 超限续跑与重复编译幂等
- [x] 步骤 2：运行验证命令确认失败
- [x] 步骤 3：实现 `compile_rules_to_wiki`，按 `_load_rules_entries` 解析并写规则页
- [x] 步骤 4：运行验证命令确认通过

### T3 存量 claims 默认值迁移

**文件**

- 新建：`scripts/migrate_claim_authority.py`
- 测试：`tests/test_p3_claim_authority.py`

**接口**

- 消费：`wiki_tools.compile_claims`、`wiki_tools.COMPILE_BATCH=32`、`wiki.py:parse_wiki_page`、`provenance.py`
- 产出：`migrate_claim_authority.py --wiki-root <path> --dry-run|--apply --limit <n> --cursor <cursor>`；`--apply` 前生成唯一备份 `.bak-p3-claim-authority-<时间戳>-<随机后缀>`；输出 JSON 含 `updated`、`remaining`、`next_cursor`、`backup`

**验收**

- [x] 7128 条存量 claims 全部补 `authority="page"`、`valid_from=""`、`valid_until=""`，0 错误、0 丢弃
- [x] `--dry-run` 零写盘且输出 `pending`/`remaining`/`next_cursor`/`reason_code`；`--apply` 中断后按 `next_cursor` 续跑幂等，每批恰 1 条 `storage.port.call` 且四项身份字段齐全
- [x] 备份含 `<backup>/wiki` 与 `<backup>/.wiki-cache`，逐文件 SHA-256 与原文件一致

**验证**

- 命令：`PYTHONPATH=src .venv/bin/python -m unittest tests.test_p3_claim_authority` 与隔离副本 `PYTHONPATH=src .venv/bin/python scripts/migrate_claim_authority.py --wiki-root <隔离副本> --apply --limit 32`
- 期望：OK，迁移后 `remaining=0` 且备份哈希一致

**依赖 / 规模**：T1 / M

- [x] 步骤 1：写失败测试覆盖 dry-run 无写、分批游标续跑与备份哈希
- [x] 步骤 2：运行验证命令确认失败
- [x] 步骤 3：实现迁移脚本与唯一备份、游标、幂等写入
- [x] 步骤 4：在隔离副本实跑 40 批迁移并确认 `remaining=0`
- [x] 步骤 5：运行验证命令确认通过

### T4 wiki_search 接入三种检索模式

**文件**

- 修改：`src/agent_gateway/services/storage/wiki_tools.py:430-522`
- 测试：`tests/test_p3_claim_authority.py`

**接口**

- 消费：`core/scope.py:scope_filter_for(principal, mode, connection=None, *, active_scope_id=None) -> ScopeFilter`、`ScopeFilter.can_read(scope_id) -> bool`、`core/memory_domain.py:AccessPolicy`
- 产出：`wiki_search(query: str, *, scope: ScopeRef, context: Any = None, limit: int = 5, trace_id: str = "", access: AccessPolicy | None = None, mode: str = "authorized", cursor: str = "") -> list[RetrievalResult]`

**验收**

- [x] `personal` / `authorized` / `global` 三种模式按 `ScopeFilter.readable_scope_ids` 过滤页面，越权请求返回 `scope_forbidden` 且不扩大范围
- [x] 请求 `limit > 20` 按 20 处理并返回 `truncated=true`；候选池 >500 返回 `next_cursor` 可续跑
- [x] 未传 `access` 时按 `scope` 单范围过滤；每次检索恰 1 条 `storage.port.call` / `storage.port.reject`，四项身份字段齐全且日志无规则正文

**验证**

- 命令：`PYTHONPATH=src .venv/bin/python -m unittest tests.test_p3_claim_authority` 与 `PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -t .`
- 期望：新增模式测试 OK，全量无回归

**依赖 / 规模**：T1 / M

- [x] 步骤 1：写失败测试覆盖三种模式越权与上限续跑
- [x] 步骤 2：运行验证命令确认失败
- [x] 步骤 3：在 `wiki_search` 接入 `scope_filter_for`、候选池上限与游标
- [x] 步骤 4：运行验证命令确认通过

### T5 规则权威裁决与有效期过滤

**文件**

- 新建：`src/agent_gateway/services/storage/claim_authority.py`
- 修改：`src/agent_gateway/services/storage/wiki_tools.py:446-491`
- 测试：`tests/test_p3_claim_authority.py`

**接口**

- 消费：`summary_rules.py:203 rule_levels(context)`、`Claim.authority` / `valid_from` / `valid_until`、`wiki_search` 候选列表
- 产出：`authority_order(authority: str, levels: tuple[RuleLevel, ...]) -> int`；`effective_claims(candidates: list[tuple[WikiPage, Claim]], *, now: datetime, levels: tuple[RuleLevel, ...]) -> list[tuple[WikiPage, Claim]]`，排除已过期 claim 并按权威升序、分数降序裁决；同 order 按 level id 字典序升序并记日志

**验收**

- [x] 权威档位 `global=0` < `tenant=10` < `department=20` < `project=30` < `user=40` < `page=999`，同档按分数与 id 稳定排序
- [x] `valid_until` 已过期的 claim 不进候选，但记录仍保留；`valid_from` 晚于当前时间的 claim 同样不进候选
- [x] 低权威 claim 不被删除，仅在排序中让位；同 order 冲突写观测日志且 `Diagnostics.negotiation` 带 `authority:<level>`

**验证**

- 命令：`PYTHONPATH=src .venv/bin/python -m unittest tests.test_p3_claim_authority`
- 期望：OK，权威与有效期 3 项测试通过

**依赖 / 规模**：T2、T4 / M

- [x] 步骤 1：写失败测试覆盖五级排序、过期排除与同 order tie-break
- [x] 步骤 2：运行验证命令确认失败
- [x] 步骤 3：实现 `claim_authority.py` 并接入 `wiki_search` 候选处理
- [x] 步骤 4：运行验证命令确认通过

### T6 契约同步与双语文档

**文件**

- 修改：`src/agent_gateway/services/rest/routes.py:656,760`、`.agent/rule-constraints.md`
- 修改（生成）：`contracts/storage.json`、`contracts/observability.json`、`utility/Sources/Gateway/storage.json`
- 修改：`docs/zh/guides/operations.md`、`docs/en/guides/operations.md`、`docs/zh/architecture.md`、`docs/en/architecture.md`、`utility/.claude/docs/architecture/retrieval.md`
- 测试：`tests/test_p1_contracts_sync.py`、`tests/test_storage_domain_contract.py`

**接口**

- 消费：`Claim` 新字段、`wiki_search` 新参数、`migrate_claim_authority.py` 命令
- 产出：两仓 `storage.json` 逐字节一致；中英文文档同步规则编译、三种检索模式与迁移命令

**验收**

- [x] `agent-gateway --check-contracts`、`utility gen-contracts.py --check`、`check-contracts.py` 全 rc=0；`/api/runtime/status` 与 `/metrics` 的 `claim_authority_pending` 与只读扫描一致
- [x] 两仓 `check_docs.py` 与 `check-doc-contracts.py` 全 rc=0，DOC-20 无内部字段泄漏
- [x] 两仓 `check_overfitting.py` 0 findings；gateway `.agent/rule-constraints.md` 已登记本次 OBS-01/04/05/06/07/08 与 DBG-02/04 的可执行检查且 `.githooks/run_checks.py` 实跑通过

**验证**

- 命令：`.venv/bin/agent-gateway --check-contracts`；`cd utility && python3 scripts/check-contracts.py && python3 scripts/check-docs.py && python3 scripts/check-overfitting.py`
- 期望：全部 rc=0

**依赖 / 规模**：T3、T5 / M

- [x] 步骤 1：重导契约并同步 utility 副本
- [x] 步骤 2：同步中英文操作与架构文档
- [x] 步骤 3：运行验证命令确认全绿，把新增检查登记进 `.agent/rule-constraints.md` 并按预期失败验证一次

### T7 隔离 E2E 与性能/回滚验证

**文件**

- 测试：隔离环境脚本（不入仓，产物落 `.agent/plans/2027-01-01-p3-layered-rules-wiki/evidence/`）

**接口**

- 消费：T1-T6 全部产物、生产 wiki 与规则文件的隔离副本
- 产出：`P3_RULES_E2E_OK` 证据（规则编译、三种模式、权威/有效期、存量迁移、10 倍数据对照、备份回滚）

**验收**

- [x] 隔离副本 796 页 + 规则页迁移 0 错误、0 丢弃；三种模式与权威裁决命中有证据
- [x] 10 倍数据（71600 claims）检索 P95 < 2 s、无 OOM；编译按游标续跑完成；新增自定义层级 `order=25` 不改业务代码即可生效
- [x] 给定 `trace_id` 可串起编译 → 迁移 → 检索全链路；从 `.bak-p3-claim-authority-*` 恢复后检索行为与迁移前一致；VM 停止、临时文件入废纸篓

**验证**

- 命令：隔离 HOME + 合成规则文件运行 `compile_rules_to_wiki`、`migrate_claim_authority.py`、`wiki_search` 与恢复脚本
- 期望：输出 `P3_RULES_E2E_OK`，日志 0 ERROR/Traceback

**依赖 / 规模**：T6 / M

- [x] 步骤 1：建隔离副本与合成规则文件，确认与生产原件隔离
- [x] 步骤 2：跑规则编译、存量迁移、三种模式与权威裁决，并注入失败语义矩阵六类故障，记录命中、P95 与 `reason_code`
- [x] 步骤 3：跑 10 倍数据对照与备份恢复验证
- [x] 步骤 4：输出 `P3_RULES_E2E_OK`，清理隔离环境并移入废纸篓
