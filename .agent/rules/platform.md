# 跨平台适配规则

## PLT-01 平台差异单一收束

**规则**：所有操作系统差异（路径与目录、文件锁、文件权限、进程与端口管理、时区、路径判定、命令解析、信号与子进程创建）只能通过 `core/platform.py` 暴露；IPC 传输差异只允许在 `services/ipc/transport.py` 内实现。业务代码只调用能力层，不直接判断 `sys.platform` 或 `os.name`。

**禁止**：在能力层之外导入 `fcntl`、`resource`、`pwd`、`grp`、`termios`、`posixpath`、`msvcrt`、`winreg`；调用 `os.getuid`、`os.geteuid`、`os.chmod`、`os.kill`、`asyncio.start_unix_server`、`asyncio.open_unix_connection`；硬编码 `/tmp/`、`~/.Trash`、`/etc/localtime`、`/etc/timezone`、`/usr/sbin/lsof`、`/usr/sbin/ss`。

**验证**：`PYTHONPATH=src .venv/bin/python -m unittest tests.test_platform_guard` 扫描 `src/agent_gateway`、`tests`、`scripts`，违规输出 `file:line` 并以非零码退出；白名单仅 `core/platform.py` 与 `services/ipc/transport.py`。

## PLT-02 目标平台与统一验证

**规则**：支持 Windows、macOS、Linux 三个平台；CI 矩阵三平台执行同一组检查命令，本地通过 `.githooks/run_checks.py` 调用同一入口。测试临时目录一律来自 `tempfile.TemporaryDirectory()` 或 `core/platform.py`，不得依赖 `/tmp` 存在。

**禁止**：写只在单一平台成立的测试断言或脚本路径；依赖 bash 钩子作为唯一门禁入口。

**验证**：`.github/workflows/ci.yml` 含 `windows-latest`、`macos-latest`、`ubuntu-latest`；`tests/platform/` 通过注入模拟平台分支在三平台均可运行。

## PLT-03 路径与安全语义跨平台一致

**规则**：路径绝对判定、分隔符规范化、租户根越界校验与路径前缀匹配统一走 `core/platform.py`；Windows 大小写不敏感与盘符/UNC 语义必须被安全边界覆盖。子进程文本输出统一显式 `encoding="utf-8", errors="replace"`。

**禁止**：用字面量 `"/"` 切分操作系统路径或用 `startswith(root)` 判定目录包含关系；依赖 Windows 本地默认编码解码子进程输出。

**验证**：`tests/platform/test_platform_paths.py` 与 `tests/test_tenant_validation.py` 覆盖盘符、UNC、大小写变体与前缀混淆。

## PLT-04 依赖与契约平台中立

**规则**：平台能力依赖声明在 `pyproject.toml` 并按平台条件安装；对外契约与双语文档不得把 POSIX 机制写成保证，只描述可观察行为与受支持平台。

**禁止**：在 `contracts/*.json` 或面向人文档中承诺 `fcntl.flock`、`os.kill(pid, 0)` 等单一平台实现细节；引入需要 `pywin32` 的原生扩展。

**验证**：`agent-gateway --check-contracts`、`scripts/check_docs.py` 与 `tests/test_platform_guard.py` 全部通过。
