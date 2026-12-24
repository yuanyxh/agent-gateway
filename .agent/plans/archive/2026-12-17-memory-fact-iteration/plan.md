# 记忆事实迭代与锚点画像治理实施计划

> **2026-12-23 记录更正**：本计划中的 `anchor_relevance` LLM 相关性判定、LRU/TTL 缓存、30s 失败冷却以及 `memory.anchors.recall.relevance` / `memory.anchors.relevance.*` 5 个配置键均为当时 Agent 自行实现，**并非用户要求或决策**；用户已于 2026-12-23 明确否认并要求移除。相关代码、提示词、配置与契约均已删除，改为本地混合方案（fact 级持久化嵌入 + 字面/画像分粗筛 + 本地 CrossEncoder `bge-reranker-base-int8` 重排），schema 升 v9（`fact_embeddings`），可观测字段为 `anchors_relevance` 与 `[anchors] relevance` 日志。下文保留为历史记录，不再代表当前实现。

**目标：** 修复记忆事实抽取、合并、实体归并与锚点画像链路，使「我」锚点只沉淀与用户本人强相关的稳定事实，能被查询相关性筛选后注入 recall，并且新事实可正确取代或并存旧事实。
**背景：** 2026-12-17 西藏攻略对话中「我」锚点未起作用：锚点 384 条 facts 无住址/示例区，前 7 条被开发对话噪音占据，`context` 被当事实源抽出错误的「拥有示例相机品牌 示例型号B」，多值谓词互相覆盖（`purchased`、`偏好拍摄`），同实体不同写法分裂。用户要求一次做完 6 项修复，并追加实体同义消歧与别名合并、否定谓词硬编码映射、升级 schema。
**架构：** 升 schema v6：`memory_edges` 增加 `category`/`slot`/`polarity`/`confidence` 列与部分索引，新增 `entity_merges` 审计表；写入侧只用原始正文抽取，按受控 slot 做「单值取代、多值并存」，实体名先查别名精确归并、语义候选高置信自动合并且低置信记候选；读侧画像按新列过滤与评分排序，再由判定模型对候选事实做相关性筛选（失败降级到评分排序；**2026-12-23 更正：模型相关性为 Agent 自行实现，非用户要求，已移除并改为本地混合相关性**）；历史数据用幂等回填脚本分批补齐。
**技术栈：** Python ≥3.12、SQLite（WAL，`PRAGMA user_version=6`）、mcp 2.3.0、现有 `llm_client` 与 `server_embed`，无新增第三方依赖。
**计划状态：** 已实施并提交（c0c787d、3d1743e 等；2026-12-22 核对）
**依据：** 用户 2026-12-17 两轮决策（1-6 全做、强相关个人事实、查询相关性需求、迭代优化、稳定性；**2026-12-23 更正：其中「判定模型相关性（LLM）」为 Agent 自行实现，非用户要求，已移除**；第二轮：需要实体同义消歧与别名合并、否定谓词映射过拟合、要求升 schema，并确认归并自动程度、v6 范围、回填先 384 条再分批全量）；会话 `5e3da5b0-0253-4af4-8c6a-7c1a02647471` 时间线；生产 `memory_graph.sqlite` 只读统计；`entities.py:102-303`、`anchors.py:420-1078`、`server_memory.py:628-1494`、`store.py:320-500`。

## 非目标

- ~~不做 fact 级嵌入持久化与向量粗筛（本计划决定，放增强档）~~：已于 2026-12-23 实现（schema v9 `fact_embeddings` + 本地向量粗筛）。
- 不把新增配置键暴露到 utility 设置界面与 `default-config.yaml`（沿用旧计划用户决策与 `CLAUDE.md` 约束：`memory.anchors.*` 为 gateway 原生配置）。
- 不改锚点自动晋升阈值、200 上限与隐式锚点保护策略（不在用户列出的范围内）。
- 不做脱离写入与回填的周期性全量实体合并任务（本计划决定，避免后台静默改图）。
- 不在未获用户明确批准前改写生产数据库（`CLAUDE.md` 约束 3；T13 单独列出执行审批点）。
- 不做跨锚点层级推理（增强档）；锚点管理界面 2026-12-23 用户确认不需要。

## 全局约束

- schema 从 v5 升到 v6：`store.connect` 发现 `user_version < 6` 时先 `VACUUM INTO` 备份为 `<stem>.pre-v6-<YYYYMMDDHHMMSS>.sqlite`，再在单事务内 `ALTER TABLE` 加列、建 `entity_merges` 表与部分索引、写 `PRAGMA user_version=6`；新列必须带 `DEFAULT` 以保证旧版本写入可用。
- 数据库写入（`store_facts`、实体合并、回填脚本）必须在事务内完成；生产写操作前必须有 `pre-v6` 或回填前 `VACUUM INTO` 备份。
- 抽取与矛盾判定的输入只能使用记忆原始正文 `content`（或 `memory_nodes.metadata.fact`）；`context` 只用于检索 embedding 与去重，不得送入事实抽取、分类与矛盾判定（DATA-01）。
- 禁止硬编码谓词到 slot/单值的映射词表；`category`/`slot` 只由 LLM 按受控枚举输出，代码只做枚举校验与未知值归一（未知归 `other`/空 slot）。
- 单值/多值仅由受控 `SINGLE_VALUE_SLOTS` 判定；`slot` 为空的事实一律按多值并存处理。
- 不删除实体与事实历史：单值替换只写 `valid_to`；实体合并保留 source 实体行并写 `merged_into` 与 `entity_merges` 审计；`anchor_get` 保持全量 facts 返回，recall 注入才做过滤与裁剪。
- 任何自动化失败（LLM 不可用、超时、JSON 解析失败、embedder 不可用）只记 warning 并降级，不得打断 `remember`/`recall` 主路径；降级必须可观测（响应字段或日志）。
- MCP 工具描述与参数描述统一英文；工具 schema 变化时 `test_mcp_tool_schema_parity` 必须通过。
- 修改 `prompts/{en,zh-Hans}/*` 必须逐字节同步 utility 的 `Sources/Gateway/prompts/` 副本。
- 新增环境键按 DOC-17 在同一次改动内同步：`config.py` 的 `_YAML_FALLBACKS`、`contracts/env.json`（经 `.venv/bin/agent-gateway --export-contracts`）、utility `Sources/Gateway/env.json`、`README.md`、`README.zh.md`、`CLAUDE.md`。
- 验证命令固定为 `PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -t .`、`ruff check src tests scripts`、`ruff format --check src tests scripts`、`.venv/bin/agent-gateway --export-contracts`。
- 每个缺陷修复先写失败测试（TST-02），期望值来自字面量（TST-06）；交付结论按 TST-07 标注证据级别。
- 文件删除或数据回滚一律移入 `~/.Trash` 或覆盖前备份。

## 复杂度追踪

无。

## 假设

- 假设 `memory_nodes.metadata.fact` 保存原始正文（`services/memory/link.py:76`），历史回填以该字段为输入；若不成立，改为读取 Qdrant payload 的 `data` 字段。
- 假设生产活跃范围为 hot 9863 + cold 1720 条记忆、18134 条活跃 fact 边（2026-12-17 只读统计）；全量分类回填约 454 次 LLM 调用（batch 40），按用户确认先「用户」锚点 384 条试跑。
- 假设 `entity_aliases` 精确归一可解决大部分同实体重复；剩余语义候选由 LLM 判定，高置信阈值 0.8 自动合并、低置信只写候选。
- 假设 LLM 在同一网关下调用耗时 p95 < 2.5 s；若超时率高，用 `MEMORY_ANCHORS_RECALL_RELEVANCE=false` 回退。
- 假设 recall 调用方不依赖 `anchors[].facts` 既有顺序与字段集合，新增字段为 additive；若不成立，由 `tests/test_anchor_recall.py` 与 `test_anchor_tools.py` 暴露并调整。

## 取舍

| 决策 | 代价 | 什么证据会让我改主意 |
|---|---|---|
| 升 schema v6：`memory_edges` 增加 `category`/`slot`/`polarity`/`confidence` 列与部分索引，新增 `entity_merges` 表 | 自动迁移与旧版本兼容成本；旧 fact 行默认 `other`/空 slot，回填前不进 recall 画像 | 生产迁移异常或旧版本混跑写坏数据；届时改回 JSON 扩展并只保留 `entity_merges` 表 |
| 删除谓词词表映射，历史 fact 分类交给 LLM 批量分类（`fact_classify`） | 18134 条历史 fact 需分批 LLM 调用；未回填前 `other` 事实不可注入 | 分类准确率低或成本不可接受；届时先回填个人锚点事实 |
| 实体归并：精确别名自动合并；语义候选高置信（≥0.8）自动合并、低置信只记 `entity_merges(decision='candidate')` | 存在误合并风险与 LLM 判定开销；低置信需人工后续处理 | 出现误合并反馈或 `entity_merges` 候选堆积；届时降低自动阈值或全部转候选 |
| 相关性采用两级漏斗：先按个人事实过滤与 `profile_score` 取候选（≤20 条，核心槽位直带），再送判定模型 | 可能漏掉评分低但语义相关的非核心事实；没有 fact 级向量召回 | 真实使用出现核心槽位之外的漏召回，或用户接受更高延迟；届时做 fact embedding 持久化与向量粗筛 |
| 单值/多值仅由受控 `slot` 判定，空 slot 默认多值并存 | 未回填分类的旧事实不会自动取代旧值 | 回填后同一属性仍出现多个活跃值且比例高 |
| 相关性判定失败降级为 `profile_score` top N，不阻断 recall | LLM 超时或未配置时退化为无相关性筛选 | 降级率 >20%，或出现明显注入噪声 |
| 历史回填先「用户」锚点 384 条试跑验收，再分批扩到全部 | 全量覆盖延后 | 384 条验收通过且用户批准扩量 |
| 新增 2 个 gateway 原生 env 键（`MEMORY_ANCHORS_RECALL_RELEVANCE`、`MEMORY_ANCHORS_RECALL_MAX_FACTS`） | 需同步契约与双语文档；不暴露到 utility 设置面 | 用户不希望增加配置面时，改为常量并只靠代码回滚 |

## 交付分档

| 阶段 | 范围 | 交付标准 |
|---|---|---|
| MVP | T1-T8 | v6 迁移、抽取只用正文、实体归并与审计、单值取代/多值并存、分类与抽取提示词、画像过滤排序；检查点 A、B 通过 |
| 完整版 | T9-T14 | 命中收紧（历史含 2026-12-23 已移除的模型相关性筛选与降级）、回填脚本（分类/重抽/实体合并）、生产试跑与分批扩量、文档契约与 L3 验收通过 |
| 增强 | 后续 | 跨锚点推理（补全画像能力）、锚点摘要（便于人工维护画像）；fact embedding 持久化与向量粗筛已于 2026-12-23 实现（schema v9）；判定缓存随 LLM 相关性链路移除已取消；锚点管理界面用户 2026-12-23 确认不需要 |

## 存储与迁移

| 场景 | 行为 |
|---|---|
| 首次运行（无数据文件） | `store.connect` 按 v6 `SCHEMA` 建表：`memory_edges` 含 `category TEXT NOT NULL DEFAULT 'other'`、`slot TEXT NOT NULL DEFAULT ''`、`polarity TEXT NOT NULL DEFAULT ''`、`confidence REAL`；建部分索引 `idx_edges_fact_profile(from_id, category, slot) WHERE type='fact'`；建 `entity_merges` 表；`PRAGMA user_version=6` |
| 有旧格式数据（v5 及以下） | `connect` 发现 `version < 6`：`VACUUM INTO <stem>.pre-v6-<stamp>.sqlite`（同日已存在跳过）→ `executescript(SCHEMA)` + `ensure_columns_v6` 加列 → 建索引与 `entity_merges` → `PRAGMA user_version=6`；旧 fact 行新列取默认值（未分类，不进 recall 画像，`anchor_get` 仍可见） |
| 数据文件解码失败 | 旧 `metadata` JSON 损坏沿用 `_json_dict` 返回 `{}`，不阻断读取；迁移事务失败回滚且不写 `user_version=6`，停 MCP 后用 `pre-v6-*.sqlite` 覆盖恢复 |
| 旧版本程序写回 | 旧版本只写原有列，新列使用默认值；新版本读旧版本写入的行视为未分类 `other`，需要时重跑回填分类；`entity_merges` 被旧版本忽略、不破坏 |
| 旧版本读到新数据 | 旧 `connect` 见 `user_version=6 >= 5` 跳过迁移继续运行；显式列名查询/插入不受新增列影响；`entity_merges` 表被忽略；完全回退：停 MCP → `mv /Users/demo-user/.config/utility/memory_graph.sqlite ~/.Trash/memory_graph.failed-<stamp>.sqlite` → `cp <pre-v6-*.sqlite> /Users/demo-user/.config/utility/memory_graph.sqlite` → 启动旧代码 |

## 性能与资源预算

| 项 | 上限 | 超限行为 | 验收基线 |
|---|---|---|---|
| recall 锚点注入 facts 数 | `MEMORY_ANCHORS_RECALL_MAX_FACTS` 默认 8 | 按相关性结果与 `profile_score` 截断，标 `truncated=true` | 注入片段 ≤ min(2000, max_chars/4) 字符 |
| 核心槽位直带事实 | 3 条（`CORE_SLOTS` = residence / spouse / camera） | 超出按 confidence、valid_from 排序截断 | 含「我」的查询必带居住地类事实 |
| 相关性判定候选 | 20 条（`RELEVANCE_MAX_CANDIDATES = 20`） | 仅取画像过滤后按 `profile_score` 排序前 20（核心直带不占 LLM 候选） | 单次判定输入 ≤ 20 条 facts |
| 相关性判定调用 | 超时 2.5 s，temperature 0 | 超时、未配置或解析失败 → 记 warning，降级为 `profile_score` top N，响应带 `relevance_degraded: true` | mock 延迟 3 s 时 recall 约 2.5 s 返回且非空 |
| 相关性判定缓存 | LRU 128 项，TTL 600 s | 淘汰最旧项 | 同查询重复 recall 不重复调用 LLM |
| 画像评分排序 | 纯 CPU，读 v6 列 | — | 400 条 facts 排序 ≤ 2 ms |
| fact 抽取输入 | 记忆原始 `content`；沿用 `memory_max_content_chars` | 超长截断保持现状 | 断言抽取输入不含 `Context:` |
| 实体语义归并判定 | 每个新实体候选 ≤3 个，LLM 超时 2.0 s，高置信阈值 0.8 | 超时/未配置 → 不自动合并，仅写 `entity_merges(decision='candidate')` | 写入不被阻断；候选行可查询 |
| 回填 `--reclassify` | `--classify-batch` 40 条/次、`--limit` 默认 200、并发 1（最大 2）、LLM 超时 90 s | 达到 limit 停止并输出剩余量 | 384 条「用户」锚点 facts ≤ 10 次 LLM 调用；全量 18134 条约 454 次（需再次批准） |
| 回填 `--extract` | `--limit` 默认 200 条记忆、`--batch` 10、并发 1（最大 2） | 达到 limit 停止并输出剩余量 | 200 条 ≤ 20 次 LLM 调用；dry-run 零写入 |
| 回填 `--merge-entities` | `--limit` 默认 200 个候选实体、并发 1 | 达到 limit 停止并输出剩余量 | dry-run 报告零写入；合并写 `entity_merges` |
| 锚点解析 | 别名扫描 2000 行不变；自动召回中隐式自我锚点只认第一人称别名 | 超扫描上限保持现有截断 | 查询含「用户配置」不命中自我锚点；`anchor_get("用户")` 仍可用 |
| `anchor_get` | 全量 facts 与 memories，不裁剪 | — | 生产「用户」锚点 384 facts 全返回且带新字段 |

## 文件结构

| 文件 | 动作 | 职责 |
|---|---|---|
| `src/agent_gateway/services/memory/store.py` | 修改 | v6 schema 四列、部分索引、`entity_merges` 表、pre-v6 备份与迁移 |
| `src/agent_gateway/services/memory/facts.py` | 新建 | 受控 category/slot 枚举、schema 列读写辅助、单值判定、画像过滤与评分（无谓词词表） |
| `src/agent_gateway/services/memory/entity_merge.py` | 新建 | 实体精确别名归并、语义候选判定、通用实体合并与 `entity_merges` 记录 |
| `src/agent_gateway/services/memory/entities.py` | 修改 | `_ensure_entity` 别名归并；`merge_fact` 读写四列并按 slot 取代/并存；`upsert_entities` 别名冲突处理 |
| `src/agent_gateway/services/memory/anchors.py` | 修改 | `merge_anchors` 复用通用合并；画像读新列与个人事实排序；recall 过滤与相关性；别名触发收紧 |
| `src/agent_gateway/services/mcp/server_memory.py` | 修改 | 抽取/矛盾输入去 `Context`；实体语义候选后台归并；recall 传查询文本并调用相关性筛选 |
| `src/agent_gateway/core/config.py` | 修改 | `MEMORY_ANCHORS_RECALL_RELEVANCE`、`MEMORY_ANCHORS_RECALL_MAX_FACTS` 读写函数与 YAML 回退映射 |
| `src/agent_gateway/prompts/{zh-Hans,en}/fact_classify.md` | 新建 | 历史 fact 批量分类提示词 |
| `src/agent_gateway/prompts/{zh-Hans,en}/entity_merge.md` | 新建 | 实体语义候选同义判定提示词 |
| `src/agent_gateway/prompts/{zh-Hans,en}/entity_extract.md` | 修改 | 抽取输出 category/slot/polarity/confidence 与排除规则、别名 |
| `src/agent_gateway/prompts/{zh-Hans,en}/contradiction.md` | 修改 | 矛盾判定中的 fact 抽取规则同步 |
| `src/agent_gateway/prompts/{zh-Hans,en}/anchor_relevance.md` | 新建 | 锚点事实相关性判定提示词 |
| `scripts/backfill_memory_facts.py` | 新建 | 历史 fact 分类、重抽与实体合并回填脚本 |
| `contracts/env.json`、`../utility/Sources/Gateway/env.json` | 修改 | 导出与同步新增 2 个 env 键 |
| `../utility/Sources/Gateway/prompts/{zh-Hans,en}/*.md` | 修改/新建 | 5 组提示词副本（fact_classify、entity_merge、entity_extract、contradiction、anchor_relevance）逐字节同步 |
| `tests/test_schema_v6.py` | 新建 | v5→v6 备份、列、索引、表、幂等、旧列插入兼容 |
| `tests/test_facts.py` | 新建 | 受控枚举、单值判定、画像过滤与评分 |
| `tests/test_entity_merge.py` | 新建 | 精确别名归并、语义候选高置信/低置信、审计与回滚标记 |
| `tests/test_fact_extraction_input.py` | 新建 | 抽取与矛盾输入不含 context |
| `tests/test_prompt_contracts.py` | 新建 | 5 组提示词模板占位符/json_keys 可加载自检 |
| `tests/test_fact_backfill.py` | 新建 | 回填脚本 dry-run、备份、幂等、limit、三模式 |
| `tests/test_entities.py`、`tests/test_anchors.py`、`tests/test_anchor_recall.py`、`tests/test_anchor_scenario.py` | 修改 | 更新旧断言并补回归 |
| `README.md`、`README.zh.md`、`CLAUDE.md` | 修改 | 配置键、脚本、schema v6 与锚点不变量同步 |
| `../utility/.claude/docs/architecture/memory-brain.md`、`../utility/.claude/CLAUDE.md` | 修改 | schema v6、实体合并、画像/相关性/回填契约同步 |

## 依赖图

```mermaid
flowchart TD
    T1[T1 抽取输入去 context] --> T12[T12 回填脚本]
    T2[T2 schema v6 迁移] --> T3b[T3b 实体归并实现]
    T2 --> T4[T4 fact 合并规则]
    T3a[T3a entity_merge 提示词] --> T3b
    T4 --> T8[T8 画像过滤排序]
    T5[T5 fact_classify 提示词] --> T12
    T6[T6 entity_extract 提示词] --> T12
    T3b --> T12
    T9[T9 anchor_relevance 提示词] --> T11[T11 命中收紧与相关性]
    T10[T10 配置键契约文档] --> T11
    T8 --> T11
    T12 --> T13[T13 生产回填执行]
    T7[T7 contradiction 提示词] --> T14[T14 文档与全量验收]
    T11 --> T14
    T12 --> T14
```

## 任务索引

| 编号 | 标题 | 依赖 | 规模 | 详情 |
|---|---|---|---|---|
| T1 | 抽取与矛盾输入改用原始正文 | 无 | M | [tasks.md](tasks.md) |
| T2 | schema v6 迁移与 fact 四列 | 无 | M | [tasks.md](tasks.md) |
| T3a | `entity_merge` 提示词与副本同步 | 无 | S | [tasks.md](tasks.md) |
| T3b | 实体同义消歧与别名合并实现 | T2、T3a | L | [tasks.md](tasks.md) |
| T4 | fact 合并迭代规则（受控 slot，无谓词词表） | T2 | M | [tasks.md](tasks.md) |
| T5 | `fact_classify` 提示词与副本同步 | 无 | S | [tasks.md](tasks.md) |
| T6 | `entity_extract` 提示词收紧与副本同步 | 无 | M | [tasks.md](tasks.md) |
| T7 | `contradiction` 提示词收紧与副本同步 | 无 | S | [tasks.md](tasks.md) |
| T8 | 锚点画像过滤、去噪与排序修正 | T4 | M | [tasks.md](tasks.md) |
| T9 | `anchor_relevance` 提示词与副本同步 | 无 | S | [tasks.md](tasks.md) |
| T10 | 相关性配置键、契约与文档同步 | 无 | M | [tasks.md](tasks.md) |
| T11 | recall 命中收紧与相关性筛选实现 | T8、T9、T10 | M | [tasks.md](tasks.md) |
| T12 | 历史 fact 与实体回填脚本 | T1、T3b、T5、T6 | M | [tasks.md](tasks.md) |
| T13 | 生产回填执行与数据订正（需批准） | T12 | M | [tasks.md](tasks.md) |
| T14 | 文档、场景测试与全量验收 | T7、T11、T12 | M | [tasks.md](tasks.md) |

## 检查点

### 检查点 A（T1-T4 后）

- [ ] `PYTHONPATH=src .venv/bin/python -m unittest tests.test_schema_v6 tests.test_facts tests.test_entity_merge tests.test_entities tests.test_fact_extraction_input tests.test_anchors -v` 全部通过
- [ ] `ruff check src tests scripts` 与 `ruff format --check src tests scripts` 退出码 0
- [ ] 行为验证：临时 v5 库升级后 `user_version=6`、生成 `pre-v6-*.sqlite`、旧行新列默认值正确；精确别名自动归并、低置信候选仅记录；`slot=residence` 新值关闭旧值、`purchased` 两对象并存；抽取输入不含 `Context:`

### 检查点 B（T5-T8 后）

- [ ] `PYTHONPATH=src .venv/bin/python -m unittest tests.test_prompt_contracts tests.test_anchor_write tests.test_anchors tests.test_anchor_recall tests.test_anchor_tools -v` 全部通过
- [ ] `entity_merge`、`fact_classify`、`entity_extract`、`contradiction` 4 组提示词（8 个文件）在 gateway 与 utility 副本 `cmp` 一致
- [ ] `anchor_profile` 全量返回且按个人事实与评分排序；非 personal / negative / 无 evidence / 低 confidence 事实不进入 recall 注入

### 检查点 C（T9-T11 后）

- [ ] `PYTHONPATH=src .venv/bin/python -m unittest tests.test_anchor_recall tests.test_anchor_tools tests.test_anchor_scenario tests.test_contracts -v` 全部通过
- [ ] `.venv/bin/agent-gateway --export-contracts` 后 `contracts/env.json` 仅新增 2 键且与 utility `Sources/Gateway/env.json` `cmp` 一致
- [ ] 查询含「用户」的技术文本不触发自我锚点，含「我」的触发；相关性 LLM 失败/超时降级后 recall 正常返回
- [ ] `anchor_relevance` 提示词 2 个文件在 gateway 与 utility 副本 `cmp` 一致

### 检查点 D（T12-T14 后）

- [ ] `PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -t .` 全量通过
- [ ] `ruff check src tests scripts` 与 `ruff format --check src tests scripts` 通过
- [ ] 回填脚本 dry-run 只读；真实模式生成 `VACUUM INTO` 备份；`--anchor 用户 --limit 400` 分类试跑摘要通过
- [ ] 临时 HOME 隔离环境端到端场景通过，证据写入 `/Users/demo-user/Documents/demo-workspace/projects/agent-gateway/.agent/plans/archive/2026-12-17-memory-fact-iteration/evidence/`

## 未覆盖输入类

| 输入或条件 | 期望行为 | 对应测试任务 |
|---|---|---|
| 旧 v5 库升级、重复连接 | 生成 `pre-v6-*.sqlite` 一次；`user_version=6`；旧行新列默认值；不重复备份 | T2 |
| 旧版本代码按旧列名写入 | 插入成功，新列取默认值；新版本视为未分类事实 | T2 |
| 记忆正文为空或只有 context | 不抽取 facts，不报错 | T1、T6 |
| LLM 未配置或超时（抽取/矛盾/分类/实体判定/相关性） | 记 warning 降级，主路径成功；相关性降级为评分排序并标 `relevance_degraded: true`；实体判定只写候选 | T1、T3b、T11、T12 |
| 实体精确别名命中 / 语义高置信 / 低置信 / 别名被占用 | 命中自动合并；≥0.8 自动合并；<0.8 写 `decision='candidate'` 不合并 | T3b |
| 无 `category`/`slot` 的旧 fact 行 | 视为 `other`/空 slot，不进 recall 注入，`anchor_get` 仍可见 | T4、T8 |
| `polarity: negative` 的否定事实 | 存入历史，不作为个人画像注入 recall | T8 |
| 同谓词多值（`purchased`、`偏好拍摄`）与单值（`slot=residence`、`spouse`） | 多值并存；单值新值关闭旧值保留历史 | T4 |
| 无 evidence 或 confidence < 0.6 的 fact | 不进 recall 画像注入 | T8 |
| 查询不含第一人称但含「用户」字样（如「用户配置校验」） | 不触发隐式自我锚点；显式 `anchor_get` 仍可用 | T11 |
| 候选事实 >20 条、核心槽位 >3 条 | 按评分截断，核心槽位优先保留 | T11 |
| 回填 `--limit` 截断、重复运行 | 按 limit 停止；第二次运行处理数为 0（幂等） | T12 |
| dry-run 模式 | 零写入、不生成备份、输出估算 JSON | T12 |

## 风险与回滚

| 风险 | 影响 | 缓解 | 回滚 |
|---|---|---|---|
| v6 迁移失败或旧版本混跑写坏数据 | 高：记忆库不可用 | 迁移前 `pre-v6` 备份；单事务；新列带 DEFAULT；测试覆盖旧列插入兼容 | 停 MCP 后 `mv /Users/demo-user/.config/utility/memory_graph.sqlite ~/.Trash/memory_graph.failed-<stamp>.sqlite && cp <pre-v6-*.sqlite> /Users/demo-user/.config/utility/memory_graph.sqlite`，并 `git revert <T2 commit>`；判据为 `PRAGMA quick_check` 非 ok 或迁移报错 |
| 实体误合并 | 中：事实挂到错误实体 | 精确别名优先；语义阈值 0.8；source 实体保留 `merged_into` 标记并写 `entity_merges` 审计；低置信不合并 | 使用 `entity_merges` 审计定位后，按合并前备份恢复（T13 写前备份）；判据为 `anchor_get` 出现跨实体串值或用户反馈 |
| LLM 分类质量低或成本过高 | 中：画像仍含噪音或调用过多 | 提示词限定受控枚举与排除规则；先「用户」384 条试跑；全量需再次批准；未知归 `other` | 以分类前备份恢复并 `git revert <T12 commit>`；判据为 384 条抽样噪音误标为个人事实超过 10% |
| 提示词收紧过度导致漏抽个人事实 | 中：锚点缺新写入事实 | 明确抽取边界；T12 dry-run 抽样核对 | `git revert <T6/T7 commit>` 并同步 utility 副本、重启 MCP；判据为抽样 20 条测试记忆出现个人事实漏抽 |
| `context` 不再参与抽取后依赖 context 的事实消失 | 低：部分历史属性需重述 | T1 只改抽取输入；回填 `--extract` 从 `metadata.fact` 补 | `git revert <T1 commit>`；判据为抽取结果中个人事实数量下降超过 30% |
| 多值并存导致事实增长、注入预算被占 | 中：注入被截断 | 注入上限 8 条与字符预算；核心槽位 3 条 | 停 MCP 后备份覆盖库；`git revert <T4 commit>`；判据为 `anchor_get("我")` facts 7 天增长超过 2 倍且 recall 常 `truncated=true` |
| 相关性判定增加 recall 延迟或失败 | 中：回答变慢 | 2.5 s 超时降级、LRU 缓存 | 将 `agent-gateway.yaml` 中 `memory.anchors.recall.relevance: false` 写入并重启 MCP；判据为 recall p95 增加 >1 s 或日志出现 `[anchors] relevance` warning |
| 命中收紧后部分查询不再自动带出自我锚点 | 中：画像缺失 | 保留第一人称别名与 `anchor_get`；向量模糊兜底 | 调整 `anchors.RECALL_SELF_ALIASES` 常量并重启；判据为常见第一人称变体未命中 |
| 回填写入错误数据 | 高 | `--dry-run` 摘要、自动备份、`--limit 200` 试跑、单批事务 | 停止 MCP 后将库移入废纸篓并用备份覆盖，重启 utility；判据为摘要计数异常或 `PRAGMA quick_check` 非 ok |
| 新增 env 键未同步导致契约测试失败 | 低 | T10 内完成导出、副本同步与文档 | `git checkout -- src/agent_gateway/core/config.py contracts/env.json ../utility/Sources/Gateway/env.json` 后重新导出 |
| 旧测试断言旧行为失败被误判为回归 | 低 | T4/T8 明确按新契约改写旧断言并说明理由 | 若新断言被证伪按 bug_trace 流程回看根因 |

## 开放问题

- 无。

## 变更记录

| 日期 | 来源 | 变更 |
|---|---|---|
| 2026-12-17 | 用户第一轮 | 确认 1-6 全部排期修复；补充强相关个人事实、查询相关性要求（2026-12-23 更正：Agent 误实现为 LLM 判定，用户未要求 LLM）、迭代算法优化；要求稳定推进不引入回归 |
| 2026-12-17 | 用户第二轮 | 纳入实体同义消歧与别名合并；否定硬编码谓词映射（过拟合）；升级 schema v6（`memory_edges` 四列 + 部分索引 + `entity_merges` 审计表）；确认实体归并策略（精确别名自动合并、语义高置信自动合并、低置信只记候选）、v6 范围、历史分类回填先「用户」锚点 384 条试跑再分批扩全量 |

## 批准记录

- 状态：已批准并实施
- 批准人：用户
- 批准时间：2026-12-17
