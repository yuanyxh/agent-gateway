# 任务计划：agent-gateway 主版本依赖逐项升级

状态：done
更新：2026-12-21
分支：当前工作树（不提交、不推送）

## 目标

对上一轮保留的主版本/上限阻断项逐项核查并升级对本仓无破坏性影响的项；每项独立安装与全量验证，失败立即回滚并停止后续项；更新 `.agent` 记录与回报。

## 非目标

- 不升级持续被上游约束阻断的 protobuf 7.x、tokenizers 1.0.0，不强行修改依赖约束
- 保持孤儿 jusText 3.0.2 不动
- 不提交、不推送、不触碰宿主生产 venv 与生产数据
- 不改动无关业务代码

## 验收

- 每项升级后：unittest 1332+ OK（skipped=1）、ruff format/check、check_overfitting、隔离 `--check`、contracts diff、`pip check`、`pip-audit` 全部通过
- 专项冒烟：huggingface_hub（fastembed 离线缓存/嵌入）、posthog（mem0 导入初始化/遥测禁用）、cryptography（mcp/JWT）、sse-starlette（MCP SSE/streamable HTTP 启停与工具列表/shutdown）、flatbuffers（onnxruntime/fastembed/rerank）、tree-sitter（图解析测试）
- `pyproject.toml` 的 tree-sitter 约束更新为 `>=0.27,<0.28`
- `.agent/upgrades.md`、`decisions.md`、`status.md`、`backlog.md` 与本计划更新

## 约定

| 日期 | 约定 | 来源 |
| --- | --- | --- |
| 2026-12-21 | 仅改开发 `.venv` 与必要 manifest/文档；每项一个回滚点，失败立即回滚并停止后续项 | mesh 任务 0de8fd4c2a374f8b80bd880a280bc3d2 |
| 2026-12-21 | 主版本项按 huggingface_hub、posthog、cryptography、sse-starlette、flatbuffers 顺序逐项验证，再处理 tree-sitter 与 pyproject 约束 | mesh 任务 0de8fd4c2a374f8b80bd880a280bc3d2 |

## 步骤

| 编号 | 步骤与依赖 | 状态 | 证据 |
| --- | --- | --- | --- |
| S1 | 基线与约束核查、回滚点冻结 | 完成 | 142 包冻结；基线 1332 OK；grammar `~=0.22/0.23/0.24` 允许 0.27.0；protobuf/tokenizers 阻断与 jusText 孤儿已核对 |
| S2 | huggingface_hub==2.8.0 安装与验证 | 完成 | 全量验证通过；fastembed 离线嵌入 shape (3,384) 顺序/维度通过 |
| S3 | posthog==8.19.1 安装与验证 | 完成 | 全量验证通过；mem0 导入/初始化与 Posthog 桩未构造、遥测禁用通过 |
| S4 | cryptography==51.0.1 安装与验证 | 完成 | 全量验证通过；PyJWT RS256/ES256 与 mcp 导入通过 |
| S5 | sse-starlette==4.0.1 安装与验证 | 完成 | 全量验证通过；真实 MCP SSE initialize/tools/list 24 工具与退出 0 |
| S6 | flatbuffers==26.12.11 安装与验证 | 完成 | 全量验证通过；onnxruntime/fastembed/rerank 3 tests OK |
| S7 | tree-sitter==0.27.0 与 pyproject 约束更新、验证 | 完成 | 全量验证通过；语法包 6 模块解析、graph 137 tests、graph index 与 pyproject 元数据刷新通过 |
| S8 | `.agent` 文档更新、记忆写入与 mesh 回复 | 完成 | upgrades/decisions/status/backlog 与计划已更新，记忆与回执已写入 |

## 偏移记录

| 日期 | 变更与类型 | 原因 | 影响与决定 |
| --- | --- | --- | --- |
| 2026-12-21 | tree-sitter 约束更新后执行 `pip install --no-deps -e .` | pyproject 元数据与 .venv 中已安装的本包条目需同步，否则 `pip check` 报旧约束 | 开发 `.venv` 中 agent-gateway 安装来源由 utility 构建 wheel 变为当前仓库 editable；`pip check` 恢复通过 |

## 交接

- 当前位置：S8 完成（全部步骤完成）
- 下一步动作：无；阻断项与孤儿已登记 `.agent/backlog.md`（todo-20261221-004/005）
- 未决问题：无
