# 跨仓契约

`contracts/` 是 `agent-gateway` 对外承诺的协议与数据结构。本文面向维护契约的本仓开发者与消费契约的宿主开发者，说明契约清单、导出校验命令、单一来源常量与变更同步流程。

## 谁读契约与为什么

- 消费方（宿主、服务端与外部集成）只读取 `contracts/*.json`，不扫描 `src/` 推断配置键、路由、工具或数据文件；源码重构不应破坏消费方。
- `agent-gateway` 负责导出并提交契约文件，消费方按每个契约顶层的版本号（当前为 1）协商；遇到未知版本应拒绝加载并提示升级，而不是猜测字段含义。
- `contracts/` 是生成产物，禁止手工编辑；所有变更走源码单一来源加导出命令，并由 `--check-contracts` 做逐字节校验。
- `manifest.json` 按固定顺序列出 19 个契约文件的名称、文件名与版本；manifest 本身也参与生成与校验。

## 契约清单

| 顺序 | 名称 | 文件 | 用途 |
| --- | --- | --- | --- |
| 1 | `env` | `env.json` | 源码与独立启动环境使用的环境变量名清单 |
| 2 | `entries` | `entries.json` | 宿主按模块名启动的入口清单（edge、worker、代理、摘要、图索引、快照） |
| 3 | `graph` | `graph.json` | 项目图协议、语言支持与状态常量 |
| 4 | `data` | `data.json` | 持久化数据文件清单（所有者、类型、是否归档）与 schema 迁移表 |
| 5 | `prompts` | `prompts.json` | 提示词清单、语言、分组、指纹与 LLM 传输常量 |
| 6 | `conventions` | `conventions.json` | 全局协议版本、错误码、状态枚举与跨仓常量 |
| 7 | `config` | `config.json` | 配置键、所有者、可写范围、env 映射与默认值 |
| 8 | `api` | `api.json` | REST、Mesh 与代理路由、方法、错误码与健康端点 |
| 9 | `tools` | `tools.json` | MCP 工具名、输入 schema 与错误码 |
| 10 | `graph-protocol` | `graph-protocol.json` | 图查询与索引协议、状态目录与路径解析规则 |
| 11 | `runtime` | `runtime.json` | 运行态状态文件字段与服务端口规范 |
| 12 | `memory` | `memory.json` | 记忆 schema 版本、快照校验字段与记忆相关常量 |
| 13 | `proxy` | `proxy.json` | 模型代理路由、协议转换、用量与配置契约 |
| 14 | `quality` | `quality.json` | 质量评分输入、输出字段、形态枚举与日志字段 |
| 15 | `summarize` | `summarize.json` | 每日摘要配置、流水线阶段与错误字段 |
| 16 | `mesh` | `mesh.json` | Mesh 卡片、消息、路由、错误码与状态映射 |
| 17 | `observability` | `observability.json` | 观测渠道、事件字段、隐私约束、trace 与错误词表 |
| 18 | `storage` | `storage.json` | 窄腰领域契约、13 个按能力定义的存储端口、本地参考适配器预算标定、诊断字段与观测事件声明 |
| 19 | `maintenance` | `maintenance.json` | 统一维护协议的阶段分类、阶段与适配层清单、预算、错误码与事件 |

每个契约文件顶层带版本号 1，单个文件不超过 256 KB（262144 字节）；JSON 使用 UTF-8、2 空格缩进与末尾换行。`observability.json` 汇总各服务的日志与观测约定，其余契约中的日志字段由它派生。

## 导出与校验

在仓库根目录执行，确保使用工作区源码：

```bash
PYTHONPATH=src .venv/bin/python -m agent_gateway.cli.minod --export-contracts
PYTHONPATH=src .venv/bin/python -m agent_gateway.cli.minod --export-contracts --contracts-out contracts
PYTHONPATH=src .venv/bin/python -m agent_gateway.cli.minod --check-contracts
PYTHONPATH=src .venv/bin/python -m agent_gateway.cli.minod --check-config-schema
```

- `--export-contracts [--contracts-out DIR]` 写入生成文件，默认输出到 `./contracts`。
- `--check-contracts` 在临时目录重新导出并与仓库 `contracts/` 逐字节比对，不修改已提交文件；缺失、差异或多余文件时返回非零。
- `--check-config-schema` 扫描源码，报告读取了但未登记在 `core/config_schema.py` 的配置键。

## 单一来源常量

| 来源模块 | 持有内容 |
| --- | --- |
| `core/conventions.py` | `CONTRACT_VERSION`、文件名与环境变量名、错误码注册表、状态枚举、观测安全常量（只依赖标准库） |
| `core/storage.py` | 持久化文件清单 `DATA_FILES`、记忆 schema 版本与迁移表、快照目录 |
| `core/config_schema.py` 与 `core/config_defaults.py` | 全部配置键、所有者、env 映射与默认值；检索、搜索与质量默认值 |
| `services/rest/spec.py`（`routes.py` 为 edge handler） | REST 路由规格与边界处理 |
| `services/mesh/api.py` | Mesh 路由规格与错误码到 HTTP 状态的映射 |
| `services/proxy/proxy_routes_spec.py` | 模型代理路由规格 |
| `services/memory/snapshot.py` | 快照 schema、分片与校验字段清单及 CLI 常量 |
| `core/prompt_catalog.py` 与 `src/agent_gateway/prompts/` | 提示词清单、分组、指纹与基线语言校验 |
| `core/llm_contract.py` | LLM 失败分类、重试常量、HTTP 状态分类与系统提示词折叠模板 |
| `core/observability.py` | 观测渠道、事件字段、隐私词表、受控 trace 字段与错误词表 |
| `cli/contracts.py` | 契约清单、manifest、入口清单、导出与逐字节校验入口 |
| `core/storage_ports.py` 与 `services/storage/budgets.py` | 13 个端口的能力协商、失败语义、标定预算与端口观测事件发点 |

## 变更同步清单

| 变更类型 | 必须同步修改 | 导出与校验 |
| --- | --- | --- |
| 配置键 | `core/config.py` accessor；`core/config_schema.py` 登记键、类型、所有者、env 与默认值；默认值放 `core/config_defaults.py`；暴露给宿主的键另同步宿主配置面 | 重导 `config.json`；`--check-config-schema`；`--check-contracts`；双语文档 |
| HTTP 路由 | `services/rest/spec.py`、`services/mesh/api.py` 或 `services/proxy/proxy_routes_spec.py` 与真实 handler；`cli/api_contract.py` 元数据；新错误码先登记 `core/conventions.py` | 重导 `api.json` 与 `conventions.json`；路由规格与 handler 一致性测试 |
| MCP 工具 | 工具处理器与共享注册表；`cli/tools_contract.py` 的 schema 与错误码 | 重导 `tools.json`；工具注册测试 |
| 错误码 | 先在 `core/conventions.py` 的命名空间登记并给出 HTTP 状态；再在路由、工具或模块中使用 | 重导 `conventions.json` 及引用它的契约 |
| 数据文件 | `core/storage.py` 的 `DATA_FILES` 与归档属性；宿主归档清单 | 重导 `data.json`；宿主归档同步 |
| 记忆快照 | `services/memory/snapshot.py` 的 manifest、校验字段与 REST 字段 | 重导 `memory.json`、`data.json`、`api.json`；快照往返测试 |
| 提示词 | 包内 `prompts/<lang>/` 文件与 front-matter `group`；`core/prompt_catalog.py`；LLM 相关常量 | 重导 `prompts.json`；同步宿主提示词副本 |
| 宿主入口 | 模块同步 `main()`；`cli/contracts.py` 入口清单 | 重导 `entries.json`；入口契约测试 |
| 锚点判定与记忆检索 | 判定三态、校验 gate、自动重判、召回与热层写入逻辑 | 重导 `memory.json`；重跑锚点与召回回归 |
| LLM 传输 | `core/llm_contract.py` 的失败分类、重试与折叠模板；客户端调用方 | 重导 `prompts.json` 的 `llm` 段；传输稳定性测试 |
| 质量评分 | `services/quality/engines.py` 注册与字段校验；`cli/quality_contract.py` | 重导 `quality.json`；质量契约测试 |
| 认证与权限 | `core/auth.py`、`core/principal.py`、`core/access.py`、`core/rate_limit.py` 与错误码 | 重导 `conventions.json`、`api.json`；认证与权限测试 |
| schema 迁移 | `core/storage.py` 迁移表与备份语义；`services/memory/store.py`；迁移脚本 | 重导 `data.json`、`memory.json`；迁移与备份测试 |
| 项目配置与图协议 | `core/project_config.py`、`core/project_registry.py`、`core/project_paths.py`、图解析器与常量 | 重导 `graph-protocol.json`、`conventions.json`、`graph.json`；项目配置测试 |
| 存储端口与 wiki | `core/storage_ports.py`、`services/storage/` 的 13 个本地参考适配器、预算标定与观测发点、wiki 落盘与编译缓存 | 重导 `storage.json`、`tools.json`、`observability.json`；双租户隔离矩阵与端口契约测试 |

通用门禁：改变对外契约、配置键、失败分类、提示词或错误码时，同一次改动更新 README 双语、`docs/{zh,en}`、`CLAUDE.md` 与受影响的契约，并通过 `ruff`、`mypy`、全量测试、`check_overfitting.py`（含对 `tests/eval/` 的 `--include-ignored` 扫描与本机私有词表）、`check_docs.py`、`--check-contracts`、`--check-config-schema` 与隔离 `--check`。

## 文档检查脚本

`scripts/check_docs.py` 在本地钩子与 CI 中校验文档树：

- 站内相对链接目标存在且无断链，跨语言链接路径正确。
- 文档目录结构对称、文件名同构。
- 每页只有一个 H1，标题层级不跳级，同页标题不重复，围栏代码块带语言标注，无行尾空格，标题/表格/列表/代码块前后留空行。
- `reference/mcp-tools.md` 覆盖 `contracts/tools.json` 全部工具；`reference/rest-api.md` 覆盖 `contracts/api.json` 全部路由；`docs/{zh,en}/README.md` 链接到该语言树中的每个文档；根 README 分别指向对应语言入口。

运行方式：

```bash
PYTHONPATH=src .venv/bin/python scripts/check_docs.py
```

退出码 0 表示通过，非零表示存在链接、结构或覆盖问题。

## 消费方约定

- 只读取 `contracts/*.json` 并按顶层版本号协商；不要在运行时扫描源码推断契约内容。
- 更新前比对 `contracts/manifest.json` 的顺序与版本；发现校验差异时由本仓重导，不允许手工修补生成文件。
- 契约使用 UTF-8、2 空格缩进与末尾换行；错误码必须能在 `conventions.json` 中找到命名空间与 HTTP 状态映射。
- 宿主归档、配置写入与提示词副本分别以 `contracts/data.json`、`contracts/config.json` 与 `contracts/prompts.json` 为唯一输入；本仓契约更新后，消费方重新运行自身契约校验与测试。
- 遇到未知顶层版本号时拒绝加载并提示升级。

## 相关文档

- [架构说明](architecture.md)
- [开发指南](development.md)
- [配置指南](configuration.md)
- [运维操作](guides/operations.md)
- [契约清单 manifest](../../contracts/manifest.json)
