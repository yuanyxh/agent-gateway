# agent-gateway 文档

## 开始使用

| 文档 | 适用读者 | 内容 |
| --- | --- | --- |
| [快速开始](getting-started.md) | 首次使用 | 环境要求、安装、最小配置、启动与第一次工具调用 |
| [配置指南](configuration.md) | 调整行为 | 配置文件位置、优先级、主要配置分组与示例 |
| [命令行参考](cli.md) | 脚本与自动化 | `agent-gateway` 顶层选项、子命令、参数与退出码 |

## 功能指南

| 功能 | 文档 | 一句话说明 |
| --- | --- | --- |
| 记忆 | [guides/memory.md](guides/memory.md) | 记忆分层、生命周期、写入与召回、快照导出与恢复 |
| 记忆锚点 | [guides/memory-anchors.md](guides/memory-anchors.md) | 实体与自我锚点、事实复核、画像摘要与召回注入 |
| 记忆图与神经网 | [guides/memory-graph.md](guides/memory-graph.md) | 神经元、突触、关联扩散、重放与维护 |
| 检索 | [guides/retrieval.md](guides/retrieval.md) | 混合检索管线、多路召回、重排与检索追踪 |
| MCP 服务 | [guides/mcp.md](guides/mcp.md) | MCP 端点、工具接入、SSE 响应与客户端配置 |
| LLM 与提示词 | [guides/llm-and-prompts.md](guides/llm-and-prompts.md) | 统一模型调用、失败重试、提示词目录与覆盖 |
| 模型代理 | [guides/token-proxy.md](guides/token-proxy.md) | 兼容 Anthropic/OpenAI 的本地代理、路由、协议转换与用量 |
| Claude 安全分类器 | [guides/classifier-rules.md](guides/classifier-rules.md) | 自定义 Claude Code 安全分类请求的本地判定规则、判定条件与示例配置 |
| 项目图 | [guides/project-graph.md](guides/project-graph.md) | 多语言代码索引、符号查询、影响分析与项目白名单 |
| Agent Mesh | [guides/mesh.md](guides/mesh.md) | 服务卡、消息投递与网关间 peer 转发 |
| 调度与摘要 | [guides/scheduler-and-summarize.md](guides/scheduler-and-summarize.md) | 定时维护任务、每日摘要与记忆总结管线 |
| 质量评分 | [guides/quality.md](guides/quality.md) | 规则硬门槛与 LLM 评分引擎、评分画像、缓存与统计 |
| 网页访问 | [guides/web-access.md](guides/web-access.md) | `read_url` 多级抓取、付费墙分类与多引擎搜索 |
| 多租户与鉴权 | [guides/multi-tenant.md](guides/multi-tenant.md) | 租户、local/JWT 认证、scope 权限与成员管理 |
| 运维 | [guides/operations.md](guides/operations.md) | 启停、健康与日志、备份恢复、迁移与对账 |

## 参考与开发

| 文档 | 内容 |
| --- | --- |
| [MCP 工具参考](reference/mcp-tools.md) | 全部 MCP 工具的参数、响应与错误码 |
| [REST API 参考](reference/rest-api.md) | REST、MCP、Mesh 与代理路由 |
| [文件与日志](reference/files-and-logs.md) | 配置、数据、缓存、日志与环境变量位置 |
| [架构](architecture.md) | 进程角色、依赖边界与数据流 |
| [跨仓契约](contracts.md) | 契约文件清单、导出校验与消费方同步 |
| [开发指南](development.md) | 本地环境、质量门、测试、构建与贡献流程 |
| [故障排查](troubleshooting.md) | 常见现象、诊断步骤与处理方式 |

## 相关文档

- [项目总览 README](../../README.zh.md)
- [许可证 LICENSE](../../LICENSE)
- [快速开始](getting-started.md)
- [架构](architecture.md)
- [跨仓契约](contracts.md)
