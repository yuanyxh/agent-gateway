# 下线 project_notes 实施计划

**目标：** 从 agent-gateway 整条链删除 `project_notes` MCP 工具及其向量缓存与预热链路，同步两仓文档，`recall` 等其余工具行为不变。
**背景：** 用户判定 `project_notes` 的运行时内存/耗时占用不可接受（embedder/reranker 加载、prewarm 线程、笔记嵌入计算），决定下线；该工具长期低频，`recall` 的 `lexical_notes` 臂可承接笔记的词法检索。
**架构：** 删除 MCP 入口（tool/schema/handler/defaults/文案）、底层模块（arm + note 缓存三件套 + 项目路径函数）、REST 预热端点与测试；保留 `NOTES_DIR`、`Pipeline`、`MaxScoreFusion`、`reranker`（recall 仍在用）。
**技术栈：** Python 3.12 / FastMCP 风格 `@tool` 注册 / SQLite
**计划状态：** 待批准
**依据：** 用户 2026-11-29 决定「整条链删除，占用口径为运行时内存/耗时」；代码证据见下。

## 非目标

- 不删除 `NOTES_DIR` 与 `recall` 的 `lexical_notes` 臂（`retrieval/arms/recall.py:394,435`）——用户口径限定为 `project_notes` 整链。
- 不调整 `recall` 的 reranker/embedder 开关——用户未要求；见「假设」。
- 不清理历史计划/教训文档中的提及（`utility/.agent/plans/`、`utility/.claude/plans/`）——历史记录，用户未要求。
- 不提交、不推送、不部署——未获授权。

## 全局约束

- 删除文件一律移入废纸篓，禁止 `rm`。
- 只改 `agent-gateway` 与 `utility` 两仓；跨仓无在线服务（`ListAgents` 仅见 `markdown-wysiwyg`），本会话直接改。
- 验证命令固定为 `agent-gateway` 仓：`ruff format --check src tests scripts`、`ruff check src tests scripts`、`PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -t .`、`agent-gateway --check`。
- 工具文案统一英文，参数描述走 `tool_text.py` 常量。

## 复杂度追踪

无。

## 假设

- 假设 A：用户接受下线后失去项目 Markdown 的**向量语义检索**；`recall` 的 `lexical_notes` 只做词法覆盖率，不等价。若不成立，应先保留底层模块、仅下线入口。
- 假设 B：用户接受 reranker 与 embedder 的**常驻内存不会因本次删除而释放**——`server_memory._build_recall_pipeline`（`server_memory.py:1515`）仍调用 `get_reranker`，embedder 由 recall/project_search 共用。本次实际消除的是 notes 的 prewarm 线程、笔记嵌入计算与 note 缓存读写。若不成立，需另立计划调整 recall 的 rerank 开关。

## 取舍

| 决策 | 代价 | 什么证据会让我改主意 |
|---|---|---|
| 整链删除（工具 + 模块 + REST + 测试） | 失去项目文档语义检索；旧 `note_vectors.sqlite` 成为死数据 | 用户要求保留入口或恢复语义检索 |
| 保留 `NOTES_DIR` / `Pipeline` / `MaxScoreFusion` / reranker | 删除不彻底，仍留检索基础设施 | recall 改走独立实现，可再收敛 |
| 已落盘缓存单独确认后清理 | 执行多一步人工确认 | 用户明确要求一并清理并给出范围 |

## 交付分档

| 阶段 | 范围 | 交付标准 |
|---|---|---|
| MVP | T1-T3 | 工具不再注册、模块删除、测试全绿 |
| 完整版 | T1-T6 | 两仓文档同步、残留扫描为 0、内置自检通过 |
| 增强 | T7 | 已落盘 `note_vectors.sqlite` 移入废纸篓，需用户确认路径 |

## 存储与迁移

| 场景 | 行为 |
|---|---|
| 首次运行（无数据文件） | 不生成任何 note 缓存；`_ensure_note_cache` 随模块删除 |
| 有旧格式数据 | 已存在的 `note_vectors.sqlite` 原样保留，无读者，不再读写 |
| 数据文件解码失败 | 不再发生（无读取方） |
| 旧版本程序写回 | 回退到旧 wheel 时重建缓存；旧文件在则直接复用，无破坏 |
| 旧版本读到新数据 | 不产生新数据；旧 `note_vectors.sqlite` 可被旧版本正常读取 |

## 性能与资源预算

| 项 | 上限 | 超限行为 | 验收基线 |
|---|---|---|---|
| `tools/list` 工具数 | 减少 1 | 无 | 列表不含 `project_notes` |
| notes 后台预热线程 | 0 | 不存在 | 启动日志无 `[project_notes]` |
| MCP 进程 RSS | 不设硬指标 | 记录前后值 | 预计不显著下降（reranker/embedder 共用），不以此判失败 |

## 文件结构

| 文件 | 动作 | 职责 |
|---|---|---|
| `agent-gateway/src/agent_gateway/services/mcp/server_tools.py` | 修改 | 删 `@tool("project_notes")` 注册 |
| `agent-gateway/src/agent_gateway/services/mcp/server_tool_schema.py` | 修改 | 删默认常量、工具描述与 `build_tools()` 条目 |
| `agent-gateway/src/agent_gateway/services/mcp/server.py` | 修改 | 删 handler、import、REST 预热与路由 |
| `agent-gateway/src/agent_gateway/core/tool_defaults.py` | 修改 | 删 `project_notes` 默认值 |
| `agent-gateway/src/agent_gateway/core/tool_text.py` | 修改 | 删 `param.notes_keyword` |
| `agent-gateway/src/agent_gateway/services/retrieval/arms/project_notes.py` | 删除 | notes 检索臂 |
| `agent-gateway/src/agent_gateway/services/mcp/search_notes_cache.py` | 删除 | 向量缓存与预热 |
| `agent-gateway/src/agent_gateway/services/mcp/search_notes_query.py` | 删除 | 混合检索与关键词回退 |
| `agent-gateway/src/agent_gateway/services/mcp/search_notes_io.py` | 删除 | Markdown 扫描与分块 |
| `agent-gateway/src/agent_gateway/core/project_paths.py` | 修改 | 删 `NOTE_DB` 及 4 个 notes 路径函数 |
| `agent-gateway/src/agent_gateway/services/retrieval/observe.py` | 修改 | 更新过时 docstring |
| `agent-gateway/src/agent_gateway/services/mcp/server_embed.py` | 修改 | 更新提及 project_notes 的注释 |
| `agent-gateway/tests/test_project_notes_cache.py` | 删除 | notes 缓存测试 |
| `agent-gateway/scripts/check-search-cache-invariants.py` | 删除 | notes 缓存回归门 |
| `agent-gateway/tests/test_mcp_tool_dispatch.py` | 修改 | 删工具分发表条目 |
| `agent-gateway/tests/test_trace_context.py` | 修改 | 删工具名列表条目 |
| `agent-gateway/tests/test_retrieval_pipeline.py` | 修改 | 替换示例 layer 字符串 |
| `agent-gateway/tests/test_mcp_server_wiring.py` | 修改 | 工具数期望 23→22 |
| `agent-gateway/README.md` / `README.zh.md` | 修改 | 删工具与 REST 表行、特性描述 |
| `utility/README.md` / `README.zh.md` | 修改 | 删 MCP 工具表行 |
| `utility/.claude/docs/architecture/mcp-server.md` | 修改 | 删/改 notes 相关段落 |
| `utility/.claude/docs/architecture/project-graph.md` | 修改 | 修正「与 project_notes 一样」措辞 |
| `utility/.agent/decisions.md` | 修改 | 追加减项决策 |

## 依赖图

```mermaid
flowchart TD
    T1[T1 MCP 入口与接线] --> T2[T2 底层模块与路径]
    T1 --> T3[T3 测试与脚本]
    T2 --> T3
    T3 --> T4[T4 网关文档]
    T3 --> T5[utility 文档]
    T4 --> T6[T6 验证与残留扫描]
    T5 --> T6
    T6 --> T7[T7 缓存清理（需确认）]
```

## 任务

见 `tasks.md`（T1-T7，检查点 A/B/C）。

## 检查点

- 检查点 A（T2 后）：模块可导入，`agent-gateway --check` 通过。
- 检查点 B（T3 后）：`ruff` 双检 + 全量 unittest 通过，`test_project_notes_cache` 不再被收集。
- 检查点 C（T6 后）：两仓残留扫描 0，`GATEWAY_HOME=$(mktemp -d) agent-gateway --check` 通过。

## 未覆盖输入类

| 输入或条件 | 期望行为 | 对应测试任务 |
|---|---|---|
| 客户端仍调用 `project_notes` | 返回 unknown tool 错误，不崩溃 | T3 分发表测试 |
| 旧项目残留 `note_vectors.sqlite` | 无任何读取，进程正常 | T6 启动验证 |
| 回退旧 wheel | 旧工具恢复，缓存可重建 | T6 回滚演练（可选） |

## 风险与回滚

| 风险 | 影响 | 缓解 | 回滚 |
|---|---|---|---|
| 漏删共享 import 导致启动失败 | 高 | T2 后立即 `python -c "import agent_gateway.services.mcp.server"` | 从废纸篓恢复被删文件，`git checkout -- <file>` 还原改动 |
| 误删 recall 依赖（`NOTES_DIR` 等） | 高 | 保留清单写死，T6 跑 `test_memory_*`/`test_catch_up` | 恢复 `project_paths.py` 对应函数 |
| 测试残留断言工具存在 | 中 | 全量 unittest 卡口 | 按失败项恢复或改断言 |
| 已提交后需撤销 | 中 | 不提交，等待授权 | `git revert <sha>` |

## 开放问题

- T7 清理范围需执行前由用户确认具体路径；未确认则跳过 T7，不影响 MVP 与完整版。

## 批准记录

- 状态：待批准
- 批准人：
- 批准时间：
