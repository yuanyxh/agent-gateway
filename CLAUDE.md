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
5. **凭据不入库**：密钥只从 `agent-gateway.yaml` 读取，不进入源码、日志与提交记录。
6. **删除可恢复**：删除文件或数据优先移到废纸篓。
7. **仓边界**：本仓只做能力层。服务端与 Agent 循环在 workspace 仓（Node/TS），禁止把服务端或移动端代码加入本仓。
8. **配置唯一来源**：`agent-gateway.yaml`；env 只做覆盖；任何服务都必须能在没有宿主注入时独立启动。
9. **跨仓契约用文件**：消费方读 `contracts/*.json`，不扫描源码。
10. **变更后沉淀**：修复、发布、重构或用户纠正后运行 `learn`，无新事实不记录。
11. **周期体检**：报告过期或增删 agent 资产前运行 `steward`，不触碰业务代码。
12. **先隔离再 E2E**：集成与端到端验证前用 `sandbox` 建一次性环境，禁用生产凭据与数据。
13. **用户纠正优先**：记忆、规则与用户当次修正冲突时停止确认，旧条目标记 superseded。
14. **自动化输入完整性**：LLM、质量门、分组、矛盾、合并与评估的输入必须用原始正文，禁止用 `title`、`snippet`、摘要切片等展示字段；截断必须命名预算并标 `truncated`/`degraded`。
<!-- core:end -->

## 架构边界

- 依赖方向 `core/ ← services/* ← services/mcp/`：禁止 `core` import `services`，禁止领域服务 import `services.mcp`（AST 测试 `tests/test_architecture.py` 守卫）
- 配置读取唯一入口是 `core.config.raw`，禁止服务层直接调用 `config_loader`；模型规格在 `core.models`，运行态单例在 `core.runtime_state`，嵌入器在 `core.embedder`，设置常量在 `core.settings`
- 记忆领域实现在 `services/memory/hot.py`，`services/mcp/server_memory.py` 只保留 MCP handlers 与重导出；归档在 `services/memory/archive.py`，图工具在 `services/graph/tools.py`
- 持久化数据文件清单在 `core/storage.py`（`DATA_FILES`，含 `mesh/`、`summarize_last_run`、`runtime/*.json` 及 archive 标记），随契约导出为 `contracts/data.json`，宿主据此校验归档覆盖
- 神经元质心所属向量空间记录在 `memory_graph.sqlite` 的 `network_meta.embedder_tag`（`ModelSpec.identity` = tag:维度[:前缀摘要]）：无 tag 旧库按质心实际维度校验，校验/持久化成功后才写入身份；`build_synapse_candidates` 维度不符直接抛错；换模型先跑 `scripts/memory_centroids.py` 重算并写回新 identity

## 宿主接入契约

- 每个可被宿主拉起的模块必须暴露**同步** `main()`；异步内部逻辑放 `async def serve()`，`main()` 里 `asyncio.run(serve())`。
  宿主按模块名启动：`python -c "import sys; from <module> import main; sys.exit(main())"`，
  **没有脚本路径**，所以返回码要能通过 `sys.exit(main())` 传出去（int 返回值 = 退出码）
- 当前入口：`services.mcp.server` / `services.proxy.token_proxy` / `services.summarize.summarize` /
  `services.graph.indexer`
- 宿主随包分发本仓 wheel，首启装进 venv；依赖只从 wheel extras（`proxy,memory,server`）来，不另发 `requirements.txt`
- 提示词必须留在包内（wheel 里），宿主读的是打包时拷出的副本；新增或修改提示词后，utility 仓 `Sources/Gateway/prompts/` 副本必须同步
- `read_url` 的 render tier 只读 env `GATEWAY_RENDER_PROVIDER`（`{"command": [...], "timeout": 30}`）；未配置时记 `renderer_unavailable` 并回退原有 tier，不得让读取本身失败
- `read_url` 付费墙与失败分类：gzip/deflate 解压后的 HTTP 401/402/403 响应体命中订阅标记或状态为 402 时，本地 tier 直接以 `error_code`/`failure_kind` = `paywall` 终止；转换正文命中付费墙标记记 `status=paywall`，所有 tier 失败后 `failure_kind=paywall`；未命中标记的普通 401/403/429 仍可走代理 tier，全部失败归 `failure_kind=blocked`
- `extract_article` 调用 trafilatura 必须传 `include_links=True`；关闭会丢掉正文中的全部链接，导致索引页拆解链路拿不到外链
- 记忆锚点：schema v6 在 v5 `anchors`/`entity_aliases` 基础上给 `memory_edges(type='fact')` 加 `category`/`slot`/`polarity`/`confidence` 四列、部分索引与 `entity_merges` 审计表；单一隐式自我锚点规范名 `用户`，`我` 与 `用户` 必须归一到同一实体（`canonical_entity_id`），历史分叉由回填脚本合并；自动晋升需 mention ≥ `minMentions` 且（fact degree ≥ `minFactDegree` 或 importance ≥ `minImportance`），活跃非隐式锚点上限 `autoMax`，隐式/受保护不降级；别名精确匹配优先于向量模糊匹配，模糊向量必须同 `EMBEDDER_MODEL` 同维且余弦 ≥ `fuzzyFloor`；抽取与矛盾判定只用原始 content，单值 slot 关闭同槽旧边、多值并存，实体归并高置信自动、低置信记候选并写审计；画像 facts/memories 不设数量上限，仅按 recall 字符预算裁剪（`anchor_get` 返回全量），锚点异常只降级不打断 recall；recall 注入前只保留个人类（category 为 profile/relation/preference/device）、非 negative 且有证据的事实，按 `facts.profile_sort_key` 排序；隐式自我锚点在 recall 只匹配第一人称别名，依赖 `memory.anchors.recall.relevance`（`MEMORY_ANCHORS_RECALL_RELEVANCE`，默认 true）与 `memory.anchors.recall.maxFacts`（`MEMORY_ANCHORS_RECALL_MAX_FACTS`，默认 8，裁剪 1..20）做相关性判定与条数裁剪；回填用 `scripts/backfill_memory_facts.py`，先 `VACUUM INTO` 备份再写入，禁止把 `memory.anchors.*` 暴露为 utility 配置键
- 召回词面兜底：`LexicalMemoryArm` 全量扫描 `memory_nodes` 活跃节点（按图层、状态与 visibility 过滤），用 IDF 加权原始关键词 + CJK bigram 匹配，分数封顶 0.60 低于 hot floor；词面命中被 reranker 判负仍按 `rerank_rescued` 保留并使整次状态为 `weak_match`。`SemanticArm` 同时匹配 `entity_aliases`，别名命中仍经 `entity_hit` 边界校验
- 通用 REST 能力面含 `/api/quality/score`、`/api/quality/score_batch`、`/api/quality/stats`；配置在 `agent-gateway.yaml` 的 `quality.*`，env 为 `QUALITY_*`；新引擎在 `services/quality/engines.py` 经 `register_engine` 登记，质量判定输入必须是原始正文，宿主不得先经预览预算剥离代码块/链接
- 质量评分结果含 `kind`（`article`/`digest`，按页面结构判定、不依赖发布周期，缺失按 `article`）、`category`（`text`/`media`/`document`/`other`，未知值回退 `other`）、`types`（内置体裁 + 请求 `filter_types` 命中的自定义文本，任意规范化字符串去重保留）与必填 `deduction`（过滤时的扣分依据）；LLM JSON 缺失或类型不符按 `invalid_response` 重试；`types` 含 `shallow` 且加权分 ≥ `quality.rules.shallowContradictionScore`（默认 60）视为矛盾响应重试；截断输入以 `truncated` 规则信号传入；`kind`/`category`/`types` 在响应、缓存与 `quality.log` 保留，`deduction` 在响应与缓存保留；提示词指纹与 `truncated` 均进入缓存 key
- 新增或修改配置键、对外接口、失败分类、提示词或契约导出时，必须在同一次改动中同步 README 双语、本契约与 `contracts/*.json`（规则见 `.agent/rules/documentation.md` DOC-17）；暴露给 utility 配置面的键还须同步 utility 的 `default-config.yaml`、`ConfigTypes`、`SettingsCatalog` 与表单、i18n 及 README 双语，并跑两侧验证
- 检索与记忆排序调参在 `agent-gateway.yaml` 的 `retrieval.*` 下，每个信号有独立开关；禁止新增无评测来源的固化阈值（规则见 utility 仓 `.claude/rules/retrieval-no-fitted-thresholds.md`）。查询同义词仅来自用户配置 `MCP_SYNONYMS`，无内置表；`read_url` 拒绝站点来自 `read.unsupportedHosts` / `READ_UNSUPPORTED_HOSTS`，URL 重写来自 `read.urlRewrites`，正文判定阈值与标记词来自 `read.*`；项目推断用 `memory.projects` / `MEMORY_PROJECTS`；记忆生命周期/保留/重放/强度/缓冲/整理/网络与质量规则、搜索阈值均在 `agent-gateway.yaml` 对应 `memory.*` / `quality.rules.*` / `retrieval.search.*` 下可配
- i18n 语言包自持：`src/agent_gateway/locales/<lang>.json`（扁平 `{key: text}`），
  `core/l10n.py` 启动时加载；不再由宿主生成，两仓各自维护自己的语言包
- MCP 通知（含 `notifications/progress`）依赖 SSE 响应流：`build_asgi` 的 `json_response` 必须为 `False`；
  JSON 单响应没有 sink，进度会被静默丢弃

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
| `.claude/skills/` | L1 | 任务命中技能描述 | 平台按 description 触发 |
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
| 测试 | `PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -t .`（系统 `python3` 是 Xcode 3.9，缺依赖） |
| 构建 | `python -m build` |
| 自检 | `agent-gateway --check` |
| 版本检测 | `pip list --outdated` |
| 漏洞扫描 | `pip-audit`（未安装时登记降级） |

本地与 CI 执行同一组命令；CI 见 `.github/workflows/ci.yml`（Actions 由用户关闭，质量门当前以本地命令为准）。

本地钩子：`git config core.hooksPath .githooks`。`pre-commit` 执行 ruff format/check，`commit-msg` 校验 `类型(范围): 摘要`。

## 断点规则

只有四种情况暂停等待用户：不可逆操作、产生费用、涉及隐私或合规、目标之间冲突。其余按画像与规则默认推进，并记入决策日志。

## 验证命令

| 用途 | 命令 |
| --- | --- |
| 安装 | `pip install -e ".[proxy,memory,server]"` |
| 构建 | `python -m build` |
| 格式化检查 | `ruff format --check src tests scripts` |
| 静态检查 | `ruff check src tests scripts` |
| 测试 | `PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -t .`（系统 `python3` 是 Xcode 3.9，缺依赖） |
| 运行 | `agent-gateway --check` |
| 版本检测 | `pip list --outdated` |
| 契约导出 | `agent-gateway --export-contracts` |
| 独立自检 | `GATEWAY_HOME=$(mktemp -d) agent-gateway --check` |
| 建图 | `agent-gateway graph index --root /tmp/demo --json` |
