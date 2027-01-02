"""Alert protocol types and bounded registry."""

from __future__ import annotations

import json
import logging
import threading
import time
from collections import deque
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from dataclasses import dataclass, field

from agent_gateway.core.identity import log_identity

logger = logging.getLogger(__name__)

MAX_SINKS = 8
HISTORY_LIMIT = 200
SINK_TIMEOUT_SECONDS = 2.0
DEFAULT_DEDUP_COOLDOWN_SECONDS = 3600.0


@dataclass(frozen=True)
class AlertEvent:
    kind: str
    severity: str
    title: str
    body: str
    tenant_id: str = "local"
    scope_id: str = ""
    model: str = ""
    metric: str = ""
    dedup_key: str = ""
    occurred_at: float = field(default_factory=time.time)
    trace_id: str = ""


@dataclass(frozen=True)
class AlertSink:
    name: str
    emit: Callable[[AlertEvent], bool]


class AlertRegistry:
    """Dispatch alerts to registered sinks with deduplication and failure isolation."""

    def __init__(
        self,
        *,
        dedup_cooldown_seconds: float = DEFAULT_DEDUP_COOLDOWN_SECONDS,
        sink_timeout_seconds: float = SINK_TIMEOUT_SECONDS,
        max_sinks: int = MAX_SINKS,
        history_limit: int = HISTORY_LIMIT,
    ) -> None:
        self._dedup_cooldown = max(0.0, float(dedup_cooldown_seconds))
        self._sink_timeout = max(0.0, float(sink_timeout_seconds))
        self._max_sinks = max(1, int(max_sinks))
        self._history_limit = max(1, int(history_limit))
        self._sinks: list[AlertSink] = []
        self._history: deque[AlertEvent] = deque(maxlen=self._history_limit)
        self._last_emitted: dict[str, float] = {}
        self._lock = threading.Lock()

    def register(self, sink: AlertSink) -> bool:
        with self._lock:
            if len(self._sinks) >= self._max_sinks:
                logger.warning(
                    json.dumps(
                        {
                            "msg": "alert_sink_limit_reached",
                            "name": sink.name,
                            "max_sinks": self._max_sinks,
                        }
                    )
                )
                return False
            self._sinks.append(sink)
            return True

    @property
    def sinks(self) -> tuple[AlertSink, ...]:
        with self._lock:
            return tuple(self._sinks)

    @property
    def history(self) -> tuple[AlertEvent, ...]:
        with self._lock:
            return tuple(self._history)

    def emit(self, event: AlertEvent) -> int:
        with self._lock:
            sinks = tuple(self._sinks)
            if not sinks:
                return 0
            key = event.dedup_key or event.kind
            now = time.time()
            self._expire(now)
            last = self._last_emitted.get(key)
            if last is not None and now - last < self._dedup_cooldown:
                return 0
            self._last_emitted[key] = now
            if len(self._history) >= self._history_limit:
                logger.warning(
                    json.dumps(
                        {
                            "msg": "alert_history_overflow",
                            "limit": self._history_limit,
                            "kind": event.kind,
                        }
                    )
                )
            self._history.append(event)

        workers = min(len(sinks), self._max_sinks)
        pool = ThreadPoolExecutor(max_workers=workers)
        delivered = 0
        try:
            futures = {pool.submit(self._invoke, sink, event): sink for sink in sinks}
            for future, sink in futures.items():
                try:
                    if future.result(timeout=self._sink_timeout):
                        delivered += 1
                except FutureTimeout:
                    future.cancel()
                    logger.warning(
                        json.dumps(
                            {
                                "msg": "alert_sink_timeout",
                                "name": sink.name,
                                "kind": event.kind,
                                **log_identity(),
                            }
                        )
                    )
                except Exception as exc:  # noqa: BLE001 - isolate sink failures
                    logger.warning(
                        json.dumps(
                            {
                                "msg": "alert_sink_failed",
                                "name": sink.name,
                                "kind": event.kind,
                                "error": str(exc),
                                **log_identity(),
                            }
                        )
                    )
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
        return delivered

    @staticmethod
    def _invoke(sink: AlertSink, event: AlertEvent) -> bool:
        try:
            return bool(sink.emit(event))
        except Exception as exc:  # noqa: BLE001 - isolate sink failures
            logger.warning(
                json.dumps(
                    {
                        "msg": "alert_sink_failed",
                        "name": sink.name,
                        "error": str(exc),
                        **log_identity(),
                    }
                )
            )
            return False

    def _expire(self, now: float) -> None:
        cutoff = now - self._dedup_cooldown
        stale = [key for key, ts in self._last_emitted.items() if ts < cutoff]
        for key in stale:
            self._last_emitted.pop(key, None)
