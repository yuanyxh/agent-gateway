"""Backend-delegating adapters for the thirteen P0 storage ports.

Protocol methods stay inherited from the local reference adapters; the
delegation methods below expose the existing production backends (Qdrant,
mem0, SQLite, fastembed) through the port registry so domain services never
construct a backend client directly.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any, TypeVar, cast

from agent_gateway.core import runtime_state
from agent_gateway.core.conventions import ERROR_BUDGET_EXCEEDED
from agent_gateway.core.memory_domain import Diagnostics
from agent_gateway.core.settings import StorageLayout
from agent_gateway.core.tenant import TenantContext, current_tenant_context
from agent_gateway.services.storage.local_ports import (
    _LocalPort,
    LocalEmbedder,
    LocalMemoryStore,
    LocalOutbox,
    LocalQualityStore,
    LocalSchedulerLease,
    LocalVectorIndex,
    port_diagnostics,
)

_T = TypeVar("_T")
_Diag = Diagnostics | None


def _delegate(
    port: _LocalPort,
    operation: Callable[[], _T],
    *,
    diagnostics: _Diag = None,
) -> _T:
    diag = diagnostics or port_diagnostics()
    budget = port._budget(diag)
    start = time.monotonic()
    try:
        result = operation()
    except Exception:
        port._emit("storage.port.reject", budget, start, "backend_error")
        raise
    if time.monotonic() - start > budget.timeout_seconds:
        port._emit("storage.port.budget_exceeded", budget, start, ERROR_BUDGET_EXCEEDED)
    else:
        port._emit("storage.port.call", budget, start)
    return result


def _context_of(port: _LocalPort, context: TenantContext | None) -> TenantContext:
    if context is not None:
        return context
    current = port.context if port.context is not None else current_tenant_context()
    return (
        current if isinstance(current, TenantContext) else TenantContext.default_local()
    )


class BackendVectorIndex(LocalVectorIndex):
    """Delegates cold Qdrant client creation and runtime client lookup."""

    def create_cold_client(
        self, layout: StorageLayout, *, diagnostics: _Diag = None
    ) -> Any:
        from qdrant_client import QdrantClient

        def build() -> Any:
            if layout.qdrant_remote:
                return QdrantClient(
                    url=layout.qdrant_url,
                    api_key=layout.qdrant_api_key or None,
                    force_disable_check_same_thread=True,
                )
            return QdrantClient(
                path=layout.qdrant_path, force_disable_check_same_thread=True
            )

        return _delegate(self, build, diagnostics=diagnostics)

    def backend_client(self, provider: Any = None, *, diagnostics: _Diag = None) -> Any:
        def resolve() -> Any:
            if provider is not None:
                return provider.get_qdrant()
            return runtime_state.get_qdrant()

        return _delegate(self, resolve, diagnostics=diagnostics)


class BackendMemoryStore(LocalMemoryStore):
    """Delegates mem0 hot initialization and read-only outbox queue stats."""

    def init_hot_memory(
        self, config: dict[str, Any], *, diagnostics: _Diag = None
    ) -> Any:
        from mem0 import Memory

        return _delegate(
            self, lambda: Memory.from_config(config), diagnostics=diagnostics
        )

    def readonly_queue_stats(
        self, path: str, scope_filter: Any = None, *, diagnostics: _Diag = None
    ) -> dict[str, Any]:
        from agent_gateway.services.memory import sync_store

        return _delegate(
            self,
            lambda: sync_store.readonly_queue_stats(path, scope_filter=scope_filter),
            diagnostics=diagnostics,
        )


class BackendEmbedder(LocalEmbedder):
    """Delegates fastembed sparse BM25 encoder creation."""

    def sparse_embedder(
        self, model_name: str, cache_dir: str, *, diagnostics: _Diag = None
    ) -> Any:
        from fastembed import SparseTextEmbedding

        return _delegate(
            self,
            lambda: SparseTextEmbedding(model_name=model_name, cache_dir=cache_dir),
            diagnostics=diagnostics,
        )


class BackendOutbox(LocalOutbox):
    """Delegates the SQLite projection outbox used by memory write paths."""

    def __init__(self, context: Any = None) -> None:
        super().__init__(context)
        self._backend: Any = None
        self._backend_context: TenantContext | None = None

    def backend_sync_store(
        self, context: TenantContext | None = None, *, diagnostics: _Diag = None
    ) -> BackendOutbox:
        ctx = _context_of(self, context)
        if self._backend is None or self._backend_context != ctx:
            from agent_gateway.services.memory.sync_store import SyncStore

            self._backend = _delegate(
                self, lambda: SyncStore(ctx), diagnostics=diagnostics
            )
            self._backend_context = ctx
        return self

    def _require_backend(self) -> Any:
        if self._backend is None:
            raise RuntimeError("outbox backend is not initialized")
        return self._backend

    def enqueue_intent(
        self, *args: Any, diagnostics: _Diag = None, **kwargs: Any
    ) -> int:
        backend = self._require_backend()
        return cast(
            int,
            _delegate(
                self,
                lambda: backend.enqueue_intent(*args, **kwargs),
                diagnostics=diagnostics,
            ),
        )

    def ack(self, *args: Any, diagnostics: _Diag = None, **kwargs: Any) -> bool:
        backend = self._require_backend()
        return cast(
            bool,
            _delegate(
                self, lambda: backend.ack(*args, **kwargs), diagnostics=diagnostics
            ),
        )

    def fail(self, *args: Any, diagnostics: _Diag = None, **kwargs: Any) -> bool:
        backend = self._require_backend()
        return cast(
            bool,
            _delegate(
                self, lambda: backend.fail(*args, **kwargs), diagnostics=diagnostics
            ),
        )

    def rekey_job(self, *args: Any, diagnostics: _Diag = None, **kwargs: Any) -> bool:
        backend = self._require_backend()
        return cast(
            bool,
            _delegate(
                self,
                lambda: backend.rekey_job(*args, **kwargs),
                diagnostics=diagnostics,
            ),
        )

    def record_tombstone(
        self, *args: Any, diagnostics: _Diag = None, **kwargs: Any
    ) -> int:
        backend = self._require_backend()
        return cast(
            int,
            _delegate(
                self,
                lambda: backend.record_tombstone(*args, **kwargs),
                diagnostics=diagnostics,
            ),
        )

    def mark_primary_deleted(
        self, *args: Any, diagnostics: _Diag = None, **kwargs: Any
    ) -> bool:
        backend = self._require_backend()
        return cast(
            bool,
            _delegate(
                self,
                lambda: backend.mark_primary_deleted(*args, **kwargs),
                diagnostics=diagnostics,
            ),
        )

    def confirm_tombstone(
        self, *args: Any, diagnostics: _Diag = None, **kwargs: Any
    ) -> bool:
        backend = self._require_backend()
        return cast(
            bool,
            _delegate(
                self,
                lambda: backend.confirm_tombstone(*args, **kwargs),
                diagnostics=diagnostics,
            ),
        )


class BackendSchedulerLease(LocalSchedulerLease):
    """Delegates the SQLite scheduler lease state and job listing."""

    def schedule_status_state(
        self, context: TenantContext | None = None, *, diagnostics: _Diag = None
    ) -> str | None:
        from agent_gateway.services.scheduler.leases import LeaseStore

        ctx = _context_of(self, context)
        return _delegate(
            self,
            lambda: LeaseStore(ctx).get_state("schedule_status"),
            diagnostics=diagnostics,
        )

    def list_jobs(
        self,
        context: TenantContext | None = None,
        limit: int = 1000,
        *,
        diagnostics: _Diag = None,
    ) -> list[dict[str, Any]]:
        from agent_gateway.services.scheduler.leases import LeaseStore

        ctx = _context_of(self, context)
        return _delegate(
            self, lambda: LeaseStore(ctx).list_jobs(limit), diagnostics=diagnostics
        )


class BackendQualityStore(LocalQualityStore):
    """Delegates the SQLite quality cache, event and statistics store."""

    def __init__(self, context: Any = None) -> None:
        super().__init__(context)
        self._backend: Any = None
        self._db_path: str = ""

    def backend_store(
        self, db_path: str, *, diagnostics: _Diag = None
    ) -> BackendQualityStore:
        if self._backend is None or self._db_path != db_path:
            from agent_gateway.services.quality import store as quality_store

            self._backend = _delegate(
                self,
                lambda: quality_store.QualityStore(db_path),
                diagnostics=diagnostics,
            )
            self._db_path = db_path
        return self

    def _require_backend(self) -> Any:
        if self._backend is None:
            raise RuntimeError("quality store backend is not initialized")
        return self._backend

    @property
    def last_error(self) -> str | None:
        return cast(str | None, self._require_backend().last_error)

    def record_event(
        self, *args: Any, diagnostics: _Diag = None, **kwargs: Any
    ) -> None:
        backend = self._require_backend()
        _delegate(
            self,
            lambda: backend.record_event(*args, **kwargs),
            diagnostics=diagnostics,
        )

    def cache_get(
        self, key: str, *, diagnostics: _Diag = None
    ) -> dict[str, object] | None:
        backend = self._require_backend()
        return cast(
            dict[str, object] | None,
            _delegate(self, lambda: backend.cache_get(key), diagnostics=diagnostics),
        )

    def cache_put(self, *args: Any, diagnostics: _Diag = None, **kwargs: Any) -> None:
        backend = self._require_backend()
        _delegate(
            self,
            lambda: backend.cache_put(*args, **kwargs),
            diagnostics=diagnostics,
        )

    def stats(
        self,
        *,
        days: int = 7,
        scope_filter: Any = None,
        diagnostics: _Diag = None,
    ) -> dict[str, Any]:
        backend = self._require_backend()
        return cast(
            dict[str, Any],
            _delegate(
                self,
                lambda: backend.stats(days=days, scope_filter=scope_filter),
                diagnostics=diagnostics,
            ),
        )

    def healthy(self, *, diagnostics: _Diag = None) -> bool:
        backend = self._require_backend()
        return cast(bool, _delegate(self, backend.healthy, diagnostics=diagnostics))

    def close(self, *, diagnostics: _Diag = None) -> None:
        if self._backend is not None:
            backend = self._backend
            _delegate(self, backend.close, diagnostics=diagnostics)


def _make_backend_factory(
    adapter: type[_LocalPort],
) -> Callable[[TenantContext | None], _LocalPort]:
    def factory(context: TenantContext | None) -> _LocalPort:
        return adapter(context)

    return factory


class _MemoryStoreModuleProxy:
    """Port facade over the SQLite memory store module."""

    def __getattr__(self, name: str) -> Any:
        from agent_gateway.services.memory import store as backend

        attr = getattr(backend, name)
        if not callable(attr):
            return attr

        def delegated(*args: Any, **kwargs: Any) -> Any:
            from agent_gateway.services.storage import create_local_storage

            diag = cast(_Diag, kwargs.pop("diagnostics", None))
            port = cast(
                _LocalPort,
                create_local_storage(current_tenant_context()).get("MemoryStore"),
            )
            return _delegate(port, lambda: attr(*args, **kwargs), diagnostics=diag)

        return delegated


memory_store_port: Any = _MemoryStoreModuleProxy()


def register_backend_ports() -> None:
    from agent_gateway.core.memory_domain import DomainBoundaryError
    from agent_gateway.services.storage import register_port
    from agent_gateway.services.storage.document import LocalDocumentStore
    from agent_gateway.services.storage.enterprise_connection import (
        DRIVER_ENTERPRISE,
        EnterpriseConnection,
    )
    from agent_gateway.services.storage.local_ports import (
        LocalBlobStore,
        LocalEmbedder,
        LocalGraphStore,
        LocalMemoryStore,
        LocalOutbox,
        LocalPolicy,
        LocalProjectGraphStore,
        LocalQualityStore,
        LocalReranker,
        LocalSchedulerLease,
        LocalUsageStore,
        LocalVectorIndex,
    )

    local_factories: dict[str, type] = {
        "MemoryStore": LocalMemoryStore,
        "VectorIndex": LocalVectorIndex,
        "GraphStore": LocalGraphStore,
        "DocumentStore": LocalDocumentStore,
        "BlobStore": LocalBlobStore,
        "Outbox": LocalOutbox,
        "SchedulerLease": LocalSchedulerLease,
        "UsageStore": LocalUsageStore,
        "QualityStore": LocalQualityStore,
        "ProjectGraphStore": LocalProjectGraphStore,
        "Policy": LocalPolicy,
        "Embedder": LocalEmbedder,
        "Reranker": LocalReranker,
    }
    for name, adapter in local_factories.items():
        register_port(name, _make_backend_factory(adapter))

    try:
        enterprise = EnterpriseConnection.from_config().driver == DRIVER_ENTERPRISE
    except DomainBoundaryError:
        enterprise = True
    if enterprise:
        from agent_gateway.services.storage.enterprise_aux import (
            EnterpriseEmbedder,
            EnterpriseGraphStore,
            EnterprisePolicy,
            EnterpriseProjectGraphStore,
            EnterpriseQualityStore,
            EnterpriseReranker,
            EnterpriseUsageStore,
        )
        from agent_gateway.services.storage.enterprise_document import (
            EnterpriseBlobStore,
            EnterpriseDocumentStore,
        )
        from agent_gateway.services.storage.enterprise_relational import (
            EnterpriseMemoryStore,
            EnterpriseOutbox,
            EnterpriseSchedulerLease,
        )
        from agent_gateway.services.storage.enterprise_vector import (
            EnterpriseVectorIndex,
        )

        register_backend: dict[str, type] = {
            "MemoryStore": EnterpriseMemoryStore,
            "VectorIndex": EnterpriseVectorIndex,
            "GraphStore": EnterpriseGraphStore,
            "DocumentStore": EnterpriseDocumentStore,
            "BlobStore": EnterpriseBlobStore,
            "Outbox": EnterpriseOutbox,
            "SchedulerLease": EnterpriseSchedulerLease,
            "UsageStore": EnterpriseUsageStore,
            "QualityStore": EnterpriseQualityStore,
            "ProjectGraphStore": EnterpriseProjectGraphStore,
            "Policy": EnterprisePolicy,
            "Embedder": EnterpriseEmbedder,
            "Reranker": EnterpriseReranker,
        }
    else:
        register_backend = {
            "MemoryStore": BackendMemoryStore,
            "VectorIndex": BackendVectorIndex,
            "Embedder": BackendEmbedder,
            "Outbox": BackendOutbox,
            "SchedulerLease": BackendSchedulerLease,
            "QualityStore": BackendQualityStore,
        }
    for name, adapter in register_backend.items():
        register_port(name, _make_backend_factory(adapter))
