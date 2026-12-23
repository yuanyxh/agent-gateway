"""Runtime lifecycle, multi-db isolation and access-filter tests for summary refresh."""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any, cast
from unittest import mock

os.environ.setdefault("QDRANT_PATH", tempfile.mkdtemp(prefix="agent-gateway-test-"))

from starlette.requests import Request  # noqa: E402
from starlette.types import Receive, Scope, Send  # noqa: E402

from agent_gateway.llm import client as llm_client  # noqa: E402
from agent_gateway.services.mcp import server_app, server_rest_api  # noqa: E402
from agent_gateway.services.memory import (  # noqa: E402
    anchor_summary_refresh,
    anchor_summary_store,
    archive,
    store,
)


def _make_db(path: str, *anchor_ids: str) -> None:
    with store.connect(path) as connection:
        for anchor_id in anchor_ids:
            connection.execute(
                "INSERT OR IGNORE INTO entities "
                "(entity_id, name, type, aliases, metadata, created_at, updated_at) "
                "VALUES (?, ?, '', '[]', '{}', 't', 't')",
                (anchor_id, anchor_id),
            )
            connection.execute(
                "INSERT OR IGNORE INTO anchors "
                "(entity_id, kind, scope, priority, status, protected, implicit, role, "
                "use_count, created_at, updated_at, metadata) "
                "VALUES (?, '', '', 5, 'active', 0, 0, '', 0, 't', 't', '{}')",
                (anchor_id,),
            )
        connection.commit()


class _FakeRuntime:
    def __init__(self) -> None:
        self.started = 0
        self.stopped = 0

    async def start(self) -> None:
        self.started += 1

    async def stop(self) -> None:
        self.stopped += 1


class RuntimeContextTests(unittest.IsolatedAsyncioTestCase):
    def test_module_has_no_mutable_refresh_state(self) -> None:
        for name in (
            "_STATE_LOCK",
            "_QUEUED",
            "_INFLIGHT",
            "_FORCE_PENDING",
            "_QUEUE_JOBS",
            "_STATS",
            "_LOOP",
            "_QUEUE",
            "_WORKER_TASK",
        ):
            self.assertFalse(hasattr(anchor_summary_refresh, name), name)

    def test_context_binding_isolated(self) -> None:
        runtime = anchor_summary_refresh.AnchorSummaryRefreshRuntime()
        other = anchor_summary_refresh.AnchorSummaryRefreshRuntime()
        self.assertIsNone(anchor_summary_refresh.current_refresh_runtime())
        with anchor_summary_refresh.bind_refresh_runtime(runtime):
            self.assertIs(anchor_summary_refresh.current_refresh_runtime(), runtime)
            with anchor_summary_refresh.bind_refresh_runtime(other):
                self.assertIs(anchor_summary_refresh.current_refresh_runtime(), other)
            self.assertIs(anchor_summary_refresh.current_refresh_runtime(), runtime)
        self.assertIsNone(anchor_summary_refresh.current_refresh_runtime())

    async def test_asgi_middleware_binds_runtime(self) -> None:
        runtime = anchor_summary_refresh.AnchorSummaryRefreshRuntime()
        seen: list[Any] = []

        async def downstream(scope: Scope, receive: Receive, send: Send) -> None:
            _ = (scope, receive, send)
            seen.append(anchor_summary_refresh.current_refresh_runtime())

        app = server_app._bind_refresh_runtime(downstream, runtime)
        await app(
            cast(Scope, {"type": "http"}),
            cast(Receive, mock.AsyncMock()),
            cast(Send, mock.AsyncMock()),
        )
        self.assertIs(seen[0], runtime)
        self.assertIsNone(anchor_summary_refresh.current_refresh_runtime())

    async def test_run_server_starts_and_stops_runtime(self) -> None:
        for should_fail in (False, True):
            fake = _FakeRuntime()
            seen: list[Any] = []

            async def fake_run(runtime: Any) -> None:
                seen.append(anchor_summary_refresh.current_refresh_runtime())
                if should_fail:
                    raise RuntimeError("boom")

            with (
                mock.patch.object(
                    server_app, "AnchorSummaryRefreshRuntime", return_value=fake
                ),
                mock.patch.object(server_app, "_run_application", new=fake_run),
            ):
                if should_fail:
                    with self.assertRaises(RuntimeError):
                        await server_app.run_server()
                else:
                    await server_app.run_server()
            self.assertEqual(fake.started, 1)
            self.assertEqual(fake.stopped, 1)
            self.assertIs(seen[0], fake)


class SummaryRuntimeFixture(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self._tmp.name, "graph.sqlite")
        self.anchor = "anchor-1"
        self.second = "anchor-2"
        _make_db(self.db, self.anchor, self.second)
        self.addCleanup(self._tmp.cleanup)

    async def asyncTearDown(self) -> None:
        await asyncio.sleep(0)

    async def _wait_for(
        self, predicate: Any, timeout: float = 3.0
    ) -> None:  # predicate is Callable[[], bool]
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return
            await asyncio.sleep(0.01)
        self.fail("condition not reached before timeout")

    def _summary_row(
        self, anchor_id: str, lang: str, status: str, next_retry: str | None
    ) -> None:
        with store.connect(self.db) as connection:
            connection.execute(
                "INSERT INTO anchor_summaries (anchor_id, lang, content, "
                "facts_snapshot, facts_hash, model, prompt_sha256, fact_count, "
                "status, last_error, attempts, next_retry_at, updated_at) "
                "VALUES (?, ?, NULL, '[]', '', '', '', 0, ?, '', 1, ?, 't') "
                "ON CONFLICT(anchor_id, lang) DO UPDATE SET "
                "status=excluded.status, next_retry_at=excluded.next_retry_at",
                (anchor_id, lang, status, next_retry),
            )
            connection.commit()


class RuntimeLifecycleTests(SummaryRuntimeFixture):
    async def test_daemon_thread_stop_bounded_and_late_result_ignored(self) -> None:
        started = threading.Event()
        release = threading.Event()
        calls: list[str] = []

        def fake(
            anchor_id: str,
            *,
            force: bool = False,
            trigger: str = "access",
            db_path: str | None = None,
        ) -> dict[str, Any]:
            _ = (force, trigger, db_path)
            calls.append(anchor_id)
            started.set()
            release.wait(timeout=5)
            return {"ok": True}

        runtime = anchor_summary_refresh.AnchorSummaryRefreshRuntime()
        await runtime.start()
        try:
            with mock.patch.object(
                anchor_summary_refresh, "generate_summary", side_effect=fake
            ):
                self.assertEqual(
                    runtime.schedule([self.anchor], trigger="write", db_path=self.db),
                    1,
                )
                await self._wait_for(started.is_set)
                threads = [
                    thread
                    for thread in threading.enumerate()
                    if thread.name == "anchor-summary-refresh"
                ]
                self.assertTrue(threads)
                self.assertTrue(all(thread.daemon for thread in threads))
                before = runtime.status()
                self.assertEqual(before["inflight"], [self.anchor])
                started_at = time.monotonic()
                await asyncio.wait_for(runtime.stop(), timeout=1.5)
                self.assertLess(time.monotonic() - started_at, 1.0)
                after = runtime.status()
                self.assertEqual(after["inflight"], [])
                self.assertEqual(after["queue"]["size"], 0)
                self.assertEqual(
                    runtime.schedule([self.anchor], trigger="write", db_path=self.db),
                    0,
                )
                release.set()
                await self._wait_for(
                    lambda: (
                        not any(
                            thread.name == "anchor-summary-refresh"
                            and thread.is_alive()
                            for thread in threading.enumerate()
                        )
                    )
                )
                await asyncio.sleep(0.05)
                final = runtime.status()
                self.assertEqual(
                    final["queue"]["completed"],
                    before["queue"]["completed"],
                )
                self.assertEqual(final["queue"]["failed"], before["queue"]["failed"])
                self.assertEqual(calls, [self.anchor])
        finally:
            release.set()
            await runtime.stop()

    async def test_dual_db_same_anchor_not_deduped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db1 = os.path.join(tmp, "one.sqlite")
            db2 = os.path.join(tmp, "two.sqlite")
            _make_db(db1, self.anchor)
            _make_db(db2, self.anchor)
            calls: list[str | None] = []

            def fake(
                anchor_id: str,
                *,
                force: bool = False,
                trigger: str = "access",
                db_path: str | None = None,
            ) -> dict[str, Any]:
                _ = (anchor_id, force, trigger)
                calls.append(db_path)
                return {"ok": True}

            runtime = anchor_summary_refresh.AnchorSummaryRefreshRuntime()
            await runtime.start()
            self.addAsyncCleanup(runtime.stop)
            with mock.patch.object(
                anchor_summary_refresh, "generate_summary", side_effect=fake
            ):
                self.assertEqual(
                    runtime.schedule([self.anchor], trigger="write", db_path=db1),
                    1,
                )
                self.assertEqual(
                    runtime.schedule([self.anchor], trigger="write", db_path=db2),
                    1,
                )
                await self._wait_for(
                    lambda: len(calls) == 2 and not runtime.status()["inflight"]
                )
            status = runtime.status()
            self.assertEqual(status["queue"]["completed"], 2)
            self.assertEqual(status["queue"]["deduped"], 0)
            self.assertEqual(set(calls), {db1, db2})

    async def test_force_pending_while_inflight(self) -> None:
        started = threading.Event()
        release = threading.Event()
        calls: list[bool] = []

        def fake(
            anchor_id: str,
            *,
            force: bool = False,
            trigger: str = "access",
            db_path: str | None = None,
        ) -> dict[str, Any]:
            _ = (anchor_id, trigger, db_path)
            calls.append(force)
            if len(calls) == 1:
                started.set()
                release.wait(timeout=5)
            return {"ok": True}

        runtime = anchor_summary_refresh.AnchorSummaryRefreshRuntime()
        await runtime.start()
        try:
            with mock.patch.object(
                anchor_summary_refresh, "generate_summary", side_effect=fake
            ):
                self.assertEqual(
                    runtime.schedule([self.anchor], trigger="write", db_path=self.db),
                    1,
                )
                await self._wait_for(started.is_set)
                self.assertEqual(
                    runtime.schedule(
                        [self.anchor],
                        trigger="refresh_param",
                        force=True,
                        db_path=self.db,
                    ),
                    1,
                )
                self.assertEqual(runtime.status()["inflight"], [self.anchor])
                release.set()
                await self._wait_for(
                    lambda: len(calls) >= 2 and not runtime.status()["inflight"]
                )
            self.assertEqual(calls[0], False)
            self.assertTrue(calls[1])
            self.assertEqual(len(calls), 2)
        finally:
            release.set()
            await runtime.stop()

    async def test_force_upgrades_queued_job(self) -> None:
        started = threading.Event()
        release = threading.Event()
        calls: list[tuple[str, bool]] = []

        def fake(
            anchor_id: str,
            *,
            force: bool = False,
            trigger: str = "access",
            db_path: str | None = None,
        ) -> dict[str, Any]:
            _ = (trigger, db_path)
            calls.append((anchor_id, force))
            if anchor_id == self.anchor:
                started.set()
                release.wait(timeout=5)
            return {"ok": True}

        runtime = anchor_summary_refresh.AnchorSummaryRefreshRuntime(concurrency=1)
        await runtime.start()
        try:
            with mock.patch.object(
                anchor_summary_refresh, "generate_summary", side_effect=fake
            ):
                self.assertEqual(
                    runtime.schedule([self.anchor], trigger="write", db_path=self.db),
                    1,
                )
                await self._wait_for(started.is_set)
                self.assertEqual(
                    runtime.schedule([self.second], trigger="write", db_path=self.db),
                    1,
                )
                await asyncio.sleep(0)
                await asyncio.sleep(0)
                await asyncio.sleep(0)
                self.assertEqual(
                    runtime.schedule(
                        [self.second],
                        trigger="refresh_param",
                        force=True,
                        db_path=self.db,
                    ),
                    1,
                )
                release.set()
                await self._wait_for(
                    lambda: len(calls) >= 2 and not runtime.status()["inflight"]
                )
            later = [force for anchor_id, force in calls if anchor_id == self.second]
            self.assertEqual(later, [True])
        finally:
            release.set()
            await runtime.stop()

    async def test_stop_clears_queued_and_inflight(self) -> None:
        runtime = anchor_summary_refresh.AnchorSummaryRefreshRuntime()
        started = asyncio.Event()

        async def hang(generation: int) -> None:
            _ = generation
            started.set()
            await asyncio.Event().wait()

        with mock.patch.object(runtime, "_consume_queue", new=hang):
            await runtime.start()
            await asyncio.wait_for(started.wait(), timeout=1.0)
            self.assertEqual(
                runtime.schedule([self.anchor], trigger="write", db_path=self.db),
                1,
            )
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            self.assertEqual(runtime.status()["queue"]["size"], 1)
            await runtime.stop()
            self.assertEqual(runtime.status()["queue"]["size"], 0)
            self.assertEqual(runtime.status()["inflight"], [])
            self.assertEqual(
                runtime.schedule([self.anchor], trigger="write", db_path=self.db),
                0,
            )

    async def test_archive_sync_preserves_runtime_context(self) -> None:
        runtime = anchor_summary_refresh.AnchorSummaryRefreshRuntime()
        seen: list[Any] = []

        def fake_impl(hot_memory: Any, qdrant: Any, now: Any) -> tuple[int, int, int]:
            _ = (hot_memory, qdrant, now)
            seen.append(anchor_summary_refresh.current_refresh_runtime())
            return (0, 0, 0)

        async def ensure() -> object:
            return object()

        with (
            mock.patch.object(archive, "run_archive_sync_impl", side_effect=fake_impl),
            anchor_summary_refresh.bind_refresh_runtime(runtime),
        ):
            result = await archive.run_archive_sync(None, None, ensure)
        self.assertEqual(result, (0, 0, 0))
        self.assertEqual(seen, [runtime])


class AccessFilterTests(SummaryRuntimeFixture):
    async def test_due_for_access_filters_backoff_and_unconfigured(self) -> None:
        lang = "zh-Hans"
        self._summary_row(self.anchor, lang, "error", "2999-01-01T00:00:00+00:00")
        with mock.patch.object(llm_client, "is_configured", return_value=True):
            self.assertEqual(
                anchor_summary_store.due_for_access([self.anchor], lang, self.db),
                [],
            )
            self._summary_row(self.anchor, lang, "error", "2000-01-01T00:00:00+00:00")
            self.assertEqual(
                anchor_summary_store.due_for_access([self.anchor], lang, self.db),
                [self.anchor],
            )
        with mock.patch.object(llm_client, "is_configured", return_value=False):
            self.assertEqual(
                anchor_summary_store.due_for_access([self.anchor], lang, self.db),
                [],
            )

    async def test_schedule_access_skips_backoff_and_records_skipped(self) -> None:
        lang = "zh-Hans"
        self._summary_row(self.anchor, lang, "error", "2999-01-01T00:00:00+00:00")
        calls: list[str] = []

        def fake(
            anchor_id: str,
            *,
            force: bool = False,
            trigger: str = "access",
            db_path: str | None = None,
        ) -> dict[str, Any]:
            _ = (force, trigger, db_path)
            calls.append(anchor_id)
            return {"ok": True}

        runtime = anchor_summary_refresh.AnchorSummaryRefreshRuntime()
        await runtime.start()
        self.addAsyncCleanup(runtime.stop)
        with (
            mock.patch.object(llm_client, "is_configured", return_value=True),
            mock.patch.object(
                anchor_summary_refresh, "generate_summary", side_effect=fake
            ),
        ):
            self.assertEqual(
                runtime.schedule_access(
                    [self.anchor], lang=lang, trigger="access", db_path=self.db
                ),
                0,
            )
            await asyncio.sleep(0.05)
            snapshot = runtime.status()
            self.assertEqual(snapshot["queue"]["skipped"], 1)
            self.assertEqual(snapshot["queue"]["completed"], 0)
            self.assertEqual(calls, [])
            self._summary_row(self.anchor, lang, "error", "2000-01-01T00:00:00+00:00")
            self.assertEqual(
                runtime.schedule_access(
                    [self.anchor], lang=lang, trigger="access", db_path=self.db
                ),
                1,
            )
            await self._wait_for(
                lambda: calls == [self.anchor] and not runtime.status()["inflight"]
            )
            snapshot = runtime.status()
            self.assertEqual(snapshot["queue"]["completed"], 1)
            self.assertEqual(snapshot["queue"]["skipped"], 1)

    async def test_unconfigured_access_no_enqueue_explicit_force_enqueues(
        self,
    ) -> None:
        lang = "zh-Hans"
        calls: list[str] = []

        def fake(
            anchor_id: str,
            *,
            force: bool = False,
            trigger: str = "access",
            db_path: str | None = None,
        ) -> dict[str, Any]:
            _ = (force, trigger, db_path)
            calls.append(anchor_id)
            return {"ok": True}

        runtime = anchor_summary_refresh.AnchorSummaryRefreshRuntime()
        await runtime.start()
        self.addAsyncCleanup(runtime.stop)
        with (
            mock.patch.object(llm_client, "is_configured", return_value=False),
            mock.patch.object(
                anchor_summary_refresh, "generate_summary", side_effect=fake
            ),
        ):
            self.assertEqual(
                runtime.schedule_access(
                    [self.anchor], lang=lang, trigger="access", db_path=self.db
                ),
                0,
            )
            await asyncio.sleep(0.05)
            self.assertEqual(runtime.status()["queue"]["skipped"], 1)
            self.assertEqual(calls, [])
            self.assertEqual(
                runtime.schedule(
                    [self.anchor],
                    lang=lang,
                    trigger="refresh_param",
                    force=True,
                    db_path=self.db,
                ),
                1,
            )
            await self._wait_for(
                lambda: calls == [self.anchor] and not runtime.status()["inflight"]
            )

    async def test_summary_view_generating_uses_bound_runtime(self) -> None:
        lang = "zh-Hans"
        self._summary_row(self.anchor, lang, "error", None)
        runtime = mock.MagicMock(
            spec=anchor_summary_refresh.AnchorSummaryRefreshRuntime
        )
        runtime.is_inflight.return_value = True
        with mock.patch.object(
            anchor_summary_refresh,
            "current_refresh_runtime",
            return_value=runtime,
        ):
            view = anchor_summary_store.summary_view(
                self.anchor, lang=lang, db_path=self.db
            )
        assert view is not None
        self.assertTrue(view["generating"])
        self.assertEqual(view["status"], "pending")
        runtime.is_inflight.assert_called_once_with(self.anchor, lang, db_path=self.db)

    async def test_status_endpoint_reports_skipped(self) -> None:
        status = {
            "queue": {
                "size": 0,
                "max": 64,
                "dropped": 0,
                "enqueued": 1,
                "completed": 1,
                "failed": 0,
                "deduped": 0,
                "skipped": 2,
            },
            "inflight": [],
        }
        db_stats = {
            "rows": 0,
            "ok": 0,
            "error": 0,
            "stale": 0,
            "missing": 0,
            "oldest_stale_updated_at": None,
        }
        runtime = mock.MagicMock(
            spec=anchor_summary_refresh.AnchorSummaryRefreshRuntime
        )
        runtime.status.return_value = status
        with (
            mock.patch.object(
                anchor_summary_refresh,
                "current_refresh_runtime",
                return_value=runtime,
            ),
            mock.patch.object(
                anchor_summary_store,
                "db_summary_stats",
                return_value=db_stats,
            ),
        ):
            response = await server_rest_api.api_memory_anchor_summaries(
                cast(Request, mock.MagicMock())
            )
        payload = json.loads(bytes(response.body))
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["queue"]["skipped"], 2)
        self.assertEqual(payload["inflight"], [])

    def test_api_contract_contains_skipped(self) -> None:
        root = Path(__file__).resolve().parents[1]
        contract = json.loads((root / "contracts" / "api.json").read_text())
        routes = contract["routes"]
        route = next(
            item for item in routes if item["path"] == "/api/memory/anchor-summaries"
        )
        self.assertIn("skipped", route["response"]["fields"]["queue"])


if __name__ == "__main__":
    unittest.main()
