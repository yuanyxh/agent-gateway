"""Notification protocol types and bounded dispatcher."""

from __future__ import annotations

import json
import logging
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from dataclasses import dataclass, field

from agent_gateway.core.identity import log_identity
from agent_gateway.services.alert.protocol import (
    DEFAULT_DEDUP_COOLDOWN_SECONDS,
    MAX_SINKS,
    SINK_TIMEOUT_SECONDS,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Notification:
    title: str
    body: str
    channel: str = "macos"
    severity: str = "warning"
    dedup_key: str = ""
    metadata: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class NotificationAdapter:
    name: str
    deliver: Callable[[Notification], bool]


class NotificationDispatcher:
    """Dispatch notifications to registered adapters with deduplication and isolation."""

    def __init__(
        self,
        *,
        dedup_cooldown_seconds: float = DEFAULT_DEDUP_COOLDOWN_SECONDS,
        adapter_timeout_seconds: float = SINK_TIMEOUT_SECONDS,
        max_adapters: int = MAX_SINKS,
    ) -> None:
        self._dedup_cooldown = max(0.0, float(dedup_cooldown_seconds))
        self._timeout = max(0.0, float(adapter_timeout_seconds))
        self._max_adapters = max(1, int(max_adapters))
        self._adapters: list[NotificationAdapter] = []
        self._last_emitted: dict[str, float] = {}
        self._lock = threading.Lock()

    def register(self, adapter: NotificationAdapter) -> bool:
        with self._lock:
            if len(self._adapters) >= self._max_adapters:
                logger.warning(
                    json.dumps(
                        {
                            "msg": "notification_adapter_limit_reached",
                            "name": adapter.name,
                            "max_adapters": self._max_adapters,
                        }
                    )
                )
                return False
            self._adapters.append(adapter)
            return True

    @property
    def adapters(self) -> tuple[NotificationAdapter, ...]:
        with self._lock:
            return tuple(self._adapters)

    def emit(self, notification: Notification) -> int:
        with self._lock:
            adapters = tuple(self._adapters)
            if not adapters:
                return 0
            key = notification.dedup_key or notification.title
            now = time.time()
            self._expire(now)
            last = self._last_emitted.get(key)
            if last is not None and now - last < self._dedup_cooldown:
                return 0
            self._last_emitted[key] = now

        pool = ThreadPoolExecutor(max_workers=min(len(adapters), self._max_adapters))
        delivered = 0
        try:
            futures = {
                pool.submit(self._invoke, adapter, notification): adapter
                for adapter in adapters
            }
            for future, adapter in futures.items():
                try:
                    if future.result(timeout=self._timeout):
                        delivered += 1
                except FutureTimeout:
                    future.cancel()
                    logger.warning(
                        json.dumps(
                            {
                                "msg": "notification_adapter_timeout",
                                "name": adapter.name,
                                "channel": notification.channel,
                                "dedup_key": notification.dedup_key,
                                **log_identity(),
                            }
                        )
                    )
                except Exception as exc:  # noqa: BLE001 - isolate adapter failures
                    logger.warning(
                        json.dumps(
                            {
                                "msg": "notification_adapter_failed",
                                "name": adapter.name,
                                "dedup_key": notification.dedup_key,
                                "error": str(exc),
                                **log_identity(),
                            }
                        )
                    )
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
        return delivered

    @staticmethod
    def _invoke(adapter: NotificationAdapter, notification: Notification) -> bool:
        try:
            return bool(adapter.deliver(notification))
        except Exception as exc:  # noqa: BLE001 - isolate adapter failures
            logger.warning(
                json.dumps(
                    {
                        "msg": "notification_adapter_failed",
                        "name": adapter.name,
                        "error": str(exc),
                    }
                )
            )
            return False

    def _expire(self, now: float) -> None:
        cutoff = now - self._dedup_cooldown
        for key in [k for k, ts in self._last_emitted.items() if ts < cutoff]:
            self._last_emitted.pop(key, None)
