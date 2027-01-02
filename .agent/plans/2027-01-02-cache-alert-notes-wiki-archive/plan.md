# 缓存率预警与通知协议、notes 检索纯 wiki 化、数据归档保留实施计划

**目标：** 在 gateway 落地可扩展的预警/通知两层协议与当天按模型缓存率预警（响应注记 + macOS 通知），把 notes 检索层彻底收敛到 `{notes}/wiki`，把摘要流水线错误日志迁到日志同路径，并把全部定时删源改为先 tar.gz 归档再删源、归档保留 365 天。

**背景：** cgpt6.3 曾因代码问题缓存率极低而无告警；当前 `NotesArm` 仍扫描全 notes 根（排除目录与无 frontmatter 过滤），`pipeline_error_log.jsonl` 也写在 notes 根；`api_usage`/`tool_output`/`gateway_log`/trace/quality/投影历史均为到期直接 DELETE，企业对硬删敏感。

**架构：** 新增 `services/alert/`（预警协议 + 通知协议 + 缓存率适配 + macOS 目录投递适配）与 `services/archive/`（归档导出、tar.gz 校验、账本、恢复）；检索层用 `WikiArm` 取代 `NotesArm`，`wiki_search` 成为唯一 notes 派生入口；`error_log_path()` 改指向 `gateway_cache()`，与其余 gateway 日志同目录；归档管理器接入所有定时清理点，保留租户根隔离。

**技术栈：** Python ≥3.12、标准库 `tarfile`/`hashlib`/`json`/`asyncio`、现有 `MeshRouter`/`DirectoryTransport`、`api_usage` SQLite、Swift `NotificationManager` / `EventBus`。

**计划状态：** 已完成（T1–T9 落地，两轮独立审查收敛，VM L3 与手动触发验证通过；见 `evidence/vm-e2e.md`）

**依据：** 用户 2027-01-02 三项要求与三项拍板（当天按模型 90% + 稳定门槛且 `x` 可配；删检索层保留 `notes.dir` 指向根；全部定时删改归档保留 365 天），以及补充要求（无计价因子时缓存率警告照常显示、PRO-07 文件隔离、`pipeline_error_log.jsonl` 挪到日志同路径）；`docs/zh/architecture.md`、`docs/zh/contracts.md`、`CLAUDE.md` 常驻约束。

## 非目标

- 不实现邮件 / Webhook / 企微 / 钉钉适配器本体：本次只交付协议与注册表，后续只加适配器不改核心（用户明确「后面还会有」）。
- 不归档 `lifecycle.purge_expired`：它是 `weekly` 手动适配器的记忆生命周期物理删除（非定时、非分析数据），保留 tombstone + outbox 语义（依据用户「log/token_usage 这些可长期用于分析的数据」与本次拍板「全部定时删」的定时范围）。
- 不改 notes 内容写入、沉淀、git 提交与 wiki 编译链路：用户限定「检索只通过 `{notes}/wiki`」，唯一例外是 T9 把 `pipeline_error_log.jsonl` 从 notes 根迁到日志目录。
- 不在本次计划内执行生产写、部署或提交；授权另行取得（依据 `CLAUDE.md` 授权边界）。

## 全局约束

- 依赖方向 `core/ ← services/* ← services/mcp/`；`core` 不导入 `services`；AST 守卫 `tests/test_architecture.py`。
- 配置唯一来源 `agent-gateway.yaml`，accessor 经 `core.config` 且 `context` 感知；禁止模块级配置/租户/路径快照与配置值默认参数（`tests/test_config_reload_guard.py`）。
- 配置键、契约、中英文档（`docs/zh/`、`docs/en/`）、utility `Sources/Core/GatewayConfigSchema.swift` 与 `GatewayConfigWriter.swift` 同一次改动同步；DOC-20 面向人文档不暴露内部表/列/字段。
- 非用户可感知文本一律英文（代码注释、docstring、日志、内部错误消息、测试名与断言消息）；用户可感知文案走 `Resources/<lang>.json`；中英文档双写。
- 删除文件/数据优先移废纸篓；归档 tar.gz 超保留期后移废纸篓而非 `unlink`。
- 不硬编码个人目录；路径来自 `TenantContext.root` 或显式配置，`ensure_within_root` 校验。
- 警告阈值只允许「用户显式配置」来源（`retrieval-no-fitted-thresholds.md`）；`x` 为配置键默认值 90%，不是拟合常数。
- 归档文件与预警均按 `tenant_id` / `scope_id` 隔离，企业路径落在 `TenantContext.root` 下，不跨租户。
- PRO-07 协议与适配层文件隔离：`services/alert/protocol.py`、`notifier.py` 只含协议类型与调度注册表，不导入具体适配；`services/alert/adapters/<name>.py` 一文件一适配；`services/alert/factory.py` 负责按配置装配注册；新增邮件/Webhook/企微/钉钉只新增适配文件与注册条目，不改协议核心与业务流程。
- 日志同路径指 `gateway_cache()`（`GATEWAY_CACHE`，默认 `~/.cache/agent-gateway`，即 `server.log`/`summarize.log`/`token_proxy.log` 所在目录）；`error_log_path()` 改返该目录下的 `pipeline_error_log.jsonl`，每行仍由 `write_error_log` 携带 `tenant_id`/`scope_id` 身份字段，企业部署通过独立 `GATEWAY_CACHE` 实现物理隔离。

## 复杂度追踪

无。

## 假设

- 假设 A：预警统计的「当天」按 `api_usage.timestamp` 的本地日界（`date('now','start of day')`，与 `proxy_models.handle_usage_summary` 一致）；若需 UTC 日界，改为显式 UTC 参数。
- 假设 B：按模型分别统计，模型名取 `api_usage.model`（上游实际模型名，与响应注记展示模型一致）；若应按客户端请求模型分组，改为 `requested_model`。
- 假设 C：macOS 通知经现有 Mesh `DirectoryTransport` 投递到 `<root>/mesh/inbox/utility-notifier/`，Swift 宿主轮询该目录并发布 `AppEvent.notify`；若宿主无 GUI 运行则通知降级为仅落盘日志与响应注记，不阻塞响应。
- 假设 D：`pipeline_error_log.jsonl` 迁至 `gateway_cache()` 与 `summarize.log` 同目录；该文件保持追加写入、不轮转、不新增定时删，多租户靠每行身份字段区分或由企业部署设置独立 `GATEWAY_CACHE`。

## 取舍

| 决策 | 代价 | 什么证据会让我改主意 |
|---|---|---|
| 预警/通知分两层协议，内置缓存率与 macOS 适配 | 多一层接口与注册表；每条通知多一次目录投递 | 后续新增邮件/Webhook/企微时若都要改核心调度代码，说明抽象不够 |
| 当天按模型累计 + 稳定门槛（≥20 次且 ≥30 分钟） | 会话初期不显示预警，退化发现延迟 ≤30 分钟 | 生产出现 <30 分钟内缓存率骤降且造成显著费用损失 |
| 用 `WikiArm` 替代 `NotesArm` 而非直接删掉 notes 阶段 | 保留一个薄适配层；wiki 召回仍受 `wiki_search` 权威/出处门禁 | 用户要求 recall 完全不召回 wiki 内容 |
| 归档采用「JSONL 导出 + tar.gz(compresslevel=6) + SHA-256 校验 + 先校验后删源 + 账本」 | 到期清理从毫秒级 SQL 变为有界后台任务，需磁盘临时空间 | 归档任务连续超预算或压缩率显著低于直接保留原库 |
| 归档超 365 天移废纸篓而非硬删 | 废纸篓占用需用户手动清空 | 企业部署要求自动物理清除且提供合规开关 |
| 保留 `NOTE_EXCLUDE_DIRS`/`NOTE_EXTENSIONS` 供 summarize 使用 | 两项配置键不随检索层移除；检索侧消费点清零 | 用户要求连 summarize 的输入过滤一并移除 |
| 错误日志迁到 `GATEWAY_CACHE` 而非 `<root>/logs` | 与 `gateway_cache()` 下全部 `*.log` 同目录，配置零新增 | 用户要求日志目录改到租户根下独立 `logs/` |

## 交付分档

| 阶段 | 范围 | 交付标准 |
|---|---|---|
| MVP | T1–T4 | 缓存率预警与响应注记、macOS 通知闭环可用，可独立验收 |
| 完整版 | T1–T9 | notes 检索纯 wiki 化、错误日志迁出 notes 根、全定时删归档改造、契约双语同步与全门禁 rc=0 |
| 增强 | 后续 | 邮件/Webhook/企微/钉钉适配器、宿主 FSEvents 实时通知、归档恢复 CLI 图形化 |

## 存储与迁移

| 场景 | 行为 |
|---|---|
| 首次运行（无数据文件） | 创建 `<root>/archives/` 与 `ledger.json`（空清单）；通知目录 `<root>/mesh/inbox/utility-notifier/` 按需创建 |
| 有旧格式数据 | 现有 `api_usage`/`tool_output`/`gateway_log`/`quality_events`/投影历史表结构不变；旧数据按新归档规则在到期日进入归档，不一次性迁移 |
| notes 根已有 `pipeline_error_log.jsonl` | 首次切换到新路径时整文件移动到 `GATEWAY_CACHE/pipeline_error_log.jsonl`；目标已存在则按行合并去重后把旧文件移废纸篓，不覆盖丢行 |
| 数据文件解码失败 | 归档 tar.gz 校验失败或 SHA-256 不符时中止删源，把损坏包改名 `.corrupt-<timestamp>` 并记 `WARNING`，源行保留 |
| 旧版本程序写回 | 旧版本不认识 `archives/`、`proxy.cacheAlert.*`、`archive.*` 配置键，忽略后按原表写回；不影响已归档数据 |
| 旧版本读到新数据 | 旧版本只读到尚未归档的近期行，行为与到期 DELETE 一致；归档包可用 `scripts/restore_archive.py --dry-run` 预览、`--apply` 按表/列白名单回灌 |

降级路径：归档失败时保留源行并记录 `archive_failed` 事件；预警查询/投递失败时 `build_note` 省略 `(缓存率<=x%)` 段且不影响响应；`proxy.cacheAlert.enabled=false` 或 `archive.enabled=false` 立即恢复旧行为。

## 性能与资源预算

| 项 | 上限 | 超限行为 | 超限后续跑与完整性 | 验收基线 |
|---|---|---|---|---|
| 当天缓存率查询 | 500 ms（`busy_timeout=500 ms`） | 返回 `None`，不显示预警段 | 60 s 进程内按 `(tenant, model, date)` 缓存；下次请求重算 | 查询超时不增加代理响应尾延迟 |
| 缓存率统计最小样本 | 20 次请求且距该模型当日首次 ≥30 分钟 | 不预警、不追加注记 | 满足门槛后自动生效，无需重启 | 初始请求不误报 |
| 预警事件分发 | 每 sink 2 s、≤8 sinks、去重冷却 3600 s、环形缓冲 200 条 | 超时 sink 记 `WARNING` 并跳过 | 其他 sink 继续执行；同 `dedup_key` 冷却期内不重复发 | 单个 sink 故障不影响其余 |
| macOS 通知投递 | 单次 2 s、并发 ≤4、重试 0 | 落盘失败记 `WARNING`，响应注记仍然生效 | 文件保留在 inbox，宿主下次轮询消费 | 宿主离线时代理可用 |
| 归档单轮 | 120 s、20000 行/批、50 MB/包、compresslevel=6 | 写 `next_cursor` 到账本并退出本轮 | 下一轮按游标续跑，账本标 `truncated: true` | 10 倍数据下无 OOM 与长事务锁 |
| 归档保留期 | 365 天 | 到期包移废纸篓（不硬删） | 账本记 `moved_to_trash`，可手动从废纸篓恢复 | 到期包 100% 可定位 |
| `WikiArm` 检索 | limit ≤10、2 s、仅记忆层空时进入 | 超时返回空 `ArmResult` 并记 `stats.error` | 不改变主结果顺序 | 非 wiki 笔记 0 命中 |

## 文件结构

| 文件 | 动作 | 职责 |
|---|---|---|
| `src/agent_gateway/services/alert/protocol.py` | 新建 | `AlertEvent`、`AlertSink`、`AlertRegistry`（去重/冷却/有界分发） |
| `src/agent_gateway/services/alert/notifier.py` | 新建 | `Notification`、`NotificationAdapter`、`NotificationDispatcher` 与适配器注册表 |
| `src/agent_gateway/services/alert/cache_rate.py` | 新建 | 当天按模型缓存率统计、稳定门槛判定、`CacheRateAlertSink` |
| `src/agent_gateway/services/alert/adapters/macos.py` | 新建 | `MacOSNotificationAdapter`：经 Mesh `DirectoryTransport` 投递 |
| `src/agent_gateway/services/alert/factory.py` | 新建 | 按配置组装默认 dispatcher 与适配器注册表 |
| `src/agent_gateway/services/archive/retention.py` | 新建 | `ArchiveSpec`、`ArchiveManager`（导出/打包/SHA-256/删源/账本/续跑/过期移废纸篓） |
| `scripts/restore_archive.py` | 新建 | 归档回灌工具（默认 dry-run，白名单表/列） |
| `src/agent_gateway/services/proxy/proxy_response_note.py` | 修改 | `build_note` 与 `NoteBuilder` 增加 `cache_warning` 段 |
| `src/agent_gateway/services/proxy/proxy_rewrite.py` | 修改 | `_note_sink_kwargs` 注入 `cache_warning_lookup` |
| `src/agent_gateway/services/proxy/usage_db.py` | 修改 | `init_db`/`init_tool_output_db`/`record_gateway_log` 到期改为归档优先 |
| `src/agent_gateway/services/proxy/token_proxy.py` | 修改 | 启动装配 `AlertRegistry`/`NotificationDispatcher` 并回调缓存率评估 |
| `src/agent_gateway/services/retrieval/arms/wiki.py` | 新建 | `WikiArm`：薄封装 `wiki_search` |
| `src/agent_gateway/services/retrieval/arms/recall.py` | 修改 | 删除 `NotesArm` 与 `_plain_files`/`_plain_items`/`search` |
| `src/agent_gateway/services/mcp/server_recall_tools.py` | 修改 | `notes` 阶段换 `WikiArm` |
| `src/agent_gateway/services/memory/service.py` | 修改 | `NotesArm` 换 `WikiArm`；`NotesSettings` 用法改 `config.notes_dir` |
| `src/agent_gateway/services/retrieval/gate/thresholds.py` | 修改 | `FLOOR_KEYS`/`PROVISIONAL_FLOORS` 去掉 `notes_*` |
| `src/agent_gateway/services/retrieval/autocalibrate.py` | 修改 | 去掉 `NOTES_COVERAGE` 标定 |
| `src/agent_gateway/services/retrieval/text/matching.py` | 修改 | 移除仅 notes 检索使用的 `notes_coverage`/`notes_snippet` |
| `src/agent_gateway/core/settings.py` | 修改 | 移除 `NotesSettings`、`DEFAULT_NOTE_EXTENSIONS` |
| `src/agent_gateway/core/config_defaults.py` | 修改 | 新增 `proxy.cacheAlert.*`、`proxy.notify.macos`、`archive.*` 默认值 |
| `src/agent_gateway/core/config_schema.py` | 修改 | 登记新配置键 |
| `src/agent_gateway/core/config.py` | 修改 | 新增对应 accessor |
| `src/agent_gateway/services/memory/sync_store.py` | 修改 | `prune_history` 到期先归档后删源 |
| `src/agent_gateway/services/retrieval/trace.py` | 修改 | `_prune` 到期先归档 jsonl 后删源 |
| `src/agent_gateway/services/quality/store.py` | 修改 | `prune` 到期先归档 `quality_events` 后删源 |
| `utility/Sources/Notification/MeshNotificationBridge.swift` | 新建 | 轮询 inbox 并发布 `AppEvent.notify`，处理后移废纸篓 |
| `utility/Sources/App/AppDelegate.swift` | 修改 | 启动 `MeshNotificationBridge` |
| `src/agent_gateway/services/summarize/summary_llm.py` | 修改 | `error_log_path()` 改返 `gateway_cache() / "pipeline_error_log.jsonl"` |
| `src/agent_gateway/cli/summarize_contract.py` | 修改 | `paths.error_log` 描述改 `<GATEWAY_CACHE>/pipeline_error_log.jsonl` |
| `contracts/*.json`、`docs/{zh,en}/`、`utility/Sources/Core/GatewayConfigSchema.swift` | 修改 | 契约与中英文档同步（含 `summarize.json` 与日志路径文档） |

## 依赖图

```mermaid
flowchart TD
    T1[T1 预警与通知协议] --> T2[T2 缓存率适配与配置]
    T2 --> T3[T3 响应注记追加]
    T1 --> T4[T4 macOS 通知适配]
    T2 --> T4
    T5[T5 notes 检索纯 wiki 化]
    T9[T9 错误日志迁至日志同路径]
    T6[T6 归档核心与恢复] --> T7[T7 定时删改归档]
    T3 --> T8[T8 契约文档与全门禁]
    T9 --> T8
    T4 --> T8
    T5 --> T8
    T7 --> T8
```

## 改动后架构图

```mermaid
flowchart TD
    Usage[api_usage / token_proxy] --> CacheRate[CacheRateAlertSink.daily_cache_stats]
    CacheRate -->|stable 且 rate <= x| AlertReg[AlertRegistry.emit]
    AlertReg --> Disp[NotificationDispatcher.emit]
    Disp --> Mac[MacOSNotificationAdapter]
    Mac --> Inbox[mesh/inbox/utility-notifier/*.json]
    Inbox --> Bridge[MeshNotificationBridge]
    Bridge --> Event[AppEvent.notify -> NotificationManager]
    Usage --> Lookup[cache_warning_lookup]
    Lookup -->|stable 且 rate <= x| Note[build_note 追加 缓存率<=x%]
    Note --> Resp[代理响应注记]

    Recall[recall Pipeline] --> WikiArm[WikiArm.search]
    WikiArm --> WikiSearch[wiki_search]
    WikiSearch --> WikiDir["{notes}/wiki"]
    Recall -->|NotesArm 已移除| Removed[全 notes 根扫描 不采用]

    Summarize[summarize 错误写入] --> ErrLog["GATEWAY_CACHE/pipeline_error_log.jsonl"]
    ErrLog --> SameDir["与 summarize.log 等日志同目录"]
    NotesRoot["notes 根"] -->|不再写错误日志| GitOnly[仅 git 与 wiki 内容]

    Cleanup[定时清理入口] --> Arch[ArchiveManager.archive_rows / archive_file]
    Arch --> Tar["<root>/archives/<date>/*.tar.gz + SHA-256"]
    Tar -->|verify ok| Ledger[ledger.json 游标账本]
    Ledger --> Delete[删源行 / 移源日志]
    Tar -->|365d 到期| Trash[移废纸篓 不硬删]
    Arch -->|验证失败| Keep[保留源行 + WARNING]
```

## 逻辑与取舍图

```mermaid
flowchart TD
    Start[请求结束 / 定时清理触发] --> Q{缓存率样本稳定?}
    Q -->|否 初始窗口| Silent[不显示预警与注记]
    Q -->|是 且 rate <= x| Warn[生成 AlertEvent + 注记段]
    Q -->|是 且 rate > x| Normal[正常注记]
    Warn --> Dedup{dedup_key 冷却中?}
    Dedup -->|是| SkipNotify[仅注记 不重复通知]
    Dedup -->|否| Notify[投递通知适配器]
    Notify -->|失败| Fallback[WARNING + 注记仍生效]

    Cleanup --> ArchOk{tar.gz 与 SHA-256 校验通过?}
    ArchOk -->|否| Abort[中止删源 保留源数据]
    ArchOk -->|是| Cursor{达到 120s / 20000 行 / 50MB?}
    Cursor -->|是| Resume[写 next_cursor 下轮续跑]
    Cursor -->|否| Done[删源并提交账本]
```

## 任务

### 任务 1：预警与通知两层协议

**文件**

- 新建：`src/agent_gateway/services/alert/{__init__,protocol,notifier}.py`
- 测试：`tests/test_alert_protocol.py`

**接口**

- 消费：`core.tenant.TenantContext`、`core.observability.emit_port_event`（可选）
- 产出：`AlertEvent(kind, severity, title, body, tenant_id, scope_id, model, metric, dedup_key, occurred_at, trace_id)`、`AlertSink(name, emit(event)->bool)`、`AlertRegistry.register(sink)` / `emit(event)->int`；`Notification(title, body, channel, severity, dedup_key, metadata)`、`NotificationAdapter(name, deliver(notification)->bool)`、`NotificationDispatcher.register(adapter)` / `emit(notification)->int`

**验收**

- [ ] 同一 `dedup_key` 在 3600 s 冷却期内只投递一次，冷却后恢复
- [ ] 任一 sink/adapter 抛异常或超时 2 s 时其余继续投递，返回成功计数
- [ ] 注册表上限 8 个 sink、环形缓冲 200 条，超限时丢弃最旧事件并记录 `WARNING`
- [ ] PRO-07 文件隔离：`protocol.py`/`notifier.py` 0 处具体适配 import，新增适配只增文件与装配注册

**验证**

- 命令：`cd /Users/yuanyxh/Documents/selfdata/projects/agent-gateway && .venv/bin/python -m pytest tests/test_alert_protocol.py -q`
- 期望：全部通过

**依赖 / 规模**：无 / M

- [ ] 步骤 1：写失败测试覆盖去重、超时隔离、上限
- [ ] 步骤 2：实现 `AlertRegistry` 与 `NotificationDispatcher`
- [ ] 步骤 3：跑验证命令确认通过

### 任务 2：当天按模型缓存率预警适配与配置

**文件**

- 新建：`src/agent_gateway/services/alert/cache_rate.py`
- 修改：`core/config_defaults.py`、`core/config_schema.py`、`core/config.py`、`services/proxy/token_proxy.py`
- 测试：`tests/test_cache_rate_alert.py`

**接口**

- 消费：`usage_db.db_path(context)`、`api_usage` 表（`timestamp`/`model`/`input_tokens`/`cache_read_tokens`/`cache_creation_tokens`）
- 产出：`daily_cache_stats(context, model) -> dict[str, float | int | bool]`（`requests`、`rate`、`stable`、`elapsed_minutes`、`threshold_pct`）、`CacheRateMonitor.on_usage(context, model) -> AlertEvent | None`

**验收**

- [ ] 当天请求 <20 或距该模型首次 <30 分钟时返回 `stable=False` 且 `on_usage` 返回 `None`
- [ ] 稳定且 `rate <= threshold_pct` 时产生 `kind="cache_rate_low"` 的 `AlertEvent`，`dedup_key` 含 tenant/model/date
- [ ] `proxy.cacheAlert.thresholdPct` 可配置，默认 90.0，范围 1–100，超界钳制

**验证**

- 命令：`.venv/bin/python -m pytest tests/test_cache_rate_alert.py -q && PYTHONPATH=src .venv/bin/python -m agent_gateway.cli.minod --check-config-schema`
- 期望：全部通过，config schema ok

**依赖 / 规模**：T1 / M

- [ ] 步骤 1：写失败测试（初始窗口、阈值边界、可配置 x）
- [ ] 步骤 2：实现统计与 sink，接入 token-proxy 记录后回调
- [ ] 步骤 3：跑验证命令确认通过

### 任务 3：响应注记追加缓存率标记

**文件**

- 修改：`services/proxy/proxy_response_note.py:96-129,270-308`、`services/proxy/proxy_rewrite.py:131-143`
- 测试：`tests/test_cache_rate_note.py`

**接口**

- 消费：`daily_cache_stats(context, model)`
- 产出：`cache_warning_lookup(context, model) -> str | None`，例如 `(缓存率<=90%)`；`build_note(..., cache_warning: str = "")` 把 `cache_warning` 作为**第一段后缀**拼接（有计价因子时紧跟费用文本，无计价因子时紧跟模型名），与 `cost_lookup` 完全独立；`_NoteSinkOptions` 增 `cache_warning_lookup`；`is_note_line` 先剥离中英双语 `NOTE_CACHE_WARNING_RE` 后缀再做 `_is_cost_segment`/`_MODEL_SEG_RE` 判定，确保 `strip_notes_from_request` 仍能剥离带警告的注记回显

**验收**

- [ ] 稳定且低于阈值、已配置计价因子时，注记形如 `mhy4-flash - 已使用 36.82¥(缓存率<=90%) | 上下文 19.6 万 | 已执行: 工具输出去重`
- [ ] 稳定且低于阈值、**未配置计价因子**时，注记不含 `已使用 ...¥`，但形如 `mhy4-flash(缓存率<=90%) | 上下文 19.6 万 | 已执行: 工具输出去重` 的警告仍正常显示
- [ ] 初始未稳定或查询失败时不追加该段，其余注记不变；带警告的注记回显可被 `strip_notes_from_request` 剥离，工具调用回合与结构化 JSON 回复仍不追加注记

**验证**

- 命令：`.venv/bin/python -m pytest tests/test_cache_rate_note.py tests/test_proxy_response_note.py -q`
- 期望：全部通过

**依赖 / 规模**：T2 / S

- [ ] 步骤 1：写失败测试（含流式/非流式/结构化回复、无计价因子、注记回显剥离）
- [ ] 步骤 2：实现 `build_note` 第一段后缀拼接、`is_note_line` 兼容与 lookup 注入（中英文案）
- [ ] 步骤 3：跑验证命令确认通过

### 任务 4：macOS 通知适配与宿主桥接

**文件**

- 新建：`src/agent_gateway/services/alert/adapters/macos.py`、`services/alert/factory.py`、`utility/Sources/Notification/MeshNotificationBridge.swift`
- 修改：`utility/Sources/App/AppDelegate.swift`、`tests/` 与 `Tests/UtilityTests/`
- 测试：`tests/test_macos_notification_adapter.py`、`Tests/UtilityTests/MeshNotificationBridgeTests.swift`

**接口**

- 消费：`services/mesh/router.py:Router.send`、`services/mesh/transport.py:DirectoryTransport`、`Sources/Notification/NotificationManager.swift`、`EventBus.swift`
- 产出：`MacOSNotificationAdapter(NotificationAdapter)`、`default_notification_dispatcher(context, alert_registry)`、`register_notification_adapter(name, factory)`

**验收**

- [ ] `AlertEvent` 经 dispatcher 在 `<root>/mesh/inbox/utility-notifier/` 生成一条合法 JSON，宿主消费后发 `AppEvent.notify`
- [ ] 宿主轮询处理后把文件移废纸篓；重复 `dedup_key` 不重复弹通知
- [ ] Mesh 目录不可写时仅记 `WARNING`，代理响应与注记不受影响

**验证**

- 命令：`.venv/bin/python -m pytest tests/test_macos_notification_adapter.py -q && cd /Users/yuanyxh/Documents/selfdata/projects/utility && swift build && bash scripts/run-tests.sh`
- 期望：全部通过

**依赖 / 规模**：T1, T2 / L

- [ ] 步骤 1：写 gateway 适配测试与 Swift 桥接测试
- [ ] 步骤 2：实现目录投递与 Swift 轮询桥接，接入 `AppDelegate`
- [ ] 步骤 3：跑验证命令确认通过

### 任务 5：notes 检索层彻底去除，仅保留 `{notes}/wiki`

**文件**

- 新建：`src/agent_gateway/services/retrieval/arms/wiki.py`
- 修改：`services/retrieval/arms/recall.py:592-924`、`services/mcp/server_recall_tools.py:475-482`、`services/memory/service.py:1248-1254,1418`、`services/retrieval/gate/thresholds.py:21-30`、`services/retrieval/autocalibrate.py:444`、`services/retrieval/text/matching.py:6-20`、`core/settings.py:48-55,268-280`、`core/config.py:1259-1285`（仅保留 summarize 消费）
- 测试：更新 `tests/test_wiki_recall.py`、`tests/test_recall_quality.py`、`tests/test_retrieval_scope_isolation.py`、`tests/test_p1_review_fixes.py`

**接口**

- 消费：`wiki_search(query, scope, context, limit, trace_id, access, mode, cursor)`（`services/storage/wiki_tools.py:819`）
- 产出：`WikiArm(name="wiki", min_coverage, context)`，作为 `Stage(name="wiki", arms=[wiki_arm], only_if_empty=True)`；`NotesArm` 与 `notes` 检索阶段移除

**验收**

- [ ] `src/agent_gateway` 检索路径 0 处 `NotesArm`/`_plain_files`/`notes_coverage`/`notes_snippet` 引用
- [ ] recall 的非 wiki 笔记（如 `notes/Blog/`、`notes/Review/`）0 命中，`wiki/` 下 ACTIVE claim 仍可命中
- [ ] `notes.dir` 仍解析为笔记根供 `wiki_dir(context)`、`summarize`、`skills` 使用；`NOTE_EXCLUDE_DIRS`/`NOTE_EXTENSIONS` 仅剩 summarize 消费

**验证**

- 命令：`.venv/bin/python -m pytest tests/test_wiki_recall.py tests/test_recall_quality.py tests/test_retrieval_scope_isolation.py -q && .venv/bin/ruff check src`
- 期望：全部通过，无残留 notes 检索引用

**依赖 / 规模**：无 / L

- [ ] 步骤 1：写失败测试断言非 wiki 笔记 0 命中、wiki 命中保持
- [ ] 步骤 2：新增 `WikiArm` 并替换两条 pipeline 的 notes 阶段
- [ ] 步骤 3：删除 `NotesArm` 与纯检索 helper/floor，更新测试
- [ ] 步骤 4：跑验证命令确认通过

### 任务 6：归档核心、账本与恢复工具

**文件**

- 新建：`src/agent_gateway/services/archive/{__init__,retention}.py`、`scripts/restore_archive.py`
- 修改：`core/config_defaults.py`、`core/config_schema.py`、`core/config.py`
- 测试：`tests/test_archive_retention.py`

**接口**

- 消费：`TenantContext.root`、`ArchiveSpec(name, kind, source, retention_days, scope_id)`
- 产出：`ArchiveManager(context).archive_rows(spec, conn, query, delete_sql) -> dict`、`archive_file(spec, path) -> dict`、`prune_archives() -> dict`；`scripts/restore_archive.py --archive <path> --dry-run|--apply`

**验收**

- [ ] tar.gz 成员清单、SHA-256 与账本三者一致后才执行删源；校验失败 0 行被删
- [ ] 120 s / 20000 行 / 50 MB 任一上限触发时写 `next_cursor` 与 `truncated: true`，下一轮续跑无重复归档
- [ ] 365 天到期包移废纸篓；恢复工具 dry-run 不写库、白名单外表拒绝回灌

**验证**

- 命令：`.venv/bin/python -m pytest tests/test_archive_retention.py -q && .venv/bin/python scripts/restore_archive.py --archive /tmp/nonexistent.tar.gz --dry-run`
- 期望：全部通过，dry-run 明确报告无归档包

**依赖 / 规模**：T1 / L

- [ ] 步骤 1：写失败测试（校验失败、续跑、过期移废纸篓、白名单恢复）
- [ ] 步骤 2：实现 `ArchiveManager` 与恢复工具
- [ ] 步骤 3：跑验证命令确认通过

### 任务 7：全部定时删源改为归档优先

**文件**

- 修改：`services/proxy/usage_db.py:272-279,511-516,574-579`、`services/memory/sync_store.py:852-1056`、`services/retrieval/trace.py:99-107`、`services/quality/store.py:288-316`、`utility/Sources/Core/Log.swift:70-86`
- 测试：`tests/test_usage_retention.py`、`tests/test_memory_cleanup.py`、`tests/test_quality_service.py`、`Tests/UtilityTests/`

**接口**

- 消费：`ArchiveManager.archive_rows` / `archive_file`
- 产出：各定时入口保留原有保留期（90/5/90/14/30/5 天），到期先归档再删源

**验收**

- [ ] `api_usage`(90d)、`tool_output_log`(5d)、`gateway_log`(90d)、trace jsonl(14d)、`quality_events`(30d)、投影历史(5d) 到期均有对应 tar.gz 归档记录
- [ ] 企业租户路径下归档落在 `TenantContext.root/archives/`，租户间 0 串写；`prune_history` 仍按 `scope_id` 隔离
- [ ] Swift `debug.log` 轮转最旧备份改为归档或移废纸篓，不再 `removeItem` 硬删

**验证**

- 命令：`.venv/bin/python -m pytest tests/test_usage_retention.py tests/test_memory_cleanup.py tests/test_quality_service.py -q && cd /Users/yuanyxh/Documents/selfdata/projects/utility && swift build`
- 期望：全部通过

**依赖 / 规模**：T6 / L

- [ ] 步骤 1：写失败测试断言各入口归档先于删源
- [ ] 步骤 2：逐入口替换 DELETE/unlink 为 `ArchiveManager` 调用
- [ ] 步骤 3：跑验证命令确认通过

### 任务 8：契约、双语文档与全门禁

**文件**

- 修改：`contracts/*.json`、`docs/{zh,en}/configuration.md`、`docs/{zh,en}/guides/{token-proxy,retrieval,operations}.md`、`utility/Sources/Core/GatewayConfigSchema.swift`、`utility/Sources/Core/GatewayConfigWriter.swift`
- 测试：`tests/test_extended_contracts.py`、`tests/test_architecture.py`

**接口**

- 消费：`core/config_schema.py`、`cli/contracts.py`
- 产出：两仓契约逐字节一致；中英文档同步且 DOC-20 合规

**验收**

- [ ] `agent-gateway --export-contracts --contracts-out contracts` 幂等，`--check-contracts`、`--check-config-schema` rc=0
- [ ] 两仓 `contracts/` 与 `Sources/Gateway/` 逐字节一致，`gen-contracts.py --check` rc=0
- [ ] gateway 全量 `pytest -q`、`ruff format/check`、`mypy`、`check_docs.py`、`check_overfitting.py` 与 utility `swift build`、`run-tests.sh`、`check-docs.py`、`check-overfitting.py` 全 rc=0

**验证**

- 命令：见上方全门禁命令清单
- 期望：全部 rc=0

**依赖 / 规模**：T3, T4, T5, T7, T9 / M

- [ ] 步骤 1：重导出契约并同步 Swift 生成物与双语文档
- [ ] 步骤 2：跑全门禁，修复所有失败项
- [ ] 步骤 3：两轮独立审查并补回归测试

### 任务 9：摘要流水线错误日志迁至日志同路径

**文件**

- 修改：`src/agent_gateway/services/summarize/summary_llm.py:30-35`、`src/agent_gateway/cli/summarize_contract.py:123`
- 修改：`contracts/summarize.json`、`utility/Sources/Gateway/summarize.json`、`docs/{zh,en}/architecture.md`、`docs/{zh,en}/troubleshooting.md`、`docs/{zh,en}/reference/files-and-logs.md`、`docs/{zh,en}/guides/scheduler-and-summarize.md`
- 测试：`tests/test_observability_contract.py:1170`、`tests/test_observability_identity.py:186`

**接口**

- 消费：`core.paths.gateway_cache()`、`core.log_utils.write_error_log`
- 产出：`error_log_path() -> gateway_cache() / "pipeline_error_log.jsonl"`；`summarize_contract.paths.error_log` 改 `<GATEWAY_CACHE>/pipeline_error_log.jsonl`，`error_log_ref` 文件名不变

**验收**

- [ ] `error_log_path().parent == gateway_cache()`，与 `summarize.log` 同目录；文件名仍为 `pipeline_error_log.jsonl`，每行仍带 `timestamp`/`tenant_id`/`scope_id`
- [ ] `notes` 根不再新增 `pipeline_error_log.jsonl`；存量文件按「存储与迁移」规则完整迁移，目标已存在时合并去重并把旧文件移废纸篓
- [ ] 双仓 `summarize.json` 路径描述一致，中英文档 7 处路径同步；`agent-gateway --export-contracts --contracts-out contracts` 幂等

**验证**

- 命令：`.venv/bin/python -m pytest tests/test_observability_contract.py tests/test_observability_identity.py -q && .venv/bin/python -m agent_gateway.cli.minod --check-contracts && cd /Users/yuanyxh/Documents/selfdata/projects/utility && python3 scripts/gen-contracts.py --check`
- 期望：全部通过，双仓契约一致

**依赖 / 规模**：无 / S

- [ ] 步骤 1：写测试断言 `error_log_path()` 位于 `gateway_cache()` 且错误事件契约不退化
- [ ] 步骤 2：改 `error_log_path()` 与契约描述，同步双仓契约和中英文档
- [ ] 步骤 3：迁移 notes 根存量文件并跑验证命令确认通过

## 检查点

### 检查点 A（T1–T4 后）

- [ ] 缓存率低于阈值时响应注记与 macOS 通知同时生效；初始窗口不误报
- [ ] 任一通知适配失败不阻塞代理响应

### 检查点 B（T5、T9 后）

- [ ] 检索层 0 处 notes 根扫描，wiki 检索命中与权限隔离保持
- [ ] `notes.dir` 与 summarize 链路不受影响，错误日志写入 `GATEWAY_CACHE/pipeline_error_log.jsonl` 且 notes 根不再新增

### 检查点 C（T6–T8 后）

- [ ] 全部定时删源有归档包与账本，365 天到期移废纸篓
- [ ] 两仓契约、Swift 生成物、中英文档与全门禁 rc=0

## 未覆盖输入类

| 输入或条件 | 期望行为 | 对应测试任务 |
|---|---|---|
| `api_usage` 无当日数据 / 表缺失 | `daily_cache_stats` 返回 `stable=False`，无预警无注记 | T2 |
| `threshold_pct` 配置非法（0 或 101） | 钳制到 1–100 并记录 `WARNING` | T2 |
| 未配置计价因子（`cost_lookup` 返回 `None`） | 注记无 `已使用 ...¥`，但 `(缓存率<=x%)` 仍显示且注记回显可剥离 | T3 |
| Mesh inbox 目录不存在或只读 | adapter 返回 False，注记仍生效 | T4 |
| 归档包被截断 / SHA-256 不符 | 中止删源，损坏包改名 `.corrupt-<timestamp>` | T6 |
| 归档中途进程被杀 | 账本游标续跑，已打包未删源的行不重复归档 | T6, T7 |
| 租户根重叠 / 路径逃逸 | `ensure_within_root` 拒绝，归档不执行 | T6 |
| `GATEWAY_CACHE` 不可写或 notes 根存在旧错误日志 | `write_error_log` 记 `WARNING` 不阻塞摘要；存量迁移按行合并去重，旧文件移废纸篓 | T9 |

## 风险与回滚

| 风险 | 影响 | 缓解 | 回滚 |
|---|---|---|---|
| 当天缓存率查询与代理写入争锁 | 增加响应尾延迟 | 500 ms busy_timeout、60 s 结果缓存、fail-soft | 设 `proxy.cacheAlert.enabled=false`，重启 token-proxy |
| macOS 通知骚扰 | 用户打扰 | 3600 s 去重冷却、稳定门槛 20 次/30 分钟、`proxy.notify.macos=false` | 设 `proxy.notify.macos=false` 并清空 `mesh/inbox/utility-notifier/`（移废纸篓） |
| 归档压缩 CPU/磁盘占用 | 定时清理变慢 | 120 s 单轮预算、20000 行/批、compresslevel=6、游标续跑 | 设 `archive.enabled=false`，定时删回到直接 DELETE（仅本次变更未落生产前） |
| 归档后数据无法找回 | 企业合规风险 | 先校验 tar.gz + SHA-256 再删源；`restore_archive.py` 回灌 | 用 `scripts/restore_archive.py --apply <archive>` 恢复至源库 |
| `NotesArm` 移除导致 wiki 检索断档 | 召回率下降 | `WikiArm` 保持 `only_if_empty=True` 原语义；测试对照 | `git revert` T5 对应提交并重新打包 |
| 旧版程序读到归档后的数据库 | 近期数据仍在，历史变少 | 不改表结构，归档包独立存放 | 解压归档回灌或恢复 `~/.config/utility/backups/` 对应备份 |
| 错误日志迁移后旧版程序仍写 notes 根 | 两个位置短期并存 | 迁移时合并存量；旧版回退后人工合并新行 | 从废纸篓恢复旧文件并把 `GATEWAY_CACHE` 中新增行并回 |

## 开放问题

- 无。所有阻塞问题已在规划期确认。

## notes 写入路径（T5 保持不变）

- 记忆沉淀主链路：`services/summarize/writer.py:289` → `LocalDocumentStore.put` 写 `{notes}/wiki/*.md`；`services/maintenance/adapters/sediment.py:140 phase_wiki_write` 与 `:198 phase_rules_compile`（`services/summarize/summary_rules.py:665` 写 `{notes}/wiki/Rules/norms_*.rules`、`services/storage/wiki_rules.py:303 compile_rules_to_wiki` 写规则页与 claims）；两者属 `rules`/`wiki` 按需适配器，不在 daily/weekly 定时阶段中。
- 梦境沉淀：`services/sleep/dreaming.py:152 phase_dream_document`（daily 阶段）追加 `{notes}/wiki/memory/<date>.md`、`{notes}/wiki/MEMORY.md`、`{notes}/wiki/DREAMS.md`。
- 文档库与编译缓存：`services/storage/document.py:138 put`；`services/storage/wiki_tools.py:559 compile_claims`（`.wiki-cache/claims.jsonl`）、`:1175` overlay 写入（`.wiki-cache/`）；`services/storage/migrate_extracts.py`、`scripts/migrate_claim_authority.py` 为迁移脚本。
- notes 根非内容写入：`services/summarize/storage.py:637,649` 在 notes 根执行 git add/commit；`services/sleep/maintenance.py:118 phase_cache_cleanup` 把 `.wiki-cache` 中损坏/临时文件移废纸篓；`scripts/repair_cold_source_files.py` 写 `.wiki-cache/cold-source-repair-ledger.json`。`error_log_path()` 由 T9 迁出至 `GATEWAY_CACHE/pipeline_error_log.jsonl`，不再写 notes 根。
- 宿主：`utility/Sources/Core/GatewayConfigWriter.swift:214` 注入 `notes.dir`；`utility/Sources/Core/Archive/ArchiveScope.swift:190` 从 notes 根派生归档范围；无直接写 notes 正文路径。
- 因此 T5 初期保留 `notes.dir` 与 `NOTE_EXCLUDE_DIRS` / `NOTE_EXTENSIONS`；后续按用户要求彻底移除旧 notes 扫描链（见变更记录末条），仅保留 `notes.dir` 与 git add/commit 写入链。

## 变更记录

- 2027-01-02 用户补充「没配置计价因子时没有 `已使用 37.33¥`，但缓存率警告要正常显示」：调整 T3 接口与验收（第一段后缀拼接、`cost_lookup` 独立、`is_note_line` 剥离兼容），未覆盖输入类补一行；其余任务不变。
- 2027-01-02 用户要求「协议+适配层始终是文件隔离，记录规则落地」：两仓 `.agent/rules/protocolization.md` 新增 PRO-07，gateway 规则索引同步；计划全局约束与 T1 验收补 PRO-07 检查项。
- 2027-01-02 用户要求「`{notes}/pipeline_error_log.jsonl` 加到计划里，挪到日志同路径」：确认日志同路径为 `gateway_cache()`（`GATEWAY_CACHE`，默认 `~/.cache/agent-gateway`）；新增 T9 迁出错误日志、同步 `summarize_contract.py` 与双仓 `summarize.json`、中英文档 7 处路径与测试；存量迁移不覆盖丢行，旧文件移废纸篓。
- 2027-01-02 用户追问设置界面「笔记索引（记忆召回与总结）」为何仍访问 `notes/wiki` 外部，要求直接移除并深入检查旧 notes 链：移除 `notes.excludeDirs` / `notes.extensions`、`NOTE_EXCLUDE_DIRS` / `NOTE_EXTENSIONS`、`summary_exclude_dirs` / `summary_note_extensions`、`scan_notes_structure`、`_dir_excluded`、`gen_new` 的 `dir_tree` / `exclude_dirs` 占位符；宿主移除整个设置区块、配置键、L10n 文案与文档；保留 `notes.dir`、`notes.excludeTags` 与 notes 根 git add/commit 写入链；契约、Swift 生成物与双仓测试同步，全门禁通过。

## 批准记录

- 状态：已完成
- 批准人：
- 批准时间：
