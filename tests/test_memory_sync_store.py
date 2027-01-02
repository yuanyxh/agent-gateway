"""Tests for tenant-scoped sync outbox, tombstones, scans and scheduler leases."""

from __future__ import annotations

import json
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from agent_gateway.core import storage
from agent_gateway.core.tenant import TenantContext
from agent_gateway.services.memory.sync_store import (
    BACKOFF_BASE_SECONDS,
    BACKOFF_MAX_SECONDS,
    LEASE_SECONDS,
    MAX_ATTEMPTS,
    SyncStore,
    readonly_queue_stats,
)
from agent_gateway.services.scheduler.leases import LeaseStore


class _Clock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = float(start)

    def __call__(self) -> float:
        return self.now


def _context(
    root: Path, tenant_id: str = "local", user_id: str = "u1"
) -> TenantContext:
    return TenantContext(tenant_id, user_id, str(root))


class SyncStoreBasicsTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.trash = self.root / "trash"

    def test_open_sets_wal_and_busy_timeout(self) -> None:
        store = SyncStore(_context(self.root))
        store.enqueue_intent("hot", "m1", "upsert", 1, "digest")

        connection = sqlite3.connect(store.path)
        try:
            journal = connection.execute("PRAGMA journal_mode").fetchone()[0]
            busy = connection.execute("PRAGMA busy_timeout").fetchone()[0]
        finally:
            connection.close()

        self.assertEqual(str(journal).lower(), "wal")
        self.assertEqual(int(busy), 5000)
        self.assertTrue(str(store.path).endswith("data/memory_sync.sqlite"))

    def test_scan_lease_acquire_renew_expire_release(self) -> None:
        clock = _Clock()
        store = SyncStore(_context(self.root), now_fn=clock)
        self.assertTrue(store.acquire_scan_lease("owner-a", "scan-1", lease_s=10))
        self.assertFalse(store.acquire_scan_lease("owner-b", "scan-2", lease_s=10))
        self.assertTrue(store.renew_scan_lease("owner-a", "scan-1", lease_s=20))
        holder = store.scan_lease_holder()
        assert holder is not None
        self.assertEqual(holder["owner"], "owner-a")
        self.assertAlmostEqual(float(holder["until"]), clock.now + 20)
        clock.now += 21
        self.assertIsNone(store.scan_lease_holder())
        self.assertTrue(store.acquire_scan_lease("owner-b", "scan-2", lease_s=10))
        self.assertFalse(store.release_scan_lease("owner-a"))
        self.assertTrue(store.release_scan_lease("owner-b"))
        self.assertIsNone(store.scan_lease_holder())

    def test_claim_lease_expiry_and_attempts(self) -> None:
        clock = _Clock()
        store = SyncStore(_context(self.root), now_fn=clock)
        job_id = store.enqueue_intent("hot", "m1", "upsert", 1, "digest")

        first = store.claim(1)
        self.assertEqual([job["job_id"] for job in first], [job_id])
        self.assertEqual(first[0]["state"], "leased")
        self.assertEqual(first[0]["attempts"], 1)

        self.assertEqual(store.claim(1), [])
        clock.now += LEASE_SECONDS + 1
        second = store.claim(1)
        self.assertEqual([job["job_id"] for job in second], [job_id])
        self.assertEqual(second[0]["attempts"], 2)

    def test_fail_backoff_and_quarantine_requeue(self) -> None:
        clock = _Clock()
        store = SyncStore(_context(self.root), now_fn=clock)
        job_id = store.enqueue_intent("hot", "m1", "upsert", 1, "digest")
        delays: list[float] = []
        for attempt in range(1, MAX_ATTEMPTS):
            claimed = store.claim(1)
            self.assertEqual([job["job_id"] for job in claimed], [job_id])
            store.fail(job_id, f"boom-{attempt}")
            job = store.get_job(job_id)
            assert job is not None
            self.assertEqual(job["state"], "pending")
            delay = float(job["next_attempt_at"]) - clock.now
            delays.append(delay)
            expected = min(
                BACKOFF_BASE_SECONDS * (2 ** (attempt - 1)),
                BACKOFF_MAX_SECONDS,
            )
            self.assertAlmostEqual(delay, expected, places=6)
            clock.now = float(job["next_attempt_at"])
        claimed = store.claim(1)
        self.assertEqual(claimed[0]["attempts"], MAX_ATTEMPTS)
        store.fail(job_id, "final")
        job = store.get_job(job_id)
        assert job is not None
        self.assertEqual(job["state"], "quarantined")
        self.assertEqual(store.queue_stats()["quarantined"], 1)
        self.assertEqual(store.claim(1), [])
        self.assertEqual(store.requeue_quarantine(10), 1)
        requeued = store.get_job(job_id)
        assert requeued is not None
        self.assertEqual(requeued["state"], "pending")
        self.assertGreaterEqual(delays[0], BACKOFF_BASE_SECONDS)
        self.assertLessEqual(max(delays), BACKOFF_MAX_SECONDS)

    def test_concurrent_claims_do_not_duplicate(self) -> None:
        store = SyncStore(_context(self.root))
        for index in range(8):
            store.enqueue_intent("hot", f"m{index}", "upsert", index, "digest")
        results: list[int] = []
        lock = threading.Lock()
        barrier = threading.Barrier(4)

        def worker() -> None:
            local_store = SyncStore(_context(self.root))
            barrier.wait()
            claimed = local_store.claim(1)
            if claimed:
                with lock:
                    results.append(int(claimed[0]["job_id"]))

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(len(results), 4)
        self.assertEqual(len(set(results)), 4)
        self.assertEqual(store.queue_stats()["leased"], 4)

    def test_active_last_attempt_lease_is_not_quarantined_by_other_claim(
        self,
    ) -> None:
        clock = _Clock()
        store = SyncStore(_context(self.root), now_fn=clock)
        other = SyncStore(_context(self.root), now_fn=clock)
        job_id = store.enqueue_intent("hot", "m1", "upsert", 1, "digest")
        for attempt in range(1, MAX_ATTEMPTS):
            claimed = store.claim(1, owner="a")
            self.assertEqual(claimed[0]["job_id"], job_id)
            store.fail(job_id, f"boom-{attempt}", owner="a")
            job = store.get_job(job_id)
            assert job is not None
            clock.now = float(job["next_attempt_at"])
        last = store.claim(1, owner="a")
        self.assertEqual(last[0]["attempts"], MAX_ATTEMPTS)
        self.assertEqual(other.claim(1, owner="b"), [])
        job = store.get_job(job_id)
        assert job is not None
        self.assertEqual(job["state"], "leased")
        self.assertEqual(job["lease_owner"], "a")
        self.assertTrue(store.fail(job_id, "final", owner="a"))
        job = store.get_job(job_id)
        assert job is not None
        self.assertEqual(job["state"], "quarantined")

    def test_pending_fail_does_not_double_count_attempts(self) -> None:
        clock = _Clock()
        store = SyncStore(_context(self.root), now_fn=clock)
        job_id = store.enqueue_intent("hot", "m1", "upsert", 1, "digest")
        self.assertTrue(store.fail(job_id, "write failed"))
        job = store.get_job(job_id)
        assert job is not None
        self.assertEqual(job["state"], "pending")
        self.assertEqual(job["attempts"], 0)
        self.assertAlmostEqual(
            float(job["next_attempt_at"]) - clock.now,
            BACKOFF_BASE_SECONDS,
            places=6,
        )
        clock.now = float(job["next_attempt_at"])
        claimed = store.claim(1, owner="a")
        self.assertEqual(claimed[0]["attempts"], 1)
        store.fail(job_id, "projection failed", owner="a")
        job = store.get_job(job_id)
        assert job is not None
        self.assertAlmostEqual(
            float(job["next_attempt_at"]) - clock.now,
            BACKOFF_BASE_SECONDS,
            places=6,
        )

    def test_unowned_fail_and_ack_do_not_clobber_active_lease(self) -> None:
        store = SyncStore(_context(self.root))
        job_id = store.enqueue_intent("hot", "m1", "upsert", 1, "digest")
        claimed = store.claim(1, owner="a")
        self.assertEqual(claimed[0]["job_id"], job_id)
        self.assertFalse(store.fail(job_id, "writer failed", respect_lease=True))
        self.assertFalse(store.ack(job_id, respect_lease=True))
        job = store.get_job(job_id)
        assert job is not None
        self.assertEqual(job["state"], "leased")
        self.assertEqual(job["lease_owner"], "a")
        self.assertTrue(store.ack(job_id, owner="a"))

    def test_renew_extends_lease_for_owner_only(self) -> None:
        clock = _Clock()
        store = SyncStore(_context(self.root), now_fn=clock)
        job_id = store.enqueue_intent("hot", "m1", "upsert", 1, "digest")
        store.claim(1, owner="a")
        clock.now += 8
        self.assertFalse(store.renew(job_id, "b", lease_s=10))
        self.assertTrue(store.renew(job_id, "a", lease_s=10))
        clock.now += 8
        self.assertEqual(store.claim(1, owner="b"), [])
        clock.now += 3
        reclaimed = store.claim(1, owner="b")
        self.assertEqual(reclaimed[0]["job_id"], job_id)
        self.assertEqual(reclaimed[0]["attempts"], 2)

    def test_corrupt_file_is_trashed_and_rebuilt(self) -> None:
        store = SyncStore(_context(self.root), trash_root=str(self.trash))
        Path(store.path).parent.mkdir(parents=True, exist_ok=True)
        Path(store.path).write_bytes(b"not a sqlite database")
        job_id = store.enqueue_intent("hot", "m1", "upsert", 1, "digest")

        self.assertGreater(job_id, 0)
        self.assertEqual(store.claim(1)[0]["source_id"], "m1")
        moved = list(self.trash.glob("*.corrupt-*"))
        self.assertTrue(moved)
        self.assertIn("memory_sync.sqlite", moved[0].name)

    def test_two_tenants_are_isolated(self) -> None:
        left = SyncStore(_context(self.root / "t1", "tenant-a"))
        right = SyncStore(_context(self.root / "t2", "tenant-b"))
        left.enqueue_intent("hot", "same", "upsert", 1, "a")
        right.enqueue_intent("cold", "other", "upsert", 2, "b")

        self.assertEqual(left.queue_stats()["total"], 1)
        self.assertEqual(right.queue_stats()["total"], 1)
        self.assertEqual(left.claim(10)[0]["tenant_id"], "tenant-a")
        self.assertEqual(right.claim(10)[0]["tenant_id"], "tenant-b")
        self.assertEqual(left.queue_stats()["remaining"], 1)
        self.assertEqual(right.queue_stats()["remaining"], 1)
        self.assertNotEqual(left.path, right.path)

    def test_readonly_queue_stats_does_not_create_file(self) -> None:
        path = self.root / "missing" / "memory_sync.sqlite"
        stats = readonly_queue_stats(str(path))
        self.assertEqual(stats["remaining"], 0)
        self.assertFalse(path.exists())

    def test_tombstone_lifecycle(self) -> None:
        store = SyncStore(_context(self.root))
        first = store.record_tombstone(
            "cold", "point-1", node_id="cold-1", point_id="point-1", reason="purge"
        )
        second = store.record_tombstone(
            "cold", "point-1", node_id="cold-1", point_id="point-1", reason="purge"
        )
        self.assertEqual(first, second)
        self.assertTrue(store.has_pending_tombstone("cold", "point-1"))
        self.assertEqual(len(store.list_tombstones()), 1)
        self.assertTrue(store.mark_primary_deleted(first))
        self.assertTrue(store.confirm_tombstone(first))
        self.assertEqual(store.list_tombstones(), [])
        self.assertEqual(
            store.list_tombstones(status="confirmed")[0]["status"], "confirmed"
        )

    def test_scan_and_state_roundtrip(self) -> None:
        store = SyncStore(_context(self.root))
        scan = store.create_scan("scan-1", layers=("hot", "cold"), page_size=256)
        self.assertEqual(scan["cursor"], "")
        updated = store.update_scan("scan-1", cursor="c1", processed=2, pages=1)
        assert updated is not None
        self.assertEqual(updated["cursor"], "c1")
        store.record_scan_seen("scan-1", "hot", "m1", "digest")
        self.assertEqual(store.scan_seen("scan-1"), {("hot", "m1")})
        store.upsert_orphan("hot", "m2", status="candidate", rounds=1, scan_id="scan-1")
        orphan = store.get_orphan("hot", "m2")
        assert orphan is not None
        self.assertEqual(orphan["status"], "candidate")
        self.assertTrue(store.resolve_orphan("hot", "m2"))
        store.set_state("last_scan", "scan-1")
        self.assertEqual(store.get_state("last_scan"), "scan-1")


class DataContractTest(unittest.TestCase):
    def test_new_store_files_are_declared_and_exported(self) -> None:
        names = {str(item["name"]) for item in storage.DATA_FILES}
        self.assertIn("data/memory_sync.sqlite", names)
        self.assertIn("data/scheduler_state.sqlite", names)
        contract = json.loads(
            (
                Path(__file__).resolve().parents[1] / "contracts" / "data.json"
            ).read_text()
        )
        exported = {str(item["name"]): item for item in contract["files"]}
        for name in ("data/memory_sync.sqlite", "data/scheduler_state.sqlite"):
            self.assertIn(name, exported)
            self.assertTrue(bool(exported[name]["archive"]))


class LeaseStoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def test_acquire_exclusive_and_expired_takeover(self) -> None:
        clock = _Clock()
        store = LeaseStore(_context(self.root), now_fn=clock)
        self.assertTrue(store.acquire("daily", "owner-a"))
        self.assertFalse(store.acquire("daily", "owner-b"))
        self.assertTrue(store.renew("daily", "owner-a"))
        clock.now += 61
        self.assertTrue(store.acquire("daily", "owner-b"))
        job = store.get("daily")
        assert job is not None
        self.assertEqual(job["owner"], "owner-b")
        self.assertGreaterEqual(int(job["attempts"]), 2)

    def test_record_run_release_and_state(self) -> None:
        store = LeaseStore(_context(self.root))
        self.assertTrue(store.acquire("scan", "owner"))
        store.record_run(
            "scan", "ok", owner="owner", next_run_at=2000.0, result='{"n":1}'
        )
        job = store.get("scan")
        assert job is not None
        self.assertEqual(job["status"], "ok")
        self.assertEqual(job["result"], '{"n":1}')
        self.assertTrue(store.release("scan", "owner"))
        store.set_state("last", "value")
        self.assertEqual(store.get_state("last"), "value")
        connection = sqlite3.connect(store.path)
        try:
            self.assertEqual(
                connection.execute("PRAGMA journal_mode").fetchone()[0].lower(), "wal"
            )
            self.assertEqual(
                int(connection.execute("PRAGMA busy_timeout").fetchone()[0]), 5000
            )
        finally:
            connection.close()

    def test_concurrent_acquire_yields_single_owner(self) -> None:
        store = LeaseStore(_context(self.root))
        winners: list[str] = []
        lock = threading.Lock()
        barrier = threading.Barrier(4)

        def worker(name: str) -> None:
            local_store = LeaseStore(_context(self.root))
            barrier.wait()
            if local_store.acquire("job", name):
                with lock:
                    winners.append(name)

        threads = [
            threading.Thread(target=worker, args=(f"owner-{i}",)) for i in range(4)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(len(winners), 1)
        stored = store.get("job")
        assert stored is not None
        self.assertEqual(stored["owner"], winners[0])


class RecordScanSeenBatchTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.store = SyncStore(_context(self.root), now_fn=_Clock())

    def test_batch_uses_one_connection_and_is_idempotent(self) -> None:
        records = [(f"src-{i}", f"d-{i}") for i in range(512)]
        with mock.patch.object(
            SyncStore, "_connection", wraps=self.store._connection
        ) as connect:
            self.assertEqual(
                self.store.record_scan_seen_batch("scan-1", "hot", records), 512
            )
            self.assertEqual(connect.call_count, 1)
        with sqlite3.connect(self.store.path) as conn:
            rows = conn.execute(
                "SELECT source_id, payload_digest FROM memory_projection_scan_seen "
                "WHERE scan_id='scan-1' ORDER BY source_id"
            ).fetchall()
        self.assertEqual(len(rows), 512)
        self.assertEqual(rows[0], ("src-0", "d-0"))
        self.assertEqual(
            self.store.record_scan_seen_batch("scan-1", "hot", [("src-0", "d-new")]), 1
        )
        with sqlite3.connect(self.store.path) as conn:
            count = conn.execute(
                "SELECT COUNT(*) FROM memory_projection_scan_seen WHERE scan_id='scan-1'"
            ).fetchone()[0]
            digest = conn.execute(
                "SELECT payload_digest FROM memory_projection_scan_seen "
                "WHERE scan_id='scan-1' AND source_id='src-0'"
            ).fetchone()[0]
        self.assertEqual(count, 512)
        self.assertEqual(digest, "d-new")

    def test_empty_records_does_not_open_connection(self) -> None:
        with mock.patch.object(
            SyncStore, "_connection", wraps=self.store._connection
        ) as connect:
            self.assertEqual(self.store.record_scan_seen_batch("scan-1", "hot", []), 0)
            self.assertEqual(connect.call_count, 0)


if __name__ == "__main__":
    unittest.main()
