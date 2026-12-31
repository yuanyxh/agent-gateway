"""Outbox intent helpers shared by memory write paths."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, cast

from agent_gateway.core.log_utils import setup_logging
from agent_gateway.core.tenant import TenantContext
from agent_gateway.services.memory import projection
from agent_gateway.services.storage import create_local_storage
from agent_gateway.services.storage.backend_ports import BackendOutbox

logger = setup_logging("server")


@dataclass(frozen=True)
class WriteIntent:
    store: BackendOutbox
    job_id: int
    generation: int
    layer: str
    source_id: str


def sync_store(context: TenantContext | None) -> BackendOutbox:
    ctx = context if context is not None else TenantContext.default_local()
    port = cast(BackendOutbox, create_local_storage(ctx).get("Outbox"))
    return port.backend_sync_store(ctx)


def begin(
    context: TenantContext | None,
    layer: str,
    source_id: str,
    operation: str,
    *,
    payload: dict[str, Any] | None = None,
    generation: int | None = None,
    store: BackendOutbox | None = None,
) -> WriteIntent:
    if store is not None:
        sync = store
    else:
        ctx = context if context is not None else TenantContext.default_local()
        sync = cast(
            BackendOutbox, create_local_storage(ctx).get("Outbox")
        ).backend_sync_store(ctx)
    gen = projection.next_generation() if generation is None else int(generation)
    digest = projection.payload_digest(layer, payload) if payload is not None else ""
    job_id = sync.enqueue_intent(layer, source_id, operation, gen, digest)
    return WriteIntent(
        store=sync,
        job_id=job_id,
        generation=gen,
        layer=layer,
        source_id=source_id,
    )


def ack(intent: WriteIntent) -> bool:
    try:
        return intent.store.ack(intent.job_id, respect_lease=True)
    except Exception as e:  # noqa: BLE001 - lease expiry retries the projection
        logger.warning(
            f"[projection] intent ack failed for {intent.layer}:{intent.source_id}: {e}"
        )
        return False


def fail(intent: WriteIntent, error: object) -> bool:
    logger.warning(
        f"[projection] intent {intent.job_id} {intent.layer}:{intent.source_id} "
        f"deferred: {error}"
    )
    try:
        return intent.store.fail(intent.job_id, str(error), respect_lease=True)
    except Exception as e:  # noqa: BLE001 - lease expiry retries the projection
        logger.warning(
            f"[projection] intent fail record failed for "
            f"{intent.layer}:{intent.source_id}: {e}"
        )
        return False


def projection_failed(intent: WriteIntent, error: object) -> str:
    fail(intent, error)
    return f"projection deferred: {error}"
