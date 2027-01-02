# 开发指南

本文面向参与 `agent-gateway` 开发的贡献者，说明本地环境、质量门、本地钩子、测试布局、契约同步与贡献流程。开始前建议先读[架构](architecture.md)与[跨仓契约](contracts.md)。

## 环境准备

```bash
python3 -m venv .venv
.venv/bin/pip install -e ".[dev,proxy,memory,server]"
.venv/bin/pip install ruff build
git config core.hooksPath .githooks
```

- 要求 Python 3.12 或更高版本。macOS 自带的 `python3` 可能是 Xcode 附带旧版本，请始终使用 `.venv/bin/python`。
- `dev` extra 包含 mypy 与 pip-audit；`proxy`、`memory`、`server` 分别提供模型代理、向量记忆与 HTTP/MCP 运行依赖；`memory` extra 通过 `mem0ai[nlp]` 带入 spaCy，完整解析结果记录在 `requirements.lock`。
- 运行工作区代码时设置 `PYTHONPATH=src`，避免加载旧的已安装副本；命令行入口为 `agent-gateway`（`agent_gateway.cli.minod:main`）。

## 质量门命令

| 检查 | 命令 |
| --- | --- |
| 格式化检查 | `.venv/bin/ruff format --check src tests scripts` |
| 静态检查 | `.venv/bin/ruff check src tests scripts` |
| 类型检查 | `.venv/bin/mypy` |
| 单元测试 | `PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -t .` |
| 反过拟合检查 | `PYTHONPATH=src .venv/bin/python scripts/check_overfitting.py`；扫描被忽略目录追加 `--include-ignored --p0-only --repo <目录>` 只拦截隐私 P0 |
| 文档检查 | `PYTHONPATH=src .venv/bin/python scripts/check_docs.py`（结构、链接、双语对称、契约覆盖与 DOC-20 内部标识符白名单） |
| 契约校验 | `PYTHONPATH=src .venv/bin/python -m agent_gateway.cli.minod --check-contracts` |
| 配置 schema 校验 | `PYTHONPATH=src .venv/bin/python -m agent_gateway.cli.minod --check-config-schema` |
| 契约导出 | `PYTHONPATH=src .venv/bin/python -m agent_gateway.cli.minod --export-contracts` |
| 构建 | `.venv/bin/python -m build` |
| 运行自检 | `agent-gateway --check` |
| 版本检测 | `.venv/bin/pip list --outdated` |
| 漏洞扫描 | `.venv/bin/pip-audit`（未安装时在报告中登记降级） |

`mypy` 配置位于 `pyproject.toml` 的 `[tool.mypy]`：`strict = true` 覆盖 `src`、`tests`、`scripts`，仅对 `yaml`、`mem0`、`jieba`、`onnxruntime` 设置局部 overrides。隔离自检使用临时目录，不读取机器上的真实配置与数据：

```bash
TMP=$(mktemp -d)
env -u GATEWAY_CONFIG GATEWAY_HOME="$TMP" GATEWAY_CACHE="$TMP/cache" QDRANT_PATH="$TMP/qdrant" \
  PYTHONPATH=src .venv/bin/python -m agent_gateway.cli.minod --check
```

## 本地钩子

启用 `git config core.hooksPath .githooks` 后，提交前自动执行：

- `pre-commit`：调用 `.githooks/run_checks.py`，依次执行 `ruff format --check src tests scripts`、`ruff check src tests scripts`、`mypy`、`scripts/check_overfitting.py`、`scripts/check_docs.py`、`scripts/check_ports.py`、`tests/test_platform_guard.py`、`--check-contracts` 与 `--check-config-schema`，并对存在的 `tests/eval/` 执行 `--include-ignored` 扫描；私有词表读取 `<home>/.config/utility/overfitting-denylist.txt`（可用 `GATEWAY_OVERFITTING_DENYLIST` 覆盖），不进入仓库；优先使用 `.venv/bin/` 下的工具，不存在时回退系统命令。
- `commit-msg`：调用 `.githooks/run_checks.py --commit-msg`，校验首行符合 `类型(范围): 摘要`，允许类型为 `feat`、`fix`、`refactor`、`test`、`docs`、`chore`、`perf`、`build`；`Merge ...`、`Revert ...`、`fixup! ...`、`squash! ...` 直接放行。

## 持续集成

`.github/workflows/ci.yml` 在 `ubuntu-latest`、`macos-latest`、`windows-latest` 三平台运行同一入口 `python .githooks/run_checks.py --all --build`（包含格式化、静态检查、类型检查、反过拟合、文档检查、平台门禁、契约与配置校验、全量 `unittest discover` 与 `python -m build`）。Windows 作业不依赖 bash 钩子。

GitHub Actions 可能由维护者关闭，此时以本地同一命令为准。

## 测试布局与运行

测试位于 `tests/`，按领域组织，另有 `tests/graph/`、`tests/eval/` 与 `tests/bruteforce/` 子目录：

- 认证、租户与权限：`test_auth_jwt.py`、`test_tenant_context.py`、`test_tenant_supervisor.py`、`test_principal_scope.py`、`test_scope_write_permissions.py`。
- 记忆、投影与迁移：`test_memory_graph.py`、`test_memory_projection.py`、`test_memory_snapshot.py`、`test_memory_scope.py`、`test_memory_archive_relocate.py`、`test_schema_v13_migration.py`。
- 锚点、摘要与检索：`test_anchors.py`、`test_anchor_validation.py`、`test_anchor_recall.py`、`test_anchor_auto_rejudge.py`、`test_anchor_summary.py`、`test_retrieval_pipeline.py`、`test_recall_latency.py`、`test_lexical_arm.py`。
- 外部能力与接口：`test_read_service.py`、`test_llm_client_stability.py`、`test_llm_routing.py`、`test_token_proxy.py`、`test_quality_engines.py`、`test_summarize_storage.py`、`test_mesh_router.py`、`test_server_rest.py`、`test_mcp_tool_dispatch.py`。
- 契约与边界：`test_architecture.py`、`test_config_reload_guard.py`、`test_contracts.py`、`test_contracts_sync.py`、`test_extended_contracts.py`、`test_packaging_deps.py`。

运行单个测试模块：

```bash
PYTHONPATH=src .venv/bin/python -m unittest tests.test_contracts
PYTHONPATH=src .venv/bin/python -m unittest tests.test_architecture tests.test_config_reload_guard
PYTHONPATH=src .venv/bin/python -m unittest discover -s tests/graph -t .
```

不要直接运行 `python tests/test_x.py`：测试依赖 `unittest` 发现机制与 `PYTHONPATH=src`，裸运行会导入失败或使用错误的工作区。`tests/test_architecture.py` 用 AST 检查依赖方向与配置访问边界，`tests/test_config_reload_guard.py` 禁止模块级配置/租户/路径快照与配置值默认参数，`tests/test_packaging_deps.py` 守卫 wheel extras 与 mypy 配置。

## 契约同步流程

修改配置键、对外接口、失败分类、提示词或持久化数据文件时，按以下顺序同步：

1. 更新单一来源（如 `core/config_schema.py`、路由规格、MCP 注册或提示词目录）。
2. 运行 `--export-contracts` 重导 `contracts/*.json` 与 `manifest.json`。
3. 运行 `--check-contracts` 与 `--check-config-schema` 确认无遗漏。
4. 同步更新 README 双语、`docs/{zh,en}` 与 `CLAUDE.md`；暴露给宿主配置面的键还须同步宿主仓相关文件。
5. 运行全量质量门，包括 `scripts/check_docs.py` 与契约测试。

各变更类型需要修改的具体文件与导出项见[跨仓契约](contracts.md)的变更同步清单，不要手工编辑 `contracts/*.json`。

## 工程规则摘要

- **原始正文输入**：LLM、质量门、分组、矛盾、合并与评估必须使用原始正文，禁止使用 `title`、`snippet` 等展示字段；截断必须命名预算并标注 `truncated` 或 `degraded`。
- **反过拟合**：禁止写入无评测来源的固化阈值与厂商模型名；示例使用合成中性数据与占位路径；误报通过 `scripts/overfitting-whitelist.json` 或 `overfit-allow:` 注释登记；真实私有词与本不该入库的样本只保留在本机未跟踪配置或移出仓库。
- **类型检查**：配置、REST/MCP、快照与 mesh/proxy 入参统一走 `core/types.py` 的 `JsonValue`、`BoundaryError` 与 `require_*`，禁止无理由的 `cast(Any)`、`type: ignore` 与动态访问。
- **升级一次到位**：架构与逻辑升级直接替换旧实现，不保留旧路径、兼容开关或降级配置项。
- **提示词规范**：提示词位于包内 `src/agent_gateway/prompts/<lang>/`，front-matter 声明 `group`；修改或增删提示词后重导 `contracts/prompts.json` 并同步宿主副本。
- **凭据与隐私**：密钥只从 `agent-gateway.yaml` 或受控环境变量读取，不进入源码、日志与提交；真实私人信息不得入库；删除文件优先移入废纸篓。
- **文档规范**：每页仅一个 H1、标题不跳级、围栏代码块标语言、链接有效、目录对称、中文排版规范；相关变更同步 README、`docs/{zh,en}`、`CLAUDE.md` 与契约。
- **面向人文档的内部字段检查（DOC-20）**：`scripts/check_docs.py` 扫描 `README.md`、`README.zh.md`、`docs/zh/` 与 `docs/en/` 中的小写下划线标识符。

  允许列表只从公开契约推导：

  | 契约 | 允许的标识符 |
  | --- | --- |
  | `contracts/tools.json` | 工具名与输入参数 |
  | `contracts/prompts.json` | 提示词键、分组、占位符与 front-matter 公开键 |
  | `contracts/config.json` | 配置键、环境变量与字段别名 |

  `reference/mcp-tools.md` 与 `reference/rest-api.md` 额外允许 `contracts/api.json`、`contracts/tools.json` 与 `contracts/conventions.json` 中的公开接口字段、错误码与状态值。文件名与路径按形状跳过。

  另外检查非参考页中“响应包含/响应返回/状态返回”等表述后连续列出多个反引号字段名的响应或状态字段清单，命中即报告 `DOC-20`；发现违规时输出 `path:line` 与 `DOC-20` 提示并返回非零退出码；实现细节写入 Agent 文档或代码注释。

## 贡献流程与检查清单

1. 从主干创建短生命周期分支（如 `feat/<task-slug>`、`fix/<task-slug>`），一个提交只做一件事，不混入无关重构或格式化改动。
2. 先写失败测试，再实现行为变更并验证全量质量门。
3. 同步更新测试、契约、README 双语、`docs/{zh,en}` 与 `CLAUDE.md`。
4. 提交、推送、合并与改写历史前取得明确授权；提交信息使用 `类型(范围): 摘要`，正文说明原因与影响。
5. 不提交临时环境、依赖目录、本地配置、凭据与验证数据。

提交 Pull Request 前逐项确认：

- [ ] 变更范围聚焦，提交信息符合规范。
- [ ] 新增或修改的行为有对应测试，修复有回归测试。
- [ ] `ruff format --check src tests scripts`、`ruff check src tests scripts` 与 `.venv/bin/mypy` 通过。
- [ ] `PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -t .` 通过。
- [ ] `scripts/check_overfitting.py` 与 `scripts/check_docs.py` 通过。
- [ ] 如有契约变化，已运行 `--export-contracts`、`--check-contracts` 与 `--check-config-schema` 并提交生成文件。
- [ ] 文档、README 双语、`CLAUDE.md` 与跨仓契约同步完成。
- [ ] 隔离 `--check` 与 `python -m build` 通过。
- [ ] 未提交凭据、私人信息、临时环境或无关生成物。

## 许可证

本项目使用 MIT 许可证，详见仓库根目录的 [LICENSE](../../LICENSE)。参与贡献即表示同意在 MIT 许可证下发布你的改动；评审围绕代码与事实展开。

## 相关文档

- [架构说明](architecture.md)
- [跨仓契约](contracts.md)
- [运维操作](guides/operations.md)
- [故障排查](troubleshooting.md)
- [配置指南](configuration.md)
