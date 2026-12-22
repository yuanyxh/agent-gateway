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

from agent_gateway.core.embedder import EMBEDDER_SPEC
from agent_gateway.core.log_utils import setup_logging
from agent_gateway.core.models import (
    configured_model_id,
    index_name,
    model_spec,
    model_tag,
)

logger = setup_logging("server")

BATCH = 128
#: Longer text costs time linearly with no extra signal for a memory summary.
MAX_CHARS = 2000
#: Measured on M2 Pro: 131ms/text at 1 thread, 35ms/text at 4.
ENCODER_THREADS = 4
_STATE: dict[str, Any] = {
    "running": False,
    "target": "",
    "model": "",
    "done": 0,
    "total": 0,
    "error": "",
    "stage": "",
}
_LOCK = threading.Lock()


def status() -> dict[str, Any]:
    with _LOCK:
        return dict(_STATE)


def _set(**kwargs: Any) -> None:
    with _LOCK:
        _STATE.update(kwargs)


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


def _cold_source_name(client: Any, target: str) -> str:
    target = str(target or "")
    aliases = _aliases(client)
    collections = _collection_names(client)
    configured = index_name("knowledge_base", model_tag(configured_model_id()))
    configured_backing = aliases.get(configured) or configured
    target_backing = aliases.get(target) or target
    active_backings = set(aliases.values())

    def eligible(name: str) -> bool:
        if name not in collections:
            return False
        if name != "knowledge_base" and not name.startswith("knowledge_base_"):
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


def _hot_live_path(qdrant_path: str) -> str:
    return _hot_target_path(qdrant_path, configured_model_id())


def _hot_source_path(
    qdrant_path: str,
    collection_name: str,
    *,
    model_id: str = "",
    hot_store: Any = None,
) -> str:
    target_dir = os.path.realpath(
        _hot_target_path(qdrant_path, model_id or configured_model_id())
    )
    live_dir = os.path.realpath(_hot_live_path(qdrant_path))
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


def _rebuild_cold(
    client: QdrantClient,
    source: str,
    target: str,
    encoder: TextEmbedding,
    progress: Callable[[int, int], None],
    *,
    spec: Any = None,
) -> dict[str, Any]:
    spec = spec or EMBEDDER_SPEC
    if not source or not target:
        raise ValueError("cold rebuild source and target are required")
    if not _collection_exists(client, source):
        raise ValueError(f"cold rebuild source missing: {source}")
    info = client.get_collection(source)
    distance = getattr(info.config.params.vectors, "distance", Distance.COSINE)
    total = int(info.points_count or 0)
    temporary = f"{target}__rebuild_{uuid.uuid4().hex[:8]}"
    created = False
    try:
        client.create_collection(
            collection_name=temporary,
            vectors_config=VectorParams(size=_dims(encoder), distance=distance),
        )
        created = True
        written = 0
        offset = None
        while True:
            points, offset = client.scroll(
                collection_name=source,
                limit=BATCH,
                offset=offset,
                with_payload=True,
                with_vectors=False,
            )
            if not points:
                break
            texts = [
                spec.encode_doc(
                    str((point.payload or {}).get("content") or "")[:MAX_CHARS]
                )
                for point in points
            ]
            vectors = list(encoder.embed(texts))
            client.upsert(
                collection_name=temporary,
                points=[
                    PointStruct(
                        id=point.id,
                        vector=(
                            vector.tolist()
                            if hasattr(vector, "tolist")
                            else list(vector)
                        ),
                        payload=point.payload,
                    )
                    for point, vector in zip(points, vectors)
                ],
            )
            written += len(points)
            progress(written, total)
            if offset is None:
                break
        _replace_collection(client, target, temporary)
        created = False
        return {
            "source": source,
            "target": target,
            "written": written,
            "total": total,
        }
    except BaseException:
        if created and _collection_exists(client, temporary):
            try:
                client.delete_collection(temporary)
            except Exception as exc:
                logger.warning(f"[rebuild] temporary cleanup failed: {exc}")
        raise


def _rebuild_hot(
    source_path: str,
    target: QdrantClient,
    source_collection: str,
    encoder: TextEmbedding,
    progress: Callable[[int, int], None],
    *,
    target_path: str = "",
    source_client: QdrantClient | None = None,
    spec: Any = None,
) -> dict[str, Any]:
    spec = spec or EMBEDDER_SPEC
    if not source_path or not source_collection:
        raise ValueError("hot rebuild source path and collection are required")
    same_index = bool(
        target_path and os.path.realpath(source_path) == os.path.realpath(target_path)
    )
    if same_index and source_client is None:
        raise ValueError("hot rebuild in-place requires source_client")
    source = source_client or QdrantClient(path=source_path)
    temporary = f"{source_collection}__rebuild_{uuid.uuid4().hex[:8]}"
    created = False
    try:
        if not _collection_exists(source, source_collection):
            raise ValueError(
                f"hot rebuild source collection missing: {source_collection}"
            )
        info = source.get_collection(source_collection)
        sparse_config = info.config.params.sparse_vectors or {}
        source_vectors = info.config.params.vectors
        distance = getattr(source_vectors, "distance", Distance.COSINE)
        target.create_collection(
            collection_name=temporary,
            vectors_config=VectorParams(size=_dims(encoder), distance=distance),
            sparse_vectors_config=sparse_config or None,
        )
        created = True
        total = int(info.points_count or 0)
        written = 0
        offset = None
        while True:
            points, offset = source.scroll(
                collection_name=source_collection,
                limit=BATCH,
                offset=offset,
                with_payload=True,
                with_vectors=True,
            )
            if not points:
                break
            texts = [
                spec.encode_doc(
                    str((point.payload or {}).get("data") or "")[:MAX_CHARS]
                )
                for point in points
            ]
            vectors = list(encoder.embed(texts))
            batch = []
            for point, vector in zip(points, vectors):
                raw = (
                    point.vector
                    if isinstance(point.vector, dict)
                    else {"": point.vector}
                )
                payload_vector: dict[str, Any] = {
                    "": vector.tolist() if hasattr(vector, "tolist") else list(vector)
                }
                if "bm25" in raw:
                    payload_vector["bm25"] = raw["bm25"]
                batch.append(
                    PointStruct(
                        id=point.id, vector=payload_vector, payload=point.payload
                    )
                )
            target.upsert(collection_name=temporary, points=batch)
            written += len(points)
            progress(written, total)
            if offset is None:
                break
        _replace_collection(target, source_collection, temporary)
        created = False
        return {
            "source": source_path,
            "target": source_collection,
            "target_path": target_path,
            "written": written,
            "total": total,
        }
    except BaseException:
        if created and _collection_exists(target, temporary):
            try:
                target.delete_collection(temporary)
            except Exception as exc:
                logger.warning(f"[rebuild] temporary cleanup failed: {exc}")
        raise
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
) -> None:
    try:
        tag = model_tag(model_id)
        encoder = _encoder(model_id, cache_dir)
        _set(stage="loading_model")
        list(encoder.embed(["warmup"]))
        spec = model_spec(model_id, _dims(encoder))
        results: list[dict[str, Any]] = []
        cold_plan = None
        if target in ("cold", "all") and cold_client is not None:
            target_collection = index_name("knowledge_base", tag)
            source = _cold_source_name(cold_client, target_collection)
            cold_plan = (source, target_collection)
        hot_plan = None
        if target in ("hot", "all") and hot_store is not None:
            target_path = _hot_target_path(qdrant_path, model_id)
            live_path = _hot_live_path(qdrant_path)
            source_path = _hot_source_path(
                qdrant_path,
                hot_store.collection_name,
                model_id=model_id,
                hot_store=hot_store,
            )
            hot_plan = (source_path, target_path, hot_store.collection_name, live_path)
        if cold_plan is not None:
            _set(stage="cold", done=0, total=0)
            source, target_collection = cold_plan
            results.append(
                _rebuild_cold(
                    cold_client,
                    source,
                    target_collection,
                    encoder,
                    lambda done, total: _set(done=done, total=total),
                    spec=spec,
                )
            )
        if hot_plan is not None:
            _set(stage="hot", done=0, total=0)
            source_path, target_path, collection, live_path = hot_plan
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
                        lambda done, total: _set(done=done, total=total),
                        target_path=target_path,
                        source_client=source_client,
                        spec=spec,
                    )
                )
            finally:
                if close_target:
                    target_client.close()
        _set(running=False, stage="done", results=results)
        logger.info(f"[rebuild] finished: {results}")
    except Exception as e:  # noqa: BLE001 - surface the error through status
        logger.error(f"[rebuild] failed: {e}")
        _set(running=False, stage="failed", error=f"{type(e).__name__}: {e}")


def start(
    target: str,
    model_id: str,
    cold_client: Any,
    hot_store: Any,
    qdrant_path: str,
    cache_dir: str,
) -> bool:
    with _LOCK:
        if _STATE["running"]:
            return False
        _STATE.update(
            running=True,
            target=target,
            model=model_id,
            done=0,
            total=0,
            error="",
            stage="starting",
        )
    threading.Thread(
        target=_run,
        args=(target, model_id, cold_client, hot_store, qdrant_path, cache_dir),
        daemon=True,
    ).start()
    return True
