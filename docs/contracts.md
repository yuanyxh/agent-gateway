# 跨仓契约维护手册

本文面向维护 `agent-gateway` 与消费跨仓契约的宿主/服务开发者，说明 `contracts/*.json` 的所有权、生成边界、同步清单与本地门禁。开始修改前，先确认目标仓为 `agent-gateway` 且已安装项目虚拟环境依赖；跨仓变更需同时通知消费方同步。

## 契约所有权与依赖边界

- `contracts/` 是 `agent-gateway` 拥有的生成产物。`src/agent_gateway/core/conventions.py` 只依赖标准库，持有全局协议、错误码与跨仓常量；`src/agent_gateway/cli/contracts.py` 持有契约清单、manifest、导出与逐字节校验入口。
- 契约构建器只读取本仓真实实现、路由规格、注册表与提示词目录；服务层不得反向依赖契约构建器。依赖方向保持 `core/ ← services/* ← services/mcp/`，契约构建器位于 `cli/`，可由两者取数但不得被领域服务导入。
- 消费方（宿主、workspace 服务端及任何外部集成方）只读 `contracts/*.json`，不扫描源码，也不把生成文件当作源码真源。`agent-gateway` 负责导出并提交契约；消费方按版本校验和分支处理。
- 跨仓共享的单一来源常量：
  - `core/conventions.py`：`CONTRACT_VERSION`、`CONFIG_FILE_NAME`、`CONFIG_FILE_ENV`、`GATEWAY_HOME_ENV`、`GATEWAY_CACHE_ENV`、错误码注册表与状态枚举。
  - `core/storage.py`：`DATA_FILES`、`MEMORY_SCHEMA_VERSION`、`MEMORY_SCHEMA_MIGRATIONS`、`MEMORY_SNAPSHOT_DIR`；配置文件名复用 `CONFIG_FILE_NAME`。
  - `core/config_schema.py`：全部配置键、owner、env 映射与默认值；默认值常量集中在 `core/config_defaults.py`，由 schema 与运行时共用；`core/config_loader.py` 直接使用 `CONFIG_FILE_NAME` / `CONFIG_FILE_ENV`。
  - `services/rest/spec.py`（`services/rest/routes.py` 为 edge handler；`services/mcp/server_rest_spec.py` 仅为兼容重导出）、`services/mesh/api.py`、`services/proxy/proxy_routes_spec.py`：HTTP 路由规格。
  - `services/memory/snapshot.py`：快照 schema、分片、校验字段清单与 CLI 常量（以 `memory_contract.py` 导出到 `memory.json` / `data.json` / `api.json`）。
  - `core/prompt_catalog.py` 与 `src/agent_gateway/prompts/`：提示词清单、分组与文件指纹。
  - `core/llm_contract.py`：LLM 失败分类、重试常量、HTTP 状态分类与系统提示词折叠模板（以 `prompts.json` 的 `llm` 段导出）。
- 源码中的配置文件名与环境变量名不得再散落独立字面量；测试夹具与说明文档可保留示例值。新增共享名称时先落到 `core/conventions.py`，再由实现与契约构建器引用。

## 契约清单与 manifest 顺序

`contracts/` 固定包含 17 个契约文件和 1 个 `manifest.json`。每个契约文件顶层带 `contract_version: 1`，单个契约文件不得超过 256 KB（262144 字节）。`manifest.json` 按以下固定顺序列出契约名、文件名与版本：

| 顺序 | 契约名 | 文件 | 主要来源 |
| --- | --- | --- | --- |
| 1 | `env` | `env.json` | 源码环境变量扫描与 standalone `env_builder` |
| 2 | `entries` | `entries.json` | `cli/contracts.py` 的 `ENTRIES` |
| 3 | `graph` | `graph.json` | `services/graph/constants.py` |
| 4 | `data` | `data.json` | `core/storage.py` 与 `cli/memory_contract.py` |
| 5 | `prompts` | `prompts.json` | `core/prompt_catalog.py`、`prompt_loader.py`、`llm/client.py`、`core/llm_contract.py` |
| 6 | `conventions` | `conventions.json` | `core/conventions.py` |
| 7 | `config` | `config.json` | `core/config_schema.py` 与 `core/config.py` |
| 8 | `api` | `api.json` | `cli/api_contract.py`、REST/mesh/proxy 路由规格 |
| 9 | `tools` | `tools.json` | `cli/tools_contract.py` 与 MCP 注册 |
| 10 | `graph-protocol` | `graph-protocol.json` | `cli/runtime_contracts.py` |
| 11 | `runtime` | `runtime.json` | `cli/runtime_contracts.py` 与 `core/daemon.py` |
| 12 | `memory` | `memory.json` | `cli/memory_contract.py` |
| 13 | `proxy` | `proxy.json` | `cli/proxy_contract.py` 与 `proxy_routes_spec.py` |
| 14 | `quality` | `quality.json` | `cli/quality_contract.py` |
| 15 | `summarize` | `summarize.json` | `cli/summarize_contract.py` |
| 16 | `mesh` | `mesh.json` | `cli/mesh_contract.py` 与 mesh 模型/路由 |
| 17 | `observability` | `observability.json` | `core/observability.py`（渠道/事件/字段/隐私/trace/错误词表单一来源） |

`observability.json` 覆盖 `server`、`llm_client`、`token_proxy`、`quality`、`graph`、`summarize_error`、`retrieval_trace`、`swift_debug_llm` 8 个渠道的事件与字段，声明普通事件禁止字段、按事件白名单的受控 trace 字段（仅内部保留，不得进入 API/工具）、`X-Trace-Id` 追踪规格与错误词表；`conventions/proxy/memory/quality/graph-protocol` 的 logging 字段由它派生，不再手写第二份表。

`manifest.json` 本身不算契约文件，但随 `contracts/` 一并生成与校验。

## 导出与校验命令

在仓库根目录执行；`.venv/bin/python` 与 `PYTHONPATH=src` 确保使用工作区源码而不是旧安装副本。

```bash
PYTHONPATH=src .venv/bin/python -m agent_gateway.cli.minod --export-contracts --contracts-out contracts
PYTHONPATH=src .venv/bin/python -m agent_gateway.cli.minod --check-contracts
PYTHONPATH=src .venv/bin/python -m agent_gateway.cli.minod --check-config-schema
```

隔离配置文件与数据目录运行自检：

```bash
TMP=$(mktemp -d)
env -u GATEWAY_CONFIG GATEWAY_HOME="$TMP/home" GATEWAY_CACHE="$TMP/cache" QDRANT_PATH="$TMP/qdrant" \
  PYTHONPATH=src .venv/bin/python -m agent_gateway.cli.minod --check
```

修改契约或代码后，运行完整门禁（首次运行 unittest 前可不需要创建目录，测试会自行隔离）：

```bash
.venv/bin/ruff format --check src tests scripts
.venv/bin/ruff check src tests scripts
.venv/bin/mypy
PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -t .
PYTHONPATH=src .venv/bin/python scripts/check_overfitting.py
PYTHONPATH=src .venv/bin/python -m agent_gateway.cli.minod --check-contracts
```

`--export-contracts` 写入已生成文件；`--check-contracts` 只在临时目录重新导出并逐字节比较，不修改 `contracts/`，发现缺失、差异或多余文件时返回非零。

## 变更同步清单与门禁

先按变更类型定位必须同步的文件与契约，再执行统一门禁。

| 变更类型 | 必须同步修改 | 导出/契约与门禁 |
| --- | --- | --- |
| 新增或修改配置键 | `core/config.py` 的 accessor 与 `_YAML_FALLBACKS`；`core/config_schema.py` 登记键、类型、owner、env 与默认值，默认值常量同步 `core/config_defaults.py`；如暴露给 utility 配置面，另同步宿主 `default-config.yaml`、`ConfigTypes`、`SettingsCatalog`、表单、双语 i18n 与 README | 重导 `config.json`；`--check-config-schema`；`--check-contracts`；README 双语与 `CLAUDE.md`；utility 侧测试 |
| 新增或修改 HTTP 路由 | 对应规格模块（`services/rest/spec.py` / `mesh/api.py` / `proxy_routes_spec.py`）与真实 handler（`services/rest/routes.py` 等）；`cli/api_contract.py` 的路由元数据、错误码与状态码；新错误码先登记 `core/conventions.py` | 重导 `api.json`；错误码契约测试；路由规格/handler 一致性测试 |
| 新增或修改 MCP 工具 | 服务端工具注册与 schema；`cli/tools_contract.py` 从真实注册内省；默认值同步 `core/tool_defaults.py`；错误码登记 conventions | 重导 `tools.json`；工具契约测试与默认值同源测试 |
| 新增、重命名或删除错误码/状态枚举 | `core/conventions.py` 的 `ERROR_NAMESPACES`、`DOMAIN_STATUSES` 与导出常量；所有引用该码的契约构建器与端点 | 重导 `conventions.json` 以及受影响的 `api.json`/`memory.json`/`proxy.json`/`quality.json`/`summarize.json`/`mesh.json`；契约测试 |
| 新增或修改持久化数据文件/迁移 | `core/storage.py` 的 `DATA_FILES` 与迁移注册表；真实读写路径；需要归档时同步快照目录常量与宿主备份约定 | 重导 `data.json`，涉及记忆时同步 `memory.json`；数据契约测试 |
| 新增或修改记忆快照格式/目录/错误码 | `services/memory/snapshot.py` 的 schema、manifest 字段、分片、CLI 与错误码；`cli/memory_contract.py`、`cli/contracts.py` 的 data 段与 `services/rest/spec.py`；`core/conventions.py` | 重导 `memory.json`/`data.json`/`api.json`；快照往返、续跑、锁与错误码回归；`--check-contracts` |
| 新增或修改提示词 | 包内 `src/agent_gateway/prompts/<lang>/` 文件及 front-matter `group`；`core/prompt_catalog.py` 校验；宿主 `Sources/Gateway/prompts/` 副本 | 重导 `prompts.json`（含真实 SHA-256、语言集合与 `group_metadata` id/order/runtime）；提示词契约测试 |
| 新增或删除宿主入口 | `cli/contracts.py` 的 `ENTRIES` 与目标模块同步 `main()`；确保入口可由 `sys.exit(main())` 返回退出码 | 重导 `entries.json`；`test_contracts_sync.py` 与入口契约检查 |
| 修改记忆锚点判定或自动重判 | `services/memory/anchor_validation.py` 三态（显式 false/0 → 0，完整通过 → 1，缺失/None gate、空理由、缺来源、未得出结论 → NULL）；`services/memory/anchor_rejudge.py` 有界常量、重试元数据与 `consolidate.py` 小时 tick；启动/召回告警提示自动重判而非手动回填 | README 双语、`CLAUDE.md`、`memory.json`/`config.json` 相关导出检查；`--check-contracts`；锚点与自动重判回归 |
| 修改召回性能路径或热层元数据写入 | 保持召回阈值、融合权重与排序语义不变；热层元数据统一经 `_update_metadata` 直写 Qdrant `set_payload`（过滤身份键、UTC `updated_at`），无 `vector_store` 返回 False，不回退 mem0 `update`；查询嵌入缓存、重排线程、锚点与扩展并行 | README 双语、`CLAUDE.md`；`--check-contracts` 与全量门禁；L3 对比 trace 与 handler 隐藏耗时 |
| 修改 LLM 传输策略或失败分类 | `core/llm_contract.py` 的失败分类/重试/HTTP 状态分类/提示词折叠模板；`llm/client.py` 的 `FailureKind`、`RetryPolicy`（总尝试 ≤2、仅后台 `BACKGROUND_RETRY`）、`llm.timeout` + 分阶段 `httpx.Timeout` 与结构化日志；`services/rest/routes.py` 的 `background`/`kind` 字段；Swift `OpenAIClient` 与 `LLMCallPolicy` 同步同名分类与策略 | 重导 `api.json`/`prompts.json`/`config.json`/`env.json` 并同步 utility `Sources/Gateway/`；LLM 稳定性与 REST 路由回归；README 双语、`CLAUDE.md` 与 utility `llm-and-prompts.md` 同步 |
| 修改质量评分响应校验或失败日志 | `services/quality/engines.py` 的 `invalid_response` 分支日志固定字段（`reason`、`attempt/attempts`、安全细节，不含正文/原始响应）；重试、返回与错误码保持不变 | `quality.json`/`contracts` 检查（如字段变化）、README 双语与 `CLAUDE.md`；质量引擎与日志防泄漏测试 |
| 修改类型边界或动态访问门禁 | 共享 `core/types.py` 的 `JsonValue`/`BoundaryError`/`require_*` 与边界解析；`pyproject.toml` mypy `strict` 配置；utility `ConfigValue`/Codable DTO 与 `scripts/dynamic-access-allowlist.txt` | 两仓全量门禁（`.venv/bin/mypy`、`check-dynamic-access.py`）、`CLAUDE.md`/`AGENTS.md` 同步；不新增 `cast(Any)`/`type: ignore`/动态访问 |
| 调整打包 extras 或依赖 | `pyproject.toml` 的 extras（`memory` 使用 `mem0ai[nlp]>=2.2,<3.0` 带入 spaCy）、`requirements.lock` 与 `tests/test_packaging_deps.py`；不另发 `requirements.txt` | 重新冻结锁文件、wheel METADATA 检查、`pip check`、完整门禁与 README 双语/`CLAUDE.md` 同步 |
| 修改租户上下文、配置读取或重载机制 | `core/tenant.py` 的 `TenantContext`/resolver/root 校验与 `tenant_invalid`；`core/config.py` context-aware accessor 与 `core/settings.py` 的 `from_config(context)`；禁止模块级配置/租户/路径快照与配置值默认参数（`tests/test_config_reload_guard.py`）；proxy/quality/usage 按租户 root 隔离并写 `tenant_id`/`user_id` | `tests/test_tenant_context.py`、`test_config_reload_guard.py`、proxy/usage/config 回归；`observability.json` 可选字段变化经 `--check-contracts` 校验 |
| 新增或修改项目注册表 / 路径白名单 | `core/project_registry.py`、租户配置 `projects` 键、`services/graph/{tools,refresh}.py` 与 memory 图工具、MCP `project_id` 参数、`config_schema.py` | 重导 `config.json`/`tools.json`/`observability.json`；`tests/test_project_registry.py` 与契约检查 |
| 新增或修改模型路由或别名 | `llm/client.py` 的 `resolve_llm_target`（`llm.*` 目标）、token-proxy `proxy_config._match_provider`（`models` 精确匹配 → provider `aliases` → 默认 provider）与 `proxy_provider.aliases_of`、`config_schema.py` 的 provider `aliases`、usage `requested_model` | 重导 `config.json`/`proxy.json`/`observability.json`；`tests/test_llm_routing.py`、`tests/test_token_proxy.py` 与全量门禁 |
| 新增或修改认证、读写权限或限流 | `core/principal.py` 的 `Principal`/`ScopeRef`/`ScopeFilter`；`core/auth.py` 的 `local`/`jwt` 分支与 JWKS 缓存（`local` 携带 `Authorization` 返回 401 `unauthorized`，`auth_denied` reason=`unexpected_authorization`）、`core/access.py`（`is_admin`/`require_admin`/`require_scope_write`）、`core/rate_limit.py`；`config_schema.py` 的 `server.auth.jwt.jwks*`/`server.auth.members`；`conventions.py` 的 `scope_forbidden`/`rate_limited`；`cli/api_contract.py` 的 `authentication` 段 | 重导 `conventions.json`/`config.json`/`api.json`/`observability.json`；`tests/test_scope_write_permissions.py`、`tests/test_auth_jwt.py`、`tests/test_proxy_multitenant_auth.py` 与全量门禁 |
| 新增或修改记忆图谱 schema、迁移或跨 scope promotion | `core/storage.py` 的 `MEMORY_SCHEMA_VERSION`/迁移注册表；`services/memory/self_migration_v13.py`、`self_migration.py`、`scope_store.py`、`promotion.py`；`services/rest/spec.py` 与 `services/rest/routes.py` 的 `/api/memories/promote`、`/api/memory/network/promote`；`cli/minod.py` 的 `memories promote`；`conventions.py`/`cli/memory_contract.py` | 重导 `memory.json`（`memory_schema_version`/`schema_version_of_sqlite`）、`api.json`、`conventions.json`（lock/db 路径）；`tests/test_schema_v13_migration.py`、`tests/test_scope_write_permissions.py`、`tests/test_promotion_api.py` 与全量门禁；README 双语与 `CLAUDE.md` |
| 新增或修改多租户监督进程或 IPC 契约 | `services/supervisor/tenant_supervisor.py`、`services/ipc/`（协议/传输/客户端/错误）、`services/edge/server.py` 与 `services/proxy/token_proxy.py` 的租户表加载与身份绑定；`cli/minod.py` 的 `tenants validate`、`members list|add|remove`、`supervisor run`；`services/memory/worker.py`/`services/scheduler/worker.py` 单租户守卫 | 重导 `entries.json`/`runtime.json`/`config.json`/`api.json`（如受影响）；`tests/test_tenant_supervisor.py` 与全量门禁 |
| 新增或修改项目声明式配置或状态目录契约 | `core/project_config.py`（`<project_root>/.agent-gateway/config.json`，v1/v2）、`core/project_registry.py`（`projects.json` 无 `scope_id`）、`services/graph/refresh.py` 与 memory 图工具；`cli/runtime_contracts.py` 构建 `graph-protocol.json` 的 `project_config`/`state_dir`（`tenant_default`、`resolution_order`、相对路径解析）与 `files`（`refresh_lock`）；`conventions.py` 中租户项目状态路径、`observability.json` graph 渠道日志路径 | 重导 `graph-protocol.json`/`conventions.json`/`observability.json` 并同步 utility `Sources/Gateway/`；`tests/test_project_registry.py`、`tests/test_project_config.py` 与全量门禁 |

通用门禁：改变对外契约、配置键、失败分类、提示词或错误码时，同一次改动更新 README 双语、`CLAUDE.md`、受影响的 `contracts/*.json` 与本文件；提交前必须通过 ruff format/check、mypy、全量 unittest、`check_overfitting.py`、`--check-contracts`、`--check-config-schema` 与隔离 `--check`。不要提交生成物之外的临时环境、日志或未登记数据文件。

## 消费方约定

消费方只读取契约文件并按版本协商，不扫描源码。

- 消费方只读取 `contracts/*.json` 并按顶层 `contract_version` 协商；不要在运行时扫描 `src/` 推断路由、工具、配置键或数据文件。
- 消费方更新前先比对 `contracts/manifest.json` 的顺序与版本；发现 `--check-contracts` 差异时由 `agent-gateway` 侧重导，不允许手工编辑生成文件。
- 契约 JSON 使用 UTF-8、2 空格缩进、末尾换行；错误码必须能在 `conventions.json` 中找到命名空间与 HTTP 状态映射。
- 宿主归档、配置写入与提示词副本同步以 `contracts/data.json`、`contracts/config.json` 与 `contracts/prompts.json` 为唯一输入；跨仓契约变更完成后由宿主侧重新运行其契约校验与测试。
