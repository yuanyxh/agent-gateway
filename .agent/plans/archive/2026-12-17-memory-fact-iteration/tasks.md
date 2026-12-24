# 记忆事实迭代与锚点画像治理任务清单

> **2026-12-23 记录更正**：本计划中的 `anchor_relevance` LLM 相关性判定、LRU/TTL 缓存、30s 失败冷却以及 `memory.anchors.recall.relevance` / `memory.anchors.relevance.*` 5 个配置键均为当时 Agent 自行实现，**并非用户要求或决策**；用户已于 2026-12-23 明确否认并要求移除。相关代码、提示词、配置与契约均已删除，改为本地混合方案（fact 级持久化嵌入 + 字面/画像分粗筛 + 本地 CrossEncoder `bge-reranker-base-int8` 重排），schema 升 v9（`fact_embeddings`），可观测字段为 `anchors_relevance` 与 `[anchors] relevance` 日志。下文保留为历史记录，不再代表当前实现。

- [x] T1 抽取与矛盾输入改用原始正文（依赖：无，规模：M）
- [x] T2 schema v6 迁移与 fact 四列（依赖：无，规模：M）
- [x] T3a `entity_merge` 提示词与副本同步（依赖：无，规模：S）
- [x] T3b 实体同义消歧与别名合并实现（依赖：T2、T3a，规模：M）
- [x] T4 fact 合并迭代规则（受控 slot，无谓词词表）（依赖：T2，规模：M）
- [x] T5 `fact_classify` 提示词与副本同步（依赖：无，规模：S）
- [x] T6 `entity_extract` 提示词收紧与副本同步（依赖：无，规模：M）
- [x] T7 `contradiction` 提示词收紧与副本同步（依赖：无，规模：S）
- [x] T8 锚点画像过滤、去噪与排序修正（依赖：T4，规模：M）
- [x] T9 `anchor_relevance` 提示词与副本同步（依赖：无，规模：S）
- [x] T10 相关性配置键、契约与文档同步（依赖：无，规模：M）
- [x] T11 recall 命中收紧与相关性筛选实现（依赖：T8、T9、T10，规模：M）
- [x] T12 历史 fact 与实体回填脚本（依赖：T1、T3b、T5、T6，规模：M）
- [x] T13 生产回填执行与数据订正（依赖：T12，规模：M；写库需用户批准）
- [x] T14 文档、场景测试与全量验收（依赖：T7、T11、T12，规模：M）

## 检查点 A（T1-T4）

- [ ] `PYTHONPATH=src .venv/bin/python -m unittest tests.test_schema_v6 tests.test_facts tests.test_entity_merge tests.test_entities tests.test_fact_extraction_input tests.test_anchors -v` 全部通过
- [ ] `ruff check src tests scripts` 与 `ruff format --check src tests scripts` 通过
- [ ] 行为验证：v5 库升级后 `user_version=6` 且生成 `pre-v6-*.sqlite`；旧行新列默认值正确；精确别名自动归并，语义高置信合并、低置信写 candidate；`slot=residence` 关闭旧值、`purchased` 两对象并存；抽取输入不含 `Context:`

## 检查点 B（T5-T8）

- [ ] `PYTHONPATH=src .venv/bin/python -m unittest tests.test_prompt_contracts tests.test_anchor_write tests.test_anchors tests.test_anchor_recall tests.test_anchor_tools -v` 全部通过
- [ ] 4 组提示词（`entity_merge`、`fact_classify`、`entity_extract`、`contradiction`，8 个文件）gateway 与 utility 副本 `cmp` 一致
- [ ] `anchor_profile` 全量返回且按个人事实与评分排序；非 personal、negative、无 evidence、低 confidence 事实不进入 recall 注入

## 检查点 C（T9-T11）

- [ ] `PYTHONPATH=src .venv/bin/python -m unittest tests.test_anchor_recall tests.test_anchor_tools tests.test_anchor_scenario tests.test_contracts -v` 全部通过
- [ ] `.venv/bin/agent-gateway --export-contracts` 后 `contracts/env.json` 仅新增 2 键，`cmp` 比对 `../utility/Sources/Gateway/env.json` 一致
- [ ] 查询含「用户」的技术文本不触发自我锚点，含「我」的触发；相关性判定失败降级后 recall 正常返回
- [ ] `anchor_relevance` 提示词 2 个文件 gateway 与 utility 副本 `cmp` 一致

## 检查点 D（T12-T14）

- [ ] `PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -t .` 全量通过
- [ ] `ruff check src tests scripts` 与 `ruff format --check src tests scripts` 通过
- [ ] 回填脚本 dry-run 只读、真实模式生成 `VACUUM INTO` 备份；`--reclassify --anchor 用户 --limit 400` 摘要通过
- [ ] 临时 HOME 隔离端到端场景通过，证据写入 `/Users/demo-user/Documents/demo-workspace/projects/agent-gateway/.agent/plans/archive/2026-12-17-memory-fact-iteration/evidence/`

## T1 抽取与矛盾输入改用原始正文

**文件**

- 修改：`src/agent_gateway/services/mcp/server_memory.py:628-632`（`_embed_text` 保持）、`:878-900`（`_check_contradiction` 调用处）、`:1107-1139`（`_contradiction_check_hot`）、`:1235-1257`（`_handle_remember`）、`:1258-1320`（`_handle_remember_batch`）
- 测试：新建 `tests/test_fact_extraction_input.py`

**接口**

- 产出：`_contradiction_check_hot(search_text: str, memory_id: str, content_text: str) -> None`
- 消费：`_extract_semantics(content_text, memory_id)`、`_check_contradiction(content_text, similar_items)`、`_embed_text(item)`

**验收**

- [ ] band 为空路径：`_extract_semantics` 收到原始 `content`，不含 `Context:`；`get_hot_memory().search` 仍收到合并检索文本
- [ ] band 非空路径：`_check_contradiction` 新记忆文本为原始 `content`，不含 `Context:`
- [ ] `remember_batch` 每条传各自 `item["content"]`

**验证**

- 命令：`PYTHONPATH=src .venv/bin/python -m unittest tests.test_fact_extraction_input tests.test_anchor_write tests.test_memory_write -v`
- 期望：PASS；新测试在修改前失败

**依赖 / 规模**：无 / M

- [ ] 写失败测试：`{"content": "用户计划去西藏", "context": "用户位于示例市（示例相机品牌 示例型号B）"}`，mock `_extract_semantics` 断言入参
- [ ] 运行测试确认失败
- [ ] 修改 `_contradiction_check_hot` 签名与两个调用点
- [ ] 运行验证命令确认通过
- [ ] 提交

## T2 schema v6 迁移与 fact 四列

**文件**

- 修改：`src/agent_gateway/services/memory/store.py:26`（`SCHEMA_VERSION = 6`）、`:36-120`（`SCHEMA` 的 `memory_edges` 加四列、新增 `entity_merges` 表）、`:200-260`（`INDEXES` 加部分索引）、`:320-420`（新增 `ensure_columns_v6`、`_backup_before_upgrade_v6`）、`:468-490`（`connect` 迁移顺序）
- 测试：新建 `tests/test_schema_v6.py`

**接口**

- 产出列：`memory_edges.category TEXT NOT NULL DEFAULT 'other'`、`memory_edges.slot TEXT NOT NULL DEFAULT ''`、`memory_edges.polarity TEXT NOT NULL DEFAULT ''`、`memory_edges.confidence REAL`
- 产出索引：`idx_edges_fact_profile ON memory_edges(from_id, category, slot) WHERE type='fact'`
- 产出表：`entity_merges(merge_id INTEGER PRIMARY KEY AUTOINCREMENT, source_id TEXT NOT NULL, target_id TEXT NOT NULL, decision TEXT NOT NULL DEFAULT 'auto', reason TEXT NOT NULL DEFAULT '', score REAL, merged_at TEXT NOT NULL, metadata TEXT)` 与索引 `idx_entity_merges_source(source_id)`、`idx_entity_merges_target(target_id)`
- 产出：`_backup_before_upgrade_v6(connection, path, version) -> None`；`ensure_columns_v6(connection) -> list[str]`
- 消费：`store.connect` 在 `version < 6` 时按序备份、建表/加列、建索引、写 `user_version=6`

**验收**

- [ ] 新库连接后 `PRAGMA user_version=6`，四列、部分索引、`entity_merges` 表存在
- [ ] v5 库升级前生成 `<stem>.pre-v6-<stamp>.sqlite`；旧行新列默认 `category='other'`、`slot=''`、`polarity=''`、`confidence IS NULL`；再次连接不重复备份、不重复加列
- [ ] 模拟旧版本按旧列名 `INSERT INTO memory_edges (from_id, to_id, type, predicate, weight, created_at)` 写入成功且新列取默认值

**验证**

- 命令：`PYTHONPATH=src .venv/bin/python -m unittest tests.test_schema_v6 tests.test_anchors_migration -v`
- 期望：PASS

**依赖 / 规模**：无 / M

- [ ] 写失败测试：v5 库（建旧表结构 + 一行 fact + `PRAGMA user_version=5`）连接后断言备份、版本、列、索引、默认值
- [ ] 运行测试确认失败
- [ ] 修改 `SCHEMA_VERSION`、`SCHEMA`、`INDEXES` 与 `connect`
- [ ] 实现 `ensure_columns_v6` 与 `_backup_before_upgrade_v6`
- [ ] 运行验证命令确认通过
- [ ] 提交

## T3a `entity_merge` 提示词与副本同步

**文件**

- 新建：`src/agent_gateway/prompts/zh-Hans/entity_merge.md`、`src/agent_gateway/prompts/en/entity_merge.md`
- 新建：`../utility/Sources/Gateway/prompts/zh-Hans/entity_merge.md`、`../utility/Sources/Gateway/prompts/en/entity_merge.md`
- 修改：`tests/test_prompt_contracts.py`

**接口**

- 占位符：`name_a`、`name_b`、`kind_a`、`kind_b`；`json_keys: [same_entity]`
- 输出：`{"same_entity": true|false, "confidence": 0.0, "reason": "<一句话>"}`

**验收**

- [ ] 提示词判断两个实体名是否指同一对象，考虑中英文别名、型号写法（如 示例型号A 与 示例型号A）、大小写与空格差异；不确定时返回低置信
- [ ] 模板可加载且 `json_keys` 含 `same_entity`；gateway 与 utility 副本 `cmp` 一致

**验证**

- 命令：`PYTHONPATH=src .venv/bin/python -m unittest tests.test_prompt_contracts -v` 与 `cmp -s` 两对文件
- 期望：PASS、cmp 退出码 0

**依赖 / 规模**：无 / S

- [ ] 在 `tests/test_prompt_contracts.py` 增加 `entity_merge` 加载断言，确认失败
- [ ] 新建中英提示词并同步 utility 副本
- [ ] 运行验证命令
- [ ] 提交

## T3b 实体同义消歧与别名合并实现

**文件**

- 新建：`src/agent_gateway/services/memory/entity_merge.py`
- 修改：`src/agent_gateway/services/memory/entities.py:188-215`（`_ensure_entity`）、`:102-160`（`upsert_entities` 别名冲突处理）
- 修改：`src/agent_gateway/services/memory/anchors.py:420-600`（`merge_anchors` 委托通用合并）
- 修改：`src/agent_gateway/services/mcp/server_memory.py:809-847`（`_persist_semantics` 触发后台实体归并）
- 测试：新建 `tests/test_entity_merge.py`

**接口**

- 常量：`ENTITY_MERGE_AUTO_CONFIDENCE = 0.8`、`ENTITY_MERGE_MAX_CANDIDATES = 3`、`ENTITY_MERGE_LLM_TIMEOUT = 2.0`
- 产出：`normalize_entity_name(name: str) -> str`（NFKC + 空白折叠 + casefold）
- 产出：`find_exact_entity(connection, name: str) -> str | None`（entities.name NOCASE 或 `entity_aliases.alias_key` 归一命中，跟随 `merged_into` 链到最终 target）
- 产出：`semantic_candidates(connection, name: str, *, limit=3) -> list[dict]`（归一名称 bigram 相似/包含关系候选，不调 embedder）
- 产出：`judge_merge_candidate(name_a: str, kind_a: str, name_b: str, kind_b: str) -> dict | None`（调用 `entity_merge` 提示词，失败返回 None）
- 产出：`merge_entities(source_id: str, target_id: str, *, decision: str = "auto", reason: str = "", score: float | None = None, db_path: str | None = None) -> dict`（迁移 mentions/aliases/edges，合并同键边时四列取非默认值、metadata 合 evidence、supports/contradicts 相加，anchors 标 `merged`，source `entities.metadata` 写 `merged_into`，`entity_merges` 记一行；不物理删除 source 行）
- 产出：`resolve_entity_async(entity_ids: list[str], names: dict[str, str], kinds: dict[str, str]) -> None`（后台任务：语义候选判定；置信 ≥0.8 调 `merge_entities(decision='auto')`，<0.8 写 `entity_merges(decision='candidate')`；LLM 不可用只记 candidate）
- `_ensure_entity` 改为先 `find_exact_entity`，未命中再按 `canonical_entity_id` 新建并记录别名
- `anchors.merge_anchors` 保留返回 `{mentions, edges, aliases}` 并委托 `entity_merge.merge_entities`

**验收**

- [ ] 写入「示例相机品牌 示例型号A」（aliases 含「示例型号A」）后再写「示例型号A」或「示例相机品牌 z6 iii」归到同一 entity_id，不新建实体
- [ ] 语义候选判定置信 0.9 → 自动合并并写 `decision='auto'`；置信 0.5 → 不合并并写 `decision='candidate'`；LLM 异常或超时不阻断写入
- [ ] 合并后 source 实体行保留且 metadata 含 `merged_into`，mentions/aliases/edges 归 target，旧 `anchors.merge_anchors` 用例通过

**验证**

- 命令：`PYTHONPATH=src .venv/bin/python -m unittest tests.test_entity_merge tests.test_anchors tests.test_anchors_migration -v`
- 期望：PASS

**依赖 / 规模**：T2、T3a / M

- [ ] 写失败测试：精确别名归并、高/低置信判定、`merged_into` 与 `entity_merges` 记录
- [ ] 运行测试确认失败
- [ ] 新建 `entity_merge.py` 并实现精确归并与通用合并
- [ ] 修改 `_ensure_entity`、`upsert_entities`、`_persist_semantics` 与 `merge_anchors`
- [ ] 运行验证命令确认通过
- [ ] 提交

## T4 fact 合并迭代规则（受控 slot，无谓词词表）

**文件**

- 新建：`src/agent_gateway/services/memory/facts.py`
- 修改：`src/agent_gateway/services/memory/entities.py:166-185`（`_fact_meta`）、`:215-266`（`merge_fact`）、`:287-303`（`store_facts` 统计键兼容）
- 测试：新建 `tests/test_facts.py`；修改 `tests/test_entities.py:189-202`

**接口**

- 产出 `facts.py`：
  - 常量：`CATEGORIES = ("profile","relation","preference","device","task_meta","technical","other")`、`PERSONAL_CATEGORIES = frozenset({"profile","relation","preference","device"})`、`SLOT_VALUES = ("residence","spouse","birthday","employer","occupation","camera","lens","preference","")`、`SINGLE_VALUE_SLOTS = frozenset({"residence","spouse","birthday","employer","occupation","camera"})`、`CORE_SLOTS = frozenset({"residence","spouse","camera"})`、`PROFILE_MIN_CONFIDENCE = 0.6`
  - `normalize_category(value: str) -> str`（未知归 `other`）
  - `normalize_slot(value: str) -> str`（未知归 `""`）
  - `fact_columns(fact: dict) -> dict`（取规范化后的 `category`/`slot`/`polarity`/`confidence`）
  - `is_single_value(slot: str) -> bool`（仅 `slot in SINGLE_VALUE_SLOTS`）
  - `is_personal(category: str) -> bool`
  - `profile_score(*, category: str, confidence: float | None, valid_from: str | None, supports: int, evidence_count: int, now: datetime | None = None) -> float`：`(2.0 if is_personal else 0.0) + confidence（缺失按 0.6）+ 时效分（valid_from 30 天内 1.0、90 天内 0.5、其余 0）+ min(supports, 3) * 0.1 + (0.2 if evidence_count>0 else 0)`
- 产出：`merge_fact(connection, fact, evidence_memory_id, *, now=None, changed=None) -> str`
  - 读写 v6 四列；同时保留 `metadata` 中 `evidence`、`polarity`、`confidence` 原键
  - 同 `(from_id, to_id, type, predicate)` 活跃边：同 evidence 返回 `duplicate`，否则加 support 返回 `updated`
  - `is_single_value(slot)` 为真：关闭同 `from_id` 且 `slot` 相同的其他活跃 fact 边（`valid_to=now`、`contradicts+1`），写入/恢复新边
  - slot 为空或非单值：不同 object 并存，不关闭任何边
  - 不出现任何谓词到 slot 的映射表

**验收**

- [ ] `slot="purchased"`/空 slot 的两个不同 object 同时活跃；`slot="residence"` 的新 object 关闭旧值且 `contradicts=1`
- [ ] 旧行 `slot=''` 写入新对象不关闭旧边（按多值并存）；同 evidence 重复写入返回 `duplicate` 且 supports 不增
- [ ] `test_conflicting_object_closes_previous` 改为 slot 驱动用例；新增多值并存用例；`facts.normalize_*` 未知值归一测试通过

**验证**

- 命令：`PYTHONPATH=src .venv/bin/python -m unittest tests.test_facts tests.test_entities tests.test_memory_graph -v`
- 期望：PASS

**依赖 / 规模**：T2 / M

- [ ] 写失败测试：`slot="purchased"` 两对象并存、`slot="residence"` 取代旧值、旧行空 slot 并存
- [ ] 运行测试确认失败
- [ ] 新建 `facts.py` 常量与纯函数
- [ ] 修改 `_fact_meta`、`merge_fact` 读写四列与 slot 取代逻辑
- [ ] 运行验证命令确认通过
- [ ] 提交

## T5 `fact_classify` 提示词与副本同步

**文件**

- 新建：`src/agent_gateway/prompts/zh-Hans/fact_classify.md`、`src/agent_gateway/prompts/en/fact_classify.md`
- 新建：`../utility/Sources/Gateway/prompts/zh-Hans/fact_classify.md`、`../utility/Sources/Gateway/prompts/en/fact_classify.md`
- 修改：`tests/test_prompt_contracts.py`

**接口**

- 占位符：`facts_text`；`json_keys: [facts]`
- 输出：`{"facts": [{"id": "<edge_id>", "category": "...", "slot": "...", "polarity": "positive|negative|neutral", "confidence": 0.0}]}`
- 枚举与 `facts.py` 常量一致：category 七类、slot 九个值

**验收**

- [ ] 提示词给出受控枚举与边界（元任务/技术语句归 `task_meta`/`technical`，不住 `profile`；否定句 `polarity=negative`；不确定归 `other`）
- [ ] 模板可加载且 `json_keys` 含 `facts`；gateway 与 utility 副本 `cmp` 一致

**验证**

- 命令：`PYTHONPATH=src .venv/bin/python -m unittest tests.test_prompt_contracts -v` 与 `cmp -s` 两对文件
- 期望：PASS、cmp 退出码 0

**依赖 / 规模**：无 / S

- [ ] 在 `tests/test_prompt_contracts.py` 增加 `fact_classify` 加载断言，确认失败
- [ ] 新建中英提示词并同步 utility 副本
- [ ] 运行验证命令
- [ ] 提交

## T6 `entity_extract` 提示词收紧与副本同步

**文件**

- 修改：`src/agent_gateway/prompts/zh-Hans/entity_extract.md`、`src/agent_gateway/prompts/en/entity_extract.md`
- 修改：`../utility/Sources/Gateway/prompts/zh-Hans/entity_extract.md`、`../utility/Sources/Gateway/prompts/en/entity_extract.md`

**接口**

- 占位符 `memories_text`、`json_keys=["memories"]` 不变
- `entities` 项保留 `name`/`type`/`aliases`；`facts` 项增加 `category`、`slot`、`polarity`、`confidence`（枚举同 `facts.py`）

**验收**

- [ ] 规则：只使用原文明确陈述；咨询/比较/推荐/计划/假设不得抽成 `拥有`/`使用` 类 fact；任务元语句归 `task_meta` 或 `technical`；否定句标 `polarity=negative`；实体给规范全称与常见别名（如 示例型号A）
- [ ] 模板可加载；中英双份与 utility 副本 `cmp` 一致

**验证**

- 命令：`PYTHONPATH=src .venv/bin/python -m unittest tests.test_prompt_contracts -v` 与 `cmp -s` 两对文件
- 期望：PASS、cmp 退出码 0

**依赖 / 规模**：无 / M

- [ ] 在 `tests/test_prompt_contracts.py` 增加 `entity_extract` 正文断言并确认失败
- [ ] 修改 gateway 中英提示词并同步 utility 副本
- [ ] 运行验证命令
- [ ] 提交

## T7 `contradiction` 提示词收紧与副本同步

**文件**

- 修改：`src/agent_gateway/prompts/zh-Hans/contradiction.md`、`src/agent_gateway/prompts/en/contradiction.md`
- 修改：`../utility/Sources/Gateway/prompts/zh-Hans/contradiction.md`、`../utility/Sources/Gateway/prompts/en/contradiction.md`

**接口**

- 占位符 `items_text`、`content`；`json_keys=["relation"]` 不变
- 语义抽取部分与 `entity_extract` 同口径（含 category/slot/polarity/confidence 与排除规则）

**验收**

- [ ] 矛盾提示词的 facts 抽取要求与 `entity_extract` 一致
- [ ] 模板可加载；四份文件 `cmp` 一致

**验证**

- 命令：`PYTHONPATH=src .venv/bin/python -m unittest tests.test_prompt_contracts -v` 与 `cmp -s` 两对文件
- 期望：PASS、cmp 退出码 0

**依赖 / 规模**：无 / S

- [ ] 在 `tests/test_prompt_contracts.py` 增加 `contradiction` 正文断言并确认失败
- [ ] 修改 gateway 中英提示词并同步 utility 副本
- [ ] 运行验证命令
- [ ] 提交

## T8 锚点画像过滤、去噪与排序修正

**文件**

- 修改：`src/agent_gateway/services/memory/anchors.py:788-925`（`anchor_profile`）、`:979-1018`（`recall_anchors`）、`:1025-1078`（`_trim_profiles`）
- 测试：修改 `tests/test_anchors.py`、`tests/test_anchor_recall.py`、`tests/test_anchor_tools.py`

**接口**

- `anchor_profile` 每条 fact 增加 `edge_id: int`、`category: str`、`slot: str`、`polarity: str`、`personal: bool`；从 v6 列读取 `category`/`slot`/`polarity`/`confidence`（`confidence` 列 NULL 时输出 `null`）；全部 facts 返回，排序按 `facts.profile_score` 降序、`valid_from` 降序、`edge_id` 升序
- `recall_anchors` 注入前过滤：`personal is True`、`polarity != "negative"`、`evidence_count > 0`、`confidence >= 0.6`（`confidence` 为 NULL 按 0.6）
- `anchor_get` 保持全量返回

**验收**

- [ ] `anchor_profile` 返回全量事实且每条带新字段；personal 事实排在非 personal 事实之前
- [ ] 非 personal、negative、无 evidence、低 confidence 事实不进入 `recall_anchors`；`anchor_get` 仍全量
- [ ] 旧测试断言按新排序与过滤契约更新并注明原规则

**验证**

- 命令：`PYTHONPATH=src .venv/bin/python -m unittest tests.test_anchors tests.test_anchor_recall tests.test_anchor_tools tests.test_anchor_scenario -v`
- 期望：PASS

**依赖 / 规模**：T4 / M

- [ ] 写失败测试：构造用户锚点含 `residence` profile、`task_meta`、negative、无 evidence fact，断言 recall 只注入 profile 且按评分排序
- [ ] 运行测试确认失败
- [ ] 修改 `anchor_profile` 读新列、输出字段与排序；修改 `recall_anchors` 过滤
- [ ] 更新既有旧断言
- [ ] 运行验证命令确认通过
- [ ] 提交

## T9 `anchor_relevance` 提示词与副本同步

**文件**

- 新建：`src/agent_gateway/prompts/zh-Hans/anchor_relevance.md`、`src/agent_gateway/prompts/en/anchor_relevance.md`
- 新建：`../utility/Sources/Gateway/prompts/zh-Hans/anchor_relevance.md`、`../utility/Sources/Gateway/prompts/en/anchor_relevance.md`
- 修改：`tests/test_prompt_contracts.py`

**接口**

- 占位符：`query_text`、`facts_text`；`json_keys: [relevant]`
- 输出：`{"relevant": ["<edge_id>", ...]}`，只允许输入候选 id，按相关性从高到低

**验收**

- [ ] 说明候选行格式（`edge_id | predicate | object | category | confidence | valid_from`）、允许隐含关联（如住址到出发城市）、宁少勿多
- [ ] 模板可加载且 `json_keys` 含 `relevant`；副本 `cmp` 一致

**验证**

- 命令：`PYTHONPATH=src .venv/bin/python -m unittest tests.test_prompt_contracts -v` 与 `cmp -s` 两对文件
- 期望：PASS、cmp 退出码 0

**依赖 / 规模**：无 / S

- [ ] 在 `tests/test_prompt_contracts.py` 增加加载断言，确认失败
- [ ] 新建中英提示词并同步 utility 副本
- [ ] 运行验证命令
- [ ] 提交

## T10 相关性配置键、契约与文档同步

**文件**

- 修改：`src/agent_gateway/core/config.py:80-96`（`_YAML_FALLBACKS`）、`:361-415`（getter）
- 修改：`contracts/env.json`、`../utility/Sources/Gateway/env.json`
- 修改：`README.md:489-500`、`README.zh.md:455-465`、`CLAUDE.md:45`

**接口**

- 新增键：`MEMORY_ANCHORS_RECALL_RELEVANCE` → `memory.anchors.recall.relevance`（默认 `true`）；`MEMORY_ANCHORS_RECALL_MAX_FACTS` → `memory.anchors.recall.maxFacts`（默认 8，裁剪 1..20）
- 新增 getter：`config.memory_anchors_recall_relevance() -> bool`、`config.memory_anchors_recall_max_facts() -> int`

**验收**

- [ ] `.venv/bin/agent-gateway --export-contracts` 后 `contracts/env.json` 仅新增上述 2 键，且与 utility `Sources/Gateway/env.json` 逐字节一致
- [ ] README 双语配置表与 `CLAUDE.md` 锚点不变量列出两个新键及默认值
- [ ] 不修改 `default-config.yaml`、`ConfigTypes`、`SettingsCatalog` 与 Swift 表单

**验证**

- 命令：`cd /Users/demo-user/Documents/demo-workspace/projects/agent-gateway && .venv/bin/agent-gateway --export-contracts && git diff contracts/env.json && cmp -s contracts/env.json ../utility/Sources/Gateway/env.json`
- 期望：`git diff` 仅新增 2 键，cmp 退出码 0；提交后再跑导出命令 `git diff --exit-code contracts/env.json` 退出码 0

**依赖 / 规模**：无 / M

- [ ] 写失败测试（`tests/test_anchors.py`）：断言两个 getter 默认值与越界裁剪
- [ ] 运行测试确认失败
- [ ] 修改 `config.py` 映射与 getter
- [ ] 运行导出命令并同步 utility `env.json`
- [ ] 更新 README 双语与 `CLAUDE.md`
- [ ] 运行 `unittest tests.test_anchors tests.test_contracts -v` 与导出检查
- [ ] 提交

## T11 recall 命中收紧与相关性筛选实现

**文件**

- 修改：`src/agent_gateway/services/memory/anchors.py:601-760`（解析与别名匹配）、`:979-1018`（`recall_anchors`），新增 `select_relevant_facts`
- 修改：`src/agent_gateway/services/mcp/server_memory.py:1416-1450`（recall 传查询文本）
- 测试：修改 `tests/test_anchor_recall.py`、`tests/test_anchors.py`

**接口**

- 常量：`RECALL_SELF_ALIASES = frozenset({"我", "自己", "me", "my", "i", "myself"})`、`RELEVANCE_MAX_CANDIDATES = 20`、`RELEVANCE_TIMEOUT = 2.5`、`RELEVANCE_CACHE_SIZE = 128`、`RELEVANCE_CACHE_TTL = 600`
- 产出：`resolve_anchors(text, *, user_id="", limit=3, fuzzy=True, fuzzy_floor=0.55, recall=False, db_path=None) -> list[dict]`；`recall=True` 时隐式自我锚点只匹配 `RECALL_SELF_ALIASES`
- 产出：`select_relevant_facts(facts: list[dict], query_text: str, *, limit: int, core_slots=CORE_SLOTS) -> tuple[list[dict], bool]`
- 产出：`recall_anchors(..., query_text: str = "") -> tuple[list[dict], int]`；降级时 `profile["relevance_degraded"] = True`
- 规则：核心槽位直带 ≤3 条；其余候选按 `profile_score` 取前 20 送判定模型；合并去重后截断至 `config.memory_anchors_recall_max_facts()`

**验收**

- [ ] 「用户配置校验」不命中隐式自我锚点；「我准备从示例区去看示例地标」命中且 `matched_alias="我"`；`anchor_get("用户")` 仍可用
- [ ] 候选 ≤20 送 LLM；核心槽位直带 ≤3；注入 facts ≤ `maxFacts`；LLM 异常/超时返回 `degraded=True` 并回退 `profile_score` 排序
- [ ] 同查询连续 recall 只调用 LLM 一次（LRU 缓存）；`memory_anchors_recall_relevance()` 为 false 时不调用 LLM

**验证**

- 命令：`PYTHONPATH=src .venv/bin/python -m unittest tests.test_anchor_recall tests.test_anchor_tools tests.test_anchors tests.test_anchor_scenario -v`
- 期望：PASS

**依赖 / 规模**：T8、T9、T10 / M

- [ ] 写失败测试：别名触发收紧、核心直带、超时降级、候选上限与缓存
- [ ] 运行测试确认失败
- [ ] 实现 `resolve_anchors(recall=True)`、`select_relevant_facts` 与缓存
- [ ] 修改 `recall_anchors` 与 `server_memory.py` 调用
- [ ] 运行验证命令确认通过
- [ ] 提交

## T12 历史 fact 与实体回填脚本

**文件**

- 新建：`scripts/backfill_memory_facts.py`
- 测试：新建 `tests/test_fact_backfill.py`

**接口**

- 产出：`run(db_path: str, *, dry_run: bool = True, reclassify: bool = False, extract: bool = False, merge_entities: bool = False, anchor: str = "", limit: int = 200, batch: int = 10, classify_batch: int = 40, concurrency: int = 1, force: bool = False) -> dict`
- CLI：`PYTHONPATH=src .venv/bin/python scripts/backfill_memory_facts.py --db <path> [--dry-run] [--reclassify] [--extract] [--merge-entities] [--anchor NAME] [--limit N] [--batch N] [--classify-batch N] [--concurrency 1|2] [--force]`
  - `--reclassify`：读取活跃 fact 边（`valid_to IS NULL`），`--anchor` 指定时按 `entities.canonical_entity_id` 过滤 from_id 为对应锚点实体；跳过 `category != 'other' OR slot != ''`（非 force）；按 `classify_batch` 调 `prompt_loader.prompt("fact_classify", facts_text=...)` 分类并写四列，id 不在本批的项丢弃，未知枚举值归一
  - `--extract`：读取 active `memory_nodes` 的 `json_extract(metadata,'$.fact')` 原文（不含 `context`），跳过空正文与「存在 active fact 以该 memory 为 evidence」的记忆（`--force` 不跳过）；按 `batch` 调 `entities.extract_batch`，再 `store_batch` + `store_facts`；`--limit` 计记忆条数
  - `--merge-entities`：对活跃实体运行 `entity_merge`：精确别名冲突直接合并；语义候选高置信自动合并、低置信写 `entity_merges(decision='candidate')`；`--limit` 计候选实体数，`--force` 跳过已判候选
  - 写模式前 `VACUUM INTO <db stem>.pre-fact-backfill-<YYYYMMDDHHMMSS>.sqlite`；`--dry-run` 只读并输出估算 JSON（含各模式 eligible 数与 `estimated_llm_calls`）
- 返回摘要键：`dry_run`、`backup`、`reclassify{examined,classified,skipped,failed,llm_calls}`、`extract{eligible,processed,skipped,failed,limit_reached,remaining}`、`entity_merges{examined,merged,candidates,skipped}`、`facts{inserted,updated,duplicate}`

**验收**

- [ ] `--dry-run` 零写入、不生成备份，输出可解析 JSON 摘要
- [ ] `--reclassify --anchor 用户 --limit 400` 对临时库只处理该锚点 fact 并写四列；mock `llm_client.achat` 断言提示词为 `fact_classify` 且非法 id 被丢弃；二次运行 `classified=0`；备份存在且 `PRAGMA quick_check` 为 `ok`
- [ ] `--extract --limit 2` 只处理 2 条；mock `extract_batch` 断言输入来自 `metadata.fact` 不含 `context`；`--merge-entities` dry-run 列出候选且零写入

**验证**

- 命令：`PYTHONPATH=src .venv/bin/python -m unittest tests.test_fact_backfill -v`
- 期望：PASS

**依赖 / 规模**：T1、T3b、T5、T6 / M

- [ ] 写失败测试：临时 v6 库构造节点、fact 边、重复实体，分别验证三模式 dry-run、备份、limit、幂等
- [ ] 运行测试确认失败
- [ ] 实现 `scripts/backfill_memory_facts.py`
- [ ] 运行验证命令确认通过；`ruff check`、`ruff format` 通过
- [ ] 提交

## T13 生产回填执行与数据订正（需用户批准）

**文件**

- 无代码修改；证据写入：`/Users/demo-user/Documents/demo-workspace/projects/agent-gateway/.agent/plans/archive/2026-12-17-memory-fact-iteration/evidence/prod-fact-backfill.md`

**接口**

- 消费：`scripts/backfill_memory_facts.py --db /Users/demo-user/.config/utility/memory_graph.sqlite`
- 消费：MCP `anchor_get`、`recall` 验证结果

**验收**

- [ ] 执行前只读 dry-run 摘要与用户批准记录写入证据文件
- [ ] 写入前备份存在；`--reclassify --anchor 用户 --limit 400` 后「用户」锚点 384 条 facts 四列分类合理（居住地为 `profile/residence`，「最终推荐」为 `task_meta/other`，「不占 200 自动锚点名额」等归 `other`，否定事实 `negative`）
- [ ] 用户批准后分批扩到全部 18134 条（`--reclassify --limit 2000` 逐批直到剩余为 0）；`--merge-entities` 先 dry-run 报告再获批执行；`--extract --limit 200` 试跑抽样（含 `context` 记忆 `0a50dbc1...` 不新增错误拥有事实）

**验证**

- 命令：`PYTHONPATH=src .venv/bin/python scripts/backfill_memory_facts.py --db /Users/demo-user/.config/utility/memory_graph.sqlite --dry-run --reclassify --anchor 用户 --limit 400`
- 期望：输出 JSON 摘要；随后按用户批准执行写模式并记录备份路径与校验结果

**依赖 / 规模**：T12 / M

- [ ] 确认运行中的 MCP 已部署含 T2/T4/T8/T11 的新版本（未部署则先按现有流程打包重启）
- [ ] 运行 dry-run 并把摘要给用户确认
- [ ] 获批准后执行 `--reclassify --anchor 用户 --limit 400` 并验收 384 条分类
- [ ] 向用户展示试跑结果并请求扩量批准，分批执行全量分类（每批记录摘要与备份）
- [ ] 运行 `--merge-entities --dry-run`，获批准后执行并验收实体归并
- [ ] 运行 `--extract --dry-run --limit 200`，获批准后试跑抽样验收
- [ ] 通过 MCP `anchor_get("我")` 与 recall 验证并写入证据
- [ ] 回滚命令写入证据：停 MCP 后将库移入废纸篓并用最近备份覆盖

## T14 文档、场景测试与全量验收

**文件**

- 修改：`../utility/.claude/docs/architecture/memory-brain.md` §v5 记忆锚点（升 v6 并补实体合并、四列、回填脚本）
- 修改：`../utility/.claude/CLAUDE.md` 记忆神经网小节
- 测试：修改 `tests/test_anchor_scenario.py`；新建 `tests/test_anchor_evolution.py`

**接口**

- 消费：T1-T12 的函数与提示词
- 产出：场景回归用例覆盖 v5→v6 迁移、context 不入抽取、实体归并审计、`residence` 取代与 `purchased`/`偏好` 多值并存、画像过滤排序、相关性筛选与降级

**验收**

- [ ] 全量 `unittest` 通过；`ruff check` 与 `ruff format --check` 通过；`agent-gateway --export-contracts` 后无 diff；utility `env.json` 与 5 组提示词副本 `cmp` 一致
- [ ] 临时 HOME 隔离环境跑通端到端场景并写证据 `/Users/demo-user/Documents/demo-workspace/projects/agent-gateway/.agent/plans/archive/2026-12-17-memory-fact-iteration/evidence/l3-scenario.md`
- [ ] utility 仓无 Swift 配置改动，`git status` 仅含计划列出的文档与契约文件

**验证**

- 命令：`PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -t .`
- 期望：全部 PASS；记录用例总数到 `.agent/status.md`

**依赖 / 规模**：T7、T11、T12 / M

- [ ] 写场景测试并确认在对应实现前失败
- [ ] 更新 utility 架构文档与 `CLAUDE.md` 锚点不变量
- [ ] 在隔离 HOME 运行场景验收并写证据
- [ ] 运行全量验证并更新 `.agent/status.md` 与 `.agent/decisions.md`
- [ ] 提交（需用户确认）
