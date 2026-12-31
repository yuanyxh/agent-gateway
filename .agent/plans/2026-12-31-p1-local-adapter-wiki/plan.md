# P1 本地参考适配器与 wiki 迁移实施计划

本文回答：把 P0 的 13 个领域端口落成可运行的本地参考适配器，并把现有笔记层迁移到 `{notes}/wiki/{确定性布局组织}`、停用 `{notes}/Extracts`，如何分任务落地且不破坏现有行为。

**目标：** 领域服务经端口访问存储，wiki 成为 Agent 一等检索对象，Extracts 存量完成校验迁移后停用。
**背景：** P0 已交付第 18 契约 `contracts/storage.json`（9 领域类型、13 端口、预算策略、诊断与观测事件声明），但业务仍直连 SQLite/Qdrant/mem0/notes；笔记层 `NotesArm` 每次 `os.walk` 扫目录、无索引与版本，`{notes}/Extracts` 曾有 26 份编造/部分编造与 11 条 stale。
**架构：** 在 `services/storage/` 建本地参考适配器包，逐一实现 `core/storage_ports.py` 的 13 个 Protocol，按 `PortCapabilities` 协商能力、按 `PortBudget` 执行预算与游标续跑、发 `storage.port.*` 事件；领域服务改从适配器工厂取端口。`{notes}/wiki/` 的 Markdown 是 `DocumentStore` 的 source of truth，`claims.jsonl` 与向量/全文/链接索引是派生数据。本计划中的 `{notes}` 指经 `core/config.py:386` `notes_dir(context)` 与 `core/scope.py:429` `bound_scope_id(context)` 解析后的当前租户/scope 笔记根，不是全局固定目录：本地租户为 `<notes root>/wiki/`，命名租户绑定活动 scope 时为 `<notes root>/scopes/<scope_id>/wiki/`。
**技术栈：** Python ≥3.12、mypy strict、unittest、ruff、`contract_version: 1`、Qdrant 1.21.0 / mem0 / SQLite / fastembed（现有依赖，不新增运行时开关）。
**计划状态：** 已批准（2026-12-31 用户 /goal「开始，改完 review（三轮），虚拟机端到端实跑 utility 验证（生产数据搬过去），允许真实调用」）
**依据：** `contracts/storage.json`、`core/storage_ports.py`、`core/memory_domain.py`、`utility/.agent/research.md:239-242,352-402`、`.agent/decisions.md` 2026-12-31 三条决策、P0 计划 `2026-12-31-p0-domain-contract.md`。

## 非目标

- 不做企业存储适配器（P2：Postgres+pgvector、S3 兼容对象存储、统一管理协议）；用户 2026-12-31 确认。
- 不改 utility 宿主代码、不新增配置键与运行时开关；P0 边界延续，用户 2026-12-31 确认。
- 不做睡眠维护管线、梦境/巩固管线与 Memorilla 实验（P4/P5）；`research.md:398-402` 排期。
- 不做降级兼容，不保留 `{notes}/Extracts` 旧写入路径；`CLAUDE.md:15` 架构升级一次到位，用户 2026-12-31 确认停用迁移。
- 不针对任何 agent 做提示词、消息模板或文本特化；用户 2026-12-31 架构红线。

## 全局约束

- Python ≥3.12、mypy strict、ruff format/check、18 契约与 `manifest.json` 逐字节一致、单契约 ≤256 KB。
- 依赖方向 `core/ ← services/* ← services/mcp/`，由 `tests/test_architecture.py` 守卫；`core` 不导入 `services`。
- 配置读取唯一入口 `core.config` accessor；禁止模块级配置/租户/路径快照与配置值默认参数。
- 架构升级一次到位，不保留旧实现、不做降级兼容、不加开关或配置项。
- 面向人文档不暴露内部字段（DOC-20），中英文同步；提交前跑最小验证集；提交、推送、删除、外发需用户授权。
- 删除优先移入废纸篓；`{notes}/Extracts` 迁移前整目录备份 `.bak-extracts-migration-<timestamp>`。
- 多企业多租户隔离：所有 wiki 路径、编译缓存、检索与迁移必须经 `notes_dir(context)` 与 `bound_scope_id(context)` 解析到当前租户/scope 根；写入前校验 `realpath` 位于该根内，跨租户或跨 scope 访问返回 `scope_invalid` 与 `trace_id`，禁止共享缓存或全局索引。

## 复杂度追踪

无。

## 假设

- 假设 A：现有 Qdrant 热/归档/冷层、SQLite 记忆图与 mem0 数据形态可由本地参考适配器无损承接；若不成立，先补数据对照再进入 T6。
- 假设 B：wiki 单页 ≤5 MB 且 ≤131,072 字符；若生产存在更大页，按章节拆页后迁移。
- 假设 C：生产规模 5,483 神经元 / 17,205 突触在 64/256 批大小与 30 s 超时下可完成全量回归；若不成立，降低默认批大小并增加批次。

## 取舍

| 决策 | 代价 | 什么证据会让我改主意 |
| --- | --- | --- |
| Markdown 作 source of truth，索引与 `claims.jsonl` 派生 | 每次写入需更新编译缓存，读路径多一层 | 实测编译缓存延迟 >200 ms 或一致性缺陷频发 |
| 按 T1-T8 依赖排序串行交付 | 总工期长，不能全波次并行 | 出现可独立并行且无共享契约冲突的证据 |
| 一次到位停用 Extracts、不做降级兼容 | 升级窗口需同步切换 gateway 与笔记层 | 宿主旧版本无法停机升级 |
| 预算数值按本地后端标定而非通用常量 | 换来企业后端时须重新标定 | P2 企业适配器落地时按真实数据库重测 |

## 交付分档

| 阶段 | 范围 | 交付标准 |
| --- | --- | --- |
| MVP | T1-T3 | 适配器骨架 + wiki 落盘 + 编译缓存与 4 个工具，隔离环境闭环可独立验收 |
| 完整版 | T1-T8 | Extracts 迁移、13 端口全改接、观测发点、契约与双语文档同步、行为回归通过 |
| 增强 | 后续 | 矛盾聚类、过时仪表盘、Dreaming 流程与性能压测，不阻塞本次验收 |

## 存储与迁移

| 场景 | 行为 |
| --- | --- |
| 首次运行（无数据文件） | 在当前租户/scope 的 `notes_dir(context)` 下创建 `wiki/` 与 `sources/`、`entities/`、`concepts/`、`syntheses/`、`reports/`、`_attachments/`、`_views/`、`memory/`，首次写入时落盘并编译该租户/scope 专属 `claims.jsonl` |
| 有旧格式数据 | 仅迁移当前租户/scope 的 `notes_dir(context)/Extracts`，整目录备份 `.bak-extracts-migration-<timestamp>`；按 20 份/批迁入同一租户/scope 的 wiki，无出处标 `stale`；保留源 Extracts 与备份，人工确认迁移报告后再移入废纸篓，不跨租户读取或写入 |
| 数据文件解码失败 | 单页改名 `.corrupt-<timestamp>`，从 `claims.jsonl` 或备份重建并记日志，不阻塞其余页 |
| 旧版本程序写回 | 按 `CLAUDE.md:15` 不做降级兼容；旧版本不可识别 `{notes}/wiki/`，禁止对 wiki 目录写入；回滚前必须先停服，否则旧版 `NotesArm` 会扫描 `wiki/` 并把 frontmatter 当作笔记正文 |
| 旧版本读到新数据 | 旧版 `NotesArm` 会扫描 `{notes}/wiki/` 并把 frontmatter 当作笔记正文，因此回滚必须先停服；随后仅在当前租户/scope 的 `notes_dir(context)` 内从 `.bak-extracts-migration-<timestamp>` 恢复 `Extracts`，把同根下 `wiki/` 与 `_ports/` 移入废纸篓，回退到当前已部署基线（不回退到 `2c1d0a5`） |

## 性能与资源预算

游标端口超限返回 `budget_exceeded` + `trace_id` + `request_id` + `next_cursor` + `truncated: true`，调用方按游标续跑直至完成；非游标端口超限返回 `budget_exceeded` + `trace_id` + `request_id`，调用方缩小批次或切片重试。所有数值为本地参考适配器实测标定起点。

| 游标端口 | 默认 / 最大批 | 单批超时 | 单条字符上限 |
| --- | --- | --- | --- |
| MemoryStore、VectorIndex、GraphStore、Outbox、UsageStore、QualityStore、ProjectGraphStore | 64 / 256 | 30 s | 32,768 |
| DocumentStore | 32 / 128 | 30 s | 131,072 |

| 非游标端口 | 默认 / 最大批 | 单批超时 | 单条字符上限 |
| --- | --- | --- | --- |
| BlobStore、SchedulerLease、Embedder、Reranker、Policy | 16 / 64 | 30 s | 32,768 |

| 专项流程 | 上限 | 超限行为 | 续跑与验收基线 |
| --- | --- | --- | --- |
| wiki 单页写入 | 5 MB / 131,072 字符 | 拒绝并提示按章节拆页 | 超限页不阻塞其他页 |
| `claims.jsonl` 编译 | 32 页/批、30 s/批 | 返回 `next_cursor` | 按游标续跑至全量一致 |
| Extracts 存量迁移 | 20 份/批、30 s/批 | 返回 `next_cursor` | 逐份记录状态与校验结果，断点可续跑 |
| 全文与向量索引重建 | 64 页/批、30 s/批 | 返回 `next_cursor` | 按游标续跑，完成后点数与页面数一致 |

## 文件结构

| 文件 | 动作 | 职责 |
| --- | --- | --- |
| `src/agent_gateway/services/storage/__init__.py` | 新建 | 本地参考适配器工厂与端口注册表 |
| `src/agent_gateway/services/storage/budgets.py` | 新建 | 13 端口 `PortBudget` 标定数值与超限续跑辅助 |
| `src/agent_gateway/services/storage/document.py` | 新建 | DocumentStore 本地适配器、wiki 落盘与 `claims.jsonl` 编译 |
| `src/agent_gateway/services/storage/wiki.py` | 新建 | `WikiPage`/`Claim`/`Evidence` 与 Markdown frontmatter 映射、lint |
| `src/agent_gateway/services/storage/wiki_tools.py` | 新建 | `wiki_search`、`wiki_get`、`wiki_apply`、`wiki_lint` 工具处理器 |
| `src/agent_gateway/services/storage/migrate_extracts.py` | 新建 | Extracts 校验迁移、备份、报告与游标续跑 |
| `src/agent_gateway/services/storage/local_ports.py` | 新建 | 其余 12 端口的本地参考适配器实现 |
| `src/agent_gateway/services/retrieval/arms/recall.py` | 修改 | `NotesArm:569` 改走 DocumentStore 端口与检索 profile |
| `src/agent_gateway/services/summarize/constants.py` | 修改 | `extracts_dir:27-28` 改为 wiki 目录 |
| `src/agent_gateway/services/summarize/refine.py` | 修改 | `search_extracts:140` 等改走 wiki 检索 |
| `src/agent_gateway/services/summarize/writer.py` | 修改 | `_inside_extracts:44` 等改走 wiki 写入 |
| `src/agent_gateway/cli/summarize_contract.py` | 修改 | `130,185` 路径契约同步 |
| `src/agent_gateway/core/storage_ports.py` | 修改 | 补 `BudgetPolicyError` 诊断字段校验与观测发点钩子 |
| `contracts/*.json` | 修改 | 工具、观测、配置与提示词契约按导出链同步 |
| `docs/zh/`、`docs/en/`、`utility/docs/{zh,en}/` | 修改 | 双语同步 wiki 路径、工具与迁移说明 |
| `tests/` | 新建/修改 | 端口、wiki、迁移、观测与回归测试 |

## 依赖图

```mermaid
flowchart TD
    T1[T1 适配器骨架与预算标定] --> T2[T2 DocumentStore 与 wiki 落盘]
    T2 --> T3[T3 编译缓存与 wiki 四工具]
    T3 --> T4[T4 NotesArm 改接与检索 profile]
    T3 --> T5[T5 Extracts 迁移与消费者改接]
    T1 --> T6[T6 核心三端口与服务改接]
    T6 --> T7[T7 运营端口与服务改接]
    T7 --> T8[T8 模型侧端口与契约文档同步]
    T5 --> T8
```

任务索引见 [tasks.md](tasks.md)。

## 任务

各任务的完整文件清单、接口、验收、验证命令与步骤见 [tasks.md](tasks.md)。任务按依赖图分三段：T1-T3 为 MVP，T4-T5 为笔记层切换，T6-T8 为全端口改接与收口。

## 检查点

### 检查点 A（T1-T3 后）

- [x] 8 个任务的前 3 项全部测试通过，mypy strict 与 ruff 通过。
- [x] 隔离环境完成「写 claim → 落 `{notes}/wiki/` → 编译 `claims.jsonl` → `wiki_get` 读回」闭环。
- [x] 预算超限返回 `budget_exceeded` 与 `next_cursor`，续跑后数据完整。

### 检查点 B（T4-T5 后）

- [x] `NotesArm` 与 summarize 链路不再访问 `{notes}/Extracts`。
- [x] Extracts 存量按批迁移并输出校验报告；生产副本实跑 796 份 `.md`（含子目录），29 份编造/部分编造与 792 份无出处标 `stale`，不进入有效检索。
- [x] 检索结果与原路径行为回归对照通过，无新增 ERROR/Traceback。

### 检查点 C（T6-T8 后）

- [x] 13 个端口全部由本地参考适配器提供，其中 6 个经 `services/storage/backend_ports.py` 的后端委托适配器保留现有 mem0/Qdrant/SQLite/fastembed 语义；6 个目标服务文件经 `create_local_storage(context).get("<PortName>")` 访问端口，直连后端调用为 0，AST 守卫 `CHECKPOINT_C_DIRECT_BACKEND_TARGET` 严格为 0。
- [x] 3 个 `storage.port.*` 观测事件在运行时发点，身份字段齐备。
- [x] 双租户/双 scope 隔离矩阵通过，wiki 与 `claims.jsonl` 无交叉可见。
- [x] 两仓契约、双语文档、全量单测与隔离 L3 回归全绿。

## 未覆盖输入类

| 输入或条件 | 期望行为 | 对应任务 |
| --- | --- | --- |
| 空 wiki 目录 | 返回空检索结果，不崩溃 | T3 |
| 单页超过 5 MB | 拒绝写入并返回 `budget_exceeded`，提示拆页 | T2 |
| 无出处的旧 Extracts 条目 | 标 `stale` 并写入校验报告，不作为有效 claim | T5 |
| 损坏的 Markdown 页面 | 改名 `.corrupt-<timestamp>`，从缓存或备份重建 | T2 |
| 能力不支持的端口调用 | 返回 `capability_unsupported` 与 `trace_id`/`request_id` | T1 |
| 跨租户或跨 scope 访问 wiki | 返回 `scope_invalid` 与 `trace_id`，不读写目标路径 | T2、T5 |

## 风险与回滚

| 风险 | 影响 | 缓解 | 回滚 |
| --- | --- | --- | --- |
| Extracts 编造/陈旧内容迁入污染知识层 | 高 | 迁移前备份、逐份校验、无出处标 `stale`、编造条目单独复核 | 先停服，从 `.bak-extracts-migration-<时间戳>-<随机后缀>` 恢复 `{notes}/Extracts`，把 `{notes}/wiki/` 与 `{notes}/_ports/` 移入废纸篓，用 P1 前已提交基线 `ad3a7f6` 重新打包部署（保留其代理互操作修复）并重启复查 |
| 全端口改接引发行为回归 | 高 | 每任务跑全量单测 + 隔离 L3 行为对照 | 先停服，恢复 `{notes}/Extracts`、把 `{notes}/wiki/` 与 `{notes}/_ports/` 移入废纸篓，仅还原 P1 未提交改动并用 `ad3a7f6` 重新打包部署，重跑全量单测 |
| 单页超 5 MB 导致编译超时 | 中 | 写入前拒绝并提示按章节拆页 | 移走超限页到废纸篓，从 `claims.jsonl` 或备份重建 |
| 预算数值与真实后端不符 | 中 | 以生产规模 5,483 神经元 / 17,205 突触做先验基线 | 调整 `services/storage/budgets.py` 数值并重跑契约测试 |
| wiki 路径忽略租户/scope 造成跨企业串读串写 | 高 | 所有路径经 `notes_dir(context)` 解析并做 `realpath` 根内校验，缓存与索引按租户/scope 隔离，双租户矩阵测试 | 暂停迁移，从 `.bak-extracts-migration-<timestamp>` 恢复受影响租户/scope 的 Extracts，移走错误 wiki 目录并修复路径校验后重跑隔离测试 |

**可执行回滚顺序（与当前仓库状态一致）：** P1 全部未提交，HEAD 为 `ad3a7f6`（父提交 `2c1d0a5` 为 P0 契约），不存在可 `git revert` 的任务提交；回退到 `2c1d0a5` 会丢弃 `ad3a7f6` 的代理互操作修复，禁止这样做。按 `CLAUDE.md:15` 不做降级兼容，旧版 `NotesArm` 会扫描 `{notes}/wiki/` 并把 frontmatter 当作笔记正文，因此必须先停服，再依次：从 `.bak-extracts-migration-<timestamp>` 恢复 `{notes}/Extracts` → 把 `{notes}/wiki/` 与 `{notes}/_ports/` 移入废纸篓 → 仅还原 P1 未提交改动（禁止整体回退工作区，避免误伤 Responses 互操作修复与 INT-01..INT-05 规则等非 P1 未提交工作）→ 用 `ad3a7f6` 重新打包部署（当前已部署的 1.3.98 wheel 含 P1 代码，不能作为回滚目标；`ad3a7f6` 已含代理互操作修复，不得回退到 `2c1d0a5`）→ 重启并复查健康与日志。

## 开放问题

- 无。所有阻塞问题已在规划期解决。

## 批准记录

- 状态：已批准；实施完成，检查点 C 全部达成
- 批准人：用户
- 批准时间：2026-12-31（/goal「开始，改完 review（三轮），虚拟机端到端实跑 utility 验证（生产数据搬过去），允许真实调用」）
