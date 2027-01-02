#!/usr/bin/env python3
"""Dry-run-first repair of legacy Qdrant cold-layer source_file payloads."""

from __future__ import annotations

# ruff: noqa: E402 - cache isolation must precede agent_gateway imports

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src"))

from scripts._eval_env import isolate_cache

isolate_cache(__file__)

import argparse
import collections
import enum
import hashlib
import io
import json
import os
import pickle
import re
import shutil
import sqlite3
import time
import uuid
from typing import Any, Callable, cast

from pydantic import BaseModel
from qdrant_client import QdrantClient
from qdrant_client.http import models as qmodels

from agent_gateway.core import config
from agent_gateway.core.platform import PlatformLockBusy, file_lock
from agent_gateway.core.platform import trash_dir as platform_trash_dir

DEFAULT_COLLECTION = "knowledge_base_jinazh768"
BATCH_SIZE = 100
TEMP_RE = re.compile(r"(?:^|/)extracts_test_[0-9a-zA-Z]+/")
SLUG_RE = re.compile(r"[^a-zA-Z0-9一-鿿_-]+")
PAGE_NAME_RE = re.compile(r"^(.+)-([0-9a-f]{12})\.md$")
_MODELS_MODULE = qmodels.PointStruct.__module__
_ALLOWED_GLOBALS = frozenset(
    {
        ("builtins", "frozenset"),
        ("builtins", "set"),
        ("datetime", "date"),
        ("datetime", "datetime"),
        ("datetime", "time"),
        ("datetime", "timedelta"),
        ("datetime", "timezone"),
        ("decimal", "Decimal"),
        ("uuid", "UUID"),
    }
)


class _StrictPointUnpickler(pickle.Unpickler):
    """Whitelist-only fallback for older qdrant_client without load_point."""

    def find_class(self, module: str, name: str) -> Any:
        if module == _MODELS_MODULE:
            cls = super().find_class(module, name)
            if isinstance(cls, type) and issubclass(cls, (BaseModel, enum.Enum)):
                return cls
        elif (module, name) in _ALLOWED_GLOBALS:
            return super().find_class(module, name)
        raise pickle.UnpicklingError(f"refused class {module}.{name}")


try:
    from qdrant_client.local.persistence import load_point as _qdrant_load_point
except ImportError:  # pragma: no cover - qdrant_client < 1.20

    def _qdrant_load_point(value: bytes) -> qmodels.PointStruct:
        return cast(
            qmodels.PointStruct, _StrictPointUnpickler(io.BytesIO(value)).load()
        )


_load_point: Callable[[bytes], qmodels.PointStruct] = _qdrant_load_point


def _storage_sqlite(qdrant_path: Path, collection: str) -> Path:
    shard = qdrant_path / "collection" / collection
    direct = shard / "storage.sqlite"
    if direct.is_file():
        return direct
    candidates = sorted(
        (qdrant_path / "collection").glob(f"{collection}_*/storage.sqlite")
    )
    if candidates:
        return max(candidates, key=lambda path: path.stat().st_size)
    raise FileNotFoundError(
        f"Qdrant storage not found for {collection} under {qdrant_path}"
    )


def _decode_point(blob: bytes) -> tuple[str, dict[str, Any]] | None:
    point = _load_point(blob)
    point_id = getattr(point, "id", None)
    payload = getattr(point, "payload", None)
    if point_id is None or not isinstance(payload, dict):
        return None
    return str(point_id), payload


def _scan_payloads(storage: Path) -> tuple[list[tuple[str, dict[str, Any]]], int]:
    uri = f"file:{storage}?mode=ro"
    connection = sqlite3.connect(uri, uri=True)
    try:
        rows: list[tuple[str, dict[str, Any]]] = []
        rejected = 0
        for (blob,) in connection.execute("SELECT point FROM points"):
            try:
                decoded = _decode_point(blob)
            except pickle.UnpicklingError:
                rejected += 1
                continue
            if decoded is not None:
                rows.append(decoded)
        return rows, rejected
    finally:
        connection.close()


def _safe_target_rel(notes: Path, target_rel: str) -> Path | None:
    rel = Path(target_rel)
    if not target_rel or rel.is_absolute() or ".." in rel.parts or rel.suffix != ".md":
        return None
    wiki_root = (notes / "wiki").resolve()
    target = (wiki_root / rel).resolve()
    return target if target.is_relative_to(wiki_root) else None


def _norm(text: Any) -> str:
    return re.sub(r"\s+", "", str(text or ""))


def _slug(rel: str) -> str:
    return SLUG_RE.sub("-", Path(rel).stem).strip("-") or "note"


def _target_rel(rel: str) -> str:
    digest = hashlib.sha256(rel.encode("utf-8")).hexdigest()[:12]
    return f"syntheses/{_slug(rel)}-{digest}.md"


def _load_migration_index(notes_dir: Path) -> tuple[dict[str, str], dict[str, str]]:
    report = notes_dir / ".wiki-cache" / "migration-report.json"
    if not report.is_file():
        return {}, {}
    data = json.loads(report.read_text(encoding="utf-8"))
    items = data.get("items") if isinstance(data, dict) else []
    exact: dict[str, str] = {}
    folded: dict[str, str] = {}
    for item in items or []:
        if not isinstance(item, dict):
            continue
        rel = item.get("rel_path")
        target = item.get("target_path")
        if not isinstance(rel, str) or not isinstance(target, str):
            continue
        exact.setdefault(rel, target)
        folded.setdefault(rel.casefold(), rel)
    return exact, folded


def _page_meta(page: Path) -> dict[str, Any]:
    text = page.read_text(encoding="utf-8", errors="replace")
    if not text.startswith("---\n"):
        return {}
    end = text.find("\n---\n", 4)
    if end < 0:
        return {}
    try:
        meta = json.loads(text[4:end])
    except ValueError:
        return {}
    return meta if isinstance(meta, dict) else {}


def _first_body_heading(page: Path) -> str:
    text = page.read_text(encoding="utf-8", errors="replace")
    end = text.find("\n---\n", 4) if text.startswith("---\n") else -1
    body = text[end + 5 :] if end >= 0 else text
    for line in body.splitlines():
        stripped = line.strip()
        if stripped.startswith("#"):
            return stripped.lstrip("# ").strip()
    return ""


def _verify_first_claim(page: Path, content: Any) -> bool:
    meta = _page_meta(page)
    claims = meta.get("claims") or []
    if not isinstance(claims, list) or not claims:
        return False
    first = claims[0]
    if not isinstance(first, dict) or not str(first.get("claim") or "").strip():
        return False
    title = str(meta.get("title") or "").strip() or _first_body_heading(page)
    if not title:
        return False
    return _norm(title) in _norm(content)


def _slug_index(notes_dir: Path) -> dict[str, list[Path]]:
    root = notes_dir / "wiki" / "syntheses"
    index: dict[str, list[Path]] = collections.defaultdict(list)
    if not root.is_dir():
        return index
    for page in sorted(root.glob("*.md")):
        matched = PAGE_NAME_RE.match(page.name)
        if matched:
            index[matched.group(1)].append(page)
    return index


def _idempotency_key(scope_id: str, old_source_file: str, content: Any) -> str:
    digest = hashlib.sha1(str(content or "").encode("utf-8")).hexdigest()
    return f"{scope_id}|{old_source_file}|{digest}"


def _load_ledger(path: Path) -> set[str]:
    if not path.is_file():
        return set()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    keys = data.get("keys") if isinstance(data, dict) else []
    return {str(key) for key in (keys or [])}


def _save_ledger(path: Path, keys: set[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(
        json.dumps({"keys": sorted(keys)}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    os.replace(tmp, path)


def _assert_qdrant_stopped(qdrant: Path) -> None:
    if os.name == "nt":
        return
    lock = qdrant / ".lock"
    if not lock.is_file():
        return
    try:
        with file_lock(lock, timeout=0, blocking=False):
            return
    except PlatformLockBusy as exc:
        raise RuntimeError(
            f"Qdrant is still running ({lock}); stop the service before writing"
        ) from exc


def _backup_qdrant_dir(qdrant: Path, backup_dir: Path) -> Path:
    backup_dir.mkdir(parents=True, exist_ok=True)
    backup_root = backup_dir.resolve()
    if qdrant.is_relative_to(backup_root) or backup_root.is_relative_to(qdrant):
        raise ValueError("backup_dir must be outside qdrant_path")
    _assert_qdrant_stopped(qdrant)
    stamp = time.strftime("%Y%m%d%H%M%S")
    target = backup_dir / f"cold-source-repair-{stamp}-{uuid.uuid4().hex[:8]}"
    shutil.copytree(qdrant, target)
    return target


def _ledger_file(notes_dir: Path, ledger_path: Path | None) -> Path:
    return ledger_path or (
        notes_dir.resolve() / ".wiki-cache" / "cold-source-repair-ledger.json"
    )


def rollback_qdrant_dir(
    qdrant: Path,
    backup: Path,
    trash_root: Path | None = None,
    ledger_path: Path | None = None,
) -> dict[str, Any]:
    qdrant = qdrant.resolve()
    backup = backup.resolve()
    if not backup.is_dir() or not (backup / "meta.json").is_file():
        raise ValueError(f"backup directory missing meta.json: {backup}")
    if (
        backup == qdrant
        or qdrant.is_relative_to(backup)
        or backup.is_relative_to(qdrant)
    ):
        raise ValueError("backup and qdrant_path must be distinct directories")
    if not qdrant.is_dir():
        raise FileNotFoundError(f"qdrant path does not exist: {qdrant}")
    _assert_qdrant_stopped(qdrant)
    trash = (trash_root or platform_trash_dir()).expanduser().resolve()
    trash.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d%H%M%S")
    suffix = uuid.uuid4().hex[:8]
    trashed = trash / f"{qdrant.name}-pre-rollback-{stamp}-{suffix}"
    shutil.move(str(qdrant), str(trashed))
    try:
        shutil.copytree(backup, qdrant)
    except Exception:
        shutil.move(str(trashed), str(qdrant))
        raise
    ledger_trashed: str | None = None
    if ledger_path is not None and ledger_path.is_file():
        target = trash / f"{ledger_path.name}-pre-rollback-{stamp}-{suffix}"
        shutil.move(str(ledger_path), str(target))
        ledger_trashed = str(target)
    return {
        "rolled_back": True,
        "qdrant_path": str(qdrant),
        "restored_from": str(backup),
        "trashed_current": str(trashed),
        "ledger": str(ledger_path) if ledger_path is not None else None,
        "ledger_trashed": ledger_trashed,
    }


def run(
    *,
    notes_dir: Path,
    qdrant_path: Path,
    collection: str = DEFAULT_COLLECTION,
    apply: bool = False,
    include_temp: bool = False,
    batch_size: int = BATCH_SIZE,
    ledger_path: Path | None = None,
    backup_dir: Path | None = None,
) -> dict[str, Any]:
    notes = notes_dir.resolve()
    qdrant = qdrant_path.resolve()
    storage = _storage_sqlite(qdrant, collection)
    exact_index, folded_index = _load_migration_index(notes)
    slug_index = _slug_index(notes)
    extracts_prefix = f"{notes.as_posix()}/Extracts/"
    ledger_file = _ledger_file(notes, ledger_path)
    ledger = _load_ledger(ledger_file)
    counts: collections.Counter[str] = collections.Counter()
    unmatched: list[dict[str, Any]] = []
    processed_uuids: list[str] = []
    already_migrated_uuids: list[str] = []
    idempotent_skip_uuids: list[str] = []
    updates: list[tuple[str, str]] = []
    update_keys: dict[str, str] = {}

    payload_rows, rejected_points = _scan_payloads(storage)
    if rejected_points:
        counts["pickle_rejected"] = rejected_points
    for point_id, payload in payload_rows:
        old_source = str(payload.get("source_file") or "")
        resolved_source = Path(old_source).resolve().as_posix()
        content = payload.get("content")
        scope_id = str(payload.get("scope_id") or "")
        is_temp = bool(TEMP_RE.search(old_source))
        if is_temp and not include_temp:
            counts["T3_temp_skipped"] += 1
            unmatched.append(
                {
                    "point_id": point_id,
                    "source_file": old_source,
                    "reason": "T3_temp_path",
                }
            )
            continue
        if (
            not is_temp
            and "/Extracts/" not in old_source
            and "/Extracts/" not in resolved_source
        ):
            counts["already_migrated"] += 1
            already_migrated_uuids.append(point_id)
            continue
        if is_temp:
            rel = TEMP_RE.split(old_source)[-1]
        else:
            rel = resolved_source if extracts_prefix in resolved_source else old_source
            prefix = extracts_prefix if extracts_prefix in rel else "/Extracts/"
            rel = rel.split(prefix, 1)[1]
        key = _idempotency_key(scope_id, old_source, content)
        if key in ledger:
            counts["idempotent_skip"] += 1
            idempotent_skip_uuids.append(point_id)
            continue
        target_rel = ""
        tier = ""
        if rel in exact_index:
            target_rel = exact_index[rel]
            tier = "T0"
        elif rel.casefold() in folded_index:
            canonical = folded_index[rel.casefold()]
            target_rel = _target_rel(canonical)
            tier = "T1"
        else:
            slug = _slug(rel)
            candidates = slug_index.get(slug, [])
            if len(candidates) == 1:
                target_rel = f"syntheses/{candidates[0].name}"
                tier = "T2"
        target_page = _safe_target_rel(notes, target_rel) if target_rel else None
        if target_page is None:
            tier = ""
            target_rel = ""
        if tier and target_page is not None and target_page.is_file():
            if tier == "T2" and not _verify_first_claim(target_page, content):
                tier = ""
                target_rel = ""
            else:
                if resolved_source == target_page.as_posix():
                    counts["already_migrated"] += 1
                    already_migrated_uuids.append(point_id)
                    continue
        else:
            tier = ""
            target_rel = ""
        if not tier or not target_rel or target_page is None:
            counts["T4_unmatched"] += 1
            unmatched.append(
                {
                    "point_id": point_id,
                    "source_file": old_source,
                    "rel": rel,
                    "reason": "T4_no_target",
                }
            )
            continue
        counts[tier] += 1
        counts["to_update"] += 1
        processed_uuids.append(point_id)
        updates.append((point_id, target_page.as_posix()))
        update_keys[point_id] = key

    report: dict[str, Any] = {
        "dry_run": not apply,
        "notes_dir": str(notes),
        "qdrant_path": str(qdrant),
        "collection": collection,
        "storage_sqlite": str(storage),
        "ledger": str(ledger_file),
        "total": counts["T0"]
        + counts["T1"]
        + counts["T2"]
        + counts["T3_temp_skipped"]
        + counts["T4_unmatched"]
        + counts["already_migrated"]
        + counts["idempotent_skip"]
        + rejected_points,
        "counts": dict(sorted(counts.items())),
        "unmatched": unmatched,
        "processed_uuids": processed_uuids,
        "already_migrated_uuids": already_migrated_uuids,
        "idempotent_skip_uuids": idempotent_skip_uuids,
        "backup": None,
        "applied": 0,
    }
    if not apply or not updates:
        return report

    backup = backup_dir or (notes / ".wiki-cache" / "backups")
    report["backup"] = str(_backup_qdrant_dir(qdrant, backup))
    report["backup_scope"] = "整目录（含 meta.json 与全部 collection）"
    client = QdrantClient(path=str(qdrant))
    try:
        if not client.collection_exists(collection_name=collection):
            raise RuntimeError(f"Qdrant collection missing: {collection}")
        for start in range(0, len(updates), batch_size):
            chunk = updates[start : start + batch_size]
            operations = [
                qmodels.SetPayloadOperation(
                    set_payload=qmodels.SetPayload(
                        payload={"source_file": target}, points=[point_id]
                    )
                )
                for point_id, target in chunk
            ]
            client.batch_update_points(
                collection_name=collection, update_operations=operations
            )
            ledger.update(update_keys[point_id] for point_id, _ in chunk)
            _save_ledger(ledger_file, ledger)
            report["applied"] += len(chunk)
    finally:
        client.close()
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--notes-dir", default="")
    parser.add_argument("--qdrant-path", default="")
    parser.add_argument("--collection", default=DEFAULT_COLLECTION)
    parser.add_argument("--ledger", default="")
    parser.add_argument("--backup-dir", default="")
    parser.add_argument("--report-out", default="")
    parser.add_argument("--batch-size", type=int, default=BATCH_SIZE)
    parser.add_argument("--include-temp", action="store_true")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument(
        "--rollback", default="", help="restore a full-directory backup"
    )
    parser.add_argument("--trash-dir", default="", help="trash root for --rollback")
    args = parser.parse_args(argv)
    notes = Path(args.notes_dir or config.notes_dir()).expanduser()
    qdrant = Path(args.qdrant_path or config.qdrant_path()).expanduser()
    if args.rollback:
        if args.apply:
            parser.error("--rollback cannot be combined with --apply")
        report = rollback_qdrant_dir(
            qdrant,
            Path(args.rollback).expanduser(),
            Path(args.trash_dir).expanduser() if args.trash_dir else None,
            _ledger_file(
                notes, Path(args.ledger).expanduser() if args.ledger else None
            ),
        )
        output = json.dumps(report, ensure_ascii=False, indent=2)
        if args.report_out:
            path = Path(args.report_out).expanduser()
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(output + "\n", encoding="utf-8")
        print(output)
        return 0
    report = run(
        notes_dir=notes,
        qdrant_path=qdrant,
        collection=args.collection,
        apply=args.apply,
        include_temp=args.include_temp,
        batch_size=max(1, args.batch_size),
        ledger_path=Path(args.ledger).expanduser() if args.ledger else None,
        backup_dir=Path(args.backup_dir).expanduser() if args.backup_dir else None,
    )
    output = json.dumps(report, ensure_ascii=False, indent=2)
    if args.report_out:
        path = Path(args.report_out).expanduser()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(output + "\n", encoding="utf-8")
    print(output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
