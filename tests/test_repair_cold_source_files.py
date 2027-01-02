"""Synthetic rollback/ledger consistency test for cold source file repair."""

from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
import uuid
from pathlib import Path
from typing import Any
from unittest import mock

from qdrant_client import QdrantClient
from qdrant_client.http import models as qmodels

from scripts import repair_cold_source_files as repair

T0_COUNT = 1861
T1_COUNT = 1
T2_COUNT = 6
T3_COUNT = 1
T4_COUNT = 102
EXPECTED_UPDATES = T0_COUNT + T1_COUNT + T2_COUNT
TOTAL_POINTS = EXPECTED_UPDATES + T3_COUNT + T4_COUNT


def _build_synthetic_dataset(root: Path) -> tuple[Path, Path, Path]:
    notes = root / "notes"
    wiki = notes / "wiki" / "syntheses"
    wiki.mkdir(parents=True)
    extract_rels: list[str] = []
    exact_items: list[dict[str, str]] = []
    for i in range(T0_COUNT):
        rel = f"item-{i:04d}.md"
        digest = hashlib.sha256(rel.encode("utf-8")).hexdigest()[:12]
        target = f"syntheses/item-{i:04d}-{digest}.md"
        (wiki / target.split("/", 1)[1]).write_text("body", encoding="utf-8")
        exact_items.append({"rel_path": rel, "target_path": target})
        extract_rels.append(rel)

    case_rel = "case.md"
    case_digest = hashlib.sha256(case_rel.encode("utf-8")).hexdigest()[:12]
    (wiki / f"case-{case_digest}.md").write_text("body", encoding="utf-8")
    exact_items.append({"rel_path": case_rel, "target_path": case_rel})
    extract_rels.append("CASE.md")

    for i in range(T2_COUNT):
        slug = f"slug-{i:02d}"
        title = f"Title-{slug}"
        page = wiki / f"{slug}-{hashlib.sha256(slug.encode()).hexdigest()[:12]}.md"
        meta = json.dumps(
            {"title": title, "claims": [{"claim": title}]}, ensure_ascii=False
        )
        page.write_text(f"---\n{meta}\n---\n# {title}\n", encoding="utf-8")
        extract_rels.append(f"{slug}.md")

    for i in range(T4_COUNT):
        extract_rels.append(f"unmatched-{i:04d}.md")

    cache = notes / ".wiki-cache"
    cache.mkdir()
    (cache / "migration-report.json").write_text(
        json.dumps({"items": exact_items}, ensure_ascii=False), encoding="utf-8"
    )

    qdrant = root / "qdrant"
    collection = "synthetic_cold"
    client = QdrantClient(path=str(qdrant))
    client.create_collection(
        collection_name=collection,
        vectors_config=qmodels.VectorParams(size=4, distance=qmodels.Distance.COSINE),
    )
    points: list[qmodels.PointStruct] = []
    for i, rel in enumerate(extract_rels):
        content = "FACT payload"
        if rel.startswith("slug-"):
            content = f"FACT payload Title-{rel.removesuffix('.md')}"
        points.append(
            qmodels.PointStruct(
                id=str(uuid.uuid5(uuid.NAMESPACE_URL, f"synthetic:{i}")),
                vector=[0.1, 0.2, 0.3, 0.4],
                payload={
                    "source_file": f"{notes.as_posix()}/Extracts/{rel}",
                    "content": content,
                    "scope_id": "personal:synthetic",
                },
            )
        )
    points.append(
        qmodels.PointStruct(
            id=str(uuid.uuid5(uuid.NAMESPACE_URL, "synthetic:temp")),
            vector=[0.1, 0.2, 0.3, 0.4],
            payload={
                "source_file": f"{notes.as_posix()}/Extracts/extracts_test_abc123/temp.md",
                "content": "FACT temp",
                "scope_id": "personal:synthetic",
            },
        )
    )
    client.upsert(collection_name=collection, points=points)
    client.close()
    return notes, qdrant, cache


class ColdRepairRollbackTests(unittest.TestCase):
    def test_apply_interrupt_rollback_and_rerun_recovers_all_points(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            notes, qdrant, cache = _build_synthetic_dataset(root)
            ledger = cache / "cold-source-repair-ledger.json"
            backups = cache / "backups"
            trash = root / "trash"
            storage = repair._storage_sqlite(qdrant, "synthetic_cold")

            baseline_rows, _ = repair._scan_payloads(storage)
            self.assertEqual(len(baseline_rows), TOTAL_POINTS)
            baseline_sources = {
                point_id: payload["source_file"] for point_id, payload in baseline_rows
            }

            dry = repair.run(
                notes_dir=notes,
                qdrant_path=qdrant,
                collection="synthetic_cold",
                ledger_path=ledger,
                backup_dir=backups,
            )
            self.assertEqual(dry["total"], TOTAL_POINTS)
            self.assertEqual(dry["counts"]["T0"], T0_COUNT)
            self.assertEqual(dry["counts"]["T1"], T1_COUNT)
            self.assertEqual(dry["counts"]["T2"], T2_COUNT)
            self.assertEqual(dry["counts"]["T3_temp_skipped"], T3_COUNT)
            self.assertEqual(dry["counts"]["T4_unmatched"], T4_COUNT)
            self.assertEqual(dry["counts"]["to_update"], EXPECTED_UPDATES)
            self.assertFalse(ledger.exists())

            original_update = QdrantClient.batch_update_points
            calls = 0

            def fail_on_tenth_batch(client: QdrantClient, **kwargs: Any) -> Any:
                nonlocal calls
                calls += 1
                if calls == 10:
                    raise RuntimeError("injected batch 10 failure")
                return original_update(client, **kwargs)

            with mock.patch.object(
                QdrantClient,
                "batch_update_points",
                autospec=True,
                side_effect=fail_on_tenth_batch,
            ):
                with self.assertRaisesRegex(RuntimeError, "injected batch 10"):
                    repair.run(
                        notes_dir=notes,
                        qdrant_path=qdrant,
                        collection="synthetic_cold",
                        apply=True,
                        ledger_path=ledger,
                        backup_dir=backups,
                    )

            self.assertEqual(calls, 10)
            self.assertEqual(len(repair._load_ledger(ledger)), 900)
            backup_dirs = sorted(backups.glob("cold-source-repair-*"))
            self.assertEqual(len(backup_dirs), 1)

            report = repair.rollback_qdrant_dir(
                qdrant,
                backup_dirs[0],
                trash_root=trash,
                ledger_path=ledger,
            )
            self.assertTrue(report["ledger_trashed"])
            trashed_ledger = Path(report["ledger_trashed"])
            self.assertTrue(trashed_ledger.is_file())
            self.assertFalse(ledger.exists())
            rows_after_rollback, _ = repair._scan_payloads(storage)
            self.assertEqual(
                {
                    point_id: payload["source_file"]
                    for point_id, payload in rows_after_rollback
                },
                baseline_sources,
            )

            recovered = repair.run(
                notes_dir=notes,
                qdrant_path=qdrant,
                collection="synthetic_cold",
                apply=True,
                ledger_path=ledger,
                backup_dir=backups,
            )
            self.assertEqual(recovered["applied"], EXPECTED_UPDATES)
            self.assertEqual(recovered["counts"]["to_update"], EXPECTED_UPDATES)
            self.assertEqual(len(repair._load_ledger(ledger)), EXPECTED_UPDATES)
            rows_final, _ = repair._scan_payloads(storage)
            updated = {
                point_id: payload["source_file"]
                for point_id, payload in rows_final
                if payload["source_file"] != baseline_sources[point_id]
            }
            self.assertEqual(len(updated), EXPECTED_UPDATES)
            self.assertTrue(all(p.startswith("/") for p in updated.values()))

            rerun = repair.run(
                notes_dir=notes,
                qdrant_path=qdrant,
                collection="synthetic_cold",
                apply=True,
                ledger_path=ledger,
                backup_dir=backups,
            )
            self.assertEqual(rerun["counts"]["already_migrated"], EXPECTED_UPDATES)
            self.assertEqual(rerun["applied"], 0)

    def test_cli_rollback_reports_ledger_trashed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            notes, qdrant, cache = _build_synthetic_dataset(root)
            ledger = cache / "cold-source-repair-ledger.json"
            repair._save_ledger(ledger, {"stale-key"})
            backup = cache / "backups" / "cold-source-repair-20270102000000-aaaaaaaa"
            backup.mkdir(parents=True)
            (backup / "meta.json").write_text("{}", encoding="utf-8")
            trash = root / "trash"
            report_out = root / "rollback-report.json"

            rc = repair.main(
                [
                    "--notes-dir",
                    str(notes),
                    "--qdrant-path",
                    str(qdrant),
                    "--rollback",
                    str(backup),
                    "--trash-dir",
                    str(trash),
                    "--report-out",
                    str(report_out),
                ]
            )
            self.assertEqual(rc, 0)
            payload = json.loads(report_out.read_text(encoding="utf-8"))
            self.assertTrue(payload["ledger_trashed"])
            self.assertTrue(Path(payload["ledger_trashed"]).is_file())
            self.assertFalse(ledger.exists())


if __name__ == "__main__":
    unittest.main()
