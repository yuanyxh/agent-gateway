import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock
from uuid import uuid4

from qdrant_client import QdrantClient
from qdrant_client.models import Distance, PointStruct, VectorParams

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agent_gateway.core import conventions  # noqa: E402
from agent_gateway.core.settings import StorageLayout  # noqa: E402
from agent_gateway.core.tenant import TenantContext  # noqa: E402
from agent_gateway.services.memory import snapshot  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
EMBEDDER_DIMS = StorageLayout.from_config(TenantContext.default_local()).embedder_dims


def _make_store(
    path: Path, collection: str, points: int = 3, *, dims: int | None = None
) -> None:
    dims = dims if dims is not None else int(EMBEDDER_DIMS)
    client = QdrantClient(path=str(path), force_disable_check_same_thread=True)
    client.create_collection(
        collection_name=collection,
        vectors_config=VectorParams(size=dims, distance=Distance.COSINE),
    )
    rows = []
    for index in range(points):
        rows.append(
            PointStruct(
                id=str(uuid4()),
                vector=[float((index + j) % 5) / 10.0 for j in range(dims)],
                payload={"content": f"memory {index}", "index": index},
            )
        )
    if rows:
        client.upsert(collection_name=collection, points=rows)
    client.close()


def _read_points(path: Path, collection: str) -> dict[str, Any]:
    client = QdrantClient(path=str(path), force_disable_check_same_thread=True)
    try:
        records, _ = client.scroll(
            collection_name=collection,
            limit=100,
            with_payload=True,
            with_vectors=False,
        )
        return {str(record.id): record.payload for record in records}
    finally:
        client.close()


class SnapshotRoundtripTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.cold = self.root / "qdrant"
        self.hot = self.cold / "mem0"
        _make_store(self.cold, "knowledge_base", 3)
        _make_store(self.hot, "mem0", 2)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_export_validate_restore_roundtrip_and_backup(self) -> None:
        target = self.root / "snapshot"
        manifest = snapshot.export_snapshot(
            str(target), cold_path=str(self.cold), hot_path=str(self.hot), batch_size=2
        )
        self.assertEqual(manifest["status"], "complete")
        self.assertEqual(manifest["schema"], snapshot.SNAPSHOT_SCHEMA)
        self.assertEqual(manifest["point_count"], 5)
        self.assertEqual(manifest["payload_count"], 5)
        embedder = manifest.get("embedder")
        assert isinstance(embedder, dict)
        self.assertEqual(embedder["dims"], int(EMBEDDER_DIMS))
        names = manifest.get("collection_names")
        assert isinstance(names, list)
        self.assertEqual(
            sorted(str(item) for item in names), ["cold:knowledge_base", "hot:mem0"]
        )
        shard_count = manifest.get("shard_count")
        assert isinstance(shard_count, int)
        self.assertGreaterEqual(shard_count, 2)
        validated = snapshot.validate_snapshot(str(target))
        self.assertEqual(validated["point_count"], 5)

        restored_cold = self.root / "restored" / "qdrant"
        restored_hot = restored_cold / "mem0"
        restored_cold.mkdir(parents=True)
        (restored_cold / "old-marker.txt").write_text("old", encoding="utf-8")
        result = snapshot.restore_snapshot(
            str(target),
            cold_path=str(restored_cold),
            hot_path=str(restored_hot),
            batch_size=2,
        )
        self.assertEqual(result["status"], "restored")
        self.assertEqual(result["point_count"], 5)
        self.assertEqual(len(_read_points(restored_cold, "knowledge_base")), 3)
        self.assertEqual(len(_read_points(restored_hot, "mem0")), 2)
        self.assertTrue(result["backups"])
        backup = Path(result["backups"][0])
        self.assertTrue((backup / "old-marker.txt").is_file())

    def test_timeout_keeps_shards_cursor_and_resumes(self) -> None:
        target = self.root / "resume"
        with self.assertRaises(snapshot.SnapshotError) as ctx:
            snapshot.export_snapshot(
                str(target),
                cold_path=str(self.cold),
                hot_path=str(self.hot),
                batch_size=1,
                time_budget_seconds=0,
            )
        self.assertEqual(ctx.exception.code, conventions.ERROR_SNAPSHOT_TIMEOUT)
        partial = json.loads((target / "manifest.json").read_text("utf-8"))
        self.assertEqual(partial["status"], "incomplete")
        self.assertEqual(partial["error_code"], conventions.ERROR_SNAPSHOT_TIMEOUT)
        self.assertGreater(partial["shard_count"], 0)
        self.assertTrue(any(value is not None for value in partial["cursor"].values()))
        self.assertTrue(list((target / "shards").glob("*.jsonl")))

        resumed = snapshot.export_snapshot(
            str(target),
            cold_path=str(self.cold),
            hot_path=str(self.hot),
            batch_size=1,
        )
        self.assertEqual(resumed["status"], "complete")
        self.assertEqual(resumed["point_count"], 5)
        snapshot.validate_snapshot(str(target))

    def test_lock_conflict_reports_snapshot_locked(self) -> None:
        holder = QdrantClient(path=str(self.cold), force_disable_check_same_thread=True)
        try:
            with self.assertRaises(snapshot.SnapshotError) as ctx:
                snapshot.export_snapshot(
                    str(self.root / "locked"),
                    cold_path=str(self.cold),
                    hot_path=str(self.hot),
                )
            self.assertEqual(ctx.exception.code, conventions.ERROR_SNAPSHOT_LOCKED)
        finally:
            holder.close()

    def test_missing_dir_and_quota(self) -> None:
        with self.assertRaises(snapshot.SnapshotError) as ctx:
            snapshot.export_snapshot(
                str(self.root / "missing-export"),
                cold_path=str(self.root / "nope"),
                hot_path=str(self.hot),
            )
        self.assertEqual(ctx.exception.code, conventions.ERROR_SNAPSHOT_MISSING_DIR)
        with self.assertRaises(snapshot.SnapshotError) as ctx:
            snapshot.validate_snapshot(str(self.root / "nope"))
        self.assertEqual(ctx.exception.code, conventions.ERROR_SNAPSHOT_MISSING_DIR)
        with self.assertRaises(snapshot.SnapshotError) as ctx:
            snapshot.export_snapshot(
                str(self.root / "quota"),
                cold_path=str(self.cold),
                hot_path=str(self.hot),
                max_points=2,
            )
        self.assertEqual(ctx.exception.code, conventions.ERROR_SNAPSHOT_QUOTA_EXCEEDED)

    def test_embedder_mismatch_and_point_mismatch_rejected(self) -> None:
        target = self.root / "bad"
        snapshot.export_snapshot(
            str(target), cold_path=str(self.cold), hot_path=str(self.hot)
        )
        manifest_path = target / "manifest.json"
        original = json.loads(manifest_path.read_text("utf-8"))

        mismatch = json.loads(json.dumps(original))
        mismatch["embedder"]["model"] = "other/model"
        manifest_path.write_text(json.dumps(mismatch), encoding="utf-8")
        with self.assertRaises(snapshot.SnapshotError) as ctx:
            snapshot.validate_snapshot(str(target))
        self.assertEqual(
            ctx.exception.code, conventions.ERROR_SNAPSHOT_EMBEDDER_MISMATCH
        )

        points = json.loads(json.dumps(original))
        points["point_count"] = int(points["point_count"]) + 1
        manifest_path.write_text(json.dumps(points), encoding="utf-8")
        with self.assertRaises(snapshot.SnapshotError) as ctx:
            snapshot.validate_snapshot(str(target))
        self.assertEqual(ctx.exception.code, conventions.ERROR_SNAPSHOT_POINT_MISMATCH)

        incomplete = json.loads(json.dumps(original))
        incomplete["status"] = "incomplete"
        manifest_path.write_text(json.dumps(incomplete), encoding="utf-8")
        with self.assertRaises(snapshot.SnapshotError) as ctx:
            snapshot.validate_snapshot(str(target))
        self.assertEqual(ctx.exception.code, conventions.ERROR_SNAPSHOT_INCOMPLETE)

        missing_field = json.loads(json.dumps(original))
        missing_field.pop("schema_version")
        manifest_path.write_text(json.dumps(missing_field), encoding="utf-8")
        with self.assertRaises(snapshot.SnapshotError) as ctx:
            snapshot.validate_snapshot(str(target))
        self.assertEqual(
            ctx.exception.code, conventions.ERROR_SNAPSHOT_INVALID_MANIFEST
        )

    def test_manifest_dataclass_validation_preserves_original_shape(self) -> None:
        target = self.root / "manifest-dataclass"
        exported = snapshot.export_snapshot(
            str(target), cold_path=str(self.cold), hot_path=str(self.hot)
        )
        model = snapshot.SnapshotManifest.from_mapping(exported)
        self.assertEqual(model.status, "complete")
        self.assertEqual(
            model.to_mapping()["collection_names"], exported["collection_names"]
        )
        validated = snapshot.validate_snapshot(str(target))
        self.assertEqual(validated["shards"], exported["shards"])
        manifest_path = target / "manifest.json"
        raw = json.loads(manifest_path.read_text("utf-8"))
        raw["future_field"] = {"keep": True}
        raw["time_budget_seconds"] = 30
        raw["embedder"].pop("query_prefix", None)
        manifest_path.write_text(json.dumps(raw), encoding="utf-8")
        preserved = snapshot.validate_snapshot(str(target))
        self.assertEqual(preserved["future_field"], {"keep": True})
        self.assertIs(type(preserved["time_budget_seconds"]), int)
        preserved_embedder = preserved["embedder"]
        assert isinstance(preserved_embedder, dict)
        self.assertNotIn("query_prefix", preserved_embedder)

        mismatch = json.loads(json.dumps(raw))
        mismatch["embedder"]["model"] = 123
        manifest_path.write_text(json.dumps(mismatch), encoding="utf-8")
        with self.assertRaises(snapshot.SnapshotError) as ctx:
            snapshot.validate_snapshot(str(target))
        self.assertEqual(
            ctx.exception.code, conventions.ERROR_SNAPSHOT_EMBEDDER_MISMATCH
        )

        bad_prefix = json.loads(json.dumps(raw))
        bad_prefix["embedder"]["query_prefix"] = 123
        manifest_path.write_text(json.dumps(bad_prefix), encoding="utf-8")
        with self.assertRaises(snapshot.SnapshotError) as ctx:
            snapshot.validate_snapshot(str(target))
        self.assertEqual(
            ctx.exception.code, conventions.ERROR_SNAPSHOT_INVALID_MANIFEST
        )

    def test_collection_dimension_mismatch_rejected_on_export(self) -> None:
        bad_cold = self.root / "bad-cold"
        _make_store(bad_cold, "knowledge_base", 1, dims=4)
        with self.assertRaises(snapshot.SnapshotError) as ctx:
            snapshot.export_snapshot(
                str(self.root / "bad-dims"),
                cold_path=str(bad_cold),
                hot_path=str(self.hot),
            )
        self.assertEqual(
            ctx.exception.code, conventions.ERROR_SNAPSHOT_EMBEDDER_MISMATCH
        )

    def test_restore_invalid_snapshot_does_not_touch_existing_target(self) -> None:
        target = self.root / "invalid"
        snapshot.export_snapshot(
            str(target), cold_path=str(self.cold), hot_path=str(self.hot)
        )
        manifest_path = target / "manifest.json"
        manifest = json.loads(manifest_path.read_text("utf-8"))
        manifest["status"] = "incomplete"
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        existing = self.root / "existing"
        existing.mkdir()
        (existing / "keep.txt").write_text("keep", encoding="utf-8")
        with self.assertRaises(snapshot.SnapshotError):
            snapshot.restore_snapshot(
                str(target),
                cold_path=str(existing),
                hot_path=str(self.root / "existing-hot"),
            )
        self.assertTrue((existing / "keep.txt").is_file())

    def test_empty_dataset_export_validate_restore(self) -> None:
        empty_cold = self.root / "empty" / "qdrant"
        empty_cold.mkdir(parents=True)
        target = self.root / "empty-snapshot"
        manifest = snapshot.export_snapshot(
            str(target),
            cold_path=str(empty_cold),
            hot_path=str(empty_cold / "mem0"),
        )
        self.assertEqual(manifest["status"], "complete")
        self.assertEqual(manifest["collections"], [])
        self.assertEqual(manifest["point_count"], 0)
        self.assertEqual(manifest["shard_count"], 0)
        validated = snapshot.validate_snapshot(str(target))
        self.assertEqual(validated["collections"], [])
        out_cold = self.root / "empty-restore" / "qdrant"
        out_hot = out_cold / "mem0"
        result = snapshot.restore_snapshot(
            str(target), cold_path=str(out_cold), hot_path=str(out_hot)
        )
        self.assertEqual(result["status"], "restored")
        self.assertEqual(result["collections"], [])
        self.assertTrue(out_cold.is_dir())
        self.assertTrue(out_hot.is_dir())

    def test_zero_point_collection_roundtrip(self) -> None:
        empty_cold = self.root / "zero-point" / "qdrant"
        _make_store(empty_cold, "knowledge_base", points=0)
        empty_hot = empty_cold / "mem0"
        _make_store(empty_hot, "mem0", points=0)
        target = self.root / "zero-point-snapshot"
        manifest = snapshot.export_snapshot(
            str(target), cold_path=str(empty_cold), hot_path=str(empty_hot)
        )
        self.assertEqual(manifest["point_count"], 0)
        self.assertEqual(manifest["shard_count"], 0)
        names = manifest.get("collection_names")
        assert isinstance(names, list)
        self.assertEqual(
            sorted(str(item) for item in names), ["cold:knowledge_base", "hot:mem0"]
        )
        snapshot.validate_snapshot(str(target))
        out_cold = self.root / "zero-restore" / "qdrant"
        out_hot = out_cold / "mem0"
        snapshot.restore_snapshot(
            str(target), cold_path=str(out_cold), hot_path=str(out_hot)
        )
        self.assertEqual(_read_points(out_cold, "knowledge_base"), {})
        self.assertEqual(_read_points(out_hot, "mem0"), {})

    def test_resume_rejects_corrupted_existing_shard(self) -> None:
        target = self.root / "corrupt-resume"
        with self.assertRaises(snapshot.SnapshotError) as ctx:
            snapshot.export_snapshot(
                str(target),
                cold_path=str(self.cold),
                hot_path=str(self.hot),
                batch_size=1,
                time_budget_seconds=0,
            )
        self.assertEqual(ctx.exception.code, conventions.ERROR_SNAPSHOT_TIMEOUT)
        shard = next((target / "shards").glob("*.jsonl"))
        shard.write_bytes(shard.read_bytes() + b"tampered\n")
        with self.assertRaises(snapshot.SnapshotError) as ctx:
            snapshot.export_snapshot(
                str(target),
                cold_path=str(self.cold),
                hot_path=str(self.hot),
                batch_size=1,
            )
        self.assertEqual(ctx.exception.code, conventions.ERROR_SNAPSHOT_POINT_MISMATCH)

    def test_validate_rejects_tampered_manifest_shard_list(self) -> None:
        target = self.root / "tampered-manifest"
        snapshot.export_snapshot(
            str(target), cold_path=str(self.cold), hot_path=str(self.hot)
        )
        manifest_path = target / "manifest.json"
        original = json.loads(manifest_path.read_text("utf-8"))

        missing_sha = json.loads(json.dumps(original))
        missing_sha["collections"][0]["shards"][0].pop("sha256")
        manifest_path.write_text(json.dumps(missing_sha), encoding="utf-8")
        with self.assertRaises(snapshot.SnapshotError) as ctx:
            snapshot.validate_snapshot(str(target))
        self.assertEqual(
            ctx.exception.code, conventions.ERROR_SNAPSHOT_INVALID_MANIFEST
        )

        top_tampered = json.loads(json.dumps(original))
        top_tampered["shards"][0]["point_count"] += 1
        manifest_path.write_text(json.dumps(top_tampered), encoding="utf-8")
        with self.assertRaises(snapshot.SnapshotError) as ctx:
            snapshot.validate_snapshot(str(target))
        self.assertEqual(ctx.exception.code, conventions.ERROR_SNAPSHOT_POINT_MISMATCH)

    def test_restore_rejects_invalid_batch_size_without_touching_target(self) -> None:
        target = self.root / "batch-snapshot"
        snapshot.export_snapshot(
            str(target), cold_path=str(self.cold), hot_path=str(self.hot)
        )
        existing = self.root / "batch-existing"
        existing.mkdir()
        (existing / "keep.txt").write_text("keep", encoding="utf-8")
        with self.assertRaises(snapshot.SnapshotError) as ctx:
            snapshot.restore_snapshot(
                str(target),
                cold_path=str(existing),
                hot_path=str(self.root / "batch-hot"),
                batch_size=0,
            )
        self.assertEqual(ctx.exception.code, conventions.ERROR_INVALID_REQUEST)
        self.assertEqual(ctx.exception.http_status, 400)
        self.assertTrue((existing / "keep.txt").is_file())

    def test_swap_paths_rolls_back_when_hot_replace_fails(self) -> None:
        cold = self.root / "swap-cold"
        hot = self.root / "swap-hot"
        cold.mkdir()
        hot.mkdir()
        (cold / "old-cold.txt").write_text("cold", encoding="utf-8")
        (hot / "old-hot.txt").write_text("hot", encoding="utf-8")
        cold_staging = self.root / ".swap-cold-staging"
        hot_staging = self.root / ".swap-hot-staging"
        cold_staging.mkdir()
        hot_staging.mkdir()
        (cold_staging / "new-cold.txt").write_text("new", encoding="utf-8")
        (hot_staging / "new-hot.txt").write_text("new", encoding="utf-8")
        real_replace = os.replace

        def flaky_replace(src: Path | str, dst: Path | str) -> None:
            if str(src) == str(hot_staging):
                raise OSError("simulated replace failure")
            return real_replace(src, dst)

        with mock.patch.object(os, "replace", side_effect=flaky_replace):
            with self.assertRaises(OSError):
                snapshot._swap_paths(cold, hot, cold_staging, hot_staging, cold.parent)
        self.assertTrue((cold / "old-cold.txt").is_file())
        self.assertFalse((cold / "new-cold.txt").exists())
        self.assertTrue((hot / "old-hot.txt").is_file())
        self.assertFalse((hot / "new-hot.txt").exists())

    def test_resume_succeeds_when_hot_dir_never_existed(self) -> None:
        cold_only = self.root / "cold-only" / "qdrant"
        _make_store(cold_only, "knowledge_base", 3)
        target = self.root / "cold-only-snapshot"
        with self.assertRaises(snapshot.SnapshotError) as ctx:
            snapshot.export_snapshot(
                str(target),
                cold_path=str(cold_only),
                hot_path=str(cold_only / "mem0"),
                batch_size=1,
                time_budget_seconds=0,
            )
        self.assertEqual(ctx.exception.code, conventions.ERROR_SNAPSHOT_TIMEOUT)
        resumed = snapshot.export_snapshot(
            str(target),
            cold_path=str(cold_only),
            hot_path=str(cold_only / "mem0"),
            batch_size=1,
        )
        self.assertEqual(resumed["status"], "complete")
        self.assertEqual(resumed["point_count"], 3)
        self.assertEqual(resumed["collection_names"], ["cold:knowledge_base"])
        snapshot.validate_snapshot(str(target))

    def test_unicode_line_separator_payload_roundtrip(self) -> None:
        special = "before\u2028middle\u2029after"
        cold = self.root / "unicode" / "qdrant"
        dims = int(EMBEDDER_DIMS)
        client = QdrantClient(path=str(cold), force_disable_check_same_thread=True)
        try:
            client.create_collection(
                collection_name="knowledge_base",
                vectors_config=VectorParams(size=dims, distance=Distance.COSINE),
            )
            client.upsert(
                collection_name="knowledge_base",
                points=[
                    PointStruct(
                        id=str(uuid4()),
                        vector=[0.1] * dims,
                        payload={"content": special},
                    )
                ],
            )
        finally:
            client.close()
        target = self.root / "unicode-snapshot"
        snapshot.export_snapshot(
            str(target), cold_path=str(cold), hot_path=str(cold / "mem0")
        )
        validated = snapshot.validate_snapshot(str(target))
        self.assertEqual(validated["point_count"], 1)
        out_cold = self.root / "unicode-restore" / "qdrant"
        snapshot.restore_snapshot(
            str(target), cold_path=str(out_cold), hot_path=str(out_cold / "mem0")
        )
        points = _read_points(out_cold, "knowledge_base")
        self.assertEqual([item["content"] for item in points.values()], [special])

    def test_failed_manifest_resumes_by_archiving_and_reexporting(self) -> None:
        target = self.root / "failed-snapshot"
        snapshot.export_snapshot(
            str(target), cold_path=str(self.cold), hot_path=str(self.hot)
        )
        manifest_path = target / "manifest.json"
        manifest = json.loads(manifest_path.read_text("utf-8"))
        manifest["status"] = "failed"
        manifest["error_code"] = conventions.ERROR_SNAPSHOT_POINT_MISMATCH
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        resumed = snapshot.export_snapshot(
            str(target), cold_path=str(self.cold), hot_path=str(self.hot)
        )
        self.assertEqual(resumed["status"], "complete")
        self.assertEqual(resumed["point_count"], 5)
        snapshot.validate_snapshot(str(target))
        trash = target.parent / ".trash"
        self.assertTrue(any(path.is_dir() for path in trash.iterdir()))

    def test_cli_export_derives_hot_path_from_explicit_cold_path(self) -> None:
        target = self.root / "cli-derive"
        env = dict(os.environ)
        env["PYTHONPATH"] = str(ROOT / "src")
        env["GATEWAY_HOME"] = str(self.root / "unrelated-home")
        env["GATEWAY_CACHE"] = str(self.root / "unrelated-cache")
        env.pop("QDRANT_PATH", None)
        env.pop("EMBEDDER_MODEL", None)
        bootstrap = (
            "import sys; "
            "from agent_gateway.services.memory.snapshot import main; "
            "sys.exit(main())"
        )
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                bootstrap,
                "export",
                "--target-dir",
                str(target),
                "--qdrant-path",
                str(self.cold),
                "--batch-size",
                "2",
            ],
            capture_output=True,
            text=True,
            env=env,
            cwd=str(ROOT),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["point_count"], 5)
        self.assertIn("hot:mem0", payload["collection_names"])
        self.assertFalse((self.root / "unrelated-home" / "data" / "qdrant").exists())

    def test_cli_offline_validate_and_restore(self) -> None:
        target = self.root / "cli-snapshot"
        snapshot.export_snapshot(
            str(target), cold_path=str(self.cold), hot_path=str(self.hot), batch_size=2
        )
        env = dict(os.environ)
        env["PYTHONPATH"] = str(ROOT / "src")
        env["GATEWAY_HOME"] = str(self.root / "home")
        env["GATEWAY_CACHE"] = str(self.root / "cache")
        env.pop("QDRANT_PATH", None)
        env.pop("EMBEDDER_MODEL", None)
        bootstrap = (
            "import sys; "
            "from agent_gateway.services.memory.snapshot import main; "
            "sys.exit(main())"
        )
        validated = subprocess.run(
            [sys.executable, "-c", bootstrap, "validate", "--source-dir", str(target)],
            capture_output=True,
            text=True,
            env=env,
            cwd=str(ROOT),
        )
        self.assertEqual(validated.returncode, 0, validated.stderr)
        payload = json.loads(validated.stdout)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["operation"], "validate")
        self.assertEqual(payload["point_count"], 5)

        cold_out = self.root / "cli-restore" / "qdrant"
        hot_out = cold_out / "mem0"
        restored = subprocess.run(
            [
                sys.executable,
                "-c",
                bootstrap,
                "restore",
                "--source-dir",
                str(target),
                "--qdrant-path",
                str(cold_out),
                "--hot-path",
                str(hot_out),
            ],
            capture_output=True,
            text=True,
            env=env,
            cwd=str(ROOT),
        )
        self.assertEqual(restored.returncode, 0, restored.stderr)
        restored_payload = json.loads(restored.stdout)
        self.assertEqual(restored_payload["status"], "restored")
        self.assertEqual(len(_read_points(cold_out, "knowledge_base")), 3)
        self.assertEqual(len(_read_points(hot_out, "mem0")), 2)

        missing_arg = subprocess.run(
            [sys.executable, "-c", bootstrap, "validate"],
            capture_output=True,
            text=True,
            env=env,
            cwd=str(ROOT),
        )
        self.assertEqual(
            missing_arg.returncode, snapshot.CLI_EXIT_CODES["invalid_request"]
        )
        error_payload = json.loads(missing_arg.stderr)
        self.assertFalse(error_payload["ok"])
        self.assertEqual(error_payload["error_code"], conventions.ERROR_INVALID_REQUEST)


if __name__ == "__main__":
    unittest.main()
