"""Stage 1 brute-force checks: random scope matrix, concurrency and payload bounds."""

from __future__ import annotations

import random
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from agent_gateway.core.principal import (
    Principal,
    ScopeError,
    ScopeFilter,
    ScopeRef,
    parse_scope_ids,
    validate_scope_id,
)
from agent_gateway.core.scope import bind_identity, metadata_visible, node_visible
from agent_gateway.services.memory import graph, store


def _scope(user: str) -> tuple[ScopeRef, ScopeFilter, Principal]:
    principal = Principal.local("acme", user)
    ref = ScopeRef.personal("acme", user)
    filt = ScopeFilter("acme", (ref.scope_id,), ref.scope_id)
    return ref, filt, principal


class Stage1BruteforceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = str(Path(self.tmp.name) / "graph.sqlite")
        self.addCleanup(self.tmp.cleanup)
        self.users = {name: _scope(name) for name in ("alice", "bob", "carol")}
        with store.connect(self.db) as connection:
            for name, (ref, _filt, _principal) in self.users.items():
                connection.execute(
                    "INSERT INTO memory_nodes (node_id, layer, type, status, "
                    "content_hash, title, source_file, created_at, updated_at, "
                    "metadata, owner_scope_id, visibility_scope_id) "
                    "VALUES (?, 'hot','','active',?,'','','2026-01-01','2026-01-01',"
                    "'{}',?,?)",
                    (f"n-{name}", name, ref.scope_id, ref.scope_id),
                )

    def test_random_scope_matrix_never_leaks(self) -> None:
        rng = random.Random(20261225)
        for _ in range(120):
            reader = rng.choice(list(self.users))
            target = rng.choice(list(self.users))
            ref, filt, principal = self.users[reader]
            target_ref = self.users[target][0]
            with bind_identity(principal, ref, filt):
                node = store.get_node(f"n-{target}", db_path=self.db)
                listed = store.list_nodes(db_path=self.db, scope_filter=filt)
            node_ids = {item["node_id"] for item in listed}
            if reader == target:
                self.assertIsNotNone(node)
                self.assertIn(f"n-{target}", node_ids)
            else:
                self.assertIsNone(node)
                self.assertNotIn(f"n-{target}", node_ids)
                self.assertFalse(filt.contains(target_ref.scope_id))

    def test_concurrent_scoped_writes_isolated(self) -> None:
        def _write(index: int, name: str) -> None:
            ref, filt, principal = self.users[name]
            with bind_identity(principal, ref, filt), store.connect(self.db) as conn:
                store.upsert_node(
                    f"{name}-{index}",
                    layer="hot",
                    status="active",
                    metadata={"owner": name},
                    scope={
                        "owner_scope_id": ref.scope_id,
                        "visibility_scope_id": ref.scope_id,
                    },
                    db_path=self.db,
                )
                conn.execute(
                    "UPDATE memory_nodes SET owner_scope_id=?, visibility_scope_id=? "
                    "WHERE node_id=?",
                    (ref.scope_id, ref.scope_id, f"{name}-{index}"),
                )

        tasks = [(i, name) for i in range(8) for name in ("alice", "bob")]
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(lambda item: _write(*item), tasks))
        for name in ("alice", "bob"):
            ref, filt, _principal = self.users[name]
            rows = store.list_nodes(db_path=self.db, scope_filter=filt)
            ids = {row["node_id"] for row in rows}
            self.assertNotIn("n-carol", ids)
            self.assertIn(f"n-{name}", ids)
            self.assertTrue(
                all(
                    row["node_id"] == f"n-{name}"
                    or row["node_id"].startswith(f"{name}-")
                    for row in rows
                )
            )

    def test_missing_or_oversized_scope_fails_closed(self) -> None:
        with self.assertRaises(ScopeError):
            ScopeRef("acme", "")
        with self.assertRaises(ScopeError):
            ScopeFilter("acme", ())
        with self.assertRaises(ScopeError):
            validate_scope_id("a" * 193)
        with self.assertRaises(ScopeError):
            ScopeRef("acme", "personal:other:alice")
        principal = Principal(
            tenant_id="acme",
            user_id="alice",
            readable_scope_ids=(self.users["alice"][0].scope_id,),
            active_scope_id=self.users["alice"][0].scope_id,
            mode="jwt",
        )
        self.assertFalse(
            ScopeFilter(
                "acme",
                (self.users["alice"][0].scope_id,),
                self.users["alice"][0].scope_id,
            ).contains("personal:acme:bob")
        )
        self.assertIsNotNone(principal)

    def test_random_graph_walk_never_crosses_scope(self) -> None:
        with store.connect(self.db) as connection:
            for name, (ref, _filt, _principal) in self.users.items():
                connection.execute(
                    "INSERT INTO memory_edges (from_id, to_id, type, predicate, "
                    "weight, created_at, metadata, scope_id) "
                    "VALUES (?, ?, 'relates', '', 1.0, '2026-01-01', '{}', ?)",
                    (f"n-{name}", f"n-{name}", ref.scope_id),
                )
            for reader_name, (ref, _filt, _principal) in self.users.items():
                for target_name in self.users:
                    connection.execute(
                        "INSERT INTO memory_edges (from_id, to_id, type, predicate, "
                        "weight, created_at, metadata, scope_id) "
                        "VALUES (?, ?, 'relates', ?, 1.0, '2026-01-01', '{}', ?)",
                        (
                            f"n-{reader_name}",
                            f"n-{target_name}",
                            f"p-{target_name}",
                            ref.scope_id,
                        ),
                    )
        rng = random.Random(2026122502)
        for _ in range(80):
            reader = rng.choice(list(self.users))
            _ref, filt, _principal = self.users[reader]
            walked = graph.walk(
                f"n-{reader}",
                "relates",
                max_nodes=20,
                db_path=self.db,
                scope_filter=filt,
            )
            ids = {node["node_id"] for node in walked["nodes"]}
            if reader == "alice":
                self.assertEqual(ids, {"n-alice"})
            elif reader == "bob":
                self.assertEqual(ids, {"n-bob"})
            else:
                self.assertEqual(ids, {"n-carol"})

    def test_concurrent_read_write_race_stays_isolated(self) -> None:
        stop = threading.Event()
        errors: list[str] = []

        def _writer(name: str, worker: int) -> None:
            ref, filt, principal = self.users[name]
            try:
                with bind_identity(principal, ref, filt):
                    for index in range(40):
                        store.upsert_node(
                            f"race-{name}-{worker}-{index}",
                            layer="hot",
                            status="active",
                            metadata={"owner": name},
                            scope={
                                "owner_scope_id": ref.scope_id,
                                "visibility_scope_id": ref.scope_id,
                            },
                            db_path=self.db,
                        )
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{name}:{type(exc).__name__}")

        def _reader(name: str) -> None:
            _ref, filt, _principal = self.users[name]
            try:
                while not stop.is_set():
                    for row in store.list_nodes(db_path=self.db, scope_filter=filt):
                        if row["owner_scope_id"] not in filt.readable_scope_ids:
                            errors.append(f"leak:{name}:{row['node_id']}")
            except Exception as exc:  # noqa: BLE001
                errors.append(f"read-{name}:{type(exc).__name__}")

        readers = [
            threading.Thread(target=_reader, args=(name,), daemon=True)
            for name in ("alice", "bob")
        ]
        for thread in readers:
            thread.start()
        try:
            with ThreadPoolExecutor(max_workers=4) as pool:
                list(
                    pool.map(
                        lambda pair: _writer(*pair),
                        [
                            (name, worker)
                            for worker, name in enumerate(["alice", "bob"] * 2)
                        ],
                    )
                )
        finally:
            stop.set()
            for thread in readers:
                thread.join(timeout=2.0)
        self.assertEqual(errors, [])

    def test_malformed_and_bounded_scope_payloads_rejected(self) -> None:
        self.assertEqual(len(validate_scope_id("a" * 192)), 192)
        for bad in (
            "a" * 193,
            "personal:acme\n:alice",
            "personal/acme",
            "personal\x00acme",
            " ",
            "",
        ):
            with self.assertRaises(ScopeError):
                validate_scope_id(bad)
        with self.assertRaises(ScopeError):
            parse_scope_ids(["ok", "a" * 193])
        with self.assertRaises(ScopeError):
            Principal(
                tenant_id="acme",
                user_id="alice",
                readable_scope_ids=("personal:acme:alice", "tenant:beta"),
                mode="jwt",
            )
        alice_filter = self.users["alice"][1]
        for payload in (
            {"owner_scope_id": self.users["bob"][0].scope_id},
            {"scope_id": self.users["bob"][0].scope_id},
            {"visibility_scope_id": self.users["bob"][0].scope_id},
        ):
            self.assertFalse(metadata_visible(payload, alice_filter))
        self.assertFalse(
            node_visible(
                {"metadata": {"scope_id": self.users["bob"][0].scope_id}}, alice_filter
            )
        )
        self.assertFalse(
            node_visible(
                {
                    "owner_scope_id": self.users["bob"][0].scope_id,
                    "visibility_scope_id": self.users["bob"][0].scope_id,
                },
                alice_filter,
            )
        )


if __name__ == "__main__":
    unittest.main()
