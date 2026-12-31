"""Local reference adapter registry for the P0 storage ports."""

from __future__ import annotations

from typing import Callable, TypedDict, cast

from agent_gateway.core.tenant import TenantContext
from agent_gateway.services.storage.backend_ports import (
    register_backend_ports as register_backend_ports,
)
from agent_gateway.services.storage.document import LocalDocumentStore
from agent_gateway.services.storage.local_ports import register_local_ports
from agent_gateway.core.storage_ports import (
    BlobStore,
    DocumentStore,
    Embedder,
    GraphStore,
    MemoryStore,
    Outbox,
    Policy,
    ProjectGraphStore,
    QualityStore,
    Reranker,
    SchedulerLease,
    UsageStore,
    VectorIndex,
)


class StoragePorts(TypedDict, total=False):
    MemoryStore: MemoryStore
    VectorIndex: VectorIndex
    GraphStore: GraphStore
    DocumentStore: DocumentStore
    BlobStore: BlobStore
    Outbox: Outbox
    SchedulerLease: SchedulerLease
    Embedder: Embedder
    Reranker: Reranker
    Policy: Policy
    UsageStore: UsageStore
    QualityStore: QualityStore
    ProjectGraphStore: ProjectGraphStore


PortFactory = Callable[[TenantContext | None], object]
PORT_FACTORIES: dict[str, PortFactory] = {
    "DocumentStore": lambda context: LocalDocumentStore(context),
}


def register_port(name: str, factory: PortFactory) -> None:
    PORT_FACTORIES[name] = factory


def create_local_storage(context: TenantContext | None = None) -> StoragePorts:
    ports: dict[str, object] = {}
    for name, factory in PORT_FACTORIES.items():
        ports[name] = factory(context)
    return cast(StoragePorts, ports)


register_local_ports()
