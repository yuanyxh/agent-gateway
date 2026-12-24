"""Role-scoped runtime registry keyed by tenant; no module-level singletons."""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Generic, TypeVar

from agent_gateway.core.tenant import TenantContext

_T = TypeVar("_T")


class RuntimeRegistry(Generic[_T]):
    """Create and release one runtime per tenant for one process role."""

    def __init__(
        self,
        role: str,
        factory: Callable[[TenantContext], _T],
        closer: Callable[[_T], None] | None = None,
    ) -> None:
        self.role = role
        self._factory = factory
        self._closer = closer
        self._lock = threading.RLock()
        self._items: dict[str, tuple[TenantContext, _T]] = {}

    def get(self, context: TenantContext) -> _T:
        with self._lock:
            existing = self._items.get(context.tenant_id)
            if existing is not None:
                stored_context, runtime = existing
                if stored_context.root != context.root:
                    raise ValueError(
                        f"tenant {context.tenant_id!r} root mismatch in {self.role} registry"
                    )
                return runtime
            runtime = self._factory(context)
            self._items[context.tenant_id] = (context, runtime)
            return runtime

    def owns(self, context: TenantContext) -> bool:
        with self._lock:
            return context.tenant_id in self._items

    def contexts(self) -> list[TenantContext]:
        with self._lock:
            return [context for context, _ in self._items.values()]

    def close(self, context: TenantContext) -> bool:
        with self._lock:
            existing = self._items.pop(context.tenant_id, None)
        if existing is None:
            return False
        _, runtime = existing
        if self._closer is not None:
            self._closer(runtime)
        else:
            stop = getattr(runtime, "stop", None)
            if callable(stop):
                stop()
        return True

    def close_all(self) -> None:
        with self._lock:
            items = list(self._items.values())
            self._items.clear()
        for _, runtime in items:
            if self._closer is not None:
                self._closer(runtime)
            else:
                stop = getattr(runtime, "stop", None)
                if callable(stop):
                    stop()

    @contextmanager
    def lease(self, context: TenantContext) -> Iterator[_T]:
        runtime = self.get(context)
        try:
            yield runtime
        finally:
            pass
