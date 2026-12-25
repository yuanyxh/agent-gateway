"""Backfill scope identity on legacy cold-layer Qdrant points."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from qdrant_client import QdrantClient

from agent_gateway.core import paths
from agent_gateway.core.settings import StorageLayout
from agent_gateway.core.tenant import TenantContext, bind_tenant_context
from agent_gateway.services.memory import cold_scope_migration, store


def _client(args: argparse.Namespace, layout: StorageLayout) -> QdrantClient:
    if args.qdrant_url:
        return QdrantClient(url=args.qdrant_url, api_key=args.qdrant_api_key or None)
    qdrant_path = args.qdrant_path or layout.qdrant_path
    return QdrantClient(path=qdrant_path)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--collection", default="")
    parser.add_argument("--tenant-id", default="local")
    parser.add_argument("--user-id", default="")
    parser.add_argument("--tenant-root", default="")
    parser.add_argument("--qdrant-path", default="")
    parser.add_argument("--qdrant-url", default="")
    parser.add_argument("--qdrant-api-key", default="")
    parser.add_argument("--db", default="")
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--cursor", default="")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    if args.tenant_root:
        root = args.tenant_root
    elif os.environ.get("GATEWAY_TENANT_ROOT"):
        root = os.environ["GATEWAY_TENANT_ROOT"]
    elif args.tenant_id == "local":
        root = str(paths.gateway_home())
    else:
        parser.error("--tenant-root is required for named tenants")
        return 2
    explicit_user = args.user_id or os.environ.get("GATEWAY_USER_ID") or ""
    context_user = explicit_user or (
        "local" if args.tenant_id == "local" else "migration"
    )
    user_default = explicit_user or ("local" if args.tenant_id == "local" else "")
    context = TenantContext(args.tenant_id, context_user, root)
    with bind_tenant_context(context):
        layout = StorageLayout.from_config(context)
        collection = args.collection or layout.cold_collection
        user_id = user_default
        db_path = args.db or str(store.graph_db_path())
    client = _client(args, layout)
    db_missing = bool(args.apply) and not Path(db_path).is_file()
    try:
        result = cold_scope_migration.migrate_collection(
            client,
            collection,
            tenant_id=args.tenant_id,
            default_user_id=user_id,
            apply=bool(args.apply) and not args.dry_run,
            limit=args.limit,
            cursor=args.cursor or None,
            db_path=db_path if Path(db_path).is_file() else None,
        )
    finally:
        client.close()
    payload = {
        "ok": True,
        "dry_run": not (bool(args.apply) and not args.dry_run),
        "collection": collection,
        "tenant_id": args.tenant_id,
        "default_user_id": user_id,
        "db_path": db_path,
        "db_missing": db_missing,
        **result,
    }
    print(json.dumps(payload, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
