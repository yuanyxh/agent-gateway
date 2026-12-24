"""Re-embed existing indexes with a different model.

Runs inside the server process because a local Qdrant path holds an exclusive
lock: a standalone script cannot open the live store. The old indexes are never
modified, so switching back is a config change.
"""

from __future__ import annotations

import os
import threading
import uuid
from collections.abc import Callable
from typing import Any

from fastembed import TextEmbedding
from qdrant_client import QdrantClient
from qdrant_client.models import (
    CreateAlias,
    CreateAliasOperation,
    DeleteAlias,
    DeleteAliasOperation,
    Distance,
    PointStruct,
    VectorParams,
)

from agent_gateway.core.log_utils import setup_logging
from agent_gateway.core.models import (
    configured_model_id,
    index_name,
    model_spec,
    model_tag,
)
from agent_gateway.core.settings import StorageLayout
from agent_gateway.core.tenant import TenantContext, current_tenant_context

logger = setup_logging("server")

BATCH = 128
#: Longer text costs time linearly with no extra signal for a memory summary.
MAX_CHARS = 2000
#: Measured on M2 Pro: 131ms/text at 1 thread, 35ms/text at 4.
ENCODER_THREADS = 4
_STATES: dict[tuple[str, str], dict[str, Any]] = {}
_LOCKS: dict[tuple[str, str], threading.Lock] = {}
_STATES_GUARD = threading.Lock()


def _blank_state() -> dict[str, Any]:
    return {
        "running": False,
        "target": "",
        "model": "",
        "done": 0,
        "total": 0,
        "error": "",
        "stage": "",
    }


def _state_key(context: TenantContext | None = None) -> tuple[str, str]:
    resolved = context
    if resolved is None:
        resolved = current_tenant_context()
    if resolved is None:
        resolved = TenantContext.default_local()
    return resolved.tenant_id, resolved.root


def _lock_for(key: tuple[str, str]) -> threading.Lock:
    with _STATES_GUARD:
        lock = _LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _LOCKS[key] = lock
        return lock


def _state_for(key: tuple[str, str]) -> dict[str, Any]:
    with _STATES_GUARD:
        state = _STATES.get(key)
        if state is None:
            state = _blank_state()
            _STATES[key] = state
        return state


def status(context: TenantContext | None = None) -> dict[str, Any]:
    key = _state_key(context)
    with _lock_for(key):
        return dict(_state_for(key))


def _set(context: TenantContext | None = None, **kwargs: Any) -> None:
    key = _state_key(context)
    with _lock_for(key):
        _state_for(key).update(kwargs)


def _encoder(model_id: str, cache_dir: str) -> TextEmbedding:
    return TextEmbedding(
        model_name=model_id,
        cache_dir=cache_dir,
        threads=ENCODER_THREADS,
        providers=["CPUExecutionProvider"],
        enable_cpu_mem_arena=False,
    )


def _dims(encoder: TextEmbedding) -> int:
    return int(encoder.embedding_size)


def _collection_exists(client: Any, name: str) -> bool:
    checker = getattr(client, "collection_exists", None)
    if callable(checker):
        try:
            return bool(checker(name))
        except Exception:
            pass
    try:
        response = client.get_collections()
        items = getattr(response, "collections", response) or []
        return any(getattr(item, "name", None) == name for item in items)
    except Exception:
        return False


def _collection_names(client: Any) -> set[str]:
    try:
        response = client.get_collections()
        items = getattr(response, "collections", response) or []
        names: set[str] = set()
        for item in items:
            name = getattr(item, "name", None)
            if name:
                names.add(str(name))
        return names
    except Exception:
        return set()


def _aliases(client: Any) -> dict[str, str]:
    try:
        response = client.get_aliases()
        items = getattr(response, "aliases", response) or []
        out: dict[str, str] = {}
        for item in items:
            alias = getattr(item, "alias_name", None)
            collection = getattr(item, "collection_name", None)
            if alias and collection:
                out[str(alias)] = str(collection)
        return out
    except Exception:
        return {}


def _clone_collection(client: Any, source: str, backup: str) -> None:
    info = client.get_collection(source)
    params = info.config.params
    client.create_collection(
        collection_name=backup,
        vectors_config=params.vectors,
        sparse_vectors_config=params.sparse_vectors or None,
    )
    offset = None
    while True:
        points, offset = client.scroll(
            collection_name=source,
            limit=BATCH,
            offset=offset,
            with_payload=True,
            with_vectors=True,
        )
        if not points:
            break
        client.upsert(
            collection_name=backup,
            points=[
                PointStruct(id=point.id, vector=point.vector, payload=point.payload)
                for point in points
            ],
        )
        if offset is None:
            break


def _replace_collection(client: Any, target: str, temporary: str) -> None:
    aliases = _aliases(client)
    if target in aliases:
        previous = aliases[target]
        client.update_collection_aliases(
            [
                DeleteAliasOperation(delete_alias=DeleteAlias(alias_name=target)),
                CreateAliasOperation(
                    create_alias=CreateAlias(
                        collection_name=temporary, alias_name=target
                    )
                ),
            ]
        )
        if previous != temporary and _collection_exists(client, previous):
            try:
                client.delete_collection(previous)
            except Exception as exc:
                logger.warning(f"[rebuild] old collection cleanup failed: {exc}")
        return
    if not _collection_exists(client, target):
        client.update_collection_aliases(
            [
                CreateAliasOperation(
                    create_alias=CreateAlias(
                        collection_name=temporary, alias_name=target
                    )
                )
            ]
        )
        return
    backup = f"{target}__rebuild_prev_{uuid.uuid4().hex[:8]}"
    _clone_collection(client, target, backup)
    deleted = False
    try:
        client.delete_collection(target)
        deleted = True
        client.update_collection_aliases(
            [
                CreateAliasOperation(
                    create_alias=CreateAlias(
                        collection_name=temporary, alias_name=target
                    )
                )
            ]
        )
    except BaseException:
        if deleted:
            try:
                _clone_collection(client, backup, target)
            except Exception as restore_exc:
                logger.error(
                    f"[rebuild] restore {target} failed; backup kept at {backup}: {restore_exc}"
                )
                raise
        if _collection_exists(client, backup):
            try:
                client.delete_collection(backup)
            except Exception as exc:
                logger.warning(f"[rebuild] backup cleanup failed: {exc}")
        raise
    if _collection_exists(client, backup):
        try:
            client.delete_collection(backup)
        except Exception as exc:
            logger.warning(f"[rebuild] backup cleanup failed: {exc}")


def _is_rebuild_temp(name: str) -> bool:
    return "__rebuild_" in str(name or "")


def _cold_source_name(
    client: Any, target: str, context: TenantContext | None = None
) -> str:
    target = str(target or "")
    scope = context if context is not None else TenantContext.default_local()
    layout = StorageLayout.from_config(scope)
    aliases = _aliases(client)
    collections = _collection_names(client)
    configured = index_name("knowledge_base", model_tag(configured_model_id(context)))
    if layout.qdrant_remote:
        configured = f"{configured}_{layout.collection_namespace}"
    configured_backing = aliases.get(configured) or configured
    target_backing = aliases.get(target) or target
    active_backings = set(aliases.values())
    namespace_suffix = f"_{layout.collection_namespace}" if layout.qdrant_remote else ""
    owned_backings = {
        backing
        for alias, backing in aliases.items()
        if not namespace_suffix or alias.endswith(namespace_suffix)
    }

    def eligible(name: str) -> bool:
        if name not in collections:
            return False
        if name != "knowledge_base" and not name.startswith("knowledge_base_"):
            return False
        if (
            namespace_suffix
            and name not in owned_backings
            and not name.endswith(namespace_suffix)
        ):
            return False
        if _is_rebuild_temp(name) and name not in active_backings:
            return False
        return True

    if eligible(configured_backing):
        return configured_backing
    excluded = {target, target_backing}
    candidates = [
        name for name in collections if eligible(name) and name not in excluded
    ]

    def rank(name: str) -> tuple[int, int, str]:
        return (
            0 if name in active_backings else 1,
            0 if name == "knowledge_base" else 1,
            name,
        )

    if candidates:
        return sorted(candidates, key=rank)[0]
    if eligible(target_backing):
        return target_backing
    if _collection_exists(client, target):
        return target
    raise ValueError(f"cold rebuild source collection missing for target: {target}")


def _is_qdrant_dir(path: str) -> bool:
    return os.path.isfile(os.path.join(path, "meta.json"))


def _hot_target_path(qdrant_path: str, model_id: str) -> str:
    return os.path.join(qdrant_path, index_name("mem0", model_tag(model_id)))


def _hot_live_path(qdrant_path: str, context: TenantContext | None = None) -> str:
    return _hot_target_path(qdrant_path, configured_model_id(context))


def _hot_source_path(
    qdrant_path: str,
    collection_name: str,
    *,
    model_id: str = "",
    hot_store: Any = None,
    context: TenantContext | None = None,
) -> str:
    target_dir = os.path.realpath(
        _hot_target_path(qdrant_path, model_id or configured_model_id(context))
    )
    live_dir = os.path.realpath(_hot_live_path(qdrant_path, context))
    try:
        entries = sorted(os.listdir(qdrant_path))
    except OSError:
        entries = []
    candidates = []
    for entry in entries:
        if _is_rebuild_temp(entry):
            continue
        if entry != "mem0" and not entry.startswith("mem0_"):
            continue
        path = os.path.join(qdrant_path, entry)
        if not os.path.isdir(path):
            continue
        resolved = os.path.realpath(path)
        if resolved == target_dir:
            continue
        candidates.append((entry, path, resolved))

    def rank(item: tuple[str, str, str]) -> tuple[int, str]:
        entry, _path, resolved = item
        if resolved == live_dir and resolved != target_dir:
            return 0, entry
        if entry == "mem0":
            return 1, entry
        return 2, entry

    for entry, path, resolved in sorted(candidates, key=rank):
        if resolved == live_dir and hot_store is not None:
            client = getattr(hot_store, "client", None)
            try:
                if client is not None and client.collection_exists(collection_name):
                    return path
            except Exception:
                pass
            continue
        if not _is_qdrant_dir(path):
            continue
        source = None
        try:
            source = QdrantClient(path=path)
            if source.collection_exists(collection_name):
                return path
        except Exception:
            continue
        finally:
            if source is not None:
                source.close()
    if os.path.isdir(target_dir):
        source = None
        client = getattr(hot_store, "client", None) if target_dir == live_dir else None
        try:
            if client is None:
                if not _is_qdrant_dir(target_dir):
                    raise ValueError("not a qdrant directory")
                source = QdrantClient(path=target_dir)
                client = source
            if client.collection_exists(collection_name):
                return target_dir
        except Exception:
            pass
        finally:
            if source is not None:
                source.close()
    raise ValueError(f"hot rebuild source index missing for target: {target_dir}")


def _rebuild_collection(
    *,
    source_client: QdrantClient,
    target_client: QdrantClient,
    source_collection: str,
    target_collection: str,
    encoder: TextEmbedding,
    progress: Callable[[int, int], None],
    spec: Any,
    text_key: str,
    with_vectors: bool,
    copy_sparse: bool,
    error_prefix: str,
    result_source: str,
    result_target_path: str = "",
    include_target_path: bool = False,
) -> dict[str, Any]:
    if not _collection_exists(source_client, source_collection):
        raise ValueError(f"{error_prefix}: {source_collection}")
    info = source_client.get_collection(source_collection)
    sparse_config = (info.config.params.sparse_vectors or {}) if copy_sparse else {}
    distance = getattr(info.config.params.vectors, "distance", Distance.COSINE)
    temporary = f"{target_collection}__rebuild_{uuid.uuid4().hex[:8]}"
    created = False
    try:
        create_kwargs: dict[str, Any] = {
            "collection_name": temporary,
            "vectors_config": VectorParams(size=_dims(encoder), distance=distance),
        }
        if copy_sparse:
            create_kwargs["sparse_vectors_config"] = sparse_config or None
        target_client.create_collection(**create_kwargs)
        created = True
        total = int(info.points_count or 0)
        written = 0
        offset = None
        while True:
            points, offset = source_client.scroll(
                collection_name=source_collection,
                limit=BATCH,
                offset=offset,
                with_payload=True,
                with_vectors=with_vectors,
            )
            if not points:
                break
            texts = [
                spec.encode_doc(
                    str((point.payload or {}).get(text_key) or "")[:MAX_CHARS]
                )
                for point in points
            ]
            vectors = list(encoder.embed(texts))
            batch: list[PointStruct] = []
            for point, vector in zip(points, vectors):
                dense = vector.tolist() if hasattr(vector, "tolist") else list(vector)
                if with_vectors:
                    raw = (
                        point.vector
                        if isinstance(point.vector, dict)
                        else {"": point.vector}
                    )
                    payload_vector: dict[str, Any] = {"": dense}
                    if "bm25" in raw:
                        payload_vector["bm25"] = raw["bm25"]
                    payload: Any = payload_vector
                else:
                    payload = dense
                batch.append(
                    PointStruct(id=point.id, vector=payload, payload=point.payload)
                )
            target_client.upsert(collection_name=temporary, points=batch)
            written += len(points)
            progress(written, total)
            if offset is None:
                break
        _replace_collection(target_client, target_collection, temporary)
        created = False
        result = {
            "source": result_source,
            "target": target_collection,
            "written": written,
            "total": total,
        }
        if include_target_path:
            result["target_path"] = result_target_path
        return result
    except BaseException:
        if created and _collection_exists(target_client, temporary):
            try:
                target_client.delete_collection(temporary)
            except Exception as exc:
                logger.warning(f"[rebuild] temporary cleanup failed: {exc}")
        raise


def _rebuild_cold(
    client: QdrantClient,
    source: str,
    target: str,
    encoder: TextEmbedding,
    progress: Callable[[int, int], None],
    *,
    spec: Any = None,
    context: TenantContext | None = None,
) -> dict[str, Any]:
    spec = (
        spec
        or StorageLayout.from_config(
            context if context is not None else TenantContext.default_local()
        ).embedder_spec
    )
    if not source or not target:
        raise ValueError("cold rebuild source and target are required")
    return _rebuild_collection(
        source_client=client,
        target_client=client,
        source_collection=source,
        target_collection=target,
        encoder=encoder,
        progress=progress,
        spec=spec,
        text_key="content",
        with_vectors=False,
        copy_sparse=False,
        error_prefix="cold rebuild source missing",
        result_source=source,
    )


def _rebuild_hot(
    source_path: str,
    target: QdrantClient,
    source_collection: str,
    encoder: TextEmbedding,
    progress: Callable[[int, int], None],
    *,
    target_path: str = "",
    target_collection: str = "",
    source_client: QdrantClient | None = None,
    spec: Any = None,
    context: TenantContext | None = None,
) -> dict[str, Any]:
    spec = (
        spec
        or StorageLayout.from_config(
            context if context is not None else TenantContext.default_local()
        ).embedder_spec
    )
    if not source_path or not source_collection:
        raise ValueError("hot rebuild source path and collection are required")
    same_index = bool(
        target_path and os.path.realpath(source_path) == os.path.realpath(target_path)
    )
    if same_index and source_client is None:
        raise ValueError("hot rebuild in-place requires source_client")
    source = source_client or QdrantClient(path=source_path)
    try:
        return _rebuild_collection(
            source_client=source,
            target_client=target,
            source_collection=source_collection,
            target_collection=target_collection or source_collection,
            encoder=encoder,
            progress=progress,
            spec=spec,
            text_key="data",
            with_vectors=True,
            copy_sparse=True,
            error_prefix="hot rebuild source collection missing",
            result_source=source_path,
            result_target_path=target_path,
            include_target_path=bool(target_path),
        )
    finally:
        if source_client is None:
            source.close()


def _run(
    target: str,
    model_id: str,
    cold_client: Any,
    hot_store: Any,
    qdrant_path: str,
    cache_dir: str,
    *,
    context: TenantContext | None = None,
) -> None:
    try:
        scope = (
            context
            if context is not None
            else current_tenant_context() or TenantContext.default_local()
        )
        layout = StorageLayout.from_config(scope)
        tag = model_tag(model_id)
        encoder = _encoder(model_id, cache_dir)
        _set(context=scope, stage="loading_model")
        list(encoder.embed(["warmup"]))
        spec = model_spec(model_id, _dims(encoder))
        results: list[dict[str, Any]] = []
        cold_plan = None
        if target in ("cold", "all") and cold_client is not None:
            target_collection = index_name("knowledge_base", tag)
            if layout.qdrant_remote:
                target_collection = f"{target_collection}_{layout.collection_namespace}"
            source = _cold_source_name(cold_client, target_collection, scope)
            cold_plan = (source, target_collection)
        hot_plan: tuple[str, str, str, str, bool] | None = None
        if target in ("hot", "all") and hot_store is not None:
            if layout.qdrant_remote:
                target_collection = hot_store.collection_name
                if layout.collection_namespace:
                    target_collection = (
                        f"{index_name('mem0', tag)}_{layout.collection_namespace}"
                    )
                hot_plan = (
                    "remote",
                    "",
                    hot_store.collection_name,
                    target_collection,
                    True,
                )
            else:
                target_path = _hot_target_path(qdrant_path, model_id)
                live_path = _hot_live_path(qdrant_path, scope)
                source_path = _hot_source_path(
                    qdrant_path,
                    hot_store.collection_name,
                    model_id=model_id,
                    hot_store=hot_store,
                    context=scope,
                )
                hot_plan = (
                    source_path,
                    target_path,
                    hot_store.collection_name,
                    hot_store.collection_name,
                    False,
                )
        if cold_plan is not None:
            _set(context=scope, stage="cold", done=0, total=0)
            source, target_collection = cold_plan
            results.append(
                _rebuild_cold(
                    cold_client,
                    source,
                    target_collection,
                    encoder,
                    lambda done, total: _set(context=scope, done=done, total=total),
                    spec=spec,
                )
            )
        if hot_plan is not None:
            _set(context=scope, stage="hot", done=0, total=0)
            source_path, target_path, collection, target_collection, remote = hot_plan
            if remote:
                results.append(
                    _rebuild_hot(
                        source_path,
                        hot_store.client,
                        collection,
                        encoder,
                        lambda done, total: _set(context=scope, done=done, total=total),
                        target_collection=target_collection,
                        source_client=hot_store.client,
                        spec=spec,
                    )
                )
            else:
                live_path = _hot_live_path(qdrant_path, scope)
                target_client = hot_store.client
                close_target = False
                same_target_live = os.path.realpath(target_path) == os.path.realpath(
                    live_path
                )
                if not same_target_live:
                    target_client = QdrantClient(path=target_path)
                    close_target = True
                source_path_real = os.path.realpath(source_path)
                if source_path_real == os.path.realpath(live_path):
                    source_client = hot_store.client
                elif source_path_real == os.path.realpath(target_path):
                    source_client = target_client
                else:
                    source_client = None
                try:
                    results.append(
                        _rebuild_hot(
                            source_path,
                            target_client,
                            collection,
                            encoder,
                            lambda done, total: _set(
                                context=scope, done=done, total=total
                            ),
                            target_path=target_path,
                            target_collection=target_collection,
                            source_client=source_client,
                            spec=spec,
                        )
                    )
                finally:
                    if close_target:
                        target_client.close()
        _set(context=scope, running=False, stage="done", results=results)
        logger.info(f"[rebuild] finished: {results}")
    except Exception as e:  # noqa: BLE001 - surface the error through status
        logger.error(f"[rebuild] failed: {e}")
        _set(
            context=scope,
            running=False,
            stage="failed",
            error=f"{type(e).__name__}: {e}",
        )


def start(
    target: str,
    model_id: str,
    cold_client: Any,
    hot_store: Any,
    qdrant_path: str,
    cache_dir: str,
    *,
    context: TenantContext | None = None,
) -> bool:
    scope = (
        context
        if context is not None
        else current_tenant_context() or TenantContext.default_local()
    )
    key = _state_key(scope)
    with _lock_for(key):
        state = _state_for(key)
        if state["running"]:
            return False
        state.update(
            running=True,
            target=target,
            model=model_id,
            done=0,
            total=0,
            error="",
            stage="starting",
            results=[],
        )
    threading.Thread(
        target=_run,
        args=(target, model_id, cold_client, hot_store, qdrant_path, cache_dir),
        kwargs={"context": scope},
        daemon=True,
    ).start()
    return True
