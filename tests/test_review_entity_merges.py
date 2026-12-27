"""Tests for the entity merge candidate review CLI and APIs."""

import contextlib
import importlib.util
import io
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

from agent_gateway.services.memory import entities, entity_merge, store

ROOT = Path(__file__).resolve().parents[1]
_SPEC = importlib.util.spec_from_file_location(
    "review_entity_merges", ROOT / "scripts" / "review_entity_merges.py"
)
assert _SPEC is not None and _SPEC.loader is not None
review = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(review)


def _run(argv: list[str]) -> tuple[int, dict[str, Any]]:
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        code = review.main(argv)
    return code, json.loads(buffer.getvalue())


class ReviewEntityMergesTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.db = str(self.dir / "graph.sqlite")
        with store.connect(self.db) as connection:
            connection.commit()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _add_entity(self, name: str, kind: str = "") -> str:
        with store.connect(self.db) as connection:
            eid = entities.entity_id(name)
            connection.execute(
                "INSERT INTO entities "
                "(entity_id, name, type, aliases, metadata, created_at, updated_at) "
                "VALUES (?, ?, ?, '[]', '{}', 't', 't')",
                (eid, name, kind),
            )
            connection.commit()
        return eid

    def test_missing_db_does_not_create_file(self) -> None:
        missing = str(self.dir / "missing.sqlite")
        with self.assertRaises(SystemExit) as raised:
            review.main(["--db", missing, "summary"])
        self.assertIn("database not found", str(raised.exception))
        self.assertFalse(Path(missing).exists())
        with self.assertRaises(FileNotFoundError):
            entity_merge.merge_candidate_summary(missing)
        with self.assertRaises(FileNotFoundError):
            entity_merge.list_merge_candidates(missing)
        with self.assertRaises(FileNotFoundError):
            entity_merge.reject_blocked_candidates(db_path=missing, dry_run=True)
        with self.assertRaises(FileNotFoundError):
            entity_merge.approve_merge_candidate(1, db_path=missing)
        with self.assertRaises(FileNotFoundError):
            entity_merge.reject_merge_candidate(1, db_path=missing)

    def test_cli_flow_creates_backup_and_updates_database(self) -> None:
        source = self._add_entity("低置信源", "device")
        target = self._add_entity("低置信目标", "device")
        blocked_source = self._add_entity("阻断源", "device")
        blocked_target = self._add_entity("阻断目标", "device")
        entity_merge.record_merge_candidate(
            source, target, reason="maybe", score=0.55, db_path=self.db
        )
        with store.connect(self.db) as connection:
            connection.execute(
                "INSERT INTO entity_aliases "
                "(alias_key, owner_user_id, entity_id, alias, created_at) "
                "VALUES ('低置信源别名', '', ?, '低置信源别名', 't')",
                (source,),
            )
            connection.commit()
            entity_merge._insert_merge_record(
                connection,
                blocked_source,
                blocked_target,
                decision="candidate",
                reason="type_mismatch",
                score=None,
                now="t",
            )
            connection.commit()
        code, summary = _run(["--db", self.db, "summary"])
        self.assertEqual(code, 0)
        self.assertEqual(summary["candidates"], 2)
        self.assertEqual(summary["blocked"], 1)
        self.assertEqual(summary["low_confidence"], 1)
        code, listed = _run(
            ["--db", self.db, "list", "--kind", "low_confidence", "--min-score", "0.5"]
        )
        self.assertEqual(code, 0)
        self.assertEqual(listed["total"], 1)
        low_id = listed["items"][0]["merge_id"]

        def backups() -> list[Path]:
            return sorted(self.dir.glob("graph.pre-merge-review-*.sqlite"))

        code, preview = _run(["--db", self.db, "reject-blocked"])
        self.assertEqual(code, 0)
        self.assertTrue(preview["dry_run"])
        self.assertEqual((preview["matched"], preview["updated"]), (1, 0))
        self.assertEqual(backups(), [])
        code, applied = _run(["--db", self.db, "reject-blocked", "--apply"])
        self.assertEqual(code, 0)
        self.assertEqual(applied["updated"], 1)
        self.assertTrue(Path(applied["backup"]).is_file())
        code, approved = _run(
            [
                "--db",
                self.db,
                "approve",
                str(low_id),
                "--no-refresh-embedding",
            ]
        )
        self.assertEqual(code, 0)
        self.assertTrue(approved["ok"])
        self.assertTrue(Path(approved["backup"]).is_file())
        with store.connect(self.db) as connection:
            source_meta = json.loads(
                connection.execute(
                    "SELECT metadata FROM entities WHERE entity_id=?", (source,)
                ).fetchone()[0]
            )
            alias_owner = connection.execute(
                "SELECT entity_id FROM entity_aliases WHERE alias_key='低置信源别名'"
            ).fetchone()[0]
            decisions = connection.execute(
                "SELECT decision, COUNT(*) FROM entity_merges "
                "WHERE merge_id IN (?, (SELECT merge_id FROM entity_merges "
                "WHERE source_id=?)) GROUP BY decision ORDER BY decision",
                (low_id, blocked_source),
            ).fetchall()
        self.assertEqual(source_meta["merged_into"], target)
        self.assertEqual(alias_owner, target)
        self.assertEqual(decisions, [("approved", 1), ("rejected", 1)])
        self.assertEqual(len(backups()), 2)

    def test_approve_recovers_candidate_already_merged_into_target(self) -> None:
        source = self._add_entity("甲")
        target = self._add_entity("乙")
        entity_merge.record_merge_candidate(
            source, target, reason="maybe", score=0.5, db_path=self.db
        )
        with store.connect(self.db) as connection:
            merge_id = connection.execute(
                "SELECT merge_id FROM entity_merges WHERE decision='candidate'"
            ).fetchone()[0]
        entity_merge.merge_entities(source, target, reason="earlier", db_path=self.db)
        payload = entity_merge.approve_merge_candidate(
            int(merge_id), refresh_embedding=False, db_path=self.db
        )
        self.assertTrue(payload["ok"])
        self.assertTrue(payload["recovered"])
        with store.connect(self.db) as connection:
            decision = connection.execute(
                "SELECT decision FROM entity_merges WHERE merge_id=?", (merge_id,)
            ).fetchone()[0]
            manual = connection.execute(
                "SELECT COUNT(*) FROM entity_merges WHERE decision='manual'"
            ).fetchone()[0]
        self.assertEqual(decision, "approved")
        self.assertEqual(manual, 0)


if __name__ == "__main__":
    unittest.main()
