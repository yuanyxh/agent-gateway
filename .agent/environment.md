# 环境探测

## 2026-10-26（初次）

| 项 | 状态 | 版本 / 说明 | 替代或影响 |
| --- | --- | --- | --- |
| 平台 | 可用 | macOS 27.0.1 arm64 | 无 |
| Python | 可用 | 3.12.13（项目 venv） | 无 |
| pip | 可用 | 26.1.2 | 无 |
| 虚拟环境 | 可用 | 项目内 `.venv`（开发）与宿主 venv（运行期） | 无 |
| 构建后端 | 可用 | hatchling（构建时由 PEP 517 隔离安装） | 无 |
| 格式化 / 静态检查 | 可用 | ruff 0.17.0 | 无 |
| git | 可用 | 2.55.0 | 无 |
| Node / npm | 可用 | v24.16.0 / 11.13.0 | 不再需要；legacy scanner 已删除 |
| Docker | 缺失 | 未安装 | 当前 `deploy_target: none`，部署验证留到 workspace 开工 |
| pip-audit | 缺失 | 交付门依赖它 | 首次执行前安装；未安装时登记为降级，不阻塞本地开发 |

## 2026-10-26（复验）

| 项 | 状态 | 说明 |
| --- | --- | --- |
| 项目 venv | 已重建 | 复验时 `.venv` 缺失，用 `python3.12 -m venv .venv` 重建 |
| 依赖 | 已安装 | `.venv/bin/pip install -e ".[proxy,memory,server]"` |
| 构建工具 | 已安装 | `.venv/bin/pip install build`（非运行依赖） |
| 系统 PATH | 注意 | `python` 不存在，需用 `.venv/bin/python` 或 `python3.12` |

## 2026-12-21（刷新）

| 项 | 状态 | 版本 / 说明 | 替代或影响 |
| --- | --- | --- | --- |
| Python | 可用 | 3.12.16（项目 `.venv`） | 无 |
| 格式化 / 静态检查 | 可用 | ruff 0.17.3 | 无 |
| pip-audit | 可用 | 2.10.1（dev extras） | 已取代 2026-10-26 的缺失记录 |
| tree-sitter | 可用 | 0.27.0（`pyproject.toml` 约束 `>=0.27,<0.28`） | 2026-12-21 依赖升级 |
| 运行依赖 | 可用 | trafilatura 2.4.0、fastembed 0.10.0、mcp 2.4.0 | 开发 `.venv` 已升级；justext 已移入废纸篓 |

## 2026-12-22（刷新）

| 项 | 状态 | 版本 / 说明 | 替代或影响 |
| --- | --- | --- | --- |
| 类型检查 | 可用 | mypy strict 全仓 `src`、`tests`、`scripts`（dev extra） | 依赖安装改为 `.venv/bin/pip install -e ".[dev,proxy,memory,server]"` |
| 第三方类型存根 | 部分缺失 | `yaml`、`mem0`、`jieba`、`onnxruntime` 无 stub | `pyproject.toml` 仅对这四项设局部 `ignore_missing_imports` |

## 判定

- 质量门 `ruff`、`mypy`、`unittest`、`python -m build` 在当前环境可执行。
- 全部路径均为纯 Python；图形解析走 tree-sitter。
- 容器化与远程发布暂不可验证，已登记，不作为当前阶段阻塞。

## 刷新规则

环境变化、命令失败或新会话开始时重新探测；旧记录保留时间戳，不覆盖历史。

## 反馈回路

按交互面记录可重复回路（TST-10）。

| 交互面 | 启动 | 驱动 | 观测 | 证据脚本 |
| --- | --- | --- | --- | --- |
| 协议 | `PYTHONPATH=src .venv/bin/python -m agent_gateway.cli.minod --serve --service gateway-edge` | `curl 127.0.0.1:9001/health` | 响应与 `GATEWAY_CACHE/server-gateway-edge-<tenant>.log` | 待补 |
| 终端 | 同上 | MCP 工具调用 | `GATEWAY_CACHE/server-gateway-edge-<tenant>.log` | 待补 |

首次回路运行：升级到 1.6.0 时无交互改动，按 TST-09 人工移交。
