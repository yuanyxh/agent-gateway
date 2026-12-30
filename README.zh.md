# agent-gateway

[English](README.md) | 简体中文

[![CI](https://github.com/demo-user/agent-gateway/actions/workflows/ci.yml/badge.svg)](https://github.com/demo-user/agent-gateway/actions/workflows/ci.yml)
[![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-blue.svg)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

面向桌面 agent 与本地工具链的自包含 AI 能力层：持久记忆、检索、代码理解、网页访问、内容质量评分与模型网关，通过 MCP 工具、HTTP 接口与生成的 JSON 契约对外开放。

它既能作为独立 Python 服务运行，也能作为更大宿主的子进程运行；宿主通过 MCP、HTTP 与 `contracts/*.json` 集成，而不是导入内部实现。

> 状态：0.1.0。公共接口已可用，但次版本之间仍可能调整。

## 能力亮点

- **记忆**：热层、冷层与归档层，支持生命周期、整理、快照、记忆锚点与记忆图。
- **检索**：稠密、词面、笔记与关联多路召回归入统一管线，支持重排与追踪。
- **模型网关**：兼容 Anthropic/OpenAI 的 token 代理，支持 provider 路由、协议转换与用量统计。
- **代码理解**：基于 tree-sitter 的项目图，提供符号、调用者与影响分析。
- **网页访问**：多级回退的网页转 Markdown、付费墙分类与多引擎搜索。
- **内容质量**：规则硬门槛与 LLM 评分画像，支持缓存与统计。
- **Agent Mesh**：基于文件目录的服务卡与网关间消息投递。
- **多租户**：租户根目录、scope、local/JWT 认证、成员管理、限流与指标。

## 环境要求

- Windows、macOS 或 Linux 上的 Python 3.12 或更高版本。
- 一个可写的本地目录，用于存放配置、数据、缓存与日志。
- 不需要 Node.js 或任何 JavaScript 运行时。

## 安装

```bash
git clone https://github.com/demo-user/agent-gateway.git
cd agent-gateway
python -m venv .venv
# Windows PowerShell: .venv\Scripts\Activate.ps1
# macOS / Linux: . .venv/bin/activate
pip install -e ".[proxy,memory,server]"
```

## 快速开始

创建配置根目录与最小配置文件：

```bash
mkdir -p ~/.config/agent-gateway
export GATEWAY_HOME="$HOME/.config/agent-gateway"
```

```yaml
# ~/.config/agent-gateway/agent-gateway.yaml
server:
  mcp:
    enabled: true
  proxy:
    enabled: false

memory:
  qdrantPath: ~/.config/agent-gateway/data/qdrant

notes:
  dir: ~/notes
```

检查并启动：

```bash
agent-gateway --check
agent-gateway --serve
```

服务监听在 `http://127.0.0.1:9001`（`/mcp` 与 `/`）。用 `curl -s http://127.0.0.1:9001/health` 确认状态，再把 MCP 客户端指向 `http://127.0.0.1:9001/mcp`。

## 文档

完整文档：[简体中文](docs/zh/README.md) · [English](docs/en/README.md)

- [快速开始](docs/zh/getting-started.md)
- [配置](docs/zh/configuration.md)
- [CLI](docs/zh/cli.md)
- [功能指南](docs/zh/README.md#功能指南)
- [参考与开发](docs/zh/README.md#参考与开发)
- [故障排查](docs/zh/troubleshooting.md)

## 许可证

MIT，见 [LICENSE](LICENSE)。
