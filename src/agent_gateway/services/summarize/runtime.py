"""Single-instance lock and AI run throttle."""

import fcntl
import os
import time

from agent_gateway.core.log_utils import setup_logging as _log_setup

from agent_gateway.services.summarize.constants import MIN_RUN_INTERVAL
from agent_gateway.services.summarize import constants as sum_constants


logger = _log_setup("summarize")


def _acquire_single_instance() -> bool:
    """Acquire the single-instance file lock. Returns False when an instance is already running (the caller exits)."""
    try:
        sum_constants.gateway_home_dir().mkdir(parents=True, exist_ok=True)
        fd = os.open(str(sum_constants.lock_file()), os.O_CREAT | os.O_RDWR, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            os.close(fd)
            return False
    except Exception:
        return True


def _throttle_ai_run() -> bool:
    """Returns False when less than MIN_RUN_INTERVAL has elapsed since the last full summary (prevents duplicate triggering).

    Read-only check; does not update last_run -- only _mark_run_success() records the
    time after a summary completes successfully, avoiding "write at run start" making a
    retry impossible within the 6h window after a failure.
    """
    try:
        sum_constants.gateway_home_dir().mkdir(parents=True, exist_ok=True)
        now = time.time()
        last = (
            float(sum_constants.last_run_file().read_text().strip())
            if sum_constants.last_run_file().exists()
            else 0.0
        )
        if now - last < MIN_RUN_INTERVAL:
            logger.info(
                f"Less than {MIN_RUN_INTERVAL // 3600} hours since the last summary, skipping (duplicate-trigger guard)"
            )
            return False
        return True
    except Exception:
        return True


def _mark_run_success() -> None:
    """Record last_run after a summary completes successfully, starting a new duplicate-prevention cooldown."""
    try:
        sum_constants.gateway_home_dir().mkdir(parents=True, exist_ok=True)
        sum_constants.last_run_file().write_text(str(time.time()))
    except Exception:
        pass
