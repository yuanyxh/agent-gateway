"""Anchor summary refresh runtime, queue worker, context binding and status."""

from __future__ import annotations

import asyncio
import contextvars
import os
import threading
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from typing import Any

from agent_gateway.core import prompt_loader
from agent_gateway.core.log_utils import setup_logging
from agent_gateway.core.tenant import TenantContext, bind_tenant_context
from agent_gateway.services.memory import anchors, store
from agent_gateway.services.memory.anchor_summary_generate import generate_summary
from agent_gateway.services.memory.anchor_summary_store import (
    _log_refresh,
    due_for_access,
)

logger = setup_logging("server")

REFRESH_QUEUE_MAX = 64
REFRESH_CONCURRENCY = 2

_Key = tuple[str, str, str, str]
_CURRENT_RUNTIME: contextvars.ContextVar[AnchorSummaryRefreshRuntime | None] = (
    contextvars.ContextVar("anchor_summary_refresh_runtime", default=None)
)


def _db_key(db_path: str | None) -> str:
    return os.path.abspath(str(db_path) if db_path else str(store.graph_db_path()))


def _job_key(
    anchor_id: str, lang: str, db_path: str | None, scope_id: str | None = None
) -> _Key:
    return (_db_key(db_path), str(anchor_id), str(lang), str(scope_id or ""))


def _active_anchor_ids(
    entity_ids: Iterable[str],
    db_path: str | None = None,
    scope_id: str | None = None,
) -> list[str]:
    ids = sorted({str(item) for item in entity_ids if str(item)})
    if not ids:
        return []
    active: list[str] = []
    with store.connect(db_path) as connection:
        for chunk in anchors._sql_chunks(ids):
            placeholders = ",".join("?" for _ in chunk)
            params: list[Any] = list(chunk)
            scope_clause = ""
            if scope_id is not None:
                scope_clause = " AND scope_id=?"
                params.append(scope_id)
            rows = connection.execute(
                f"SELECT entity_id FROM anchors WHERE status='active' "
                f"AND entity_id IN ({placeholders}){scope_clause}",
                params,
            ).fetchall()
            active.extend(str(row[0]) for row in rows)
    return sorted(set(active))


class AnchorSummaryRefreshRuntime:
    def __init__(
        self,
        *,
        max_queue: int = REFRESH_QUEUE_MAX,
        concurrency: int = REFRESH_CONCURRENCY,
        lang_provider: Callable[[], str] = prompt_loader.current_lang,
        context: TenantContext | None = None,
    ) -> None:
        self._context = context
        self._max_queue = max(1, int(max_queue))
        self._concurrency = max(1, int(concurrency))
        self._lang_provider = lang_provider
        self._lock = threading.Lock()
        self._queued: set[_Key] = set()
        self._inflight: set[_Key] = set()
        self._force_pending: set[_Key] = set()
        self._jobs: dict[_Key, dict[str, Any]] = {}
        self._stats: dict[str, int] = {
            "enqueued": 0,
            "deduped": 0,
            "dropped": 0,
            "completed": 0,
            "failed": 0,
            "skipped": 0,
        }
        self._loop: asyncio.AbstractEventLoop | None = None
        self._queue: asyncio.Queue[dict[str, Any]] | None = None
        self._worker_task: asyncio.Task[None] | None = None
        self._generation = 0

    async def start(self) -> None:
        loop = asyncio.get_running_loop()
        with self._lock:
            if self._worker_task is not None and not self._worker_task.done():
                return
            self._generation += 1
            generation = self._generation
            self._loop = loop
            self._queue = asyncio.Queue(maxsize=self._max_queue)
            self._queued.clear()
            self._jobs.clear()
            self._force_pending.clear()
            self._inflight.clear()
            self._worker_task = loop.create_task(self._worker_main(generation))

    async def stop(self) -> None:
        with self._lock:
            task = self._worker_task
            self._worker_task = None
            self._loop = None
            self._queue = None
            self._generation += 1
            self._queued.clear()
            self._jobs.clear()
            self._force_pending.clear()
            self._inflight.clear()
        if task is not None and not task.done():
            task.cancel()
            try:
                await asyncio.wait_for(
                    asyncio.gather(task, return_exceptions=True), timeout=1.0
                )
            except (asyncio.CancelledError, asyncio.TimeoutError, RuntimeError):
                pass

    def schedule(
        self,
        anchor_ids: Iterable[str],
        *,
        lang: str = "",
        trigger: str = "access",
        force: bool = False,
        db_path: str | None = None,
        scope_id: str | None = None,
    ) -> int:
        with self._lock:
            loop = self._loop
            queue = self._queue
        if loop is None or queue is None or not loop.is_running():
            return 0
        resolved_lang = lang or self._lang_provider()
        active = _active_anchor_ids(anchor_ids, db_path, scope_id)
        return self._enqueue_active(
            active,
            lang=resolved_lang,
            trigger=trigger,
            force=force,
            db_path=db_path,
            scope_id=scope_id,
        )

    def _enqueue_active(
        self,
        active: list[str],
        *,
        lang: str,
        trigger: str,
        force: bool,
        db_path: str | None,
        scope_id: str | None = None,
    ) -> int:
        with self._lock:
            loop = self._loop
            generation = self._generation
        if loop is None or not loop.is_running():
            return 0
        enqueued = 0
        for anchor_id in active:
            key = _job_key(anchor_id, lang, db_path, scope_id)
            upgraded = False
            deduped = False
            with self._lock:
                if generation != self._generation or self._queue is None:
                    break
                if key in self._queued:
                    if force:
                        queued_job = self._jobs.get(key)
                        if queued_job is not None:
                            queued_job["force"] = True
                        else:
                            self._force_pending.add(key)
                        upgraded = True
                    else:
                        deduped = True
                elif key in self._inflight:
                    if force:
                        self._force_pending.add(key)
                        upgraded = True
                    else:
                        deduped = True
                else:
                    self._queued.add(key)
            if deduped:
                with self._lock:
                    self._stats["deduped"] += 1
                _log_refresh(anchor_id, lang, trigger, "deduped")
                continue
            if upgraded:
                with self._lock:
                    self._stats["enqueued"] += 1
                enqueued += 1
                continue
            job = {
                "anchor_id": anchor_id,
                "lang": lang,
                "trigger": trigger,
                "force": force,
                "db_path": db_path,
                "scope_id": scope_id,
            }
            try:
                loop.call_soon_threadsafe(self._enqueue_job, job, key, generation)
            except RuntimeError:
                with self._lock:
                    self._queued.discard(key)
                continue
            with self._lock:
                self._stats["enqueued"] += 1
            enqueued += 1
        return enqueued

    def schedule_access(
        self,
        anchor_ids: Iterable[str],
        *,
        lang: str = "",
        trigger: str = "access",
        db_path: str | None = None,
        scope_id: str | None = None,
    ) -> int:
        with self._lock:
            loop = self._loop
            queue = self._queue
        if loop is None or queue is None or not loop.is_running():
            return 0
        resolved_lang = lang or self._lang_provider()
        active = _active_anchor_ids(anchor_ids, db_path, scope_id)
        if not active:
            return 0
        due = due_for_access(active, resolved_lang, db_path, scope_id)
        skipped = len(active) - len(due)
        if skipped:
            with self._lock:
                self._stats["skipped"] += skipped
        if not due:
            return 0
        return self._enqueue_active(
            due,
            lang=resolved_lang,
            trigger=trigger,
            force=False,
            db_path=db_path,
            scope_id=scope_id,
        )

    def notify_changed(
        self,
        entity_ids: Iterable[str],
        *,
        db_path: str | None = None,
        scope_id: str | None = None,
    ) -> None:
        ids = [str(item) for item in entity_ids if str(item)]
        if not ids:
            return
        try:
            self.schedule(ids, trigger="write", db_path=db_path, scope_id=scope_id)
        except Exception as exc:  # noqa: BLE001 - write hooks must never fail the caller
            logger.warning(f"[anchor_summary] write trigger failed: {exc}")

    def is_inflight(
        self,
        anchor_id: str,
        lang: str = "",
        db_path: str | None = None,
        scope_id: str | None = None,
    ) -> bool:
        resolved_lang = lang or self._lang_provider()
        key = _job_key(anchor_id, resolved_lang, db_path, scope_id)
        with self._lock:
            return key in self._inflight or key in self._queued

    def status(self, allowed_scopes: set[str] | None = None) -> dict[str, Any]:
        with self._lock:
            stats = dict(self._stats)
            keys = self._inflight
            if allowed_scopes is not None:
                keys = {key for key in keys if str(key[3] or "") in allowed_scopes}
            inflight = sorted({key[1] for key in keys})
            queued = len(self._queued)
            queue = self._queue
        return {
            "queue": {
                "size": queue.qsize() if queue is not None else queued,
                "max": self._max_queue,
                "dropped": stats["dropped"],
                "enqueued": stats["enqueued"],
                "completed": stats["completed"],
                "failed": stats["failed"],
                "deduped": stats["deduped"],
                "skipped": stats["skipped"],
            },
            "inflight": inflight,
        }

    def _enqueue_job(self, job: dict[str, Any], key: _Key, generation: int) -> None:
        with self._lock:
            queue = self._queue
            if generation != self._generation or queue is None:
                self._queued.discard(key)
                self._jobs.pop(key, None)
                return
        if queue.full():
            with self._lock:
                self._queued.discard(key)
                self._jobs.pop(key, None)
                self._stats["dropped"] += 1
            _log_refresh(
                str(job["anchor_id"]),
                str(job["lang"]),
                str(job.get("trigger") or ""),
                "queue_full",
            )
            return
        with self._lock:
            if generation != self._generation or self._queue is not queue:
                self._queued.discard(key)
                self._jobs.pop(key, None)
                return
            self._jobs[key] = job
        queue.put_nowait(job)

    async def _consume_queue(self, generation: int) -> None:
        semaphore = asyncio.Semaphore(self._concurrency)
        while True:
            queue = self._queue
            if queue is None:
                return
            job = await queue.get()
            anchor_id = str(job["anchor_id"])
            lang = str(job["lang"])
            key = _job_key(anchor_id, lang, job.get("db_path"), job.get("scope_id"))
            await semaphore.acquire()
            with self._lock:
                if generation != self._generation:
                    semaphore.release()
                    return
                current_job = self._jobs.pop(key, None)
                if current_job is not None:
                    job = current_job
                self._queued.discard(key)
                if key in self._inflight:
                    self._stats["deduped"] += 1
                    deduped = True
                else:
                    deduped = False
                    self._inflight.add(key)
                loop = self._loop
            if deduped:
                semaphore.release()
                _log_refresh(anchor_id, lang, str(job.get("trigger") or ""), "deduped")
                continue
            if loop is None:
                with self._lock:
                    self._inflight.discard(key)
                semaphore.release()
                continue
            self._dispatch_job(loop, generation, job, key, semaphore)

    def _dispatch_job(
        self,
        loop: asyncio.AbstractEventLoop,
        generation: int,
        job: dict[str, Any],
        key: _Key,
        semaphore: asyncio.Semaphore,
    ) -> None:
        context = contextvars.copy_context()
        anchor_id = str(job["anchor_id"])
        force = bool(job.get("force"))
        trigger = str(job.get("trigger") or "access")
        db_path = job.get("db_path")
        scope_id = job.get("scope_id")

        def runner() -> None:
            result: dict[str, Any] | None = None
            failure: BaseException | None = None

            def _execute() -> dict[str, Any]:
                kwargs: dict[str, Any] = {
                    "force": force,
                    "trigger": trigger,
                    "db_path": db_path,
                }
                if scope_id is not None:
                    kwargs["scope_id"] = scope_id
                if self._context is None:
                    return generate_summary(anchor_id, **kwargs)
                with bind_tenant_context(self._context):
                    return generate_summary(anchor_id, **kwargs)

            try:
                result = context.run(_execute)
            except BaseException as exc:
                failure = exc

            def finish() -> None:
                self._job_finished(generation, key, job, result, failure, semaphore)

            try:
                loop.call_soon_threadsafe(finish)
            except RuntimeError:
                pass

        thread = threading.Thread(
            target=runner, name="anchor-summary-refresh", daemon=True
        )
        try:
            thread.start()
        except RuntimeError as exc:
            self._job_finished(generation, key, job, None, exc, semaphore)

    def _job_finished(
        self,
        generation: int,
        key: _Key,
        job: dict[str, Any],
        result: dict[str, Any] | None,
        failure: BaseException | None,
        semaphore: asyncio.Semaphore,
    ) -> None:
        requeue = False
        warning = ""
        with self._lock:
            if generation != self._generation:
                semaphore.release()
                return
            if failure is not None:
                self._stats["failed"] += 1
                warning = f"[anchor_summary] worker job failed: {failure}"
            elif bool(result and result.get("ok")):
                self._stats["completed"] += 1
            else:
                self._stats["failed"] += 1
            self._inflight.discard(key)
            if key in self._force_pending:
                self._force_pending.discard(key)
                if self._loop is not None and key not in self._queued:
                    self._queued.add(key)
                    requeue = True
        semaphore.release()
        if warning:
            logger.warning(warning)
        if requeue:
            self._enqueue_job({**job, "force": True}, key, generation)

    async def _worker_main(self, generation: int) -> None:
        restarts = 0
        try:
            while True:
                try:
                    await self._consume_queue(generation)
                    return
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - restart once then give up
                    restarts += 1
                    logger.warning(
                        f"[anchor_summary] worker crashed ({restarts}): {exc}"
                    )
                    if restarts > 1:
                        return
                    await asyncio.sleep(1.0)
        finally:
            with self._lock:
                if self._worker_task is asyncio.current_task():
                    self._loop = None
                    self._queue = None
                    self._worker_task = None
                    self._queued.clear()
                    self._jobs.clear()


@contextmanager
def bind_refresh_runtime(
    runtime: AnchorSummaryRefreshRuntime | None,
) -> Iterator[None]:
    token = _CURRENT_RUNTIME.set(runtime)
    try:
        yield
    finally:
        _CURRENT_RUNTIME.reset(token)


def current_refresh_runtime() -> AnchorSummaryRefreshRuntime | None:
    return _CURRENT_RUNTIME.get()
