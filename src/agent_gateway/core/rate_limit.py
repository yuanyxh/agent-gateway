"""Per-principal token-bucket limits for expensive HTTP endpoints."""

from __future__ import annotations

import math
import threading
import time
from dataclasses import dataclass

from agent_gateway.core.principal import Principal


@dataclass
class _Bucket:
    tokens: float
    updated: float


class TokenBucketLimiter:
    def __init__(
        self,
        *,
        limit: int = 120,
        window_seconds: float = 60.0,
        clock: object | None = None,
    ) -> None:
        self.limit = max(1, int(limit))
        self.window_seconds = max(0.001, float(window_seconds))
        self._clock = clock if callable(clock) else time.monotonic
        self._buckets: dict[str, _Bucket] = {}
        self._rejected: dict[tuple[str, str], int] = {}
        self._lock = threading.Lock()

    def allow(self, key: str) -> tuple[bool, int]:
        now = float(self._clock())
        rate = self.limit / self.window_seconds
        with self._lock:
            bucket = self._buckets.get(key)
            if bucket is None:
                bucket = _Bucket(float(self.limit), now)
                self._buckets[key] = bucket
            elapsed = max(0.0, now - bucket.updated)
            bucket.tokens = min(float(self.limit), bucket.tokens + elapsed * rate)
            bucket.updated = now
            if bucket.tokens >= 1.0:
                bucket.tokens -= 1.0
                return True, 0
            missing = 1.0 - bucket.tokens
            retry = max(1, int(math.ceil(missing / rate)))
            parts = key.split(":")
            tenant = parts[0] if len(parts) > 2 else "local"
            self._rejected[(tenant, key)] = self._rejected.get((tenant, key), 0) + 1
            return False, retry

    def rejected_total(self, tenant_id: str | None = None) -> int:
        with self._lock:
            return sum(
                count
                for (tenant, _key), count in self._rejected.items()
                if tenant_id is None or tenant == tenant_id
            )

    def clear(self) -> None:
        with self._lock:
            self._buckets.clear()
            self._rejected.clear()


_LIMITER = TokenBucketLimiter()


def configure(
    *, limit: int = 120, window_seconds: float = 60.0, clock: object | None = None
) -> None:
    global _LIMITER
    _LIMITER = TokenBucketLimiter(
        limit=limit, window_seconds=window_seconds, clock=clock
    )


def reset() -> None:
    configure()


def rejected_total(tenant_id: str | None = None) -> int:
    return _LIMITER.rejected_total(tenant_id)


def allow(bucket: str, principal: Principal | None = None) -> tuple[bool, int]:
    if principal is None:
        key = f"anonymous:{bucket}"
    else:
        key = f"{principal.tenant_id}:{principal.user_id}:{bucket}"
    return _LIMITER.allow(key)
