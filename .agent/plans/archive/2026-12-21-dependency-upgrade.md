# 任务计划：agent-gateway 开发环境依赖升级（非破坏性）

状态：done
更新：2026-12-21
分支：当前工作树（不提交、不推送）

## 目标

仅升级本仓开发 `.venv` 的非破坏性依赖（补丁 / 次要版本），三批依次执行并逐批全量验证，更新 `.agent` 记录。

## 非目标

- 不升级主版本（posthog 7.x、cryptography 50.x、sse-starlette 3.x、flatbuffers 25.x、huggingface_hub 1.x、protobuf 6.x、tokenizers 0.x、tree-sitter 0.26.x 保持原版本）
- 不提交、不推送、不改历史
- 不触碰宿主生产 venv 生产 venv，不写生产数据
- 不改业务代码与 `pyproject.toml`

## 验收

- 每批安装后：unittest 全量、ruff format/check、check_overfitting、隔离 `--check`、contracts diff 全部通过
- `.agent/upgrades.md` 记录扫描日期 2026-12-21、命令、候选项与决策、阻断项
- `.agent/decisions.md` 与 `.agent/status.md` 更新
- mesh 回执回报每批实际升/降/保持的版本、测试数与失败回滚情况

## 约定

| 日期 | 约定 | 来源 |
| --- | --- | --- |
| 2026-12-21 | 已授权升级非破坏性依赖；批次用精确版本安装，失败回滚该批并停止下一批 | mesh 任务 9d73748326f543d1bdeb26486b121a95 |
| 2026-12-21 | 只改开发 `.venv` 与 `.agent` 记录 | mesh 任务 9d73748326f543d1bdeb26486b121a95 |

## 步骤

| 编号 | 步骤与依赖 | 状态 | 证据 |
| --- | --- | --- | --- |
| S1 | 基线验证 | 完成 | unittest 1332 OK (skipped=1)；ruff 399 files；overfitting 458 files 0 findings；check passed；contracts diff 0；pip check ok |
| S2 | 批 1 安全补丁安装与验证 | 完成 | filelock 4.7.0 / lxml-html-clean 0.4.8 / lxml 6.2.1；全量验证退出码 0 |
| S3 | 批 2 补丁安装与验证 | 完成 | PyYAML/numpy/pydantic/pydantic_core/qdrant-client 及补丁传递依赖（新增 python-dotenv 1.2.4）；全量验证退出码 0 |
| S4 | 批 3 次版本安装与验证 | 完成 | httpx/mcp/mcp-types/uvicorn/starlette/trafilatura/fastembed/backports.zstd 及 minor 传递依赖（新增 pydantic-settings 2.16.4、babel 2.19.0）；全量验证与专项冒烟通过 |
| S5 | 更新 `.agent/upgrades.md`、`decisions.md`、`status.md`、`backlog.md` | 完成 | 已写入本次分批版本、验证、阻断项与待办 |
| S6 | 记忆写入与 mesh 回复 | 完成 | remember + service_send |

## 偏移记录

| 日期 | 变更与类型 | 原因 | 影响与决定 |
| --- | --- | --- | --- |
| 2026-12-21 | 批 3 额外纳入 babel 2.19.0 | babel 位于生产 constraints 且为 courlan 运行时传递依赖（次要更新） | 已纳入批 3 并验证通过 |

## 交接

- 当前位置：S6 完成（全部步骤完成）
- 下一步动作：无；主版本与 dev-only 升级项已登记 `.agent/backlog.md`
- 未决问题：无
