# 记忆锚点任务清单

- [x] T1 v5 schema、锚点表与别名迁移（依赖：无，规模：M）
- [x] T2 锚点核心模块、隐式锚点与自动晋升（依赖：T1，规模：L）
- [x] T3 别名精确/向量模糊解析、锚点画像与字符预算（依赖：T2，规模：L）
- [x] T4 写入链路接入与实体抽取提示词同步（依赖：T2，规模：M）
- [x] T5 `anchor_get`/`anchor_list` 工具与 recall 自动注入（依赖：T2、T3，规模：L）
- [x] T6 回填脚本与隔离场景端到端验收（依赖：T2、T3，规模：M）
- [x] T7 文档、契约与全量验证（依赖：T4、T5、T6，规模：M）

## 检查点 A（T1-T3）

- [x] 迁移与锚点核心测试全部通过
- [x] ruff check/format 通过
- [x] 临时 HOME v4 库升级后 `PRAGMA user_version=5`、存在 `pre-v5-*.sqlite`、单一隐式自我锚点（规范名 `用户`、别名含 `我`）存在

## 检查点 B（T4-T6）

- [x] 全量 unittest 通过
- [x] 场景测试返回「我」「DemoDistrict」锚点画像，模糊匹配按 0.55 门槛生效
- [x] 回填脚本 dry-run 无写入

## 检查点 C（T7）

- [x] contracts 导出差异仅含预期 env 键
- [x] utility `Sources/Gateway/env.json` 与 gateway 一致
- [x] utility `bash scripts/run-tests.sh`、`swift build`、l10n 双检查通过

## T1 v5 schema、锚点表与别名迁移

**文件**

- 修改：`src/agent_gateway/services/memory/store.py:26`（SCHEMA_VERSION）
- 修改：`src/agent_gateway/services/memory/store.py:39-200`（SCHEMA 新增表与索引）
- 修改：`src/agent_gateway/services/memory/store.py:328-409`（备份、迁移、connect）
- 新建：`tests/test_anchors_migration.py`

**接口**

- 产出：`anchors` 表列 `entity_id TEXT PRIMARY KEY, kind TEXT NOT NULL DEFAULT '', scope TEXT NOT NULL DEFAULT '', priority INTEGER NOT NULL DEFAULT 5, status TEXT NOT NULL DEFAULT 'active', protected INTEGER NOT NULL DEFAULT 0, implicit INTEGER NOT NULL DEFAULT 0, use_count INTEGER NOT NULL DEFAULT 0, last_used_at TEXT, embedding BLOB, embedding_model TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, metadata TEXT`
- 产出：`entity_aliases` 表主键 `(alias_key TEXT, scope TEXT)`，列 `entity_id TEXT NOT NULL, alias TEXT NOT NULL, created_at TEXT NOT NULL`，索引 `idx_aliases_entity`
- 产出：`store.backfill_aliases_v5(connection, now: str | None = None) -> int`，从 `entities.name` 与 `entities.aliases` JSON 归一化后 `INSERT OR IGNORE`，冲突保留已有行
- 产出：`store._backup_before_upgrade_v5(connection, path: str, version: int) -> None`，`version < 5` 时生成 `memory_graph.pre-v5-<YYYYMMDDHHMMSS>.sqlite`，同一天已有备份则跳过

**验收**

- [x] 空库连接后 `PRAGMA user_version=5`，`sqlite_master` 含 `anchors`、`entity_aliases` 与索引，`anchors` 包含 `implicit`、`embedding`、`embedding_model` 列
- [x] v4 库连接前生成 `pre-v5-*.sqlite`，原有 `entities`、`memory_edges` 行数不变，`entity_aliases` 覆盖所有非空名称与 aliases
- [x] 重复连接不重复备份、不重复插入别名，别名归一化复用 `entities.normalize`

**验证**

- 命令：`PYTHONPATH=src .venv/bin/python -m unittest tests.test_anchors_migration -v`
- 期望：`OK`，测试覆盖首次运行、v4 升级、幂等、损坏别名 JSON 跳过

**依赖 / 规模**：无 / M

- [x] 写失败测试：新建 v4 库（`PRAGMA user_version=4` + 旧表 + entities 行），调用 `store.connect` 断言备份文件存在、`user_version=5`、别名表行数
- [x] 运行测试确认失败
- [x] 在 `SCHEMA` 增加两张表与索引，`SCHEMA_VERSION = 5`
- [x] 实现 `backfill_aliases_v5` 与 v5 备份并在 `connect` 中调用
- [x] 运行验证命令确认通过
- [x] 运行 `ruff check src tests scripts` 与 `ruff format --check src tests scripts`

## T2 锚点核心模块、隐式锚点与自动晋升

**文件**

- 新建：`src/agent_gateway/services/memory/anchors.py`
- 修改：`src/agent_gateway/services/memory/entities.py:79-117,153-170`（写入别名）
- 修改：`src/agent_gateway/core/config.py:42-98`（`_YAML_FALLBACKS` 与读取函数）
- 新建：`tests/test_anchors.py`

**接口**

- 产出：`anchors.normalize_alias(text: str) -> str`
- 产出：`anchors.IMPLICIT_SELF_NAME = "用户"`、`anchors.IMPLICIT_SELF_ALIASES = ("我", "用户", "自己", "me", "i", "user")`
- 产出：`anchors.canonical_entity_id(name: str) -> str`，当 `normalize_alias(name)` 属于 `IMPLICIT_SELF_ALIASES` 时返回 `entities.entity_id("用户")`，否则返回 `entities.entity_id(name)`；`anchors.is_self_alias(name: str) -> bool`
- 产出：`anchors.ensure_default_anchors(user_id: str, *, db_path: str | None = None, now: str | None = None) -> str`，幂等创建单一隐式自我锚点并返回规范实体 ID `entities.entity_id("用户")`：`entities.name='用户'`，`kind='person', scope=user_id, priority=10, protected=1, implicit=1`，别名 `["我","用户","自己","me","i","user"]` 写入 `entity_aliases(scope=user_id)`，其中「我」代表用户口吻、「用户」代表 Agent 口吻；不受自动晋升上限裁剪且不会被标 `inactive`
- 产出：`anchors.promote_entity(entity_id: str, *, explicit: bool = False, kind: str = "", scope: str = "", priority: int = 5, db_path: str | None = None, now: str | None = None) -> bool`
- 产出：`anchors.auto_promote(entity_ids: list[str] | None = None, *, db_path: str | None = None, now: str | None = None) -> dict`，返回 `{"promoted": int, "demoted": int, "examined": int, "active": int}`；`active` 只统计非隐式活跃锚点，上限 `memory_anchors_auto_max()`
- 产出：`anchors.merge_anchors(source_entity_id: str, target_entity_id: str, *, db_path: str | None = None) -> dict`，返回 `{"mentions": int, "edges": int, "aliases": int}`
- 配置读取函数共 11 个：`memory_anchors_enabled() -> bool`（true）、`memory_anchors_auto_promote() -> bool`（true）、`memory_anchors_min_mentions() -> int`（3）、`memory_anchors_min_fact_degree() -> int`（2）、`memory_anchors_min_importance() -> int`（7）、`memory_anchors_auto_max() -> int`（200）、`memory_anchors_fuzzy_match() -> bool`（true）、`memory_anchors_fuzzy_floor() -> float`（0.55）、`memory_anchors_recall_max_anchors() -> int`（3）、`memory_anchors_recall_max_related() -> int`（3）、`memory_anchors_recall_max_chars() -> int`（2000）
- 对应 env：`MEMORY_ANCHORS_ENABLED`、`MEMORY_ANCHORS_AUTO_PROMOTE`、`MEMORY_ANCHORS_MIN_MENTIONS`、`MEMORY_ANCHORS_MIN_FACT_DEGREE`、`MEMORY_ANCHORS_MIN_IMPORTANCE`、`MEMORY_ANCHORS_AUTO_MAX`、`MEMORY_ANCHORS_FUZZY_MATCH`、`MEMORY_ANCHORS_FUZZY_FLOOR`、`MEMORY_ANCHORS_RECALL_MAX_ANCHORS`、`MEMORY_ANCHORS_RECALL_MAX_RELATED`、`MEMORY_ANCHORS_RECALL_MAX_CHARS`
- 对应 YAML 路径：`memory.anchors.enabled/autoPromote/minMentions/minFactDegree/minImportance/autoMax/fuzzyMatch/fuzzyFloor/recall.maxAnchors/recall.maxRelated/recall.maxChars`
- 修改：`entities.upsert_entities` 与 `entities._ensure_entity` 先经 `canonical_entity_id(name)` 归一实体 ID（「我」与「用户」写入同一实体），再 `INSERT OR IGNORE INTO entity_aliases` 同时登记原始名称与给定 aliases；保持返回类型不变

**验收**

- [x] `ensure_default_anchors` 幂等创建单一隐式自我锚点（规范名 `用户`、`implicit=1`、`protected=1`），`我` 与 `用户` 别名均解析到同一 `entity_id`，重复调用不新增行
- [x] 写入主体为「我」与「用户」的事实/实体时落同一实体与同一锚点，不产生两个并行锚点或重复 fact 边
- [x] 自动晋升满足「提及 ≥3 且（活跃 fact 度 ≥2 或最高 importance ≥7）」才进入；超过 200 个时最低分非保护非隐式锚点标 `inactive`，隐式锚点不被裁剪；`merge_anchors` 单事务合并 mentions/edges/aliases 与证据

**验证**

- 命令：`PYTHONPATH=src .venv/bin/python -m unittest tests.test_anchors -v`
- 期望：`OK`，覆盖隐式锚点幂等、我/用户归一、晋升边界、上限裁剪、合并冲突、别名幂等、11 个配置默认值

**依赖 / 规模**：T1 / L

- [x] 写失败测试：默认隐式锚点创建与重复调用、我/用户实体 ID 归一、构造实体/mentions/fact 边断言阈值与上限行为
- [x] 运行测试确认失败
- [x] 实现 `anchors.py` 常量、别名、隐式锚点、归一函数、晋升与合并
- [x] 在 `entities.py` 接入归一与别名写入，在 `config.py` 增加 11 个读取函数与 YAML 映射
- [x] 运行验证命令确认通过
- [x] 运行 ruff check/format

## T3 别名精确/向量模糊解析、锚点画像与字符预算

**文件**

- 修改：`src/agent_gateway/services/memory/anchors.py`
- 修改：`src/agent_gateway/services/memory/anchors.py`（新增 `refresh_anchor_embedding` / `backfill_anchor_embeddings`）
- 新建：`tests/test_anchors.py`（追加 `ResolutionTests`、`FuzzyTests`、`ProfileTests`、`BudgetTests`）
- 新建：`tests/test_anchor_embedding.py`

**接口**

- 产出：`anchors.refresh_anchor_embedding(entity_id: str, *, db_path: str | None = None, now: str | None = None) -> bool`，用 `server_embed.embed_texts([name + " " + 全部别名])` 取第一条向量，以 `<f4` 序列化为 `BLOB` 写入 `anchors.embedding`，并写 `embedding_model = server_embed.EMBEDDER_MODEL`；embedder 不可用返回 `False` 且不写脏数据
- 产出：`anchors.backfill_anchor_embeddings(*, force: bool = False, limit: int = 0, db_path: str | None = None) -> dict`，对待处理活跃锚点分批（100/批）计算；`force=True` 或 `embedding_model != server_embed.EMBEDDER_MODEL` 时重算；返回 `{"updated": int, "skipped": int, "failed": int}`
- 产出：`anchors.resolve_anchors(text: str, *, user_id: str = "", limit: int = 3, fuzzy: bool = True, fuzzy_floor: float = 0.55, db_path: str | None = None) -> list[dict]`，元素 `{"entity_id","name","kind","matched_alias","priority","match_kind","score"}`
- 产出：`anchors.anchor_profile(anchor: str, *, user_id: str = "", max_related: int = 3, touch: bool = False, db_path: str | None = None) -> dict | None`，入参 `anchor` 支持 entity_id、规范名或别名；返回 `{"entity_id","name","kind","priority","facts":[...],"memories":[...],"related":[...]}`，不存在返回 `None`；facts 与 memories **不设数量上限**
- 产出：`anchors.list_anchors(query: str = "", *, limit: int = 20, include_implicit: bool = False, db_path: str | None = None) -> list[dict]`，默认只返回非隐式 active 且实体存在的锚点；`include_implicit=True` 时包含单一隐式自我锚点（规范名 `用户`）；元素含 `entity_id,name,kind,priority,implicit,use_count,last_used_at,fact_count,mention_count`
- 产出：`anchors.recall_anchors(text: str, *, user_id: str = "", limit: int = 3, max_related: int = 3, max_chars: int = 2000, fuzzy: bool = True, fuzzy_floor: float = 0.55, touch: bool = True, db_path: str | None = None) -> tuple[list[dict], int]`，返回裁剪后的画像列表与占用字符数；facts/memories 不设数量上限，只按 `max_chars` 逐条裁剪
- 精确解析规则：别名长度 `<2` 的跳过，例外是隐式自我锚点白名单别名（中文单字「我」）参与子串匹配并解析到规范名 `用户` 的同一锚点；ASCII 别名按词边界匹配，中文按子串；按匹配别名长度降序、priority 降序、use_count 降序、entity_id 升序取前 `limit`；只读 `entity_aliases`（不读 `entities.aliases` 兜底）
- 模糊解析规则：仅在精确命中数 `< limit` 且 `fuzzy=True` 时执行；通过 `server_embed.embed_query(text)` 取查询向量，遍历最多 200 个 `status='active'` 且 `embedding_model == EMBEDDER_MODEL` 的锚点向量，按 float32 余弦相似度过滤 `>= fuzzy_floor` 并按降序补足剩余名额；结果 `match_kind='fuzzy'`；embedder 不可用、向量为空、模型或维度不匹配时跳过并记一次 warning；精确与模糊命中同一实体时只保留精确项
- 向量维护：`promote_entity`、`merge_anchors`、别名新增后调用 `refresh_anchor_embedding`；解析时如发现 `embedding_model != EMBEDDER_MODEL` 不自动重算，交由回填脚本
- 画像规则：facts 只取 `type='fact' AND valid_to IS NULL` 且 `valid_from` 不晚于当前时间，按 supports 降序、contradicts 升序、valid_from 降序，**不截断**；证据 id 取 `metadata.evidence`，过滤 `memory_nodes.status='active'` 后按创建时间降序，**不截断**；related 取当前活跃锚点的出/入 fact 边，最多 `max_related` 条；`touch=True` 时更新 `use_count=use_count+1` 与 `last_used_at`
- 裁剪规则：按锚点顺序保留完整锚点基本信息，再依次放 facts、memories、related；任一锚点不完整时置 `truncated=true` 并停止继续追加；返回字符数按 `json.dumps(..., ensure_ascii=False)` 实际长度计算

**验收**

- [x] 中文子串（含单字「我」）与英文词边界匹配正确，「我」与「用户」命中同一锚点，普通单字别名不命中，scope 优先同用户，精确命中优先于模糊
- [x] 模糊匹配：mock `embed_query` 与固定锚点向量时余弦 ≥0.55 命中、<0.55 不命中；`embedding_model` 不匹配或 embedder 不可用时只返回精确结果且不抛异常
- [x] `anchor_profile` 对 12 条未过期事实与 9 条活跃证据记忆全部返回并保持排序；过期事实、归档证据被过滤；2000 字符预算下输出合法 JSON 且超限时 `truncated=true` 不丢锚点名称

**验证**

- 命令：`PYTHONPATH=src .venv/bin/python -m unittest tests.test_anchors tests.test_anchor_embedding -v`
- 期望：`OK`，覆盖最长别名优先、单字白名单、模糊门槛、模型不匹配、全量事实/证据、预算裁剪、`touch` 写统计

**依赖 / 规模**：T2 / L

- [x] 写失败测试：别名冲突、单字别名、模糊命中/未命中/模型不匹配、12 条事实与 9 条证据全量返回、预算超限、`touch=False` 不写库
- [x] 运行测试确认失败
- [x] 实现向量维护、精确+模糊解析、无数量上限画像与 `recall_anchors` 预算裁剪
- [x] 运行验证命令确认通过
- [x] 运行 ruff check/format

## T4 写入链路接入与实体抽取提示词同步

**文件**

- 修改：`src/agent_gateway/services/mcp/server_memory.py:807-835`（`_persist_semantics` 后触发隐式锚点与自动晋升）
- 修改：`src/agent_gateway/prompts/en/entity_extract.md`
- 修改：`src/agent_gateway/prompts/zh-Hans/entity_extract.md`
- 修改：`../utility/Sources/Gateway/prompts/en/entity_extract.md`
- 修改：`../utility/Sources/Gateway/prompts/zh-Hans/entity_extract.md`
- 新建：`tests/test_anchor_write.py`

**接口**

- 在 `_persist_semantics` 中先调用 `memory_anchors.ensure_default_anchors(DEFAULT_USER_ID)`，再收集 `entities[*].name` 与 `facts[*].subject/object` 经 `memory_anchors.canonical_entity_id(name)` 归一后的实体 ID（「我」「用户」归一到同一自我锚点），去重后调用 `await asyncio.to_thread(memory_anchors.auto_promote, ids)`；仅当 `config.memory_anchors_enabled()` 与 `config.memory_anchors_auto_promote()` 为真时执行；异常捕获记 `logger.warning("[anchors] auto promote failed: ...")`
- 提示词正文明确：实体名用规范全称；别名列出简称/英文名；稳定个人事实（常住地、偏好、所属项目、设备等）必须输出为 `subject/predicate/object`；一次性行程与临时状态不得写成长期属性；谓词用简短英文 snake_case 或原文稳定谓词，对象为具体实体名

**验收**

- [x] 调 `_persist_semantics` 后满足阈值的实体进入 `anchors`，不满足的不进入，单一隐式自我锚点存在；entities 或 facts 中写作「我」与「用户」的条目归一到同一实体 ID
- [x] 抽取结果非法、LLM 失败或锚点晋升抛异常时记忆写入成功且日志有 warning
- [x] gateway 与 utility 两份提示词副本四文件逐字节一致，英文/中文语义一致

**验证**

- 命令：`PYTHONPATH=src .venv/bin/python -m unittest tests.test_anchor_write -v`；`diff -q src/agent_gateway/prompts/en/entity_extract.md ../utility/Sources/Gateway/prompts/en/entity_extract.md`；`diff -q src/agent_gateway/prompts/zh-Hans/entity_extract.md ../utility/Sources/Gateway/prompts/zh-Hans/entity_extract.md`
- 期望：测试 `OK`；两次 `diff` 无输出

**依赖 / 规模**：T2 / M

- [x] 写失败测试：mock `store_batch`/`store_facts` 与 `auto_promote`，断言调用实体集合、单一隐式自我锚点、我/用户归一与异常降级
- [x] 运行测试确认失败
- [x] 实现 `_persist_semantics` 调用与提示词修改，复制同步 utility 副本
- [x] 运行验证命令确认通过
- [x] 运行 ruff check/format

## T5 `anchor_get`/`anchor_list` 工具与 recall 自动注入

**文件**

- 修改：`src/agent_gateway/services/mcp/server_memory.py:1331-1467`（`_handle_recall` 注入）及文件末尾注册新 handler
- 修改：`src/agent_gateway/services/mcp/server_tool_schema.py:223-242` 及 `build_tools()` 列表
- 修改：`src/agent_gateway/services/mcp/server_tools.py:36-...`（`register_tools` 末尾增加两个工具）
- 修改：`src/agent_gateway/core/tool_text.py:13-...`（参数描述）
- 修改：`tests/test_mcp_tool_schema_parity.py`
- 修改：`tests/test_mcp_tool_dispatch.py`（若 `MINIMAL_ARGS` 需补项）
- 新建：`tests/test_anchor_recall.py`
- 新建：`tests/test_anchor_tools.py`

**接口**

- 新 MCP 工具 `anchor_get(anchor: str)`：返回 `{"ok": true, "anchor": {...完整 profile...}}` 或 `{"ok": false, "error_code": "anchor_not_found"}`；**无事实/证据数量参数，返回全量 facts 与 memories**，related 使用 `memory_anchors_recall_max_related()`
- 新 MCP 工具 `anchor_list(query: str = "", limit: int = 20, include_implicit: bool = False)`：返回 `{"anchors": [...], "count": int}`；`limit` clip 至 `1..100`，`query` 按名称/别名子串过滤，默认不含隐式锚点
- `recall` 返回 payload 新增 `"anchors": list[dict]`、`"anchors_truncated": bool`；`_handle_recall` 在 `out = await asyncio.to_thread(_run)` 后执行：
  - 调用 `memory_anchors.ensure_default_anchors(DEFAULT_USER_ID)`（失败仅 warning）
  - `anchor_budget = min(config.memory_anchors_recall_max_chars(), max_chars // 4) if max_chars > 0 else config.memory_anchors_recall_max_chars()`；预算 `<64` 时跳注入
  - 调 `memory_anchors.recall_anchors(text, user_id=DEFAULT_USER_ID, limit=config.memory_anchors_recall_max_anchors(), max_related=config.memory_anchors_recall_max_related(), max_chars=anchor_budget, fuzzy=config.memory_anchors_fuzzy_match(), fuzzy_floor=config.memory_anchors_fuzzy_floor(), touch=not memory_neuron_eval_freeze())`
  - 用实际锚点段 JSON 字符数从 `max_chars` 扣除后再调用 `_bound_catch_up_results`，确保 `max_chars > 0` 时剩余预算为 `max_chars - anchor_chars`
  - 锚点解析异常只记 warning，`anchors` 返回空列表
- `TOOL_DESCRIPTIONS` 增加 `anchor_get`、`anchor_list` 英文描述；`recall` 描述补充 `anchors` 段说明；`tool_text.PARAM_DESCRIPTIONS` 增加 `param.anchor`、`param.anchor_limit`、`param.anchor_query`、`param.anchor_include_implicit`
- `server_tools.register_tools` 注册同名函数，参数使用 `Annotated[str, Field(description=param_text(...))]`，默认值与 schema 同源常量

**验收**

- [x] `anchor_get` 支持 entity_id/名称/别名查询，未命中返回 `anchor_not_found`，12 条事实与 9 条证据记忆全部返回；`anchor_list` 返回按 priority、use_count、name 排序的活跃锚点，默认不含隐式锚点、`include_implicit=True` 时包含唯一自我锚点（规范名 `用户`）
- [x] recall 在场景「我住在DemoDistrict，查DemoPeakA雾凇」返回 `anchors` 含同一自我锚点（`name='用户'`, `matched_alias='我'`）与「DemoDistrict」画像，`max_chars=24000` 时锚点段 ≤2000 字符，普通结果仍保留
- [x] 工具 schema 与 `register_tools` 一致，parity 与 dispatch 测试通过；pipeline 异常时 recall 仍返回正常结果且 `anchors=[]`

**验证**

- 命令：`PYTHONPATH=src .venv/bin/python -m unittest tests.test_anchor_recall tests.test_anchor_tools tests.test_mcp_tool_schema_parity tests.test_mcp_tool_dispatch -v`
- 期望：`OK`，无 schema 差异

**依赖 / 规模**：T2、T3 / L

- [x] 写失败测试：工具 schema/全量事实返回/隐式锚点过滤/未命中；recall payload 含锚点、字符预算、异常降级、预算不被锚点挤空
- [x] 运行测试确认失败
- [x] 实现 handler、工具 schema 与 `register_tools` 函数、recall 注入与预算扣除
- [x] 运行验证命令确认通过
- [x] 运行 ruff check/format

## T6 回填脚本与隔离场景端到端验收

**文件**

- 新建：`scripts/backfill_memory_anchors.py`
- 新建：`tests/test_anchor_scenario.py`

**接口**

- CLI：`python scripts/backfill_memory_anchors.py --db <path> [--dry-run] [--limit N] [--batch 500] [--user-id <id>] [--embeddings-only] [--force]`
- 输出 JSON 摘要：`{"aliases_added": int, "entities_scanned": int, "promoted": int, "demoted": int, "embeddings_updated": int, "embeddings_failed": int, "default_anchor": str, "merged_self_entities": int, "dry_run": bool}`
- 行为：dry-run 只读数据库，用与 `auto_promote` 相同 SQL 计算候选与计数但不写入、不计算向量；真实运行先 `VACUUM INTO memory_graph.pre-anchor-backfill-<stamp>.sqlite`，再 `ensure_default_anchors`、检测历史同时存在的「我」「用户」实体并用 `merge_anchors` 合并到规范实体 `用户`、补齐别名、按 metrics 排序分批晋升，不超过 `autoMax`，最后对活跃锚点调用 `backfill_anchor_embeddings`；`--embeddings-only` 只做向量回填
- 场景测试不依赖真实 LLM：直接写入 `entities`/`entity_mentions`/`memory_edges`/`memory_nodes` 模拟「我住在DemoDistrict」「DemoDistrict到DemoPeakA路线」记忆与事实，调用晋升、解析、`recall_anchors` 或 `_handle_recall`（mock 检索 pipeline），断言返回锚点画像包含单一自我锚点与「DemoDistrict」的事实与证据记忆；另写入一条主语为「用户」的事实断言与「我」归并到同一实体、不产生重复边；用 mock 向量覆盖一个模糊匹配用例

**验收**

- [x] 临时库 dry-run 前后行数不变且摘要计数与非 dry-run 一致
- [x] 重复真实运行幂等：不重复别名、不重复晋升、不超出 `autoMax`，历史「我」「用户」实体合并后 `merged_self_entities` 只计一次，仅缺失或模型变化时重算向量
- [x] 场景测试输出含 `anchors`，其中唯一自我锚点（`name='用户', matched_alias='我'`）有 `location=DemoDistrict` 或等价事实，「DemoDistrict」证据记忆包含出发信息，模糊用例命中 `match_kind='fuzzy'`

**验证**

- 命令：`PYTHONPATH=src .venv/bin/python -m unittest tests.test_anchor_scenario -v`；`PYTHONPATH=src .venv/bin/python scripts/backfill_memory_anchors.py --db /tmp/anchor-demo.sqlite --dry-run`
- 期望：测试 `OK`；dry-run 输出 JSON 且退出码 0

**依赖 / 规模**：T2、T3 / M

- [x] 写失败测试：构造隔离临时库，断言晋升、向量回填与场景 recall 输出
- [x] 运行测试确认失败
- [x] 实现回填脚本与场景测试
- [x] 运行验证命令确认通过
- [x] 运行 ruff check/format

## T7 文档、契约与全量验证

**文件**

- 修改：`README.md`、`README.zh.md`
- 修改：`CLAUDE.md`
- 修改：`contracts/env.json`（由导出生成）
- 修改：`../utility/Sources/Gateway/env.json`
- 修改：`../utility/.claude/docs/architecture/memory-brain.md`
- 修改：`../utility/.claude/CLAUDE.md`

**接口**

- 文档记录：`memory.anchors.*` 11 个配置键（`enabled`、`autoPromote`、`minMentions`、`minFactDegree`、`minImportance`、`autoMax`、`fuzzyMatch`、`fuzzyFloor`、`recall.maxAnchors`、`recall.maxRelated`、`recall.maxChars`）与对应 `MEMORY_ANCHORS_*` env、`anchor_get`/`anchor_list` 两个 MCP 工具、recall `anchors` 字段与预算、v5 表、默认隐式自我锚点（规范名 `用户`，别名含 `我`）、精确+模糊解析、回填脚本命令与备份路径
- 契约：执行 `PYTHONPATH=src .venv/bin/agent-gateway --export-contracts` 生成 `contracts/env.json`，将其复制到 `../utility/Sources/Gateway/env.json`（`cp` 后 `diff -q` 校验）
- utility 文档补充锚点数据流与不变量：v5 表、单一隐式自我锚点、别名顺序、自动晋升阈值、向量门槛与模型一致性、画像无数量上限只受字符预算、回填脚本，但不新增 `default-config.yaml`/Swift 配置键

**验收**

- [x] gateway 双语 README、CLAUDE 与 utility 两份文档均描述锚点设计且无矛盾
- [x] `contracts/env.json` 含全部 11 个 `MEMORY_ANCHORS_*` 且与 utility 副本逐字节一致
- [x] 全量测试、ruff、`agent-gateway --check`、utility `run-tests.sh` 与 `swift build` 通过

**验证**

- 命令：`PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -t .`；`ruff check src tests scripts`；`ruff format --check src tests scripts`；`PYTHONPATH=src .venv/bin/agent-gateway --check`；`diff -q contracts/env.json ../utility/Sources/Gateway/env.json`
- 期望：测试全部 `OK`、ruff 无输出、`--check` 通过、diff 无输出；utility 仓运行 `bash scripts/run-tests.sh` 与 `swift build` 成功

**依赖 / 规模**：T4、T5、T6 / M

- [x] 更新 gateway README 双语配置表与工具说明、CLAUDE 不变量
- [x] 运行 `--export-contracts` 并同步 utility `Sources/Gateway/env.json`
- [x] 更新 utility memory-brain 文档与 `.claude/CLAUDE.md`
- [x] 运行 gateway 测试、ruff、自检
- [x] 运行 utility `run-tests.sh`、`swift build`、l10n 双检查
