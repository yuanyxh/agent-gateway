# agent-gateway

自包含的 AI 能力层：MCP 记忆、检索、LLM 网关、token 代理、项目图、Agent Mesh、内容质量评分与网页访问。Utility 是客户端之一，不是运行前提。

形态：library　技术栈：Python / 无框架　运行期：Python ≥3.12

详细契约、接口与不变量只在双语文档树维护：中文 `docs/zh/`，英文 `docs/en/`；入口 `docs/zh/README.md`、`docs/en/README.md`。本文件只保留每次会话必须知道的常驻约束、加载索引与验证入口。

## 开始任何任务前

1. 缺少 `.agent/profile.yaml` 时先加载 `init`，不得直接选技术栈或写代码。
2. 读一次 `.agent/status.md` 的当前目标与阻塞；有活动计划时读 `.agent/plans/` 对应文件，未排期事项读 `.agent/backlog.md`；不要遍历 `.agent/`。
3. 按下方加载策略取用本次任务命中的内容，未命中的不读。
4. 做技术选型、升级、引入新依赖或新增技能前，读 `.agent/research.md` 的对应结论与来源；依赖升级另读 `.agent/upgrades.md`。
5. 涉及平台差异（路径、锁、权限、进程、时区、命令、信号）时先读 `.agent/rules/platform.md`，改动统一收束到 `core/platform.py` 与 `services/ipc/transport.py`。

## 常驻约束

1. **单一事实源**：目标与进度摘要只写 `.agent/status.md`，执行细节只写当前计划，未排期事项只写 `.agent/backlog.md`，决策只写 `.agent/decisions.md`；其他文档引用不复制。
2. **事实优先**：代码、测试、构建输出与运行日志高于记忆；结论附命令输出或文件路径。
3. **授权边界**：提交、推送、发布、删除、产生费用或外发数据前必须取得用户确认。
4. **决策分级**：目标/范围/预算由用户定；技术选型与实现细节由 agent 决定并记入决策日志；只在不可逆、产生费用、隐私合规、目标冲突时暂停。
5. **凭据与私人信息不入库**：密钥只从 `agent-gateway.yaml` / env 读取，不进入源码、日志与提交记录；真实私人信息不得进入源码、日志与提交记录。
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
16. **逻辑改动同步文档**：任何逻辑改动（命令、路径、配置、接口、行为）必须检查相关文档，并在同一次改动内新增或修改对应文档；中英文文档（`docs/zh/`、`docs/en/`、`README.md`、`README.zh.md`）修改任一语言必须同步另一语言，保持结构、标题、示例与链接对应。
17. **面向人文档不暴露内部字段（DOC-20）**：`README.md`、`README.zh.md`、`docs/zh/`、`docs/en/` 只写使用者可观察行为、操作步骤、命令、配置键、公开入口与必要示例；禁止罗列数据库表/列、内部数据结构字段、内部响应/统计 JSON 键、内部状态/错误码/事件名/指标名/日志字段与迁移内部表步骤。接口字段只在公开参考页按契约列出；实现细节留在 Agent 文档或代码注释；`scripts/check_docs.py` 校验内部标识符白名单与响应/状态字段清单模式。
18. **互操作性（INT-01..INT-05）**：每一项受支持的协议、格式与传输形态（直通、双向转换、流式/非流式）提供等价的治理与观测能力；禁止因结构未适配而整体旁路，例外须用户决策并登记；详见 `.agent/rules/interoperability.md`。

## 架构边界

修改前先读 `docs/zh/architecture.md`（英文 `docs/en/architecture.md`）与 `docs/zh/contracts.md`。必须保持的关键不变量：

- **依赖方向** `core/ ← services/* ← services/mcp/`；`core` 不导入 `services`，领域服务不导入 `services.mcp`；AST 测试 `tests/test_architecture.py` 守卫。
- **类型与配置边界**：边界解析走 `core/types.py`（`JsonValue`、`BoundaryError`、`require_*`/`optional_object`），禁止无理由 `cast(Any)` / `type: ignore`；mypy `strict` 覆盖 `src`/`tests`/`scripts`（仅 `yaml`/`mem0`/`jieba`/`onnxruntime` 局部 overrides）；配置读取唯一入口 `core.config` accessor（`context` 感知），禁止模块级配置/租户/路径快照与配置值默认参数（`tests/test_config_reload_guard.py`），禁止服务层直接调用 `config_loader`；默认值集中在 `core/config_defaults.py`，键登记在 `core/config_schema.py`（`--check-config-schema`）。
- **进程与宿主**：`gateway-edge`、`memory-worker`、`scheduler-worker`、`token-proxy` 四角色；模块入口声明见 `contracts/entries.json`，每个入口暴露同步 `main()`（异步逻辑在 `async def serve()`，返回 int 退出码），宿主按模块名启动，无脚本路径。旧单进程入口已移除，`services/mcp/` 只保留工具处理器与共享注册表。
- **租户与安全**：`core/tenant.py` 的 frozen `TenantContext`/`RequestContext` 与严格租户表；认证按租户 `server.auth.mode`（命名租户必须显式 `local|jwt`，缺失 fail-closed）；`core/principal.py` 的 `Principal`/`ScopeRef`/`ScopeFilter` 与 `core/access.py` 写权限；管理/高消耗接口限流；`server.mesh.token` 仅用于 gateway 间 Mesh，错误 token 不回退 loopback；uvicorn `proxy_headers=False`。详见 `docs/zh/guides/multi-tenant.md`。
- **记忆一致性**：Qdrant 热/归档/冷层是主存储，SQLite 记忆图（schema v13）是投影；写操作经 `data/memory_sync.sqlite` outbox 与 `memory_projection_outbox` 租约收敛；归档 pass 物理迁出到 `<hot>_archive` 并校验；热层元数据更新直写 `set_payload` 禁止回退 mem0 `update`；快照 `agent-gateway/memory-snapshot/v1` 分片 + sha256，恢复前全量校验。详见 `docs/zh/guides/memory.md`、`docs/zh/guides/memory-graph.md`、`docs/zh/guides/operations.md`。
- **写入一致性自动取代**：新记忆写入后按共享实体 + 向量近邻召回同主题旧记忆，批量模型判定关系；高置信 `supersedes` 自动退役旧记忆（热/冷层，受 `protected` 与 `memory.protectImportance` 保护），`contradiction` 标记争议并退役较旧侧；观测事件 `memory_consistency`（server 渠道）；与日任务复核共用同一提示词。详见 `docs/zh/guides/memory.md`。
- **记忆锚点与检索**：`anchor_worthy` 三态（true / false / NULL 未判定），初次判 true 须经独立 `anchor_validate` 复核且 fail-closed；隐式 self 锚点按 `role="self"`/`source` 与 `self_entity_id(scope,user)` 判定，不依赖语种代词词表；锚点相关性完全本地、不调用 LLM；召回管线阈值与排序语义不硬编码，标定随 embedder 身份。详见 `docs/zh/guides/memory-anchors.md`、`docs/zh/guides/retrieval.md`。
- **LLM、提示词与质量**：`llm.client` 唯一模型出口，不发送 `role=system`（system 折叠进单条 user 消息），失败分类/重试/HTTP 分类/折叠模板单一来源 `core/llm_contract.py`，重试总尝试 ≤2 且默认仅后台启用；提示词必须打包在 wheel 内，front-matter 声明 `group`（`prompt_catalog.py` 导出 `contracts/prompts.json`），宿主覆盖后调用 `POST /api/prompts/reload` 清缓存，长驻消费方走 `prompt_loader.prompt()`；质量响应必须含 `kind`/`category`/`form`/`gates`/`evidence`/`type_checks`/`type_hits`/`dimensions`/`reasons`/`deduction`，分数由程序计算，`invalid_response` 日志只记 `reason`/`attempt`/`attempts` 与安全细节。详见 `docs/zh/guides/llm-and-prompts.md`、`docs/zh/guides/quality.md`。
- **打包与依赖**：宿主随包分发 wheel，extra 仅 `proxy`/`memory`/`server`（`memory` 用 `mem0ai[nlp]>=2.2,<3.0` 带入 spaCy），不另发 `requirements.txt`，`requirements.lock` 记录完整依赖，`tests/test_packaging_deps.py` 守卫；提示词改动同步宿主副本。
- **文档同步**：新增/修改配置键、对外接口、失败分类、提示词或契约导出时，同一次改动同步 `docs/zh/`、`docs/en/` 对应页、本文件（如需）与 `contracts/*.json`；文档结构与链接由 `scripts/check_docs.py` 校验。规则见 `.agent/rules/documentation.md`。

## 跨仓契约单一来源

- `contracts/` 是生成产物：18 个契约文件 + `manifest.json`（固定顺序 `env`、`entries`、`graph`、`data`、`prompts`、`conventions`、`config`、`api`、`tools`、`graph-protocol`、`runtime`、`memory`、`proxy`、`quality`、`summarize`、`mesh`、`observability`、`storage`），顶层 `contract_version: 1`，单文件 ≤256KB；消费方只读文件，不扫描源码。
- 全局协议、错误码与名称常量在 `core/conventions.py`（只依赖标准库）；持久化数据清单在 `core/storage.py`（`DATA_FILES`）；路由规格在 `services/rest/spec.py`、`services/mesh/api.py`、`services/proxy/proxy_routes_spec.py`；提示词与 LLM 契约在 `core/prompt_catalog.py`、`core/llm_contract.py`；观测在 `core/observability.py`；导出/校验入口在 `cli/contracts.py`。
- 导出 `agent-gateway --export-contracts --contracts-out contracts`；校验 `--check-contracts`（逐字节比对）与 `--check-config-schema`。所有权、同步清单与消费方约定见 `docs/zh/contracts.md`。

## 宿主接入契约

- 入口清单以 `contracts/entries.json` 为准：`gatewayEdge`、`memoryWorker`、`schedulerWorker`、`tokenProxy`、`summarize`、`graphIndexer`、`memorySnapshot`；启动命令 `python -c "import sys; from <module> import main; sys.exit(main())"`。
- 运行形态、extras、宿主子进程与配置来源见 `docs/zh/getting-started.md` 与 `docs/zh/configuration.md`；模型代理与协议改写见 `docs/zh/guides/token-proxy.md`；项目图与项目白名单见 `docs/zh/guides/project-graph.md`；Mesh 卡/消息/路由与安全规则见 `docs/zh/guides/mesh.md`；网页读取、搜索与 paywall 分类见 `docs/zh/guides/web-access.md`。
- 运行态与运维入口见 `docs/zh/cli.md` 与 `docs/zh/guides/operations.md`。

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
| 文档检查 | `PYTHONPATH=src .venv/bin/python scripts/check_docs.py`（链接、双语对称、结构、契约覆盖） |
| 反过拟合 | `PYTHONPATH=src .venv/bin/python scripts/check_overfitting.py` |
| 构建 | `python -m build` |
| 自检 | `agent-gateway --check` |
| 配置 schema | `agent-gateway --check-config-schema` |
| 契约校验 | `agent-gateway --check-contracts` |
| 版本检测 | `pip list --outdated` |
| 漏洞扫描 | `pip-audit`（未安装时登记降级） |

本地与 CI 执行同一组命令；CI 见 `.github/workflows/ci.yml`（Actions 由用户关闭，质量门当前以本地命令为准）。完整开发流程、测试布局与贡献指南见 `docs/zh/development.md`。

本地钩子：`git config core.hooksPath .githooks`。`pre-commit` 执行 ruff format/check、mypy、反过拟合与文档检查，`commit-msg` 校验 `类型(范围): 摘要`。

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
| 文档检查 | `PYTHONPATH=src .venv/bin/python scripts/check_docs.py` |
| 反过拟合 | `PYTHONPATH=src .venv/bin/python scripts/check_overfitting.py` |
| 运行 | `agent-gateway --check` |
| 版本检测 | `pip list --outdated` |
| 契约导出 | `agent-gateway --export-contracts` |
| 契约校验 | `agent-gateway --check-contracts` |
| 配置校验 | `agent-gateway --check-config-schema` |
| 独立自检 | `GATEWAY_HOME=$(mktemp -d) agent-gateway --check` |
| 建图 | `agent-gateway graph index --root /tmp/demo --json` |
