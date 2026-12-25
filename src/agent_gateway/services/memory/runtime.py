"""Tenant-scoped memory runtime: Qdrant clients, locks and lifecycle."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from typing import Any

from qdrant_client import QdrantClient
from qdrant_client.models import Distance, VectorParams

from agent_gateway.core.log_utils import setup_logging
from agent_gateway.core.runtime_state import RuntimeSlots, bind_runtime_slots
from agent_gateway.core.settings import StorageLayout
from agent_gateway.core.tenant import (
    TenantContext,
    bind_tenant_context,
    current_tenant_context,
)

logger = setup_logging("server")

STORAGE_LOCKED = "storage_locked"


class StorageLockedError(RuntimeError):
    """A live process owns the tenant Qdrant lock."""

    code = STORAGE_LOCKED
    error_code = STORAGE_LOCKED

    def __init__(self, paths: list[str]) -> None:
        self.paths = list(paths)
        super().__init__(
            "Qdrant lock held by a live process: " + ", ".join(sorted(self.paths))
        )


def cleanup_qdrant_locks(roots: list[str]) -> list[dict[str, Any]]:
    """Archive stale lock files after proving no live owner holds the flock."""
    import portalocker

    cleaned: list[dict[str, Any]] = []
    busy: list[str] = []
    for root_dir in roots:
        if not root_dir:
            continue
        lock = f"{root_dir}/.lock"
        if not _is_file(lock):
            continue
        handle = None
        try:
            handle = open(lock, "r+", encoding="utf-8", errors="replace")
            try:
                portalocker.lock(
                    handle,
                    portalocker.LockFlags.EXCLUSIVE
                    | portalocker.LockFlags.NON_BLOCKING,
                )
            except portalocker.exceptions.LockException:
                busy.append(lock)
                logger.error("Qdrant lock is held by a live owner; keeping %s", lock)
                continue
            handle.seek(0)
            previous = handle.read(4096)
            stamp = datetime.now().strftime("%Y%m%dT%H%M%S")
            backup = f"{lock}.stale-{stamp}"
            _replace(lock, backup)
            cleaned.append({"lock": lock, "backup": backup, "previous": previous})
            logger.info("Archived stale Qdrant lock %s -> %s", lock, backup)
        except OSError as exc:
            logger.warning("Failed to inspect lock %s: %s", lock, exc)
        finally:
            if handle is not None:
                try:
                    portalocker.unlock(handle)
                except Exception:
                    pass
                try:
                    handle.close()
                except OSError:
                    pass
    if busy:
        raise StorageLockedError(busy)
    return cleaned


def _is_file(path: str) -> bool:
    import os

    return os.path.isfile(path)


def _replace(source: str, target: str) -> None:
    import os

    os.replace(source, target)


def collection_vector_size(client: QdrantClient, name: str) -> int | None:
    try:
        vectors = client.get_collection(name).config.params.vectors
    except Exception as exc:
        logger.warning("failed to read dimension of collection %s: %s", name, exc)
        return None
    size = getattr(vectors, "size", None)
    if isinstance(size, int):
        return size
    if isinstance(vectors, dict):
        for config in vectors.values():
            value = getattr(config, "size", None)
            if isinstance(value, int):
                return value
    return None


def collection_present(client: QdrantClient, name: str) -> bool:
    checker = getattr(client, "collection_exists", None)
    if callable(checker):
        try:
            if bool(checker(name)):
                return True
        except Exception:
            pass
    try:
        if name in {item.name for item in client.get_collections().collections}:
            return True
    except Exception:
        pass
    try:
        aliases = getattr(client, "get_aliases", None)
        if callable(aliases):
            return name in {item.alias_name for item in aliases().aliases}
    except Exception:
        pass
    return False


def prepare_cold_layer(client: QdrantClient, layout: StorageLayout) -> tuple[bool, str]:
    """Ensure the cold collection exists with matching dimensions."""
    from agent_gateway.core.embedder import describe_dim_mismatch

    collection = layout.cold_collection
    dims = int(layout.embedder_dims)
    if not collection_present(client, collection):
        client.create_collection(
            collection_name=collection,
            vectors_config=VectorParams(size=dims, distance=Distance.COSINE),
        )
        logger.info("Cold layer collection '%s' created", collection)
        return True, ""
    advice = describe_dim_mismatch(collection_vector_size(client, collection), dims)
    if advice:
        logger.error(advice)
        return False, advice
    return True, ""


class MemoryRuntime:
    """Owns one tenant's cold/hot Qdrant lifecycle; import never touches disk."""

    def __init__(
        self,
        layout: StorageLayout,
        context: TenantContext | None = None,
    ) -> None:
        self.layout = layout
        self._context = context
        self.slots = RuntimeSlots()
        self.started = False
        self.cold_ready = False
        self.cold_error = ""
        self.last_error = ""
        self.cleaned_locks: list[dict[str, Any]] = []

    @property
    def context(self) -> TenantContext:
        if self._context is None:
            self._context = current_tenant_context() or TenantContext.default_local()
        return self._context

    def get_hot_memory(self) -> Any:
        return self.slots.hot

    def get_qdrant(self) -> Any:
        return self.slots.qdrant

    @contextmanager
    def activate(self) -> Iterator[MemoryRuntime]:
        bound = current_tenant_context()
        if (
            bound is not None
            and self._context is not None
            and bound.root == self._context.root
        ):
            context = bound
        else:
            context = self.context
        with bind_tenant_context(context), bind_runtime_slots(self.slots):
            yield self

    def start(self, *, warm_hot: bool = False) -> None:
        if self.started:
            return
        context = self.context
        with bind_tenant_context(context), bind_runtime_slots(self.slots):
            self.cleaned_locks = self._cleanup_locks()
            self.start_cold()
            if warm_hot:
                self.start_hot()
        self.started = True

    def _cleanup_locks(self) -> list[dict[str, Any]]:
        layout = self.layout
        if layout.qdrant_remote:
            return []
        roots = [path for path in (layout.qdrant_path, layout.mem0_qdrant_path) if path]
        return cleanup_qdrant_locks(roots)

    def start_cold(self) -> bool:
        layout = self.layout
        try:
            if layout.qdrant_remote:
                client = QdrantClient(
                    url=layout.qdrant_url,
                    api_key=layout.qdrant_api_key or None,
                    force_disable_check_same_thread=True,
                )
            else:
                client = QdrantClient(
                    path=layout.qdrant_path, force_disable_check_same_thread=True
                )
            ready, error = prepare_cold_layer(client, layout)
            if not ready:
                client.close()
                self.slots.qdrant = None
                self.cold_ready = False
                self.cold_error = error
                return False
            self.slots.qdrant = client
            self.cold_ready = True
            self.cold_error = ""
            return True
        except Exception as exc:
            self.slots.qdrant = None
            self.cold_ready = False
            self.cold_error = f"{type(exc).__name__}: {exc}"
            logger.error("Cold layer Qdrant init failed: %s", self.cold_error)
            return False

    def start_hot(self) -> bool:
        from agent_gateway.services.memory import hot as hot_module

        if self.slots.hot is not None:
            return True
        ok: bool = hot_module._init_hot_memory(self.context, layout=self.layout)
        if not ok:
            self.last_error = "hot_init_failed"
        return ok

    def stop(self) -> None:
        self.release_clients()
        self.started = False
        self.cold_ready = False

    def release_clients(self) -> None:
        hot = self.slots.hot
        if hot is not None:
            client = getattr(getattr(hot, "vector_store", None), "client", None)
            _close_quietly(client)
        self.slots.hot = None
        cold = self.slots.qdrant
        _close_quietly(cold)
        self.slots.qdrant = None
        self.cold_ready = False
        try:
            from agent_gateway.services.memory import hot as hot_module

            hot_module.reset_hot_init_state(self.context)
        except Exception:
            pass

    def reopen_cold(self, layout: StorageLayout | None = None) -> bool:
        if layout is not None:
            self.layout = layout
        _close_quietly(self.slots.qdrant)
        self.slots.qdrant = None
        self.cold_ready = False
        self.cold_error = ""
        with bind_tenant_context(self.context), bind_runtime_slots(self.slots):
            try:
                if not self.layout.qdrant_remote:
                    cleanup_qdrant_locks([self.layout.qdrant_path])
            except StorageLockedError as exc:
                self.cold_error = str(exc)
                logger.error("Cold layer reopen blocked: %s", exc)
                return False
            return self.start_cold()

    def status(self) -> dict[str, Any]:
        hot = self.slots.hot
        return {
            "tenant_id": self.context.tenant_id,
            "started": self.started,
            "cold_ready": self.cold_ready,
            "cold_error": self.cold_error,
            "hot_ready": hot is not None,
            "last_error": self.last_error,
            "qdrant_mode": "remote" if self.layout.qdrant_remote else "local",
            "qdrant_path": self.layout.qdrant_path,
            "mem0_qdrant_path": self.layout.mem0_qdrant_path,
            "cold_collection": self.layout.cold_collection,
        }


def _close_quietly(client: Any) -> None:
    close = getattr(client, "close", None)
    if callable(close):
        try:
            close()
        except Exception:
            pass


def storage_locked_error() -> type[RuntimeError]:
    return StorageLockedError
