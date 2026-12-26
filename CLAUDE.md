# agent-gateway

自包含的 AI 能力层：MCP 记忆、LLM 网关、token 代理、项目图与桌面自动化服务。Utility 是客户端之一，不是运行前提。

形态：library　技术栈：Python / 无框架　运行期：Python ≥3.12

## 开始任何任务前

1. 缺少 `.agent/profile.yaml` 时先加载 `init`，不得直接选技术栈或写代码。
2. 读一次 `.agent/status.md` 的当前目标与阻塞；有活动计划时读 `.agent/plans/` 对应文件，未排期事项读 `.agent/backlog.md`；不要遍历 `.agent/`。
3. 按下方加载策略取用本次任务命中的内容，未命中的不读。
4. 做技术选型、升级、引入新依赖或新增技能前，读 `.agent/research.md` 的对应结论与来源；依赖升级另读 `.agent/upgrades.md`。

## 常驻约束

<!-- core:start -->
1. **单一事实源**：目标与进度摘要只写 `.agent/status.md`，执行细节只写当前计划，未排期事项只写 `.agent/backlog.md`，决策只写 `.agent/decisions.md`；其他文档引用不复制。
2. **事实优先**：代码、测试、构建输出与运行日志高于记忆；结论附命令输出或文件路径。
3. **授权边界**：提交、推送、发布、删除、产生费用或外发数据前必须取得用户确认。
4. **决策分级**：目标/范围/预算由用户定；技术选型与实现细节由 agent 决定并记入决策日志；只在不可逆、产生费用、隐私合规、目标冲突时暂停。
5. **凭据与私人信息不入库**：密钥只从 `agent-gateway.yaml` 读取，不进入源码、日志与提交记录；真实私人信息不得进入源码、日志与提交记录。
6. **删除可恢复**：删除文件或数据优先移到废纸篓。
7. **仓边界**：本仓只做能力层。服务端与 Agent 循环在 workspace 仓（Node/TS），禁止把服务端或移动端代码加入本仓。
8. **配置唯一来源**：`agent-gateway.yaml`（`server.proxy.clientAccel/clientText` 的 `replaceDefaults`/`replace_defaults` 均映射为 `replace_defaults`）；env 只做覆盖；任何服务都必须能在没有宿主注入时独立启动。
9. **跨仓契约用文件**：消费方读 `contracts/*.json`，不扫描源码。
10. **变更后沉淀**：修复、发布、重构或用户纠正后运行 `learn`，无新事实不记录。
11. **周期体检**：报告过期或增删 agent 资产前运行 `steward`，不触碰业务代码。
12. **先隔离再 E2E**：集成与端到端验证前用 `sandbox` 建一次性环境，禁用生产凭据与数据。
13. **用户纠正优先**：记忆、规则与用户当次修正冲突时停止确认，旧条目标记 superseded。
14. **自动化输入完整性**：LLM、质量门、分组、矛盾、合并与评估的输入必须用原始正文，禁止用 `title`、`snippet`、摘要切片等展示字段；截断必须命名预算并标 `truncated`/`degraded`。
15. **架构升级一次到位**：架构与逻辑升级不保留旧实现、不做降级兼容、不加开关或配置项，直接升级并移除旧路径。
<!-- core:end -->

## 架构边界

- 依赖方向 `core/ ← services/* ← services/mcp/`：禁止 `core` import `services`，禁止领域服务 import `services.mcp`（AST 测试 `tests/test_architecture.py` 守卫）
- 类型边界统一走 `core/types.py` 的 `JsonValue`、`BoundaryError` 与 `require_*`/`optional_object`：配置、REST/MCP、快照与 mesh/proxy 入参不得保留未解释的 `cast(Any)` 或 `type: ignore`；`parse_json_object` 返回 `dict[str, JsonValue]` 并在解析失败或形状非法时回退 `{}`；`config_loader` 将 YAML 日期/时间转 ISO 字符串，非有限数、循环 alias、非字符串 key 抛 `BoundaryError`；mypy `strict` 覆盖 `src`/`tests`/`scripts`，仅 `yaml`/`mem0`/`jieba`/`onnxruntime` 设第三方局部 overrides，脚本本地导入统一 `scripts.*`
- 配置读取唯一入口是 `core.config.raw`，禁止服务层直接调用 `config_loader`；P8 起 `QDRANT_PATH`、`QDRANT_URL`、`QDRANT_API_KEY`、`FASTEMBED_CACHE_PATH`、`EMBEDDER_MODEL`、`EMBEDDER_IDLE_UNLOAD_SECONDS`、`MCP_SYNONYMS`、`MCP_TOOL_DEFAULTS` 与全部 `MODEL_PROXY_*` 统一经 `core.config` accessor 按 env→yaml→default 解析（默认 `<GATEWAY_HOME>/data/qdrant`、`<GATEWAY_CACHE>/fastembed`），`core.settings` 不因缺少 env 抛错，`cli/env_builder.py` 共用同一入口；模型规格在 `core.models`，运行态单例在 `core.runtime_state`，嵌入器在 `core.embedder`，设置常量在 `core.settings`；检索、搜索与质量默认值集中在 `core/config_defaults.py`，由 `config_schema` 与运行时共用，不各自维护字面量
- 租户上下文在 `core/tenant.py`：frozen `TenantContext`/`RequestContext` 与 `LocalTenantResolver`/`StaticTenantResolver`，root 归一化与路径逃逸拒绝，稳定错误码 `tenant_invalid`；`TenantContext.default_local()` 调用时读取 `GATEWAY_HOME`/`GATEWAY_USER_ID`，env 仅对 local tenant 生效，命名租户从 `<root>/agent-gateway.yaml` 解析
- 配置上下文与重载：`core/config.py` accessor 均支持 `context`，`core/settings.py` 仅保留纯常量与 frozen `StorageLayout`/`MemoryTuning`/`SummarySettings`/`NotesSettings.from_config(context)`；禁止模块级配置/租户/路径快照与配置值默认参数（AST 守卫 `tests/test_config_reload_guard.py`），`config_loader` 按 `(path, mtime_ns, size)` 热重载；嵌入器与查询缓存按 layout 隔离，proxy/quality 配置按 context 解析，usage SQLite 按租户 root 隔离并写 `tenant_id`/`user_id`
- 跨语言/模块复用边界：图解析器共享 `services/graph/parsers/common.py`；数值转换与夹取统一走 `core/numbers.py`，ISO 时间解析统一走 `core/time_utils.py`，LLM 契约常量单一来源 `core/llm_contract.py`；SQLite 备份统一走 `services/memory/backup.py`（先校验源库存在，保留 `once`、冲突后缀与迁移前备份语义）；运维脚本 JSON-RPC 调用统一走 `scripts/_common.py`（纯 JSON/SSE 解析、`isError` 与重试）
- 记忆领域实现在 `services/memory/hot.py`；锚点拆为 `anchor_facts.py`（身份/别名/事实加载）、`anchors.py`（解析/画像/列表）、`anchor_relations.py`（关联画像）、`anchor_recall.py`（召回注入）、`anchor_embeddings.py`（嵌入回填）；摘要拆为 `anchor_summary_{store,generate,refresh}.py`；归档在 `services/memory/archive.py`，图工具在 `services/graph/tools.py`
- 进程角色：`services.edge.server`（外部 MCP/REST/Mesh 入口与租户解析）经 IPC 调用 `services.memory.worker`（记忆/检索/图/锚点/快照/归档/维护）与 `services.scheduler.worker`（租约调度）；`services/memory/runtime.py` 管理租户 Qdrant 冷热层，`services/ipc/` 提供 UDS/HTTP 帧协议与背压；`services/mcp/` 仅保留工具处理器与共享注册表，`services/protocol/`、`services/rest/` 为共享注册表；旧单进程入口 `services/mcp/server.py`、`server_app.py`、`server_rest.py`、`server_rest_api.py` 与脚本 `scripts/server.py`、`scripts/minod.py` 已移除
- 归档物理迁出：归档 pass 始终按“复制到热层同存储的 `<hot>_archive` collection → 校验 payload → 删除热层点”迁出，`GET/POST /api/memories/archive` 支持 `run` 与 `rollback`（无开关、无配置文件键）；`memory_get` 与状态恢复/删除感知归档层，恢复为 active 时带向量搬回热层并校验，`rollback` 将归档点原样搬回热层
- 跨仓契约统一带顶层 `contract_version: 1`（`core/conventions.py` 的 `CONTRACT_VERSION`，`cli/contracts.py` 重导出），`contracts/manifest.json` 按 `env`、`entries`、`graph`、`data`、`prompts`、`conventions`、`config`、`api`、`tools`、`graph-protocol`、`runtime`、`memory`、`proxy`、`quality`、`summarize`、`mesh`、`observability` 固定顺序索引；`--check-contracts` 与 `check_contracts()` 将仓库 `contracts/` 与临时导出逐字节比对，不修改已提交文件；全局协议常量与校验单入口在 `core/conventions.py`（只依赖标准库），错误码注册表导出为 `contracts/conventions.json`；单个契约文件不超过 256KB；契约所有权、17 个契约清单、同步清单与导出/校验门禁见 [docs/contracts.md](docs/contracts.md)
- 配置 schema 在 `core/config_schema.py`（静态登记全部读取键，含 `search.*` 全部键、owner `shared`/`host`/`gateway` 与可写范围、env 映射与默认值；`--check-config-schema` 扫描源码报告未登记键，新增读取点必须同步登记并重导契约）
- API/tool 契约由真实路由规格与 MCP 注册生成：REST/mesh/proxy 路由表常量由 `services/rest/spec.py`（`services/rest/routes.py` 为 edge handler）、`services/mesh/api.py`、`services/proxy/proxy_routes_spec.py` 提供；`contracts/api.json` 与 `contracts/tools.json` 的错误码必须已登记在 conventions；图协议与运行态契约由 `cli/runtime_contracts.py` 构建，`runtime/<service>.json` 字段以 `core/daemon.py` 为准；图索引跳过目录仅保留 `.agent-gateway` 与隐藏目录规则，不保留 `.utility` 等旧宿主目录
- 持久化数据文件清单在 `core/storage.py`（`DATA_FILES`，含 `mesh/`、`summarize_last_run`、`runtime/*.json`、`snapshots/memory` 及 archive 标记），随契约导出为 `contracts/data.json`，宿主据此校验归档覆盖
- 记忆快照实现在 `services/memory/snapshot.py`（manifest `agent-gateway/memory-snapshot/v1`，分片 JSONL + sha256，共享 Qdrant 模式下只导出/恢复当前租户 collection，导入前全量校验 embedder/维度/点数，恢复后触发投影对账，本地模式 staging 后原子替换并把旧目录移入 `.trash`；超时保留分片与游标可续跑（热层目录缺失时按空库续跑，分片含 U+2028/U+2029 仍按行解析；失败快照重导先将旧目标移入 `.trash` 再重建），锁冲突返回 `snapshot_locked`）；快照校验字段清单（`embedder_identity_fields`、`store_ids`、`collection_required_fields`、`shard_required_fields`、`top_shard_required_fields`、`vector_config_kinds`）由 `snapshot.py` 常量导出到 `contracts/memory.json`，宿主预检读取生成常量并在有配置目录时经 `memorySnapshot validate` 做权威校验；`contracts/entries.json` 入口键为 `memorySnapshot`，MCP 端点 `/api/memory/snapshot/export|restore` 与只读 `/api/memory/schedules` 由 `services/rest/spec.py` 登记
- 神经元质心所属向量空间记录在 `memory_graph.sqlite` 的 `network_meta.embedder_tag`（`ModelSpec.identity` = tag:维度[:前缀摘要]）：无 tag 旧库按质心实际维度校验，校验/持久化成功后才写入身份；`build_synapse_candidates` 维度不符直接抛错；换模型先跑 `scripts/memory_centroids.py` 重算并写回新 identity

## 宿主接入契约

- 每个可被宿主拉起的模块必须暴露**同步** `main()`；异步内部逻辑放 `async def serve()`，`main()` 里 `asyncio.run(serve())`。
  宿主按模块名启动：`python -c "import sys; from <module> import main; sys.exit(main())"`，
  **没有脚本路径**，所以返回码要能通过 `sys.exit(main())` 传出去（int 返回值 = 退出码）
- 当前入口：`services.edge.server` / `services.memory.worker` / `services.scheduler.worker` /
  `services.proxy.token_proxy` / `services.summarize.summarize` / `services.graph.indexer` /
  `services.memory.snapshot`
- 宿主随包分发本仓 wheel，首启装进 venv；依赖只从 wheel extras（`proxy,memory,server`）来，不另发 `requirements.txt`；`memory` extra 使用 `mem0ai[nlp]>=2.2,<3.0` 稳定带入 `spacy>=3.7.0`，`requirements.lock` 记录解析后的完整依赖集，`tests/test_packaging_deps.py` 守卫该约束
- 提示词必须留在包内（wheel 里），宿主读的是打包时拷出的副本；新增或修改提示词后，utility 仓 `Sources/Gateway/prompts/` 副本必须同步
- 每个提示词 front-matter 必须声明 `group`（`translation`/`rss`/`memory_summary`/`memory_brain`/`memory_anchor`/`quality`/`other`）；`prompt_catalog.py` 校验基线与 `en` 一致并导出 `contracts/prompts.json`（含 `PROMPT_GROUP_SPECS` 驱动的 `group_metadata` id/order/runtime）；新增/删除提示词或分组须重跑 `agent-gateway --export-contracts`
- `prompt_loader` 进程内缓存模板，宿主保存覆盖文件后调用 `POST /api/prompts/reload` → `clear_cache()`；长驻进程新增提示词消费方必须走 `prompt_loader.prompt()` 以自动受缓存失效覆盖
- `llm.client` 不再发送 `role=system`：`compose_user_prompt` 将 system 与正文折叠为单条 user 消息（`---system_prompts` / `---content` 双包裹），system 为空时保持纯正文；Swift 直连使用同格式
- LLM 传输稳定性：Python `llm/client.py` 与 Swift `OpenAIClient` 共用策略——传输/HTTP 失败分类同名对齐（Swift 直连不执行 Python 严格客户端的 empty/truncated/no_choices/no_content 内容校验），瞬时故障（四类 timeout、connection/protocol、429/5xx）才可重试；`RetryPolicy` 总尝试上限 2（clamp 1..2），默认单次，仅后台任务显式传 `BACKGROUND_RETRY` / `background: true`，禁止与调用方重试环叠加；读取超时按 `llm.timeout` 动态解析并配分阶段 `httpx.Timeout`（connect 上限 2s），记忆任务不得硬编码超时；`llm_client.log` 与宿主 `debug.log` 输出结构化 JSON 日志（`llm_call_ok`/`llm_call_retry`/`llm_call_failed`/`llm_not_configured`），`/api/llm/chat` 返回 `kind` 且支持 `background`；调用方 `raw is None` 不得误报 invalid JSON；失败分类、重试常量、HTTP 状态分类与系统提示词折叠模板单一来源 `core/llm_contract.py`，经 `contracts/prompts.json` 的 `llm` 段导出并生成 Swift `GatewayPromptContract.llm*` 常量，Swift 不得手写第二份
- `read_url` 的 render tier 只读 env `GATEWAY_RENDER_PROVIDER`（`{"command": [...], "timeout": 30}`）；未配置时记 `renderer_unavailable` 并回退原有 tier，不得让读取本身失败
- `read_url` 付费墙与失败分类：gzip/deflate 解压后的 HTTP 401/402/403 响应体命中订阅标记或状态为 402 时，本地 tier 直接以 `error_code`/`failure_kind` = `paywall` 终止；转换正文命中付费墙标记记 `status=paywall`，所有 tier 失败后 `failure_kind=paywall`；未命中标记的普通 401/403/429 仍可走代理 tier，全部失败归 `failure_kind=blocked`
- `extract_article` 调用 trafilatura 必须传 `include_links=True`；关闭会丢掉正文中的全部链接，导致索引页拆解链路拿不到外链；提取结果统一经 `normalize_markdown` 合并分离标题并把相对链接按 `base_url` 绝对化（跳过代码围栏与行内代码），`_clean_markdown` 保留代码围栏内缩进与空行
- 记忆锚点：schema v9 在 v8 基础上增加 `fact_embeddings(edge_id, model, dims, text_hash, vector, updated_at)` 持久化强锚点事实嵌入（按 `EMBEDDER_MODEL` 身份/维度与文本哈希失效重算，启动 pre-v9 备份）；v8 在 v7 fact 列与 `idx_edges_fact_anchor` 基础上增加 `anchors.role` 与 `entity_aliases.role/source`；隐式自我锚点按 `role="self"`/`implicit=1` 与按 scope/用户派生的 `self_entity_id` 识别（无 scope 回退 `SELF_ENTITY_ID`），规范名 `self`，不依赖中文名或语种代词词表；`entity_extract` schema 与双语提示词要求任意语言第一人称自指输出 `role="self"`、保留名 `self` 与原语种表面形式 aliases，事实 subject/object 用 `self`，代码按角色归一；`entity_aliases.role=self_ref` 才参与自我锚点 recall 匹配，泛化标签/身份名只保留精确解析；`SELF_ENTITY_ID` 由 `LEGACY_SELF_ENTITY_NAME` 经 `entities.entity_id` 的 uuid5 规则推导，禁止 UUID 字面量，运行期只按 role/source 判定，v7 旧行分类冻结常量仅在 `self_migration.py`/迁移流程，`ensure_default_anchors` 不做语种打标，CJK 单字 self_ref 用通用分词边界并保留 Unicode 脚本边界兜底；`facts.py` 只做去空白小写的开放描述，不设固定 category/slot 白名单，单值关闭由同 subject + 非空 slot 或模型判定 `functional` 决定，`anchor_worthy` 默认 false，仅当来源核心直接陈述主体自身可跨情境保持的一般性画像属性时才可为 true：按来源性质、命题类型（属性句 vs 情境句）、归属（主体自身 vs 外部环境或非主体自身）、脱离语境画像价值逐层判定；来源体裁不决定真假，任意领域与维度开放、不设属性/类别/关键词/来源标题白名单，指令规则与系统元数据不是主体画像；来源中转述、引用其他记忆、记录、标签或他人结论，或把偏好、评价作为当次任务背景、依据、理由引用的，不构成当前来源直接陈述；长期持有或使用的具体个人对象、长期职责本身可为画像属性，具体性、单件、并列列举或非聚合表述不构成否定理由；外部环境、工具、设备、账号、平台或项目状态的配置、标识、清单、归属或操作记录仍为 false；若来源把软件、工具、终端或设备作为机器、系统、配置或操作环境中的现状、可用性或清单来描述，或从场景、操作或问题处理上下文归纳主体使用某工具，属于外部环境上下文，不是主体画像，不得因来源出现“仅”“使用”“长期”等措辞或对象客观上存在于主体环境就判 true，只有来源核心直接以主体自身长期属性、偏好或持有物为陈述重点且不是机器或场景现状或操作记录时才可满足；该环境清单不含来源直接陈述的主体个人持有物，个人持有物即使以多项并举、分件或规格细节陈述仍属于主体自身长期属性，不因列举、分件或细节而视为环境清单或失去陈述重点；来源体裁不要求是画像介绍，来源在核实、纠正或确认语境中直接断言主体长期属性、偏好或持有物即满足该重点；来源描述主体在特定语境下对某个具体对象、主题或事项的一次性反应、顾虑、计划、判断、评价或选择属于情境句或当前状态，不得由单次对象语境自行升级为“持久”“长期”或“一贯”属性，除非来源直接以跨情境的一般属性或倾向陈述它而非针对当时对象；主体针对某个具体议题、对象或事项提出的观点、理论、概念、原则或设计主张属于议题内容或情境句，即使写成某人认为、理念、长期原则、偏好或标准，也不得由单次分享或讨论语境升格为主体的一般性倾向；长期职责或关系本身的事实及其起止时间、归属等关系细节属于该持久属性的组成部分，不因包含日期、项目或关系名称而自动判为情境句，长期职责或关系即使限定在具体项目、组织或关系范围或带有起止时间仍可为持久属性，纯当前项目分工或任务归属仅指当次任务中的临时分工与归属而不指主体的长期职责或关系本身；初次判 true 的候选在写入与重判路径须经独立 `anchor_validate` 复核（输入含来源记忆 title/context/fact，`anchor_worthy=true` 须来源文本非空且 `subject_bound`、`session_independent`、`source_direct`、`source_about_subject`、`personal_attribute`、`stable_general`、`profile_value` 全 true 与可追溯 `anchor_reason` 非空同时满足，明确判否或任一必需 gate 显式为 0 写 0；缺失/None gate、空理由、缺来源、结构不完整或校验未得出结论保留 NULL 交自动重判（fail-closed）；写入路径从调用方记忆原文或 `memory_nodes` 读取来源，重判按 edge `metadata.evidence` 读取，过大输入分批不截断），`anchor_worthy` 不与 `category` 绑定；通过复核才进入 `anchor_profile`/`list_anchors`/`recall_anchors`/`anchor_get`，未判定计入 `unjudged_count` 且不展示；自动晋升需 mention ≥ `minMentions` 且（fact degree ≥ `minFactDegree` 或 importance ≥ `minImportance`），活跃非隐式锚点上限 `autoMax`，隐式/受保护不降级；别名精确匹配优先于向量模糊匹配，模糊向量必须同 `EMBEDDER_MODEL` 同维且余弦 ≥ `fuzzyFloor`；抽取与矛盾判定只用原始 content，`remember(supersedes)`/状态退休/矛盾流程同步关闭仅由退休记忆证据支撑的 fact 边并重算混用 `supports`，冲突事实按同槽或 functional predicate 关闭旧边并 `contradicts+1`，实体归并高置信自动、低置信记候选并写审计；画像只含强锚点事实、`memories` 不设数量上限，`anchor_get` 返回全量强锚点事实与未判定计数，recall 按 evidence/confidence/supports/recency 与本地相关性选择并返回 `truncated`/`remaining`，锚点异常只降级不打断 recall；锚点相关性完全本地、不调用 LLM（`services/memory/fact_relevance.py`）：`profile_sort_key` + 字面重合 + 画像先验分，读取 `fact_embeddings` 持久化 fact 级嵌入做余弦粗筛（缺失或文本哈希变化时按当前 `EMBEDDER_MODEL` 懒回填），核心槽位 `residence`/`spouse` 最多 3 条直带，前 20 条送本地 CrossEncoder `bge-reranker-base-int8` 重排并保留正分至多 `memory.anchors.recall.maxFacts`（`MEMORY_ANCHORS_RECALL_MAX_FACTS`，默认 8）条，reranker 不可用/异常时降级本地融合排序；响应 `anchors_relevance` 与 `[anchors] relevance` 日志提供可观测数据且不记录查询/事实正文；旧 `anchor_relevance` LLM 提示词、`recall.relevance` 与 5 个 `relevance.*` 配置键已移除，不得恢复；手动批量历史重判可选使用 `scripts/backfill_memory_facts.py --rejudge-anchors`（支持 `--db/--dry-run/--limit/--cursor/--offset` 与 `VACUUM INTO` 备份，与自动任务共用 `services/memory/anchor_rejudge.py`），未判定 `anchor_worthy=NULL` 在写入侧对省略/缺理由/校验不可用或异常保留 NULL 并由 `consolidation_scheduler` 小时 tick 调用 `run_auto_rejudge` 有界重判（每轮上限 80 条、批 ≤40、并发 ≤2、单次调用超时走 `llm.timeout` 且后台重试总尝试 ≤2；无待判或 LLM 未配置不调用；失败保持 NULL 并在 `memory_edges.metadata` 写 additive 键 `anchor_rejudge_attempts`/`anchor_rejudge_next_at`，指数退避 3600s 起、上限 86400s；新边优先，成功后清理重试键且不覆盖其他 metadata；启动与首次召回告警输出 `automatic rejudge will process them with bounded retry/backoff`，不提示必须手动脚本），修复用 `scripts/reconcile_memory_facts.py`（分页、备份、幂等、`truncated/remaining/next_cursor`），分裂自我锚点迁移用 `scripts/migrate_memory_self.py`（`--db/--dry-run/--user-id/--alias/--limit/--cursor`，备份、分批游标、幂等、原地更新别名），schema v10 新增 `anchor_summaries(anchor_id, lang, content, facts_snapshot, facts_hash, model, prompt_sha256, fact_count, status, last_error, attempts, next_retry_at, updated_at)` 缓存锚点画像摘要（启动 pre-v10 备份），schema v11 新增 `idx_nodes_episode` 表达式索引（启动 pre-v11 备份）：`services/memory/anchor_summary_{store,generate,refresh}.py` 用双语 `anchor_summary` 提示词（独立分组 `memory_anchor`）按 delta 事实增量重算、本地清理失效 edge_id，失败保留旧摘要并写 `attempts`/`next_retry_at` 退避；刷新为触发式（`entities._refresh_changed_anchors`/`anchor_rejudge`/`promote`/`entity_merge` 写入触发 + `anchor_get`/`anchor_list` 缺失或 stale 访问兜底入队；`services.memory.worker` 按租户创建并启停显式 `AnchorSummaryRefreshRuntime`，ASGI 请求与后台任务经 contextvar 绑定、写入钩子无运行时 no-op，容量 64、并发 2、daemon 线程执行、按 `(db_path, anchor_id, lang)` 去重；访问触发过滤退避与 LLM 未配置并计入 `queue.skipped`；定时 `maintenance_anchor_refresh` 仅入队有事实且摘要缺失/过期（含事实清空待清理）的 active 锚点）；`anchor_get` 附 `related_profiles`（最多 3 跳仅经 active 锚点、全局节点 30/事实 60、`via_path` 可追溯）、`summary` 与 `refresh`（异步入队）、`anchor_list` 附摘要预览与状态；只读状态 `GET /api/memory/anchor-summaries`（含 `queue.skipped`），结构化日志 `[anchor_summary] refresh`，手动回填 `scripts/backfill_anchor_summaries.py`，禁止把 `memory.anchors.*` 暴露为 utility 配置键
- 召回词面兜底：`LexicalMemoryArm` 全量扫描 `memory_nodes` 活跃节点（按图层、状态与 visibility 过滤），用 IDF 加权原始关键词 + CJK bigram 匹配，分数封顶 0.60 低于 hot floor；词面命中被 reranker 判负仍按 `rerank_rescued` 保留并使整次状态为 `weak_match`。`SemanticArm` 同时匹配 `entity_aliases`，别名命中仍经 `entity_hit` 边界校验
- 召回延迟路径：热层元数据更新（touch/supersede/dedupe/dispute/status/processed bit）统一经 `_update_metadata` 直写 Qdrant `set_payload`（过滤 `user_id/agent_id/run_id/actor_id`、写 UTC `updated_at`），无 `vector_store` 返回 False，禁止回退 mem0 `update`（`data=None` 也会重嵌入）；mem0 search/query 复用 `embed_query` 缓存，重排线程取 `min(8, CPU)`，锚点阶段与管线 `asyncio.gather` 并行，episode 扩展四路子阶段并行，合并排序与阈值语义不变
- 通用 REST 能力面含 `/api/quality/score`、`/api/quality/score_batch`、`/api/quality/stats`；配置在 `agent-gateway.yaml` 的 `quality.*`，env 为 `QUALITY_*`；新引擎在 `services/quality/engines.py` 经 `register_engine` 登记，质量判定输入必须是原始正文，宿主不得先经预览预算剥离代码块/链接
- 质量评分契约：`rules` 引擎先按原始正文结构硬门槛短路（`too_short`/`reference_like`/`little_prose`，阈值在 `quality.rules.*`，命中 score=0 不调 LLM）；LLM 响应须含 `kind`（`article`/`digest`，缺失按 `article`）、`category`（`text`/`media`/`document`/`other`，未知回退 `other`）、`form`（`article`/`announcement`/`reference`/`news_brief`/`aggregation`/`other`）、`gates`（`analysis`/`mechanism`/`evidence`/`value`）、`evidence`、`type_checks`/`type_hits`（覆盖请求 `filter_types`，命中须正文逐字引文）、`dimensions`、`reasons` 与必填 `deduction`；真门槛缺逐字引文时该门槛不成立并重试，`type_checks`/`type_hits` 不完整或引文不匹配按 `invalid_response` 重试；非 `article` 形态封顶 `nonArticleCap`（默认 45），`article` 已验证门槛少于 3 项封顶 `gateDeficientCap`（默认 55），少于 4 项带 `gate_incomplete`，分数在 `engines.py` 程序化计算；`kind`/`category`/`form`/`gates`/`types` 在响应、缓存与 `quality.log` 保留；`invalid_response` 告警日志固定记录 `reason`（`json_not_object`/`missing_json_keys`/`invalid_fields`/`evidence_unverified`）、`attempt/attempts` 与安全细节（缺失键/字段/gate 名），不记录正文、原始响应或模型字段；截断以 `truncated` 规则信号传入且禁止模型因截断扣分；提示词指纹与 `truncated` 均进入缓存 key
- 新增或修改配置键、对外接口、失败分类、提示词或契约导出时，必须在同一次改动中同步 README 双语、本契约与 `contracts/*.json`（规则见 `.agent/rules/documentation.md` DOC-17）；暴露给 utility 配置面的键还须同步 utility 的 `default-config.yaml`、`ConfigTypes`、`SettingsCatalog` 与表单、i18n 及 README 双语，并跑两侧验证
- 检索与记忆排序调参在 `agent-gateway.yaml` 的 `retrieval.*` 下，每个信号有独立开关；禁止新增无评测来源的固化阈值（规则见 utility 仓 `.claude/rules/retrieval-no-fitted-thresholds.md`）。查询同义词仅来自用户配置 `MCP_SYNONYMS`，无内置表；`read_url` 拒绝站点来自 `read.unsupportedHosts` / `READ_UNSUPPORTED_HOSTS`，URL 重写来自 `read.urlRewrites`，正文判定阈值与标记词来自 `read.*`；项目推断用 `memory.projects` / `MEMORY_PROJECTS`；记忆生命周期/保留/重放/强度/缓冲/整理/网络与质量规则、搜索阈值均在 `agent-gateway.yaml` 对应 `memory.*` / `quality.rules.*` / `retrieval.search.*` 下可配
- i18n 语言包自持：`src/agent_gateway/locales/<lang>.json`（扁平 `{key: text}`），
  `core/l10n.py` 启动时加载；不再由宿主生成，两仓各自维护自己的语言包
- MCP 通知（含 `notifications/progress`）依赖 SSE 响应流：`build_asgi` 的 `json_response` 必须为 `False`；
  JSON 单响应没有 sink，进度会被静默丢弃

## 多租户基座（阶段 0）

- 身份：`core/principal.py` 定义 `Principal`/`ScopeRef`/`ScopeFilter`（scope 格式 `tenant:<tid>`/`tenant_public:<tid>`/`personal:<slug>`，非安全字符 slug+hash，上限 192，跨租户组合抛 `ScopeError(scope_invalid)`）。
- 认证：`core/auth.py` 的 `authenticate_request` 按租户 `server.auth.mode`（命名租户必须显式 `local|jwt`，缺失 fail-closed）；`local` 仅回环且携带非空 `Authorization` 头直接 401 `unauthorized`（`auth_denied` reason=`unexpected_authorization`）；`jwt` 验签 `server.auth.jwt.*` 并解析 claims，失败 401 `invalid_token`/`unauthorized`；JWKS 缓存参数由 `server.auth.jwt.jwksTtlSeconds/jwksMaxStaleSeconds/jwksMinRefreshSeconds/jwksFetchTimeoutSeconds` 注入（默认 300/900/60/3），`jwksUrl` 仅 https 或回环 http，cache key 含 tenant+issuer，认证在 `asyncio.to_thread` 执行；事件 `auth_denied`/`invalid_token`/`jwks_refresh|fetch_failed|stale`/`scope_resolved`/`scope_invalid`。`server.mesh.token` 仅用于 gateway 间 mesh；请求带错误 token 不得回退 loopback。
- 读写权限：`Principal.writable_scope_ids` / `ScopeFilter.can_write` / `core/access.py`（`is_admin`/`require_admin`/`require_scope_write`）；JWT `writable_scope_ids` 缺省仅 personal 且必须为 readable 子集，写/生命周期/promotion 目标校验写权限，越权 `scope_forbidden`(403)；admin 接口与高消耗接口限流 `core/rate_limit.py`（429 `rate_limited` + `Retry-After`）；`server.auth.members` JWT 模式 fail-closed，支持 `["*"]` 与 `agent-gateway members list|add|remove` 原子维护。
- 启动安全：`services/edge/server.py` 校验命名租户模式、local 回环、mesh gatewayId 唯一、bind/port 一致；uvicorn `proxy_headers=False`。
- 项目配置：`core/project_config.py` 解析 `.agent-gateway/config.json`（仅 v2：`version: 2` + `graph.*`/`project`/`ownership`/`memory`，敏感键正则含 token/secret/password/authorization/api_key/access_key/private_key/credential，未知字段（含嵌套段）保留，热重载 stat 指纹含 ctime/inode，写出后失效缓存）。
- schema v13：v12 `scopes`/`networks` 与复合唯一/主键基础上，`entities`/`anchors`/`entity_aliases` 增加 `owner_user_id`；个人旧 self 实体/锚点/别名归并到 scope canonical self 且已 v13 库连接时幂等修复（写入用 `ON CONFLICT(entity_id)` 不静默吞唯一冲突），共享 scope self 用 `self_entity_id(scope,user)`（无 user 抛 `scope_forbidden`），共享旧 self 按 evidence 用户重建或降级 `legacy_self`（保留事实但查询隐藏）；升级前 `pre-v13`（及更早版本）与 `pre-scope` 备份；`scripts/migrate_memory_scope.py` 支持 dry-run/apply/limit/cursor；事件 `migration_*`/`legacy_scope_backfill`。
- 观测：`/health` 含 `auth_mode`，`/metrics` 含按当前租户过滤的 `agent_gateway_auth_denied_total{reason}`、`agent_gateway_jwks_age_seconds`、`agent_gateway_scope_backfill_remaining`、`agent_gateway_rate_limited_total`（禁止租户/用户高基数标签）；trace `_rings`/`_write_errors` 按租户分片。

## 多租户阶段 3（项目与 LLM）

- 项目注册表：`core/project_registry.py` 读写租户 `<root>/projects.json`（`project_id/root/tenant_id`，无 `scope_id`，旧字段忽略不写回；flock，损坏移入废纸篓并拒绝），合并租户配置 `projects`；CLI `agent-gateway projects register|list` 提供登记与查询；`resolve_project_path` 拒绝未登记、相对路径、`..`、符号链接越界与命名租户 `ownership.tenant` 不匹配（`project_path_denied`）。`project_lookup`/`project_impact`、memory 图工具、`graph/refresh` 统一走白名单，MCP 支持 `project_id`，定时器键含 tenant/project。
- 项目隔离：声明配置固定 `<project_root>/.agent-gateway/config.json`；状态（graph.sqlite/锁/日志/标记）位于 `<tenant_root>/projects/<sha256(realpath(root))[:16]>/`，`graph.stateDir`/`GATEWAY_PROJECT_DIR` 仅相对且不得逃逸租户 root；旧项目内 `.agent-gateway/graph.sqlite` 不迁移；项目 `memory.scope`（personal 或授权 scope）决定 recall/remember 默认 active/write scope；跨 scope promotion 走 `POST /api/memories/promote`/`POST /api/memory/network/promote`/`memories promote`，保留 `promotion_audit` 与 `derived_from`。
- 进程与 IPC：`TenantProcessSupervisor`（`services/supervisor/tenant_supervisor.py`）按租户拉起 memory/scheduler worker、独立退避重启并写 `<tenant_root>/runtime/<role>.json`；memory/scheduler worker 直接启动遇多租户表退出 2；`gateway-edge`/`token-proxy` 用严格租户表（`load_tenant_contexts_strict`）；token-proxy 按请求租户鉴权并绑定身份，local 保持 request principal/scope None；`MemoryWorkerClient`/`SchedulerWorkerClient` 使用有界 LRU+TTL 连接池（64/300s，活跃保护）；mesh/edge 缓存按配置指纹失效（peer token 轮换热生效）。
- LLM 目标与模型别名：`llm/client.py` 的 `resolve_llm_target(context)` 使用 `llm.*`（`baseURL`/`model`/`apiKey`）。token-proxy provider 可配置 `aliases`（别名 → 真实模型名，目标必须属于该 provider `models`）；路由顺序 `body.model` 精确匹配 `models` > `aliases` 命中（上游模型改写为真实模型）> 默认 provider；`route_reason=alias_match`、`api_usage.requested_model` 与 `model` 分别记录请求/真实模型。
- 跨仓契约 `contracts/{config,tools,observability}.json` 已同步 utility 副本与生成文件；配置、工具、事件变更须重导并运行双仓契约检查。

## Mesh（服务间通信）

- 实现在 `services/mesh/`，参考 A2A 的 Card/Message 概念，不实现 JWS/OAuth/JSON-RPC
- 注册表是文件目录（每服务一个 JSON，原子写，TTL 120s，上限 500），**无数据库**
- 不保投递、不重试：失败返回错误码，由调用方决定重发；`service_start` 只写 control 消息
- 协议是「网关即代理」：agent 只连一个网关，跨机由 `server.mesh.peers` 转发，转发前探测存活
- 反向注册只接受已鉴权 peer 的 `workspace/agent` 卡，TTL ≤ 300s，不覆盖已有卡
- `server.mcp.bind` 默认 `127.0.0.1`；非本机来源对 `/mesh/*`、REST 与 MCP 全部要求 Bearer token，bind 非回环且无 token 时拒绝启动
- `register/deregister` 只接受本机来源；目录卡 endpoint 必须落在 inbox 根内；心跳 status 只接受六个合法值
- `service_start` 以卡 status 判定运行态（offline 即拉起）；control start 需要 startable；远端错误码原样保留

## 加载策略

| 内容 | 层 | 触发 | 机制 |
| --- | --- | --- | --- |
| 本契约与常驻约束 | L0 | 每次会话 | 平台自动加载 |
| `.agent/skills/`（经 `.claude/skills/` 薄入口） | L2 | 任务命中技能描述 | 入口按 description 触发后读取权威技能 |
| `.agent/rules/` | L2 | 任务命中规则范围 | 技能正文引用后读取 |
| `.agent/domains/` | L3 | 涉及能力层关注点 | 按需读取 |
| `.agent/knowledge/` | L3 | 命中索引主题 | 每次 1~3 篇 |
| `.agent/decisions.md`、`lessons.md` | L3 | 需要历史依据或复盘 | 按需读取 |
| `.agent/plans/`、`.agent/backlog.md` | L3 | 多步骤任务或选择下一项工作 | 按需读取 |
| `.agent/upgrades.md` | L3 | 依赖升级或安全公告 | 按需读取 |
| `.agent/environment.md` | L3 | 安装、构建失败或换环境 | 按需读取 |
| `.agent/research.md` | L3 | 技术选型、升级或引入新依赖 | 按需读取 |
| `.agent/memory/` | L3 | 需要跨会话结论 | 按需读取 |

不把规则、画像、状态或技能正文复制进本文件。常驻总量 ≤ 200 行。`.agent/rules/core.md` 是主题规则索引；开始任务、做决策、澄清需求或执行不可逆操作前，按索引读取对应文件。

## 技能索引

| 技能 | 触发 |
| --- | --- |
| `init` | 缺少画像、从零开始或初始化 |
| `build` | 实现需求、继续开发 |
| `review` | 审查变更、合并前检查 |
| `hunt` | 报错、崩溃、回归 |
| `learn` | 沉淀经验、复盘 |
| `upgrade` | 依赖与运行时升级 |
| `delegate` | 子 agent、并行工作者或跨会话委派 |
| `operate` | 运行状态、告警、成本与用户反馈 |
| `steward` | agent 环境体检、规则/记忆整理 |
| `sandbox` | 隔离环境、端到端验证 |

未生成 `ship`：当前 `deploy_target: none`，发布流程随 workspace 开工后再生长；`deploy` 规则同理跳过，`ui` 规则因 `has_ui: false` 跳过。

## 工作循环

计划 → 实现 → 自测 → 审查 → 更新状态与待办。当前阶段无发布与线上运维。

## 提交规范

- 一个提交只做一件事；信息格式 `类型(范围): 摘要`，类型限定 feat / fix / refactor / test / docs / chore / perf / build。
- 提交、推送、合并与改写历史均需用户明确授权；未授权时只给建议与命令。
- 不提交生成物、依赖目录、本地配置、凭据与验证数据。

## 工程化卡口

| 检查 | 命令 |
| --- | --- |
| 格式化 | `ruff format --check src tests scripts` |
| 静态检查 | `ruff check src tests scripts` |
| 类型检查 | `.venv/bin/mypy`（strict 全仓 `src`、`tests`、`scripts`，配置见 `pyproject.toml` `[tool.mypy]`） |
| 测试 | `PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -t .`（系统 `python3` 是 Xcode 3.9，缺依赖） |
| 构建 | `python -m build` |
| 自检 | `agent-gateway --check` |
| 版本检测 | `pip list --outdated` |
| 漏洞扫描 | `pip-audit`（未安装时登记降级） |

本地与 CI 执行同一组命令；CI 见 `.github/workflows/ci.yml`（Actions 由用户关闭，质量门当前以本地命令为准）。

本地钩子：`git config core.hooksPath .githooks`。`pre-commit` 执行 ruff format/check 与 mypy，`commit-msg` 校验 `类型(范围): 摘要`。

## 断点规则

只有四种情况暂停等待用户：不可逆操作、产生费用、涉及隐私或合规、目标之间冲突。其余按画像与规则默认推进，并记入决策日志。

## 验证命令

| 用途 | 命令 |
| --- | --- |
| 安装 | `pip install -e ".[dev,proxy,memory,server]"` |
| 构建 | `python -m build` |
| 格式化检查 | `ruff format --check src tests scripts` |
| 静态检查 | `ruff check src tests scripts` |
| 类型检查 | `.venv/bin/mypy` |
| 测试 | `PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -t .`（系统 `python3` 是 Xcode 3.9，缺依赖） |
| 运行 | `agent-gateway --check` |
| 版本检测 | `pip list --outdated` |
| 契约导出 | `agent-gateway --export-contracts` |
| 独立自检 | `GATEWAY_HOME=$(mktemp -d) agent-gateway --check` |
| 建图 | `agent-gateway graph index --root /tmp/demo --json` |
