# 上游来源

登记项目依赖的官方来源，让研究结论到期时留下证据，而不是默认仍然有效。

| 来源 | 范围 | 检查频率 | 上次核对 |
| --- | --- | --- | --- |
| Python 官方文档与发布说明（https://docs.python.org/3/whatsnew/） | Python 3.12 支持窗口、弃用项与标准库变更 | 90d | 2026-12-25 |
| Python Packaging User Guide（https://packaging.python.org/） | 打包、src layout、可编辑安装与元数据规范 | 90d | 2026-12-25 |
| Ruff 文档与变更日志（https://docs.astral.sh/ruff/） | 格式化与 lint 规则、版本行为 | 90d | 2026-12-25 |
| mypy 文档（https://mypy.readthedocs.io/） | strict 模式与第三方 stub 覆盖 | 90d | 2026-12-25 |
| MCP 规范（https://modelcontextprotocol.io/specification/） | MCP 协议、SSE 与工具契约 | 90d | 2026-12-25 |
| Qdrant 文档（https://qdrant.tech/documentation/） | 本地 Qdrant、payload 与 collection 语义 | 90d | 2026-12-25 |

## 规则

- 使用官方文档、发布说明、标准与安全公告；记录来源名称或 URL。
- 「检查频率」为整数天数加 `d`；下次核对日期为「上次核对」加上该频率。
- 每次核对后更新「上次核对」；结论变化时同步更新 `.agent/research.md`、受影响的规则或配置，以及 `.agent/decisions.md`。
- 研究结论的复核周期由 `.agent/profile.yaml` 中的 `agent.research_review_days` 配置，默认 90 天。
- 到期条目必须创建待办；没有来源与日期不得标记为已核对。
