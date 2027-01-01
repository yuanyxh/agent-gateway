"""Single boundary for operating-system differences.

All platform-specific primitives live here so callers stay portable and a single
AST guard can detect new coupling. Paths, locks, permissions, processes,
timezones, command parsing and signal handling are exposed behind neutral APIs.
"""

from __future__ import annotations

import asyncio
import os
import posixpath
import shlex
import signal
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone, tzinfo
from pathlib import Path
from typing import Any, Iterator
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import filelock
import platformdirs
import psutil

from agent_gateway.core.conventions import (
    DEFAULT_GATEWAY_CACHE,
    DEFAULT_GATEWAY_HOME,
    GATEWAY_CACHE_ENV,
    GATEWAY_HOME_ENV,
)

WINDOWS = sys.platform == "win32"
DARWIN = sys.platform == "darwin"
LINUX = sys.platform.startswith("linux")


class PlatformLockBusy(RuntimeError):
    """A non-blocking lock could not be acquired."""


def _expand(value: str) -> Path:
    return Path(os.path.abspath(os.path.expanduser(value)))


def _env_path(env: str, default: str) -> Path:
    explicit = (os.environ.get(env) or "").strip()
    if explicit:
        return _expand(explicit)
    if default.startswith("~"):
        return _expand(default)
    return Path(default)


def _user_dirs() -> Any:
    """Platform directory helper, injectable in tests."""
    return platformdirs


def config_home() -> Path:
    """Writable state root: config, databases and notes."""
    if WINDOWS:
        return _env_path(
            GATEWAY_HOME_ENV,
            str(Path(_user_dirs().user_config_dir("agent-gateway", appauthor=False))),
        )
    return _env_path(GATEWAY_HOME_ENV, DEFAULT_GATEWAY_HOME)


def cache_home() -> Path:
    """Disposable cache root: logs, model caches and debug artifacts."""
    if WINDOWS:
        return _env_path(
            GATEWAY_CACHE_ENV,
            str(Path(_user_dirs().user_cache_dir("agent-gateway", appauthor=False))),
        )
    return _env_path(GATEWAY_CACHE_ENV, DEFAULT_GATEWAY_CACHE)


def user_id() -> str:
    """Stable per-user identifier for shared temporary resource naming."""
    if hasattr(os, "getuid"):
        return str(os.getuid())
    import hashlib

    return hashlib.sha256(
        str(Path.home()).encode("utf-8", errors="replace")
    ).hexdigest()[:12]


def temp_dir() -> Path:
    """Platform temporary directory root."""
    return Path(os.path.abspath(tempfile.gettempdir()))


def trash_dir() -> Path:
    """Recoverable trash root for corrupt databases and quarantined files."""
    if WINDOWS:
        return (
            Path(_user_dirs().user_data_dir("agent-gateway", appauthor=False))
            / ".trash"
        )
    if DARWIN:
        return Path(os.path.expanduser("~")) / ".Trash"
    xdg = os.environ.get("XDG_DATA_HOME") or "~/.local/share"
    return Path(os.path.expanduser(xdg)) / "Trash" / "files"


@contextmanager
def file_lock(
    path: str | Path,
    *,
    timeout: float = 5.0,
    blocking: bool = True,
) -> Iterator[bool]:
    """Acquire a cross-process exclusive advisory lock; yields True when acquired."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    handle = filelock.FileLock(str(target), timeout=timeout if blocking else 0)
    try:
        handle.acquire(blocking=blocking, timeout=timeout if blocking else 0)
    except filelock.Timeout as exc:
        raise PlatformLockBusy(f"lock busy: {target}") from exc
    try:
        yield True
    finally:
        handle.release()
        if WINDOWS and not target.exists():
            try:
                target.write_text("", encoding="utf-8")
            except OSError:
                pass


def private_file(path: str | Path) -> None:
    """Apply owner-only permissions where the OS supports POSIX mode bits."""
    if WINDOWS:
        return
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def private_dir(path: str | Path) -> None:
    """Apply owner-only directory permissions where supported."""
    if WINDOWS:
        return
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass


def readonly_dir(path: str | Path) -> None:
    """Apply owner read/execute directory permissions where supported."""
    if WINDOWS:
        return
    try:
        os.chmod(path, 0o500)
    except OSError:
        pass


def is_privileged_user() -> bool:
    """Whether the current user bypasses POSIX file mode checks."""
    return not WINDOWS and hasattr(os, "geteuid") and os.geteuid() == 0


def pid_alive(pid: int, *, started_at: float | None = None) -> bool:
    """Whether `pid` is a live process, optionally confirming its start time."""
    if pid <= 0:
        return False
    try:
        proc = psutil.Process(pid)
        if not proc.is_running() or proc.status() == psutil.STATUS_ZOMBIE:
            return False
        if started_at is not None:
            return bool(abs(proc.create_time() - started_at) <= 2.0)
        return True
    except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
        return False


def listener_pids(port: int) -> list[int]:
    """PIDs with a TCP listener on `port`, empty when unknown.

    On macOS, `net_connections` may be blocked by TCC; fall back to own
    process connections so self-owned listeners stay visible.
    """
    found: set[int] = set()
    try:
        for conn in psutil.net_connections(kind="inet"):
            if (
                conn.status == psutil.CONN_LISTEN
                and conn.laddr
                and conn.laddr.port == port
                and conn.pid
                and conn.pid > 0
            ):
                found.add(conn.pid)
        return sorted(found)
    except (psutil.AccessDenied, OSError):
        pass
    if DARWIN:
        for proc in psutil.process_iter(attrs=["pid"]):
            pid = proc.info.get("pid")
            if not isinstance(pid, int):
                continue
            try:
                for conn in psutil.Process(pid).net_connections(kind="inet"):
                    if (
                        conn.status == psutil.CONN_LISTEN
                        and conn.laddr
                        and conn.laddr.port == port
                    ):
                        found.add(pid)
                        break
            except (psutil.Error, OSError):
                continue
    return sorted(found)


def terminate_listener(port: int, timeout: float = 3.0) -> bool:
    """Terminate listeners on `port`; never kill unrelated clients."""
    pids = [pid for pid in listener_pids(port) if pid != os.getpid()]
    if not pids:
        return is_port_available(port)
    for pid in pids:
        try:
            proc = psutil.Process(pid)
            proc.terminate()
        except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
            continue
    if _wait_port_available(port, timeout):
        return True
    for pid in pids:
        try:
            proc = psutil.Process(pid)
            proc.kill()
        except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
            continue
    return _wait_port_available(port, 1.0)


def is_port_available(port: int, host: str = "127.0.0.1") -> bool:
    """Whether `host:port` can be bound right now (bind only, no listen)."""
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        try:
            sock.bind((host, port))
        except OSError:
            return False
    return True


def _wait_port_available(port: int, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if is_port_available(port):
            return True
        time.sleep(0.1)
    return is_port_available(port)


def process_started_at(pid: int) -> float | None:
    """Process creation timestamp in epoch seconds, or None when unavailable."""
    if pid <= 0:
        return None
    try:
        return float(psutil.Process(pid).create_time())
    except (psutil.Error, OSError):
        return None


def process_rss_mb() -> float:
    """Resident set size of the current process in MiB."""
    try:
        return float(psutil.Process(os.getpid()).memory_info().rss / (1024 * 1024))
    except (psutil.Error, OSError):
        return 0.0


def system_timezone() -> tuple[tzinfo, str]:
    """Resolve the IANA system timezone, falling back to a fixed UTC offset."""
    candidates: list[str] = []
    if not WINDOWS:
        try:
            localtime = Path("/etc/localtime").resolve()
            marker = "/zoneinfo/"
            text = str(localtime)
            if marker in text:
                candidates.append(text.split(marker, 1)[1])
        except OSError:
            pass
        try:
            candidates.append(Path("/etc/timezone").read_text(encoding="utf-8").strip())
        except OSError:
            pass
    for name in candidates:
        if not name:
            continue
        try:
            return ZoneInfo(name), name
        except (ZoneInfoNotFoundError, ValueError):
            continue
    local = datetime.now().astimezone()
    offset = local.utcoffset() or timedelta(0)
    if offset == timedelta(0):
        return timezone.utc, "UTC"
    total_seconds = int(offset.total_seconds())
    sign = "+" if total_seconds >= 0 else "-"
    absolute = abs(total_seconds)
    hours, remainder = divmod(absolute, 3600)
    minutes = remainder // 60
    name = f"UTC{sign}{hours:02d}:{minutes:02d}"
    return timezone(offset, name), name


def normalize_separators(raw: str) -> str:
    """Convert both Windows and POSIX separators to POSIX for logical paths."""
    return raw.replace("\\", "/")


def logical_join(*parts: str) -> str:
    """Join POSIX-style logical paths (used for embedded source-path analysis)."""
    return posixpath.join(*parts)


def logical_normpath(raw: str) -> str:
    """Normalize POSIX-style logical paths without consulting host OS semantics."""
    return posixpath.normpath(raw)


def logical_dirname(raw: str) -> str:
    """Return the directory portion of a POSIX-style logical path."""
    return posixpath.dirname(raw)


def logical_splitext(raw: str) -> tuple[str, str]:
    """Split the extension of a POSIX-style logical path."""
    return posixpath.splitext(raw)


def is_absolute_path(raw: str) -> bool:
    """Accept POSIX absolute paths and Windows drive/UNC absolute paths."""
    normalized = normalize_separators(raw)
    if normalized.startswith("/"):
        return True
    if WINDOWS:
        return os.path.isabs(raw) or (
            len(normalized) >= 3
            and normalized[0].isalpha()
            and normalized[1] == ":"
            and normalized[2] in "/"
        )
    return False


def _drive_of(normalized: str) -> str:
    if len(normalized) >= 2 and normalized[0].isalpha() and normalized[1] == ":":
        return normalized[0].upper()
    return ""


def _casefold(raw: str) -> str:
    """Apply host-independent case normalization for Windows path comparisons."""
    import ntpath

    return normalize_separators(ntpath.normcase(raw))


def _same_prefix(left: str, right: str) -> bool:
    """Whether `right` names `left` or a descendant under platform semantics."""
    if not WINDOWS:
        return right == left or right.startswith(left.rstrip("/") + "/")
    l_norm = _casefold(normalize_separators(left)).rstrip("/")
    r_norm = _casefold(normalize_separators(right)).rstrip("/")
    if _drive_of(l_norm) and _drive_of(l_norm) != _drive_of(r_norm):
        return False
    return r_norm == l_norm or r_norm.startswith(l_norm + "/")


def _canonical_path(raw: str) -> str:
    """Normalize a path under the target platform without relying on host cwd."""
    expanded = os.path.expanduser(raw)
    normalized = normalize_separators(expanded)
    if WINDOWS:
        import ntpath

        return normalize_separators(ntpath.normpath(normalized))
    return os.path.abspath(normalized)


def canonical_path(raw: str) -> str:
    """Normalize a path under the target platform without host cwd leakage."""
    return _canonical_path(raw)


def path_within(root: str, candidate: str) -> bool:
    """Whether `candidate` is `root` itself or a descendant of `root`."""
    l_abs = _casefold(_canonical_path(root)) if WINDOWS else _canonical_path(root)
    r_abs = (
        _casefold(_canonical_path(candidate)) if WINDOWS else _canonical_path(candidate)
    )
    return _same_prefix(l_abs, r_abs)


def paths_overlap(left: str, right: str) -> bool:
    """Whether two filesystem paths are equal or one contains the other."""
    l_abs = _casefold(_canonical_path(left)) if WINDOWS else _canonical_path(left)
    r_abs = _casefold(_canonical_path(right)) if WINDOWS else _canonical_path(right)
    return _same_prefix(l_abs, r_abs) or _same_prefix(r_abs, l_abs)


def logical_path_within(root: str, candidate: str) -> bool:
    """Whether a POSIX-style logical path stays under a logical prefix."""
    base = logical_normpath(root)
    target = logical_normpath(candidate)
    if base == "/":
        return target.startswith("/")
    return target == base or target.startswith(base.rstrip("/") + "/")


def split_command(command: str) -> list[str]:
    """Split a command string using POSIX shell quoting rules."""
    return shlex.split(command, posix=True)


def available_signals() -> list[int]:
    """Signals used for graceful shutdown on this platform."""
    result: list[int] = [signal.SIGTERM, signal.SIGINT]
    hup = getattr(signal, "SIGHUP", None)
    if hup is not None:
        result.append(hup)
    return result


def install_async_stop_handlers(stop: Any) -> list[int]:
    """Register shutdown signals on the running asyncio loop; return installed signals."""
    loop = asyncio.get_running_loop()
    installed: list[int] = []
    for sig in available_signals():
        try:
            loop.add_signal_handler(sig, stop.set)
            installed.append(sig)
        except (NotImplementedError, RuntimeError, ValueError, OSError):
            pass
    return installed


def remove_async_stop_handlers(signals: list[int]) -> None:
    """Remove previously installed asyncio stop handlers."""
    loop = asyncio.get_running_loop()
    for sig in signals:
        try:
            loop.remove_signal_handler(sig)
        except (NotImplementedError, RuntimeError, ValueError, OSError):
            pass


def install_stop_handlers(stop: threading.Event) -> None:
    """Map graceful shutdown signals to `stop.set()` (main thread only)."""

    def _handle(_signum: int, _frame: object) -> None:
        stop.set()

    for sig in available_signals():
        try:
            signal.signal(sig, _handle)
        except (ValueError, OSError):
            pass


def capture_stop_handlers(handler: Any) -> dict[int, Any]:
    """Install `handler` for shutdown signals and return previous handlers."""
    previous: dict[int, Any] = {}
    for sig in available_signals():
        try:
            previous[sig] = signal.signal(sig, handler)
        except (ValueError, OSError):
            pass
    return previous


def restore_stop_handlers(previous: dict[int, Any]) -> None:
    """Restore handlers captured by `capture_stop_handlers`."""
    for sig, handler in previous.items():
        try:
            signal.signal(sig, handler)
        except (ValueError, OSError):
            pass


def ignore_stop_signals() -> None:
    """Ignore shutdown signals during final cleanup."""
    for sig in available_signals():
        try:
            signal.signal(sig, signal.SIG_IGN)
        except (ValueError, OSError):
            pass


def spawn_flags() -> dict[str, Any]:
    """Platform-specific subprocess.Popen keyword arguments."""
    if WINDOWS:
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
    return {}


def decode_output(raw: bytes) -> str:
    """Decode subprocess bytes deterministically on every platform."""
    return raw.decode("utf-8", errors="replace")
