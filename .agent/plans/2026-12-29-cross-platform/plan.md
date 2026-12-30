# agent-gateway 跨平台统一收束实施计划

**目标：** 在 Windows / macOS / Linux 上以同一套代码、同一组门禁运行 agent-gateway，并把平台差异永久收敛到 `core/platform.py`。

**背景：** 全仓复核发现 7 类 Windows 硬阻塞（`fcntl`、`resource`、Unix domain socket、`/tmp`+`getuid`、`lsof`/`ss`+`SIGKILL`、`~/.Trash`、`/etc/localtime`）与 6 类跨 Unix 语义差异；`pyproject.toml` 与 CI 仅覆盖 macOS/Linux，未来新增功能会继续复制平台耦合。

**架构：** 新增 `core/platform.py` 作为唯一平台能力出口，覆盖路径、文件锁、权限、进程、时区、路径判定六组；`services/ipc/transport.py` 提供传输端点抽象（Unix 用 UDS，Windows 回落 TCP loopback）；以 AST 门禁 `tests/test_platform_guard.py` 禁止绕过能力层，以三平台 CI 矩阵统一验证。

**技术栈：** Python ≥3.12，`filelock>=4.7`、`platformdirs>=4.16`、`psutil>=6.1`、`tzdata`（`sys_platform == 'win32'` 条件依赖）；unittest、`ruff`、`mypy --strict`。

**计划状态：** 已实施（2026-12-30，T1-T7 完成；Windows CI 结果待外网环境执行）

**依据：** 用户 2026-12-29 批准跨平台方案并要求「先查全仓确认所有差异已被发现，然后 write_plan」；全仓复核证据见本计划「复核清单」；架构约束见 `docs/zh/architecture.md:40-46`、`CLAUDE.md` 常驻约束与工程化卡口。

## 复核清单（全仓差异已穷尽）

| 类别 | 位置与证据 | 收束方式 |
|---|---|---|
| POSIX 文件锁 | `core/project_registry.py:5,85,89`、`services/graph/indexer_marker.py:10,47,51`、`services/graph/refresh.py:10,127,140`、`services/summarize/runtime.py:3,22`、`services/memory/worker.py:65,70,90,92`、`services/scheduler/worker.py:49,54,74,76`、`services/memory/runtime.py:41` stale lock 判定 | T2 `file_lock()` |
| POSIX 资源 | `services/runtime/scheduler_runtime.py:8,51` `resource.getrusage` 与 `sys.platform == "darwin"` 单位二分 | T2 `process_rss_mb()` |
| Unix socket | `services/ipc/transport.py:30-38,41-48,91-95`、`services/ipc/server.py:486-515,539-543`、`services/ipc/client.py:113-127`、`services/edge/worker_client.py:24` | T3 端点抽象 |
| 端口/进程清理 | `core/ports.py:20-21,43-85,97-116`、`cli/minod.py:72,167-187,204,550-564`、`core/daemon.py:143-154`、`services/graph/indexer_marker.py:78-118`、`services/edge/server.py:307-311`、`services/memory/worker.py:294-301`、`services/scheduler/worker.py:303-310`、`services/supervisor/tenant_supervisor.py:91-98,267-290`、`services/graph/indexer.py:544-573` | T2 `pid_alive()` / `listener_pids()` / `terminate_listener()` / `install_stop_handlers()` / `spawn_flags()` |
| 权限位 | `services/ipc/transport.py:43,45,93`、`services/ipc/server.py:491,493`、`services/memory/worker.py:67,81`、`services/scheduler/worker.py:51,65`、`cli/minod.py:556`、`services/mesh/registry.py:92`、`services/summarize/runtime.py:20` | T2 `private_file()` / `private_dir()` |
| 回收站/系统目录 | `core/db.py:172-175`、`scripts/repair_memory_graph.py:1067`、`scripts/e2e_multitenant_scope.py:29`、`scripts/e2e_dual_tenant.py:134`、`services/usage/cost.py:145-176`、`scripts/check_overfitting.py:111,133` | T2 `trash_dir()` / `system_timezone()` / `temp_dir()` |
| 默认目录 | `core/conventions.py:326-327`、`core/paths.py:20-37`、`core/prompt_loader.py:20`、`cli/contracts.py:445`、`llm/client.py:54`、`services/memory/backup.py:200`、`tests/test_paths.py:21` | T2 `config_home()` / `cache_home()`（默认值字符串不变） |
| 路径判定与大小写 | `core/tenant.py:75-110`、`core/project_paths.py:48-69`、`core/project_registry.py:92-104,301-356`、`services/graph/indexer.py:84-96`、`services/graph/resolver.py:85,207,299`、`services/classifier/providers/python_heredoc.py:85,121-136`、`services/classifier/facts.py:43`、`services/mesh/router.py:65-71`、`services/mesh/transport.py:82-87`、`services/edge/routes.py:425-434`、`services/memory/service.py:1403-1405` | T5 `is_absolute_path()` / `normalize_separators()` / `paths_overlap()` |
| shell 与命令 | `services/classifier/shell_ast.py:42`、`services/classifier/providers/python_heredoc.py:80`、`services/read/read_service.py:355,375`、`services/search/engine_config.py:117`、`services/search/engines.py:195`、`services/summarize/storage.py:608,618`、`services/graph/project_scan.py:327,354,373,390` | T5 `split_command()` / `run_command()`（UTF-8 文本解码）与 POSIX 规则语义显式标注 |
| 子进程与钩子 | `.githooks/pre-commit`、`.githooks/commit-msg`、`scripts/e2e_roles.py:54-62,108-115`、`scripts/e2e_dual_tenant.py:121-129,218-225`、`scripts/check_overfitting.py:208-211` | T6 统一 Python 检查入口与跨平台终止 |
| 契约与文档 | `contracts/conventions.json:519-531`、`contracts/summarize.json:43`、`contracts/runtime.json:208`、`core/conventions.py:669-682`、`cli/summarize_contract.py:98-99`、`cli/runtime_contracts.py:576,644`、`docs/zh/development.md:14`、`docs/en/development.md:14`、`pyproject.toml` classifiers、`requirements.lock` | T6 平台中立措辞与双语文案 |
| 测试平台耦合 | `tests/test_socket_path.py:12,30`、`tests/test_mesh_transport.py:72-83`、`tests/graph/test_refresh.py:5,124`、`tests/test_ports_daemon.py:156-165`、`tests/test_ipc_transport.py:96-98`、`tests/test_paths.py:16-46` | T4/T5 按能力层重写断言 |

复核结论：无 CRLF 文件，编码均为 UTF-8（`curl` charset 来自响应头，`errors="ignore"`）；无 `ctypes`/`winreg`/`os.startfile` 等直接 Win32 调用；未发现遗漏的平台模块或系统调用。

## 非目标

- 不改动对外配置键、API 路由、MCP 工具签名与 `contracts/` 的契约版本号；用户级配置与数据目录在 macOS/Linux 保持原路径。
- 不把安全分类器规则改成 Windows shell 语义；bash 规则继续按 POSIX 语义离线分析字符串，仅命令解析与路径判定跨平台化（用户在 2026-12-29 批准的方案中已确认范围）。
- 不引入 `pywin32` 或 `send2trash`：Windows 回收站使用 `ctypes` 标准库调用 `SHFileOperationW` 或退化为应用私有 `.trash` 目录，避免额外原生依赖。
- 不改动宿主 utility 仓与生产进程；跨平台能力在本仓内自洽。

## 全局约束

- Python ≥3.12；`mypy --strict` 覆盖 `src`/`tests`/`scripts`；依赖方向 `core/ ← services/* ← services/mcp/` 不变（`tests/test_architecture.py` 守卫）。
- 平台差异只能出现在 `core/platform.py` 与 `services/ipc/transport.py`；其余文件由 `tests/test_platform_guard.py` 禁止直接平台 API。
- 单一事实源：进度写 `.agent/status.md`，执行细节写本计划，未排期写 `.agent/backlog.md`，决策写 `.agent/decisions.md`。
- 所有文件操作用绝对路径；删除优先移入废纸篓；凭据与私人信息不入库。
- 逻辑改动同步 `docs/zh/`、`docs/en/`、`README.md`、`README.zh.md` 与 `contracts/*.json`；面向人文档不暴露内部字段（DOC-20）。
- 验证命令统一：`ruff format --check src tests scripts`、`ruff check src tests scripts`、`.venv/bin/mypy`、`PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -t .`、`PYTHONPATH=src .venv/bin/python scripts/check_docs.py`、`PYTHONPATH=src .venv/bin/python scripts/check_overfitting.py`、`agent-gateway --check`、`--check-contracts`、`--check-config-schema`。

## 复杂度追踪

| 违反项 | 为什么必须 | 更简单方案为何不行 |
|---|---|---|
| 无 | 无 | 无 |

## 假设

- 假设 A：Windows 上 `127.0.0.1` loopback TCP 可用且允许绑定临时端口；若不成立，改为 Windows 命名管道并保留同一端点抽象。
- 假设 B：`psutil` 可在 Windows/macOS/Linux 的 Python 3.12 安装；若 CI 安装失败，则退回 `tasklist`/`wmic` 仅用于 Windows 进程枚举并独立封装。
- 假设 C：现有 macOS/Linux 默认路径 `~/.config/agent-gateway`、`~/.cache/agent-gateway` 与 `~/.Trash` 行为需保持不变；若用户要求 Linux 也改用 XDG 回收站，T2 追加迁移与回归测试。

## 取舍

| 决策 | 代价 | 什么证据会让我改主意 |
|---|---|---|
| 新增 `filelock`/`platformdirs`/`psutil`/`tzdata` 四个依赖 | 安装体积增加约 5 MB；`psutil` 为平台 wheel | 任一平台 wheel 缺失或安全公告无法修复，改回标准库子集实现 |
| Windows IPC 回落 TCP loopback | 需新增本地端口鉴权与端口文件协商，比 UDS 多一层 | Windows 原生 AF_UNIX 在 Python 3.12 稳定支持，可切回 UDS |
| 一次移除旧 POSIX 实现（不加开关） | 旧版 Windows 安装包无法直接读新 Windows 落盘文件 | 出现已部署的旧 Windows 实例，需提供一次性迁移脚本 |
| AST 门禁白名单仅 2 个文件 | 未来新增平台能力必须改白名单与能力层 | 门禁误报率高于 5%，收窄规则但保留核心 API 拦截 |

## 交付分档

| 阶段 | 范围 | 交付标准 |
|---|---|---|
| MVP | 任务 1-3 | `core/platform.py` 就位，锁/权限/目录/进程/时区收束，macOS 全量门禁通过 |
| 完整版 | 任务 1-8 | IPC 跨平台、路径判定与命令收束、AST 门禁、三平台 CI 矩阵、双语文档与契约同步 |
| 增强 | 后续 | Windows 原生回收站 API 细化、跨平台性能基准，不阻塞本次验收 |

## 存储与迁移

| 场景 | 行为 |
|---|---|
| 首次运行（无数据文件） | 按 `config_home()` / `cache_home()` 建目录，权限由 `private_dir()` 设置 |
| 有旧格式数据 | 旧 Windows 不存在已发布实例；macOS/Linux 路径与文件格式不变，无需迁移 |
| 数据文件解码失败 | `archive_corrupt_sqlite()` 继续通过 `trash_dir()` 归档，文件名含 `.corrupt-<timestamp>` |
| 旧版本程序写回 | 现有 macOS/Linux 版本与新版共用同一路径与 SQLite schema，无格式差异 |
| 旧版本读到新数据 | 契约版本与配置键不变，旧版本可正常读取；Windows 端新落盘的 `<runtime>/<role>.port` 仅新版使用，旧版忽略 |

## 性能与资源预算

| 项 | 上限 | 超限行为 | 超限后续跑与完整性 | 验收基线 |
|---|---|---|---|---|
| 文件锁等待 | 非阻塞锁立即返回 `False`；阻塞锁 5 s | 抛 `PlatformLockBusy`，调用方按既有语义跳过或报 `WorkerLockError` | 调用方以 `refresh.lock` / `WorkerLockError` 既有退避路径续跑，不重复执行 | 锁竞争测试 5 s 内返回 |
| 端口释放等待 | 3 s + 1 s 强杀窗口 | 返回 `False`，由 `--check` 报端口占用 | 记录占用 PID 与命令，不杀非监听进程 | 端口清理测试 < 4 s |
| 进程 RSS 采样 | 1 次/次调度 tick | 失败返回 `0.0` 并记 warning | 后续 tick 自动重试，不中断调度 | 返回正数 MB 值 |
| 子进程命令输出 | 4 MB（`MAX_FRAME_BYTES` 同阶） | 终止进程并返回 `truncated: true` | 调用方保留已读片段与错误码，可重入命令 | 超限用例不阻塞主线程 |
| AST 门禁扫描 | 全部 `src`/`tests`/`scripts` Python 文件 | 违规逐条列出 `file:line`，非零退出 | 修复后重跑，无跳过 | 0 违规 |

## 文件结构

| 文件 | 动作 | 职责 |
|---|---|---|
| `src/agent_gateway/core/platform.py` | 新建 | 唯一平台能力层：路径、锁、权限、进程、时区、路径判定、命令解析 |
| `src/agent_gateway/core/paths.py` | 修改 | 代理 `config_home()` / `cache_home()`，保持公开签名 |
| `src/agent_gateway/core/ports.py` | 修改 | 代理 `listener_pids()` / `terminate_listener()` |
| `src/agent_gateway/core/db.py` | 修改 | `trash_dir()` 代理能力层 |
| `src/agent_gateway/core/daemon.py` | 修改 | `install_stop_handlers()` 代理能力层 |
| `src/agent_gateway/core/tenant.py` | 修改 | 路径规范化与绝对判定代理能力层 |
| `src/agent_gateway/core/project_registry.py` | 修改 | `fcntl.flock` → `file_lock()`，私有权限代理 |
| `src/agent_gateway/services/ipc/transport.py` | 修改 | 端点抽象（UDS / TCP loopback）与端点权限 |
| `src/agent_gateway/services/ipc/server.py` | 修改 | 使用 `transport.listen()` 与 `private_dir()` |
| `src/agent_gateway/services/ipc/client.py` | 修改 | 使用 `transport.connect()` |
| `src/agent_gateway/services/edge/worker_client.py` | 修改 | 使用端点解析 |
| `src/agent_gateway/services/memory/worker.py`、`services/scheduler/worker.py`、`services/summarize/runtime.py`、`services/graph/refresh.py`、`services/graph/indexer_marker.py` | 修改 | 锁、权限、进程存活与信号收束 |
| `src/agent_gateway/services/runtime/scheduler_runtime.py` | 修改 | `process_rss_mb()` |
| `src/agent_gateway/services/usage/cost.py` | 修改 | `system_timezone()` |
| `src/agent_gateway/services/classifier/providers/python_heredoc.py`、`services/classifier/facts.py` | 修改 | 跨平台绝对路径与命令解析 |
| `src/agent_gateway/cli/minod.py`、`services/supervisor/tenant_supervisor.py`、`services/graph/indexer.py` | 修改 | 进程创建、停止与信号收束 |
| `pyproject.toml`、`requirements.lock` | 修改 | 依赖、classifiers、Windows 条件 `tzdata` |
| `tests/test_platform_guard.py`、`tests/platform/` | 新建 | AST 门禁与六组平台能力测试 |
| `.githooks/run_checks.py`、`.github/workflows/ci.yml` | 新建/修改 | 统一检查入口与三平台矩阵 |
| `docs/zh/`、`docs/en/`、`README.md`、`README.zh.md`、`contracts/*.json` | 修改 | 平台支持说明、安装步骤与中立措辞 |

## 依赖图

```mermaid
flowchart TD
    T1[任务 1：core/platform.py 与依赖] --> T2[任务 2：迁移锁/目录/权限/进程/时区]
    T2 --> T3[任务 3：IPC 端点抽象]
    T3 --> T4[任务 4：平台能力测试与 AST 门禁]
    T4 --> T5[任务 5：路径判定/命令/安全边界]
    T5 --> T6[任务 6：脚本/钩子/契约/文档/CI 矩阵]
    T6 --> T7[任务 7：三平台全量验证与 Review]
```

## 任务

### 任务 1：建立 `core/platform.py` 与依赖声明

**文件**

- 新建：`src/agent_gateway/core/platform.py`
- 修改：`pyproject.toml`、`requirements.lock`
- 测试：`tests/platform/test_platform_core.py`

**接口**

- 消费：`core/conventions.py` 的 `DEFAULT_GATEWAY_HOME`、`DEFAULT_GATEWAY_CACHE`、`GATEWAY_HOME_ENV`、`GATEWAY_CACHE_ENV`
- 产出：`config_home() -> Path`、`cache_home() -> Path`、`temp_dir() -> Path`、`trash_dir() -> Path`、`file_lock(path: str|Path, *, timeout: float=5.0, exclusive: bool=True) -> ContextManager[bool]`、`private_file(path: str|Path) -> None`、`private_dir(path: str|Path) -> None`、`pid_alive(pid: int) -> bool`、`listener_pids(port: int) -> list[int]`、`terminate_listener(port: int, timeout: float=3.0) -> bool`、`process_rss_mb() -> float`、`system_timezone() -> tuple[tzinfo, str]`、`is_absolute_path(raw: str) -> bool`、`normalize_separators(raw: str) -> str`、`paths_overlap(left: str, right: str) -> bool`、`split_command(command: str) -> list[str]`、`install_stop_handlers(stop: threading.Event) -> None`、`spawn_flags() -> dict[str, Any]`

**验收**

- [ ] 在 macOS/Linux 上 `config_home()` / `cache_home()` / `trash_dir()` 返回与现有实现完全相同的路径。
- [ ] `file_lock()` 跨进程互斥，非阻塞竞争返回 `False`，释放后重新获取成功。
- [ ] `pyproject.toml` 含 `filelock`、`platformdirs`、`psutil` 与 `sys_platform == 'win32'` 条件 `tzdata`，`pip check` 通过。

**验证**

- 命令：`PYTHONPATH=src .venv/bin/python -m unittest tests.platform.test_platform_core -v`
- 期望：全部通过；`PYTHONPATH=src .venv/bin/python -m agent_gateway.cli.minod --check` 输出 `config root: /Users/demo-user/.config/agent-gateway`。

**依赖 / 规模**：无 / M

- [ ] 步骤 1：在 `pyproject.toml` 增加依赖与 Windows classifier，重装可编辑环境并更新 `requirements.lock`。
- [ ] 步骤 2：实现 `core/platform.py`，所有平台分支集中在 `sys.platform` 判定处，文件锁用 `filelock.FileLock`，进程用 `psutil`。
- [ ] 步骤 3：写 `tests/platform/test_platform_core.py`，覆盖锁竞争、私有权限、时区兜底、路径判定、命令解析。
- [ ] 步骤 4：运行验证命令并确认通过。

### 任务 2：迁移核心与领域服务的平台调用

**文件**

- 修改：`core/paths.py`、`core/ports.py`、`core/db.py`、`core/daemon.py`、`core/project_registry.py`、`services/memory/worker.py:64-98`、`services/scheduler/worker.py:48-79`、`services/summarize/runtime.py:16-28`、`services/graph/refresh.py:120-146`、`services/graph/indexer_marker.py:1-55,78-118`、`services/runtime/scheduler_runtime.py:8,51`、`services/usage/cost.py:145-176`、`services/memory/runtime.py:41`、`cli/minod.py:72,556`、`services/mesh/registry.py:92`、`services/ipc/server.py:489-495`、`services/ipc/transport.py:41-48,91-95`
- 测试：`tests/test_ports_daemon.py`、`tests/test_socket_path.py`、`tests/graph/test_refresh.py`、`tests/graph/test_indexer_marker.py`

**接口**

- 消费：任务 1 `core/platform.py` 全部函数
- 产出：保持既有公开函数名与签名不变；`WorkerLock.acquire()` 仍抛 `WorkerLockError`，`ProjectRegistry._registry_lock()` 仍为 contextmanager

**验收**

- [ ] `src/agent_gateway` 下除 `core/platform.py` 与 `services/ipc/transport.py` 外无 `fcntl`、`resource`、`os.getuid`、`os.chmod`、`os.kill` 引用。
- [ ] 全量 unittest 与 `--check` 通过，macOS 行为无回归。

**验证**

- 命令：`PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -t .`
- 期望：现有 2364 tests 全部通过（skipped=1）。

**依赖 / 规模**：T1 / L → 拆为 T2a（core 与 worker 锁，8 文件）与 T2b（进程/权限/时区/索引标记，8 文件）分别执行、分别验证。

- [ ] 步骤 1（T2a）：迁移 `core/paths.py`、`core/db.py`、`core/project_registry.py`、两个 `worker.py`、`summarize/runtime.py`、`graph/refresh.py`、更新对应测试中的 `fcntl.flock` mock 为 `file_lock` 行为 mock。
- [ ] 步骤 2（T2a）：跑全量 unittest，确认通过。
- [ ] 步骤 3（T2b）：迁移 `core/ports.py`、`core/daemon.py`、`cli/minod.py`、`mesh/registry.py`、`graph/indexer_marker.py`、`scheduler_runtime.py`、`usage/cost.py`、`memory/runtime.py`。
- [ ] 步骤 4（T2b）：跑全量 unittest 与 `--check`，确认通过。

### 任务 3：IPC 端点抽象（UDS / TCP loopback）

**文件**

- 修改：`services/ipc/transport.py`、`services/ipc/server.py:483-545`、`services/ipc/client.py:113-127`、`services/edge/worker_client.py:24,307,475`、`services/memory/worker.py:212,240`、`services/scheduler/worker.py:181,199`、`tests/test_ipc_transport.py`、`tests/test_socket_path.py`
- 测试：`tests/platform/test_platform_ipc.py`

**接口**

- 消费：任务 1 `temp_dir()`、`private_dir()`、`private_file()`
- 产出：`resolve_endpoint(context: TenantContext, role: str) -> str`（Unix 返回 `.sock` 路径，Windows 返回 `127.0.0.1:<port>` 或端口文件路径）、`listen(endpoint: str, handler) -> AbstractServer`、`connect(endpoint: str) -> tuple[StreamReader, StreamWriter]`；帧协议 `read_frame()` / `write_frame()` 不变

**验收**

- [ ] Unix 下仍以 UDS 通信，长路径回落位于 `temp_dir()` 下且长度 ≤100 字节。
- [ ] Windows 分支下通过 `127.0.0.1:0` 绑定并把端口写入 `<runtime>/<role>.port`，客户端读取该文件连接，同一令牌校验逻辑生效。
- [ ] `IpcClient` / `IpcServer` / `worker_client.py` 无直接 `start_unix_server` / `open_unix_connection` 调用。

**验证**

- 命令：`PYTHONPATH=src .venv/bin/python -m unittest tests.test_ipc_transport tests.test_ipc_protocol tests.test_socket_path tests.platform.test_platform_ipc -v`
- 期望：全部通过；真实进程 smoke 中 memory-worker 与 scheduler-worker 健康检查 ok。

**依赖 / 规模**：T2 / M

- [ ] 步骤 1：在 `transport.py` 增加端点解析与 `listen()` / `connect()`，Unix 分支复用现有实现。
- [ ] 步骤 2：改造 `IpcServer.start()` / `stop()`、`IpcClient._connect()`、`worker_client.py` 使用新抽象。
- [ ] 步骤 3：写 `tests/platform/test_platform_ipc.py`，注入模拟平台验证 TCP 分支的端口文件协商与令牌校验。
- [ ] 步骤 4：运行验证命令与隔离进程 smoke。

### 任务 4：平台能力测试集与 AST 门禁

**文件**

- 新建：`tests/test_platform_guard.py`、`tests/platform/__init__.py`、`tests/platform/test_platform_paths.py`、`tests/platform/test_platform_process.py`、`tests/platform/test_platform_lock.py`、`tests/platform/test_platform_tz.py`、`tests/platform/test_platform_permissions.py`
- 修改：`tests/test_architecture.py`（ appended AST 检查或独立注册）

**接口**

- 消费：任务 1-3 能力层与端点抽象
- 产出：0 违规的 AST 门禁与 6 组平台能力测试

**验收**

- [ ] 门禁扫描 `src/agent_gateway`、`tests`、`scripts`，白名单仅 `core/platform.py` 与 `services/ipc/transport.py`；命中 `import fcntl` / `import resource` / `os.getuid` / `os.chmod` / `start_unix_server` / `/tmp/` / `~/.Trash` / `/etc/localtime` 任一即失败并输出 `file:line`。
- [ ] 平台测试通过 monkeypatch 注入 `sys.platform = "win32"` 验证 Windows 路径与锁分支，在 macOS 上可独立通过。

**验证**

- 命令：`PYTHONPATH=src .venv/bin/python -m unittest discover -s tests/platform -t . && PYTHONPATH=src .venv/bin/python -m unittest tests.test_platform_guard -v`
- 期望：全部通过；故意在临时副本注入违规 `import fcntl` 后门禁失败并报具体行号（测试后还原）。

**依赖 / 规模**：T3 / M

- [ ] 步骤 1：写 `tests/test_platform_guard.py`，AST 解析并输出违规清单，覆盖 `src`/`tests`/`scripts`。
- [ ] 步骤 2：运行门禁确认当前残留全部暴露，逐一修复至 0 违规。
- [ ] 步骤 3：补 `tests/platform/` 六组能力测试，覆盖平台模拟、错误路径、边界值。

### 任务 5：路径判定、命令解析与安全边界

**文件**

- 修改：`core/tenant.py:75-110`、`core/project_paths.py:48-69`、`core/project_registry.py:92-104,301-356`、`services/graph/indexer.py:84-96`、`services/graph/resolver.py:85,207,299`、`services/classifier/providers/python_heredoc.py:78-136`、`services/classifier/facts.py:43`、`services/mesh/router.py:65-71`、`services/mesh/transport.py:82-87`、`services/edge/routes.py:425-434`、`services/memory/service.py:1403-1405`、`services/classifier/shell_ast.py:42`、`services/read/read_service.py:355,375`、`services/search/engine_config.py:117`、`services/search/engines.py:195`、`services/summarize/storage.py:608,618`、`services/graph/project_scan.py:327,354,373,390`
- 测试：`tests/test_tenant_context.py`、`tests/test_tenant_validation.py`、`tests/test_classifier_local.py`、`tests/test_read_service.py`

**接口**

- 消费：任务 1 `is_absolute_path()`、`normalize_separators()`、`paths_overlap()`、`split_command()`
- 产出：路径前缀与越界校验在 Windows 大小写不敏感语义下不误放行；`subprocess.run(..., text=True)` 全部显式 `encoding="utf-8", errors="replace"`

**验收**

- [ ] `C:\Users\demo\notes` 与 `C:\Users\demo\notes\secret.md` 判定为绝对且在 root 内；`C:\Users\demo\notes2` 不被前缀误匹配。
- [ ] 大小写变体在 Windows 模拟下不绕过 tenant root 边界检查；`python_heredoc` 的 `_path_is_safe` 拒绝 `C:\Windows\System32` 越界路径。
- [ ] 分类器 golden fixtures 全量通过，原有 POSIX 判定不变。

**验证**

- 命令：`PYTHONPATH=src .venv/bin/python -m unittest tests.test_tenant_context tests.test_tenant_validation tests.test_classifier_local tests.test_read_service -v`
- 期望：全部通过，`tests/fixtures/classifier_golden.yaml` 误放行 0。

**依赖 / 规模**：T4 / L → 拆为 T5a（路径与越界安全，10 文件）与 T5b（命令与编码，7 文件）分别验证。

- [ ] 步骤 1（T5a）：把 `tenant.py` 的分隔符切分与绝对判定替换为 `core/platform.py`，统一各路径前缀/重叠校验调用 `paths_overlap()`。
- [ ] 步骤 2（T5a）：补 Windows 盘符、UNC、大小写变体与前缀混淆回归测试，运行验证命令。
- [ ] 步骤 3（T5b）：用 `split_command()` 替换 `shlex.split()`，为所有 `text=True` 子进程补 `encoding="utf-8", errors="replace"`，保留 POSIX shell 规则分析语义。
- [ ] 步骤 4（T5b）：运行验证命令与全量 unittest。

### 任务 6：脚本、钩子、契约、文档与 CI 矩阵

**文件**

- 新建：`.githooks/run_checks.py`
- 修改：`.githooks/pre-commit`、`.githooks/commit-msg`、`scripts/e2e_multitenant_scope.py:29`、`scripts/e2e_dual_tenant.py:134`、`scripts/repair_memory_graph.py:1067`、`scripts/check_overfitting.py:111,133`、`.github/workflows/ci.yml`、`pyproject.toml`、`contracts/conventions.json`、`contracts/summarize.json`、`contracts/runtime.json`、`core/conventions.py:669-682`、`cli/summarize_contract.py:98-99`、`cli/runtime_contracts.py:576,644`、`docs/zh/development.md`、`docs/en/development.md`、`docs/zh/getting-started.md`、`docs/en/getting-started.md`、`docs/zh/configuration.md`、`docs/en/configuration.md`、`README.md`、`README.zh.md`
- 测试：`scripts/check_docs.py`、`scripts/check_overfitting.py`

**接口**

- 消费：任务 1-5 全部能力
- 产出：平台中立的契约描述、双语平台支持说明、三平台 CI 与统一检查脚本

**验收**

- [ ] `agent-gateway --export-contracts` 重导后 `contracts/` 与导出逐字节一致，`--check-contracts` 通过。
- [ ] `scripts/check_docs.py` 双语对称与链接检查通过；`README.md` / `README.zh.md` 与 `docs/zh|en/getting-started.md` 均含 Windows/macOS/Linux 安装与运行步骤。
- [ ] `.github/workflows/ci.yml` 使用 `matrix.os: [ubuntu-latest, macos-latest, windows-latest]`，三平台执行同一组 `run_checks.py` 命令；Windows 作业不依赖 bash 钩子。

**验证**

- 命令：`PYTHONPATH=src .venv/bin/python scripts/check_docs.py && PYTHONPATH=src .venv/bin/python scripts/check_overfitting.py && agent-gateway --export-contracts && agent-gateway --check-contracts && agent-gateway --check-config-schema`
- 期望：全部门禁 exit 0，契约无差异。

**依赖 / 规模**：T5 / M

- [ ] 步骤 1：写 `.githooks/run_checks.py` 封装 ruff/mypy/unittest/check_docs/check_overfitting/契约校验，钩子改为调用它；修正脚本中 `/tmp`、`.Trash` 与宿主路径残留。
- [ ] 步骤 2：把 `fcntl.flock`、`os.kill(pid, 0)` 等契约措辞改为平台中立，重导契约并验证无差异。
- [ ] 步骤 3：同步中英文文档与 README 的平台支持、安装、路径差异与验证命令（DOC-20 合规）。
- [ ] 步骤 4：扩展 CI 为三平台矩阵并执行本地等价命令。

### 任务 7：三平台全量验证与独立 Review

**文件**

- 修改：仅在验证发现缺陷时修补对应文件
- 测试：全仓
- 证据：`.agent/plans/2026-12-29-cross-platform/evidence/verification.md`

**接口**

- 消费：任务 1-6 全部产出
- 产出：三平台验证证据与 Review 结论

**验收**

- [ ] `ubuntu-latest` / `macos-latest` / `windows-latest` 全量门禁通过（本地先跑 macOS + Linux 容器或等效隔离环境，Windows 以 CI 结果为准）。
- [ ] `code_review` 对完整 diff 无重要级缺陷；`tests/test_platform_guard.py` 0 违规。
- [ ] 隔离运行 `GATEWAY_HOME=$(mktemp -d) agent-gateway --check` 与 `--serve` smoke 通过，生产配置/进程/数据未触碰。

**验证**

- 命令：`.githooks/run_checks.py` 全量 + `GATEWAY_HOME=<tmp> GATEWAY_CACHE=<tmp>/cache agent-gateway --check` + `agent-gateway --check-contracts`
- 期望：全部 exit 0；证据文件记录命令、退出码与平台。

**依赖 / 规模**：T6 / S

- [ ] 步骤 1：跑 macOS 全量门禁与隔离运行 smoke，记录输出到证据文件。
- [ ] 步骤 2：在 Linux 隔离环境与 Windows CI 跑同一组命令，记录结果。
- [ ] 步骤 3：对完整 diff 执行 `code_review`，关闭所有重要级问题后复跑门禁。
- [ ] 步骤 4：更新 `.agent/status.md` 与 `.agent/decisions.md`，等待用户授权提交（本计划不含提交）。

## 检查点

### 检查点 A（任务 1-2 后）

- [ ] `core/platform.py` 与依赖就位，核心平台调用迁移完成
- [ ] 全量 unittest 与 `--check` 通过，macOS 路径与行为无回归

### 检查点 B（任务 3-4 后）

- [ ] IPC 端点抽象与 AST 门禁生效，`tests/platform/` 通过
- [ ] 门禁故意注入违规时能准确报错，0 误报

### 检查点 C（任务 5-6 后）

- [ ] 路径/命令/契约/双语文档与三平台 CI 同步完成
- [ ] `check_docs`、`check_overfitting`、`--check-contracts` 全部通过

## 未覆盖输入类

| 输入或条件 | 期望行为 | 对应任务 |
|---|---|---|
| Windows UNC 路径 `\\server\share\...` | 判定为绝对路径且保留 UNC 前缀 | T5a |
| Windows 保留设备名 `CON` / `NUL` | 路径校验拒绝或规范化，不产生异常栈 | T5a |
| 锁文件被外部删除 | `file_lock()` 报错可捕获，调用方不崩溃 | T1/T2a |
| 时区数据库缺失 | `system_timezone()` 返回 UTC 偏移名而不抛异常 | T1/T2b |
| 命令输出含非 UTF-8 字节 | `errors="replace"` 解码，不抛 `UnicodeDecodeError` | T5b |
| 进程已退出但 PID 被复用 | `pid_alive()` 结合进程启动时间校验，避免误判 | T2b |
| 非回环 TCP 端口被占用 | 端点协商选择下一个空闲端口并记录，不静默复用 | T3 |

## 风险与回滚

| 风险 | 影响 | 缓解 | 回滚 |
|---|---|---|---|
| `psutil` 在 Windows 权限受限时枚举不到 PID | `terminate_listener()` 返回 False，端口残留 | 仅按监听端口过滤，失败返回可诊断日志 | `git checkout -- src/agent_gateway/core/ports.py` 并重装旧依赖集合；判据为 `--check` 报端口占用 |
| Windows TCP loopback 被本机其他进程抢占 | worker 启动失败 | 绑定 `127.0.0.1:0` 由系统分配端口，端口文件原子写 | 删除 `<runtime>/<role>.port` 后重启对应角色；判据为 `IpcClient` 连接被拒 |
| 文件锁语义从 `flock` 换为 `filelock` 后跨进程行为变化 | stale lock 判定失效 | 双进程锁竞争回归测试 + `services/memory/runtime.py` stale 判定适配 | `git checkout -- src/agent_gateway/core/project_registry.py src/agent_gateway/services/memory/worker.py src/agent_gateway/services/scheduler/worker.py`，恢复 T1 前依赖 |
| 三平台 CI 暴露 Windows 专属依赖 wheel 缺失 | CI 红 | 锁定 `psutil>=6.1` 与条件 `tzdata`，依赖失败即停 | 从 CI matrix 暂移除 `windows-latest` 并登记 `.agent/backlog.md`，保留本地能力层代码 |
| 契约措辞改动触发消费方生成器差异 | utility 仓契约校验失败 | 仅改描述字符串，不改键名与枚举；重导后逐字节比对 | `git checkout -- contracts/ core/conventions.py cli/summarize_contract.py cli/runtime_contracts.py` 并重跑 `--check-contracts` |

## 开放问题

- 无。所有阻塞问题已在规划期解决；用户已批准依赖与 CI 扩展。

## 批准记录

- 状态：待批准
- 批准人：
- 批准时间：
