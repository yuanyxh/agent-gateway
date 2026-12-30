# 跨平台验证证据（2026-12-30，UTC+8）

## 平台与范围

- 本地实测：macOS 27.3.0 / Python 3.12.16（darwin arm64）。
- Windows / Linux：已配置 `.github/workflows/ci.yml` 三平台矩阵（`ubuntu-latest`、`macos-latest`、`windows-latest`），同一入口 `python .githooks/run_checks.py --all --build`；当前环境无 Linux 容器与 Windows 真机，实际 CI 结果待外网环境执行。Windows 分支通过 `mock.patch.object(plat, "WINDOWS", True)` 与 `ntpath` 模拟测试覆盖。

## 命令与退出码

| 命令 | 平台 | 退出码 | 结果 |
| --- | --- | --- | --- |
| `.venv/bin/ruff format --check src tests scripts` | macOS | 0 | 621 files already formatted |
| `.venv/bin/ruff check src tests scripts` | macOS | 0 | All checks passed |
| `.venv/bin/mypy` | macOS | 0 | Success: no issues found in 566 source files |
| `PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -t .` | macOS | 0 | Ran 2422 tests, OK (skipped=1) |
| `PYTHONPATH=src .venv/bin/python -m unittest tests.test_platform_guard` | macOS | 0 | Ran 4 tests, OK（0 违规） |
| `PYTHONPATH=src .venv/bin/python -m unittest discover -s tests/platform -t .` | macOS | 0 | Ran 41 tests, OK |
| `PYTHONPATH=src .venv/bin/python scripts/check_docs.py` | macOS | 0 | 55 markdown files, 1710 content lines |
| `PYTHONPATH=src .venv/bin/python scripts/check_overfitting.py` | macOS | 0 | 772 files, 0 findings |
| `.venv/bin/agent-gateway --check-contracts` | macOS | 0 | contracts ok |
| `.venv/bin/agent-gateway --check-config-schema` | macOS | 0 | config schema ok |
| `.venv/bin/python .githooks/run_checks.py` | macOS | 0 | 统一入口全部通过 |
| `GATEWAY_HOME=<tmp>/home GATEWAY_CACHE=<tmp>/cache agent-gateway --check` | macOS 隔离 | 0 | check passed（默认端口 9002/8614） |
| `GATEWAY_HOME=<tmp>/home GATEWAY_CACHE=<tmp>/cache agent-gateway --serve` | macOS 隔离 | 0 | `GET /health` → 200（合成 provider 配置，无生产凭据） |

AST 门禁注入验证：在临时目录写入 `import fcntl` 与 `os.chmod(...)`，`scan_repo` 输出 `<tmp>/sample.py:1: import fcntl` 与 `<tmp>/sample.py:3: call os.chmod`，能准确报具体行号。

## 独立 Review 与修复

独立子 agent 对完整 diff 执行标准档审查，结论「需修改」。已复现并修复的关键项：

1. `services/ipc/transport.py`：TCP 端口文件单实例互斥 + 存活校验 + 5 秒首帧握手超时 + 端口范围校验 + 唯一临时文件名 + 锁保护删除；UDS 长路径改用跨进程稳定的 `user_id()` 并创建父目录。
2. `services/classifier/providers/python_heredoc.py`：Windows 绝对路径安全判定改用 `path_within()`（含 `ntpath.normpath` 归一化与大小写折叠），关闭 `C:\work\notes\..\..\Windows\System32\x` 越界。
3. `core/project_registry.py`：`_matches_root` 从双向 `paths_overlap` 改回单向 `path_within`，路径规范化收束到 `canonical_path`。
4. `core/platform.py`：`pid_alive` 始终检查存活/僵尸态；`process_started_at` 暴露给 `indexer_marker`；`listener_pids` 排除 PID 0；`file_lock` 在 Windows 释放后保留锁文件；移除被忽略的 `exclusive` 参数；异步信号安装/移除统一收束，`core/signals.py` 退化为转发层。
5. `.githooks/*`、`tests/platform/test_platform_core.py`：Windows venv 路径、`PYTHONPATH` 保留、commit message 编码容错、POSIX 默认测试在 Windows 跳过。
6. 意外测试产物 `<TMP>/x` 已移入废纸篓；`XDG_DATA_HOME` 已同步双语配置文档。

修复后复跑全量 2422 tests、所有静态/类型/文档/反过拟合/契约门禁均通过。

## 遗留说明

- Windows 真机与 Linux 容器的 CI 实际执行未在本地完成，应以 GitHub Actions 或等价环境结果为准。
- `requirements.lock` 中的 `en_core_web_sm` URL 依赖来自 spaCy 解析锁文件，未新增到 `pyproject.toml` 直接依赖；若 Windows CI 网络受限需关注该来源。
- `services/runtime/scheduler_runtime.py::rss_peak_mb()` 由峰值 RSS 改为当前 RSS（跨平台能力层只提供 `psutil` 当前 RSS），语义变化已在计划中记录。
