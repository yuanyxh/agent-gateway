# P0 窄腰领域契约与存储端口实施计划

本文回答：P0 阶段如何定义记忆/检索的窄腰领域契约与按能力协商的存储端口，使个人版与企业版在同一语义下替换后端，而不改动现有运行时行为。

**目标：** 定义版本化的记忆/检索领域契约、按能力协商的存储端口与能力矩阵，并导出第 18 个契约 `contracts/storage.json`，让个人版与企业版能在同一套领域语义下替换存储后端。

**背景：** 2026-12-25 拍板企业集中部署、多成员共享、多企业完全隔离与分层记忆；现有实现是本地单写者文件组合（`core/storage.py:174-265` 的 6 个 SQLite + JSON/YAML/目录，Qdrant 承载热/冷正文 `services/memory/runtime.py:200-225`），业务逻辑直连 SQL/Qdrant/mem0，scope/ACL 散落三处，utility 宿主写死网关文件名与快照格式。调研结论（`utility/.agent/research.md:102-454`）明确否决「通用数据库协议」，要求先做领域契约与端口。

**架构：** 在 `core/` 新增两个纯定义模块（领域契约、端口与能力矩阵），只依赖 `core/types.py`、`core/principal.py`、`core/conventions.py`；经 `cli/storage_contract.py` 汇入既有 `cli/contracts.py` 导出链，生成 `contracts/storage.json` 并扩展 manifest 为 18 项。P0 不改任何现有业务调用，不新增配置键。

**技术栈：** Python ≥3.12、mypy strict、`contract_version = 1`、unittest、ruff、契约导出 `--export-contracts` / `--check-contracts`。

**计划状态：** 已完成（2026-12-31 用户确认 P0 并授权提交推送，gateway `2c1d0a5`；T1–T5 与三轮 review、VM L3 实跑均通过）

**变更记录：** v2（2026-12-31 用户追加硬性要求「性能、稳定、可调试、可观测、易于调整修改」，并确认边界：易于调整修改按可扩展性解释，不加运行时开关；性能落契约级预算与能力声明，实测留 P1；可观测仅契约声明，不改运行时发点）。v1 为初始落盘版本。

**依据：** `utility/.agent/research.md:102-454`；`agent-gateway/CLAUDE.md` 常驻约束与架构边界；2026-12-25 多租户/分层记忆拍板；`core/principal.py:13-76`、`core/storage.py:174-265`、`services/memory/service.py:1173-1260`、`cli/contracts.py:37-55`、`tests/test_contracts_sync.py:20-58`。

## 需求终态契约（新会话只读本节）

- **为什么做：** 企业版需要多节点共享、多成员隔离与可替换存储；当前本地 SQLite/Qdrant 文件组合、直连存储的业务逻辑与散落的 scope/ACL 无法支撑。统一的是服务语义与领域端口，不是数据库调用。
- **什么算完成：** 窄腰领域契约、`Claim/Evidence/Status`、`scope/ACL`、端口与能力矩阵全部版本化并有 JSON Schema 与契约测试；契约级性能预算、失败语义、诊断字段与观测事件声明齐备；第 18 个契约 `storage.json` 可导出、逐字节校验通过；领域服务在 P1 前仍保持原行为，无运行时回归。
- **验收场景：** ① 导出后 `--check-contracts` 与 `test_contracts_sync.py` 全绿；② 非法 scope_id、未知能力、预算超限、观测身份字段缺失、错误 `contract_version` 均被拒绝且返回稳定 `reason_code` 与 `trace_id`；③ `tests/test_architecture.py` 与 mypy strict 全绿；④ 5 项硬性要求各有对应契约字段与测试断言。
- **边界：** 不含 P1 本地参考适配器、不含企业存储适配器、不新增配置键、不改 utility 宿主代码、不写生产数据；「全局」在企业完全隔离下仅指租户内公共层。
- **需求级决策：** 2026-12-31 用户确认按 P0 推进，否决通用数据库协议；契约载体选新增 `contracts/storage.json`；计划与需求终态契约落在 agent-gateway 仓。

## 非目标

- 不实现任何存储适配器或改造现有 SQLite/Qdrant/mem0 调用（用户 2026-12-31 确认 P0 范围；`research.md:288-297` 的 P1 及以后）。
- 不发明通用 SQL/CRUD 数据库协议（`research.md:192-217` 否决；用户 2026-12-31 确认）。
- 不新增配置键、不改 utility 宿主代码（用户 2026-12-31 确认 P0 范围；避免触发 `config-settings-sync.md` 的双仓同步链路）。
- 不启用 Memorilla、不让 wiki 取代 hot/cold、不把部门/个人层级做成独立数据库（`research.md:325-329` 与 2026-12-30 修正）。
- 不提交、不推送、不部署（agent-gateway `CLAUDE.md` 常驻约束 3）。

## 全局约束

- 依赖方向 `core/ ← services/* ← services/mcp/`，`tests/test_architecture.py` 用 AST 守卫；新增模块只放 `core/`。
- 边界解析走 `core/types.py` 的 `JsonValue`/`BoundaryError`/`require_*`；禁止无理由 `cast(Any)` 与 `type: ignore`；mypy `strict` 覆盖 `src`/`tests`/`scripts`。
- 身份类型以 `core/principal.py` 为准（`Principal`/`ScopeRef`/`ScopeFilter`、`SCOPE_MODE_PERSONAL|AUTHORIZED|GLOBAL`、`validate_scope_id`/`validate_tenant_id`），不重复定义。
- 配置读取唯一入口 `core.config` accessor；本计划不新增配置键，`--check-config-schema` 必须保持 0 未登记键。
- `contracts/` 是生成产物，禁止手工编辑；顶层 `contract_version: 1`，单文件 ≤256 KB，UTF-8 / 2 空格缩进 / 末尾换行；`--check-contracts` 逐字节比对。
- 架构升级一次到位，不做兼容回退、不加开关或配置项（agent-gateway `CLAUDE.md` 常驻约束 15）。
- 逻辑与契约改动同一次同步 `docs/zh/`、`docs/en/` 与 `CLAUDE.md`；面向人文档不暴露内部字段（DOC-20）；`scripts/check_docs.py` 校验。
- 真实私人信息不得入库；`scripts/check_overfitting.py` P0 命中必须清除。
- 性能：端口与能力矩阵必须声明分页、游标、批量上限、超时与延迟/吞吐基线，超限返回可续跑游标与 `truncated` 标记，不静默截断。
- 稳定：端口必须声明事务、快照、CAS、幂等键与失败语义；能力不足显式拒绝并返回稳定 `reason_code`，禁止静默降级或模拟。
- 可调试：契约与错误响应必须携带 `trace_id`、`request_id`、`reason_code` 与能力协商决策记录；复用 `core/conventions.py` 的 `TRACE_ID_PATTERN` 与错误码注册表。
- 可观测：契约声明端口级观测事件与四项身份字段，对齐 `core/observability.py`；P0 不新增运行时发点。
- 可扩展性：以版本化契约、能力矩阵和窄腰端口边界支持后端替换，不加运行时开关或配置键。

## 复杂度追踪

无。本计划未违反 `CLAUDE.md` 硬规则。

## 假设

- 假设 A：个人版与企业版共享同一套领域语义与 `scope/ACL`，仅底层存储能力不同；若不成立，`contract_version` 需升为 2 并重做契约。
- 假设 B：P0 不新增配置键与运行时开关，可扩展性仅由版本化契约、能力矩阵与端口边界提供，故 utility 宿主的配置/设置/i18n 同步链路不触发；若后续需要运行时后端选择，另起跨仓计划并同步修改硬约束 15。
- 假设 C：P0 期间 utility 宿主不改代码，仅按 `contract_version` 协商消费新增的 `storage.json`；若宿主需提前感知，另起跨仓任务。

## 取舍

| 决策 | 代价 | 什么证据会让我改主意 |
|---|---|---|
| 新增第 18 个契约 `storage.json` 而非扩展 `memory.json` | manifest 与 `test_contracts_sync.py` 需同步，旧宿主需接纳一个新文件 | 宿主契约加载器按硬编码 17 文件校验并拒绝新增文件 |
| 端口按能力定义并显式协商，而非统一 CRUD 接口 | 每个端口需声明能力矩阵，调用方需处理不支持分支 | 实测所有目标后端能力集完全一致，统一接口无信息损失 |
| wiki `Claim/Evidence/Status` 与 `SleepCycle` 前置进 P0 | P0 契约面变大，增加 2 组类型与测试 | 企业版不需要 wiki 与睡眠协议作为一等对象 |
| P0 不改动现有业务调用 | 存储可替换性在 P1 前不可运行验证 | 用户要求 P0 直接带来运行时行为变化 |

## 交付分档

| 阶段 | 范围 | 交付标准 |
|---|---|---|
| MVP | T1–T4 | 需求终态契约落盘、领域契约与端口定义、`storage.json` 导出与 manifest 18 项校验通过 |
| 完整版 | T1–T5 | 契约测试、ADR、双语文档与 `CLAUDE.md` 同步，全套最小验证集通过 |
| 增强 | 后续 | P1 本地参考适配器与检索 profile 化，不阻塞本次验收 |

## 存储与迁移

P0 不新增运行时持久化数据，五类场景按「无新增数据形态」逐项说明：

| 场景 | 行为 |
|---|---|
| 首次运行（无数据文件） | 无新数据文件；新增的 `contracts/storage.json` 为源码导出产物，随 `--export-contracts` 生成 |
| 有旧格式数据 | 现有 SQLite/Qdrant/Markdown 原样保留，P0 不读写、不迁移 |
| 数据文件解码失败 | `contracts/storage.json` 若损坏，执行 `--export-contracts --contracts-out contracts` 重建；不触碰用户数据 |
| 旧版本程序写回 | 旧版 gateway 不识别 `storage.json`，仍按原 17 契约运行；P0 未产生新格式用户数据，无写回冲突 |
| 旧版本读到新数据 | 宿主按 `contract_version` 协商，遇未知版本拒绝加载并提示升级；`storage.json` 多文件不影响旧版 17 契约读取；回滚命令见风险表 |

## 性能与资源预算

| 项 | 上限 | 超限行为 |
|---|---|---|
| 单契约文件大小 | 256 KB（262144 字节） | `--check-contracts` 与 `test_contract_files_stay_under_size_limit` 失败 |
| 契约版本 | `contract_version = 1` | 消费方拒绝加载并提示升级 |
| `--check-contracts` 导出耗时 | 120 s（子进程超时） | 终止并报失败原因，不修改 `contracts/` |

端口级预算由能力矩阵声明，P0 定义字段与续跑语义、不固化全局阈值：`default_batch_size`、`max_batch_size`、`timeout_seconds`、`max_item_chars`、`pagination_mode`、`truncation_policy`。每个适配器在 P1 按真实后端标定填入正整数数值，超限时返回 `truncated: true`、`next_cursor` 或 `deadline_exceeded` 与 `trace_id`，支持分页或幂等键续跑；已有参考基线见 `services/memory/snapshot.py:63-64`（`DEFAULT_BATCH_SIZE = 256`、`MAX_BATCH_SIZE = 10_000`），仅作标定参考，不写成通用不变量。

超限后续跑与验收基线：

- 单契约超 256 KB：按领域拆分为多个契约文件并按 `CONTRACT_FILES` 固定顺序扩展 manifest，返回拆分清单，`truncated: false`；验收基线为 `storage.json` ≤256 KB。
- 契约版本变化：版本化升级与新契约文件，旧版本保留只读兼容；验收基线为 `test_every_contract_file_has_contract_version` 全绿。
- 导出超时：分批导出后逐文件比对，输出差异文件清单；验收基线为现有 17 契约导出耗时远低于 120 s。
- 端口预算缺失或无续跑策略：契约校验失败，拒绝导出；验收基线为 13 个端口的预算字段与 `truncation_policy` 全量非空。

## 文件结构

| 文件 | 动作 | 职责 |
|---|---|---|
| `.agent/requirements/memory-storage-terminal-contract.md` | 新建 | 需求终态契约 v1（T1 将本节原文落盘，此后以该文件为唯一权威） |
| `src/agent_gateway/core/memory_domain.py` | 新建 | 版本化领域契约类型与 JSON Schema 导出，含 `Claim/Evidence/Status`、`SleepCycle` |
| `src/agent_gateway/core/storage_ports.py` | 新建 | 按能力定义的存储/模型端口 Protocol、能力矩阵与 `CapabilityUnsupportedError` |
| `src/agent_gateway/core/conventions.py` | 修改 | 登记能力不足错误码与状态枚举（不新增配置键） |
| `src/agent_gateway/cli/storage_contract.py` | 新建 | 从 `core/memory_domain.py` 与 `core/storage_ports.py` 导出 `storage_contract()` |
| `src/agent_gateway/cli/contracts.py` | 修改 | `CONTRACT_FILES` 末尾追加 `("storage", "storage.json")` 并接入 `storage_contract` |
| `contracts/storage.json`、`contracts/manifest.json` | 生成 | 第 18 个契约与 18 项 manifest（由 `--export-contracts` 生成，禁止手工编辑） |
| `tests/test_contracts_sync.py` | 修改 | manifest 期望列表由 17 项扩为 18 项 |
| `tests/test_storage_domain_contract.py` | 新建 | 领域契约 schema、边界拒绝、能力协商、scope/ACL 裁决与 `SleepCycle` 阶段回归 |
| `.agent/decisions.md` | 修改 | 追加 ADR：窄腰领域契约与端口、否决通用数据库协议、wiki claim 前置 |
| `docs/zh/contracts.md`、`docs/en/contracts.md`、`CLAUDE.md` | 修改 | 契约清单第 18 项与跨仓契约数量同步 |

## 依赖图

```mermaid
flowchart TD
    T1[T1 需求终态契约落盘] --> T2[T2 领域契约 core/memory_domain.py]
    T2 --> T3[T3 端口与能力矩阵 core/storage_ports.py]
    T3 --> T4[T4 导出 storage.json 与 18 项 manifest]
    T4 --> T5[T5 契约测试、ADR 与双语文档同步]
    T2 --> C1{检查点 A: 契约类型与 schema 可测}
    T4 --> C2{检查点 B: --check-contracts 全绿}
    T5 --> C3{检查点 C: 全套最小验证集通过}
```

## 任务

### 任务 1：需求终态契约落盘

**文件**

- 新建：`.agent/requirements/memory-storage-terminal-contract.md`
- 测试：无（文档型任务）

**接口**

- 消费：本计划「需求终态契约」节、2026-12-25 拍板、`utility/.agent/research.md:435-454`
- 产出：`requirements_version: 1` 的终态契约文件，含「为什么做 / 什么算完成 / 验收场景 / 边界 / 需求级决策」五段与 `supersedes: []`

**验收**

- [x] 五段标题齐全，不含实现步骤、文件路径清单或接口签名
- [x] 验收场景 3 条均为可观察条件，且 `supersedes` 明确

**验证**

- 命令：`python3 scripts/check_docs.py`
- 期望：退出码 0

**依赖 / 规模**：无 / S

- [x] 步骤 1：将本计划「需求终态契约」节原文落盘为 `.agent/requirements/memory-storage-terminal-contract.md`，加 `requirements_version: 1` 与 `status: active`
- [x] 步骤 2：核对五段内容与本计划一致，运行 `python3 scripts/check_docs.py` 确认退出码 0

### 任务 2：窄腰领域契约模块

**文件**

- 新建：`src/agent_gateway/core/memory_domain.py`
- 测试：`tests/test_storage_domain_contract.py`（先写失败测试）

**接口**

- 消费：`core/types.py` 的 `JsonValue`/`BoundaryError`/`require_object`；`core/principal.py` 的 `Principal`/`ScopeRef`/`ScopeFilter`/`SCOPE_MODE_*`/`validate_scope_id`/`validate_tenant_id`；`core/conventions.py` 的 `CONTRACT_VERSION`
- 产出：`DOMAIN_CONTRACT_VERSION: int = 1`；`MemoryRecord`、`RetrievalRequest`、`RetrievalResult`、`AccessPolicy`、`WikiPage`、`Claim`、`Evidence`、`ConsolidationJob`、`SleepCycle` 的 frozen dataclass；共享诊断字段 `trace_id`/`request_id`/`reason_code`；`domain_schema() -> dict[str, JsonValue]` 与 `validate_record(raw: object) -> MemoryRecord`

**验收**

- [x] `domain_schema()` 输出全部 9 个类型的版本化 JSON Schema，字段与 `research.md:301-309, 358-365, 413-417` 一致
- [x] 非法 `scope_id`、`principal` 为空、`Claim.status` 不在 `active|contested|resolved|stale` 均抛 `BoundaryError` 且带字段路径与 `reason_code`
- [x] 诊断字段 `trace_id` 匹配 `core/conventions.py` 的 `TRACE_ID_PATTERN`，`request_id`/`reason_code` 非空且可定位协商决策
- [x] 不导入 `agent_gateway.services`，mypy strict 通过

**验证**

- 命令：`PYTHONPATH=src .venv/bin/python -m unittest tests.test_storage_domain_contract -v` 与 `.venv/bin/mypy src/agent_gateway/core/memory_domain.py`
- 期望：测试 OK，mypy `Success`

**依赖 / 规模**：T1 / M

- [x] 步骤 1：写失败测试，断言 9 个类型 schema 完整与 3 类非法输入抛 `BoundaryError`
- [x] 步骤 2：运行定向测试确认失败
- [x] 步骤 3：实现 `core/memory_domain.py`，身份字段复用 `core/principal.py` 不另造类型
- [x] 步骤 4：运行定向测试与 mypy，确认通过

### 任务 3：存储端口与能力矩阵

**文件**

- 新建：`src/agent_gateway/core/storage_ports.py`
- 修改：`src/agent_gateway/core/conventions.py`（登记 `ERROR_CAPABILITY_UNSUPPORTED = "capability_unsupported"` 与 `ERROR_NAMESPACES` 条目）
- 测试：`tests/test_storage_domain_contract.py` 追加用例

**接口**

- 消费：`core/types.py`、`core/conventions.py`、`core/memory_domain.py` 的 `AccessPolicy` 与 `ScopeRef`
- 产出：`Capability` StrEnum（事务、快照、过滤、全文、图遍历、CAS、向量过滤、分页、批量、幂等、诊断、观测）；`PortCapabilities` frozen dataclass（含预算字段 `default_batch_size`、`max_batch_size`、`timeout_seconds`、`max_item_chars`、`pagination_mode`、`truncation_policy` 与失败语义）；`PORT_CAPABILITIES: dict[str, PortCapabilities]`；`PORT_OBSERVABILITY_EVENTS`（端口级事件名与四项身份字段声明）；`CapabilityUnsupportedError`（携带 `reason_code`、`trace_id` 与协商决策）；端口 Protocol `MemoryStore`、`VectorIndex`、`GraphStore`、`DocumentStore`、`BlobStore`、`Outbox`、`SchedulerLease`、`Embedder`、`Reranker`、`Policy`、`UsageStore`、`QualityStore`、`ProjectGraphStore`

**验收**

- [x] 13 个端口全部在 `PORT_CAPABILITIES` 中有显式能力集合、预算字段、续跑策略与失败语义；未知能力请求抛出 `CapabilityUnsupportedError` 且 `code == "capability_unsupported"`，不做静默模拟
- [x] 能力矩阵与 `research.md:168-172, 309` 对齐，scope/ACL 由 `AccessPolicy` 参数进入端口签名，不散落为各后端私有过滤条件
- [x] `PORT_OBSERVABILITY_EVENTS` 声明的四项身份字段与 `core/observability.py` 的事件字段契约一致；P0 不产生运行时发点
- [x] `tests/test_architecture.py` 通过，mypy strict 通过

**验证**

- 命令：`PYTHONPATH=src .venv/bin/python -m unittest tests.test_storage_domain_contract tests.test_architecture -v` 与 `.venv/bin/mypy src tests scripts`
- 期望：测试 OK，mypy `Success`

**依赖 / 规模**：T2 / M

- [x] 步骤 1：写失败测试，断言 13 个端口的能力矩阵完整与不支持能力显式拒绝
- [x] 步骤 2：运行定向测试确认失败
- [x] 步骤 3：实现 `core/storage_ports.py` 并在 `core/conventions.py` 登记错误码
- [x] 步骤 4：运行定向测试、`tests/test_architecture.py` 与 mypy，确认通过

### 任务 4：导出第 18 个契约 `storage.json`

**文件**

- 新建：`src/agent_gateway/cli/storage_contract.py`
- 修改：`src/agent_gateway/cli/contracts.py:37-55`（`CONTRACT_FILES` 末尾追加 `("storage", "storage.json")` 并导入 `storage_contract`）、`tests/test_contracts_sync.py:25-46`（manifest 期望列表追加 `"storage"`）
- 生成：`contracts/storage.json`、`contracts/manifest.json`

**接口**

- 消费：`core/memory_domain.py:domain_schema()`、`core/storage_ports.py:PORT_CAPABILITIES`、错误码常量
- 产出：`storage_contract() -> dict[str, JsonValue]`，顶层含 `contract_version: 1`、`domain`、`ports`、`capabilities`、`budgets`、`diagnostics`、`observability`、`error_codes`

**验收**

- [x] `PYTHONPATH=src .venv/bin/python -m agent_gateway.cli.minod --export-contracts --contracts-out contracts` 后 `--check-contracts` 退出码 0
- [x] `contracts/storage.json` ≤256 KB，`contracts/manifest.json` 恰 18 项且顺序固定
- [x] `budgets`、`diagnostics`、`observability` 三段覆盖 13 个端口，字段与 `PortCapabilities`、`PORT_OBSERVABILITY_EVENTS` 逐项一致
- [x] `tests/test_contracts_sync.py` 全绿

**验证**

- 命令：`PYTHONPATH=src .venv/bin/python -m agent_gateway.cli.minod --export-contracts --contracts-out contracts && PYTHONPATH=src .venv/bin/python -m agent_gateway.cli.minod --check-contracts && PYTHONPATH=src .venv/bin/python -m unittest tests.test_contracts_sync -v`
- 期望：全部退出码 0

**依赖 / 规模**：T3 / M

- [x] 步骤 1：实现 `cli/storage_contract.py`，接入 `cli/contracts.py` 的 `CONTRACT_FILES` 与 manifest 期望测试
- [x] 步骤 2：运行 `--export-contracts --contracts-out contracts` 生成两个契约文件
- [x] 步骤 3：运行 `--check-contracts` 与 `tests.test_contracts_sync`，确认退出码 0

### 任务 5：契约测试、ADR 与文档同步

**文件**

- 修改：`tests/test_storage_domain_contract.py`（补齐边界、能力协商、SLIC 与 `SleepCycle` 用例）、`.agent/decisions.md`、`docs/zh/contracts.md:12-34`、`docs/en/contracts.md`、`CLAUDE.md:52-56`
- 测试：`tests/test_storage_domain_contract.py`

**接口**

- 消费：T2–T4 产出的类型、常量与 `contracts/storage.json`
- 产出：完整回归测试、ADR 决策条目、双语契约清单第 18 项与 `CLAUDE.md` 跨仓契约数量更新

**验收**

- [x] 覆盖输入类表中全部 8 类输入，每类有断言
- [x] 性能、稳定、可调试、可观测、可扩展性各有对应契约字段与测试断言
- [x] 中英文契约清单各 18 行且顺序一致，`scripts/check_docs.py` 退出码 0
- [x] 全套最小验证集全绿（见检查点 C）

**验证**

- 命令：`PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -t . && .venv/bin/ruff format --check src tests scripts && .venv/bin/ruff check src tests scripts && .venv/bin/mypy src tests scripts && PYTHONPATH=src .venv/bin/python -m agent_gateway.cli.minod --check-contracts && PYTHONPATH=src .venv/bin/python -m agent_gateway.cli.minod --check-config-schema && python3 scripts/check_docs.py && PYTHONPATH=src .venv/bin/python scripts/check_overfitting.py`
- 期望：全部退出码 0，overfitting 0 findings

**依赖 / 规模**：T4 / M

- [x] 步骤 1：补齐 `tests/test_storage_domain_contract.py` 的 5 类输入测试
- [x] 步骤 2：在 `.agent/decisions.md` 追加 ADR（窄腰领域契约与端口、否决通用数据库协议、wiki claim 前置、睡眠维护与梦境巩固分离、5 项硬性要求的契约级落点与不加运行时开关的可扩展性解释）
- [x] 步骤 3：同步 `docs/zh/contracts.md`、`docs/en/contracts.md` 与 `CLAUDE.md` 的契约数量与清单
- [x] 步骤 4：运行全套最小验证集，记录退出码与证据

## 检查点

### 检查点 A（任务 2 后）

- [x] `tests/test_storage_domain_contract.py` 定向测试通过
- [x] `.venv/bin/mypy src/agent_gateway/core/memory_domain.py` 退出码 0

### 检查点 B（任务 4 后）

- [x] `--export-contracts` + `--check-contracts` 退出码 0
- [x] `contracts/manifest.json` 恰 18 项，`tests/test_contracts_sync.py` 全绿

### 检查点 C（任务 5 后）

- [x] 全套最小验证集全绿并附退出码
- [x] 中英文契约文档与 `CLAUDE.md` 同步完成

## 未覆盖输入类

| 输入或条件 | 期望行为 | 对应测试任务 |
|---|---|---|
| 非法 `scope_id`（含路径分隔符、空串、超 192 字符） | 抛 `BoundaryError`，含字段路径 | T2 |
| `Claim.status` 不在 `active\|contested\|resolved\|stale` | 抛 `BoundaryError` | T2 |
| 请求后端不支持的能力 | 抛 `CapabilityUnsupportedError`，`code == "capability_unsupported"`，不静默模拟 | T3 |
| `contract_version` 非 1 | 导出测试与消费方校验拒绝加载 | T4 |
| 契约文件超过 256 KB | `--check-contracts` 与 size 测试失败，按拆分路径扩展 manifest | T4 |
| 端口预算字段缺失或无续跑策略 | 契约校验失败并拒绝导出 `storage.json` | T3/T4 |
| 观测事件身份字段缺失 | 契约校验失败并报 `reason_code` 与 `trace_id` | T3/T5 |
| 能力协商失败 | 抛 `CapabilityUnsupportedError`，携带协商决策与 `trace_id`，不留半写入状态 | T3/T5 |

## 风险与回滚

| 风险 | 影响 | 缓解 | 回滚 |
|---|---|---|---|
| 第 18 个契约使 `--check-contracts` 或宿主契约校验失败 | 中 | 同步更新 manifest、`test_contracts_sync.py` 与 `docs/zh,en/contracts.md`；P0 不改宿主代码 | 删除 `contracts/storage.json`，从 `cli/contracts.py:CONTRACT_FILES` 移除 `("storage", "storage.json")` 与 `test_contracts_sync.py` 的 `"storage"` 期望，重跑 `--export-contracts --contracts-out contracts` 与 `--check-contracts`（判据：退出码 0） |
| 新增 `core/` 模块误导入 `services` 触犯 AST 守卫 | 高 | 仅依赖 `core/types.py`、`core/principal.py`、`core/conventions.py` | 删除 `core/memory_domain.py`、`core/storage_ports.py`，还原 `core/conventions.py` 错误码，重跑 `tests/test_architecture.py`（判据：0 offenders） |
| 领域语义未覆盖企业版实际需求 | 高 | 能力矩阵显式协商，不支持即拒绝 | 保留 P0 契约版本 1 不写生产，按需求升 `contract_version` 后重做 T2–T4 |
| `PORT_OBSERVABILITY_EVENTS` 与 `core/observability.py` 事件字段漂移 | 中 | T3/T5 断言四项身份字段与现有事件字段契约一致，P0 不改运行时发点 | 从 `core/storage_ports.py` 移除 `PORT_OBSERVABILITY_EVENTS` 与 `cli/storage_contract.py` 的 `observability` 段，重跑 `--export-contracts --contracts-out contracts` 与 `--check-contracts`（判据：退出码 0） |

**最脆弱假设：** 假设 A（个人版与企业版共享同一套领域语义与 scope/ACL）。若企业版要求不同的事实有效期或租户内规则继承语义，则 `contract_version` 需升为 2，P0 契约必须重做而非追加字段。

## 开放问题

- 无。所有阻塞问题已在规划期解决。

## 批准记录

- 状态：待批准（v2）
- 批准人：
- 批准时间：
- 变更：2026-12-31 用户追加 5 项硬性要求并确认边界（可扩展性、契约级预算、仅契约观测声明），由 v1 升级为 v2；任务结构与交付分档保留，T2–T5 扩展对应契约字段与验收。

## 执行与验证记录（2026-12-31）

- T1–T5 全部完成；三轮独立 review 各 3/4/5 条应修项全部修复后关闭（按协议最多三轮，不再开第四轮）。
- 宿主门禁全部实跑退出码 0：`unittest discover` 2546 tests OK (skipped=1)、`ruff format --check`、`ruff check`、`mypy` 585 files、`--check-contracts`、`--check-config-schema`、`check_docs.py` 55 文件、`check_overfitting.py` 794 文件 0 findings。
- VM L3 端到端（Lume `utility-env`，真实打包 `/Applications/Utility.app` 1.3.95 + 生产数据只读取一致副本 4.6 GB + 真实上游调用）：四角色就绪、生产规模 `neurons=5483/synapses=14737`，覆盖工作树 gateway 后 `--check-contracts`（18 契约）与 `--check-config-schema` 退出码 0，`P0_PROBE_OK`，真实 MCP `recall`/`memory_get`/`project_lookup`/`project_impact` 成功，优雅退出与二次重启恢复通过，日志 0 ERROR/Traceback；详见 `utility/.agent/sandbox.md` 运行记录。
- 未提交、未推送、未部署；宿主生产配置与运行实例未改动。
