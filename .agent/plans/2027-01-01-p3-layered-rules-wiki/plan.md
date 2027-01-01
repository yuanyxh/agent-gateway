# P3 分层规则沉淀与 wiki 三种检索模式实施计划

**目标：** 把 `summary_rules.py` 生成的分层规则文件接进 wiki claim 链路，让每条规则成为带范围、权威、有效期的 claim，并让 wiki 检索支持 personal / authorized / global 三种模式。

**背景：** P1 已把 796 份 Extracts 迁进 wiki 并拆成 7128 条 claim，P2 已完成企业存储适配器与管理协议；但 `Claim`（`core/memory_domain.py:175-183`）没有权威与有效期字段，`wiki_search`（`wiki_tools.py:430-522`）只认单个 `ScopeRef`，`summary_rules.py` 的规则文件停在 `MCP/Rules/*.md` 未进 wiki 检索。规则因此无法按层级裁决冲突，也无法按 scope 与有效期过滤。

**架构：** 扩展 `Claim` 增加 `authority` / `valid_from` / `valid_until`；新增规则读取与规则页编译入口，把 `norms_<level>.md` 转为 wiki 规则页 claim；`wiki_search` 接入 `core/scope.py:scope_filter_for` 的三种模式与权威/有效期裁决；存量 claims 按固定默认值补齐并走可续跑迁移。

**技术栈：** Python ≥3.12，无新增依赖；复用 `core/scope.py`、`services/storage/wiki.py`、`services/storage/wiki_tools.py`、`services/storage/provenance.py`、`services/summarize/summary_rules.py`。

**计划状态：** 已完成（2027-01-01，T1–T7 与 VM 隔离端到端验证通过，证据见 `evidence/P3_RULES_E2E_OK.md`；生产 796 页存量迁移与 7 份规则文件导入均已完成，代码未提交）

**依据：** `utility/.agent/research.md:404-407`（修正后推进顺序）、`utility/.agent/research.md:295`（文档知识层目标）、`AGENTS.md` 常驻约束 14/15/16/17；用户 2027-01-01 拍板「全做 / 只接现有 `summary_rules.py` 生成的分层规则文件 / 存量按固定默认值补齐」，并补充四项硬性要求「可观测、稳定、可调试、可扩展」（下列落点与验收据此补强，不改动已拍板的三项范围）。

## 非目标

- 不接用户或记忆显式写入规则（用户拍板：只接现有 `summary_rules.py` 生成的分层规则文件）。
- 存量 claims 不按语义重判权威，只按固定默认值补齐（用户拍板）。
- 不改 `summary_rules.py` 的 LLM 抽取逻辑与 `MCP/Rules/*.md` 产物格式；不新增规则编辑界面（用户本次未要求，且不在 research P3 范围）。
- 不动热层 / 冷层检索，不做 P4 睡眠维护管线（用户「按 research 来」，`research.md:404-407` 将 P4 单列）。
- 不迁移 `Extracts/`；P1 已迁完，生产笔记根下无该目录，wiki 797 文件。

## 全局约束

- 单一事实源：进度写 `.agent/status.md`，执行细节写本计划，决策写 `.agent/decisions.md`，未排期写 `.agent/backlog.md`。
- 架构升级一次到位：不保留旧检索路径、不加兼容开关；`Claim` 新字段直接成为必选字段，由编解码层补齐默认值。
- 逻辑改动同步中英文文档（`docs/zh/`、`docs/en/`）与跨仓契约（`contracts/*.json` → `utility/Sources/Gateway/*.json` 逐字节一致）。
- 面向人文档不暴露内部表/列/字段/事件名（DOC-20）；私密信息不入库；删除移入废纸篓。
- 权威层级 5 档固定值：`global=0`、`tenant=10`、`department=20`、`project=30`、`user=40`（来自 `summary_rules.py:66-72` `_DEFAULT_LEVEL_SPECS`）；自定义层级按 `RuleLevel.order` 数值，同值按 level id 字典序升序。
- 有效期为空字符串 `""` 表示无期限；非空为 UTC ISO 秒级字符串，按 `claim.updated` 同格式解析比较。
- 存量默认值固定：`authority="page"`（低于全部规则档位）、`valid_from=""`、`valid_until=""`。
- 测试命令统一 `PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -t .`；格式化与类型检查 `.venv/bin/ruff format --check src tests scripts`、`.venv/bin/ruff check src tests`、`.venv/bin/mypy src tests scripts`。

## 复杂度追踪

无。

## 假设

- 假设 A：`summary_rules.py` 的 `norms_<level>.md` 条目可由 `_load_rules_entries(level)` 机械解析出 `title`、`body` 且结构稳定。若不成立，T2 改为只读 `_parse_rules_entries` 输出并拒绝无法解析的条目（记 `truncated` 与失败数），不猜测语义。
- 假设 B：`RuleLevel.order` 能唯一表达规则权威；自定义层级允许同 order。若同 order 冲突，按 level id 字典序升序 tie-break 并写观测日志。
- 假设 C：现有 7128 条 claims 的 `wiki` 页面仍以 `status=active`、`confidence>0`、`evidence` 非空、`_claim_has_provenance` 为检索门禁。若门禁变更，T4/T5 同步调整候选过滤。

## 取舍

| 决策 | 代价 | 什么证据会让我改主意 |
|---|---|---|
| 规则 claim 落在 wiki 规则页，与现有 796 页共用 `claims.jsonl` | 存量迁移需补 7128 条默认值，编译耗时增加 | 10 倍数据（71600 条）编译或检索 P95 超过预算表上限 |
| 权威只在检索时排序与过滤，不删除低权威 claim | 候选池略大；冲突需靠排序消解 | 出现同 scope 下两条规则互斥且排序结果不符合用户预期 |
| 复用 `core/scope.py:scope_filter_for` 的三种模式 | wiki 检索模式与数据面其他检索模式语义一致，但 `wiki_search` 签名需增加 `mode` 与 `access` | 调用方（如 `recall.py`）无法提供 `AccessPolicy` 且改造代价过高 |
| 存量固定默认值补齐而非语义重判 | 存量规则页面不会自动获得规则权威档位，需 T2 重新编译规则页 | 用户要求存量规则立即按层级生效 |

## 交付分档

| 阶段 | 范围 | 交付标准 |
|---|---|---|
| MVP | T1-T4 | 规则 claim 化、存量默认值补齐、wiki 三种检索模式可独立验收，可回滚 |
| 完整版 | T1-T7 | 权威/有效期裁决、契约与双语文档同步、隔离环境 E2E 与性能/回滚验证全部通过 |
| 增强 | 后续 | 规则到期提醒、跨层级规则继承可视化；本次不做，不阻塞验收 |

## 存储与迁移

| 场景 | 行为 |
|---|---|
| 首次运行（无数据文件） | 创建 `wiki/Rules/` 空目录与空 `claims.jsonl`；首次规则编译写入规则页与缓存 |
| 有旧格式数据（7128 条 claims） | 先生成唯一备份 `.bak-p3-claim-authority-<时间戳>-<随机后缀>`（含 `<backup>/wiki` 与 `<backup>/.wiki-cache`），再按 `COMPILE_BATCH=32` 页分批补 `authority="page"`、`valid_from=""`、`valid_until=""`；旧文件不删；游标 `next_cursor` 断点续跑 |
| 数据文件解码失败 | 单页损坏走既有 `quarantine_corrupt_page(path)`（`wiki.py:208`）；缓存损坏改名 `.corrupt-<时间戳>` 后从 wiki 页面重编译并记日志 |
| 旧版本程序写回 | 旧版 `_decode_claim` 忽略未知字段，写回会丢 `authority`/`valid_from`/`valid_until`；禁止旧版写回，操作顺序固定为「停服 → 恢复备份 → 回滚版本 → 重启」 |
| 旧版本读到新数据 | 旧版按原有 `status`/`confidence`/`evidence` 门禁显示，新字段被忽略，不会崩溃；但三种检索模式不可用，且写回会丢新字段；恢复命令见「风险与回滚」 |

## 性能与资源预算

| 项 | 上限 | 超限行为 | 超限后续跑与完整性 | 验收基线 |
|---|---|---|---|---|
| 单个规则文件加载 | 5 MB | 只读提示、拒绝加载，不写规则页 | 返回 `truncated=true` 与 `remaining_bytes`；按条目偏移游标续跑 | 超限文件不阻塞 wiki 检索 |
| 单页规则 claim | 64 单元（页预算 80%） | 超出不静默丢弃 | 沿用 `split_claim_units` 的 `truncated` 标记，下批续跑 | 每页 ≤64，与 `provenance.py` 既有口径一致 |
| 规则编译批次 | 32 页 / 批（`COMPILE_BATCH`） | 达到 `calibrated_budget("DocumentStore").timeout_seconds` 即停 | 返回 `next_cursor` 与 `reason_code=budget_exceeded`，按游标续跑至 `cursor=""` | 796 页 + 规则页 40 批内完成、0 错误 |
| 索引重建批次 | 64 页 / 批（`INDEX_REBUILD_BATCH`） | 同上 | 返回 `next_cursor` 续跑 | 全程 0 丢弃 |
| `wiki_search` 候选池 | 500 条 / 页（BM25 预筛前 1000 条进入精排；命中有效编译缓存时直接读缓存免全量 Markdown 解析） | 超出按权威升序、分数降序分页 | 返回 `truncated=true` 与 `next_cursor`；调用方可按游标翻页 | 10 倍数据（71600 条）下不 OOM 且 P95 < 2 s |
| `wiki_search` 返回条数 | 默认 5，硬上限 20 | 请求 >20 按 20 处理 | 返回 `truncated=true` | 与现有调用方 `limit=5` 行为一致 |
| 检索超时 | 2 s | 返回空 items 的截断结果与 `budget_exceeded` 诊断 | 调用方下次查询可重试，状态不落盘 | 单次查询 P95 < 2 s |

## 四项硬性要求落点

| 要求 | 落点（复用现有实现与契约） | 验收断言 |
|---|---|---|
| 可观测 | 对齐 `.agent/rules/observability.md` 的 OBS-01..08：复用 `contracts/observability.json:40-43` 的 3 个事件与四项身份字段，经 `services/storage/budgets.py:62 emit_port_event` 发出；`services/rest/routes.py:656` 增 `migrations.claim_authority_pending`，`routes.py:760` 增低基数 gauge `agent_gateway_claim_authority_pending`；逐条落点见下表 | OBS-01/05/06 每次调用恰 1 条 `storage.port.call`、拒绝与超限各有对应事件且带 `trace_id` 与 `reason_code`；OBS-04 日志无规则正文与凭据；OBS-07/08 四项身份字段齐全且身份以绑定上下文为权威源；`claim_authority_pending` 与只读扫描一致 |
| 稳定 | 规则页写入幂等、唯一时间戳备份、分批游标续跑、失败语义矩阵（见下表）；规则编译与迁移批次沿用 `calibrated_budget("DocumentStore").timeout_seconds`（30 s），超时保留游标并发出 `budget_exceeded`；禁止旧版本写回 | 六类故障均有确定 `reason_code` 与可重试标记；中断后重启从 `next_cursor` 幂等续跑，无半截规则页；迁移后检索命中率相对迁移前下降 ≤10% |
| 可调试 | 对齐两仓 `.agent/rules/debuggability.md` 的 DBG-01..05：三个入口全链路接受并记录同一个 `trace_id`；`Diagnostics.reason_code` 与 `negotiation` 带 `source:wiki`、`authority:<level>`、`cursor`、`page_id`；`--dry-run` 输出 JSON 含 `pending`、`remaining`、`next_cursor`、`reason_code`、`backup` 且零写盘；`wiki_lint` 输出同权威档位冲突与过期 claim 清单；逐条落点见下表 | DBG-01/04 给定 `trace_id` 与 `dry-run` 输入即可重放编译 → 迁移 → 检索；DBG-02 失败带操作、原因链、代码位置与关键输入标识；DBG-03 不新增诊断开关；DBG-05 提交前 diff 无临时探针；`dry-run` 后文件哈希不变 |
| 可扩展 | 权威层级由 `summary_rules.py:203 rule_levels(context)` 与 `contracts/storage.json` 权威枚举单一事实源导出，新增层级不改 `claim_authority.py` 与 `wiki_search`；三种检索模式复用 `core/scope.py:250 scope_filter_for`，不新增模式开关；规则来源固定为 `norms_<level>.md`，新增规则类型只需新增层级文件 | 配置新增自定义层级（如 `order=25`）后，权威排序与 `--check-contracts` 通过且业务代码零改动；不新增运行时开关；`tests/test_architecture.py` 全绿 |

失败语义矩阵（稳定要求的具体判据）：

| 故障 | `reason_code` | 可重试 | 数据状态 |
|---|---|---|---|
| 规则文件不存在或为空 | `invalid_request` | 是 | 跳过编译，不写规则页，存量 wiki 不变 |
| 规则文件损坏或 >5 MB | `budget_exceeded` | 是（修复文件后按游标续跑） | 返回 `truncated=true` 与 `remaining_bytes`，不写半截规则页 |
| 单页 claim 解码失败 | `invalid_request` | 是（隔离后重编译） | `quarantine_corrupt_page` 隔离该页，其余页不受影响 |
| 同权威档位冲突（同 order） | `""`（合法配置，按 level id 字典序裁决） | 否 | 保留全部 claim 与证据链，仅排序让位并记 `authority_tiebreak` 日志与 lint 清单 |
| 迁移批次超时或中断 | `budget_exceeded` | 是（按 `next_cursor` 续跑） | 已写批次幂等，未写批次保持旧格式并由解码层补默认值 |
| 检索候选超限或超时 | `budget_exceeded` | 是（按 `next_cursor` 翻页或重试） | 不落盘，返回 `truncated=true` 与诊断 |

### 可观测性条款映射（OBS-01..08）

| 条款 | P3 落点 | 验证与门禁 |
|---|---|---|
| OBS-01 关键路径可观测 | 规则编译、存量迁移、wiki 检索记成功/失败/耗时并带同一 `trace_id`，异步批次从触发处继承 | 人为制造失败后凭 `trace_id` 在日志定位；`tests/test_p3_claim_authority.py` |
| OBS-02 告警可行动 | P3 不新增告警；`claim_authority_pending` 作为指标，不直接配告警 | 现有告警清单逐条可对应处理步骤 |
| OBS-03 成本可见 | 复用 `calibrated_budget("DocumentStore")` 计时与成本记录，无新成本源 | 超预算发 `budget_exceeded` 并记耗时 |
| OBS-04 日志不含敏感信息 | 日志只记标识与计数，不写规则正文、凭据与 DSN | 抽样日志检索无敏感字段；`tests/test_p3_claim_authority.py` |
| OBS-05 结构化信号 | 结构化事件与低基数 gauge `agent_gateway_claim_authority_pending`，不带 `tenant_id`/`user_id` 标签 | `/metrics` 不含 `tenant_id=` 与 `user_id=`；契约校验 |
| OBS-06 失败路径有信号 | 失败语义矩阵六类故障全部发带 `trace_id` 与 `reason_code` 的信号 | 六类故障注入逐一断言事件；`tests/test_p3_claim_authority.py` |
| OBS-07 身份归属（gateway） | 四项身份字段齐全，身份以绑定执行上下文为权威源，日志正文不得覆盖 | 已有 `tests/test_observability_identity.py` 扩充 P3 事件断言，经 `.githooks/run_checks.py` 运行 |
| OBS-08 用量成本归因（gateway） | 规则编译与检索用量写入四项身份字段，查询按 `tenant_id` 过滤并叠加可读 scope | 同上扩充断言，双租户两用户集合互不相交 |

### 可调试性条款映射（DBG-01..05）

| 条款 | P3 落点 | 验证与门禁 |
|---|---|---|
| DBG-01 可复现入口 | `compile_rules_to_wiki`、`migrate_claim_authority.py --dry-run`、`wiki_search` 均有本地一键命令 | T7 记录复现路径与合成输入，新会话可执行 |
| DBG-02 失败携带上下文 | 错误含操作、原因链、代码位置、`rules_root`/`wiki_root`/`cursor`/`page_id`、`trace_id` 与环境版本；异常链 `from None` 脱敏 | 六类故障注入断言错误字段；`tests/test_p3_claim_authority.py` |
| DBG-03 诊断开关 | 沿用既有环境日志级别配置，生产默认安静 | 不新增开关；改配置即可调级别 |
| DBG-04 可回放证据 | `trace_id` + `dry-run` JSON + 隔离副本输入，产出 `P3_RULES_E2E_OK` 证据目录 | 重放记录输入可复现同一结论 |
| DBG-05 诊断残留可维护 | 提交前 diff 无临时日志、探针与被改动超时 | `git diff --check` 与 pre-commit 钩子 |

**约束登记**：gateway 在 T6 把本次可执行检查补登记进 `.agent/rule-constraints.md` 程序化约束表（`OBS-01/04/05/06/07/08、DBG-02/04` → `script:tests/test_p3_claim_authority.py`、`script:tests/test_observability_identity.py`，质量门 `hook:.githooks/run_checks.py`，记录实施日期与按预期失败验证）；utility 侧 P3 不改业务代码，其 OBS/DBG 登记缺口保持现状并在 `.agent/backlog.md` 跟踪，不扩大本次改动面（范围由用户拍板）。

## 文件结构

| 文件 | 动作 | 职责 |
|---|---|---|
| `src/agent_gateway/core/memory_domain.py` | 修改 | `Claim` 增加 `authority`、`valid_from`、`valid_until` 三个必选字段 |
| `src/agent_gateway/services/storage/wiki.py` | 修改 | `_encode_claim` / `_decode_claim` 读写新字段并补存量默认值 |
| `src/agent_gateway/services/storage/wiki_rules.py` | 新建 | 读取 `summary_rules.py` 的 `norms_<level>.md`，产出带权威/有效期的规则页 claim |
| `src/agent_gateway/services/storage/wiki_tools.py` | 修改 | `wiki_search` 接入 `mode`/`access`、权威排序与有效期过滤；`compile_claims` 输出新字段 |
| `src/agent_gateway/services/storage/claim_authority.py` | 新建 | 权威层级映射、规则冲突裁决与有效期判定 |
| `scripts/migrate_claim_authority.py` | 新建 | 存量 claims 默认值补齐的可续跑迁移脚本（备份 + 批次 + 游标） |
| `src/agent_gateway/services/rest/routes.py` | 修改 | `/api/runtime/status` 增 `claim_authority_pending`，`/metrics` 增对应 gauge |
| `contracts/storage.json` | 修改（生成） | `Claim` schema 增加三字段与权威档位枚举；同步 `utility/Sources/Gateway/storage.json` |
| `contracts/observability.json` | 修改（生成） | 若新增规则迁移事件须先登记；本计划复用既有 3 个事件，仅校验一致性 |
| `docs/zh/guides/operations.md`、`docs/en/guides/operations.md` | 修改 | 规则编译、三种检索模式与迁移命令的用户视角说明 |
| `docs/zh/architecture.md`、`docs/en/architecture.md` | 修改 | 分层规则 claim 化与权威裁决链路 |
| `tests/test_p3_claim_authority.py` | 新建 | 权威/有效期、三种模式、存量默认值与超限续跑回归 |

## 依赖图

```mermaid
flowchart TD
    T1[T1 Claim 模型与编解码] --> T2[T2 规则文件读取与规则 claim 编译]
    T1 --> T3[T3 存量 claims 默认值迁移]
    T1 --> T4[T4 wiki_search 三种检索模式]
    T2 --> T5[T5 权威裁决与有效期过滤]
    T4 --> T5
    T3 --> T6[T6 契约与双语文档同步]
    T5 --> T6
    T6 --> T7[T7 隔离 E2E 与性能/回滚验证]
```

数据流：

```mermaid
flowchart TD
    S[summary_rules.py 生成 norms_level.md] --> R[wiki_rules.py 读取与解析]
    R --> C[wiki 规则页 Claim 带 scope/authority/valid_from/valid_until]
    C --> CACHE[compile_claims 写入 claims.jsonl]
    O[存量 7128 claims] --> M[migrate_claim_authority.py 补固定默认值]
    M --> CACHE
    CACHE --> Q[wiki_search 按 ScopeFilter 与权威/有效期裁决]
```

## 任务

索引见 `tasks.md`；每个任务的文件、接口、验收、验证命令与步骤均在 `tasks.md` 逐条展开。

### 检查点

- 检查点 A（T1-T4）：MVP 独立验收，规则 claim 化与三种模式在合成数据上跑通，观测事件与四项身份字段断言通过，可回滚。
- 检查点 B（T5-T7）：完整版验收，权威裁决、存量迁移、故障注入、契约文档与隔离 E2E 全绿，10 倍数据 P95 与备份恢复有证据。

## 未覆盖输入类

| 输入或条件 | 期望行为 | 对应测试任务 |
|---|---|---|
| 规则文件不存在或为空 | 跳过编译，返回空规则 claim 列表，不影响存量 wiki 检索 | T2 |
| `valid_until` 已过期 | 不进入检索候选，保留 claim 记录 | T5 |
| 自定义 `RuleLevel.order` 相同 | 按 level id 字典序升序裁决并写观测日志 | T5 |
| 存量 claim 缺新字段 | 解码时补 `authority="page"`、`valid_from=""`、`valid_until=""` | T1、T3 |
| 超过 5 MB 规则文件 | 拒绝加载，返回 `truncated=true` 与剩余字节，不写半截规则页 | T2 |
| `authorized` 模式请求超出凭证可读范围 | 按 `ScopeFilter.can_read` 拒绝（`scope_forbidden`），不扩大范围 | T4 |

## 风险与回滚

| 风险 | 影响 | 缓解 | 回滚 |
|---|---|---|---|
| 存量 7128 条 claims 迁移写坏 | 高：wiki 检索面失效 | 迁移前生成唯一时间戳备份，分批游标、幂等、`dry-run` 预演 | 停服 → `mv /Users/demo-user/.config/utility/<备份目录>/wiki /Users/demo-user/.config/utility/notes/wiki` 与 `.wiki-cache` 对应位置（先移入废纸篓当前目录）→ 重启 → 复跑 `compile_claims` 校验；触发判据为迁移任一批次 0 错误以外的异常或检索命中率下降 >10% |
| 规则权威排序误覆盖预期 | 中：错误规则排在正确规则前 | 只排序不过滤低权威 claim，保留全部证据链 | 删除 `claim_authority.py` 的排序调用并恢复 `wiki_search` 原排序，无需恢复数据 |
| 规则文件超限或格式损坏 | 中：规则缺失 | 5 MB 上限、条目级解析、失败条目记 `truncated` 不静默丢弃 | 修复或移走损坏规则文件后重跑 `compile_claims` |
| 旧版本写回丢新字段 | 高：权威与有效期丢失 | 明确禁止旧版写回，回滚顺序固定 | 停服 → 从 `.bak-p3-claim-authority-<时间戳>` 恢复 → 部署旧版本 → 重启；判据为旧版进程启动 |
| 10 倍数据导致检索超时 | 中：查询变慢 | 500 候选池上限 + `truncated` + 游标、2 s 超时 | 降低 `wiki_search` 候选池上限至 200 并重新验证，不改数据 |

## 开放问题

- 无。三项范围决策与四项硬性要求已由用户拍板；其余参数来自现有代码常量与既有预算口径。

## 批准记录

- 状态：已批准（2027-01-01 用户指令「开始 p3，改完 review(三轮)，虚拟机隔离端到端验证，允许调用真实 LLM」）
- 批准人：用户
- 批准时间：2027-01-01
