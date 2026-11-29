# 下线 project_notes 任务清单

- [ ] T1 移除 MCP 入口与 server 接线（依赖：无，规模：M）
- [ ] T2 删除底层模块与项目路径函数（依赖：T1，规模：M）
- [ ] T3 清理测试与缓存回归脚本（依赖：T1、T2，规模：S）
- [ ] T4 同步 agent-gateway 文档（依赖：T3，规模：S）
- [ ] T5 同步 utility 文档与决策（依赖：T3，规模：S）
- [ ] T6 全量验证与残留扫描（依赖：T4、T5，规模：S）
- [ ] T7 清理已落盘缓存（依赖：T6，规模：XS，执行前需用户确认）

## T1 移除 MCP 入口与 server 接线

**文件**

- 修改：`src/agent_gateway/services/mcp/server_tools.py:646-662`
- 修改：`src/agent_gateway/services/mcp/server_tool_schema.py:36,216,625`
- 修改：`src/agent_gateway/services/mcp/server.py:57-62,72-74,114-115,117-120,122,400-402,405-498,965-969,1145-1146`
- 修改：`src/agent_gateway/core/tool_defaults.py:36`
- 修改：`src/agent_gateway/core/tool_text.py:99`

**验收**

- [ ] `server_tools.py` 无 `@tool(name="project_notes")`
- [ ] `server_tool_schema.py` 无 `DEFAULT_PROJECT_NOTES_LIMIT`、无 `"project_notes"` 描述与 Tool 条目
- [ ] `server.py` 无 `_handle_project_notes`、`api_project_notes_prewarm`、notes 相关 import 与路由；`Pipeline`、`MaxScoreFusion`、`PassThroughGate`、`LayerPresenceGate` 的删除仅限 notes 分支

**验证**

- 命令：`PYTHONPATH=src .venv/bin/python -c "import agent_gateway.services.mcp.server"`
- 期望：退出码 0，无输出
- 命令：`rg -n 'project_notes|DEFAULT_PROJECT_NOTES_LIMIT|notes_keyword|notes/prewarm' src/agent_gateway/services/mcp/server.py src/agent_gateway/services/mcp/server_tools.py src/agent_gateway/services/mcp/server_tool_schema.py src/agent_gateway/core/tool_defaults.py src/agent_gateway/core/tool_text.py`
- 期望：0 行

- [ ] 步骤 1：删除 `server_tools.py` 的 `@tool(name="project_notes")` 与函数体
- [ ] 步骤 2：删除 `server_tool_schema.py` 的 `DEFAULT_PROJECT_NOTES_LIMIT`、`TOOL_DESCRIPTIONS["project_notes"]` 与 `build_tools()` 内 Tool 条目
- [ ] 步骤 3：删除 `server.py` 的 notes import、`PROJECT_NOTES_TIMEOUT_SECONDS`、handler、REST 处理函数与路由
- [ ] 步骤 4：删除 `tool_defaults.py` 的 `"project_notes": {"limit": 5}` 与 `tool_text.py` 的 `param.notes_keyword`
- [ ] 步骤 5：运行验证命令

## T2 删除底层模块与项目路径函数

**文件**

- 删除（移废纸篓）：`src/agent_gateway/services/retrieval/arms/project_notes.py`
- 删除（移废纸篓）：`src/agent_gateway/services/mcp/search_notes_cache.py`
- 删除（移废纸篓）：`src/agent_gateway/services/mcp/search_notes_query.py`
- 删除（移废纸篓）：`src/agent_gateway/services/mcp/search_notes_io.py`
- 修改：`src/agent_gateway/core/project_paths.py:1,19,46-47,54-55,104-109`
- 修改：`src/agent_gateway/services/retrieval/observe.py:1-4`
- 修改：`src/agent_gateway/services/mcp/server_embed.py:277`

**验收**

- [ ] 四个模块文件已移入废纸篓，工作区不存在
- [ ] `project_paths.py` 无 `NOTE_DB`、`legacy_note_cache_path`、`note_cache_path`、`readable_note_cache`；`GRAPH_DB` 与图路径函数保留
- [ ] `import agent_gateway.services.mcp.server` 仍通过

**验证**

- 命令：`PYTHONPATH=src .venv/bin/python -c "import agent_gateway.services.mcp.server"`
- 期望：退出码 0
- 命令：`rg -n 'NOTE_DB|note_cache_path|readable_note_cache' src`
- 期望：0 行

- [ ] 步骤 1：`trash src/.../project_notes.py src/.../search_notes_cache.py src/.../search_notes_query.py src/.../search_notes_io.py`；未安装 `trash` 时执行 `mkdir -p ~/.Trash/project-notes-20261129 && mv <四个文件> ~/.Trash/project-notes-20261129/`
- [ ] 步骤 2：删除 `project_paths.py` 的 `NOTE_DB` 与四个 notes 路径函数，更新模块 docstring
- [ ] 步骤 3：更新 `observe.py` docstring 与 `server_embed.py:277` 注释，去掉 project_notes 表述
- [ ] 步骤 4：运行验证命令

## T3 清理测试与缓存回归脚本

**文件**

- 删除（移废纸篓）：`tests/test_project_notes_cache.py`
- 删除（移废纸篓）：`scripts/check-search-cache-invariants.py`
- 修改：`tests/test_mcp_tool_dispatch.py:25`
- 修改：`tests/test_trace_context.py:143,166`
- 修改：`tests/test_retrieval_pipeline.py:437-438`
- 修改：`tests/test_mcp_server_wiring.py:70-71`（工具数期望 23→22）

**验收**

- [ ] 全量 unittest 通过，且不再收集 `test_project_notes_cache`
- [ ] 测试与脚本中无 `project_notes` / `search_notes` / `ProjectNotes` 残留
- [ ] `test_retrieval_pipeline` 的 gate 示例改用 `lexical_notes` 字符串

**验证**

- 命令：`ruff format --check src tests scripts && ruff check src tests scripts`
- 期望：`All checks passed!` 或 ruff 推荐的无改动输出
- 命令：`PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -t .`
- 期望：`OK`，失败数 0
- 命令：`rg -n 'project_notes|search_notes|ProjectNotes' tests scripts`
- 期望：0 行

- [ ] 步骤 1：移废纸篓两个测试/脚本文件
- [ ] 步骤 2：删除分发表与 trace 列表条目，替换 pipeline 示例 layer 字符串
- [ ] 步骤 3：运行三条验证命令

## T4 同步 agent-gateway 文档

**文件**

- 修改：`README.md:69,265,294`
- 修改：`README.zh.md:54,245,274`

**验收**

- [ ] 两份 README 不再列出 `project_notes` 工具与 `/api/project/notes/prewarm`
- [ ] 特性描述中不再有 notes 语义检索段落

**验证**

- 命令：`rg -n 'project_notes|notes/prewarm' README.md README.zh.md`
- 期望：0 行

- [ ] 步骤 1：删除两处工具表行与 REST 表行
- [ ] 步骤 2：改写特性描述段，不保留空标题
- [ ] 步骤 3：运行验证命令

## T5 同步 utility 文档与决策

**文件**

- 修改：`/Users/demo-user/Documents/demo-workspace/projects/utility/README.md:490`
- 修改：`/Users/demo-user/Documents/demo-workspace/projects/utility/README.zh.md:449`
- 修改：`/Users/demo-user/Documents/demo-workspace/projects/utility/.claude/docs/architecture/mcp-server.md:37,51,53`
- 修改：`/Users/demo-user/Documents/demo-workspace/projects/utility/.claude/docs/architecture/project-graph.md:4`
- 修改：`/Users/demo-user/Documents/demo-workspace/projects/utility/.agent/decisions.md`（追加一条）

**验收**

- [ ] 两份 README 工具表无 `project_notes`
- [ ] `mcp-server.md` 不再把 `project_notes` 当现存能力描述；笔记向量缓存段标注「2026-11-29 已下线」
- [ ] `project-graph.md` 措辞不再引用 `project_notes`
- [ ] `decisions.md` 新增一条：下线范围、理由、recall 承接词法检索、reranker 常驻不释放

**验证**

- 命令：`rg -n 'project_notes' README.md README.zh.md .claude/docs`
- 期望：仅 `mcp-server.md` 的「已下线」标记一行
- 命令：`rg -n '2026-11-29|project_notes' .agent/decisions.md`
- 期望：命中新增决策记录

- [ ] 步骤 1：删除两份 README 表行
- [ ] 步骤 2：改写 `mcp-server.md` 相关段落，补「已下线」标记
- [ ] 步骤 3：修正 `project-graph.md` 措辞
- [ ] 步骤 4：追加决策记录
- [ ] 步骤 5：运行验证命令

## T6 全量验证与残留扫描

**验收**

- [ ] `ruff format --check` 与 `ruff check` 通过
- [ ] 全量 unittest 通过
- [ ] `agent-gateway --check` 与隔离 HOME 自检通过
- [ ] 两仓源码/测试/脚本/README 无 `project_notes` 残留（历史计划与 decisions 除外）
- [ ] `tools/list` 不含 `project_notes`

**验证**

- 命令：`ruff format --check src tests scripts && ruff check src tests scripts`
- 命令：`PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -t .`
- 命令：`PYTHONPATH=src .venv/bin/agent-gateway --check`
- 命令：`GATEWAY_HOME=$(mktemp -d) PYTHONPATH=src .venv/bin/agent-gateway --check`
- 命令：`rg -n 'project_notes|ProjectNotesArm|search_notes_' src tests scripts README.md README.zh.md`
- 期望：0 行
- 命令：`PYTHONPATH=src .venv/bin/python -c "from agent_gateway.services.mcp.server_tool_schema import build_tools; print([t.name for t in build_tools()])"`
- 期望：输出列表不含 `project_notes`

- [ ] 步骤 1：按顺序运行五条命令
- [ ] 步骤 2：任一失败回到对应任务修复后重跑同一组
- [ ] 步骤 3：记录前后 MCP 进程 RSS 供汇报（不设通过阈值）

## T7 清理已落盘缓存（需用户确认）

**文件**

- 删除（移废纸篓）：各项目根 `.agent-gateway/note_vectors.sqlite`、`.utility/note_vectors.sqlite`（含 `-wal`/`-shm`）

**验收**

- [ ] 执行前列出全部命中路径并获用户逐条确认
- [ ] 未确认时跳过本任务，不影响 T1-T6 验收

**验证**

- 命令：`find /Users/demo-user/Documents/demo-workspace/projects -name 'note_vectors.sqlite*' -not -path '*/.venv/*'`
- 期望：执行前出清单；执行后为空

- [ ] 步骤 1：运行 find 列出路径，发给用户确认
- [ ] 步骤 2：确认后移废纸篓（`trash` 或 `mv ~/.Trash/project-notes-cache-20261129/`）
- [ ] 步骤 3：重跑 find 确认

## 检查点 A（T1-T2）

- [ ] `PYTHONPATH=src .venv/bin/python -c "import agent_gateway.services.mcp.server"` 通过
- [ ] `PYTHONPATH=src .venv/bin/agent-gateway --check` 通过
- [ ] 工作区不存在四个已删模块

## 检查点 B（T3）

- [ ] ruff 双检通过
- [ ] 全量 unittest 通过
- [ ] 测试与脚本无 notes 残留

## 检查点 C（T4-T6）

- [ ] 两仓文档无残留
- [ ] 两仓源码/测试/脚本残留扫描为 0
- [ ] 隔离 HOME 自检通过
- [ ] `tools/list` 不含 `project_notes`
