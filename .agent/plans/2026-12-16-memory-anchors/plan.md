# 记忆锚点（Memory Anchors）实施计划

**目标：** 在神经记忆图中引入一等公民「记忆锚点」，自动从历史记忆中沉淀稳定实体（人、地点、项目、设备等），在 recall 时自动带出锚点画像并提供显式查询工具，同时支持别名精确匹配与向量模糊匹配。
**背景：** 现有 `entities` / `entity_mentions` / `memory_edges(fact)` 只写不读，同名实体无法消歧，没有「我」这类默认隐式锚点，也没有按锚点拉取上下文的检索入口；用户希望通过锚点让 Agent 跨会话记住「我在DemoDistrict」这类事实。
**架构：** 在 v5 schema 新增 `anchors` 与 `entity_aliases` 表，复用现有 `entities`/`entity_mentions`/`memory_edges(type='fact', predicate)` 存身份、提及、属性与时间有效性；写入后自动晋升，recall 前按别名精确匹配 + 锚点向量余弦兜底解析锚点并注入有字符预算的画像，另提供 `anchor_get` / `anchor_list` 两个 MCP 工具。
**技术栈：** Python ≥3.12、SQLite（WAL、`PRAGMA user_version=5`）、mcp 2.3.0、复用 `server_embed.embed_query`/`embed_texts` 与当前 `EMBEDDER_MODEL`，无新增第三方依赖。
**计划状态：** 已实施（2026-12-16，待用户验收）
**依据：** 用户 2026-12-16 三轮决策（消费方式 A+B、不考虑降级、自动晋升 + recall 自动注入、独立 anchors 表 + 复用 fact 边、优先实现合理与稳定、模糊匹配一并实现、「我」「用户」为同一事物的两种视角并默认隐式存在、去除每锚点事实/证据记忆数量限制、兼容性可为架构与稳定性让步）；架构文档 `utility/.claude/docs/architecture/memory-brain.md`；代码 `agent-gateway/src/agent_gateway/services/memory/entities.py:60-284`、`store.py:26-409`、`services/mcp/server_memory.py:807-835,1331-1467`、`services/mcp/server_embed.py:249-305`、`services/retrieval/pipeline.py:107-240`。

## 非目标

- 不做通用实体自动消歧（上海DemoDistrict / DemoCityDemoDistrict仍共用当前 `entity_id(name)` 规则）；只通过 `scope` 隔离隐性自我锚点，并在风险表登记。
- 不做独立的锚点属性表，不拆分 fact 边模型（用户已定「独立 anchors 表 + 复用现有 fact 边」）。
- 不新增暴露到 utility 配置面的键，不修改 utility Swift 设置界面与 `default-config.yaml`；锚点参数只在 gateway 内部配置。
- 不引入新的图边类型；锚点属性只写现有 `memory_edges` 的 `type='fact'`。
- 不保留旧版本功能级兼容（用户明确「兼容性可降级」：优先架构合理与稳定可用）；旧版本不识别新表时锚点能力缺失可接受，只保留迁移前备份与恢复路径。
- 不做锚点人工管理界面、锚点摘要生成与跨锚点层级推理（留存增强档）。

## 全局约束

- 所有 SQL 状态变更必须在 `store.connect()` 内完成，迁移前 `VACUUM INTO` 备份；数据库 schema 版本升到 `5`。
- 时间戳规则沿用现有约定：新写入带 `+00:00` 或本地时区，比较前走 `forgetting.as_utc`，禁止把 naive 当 UTC。
- 隐式自我锚点是单一实体：规范名 `用户`，`我`、`用户`、`自己`、`me`、`i`、`user` 均为同一锚点别名，分别对应用户口吻与 Agent 口吻；写入实体与事实时必须归一到规范实体 ID，禁止产生两个并行自我锚点或两组事实。
- 写入链路失败不得阻塞记忆写入：锚点晋升、别名冲突、画像注入异常只记 warning 并返回空结果。
- 锚点向量必须与当前 `EMBEDDER_MODEL` 同源同维；读取时 `embedding_model` 不匹配或维度不等即跳过模糊匹配并记 warning，禁止把不同模型的向量互相算余弦。
- MCP 工具描述与参数描述统一英文；工具 schema 与 `register_tools` 必须同步，`test_mcp_tool_schema_parity` 必须通过。
- 新增配置键只写 gateway `core/config.py` 的 `_YAML_FALLBACKS` 与 `agent-gateway.yaml` 文档；新增 env 后运行 `agent-gateway --export-contracts` 并同步 `contracts/env.json` 到 utility 的 `Sources/Gateway/env.json`。
- 修改提示词 `prompts/{en,zh-Hans}/entity_extract.md` 时同步 utility 的 `Sources/Gateway/prompts/{en,zh-Hans}/entity_extract.md`，两侧逐字节一致。
- 不设每锚点事实数与证据记忆数硬上限；recall 只受字符预算裁剪，`anchor_get` 返回全量画像。
- 删除任何文件或数据前移到废纸篓；本计划不需要删除业务文件。
- 验证命令固定为 `PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -t .`、`ruff check src tests scripts`、`ruff format --check src tests scripts`、`agent-gateway --export-contracts`。

## 复杂度追踪

无。

## 假设

- 假设现有 `entity_extract` 提示词能抽出 `我 -[predicate]-> DemoDistrict` 这类主谓宾事实；若不成立，由任务 4 的提示词增强补足，不改变数据模型。
- 假设单用户本地场景下 `DEFAULT_USER_ID` 是稳定用户标识；多用户共享同一数据库时以 `anchors.scope` 隔离隐性自我锚点，但 `entities.entity_id` 仍全局，必要时下一期再做实体 ID 带 scope。
- 假设 `facts` 边谓词保持自由文本但做长度与格式校验；若谓词失控重新出现，先在写入处拒收，不改表结构。
- 假设 `max_chars=0` 表示不限制返回长度（沿用现有 `_bound_catch_up_results` 语义）；recall 锚点段仍受 `recallMaxChars=2000` 限制。
- 假设共享 embedder 可用时查询向量约 45 ms 且同文本命中现有 LRU 缓存；embedder 不可用时模糊匹配静默跳过，精确匹配与画像不受影响。

## 取舍

| 决策 | 代价 | 什么证据会让我改主意 |
|---|---|---|
| 独立 `anchors` 表挂 `entity_id` | 多一次 JOIN 与同步维护；实体删除后需清理锚点行 | 锚点查询 p95 超过 50 ms 或维护复杂度导致漏同步频发 |
| 复用 `memory_edges(type='fact')` | 谓词是自由文本，质量依赖抽取提示词；历史 fact 可能有重跑膨胀 | 锚点画像出现大量噪声属性或证据数失真，改受控谓词白名单 |
| 自动晋升默认阈值：提及 ≥3 且（活跃事实度 ≥2 或最高 importance ≥7），上限 200 | 冷门锚点漏晋升，热门实体可能挤占名额 | 生产回填后查看晋升数量与召回命中率，必要时只调配置不改代码 |
| recall 预留最多 25% 字符预算给锚点并只按字符裁剪 | 无数量上限时事实多会较早截断记忆/关联段 | 真实验收出现普通结果被截断比例上升，则改为只占 10% 或结果优先 |
| 别名精确匹配优先，向量余弦 0.55 兜底 | 每次模糊兜底需查询向量（缓存命中时约 0 ms）与 ≤200 个锚点扫描；存在误命中 | 场景测试出现高频误命中或向量开销使注入 p95 超过 50 ms，则提高门槛或改为显式触发 |
| 锚点向量随 `EMBEDDER_MODEL` 存储与校验 | 换模型后旧向量失效，需回填脚本重算 | 换模型后模糊匹配全部跳过，执行 `backfill_memory_anchors.py --embeddings-only` |
| 「我」「用户」合并为单一默认隐式自我锚点（规范名 `用户`） | 实体写入与事实抽取必须经隐式别名规范化，历史已存在的「我」「用户」实体需在回填时合并 | 规范化导致非自我语义的「用户」被误并入，或历史合并丢失边证据，则改为仅按 scope 映射而不合并实体行 |
| 不保留旧版本功能兼容 | 旧版本程序写回的实体要重新跑回填才能参与锚点 | 旧版本仍长期混跑且锚点缺失不可接受时，再补写时兜底 |

## 交付分档

| 阶段 | 范围 | 交付标准 |
|---|---|---|
| MVP | T1-T3 + T5 | v5 表可建、默认隐式锚点与自动晋升可用、精确/模糊解析与画像输出、`anchor_get`/`anchor_list` 与 recall 注入可用 |
| 完整版 | T1-T7 | 写入链路自动晋升、回填脚本与向量回填、提示词与文档契约同步、全量测试与隔离场景验收通过 |
| 增强 | 后续 | 实体消歧、锚点摘要、跨锚点层级推理、utility 设置界面，不阻塞本次验收 |

## 存储与迁移

| 场景 | 行为 |
|---|---|
| 首次运行（无数据文件） | `store.connect` 执行 v5 `SCHEMA` 创建 `anchors`、`entity_aliases` 与索引；首次写入、recall 或锚点工具调用时懒创建单一隐式自我锚点（规范名 `用户`，含 `我` 等别名） |
| 有旧格式数据（v4 及以下） | `connect` 发现 `user_version < 5` 时用 `VACUUM INTO` 备份为 `memory_graph.pre-v5-<YYYYMMDDHHMMSS>.sqlite`（同一天已存在则复用）；自动建新表并从 `entities.name`/`entities.aliases` 回填 `entity_aliases`；不自动批量晋升与计算锚点向量，由回填脚本或后续写入触发；回填脚本检测历史 `entities` 中同时存在「我」与「用户」时按 `merge_anchors` 合并到规范实体并保留证据 |
| 数据文件解码失败 | 别名 JSON 解析失败记录 warning 并跳过该实体别名；锚点向量长度与当前 embedder 维度不符时跳过模糊匹配并记 warning；数据库损坏时停 MCP，用 `pre-v5-*.sqlite` 备份覆盖后重启 |
| 旧版本程序写回 | 旧代码只写 `entities`/`memory_edges` 并忽略新表，不会更新 `entity_aliases` 与锚点向量；用户已接受兼容性降级，需要时重跑 `backfill_memory_anchors.py` 补齐别名、晋升与向量 |
| 旧版本读到新数据 | 用户明确不考虑降级：旧版本会忽略 `anchors`/`entity_aliases` 表，基础记忆读写不受影响但锚点功能不可用、不会破坏数据；恢复时停 MCP 后用最新 `pre-v5-*.sqlite` 备份覆盖 |

## 性能与资源预算

| 项 | 上限 | 超限行为 | 验收基线 |
|---|---|---|---|
| recall 锚点数量 | 3 个/次 | 精确别名命中优先，其次模糊命中；各自按匹配长度、priority、use_count、entity_id 排序截断 | 场景测试命中「我」「DemoDistrict」不超过 3 个 |
| 每锚点事实数 / 证据记忆数 | 不设硬上限 | recall 内按字符预算逐条裁剪，`anchor_get` 返回全量 | `anchor_get` 对 12 条事实/9 条证据记忆全部返回，无数量截断 |
| 每锚点关联锚点数 | 3 个 | 按 fact 边 supports/valid_from 排序截断 | 画像 related 长度 ≤3 |
| recall 锚点字符预算 | 2000 字符，且不超过 `max_chars` 的 25% | 预算内按事实→证据记忆→关联逐级裁剪，完整锚点名始终保留；超限标 `anchors_truncated=true` | 默认 `max_chars=24000` 时锚点段 ≤2000 字符 |
| 锚点解析查询 | 单次别名扫描 2000 行、SQLite 10 s busy timeout | 超过扫描上限只取 priority/use_count 最高的前 2000 条 | 隔离 10k 记忆场景注入总开销 p95 ≤50 ms |
| 模糊匹配扫描 | 最多 200 个活跃锚点向量、查询 embedding 走现有 LRU 缓存 | 向量模型或维度不匹配、embedder 不可用、余弦 <0.55 的候选跳过 | 200 锚点扫描 ≤5 ms；embedder 不可用时注入仍返回精确匹配结果 |
| 锚点向量回填 | 单批 100 个锚点，可 `--limit` 限制 | 单批失败记 warning 并继续下一批，不写半截向量 | 回填后所有活跃锚点 `embedding IS NOT NULL` 且维度等于当前 embedder |
| 自动晋升总数 | 200 个活跃自动锚点（隐式锚点不占名额） | 超额后保留排序分最高的 200 个，其余标 `inactive`，不删除数据与别名 | 回填后非隐式 `status='active'` 自动锚点 ≤200 |
| 回填脚本批量 | 默认每批 500 实体，可 `--limit` 限制 | 超出即停止并输出下一批起始 offset | 10k 实体 dry-run 不写库且输出 JSON 摘要 |
| 锚点工具返回 | `anchor_get` 返回全量事实/证据记忆、关联 ≤3；`anchor_list` 最多 100 条 | `anchor_list` 入参 clip 到 `1..100` | 越界参数返回裁剪后的列表而非报错 |

## 文件结构

| 文件 | 动作 | 职责 |
|---|---|---|
| `src/agent_gateway/services/memory/store.py` | 修改 | v5 schema、`anchors`/`entity_aliases` 建表、`pre-v5` 备份、别名回填 |
| `src/agent_gateway/services/memory/anchors.py` | 新建 | 隐式锚点、晋升、别名+向量解析、画像、格式化、合并、锚点向量维护 |
| `src/agent_gateway/services/memory/entities.py` | 修改 | 实体写入时同步 `entity_aliases`，事实对象也登记别名 |
| `src/agent_gateway/core/config.py` | 修改 | `memory.anchors.*` 配置读取函数与 `_YAML_FALLBACKS` 映射 |
| `src/agent_gateway/core/tool_text.py` | 修改 | `anchor_get`/`anchor_list` 参数描述常量 |
| `src/agent_gateway/services/mcp/server_tool_schema.py` | 修改 | 新工具 schema 与 `TOOL_DESCRIPTIONS`，recall 描述更新 |
| `src/agent_gateway/services/mcp/server_tools.py` | 修改 | `anchor_get`/`anchor_list` 的 `register_tools` 包装函数 |
| `src/agent_gateway/services/mcp/server_memory.py` | 修改 | MCP handler 注册、写入后自动晋升、recall 锚点注入与预算 |
| `src/agent_gateway/prompts/{en,zh-Hans}/entity_extract.md` | 修改 | 强化稳定属性、别名与规范实体名抽取 |
| `scripts/backfill_memory_anchors.py` | 新建 | 隐式锚点、别名补齐、批量晋升、锚点向量回填与报告脚本 |
| `tests/test_anchors_migration.py` | 新建 | v4→v5 备份、建表、别名回填、幂等测试 |
| `tests/test_anchors.py` | 新建 | 隐式锚点、晋升、解析、模糊匹配、画像、预算、合并测试 |
| `tests/test_anchor_recall.py` | 新建 | recall 自动注入、预算与隔离场景测试 |
| `tests/test_anchor_tools.py` | 新建 | `anchor_get`/`anchor_list` 行为与异常测试 |
| `tests/test_mcp_tool_schema_parity.py` | 修改 | 补充新工具 schema 与 `register_tools` 一致性覆盖 |
| `tests/test_mcp_tool_dispatch.py` | 修改 | 如需注册所有工具，补齐新工具的 `MINIMAL_ARGS` |
| `README.md`、`README.zh.md` | 修改 | `memory.anchors.*` 配置表与工具说明 |
| `CLAUDE.md` | 修改 | 记录锚点表、隐式锚点、自动晋升、模糊匹配、recall 预算不变量 |
| `contracts/env.json` | 修改 | `agent-gateway --export-contracts` 导出新增 env 键 |
| `../utility/Sources/Gateway/env.json` | 修改 | 与 gateway 契约同步 |
| `../utility/Sources/Gateway/prompts/{en,zh-Hans}/entity_extract.md` | 修改 | 与 gateway 提示词源逐字节同步 |
| `../utility/.claude/docs/architecture/memory-brain.md` | 修改 | 补充锚点数据流、表结构与运维脚本 |
| `../utility/.claude/CLAUDE.md` | 修改 | 记忆神经网不变量补充锚点条目 |

## 依赖图

```mermaid
flowchart TD
    T1[T1 v5 schema 与迁移] --> T2[T2 锚点核心与隐式锚点]
    T2 --> T3[T3 精确/模糊解析与画像]
    T2 --> T4[T4 写入链路与提示词]
    T3 --> T5[T5 MCP 工具与 recall 注入]
    T2 --> T6[T6 回填脚本与场景验收]
    T3 --> T6
    T4 --> T7[T7 文档、契约与全量验证]
    T5 --> T7
    T6 --> T7
```

## 任务索引

| 编号 | 标题 | 依赖 | 规模 | 详情 |
|---|---|---|---|---|
| T1 | v5 schema、锚点表与别名迁移 | 无 | M | [tasks.md](tasks.md) |
| T2 | 锚点核心模块、隐式锚点与自动晋升 | T1 | L | [tasks.md](tasks.md) |
| T3 | 别名精确/向量模糊解析、锚点画像与字符预算 | T2 | L | [tasks.md](tasks.md) |
| T4 | 写入链路接入与实体抽取提示词同步 | T2 | M | [tasks.md](tasks.md) |
| T5 | `anchor_get`/`anchor_list` 工具与 recall 自动注入 | T2、T3 | L | [tasks.md](tasks.md) |
| T6 | 回填脚本与隔离场景端到端验收 | T2、T3 | M | [tasks.md](tasks.md) |
| T7 | 文档、契约与全量验证 | T4、T5、T6 | M | [tasks.md](tasks.md) |

## 检查点

### 检查点 A（T1-T3 后）

- [x] `PYTHONPATH=src .venv/bin/python -m unittest tests.test_anchors_migration tests.test_anchors -v` 全部通过
- [x] `ruff check src tests scripts` 与 `ruff format --check src tests scripts` 通过
- [x] 临时 HOME 下 v4 空库连接后 `PRAGMA user_version=5` 且生成 `pre-v5-*.sqlite` 备份；单一隐式自我锚点（规范名 `用户`，别名含 `我`）自动存在

### 检查点 B（T4-T6 后）

- [x] `PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -t .` 全部通过
- [x] 场景测试「我住在DemoDistrict → 回顾DemoPeakA攻略」自动返回锚点画像，模糊匹配用例按 0.55 门槛命中
- [x] `scripts/backfill_memory_anchors.py --dry-run` 在临时库输出晋升计划且不写库

### 检查点 C（T7 后）

- [x] `agent-gateway --export-contracts` 后 `git diff -- contracts` 只包含预期 env 变化
- [x] `diff -q contracts/env.json ../utility/Sources/Gateway/env.json` 无输出
- [x] utility 侧 `bash scripts/run-tests.sh`、`swift build` 与 l10n 检查通过（仅文档与契约副本变化时仍需确认无破坏）

## 未覆盖输入类

| 输入或条件 | 期望行为 | 对应测试任务 |
|---|---|---|
| 查询文本为空或仅空白 | 不解析锚点，recall 保持原有空关键词报错行为 | T5 |
| 锚点名为单字别名 | 普通单字/1 位 ASCII 跳过；仅保留隐式自我锚点白名单别名「我」参与中文匹配并解析到同一锚点 | T3 |
| 记忆或事实主语分别写作「我」与「用户」 | 写入时归一为同一规范实体 ID `用户`，不出两条并行锚点或重复事实边 | T2、T4、T6 |
| 同名别名在两个锚点/scope 下冲突 | 优先同 scope，其次 priority 高者；不覆盖已有别名 | T1、T3 |
| 实体被删除或锚点已 `merged` | 解析与列表只返回 `status='active'` 且实体存在的锚点 | T2、T3 |
| `memory_edges` 事实已过期（`valid_to` 非空） | 不出现在锚点画像 facts 中 | T3 |
| 证据 memory 已归档或不存在 | 跳过该条记忆，不报错 | T3 |
| 每锚点事实或证据记忆很多 | `anchor_get` 全量返回；recall 按字符预算裁剪并标 truncated | T3、T5 |
| 锚点数量或字符预算超限 | 按排序裁剪并标记 truncated，保留锚点名称 | T3、T5 |
| embedder 不可用、模型或维度不匹配 | 跳过模糊匹配并记 warning，精确匹配与画像仍正常 | T3 |
| 写入时 `entity_extract` 返回非法 JSON 或缺失 | 不创建锚点、不抛异常、不阻塞记忆写入 | T4 |
| recall pipeline 抛异常或 MCP 工具入参越界 | 锚点段失败降级为空、不阻断 recall；工具入参 clip 到合法范围 | T5 |
| 回填脚本重复运行 | 幂等，不重复插入别名/锚点，只在缺失或模型变化时重算向量并输出计数 | T6 |

## 风险与回滚

| 风险 | 影响 | 缓解 | 回滚 |
|---|---|---|---|
| v5 迁移写坏生产 `memory_graph.sqlite` | 高：图与记忆索引不可用 | 迁移前 `VACUUM INTO pre-v5-*.sqlite`；建表与别名回填幂等；先在临时 HOME 测试 | 停 MCP 进程后执行 `cp /Users/demo-user/.config/utility/memory_graph.pre-v5-<时间戳>.sqlite /Users/demo-user/.config/utility/memory_graph.sqlite` 并重启 MCP；判据为 `PRAGMA integrity_check != ok` 或锚点表查询报错 |
| 自动晋升阈值过低导致锚点爆炸、recall 变慢 | 中：返回变长、延迟上升 | 默认上限 200、别名扫描上限 2000 行、画像预算 2000 字符；可把 `memory.anchors.enabled` 置 `false` 立即关闭注入与晋升 | 改 `agent-gateway.yaml` 的 `memory.anchors.enabled: false` 并重启 MCP；若需清数据，执行 `UPDATE anchors SET status='inactive' WHERE protected=0`（先备份库） |
| 同名实体误合并（上海DemoDistrict / DemoCityDemoDistrict） | 中：画像属性混杂 | 锚点属性仍按 `entity_id(name)`，上线前在风险记录中标注限制；画像返回证据记忆供人工核对 | 通过 `UPDATE anchors SET status='inactive' WHERE entity_id=...` 停用误判锚点并重启；恢复时改回 `active` |
| 模糊匹配误命中或向量开销过大 | 中：注入无关锚点、recall 延迟上升 | 余弦门槛 0.55、最多扫描 200 个锚点、精确别名优先且命中足够时不跑模糊；embedder 不可用直接降级 | 把 `memory.anchors.fuzzyMatch: false` 后重启 MCP；若仍超时，再关闭 `memory.anchors.enabled` |
| 换嵌入模型后锚点向量与查询向量不同源 | 中：模糊匹配错误或报错 | 锚点存 `embedding_model`，读取时与当前 `EMBEDDER_MODEL` 比对，不匹配即跳过并 warning | 重跑 `scripts/backfill_memory_anchors.py --embeddings-only --force` 重算；无法立即重算时置 `memory.anchors.fuzzyMatch: false` |
| fact 谓词噪声或重跑证据膨胀 | 中：画像展示噪声属性 | 沿用 `merge_fact` 的 evidence 幂等与 supports 限制；画像按 supports 排序并附 evidence_count | 若谓词失控，设 `memory.anchors.enabled: false` 停用注入；备份后运行清理脚本再把旧锚点标 `inactive` |
| 新工具破坏工具 schema 一致性或客户端工具数 | 低：MCP `tools/list` 校验失败 | 同时修改 `server_tool_schema.build_tools()` 与 `server_tools.register_tools()` 并跑 parity 测试 | 回退 `server_tool_schema.py`、`server_tools.py`、`server_memory.py` 中 `anchor_*` 注册代码并重启 MCP；判据为 parity 测试失败 |
| 契约 env 键未同步导致 utility 检查失败 | 低：宿主构建检查失败 | 执行 `agent-gateway --export-contracts` 并同步 `Sources/Gateway/env.json`，运行两侧检查 | `git checkout -- contracts/env.json ../utility/Sources/Gateway/env.json` 后重新导出 |

## 开放问题

- 无。所有阻塞问题已按用户 2026-12-16 两轮决策确定；未决项不再保留。

## 变更记录

| 日期 | 来源 | 变更 |
|---|---|---|
| 2026-12-16 | 用户第一轮 | 消费方式 A+B；不考虑降级；自动晋升 + recall 自动注入；独立 anchors 表 + 复用 fact 边；优先架构合理与稳定 |
| 2026-12-16 | 用户第二轮 | 模糊匹配纳入本期；「我」「用户」默认隐式存在；兼容性可为架构与稳定性让步；取消每锚点事实数/证据记忆数硬上限 |
| 2026-12-16 | 用户第三轮 | 「我」「用户」是同一事物的两种视角，合并为单一隐式自我锚点（规范名 `用户`，二者均为别名），写入与历史回填归一实体 ID |
| 2026-12-16 | 实施与复审 | T1-T7 实施完成；两轮独立 review 共 12 项发现已修复并补回归测试；1107 测试、ruff、--check、utility 测试与构建通过；VM 隔离副本实跑验证通过 |

## 批准记录

- 状态：已批准并实施
- 批准人：用户
- 批准时间：2026-12-16
- 验收状态：待用户验收
