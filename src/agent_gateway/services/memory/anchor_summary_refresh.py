"""Anchor summary refresh queue, worker lifecycle and status snapshot."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Iterable
from typing import Any

from agent_gateway.core import prompt_loader
from agent_gateway.core.log_utils import setup_logging
from agent_gateway.services.memory import anchors, store
from agent_gateway.services.memory.anchor_summary_generate import generate_summary
from agent_gateway.services.memory.anchor_summary_store import _log_refresh

logger = setup_logging("server")

REFRESH_QUEUE_MAX = 64
REFRESH_CONCURRENCY = 2

_STATE_LOCK = threading.Lock()
_QUEUED: set[tuple[str, str]] = set()
_INFLIGHT: set[tuple[str, str]] = set()
_FORCE_PENDING: set[tuple[str, str]] = set()
_QUEUE_JOBS: dict[tuple[str, str], dict[str, Any]] = {}
_STATS: dict[str, int] = {
    "enqueued": 0,
    "deduped": 0,
    "dropped": 0,
    "completed": 0,
    "failed": 0,
}
_LOOP: asyncio.AbstractEventLoop | None = None
_QUEUE: asyncio.Queue[dict[str, Any]] | None = None
_WORKER_TASK: asyncio.Task[None] | None = None


def _is_inflight(anchor_id: str, lang: str) -> bool:
    with _STATE_LOCK:
        return (anchor_id, lang) in _INFLIGHT or (anchor_id, lang) in _QUEUED


def _active_anchor_ids(
    entity_ids: Iterable[str], db_path: str | None = None
) -> list[str]:
    ids = sorted({str(item) for item in entity_ids if str(item)})
    if not ids:
        return []
    active: list[str] = []
    with store.connect(db_path) as connection:
        for chunk in anchors._sql_chunks(ids):
            placeholders = ",".join("?" for _ in chunk)
            rows = connection.execute(
                f"SELECT entity_id FROM anchors WHERE status='active' "
                f"AND entity_id IN ({placeholders})",
                chunk,
            ).fetchall()
            active.extend(str(row[0]) for row in rows)
    return sorted(set(active))


def schedule_refresh(
    anchor_ids: Iterable[str],
    *,
    lang: str = "",
    trigger: str = "access",
    force: bool = False,
    db_path: str | None = None,
) -> int:
    loop = _LOOP
    queue = _QUEUE
    if loop is None or queue is None or not loop.is_running():
        return 0
    resolved_lang = lang or prompt_loader.current_lang()
    active = _active_anchor_ids(anchor_ids, db_path)
    enqueued = 0
    for anchor_id in active:
        key = (anchor_id, resolved_lang)
        upgraded = False
        with _STATE_LOCK:
            if key in _QUEUED:
                if force:
                    queued_job = _QUEUE_JOBS.get(key)
                    if queued_job is not None:
                        queued_job["force"] = True
                    else:
                        _FORCE_PENDING.add(key)
                    upgraded = True
                else:
                    _STATS["deduped"] += 1
                    _log_refresh(anchor_id, resolved_lang, trigger, "deduped")
                    continue
            elif key in _INFLIGHT:
                if force:
                    _FORCE_PENDING.add(key)
                    upgraded = True
                else:
                    _STATS["deduped"] += 1
                    _log_refresh(anchor_id, resolved_lang, trigger, "deduped")
                    continue
            else:
                _QUEUED.add(key)
        if upgraded:
            enqueued += 1
            with _STATE_LOCK:
                _STATS["enqueued"] += 1
            continue
        job = {
            "anchor_id": anchor_id,
            "lang": resolved_lang,
            "trigger": trigger,
            "force": force,
            "db_path": db_path,
        }
        try:
            loop.call_soon_threadsafe(_enqueue_job, job, key)
        except RuntimeError:
            with _STATE_LOCK:
                _QUEUED.discard(key)
            continue
        enqueued += 1
        with _STATE_LOCK:
            _STATS["enqueued"] += 1
    return enqueued


def _enqueue_job(job: dict[str, Any], key: tuple[str, str]) -> None:
    queue = _QUEUE
    if queue is None:
        with _STATE_LOCK:
            _QUEUED.discard(key)
            _QUEUE_JOBS.pop(key, None)
        return
    if queue.full():
        with _STATE_LOCK:
            _QUEUED.discard(key)
            _QUEUE_JOBS.pop(key, None)
            _STATS["dropped"] += 1
        _log_refresh(job["anchor_id"], job["lang"], job["trigger"], "queue_full")
        return
    with _STATE_LOCK:
        _QUEUE_JOBS[key] = job
    queue.put_nowait(job)


async def _consume_queue() -> None:
    queue = _QUEUE
    if queue is None:
        return
    semaphore = asyncio.Semaphore(REFRESH_CONCURRENCY)
    tasks: set[asyncio.Task[None]] = set()

    async def run_job(
        job: dict[str, Any], key: tuple[str, str], sem: asyncio.Semaphore
    ) -> None:
        requeue_job: dict[str, Any] | None = None
        try:
            result = await asyncio.to_thread(
                generate_summary,
                job["anchor_id"],
                force=bool(job.get("force")),
                trigger=str(job.get("trigger") or "access"),
                db_path=job.get("db_path"),
            )
            with _STATE_LOCK:
                if result.get("ok"):
                    _STATS["completed"] += 1
                else:
                    _STATS["failed"] += 1
        except Exception as exc:  # noqa: BLE001 - worker must survive one bad job
            with _STATE_LOCK:
                _STATS["failed"] += 1
            logger.warning(f"[anchor_summary] worker job failed: {exc}")
        finally:
            requeue = False
            with _STATE_LOCK:
                _INFLIGHT.discard(key)
                if key in _FORCE_PENDING:
                    _FORCE_PENDING.discard(key)
                    if _LOOP is not None and key not in _QUEUED:
                        _QUEUED.add(key)
                        requeue = True
            sem.release()
            if requeue:
                requeue_job = {**job, "force": True}
                _enqueue_job(requeue_job, key)

    try:
        while True:
            job = await queue.get()
            key = (str(job["anchor_id"]), str(job["lang"]))
            with _STATE_LOCK:
                _QUEUED.discard(key)
                _QUEUE_JOBS.pop(key, None)
            await semaphore.acquire()
            try:
                with _STATE_LOCK:
                    if key in _INFLIGHT:
                        semaphore.release()
                        _STATS["deduped"] += 1
                        _log_refresh(
                            key[0], key[1], str(job.get("trigger") or ""), "deduped"
                        )
                        continue
                    _INFLIGHT.add(key)
                task = asyncio.create_task(run_job(job, key, semaphore))
            except BaseException:
                with _STATE_LOCK:
                    _INFLIGHT.discard(key)
                semaphore.release()
                raise
            tasks.add(task)
            task.add_done_callback(tasks.discard)
    finally:
        for task in list(tasks):
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)


async def _worker_main() -> None:
    global _LOOP, _QUEUE, _WORKER_TASK
    restarts = 0
    try:
        while True:
            try:
                await _consume_queue()
                return
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - restart once then give up
                restarts += 1
                logger.warning(f"[anchor_summary] worker crashed ({restarts}): {exc}")
                if restarts > 1:
                    return
                await asyncio.sleep(1.0)
    finally:
        with _STATE_LOCK:
            if _WORKER_TASK is asyncio.current_task():
                _LOOP = None
                _QUEUE = None
                _WORKER_TASK = None
                _QUEUED.clear()
                _QUEUE_JOBS.clear()


def start_refresh_worker() -> None:
    global _LOOP, _QUEUE, _WORKER_TASK
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    _LOOP = loop
    if _WORKER_TASK is not None and not _WORKER_TASK.done():
        if _QUEUE is None:
            _QUEUE = asyncio.Queue(maxsize=REFRESH_QUEUE_MAX)
        return
    _QUEUE = asyncio.Queue(maxsize=REFRESH_QUEUE_MAX)
    _WORKER_TASK = loop.create_task(_worker_main())


def stop_refresh_worker() -> None:
    global _LOOP, _QUEUE, _WORKER_TASK
    task = _WORKER_TASK
    _WORKER_TASK = None
    _LOOP = None
    _QUEUE = None
    if task is not None and not task.done():
        task.cancel()
    with _STATE_LOCK:
        _QUEUED.clear()
        _INFLIGHT.clear()
        _FORCE_PENDING.clear()
        _QUEUE_JOBS.clear()


def on_anchor_facts_changed(
    entity_ids: Iterable[str], *, db_path: str | None = None
) -> None:
    loop = _LOOP
    if loop is None or not loop.is_running():
        return
    ids = [str(item) for item in entity_ids if str(item)]
    if not ids:
        return
    try:
        schedule_refresh(ids, trigger="write", db_path=db_path)
    except Exception as exc:  # noqa: BLE001 - write hooks must never fail the caller
        logger.warning(f"[anchor_summary] write trigger failed: {exc}")


def refresh_status_snapshot() -> dict[str, Any]:
    with _STATE_LOCK:
        stats = dict(_STATS)
        inflight = sorted({key[0] for key in _INFLIGHT})
        queued = len(_QUEUED)
    queue = _QUEUE
    return {
        "queue": {
            "size": queue.qsize() if queue is not None else queued,
            "max": REFRESH_QUEUE_MAX,
            "dropped": stats["dropped"],
            "enqueued": stats["enqueued"],
            "completed": stats["completed"],
            "failed": stats["failed"],
            "deduped": stats["deduped"],
        },
        "inflight": inflight,
    }
