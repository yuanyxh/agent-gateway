-- Enterprise storage schema (PostgreSQL 16 + pgvector 0.8).
-- Every table is keyed by tenant_id and scope_id; RLS binds both to the session.
CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE IF NOT EXISTS gateway_schema_migrations (
    version INTEGER PRIMARY KEY,
    applied_at TIMESTAMPTZ NOT NULL
);
INSERT INTO gateway_schema_migrations (version, applied_at) VALUES (1, '2027-01-01T00:00:00+00:00') ON CONFLICT (version) DO NOTHING;

CREATE TABLE IF NOT EXISTS gateway_memory_records (
    tenant_id TEXT NOT NULL,
    scope_id TEXT NOT NULL,
    user_id TEXT NOT NULL DEFAULT '',
    id TEXT NOT NULL,
    kind TEXT NOT NULL,
    layer TEXT NOT NULL,
    status TEXT NOT NULL,
    version INTEGER NOT NULL,
    content TEXT NOT NULL,
    provenance TEXT NOT NULL DEFAULT '{}',
    evidence TEXT NOT NULL DEFAULT '[]',
    importance INTEGER NOT NULL DEFAULT 0,
    dimensions TEXT NOT NULL DEFAULT '{}',
    updated_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (tenant_id, scope_id, id)
);
CREATE INDEX IF NOT EXISTS gateway_memory_records_scope ON gateway_memory_records (tenant_id, scope_id);
ALTER TABLE gateway_memory_records ENABLE ROW LEVEL SECURITY;
ALTER TABLE gateway_memory_records FORCE ROW LEVEL SECURITY;
CREATE POLICY gateway_memory_records_scope ON gateway_memory_records USING (current_setting('app.admin', true) = 'true' OR (tenant_id = current_setting('app.tenant_id', true) AND scope_id = current_setting('app.scope_id', true)));

CREATE TABLE IF NOT EXISTS gateway_outbox (
    tenant_id TEXT NOT NULL,
    scope_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    event TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (tenant_id, scope_id, idempotency_key)
);
CREATE INDEX IF NOT EXISTS gateway_outbox_scope ON gateway_outbox (tenant_id, scope_id, created_at);
ALTER TABLE gateway_outbox ENABLE ROW LEVEL SECURITY;
ALTER TABLE gateway_outbox FORCE ROW LEVEL SECURITY;
CREATE POLICY gateway_outbox_scope ON gateway_outbox USING (current_setting('app.admin', true) = 'true' OR (tenant_id = current_setting('app.tenant_id', true) AND scope_id = current_setting('app.scope_id', true)));

CREATE TABLE IF NOT EXISTS gateway_leases (
    tenant_id TEXT NOT NULL,
    scope_id TEXT NOT NULL,
    lease_id TEXT NOT NULL,
    owner TEXT NOT NULL,
    lease_until DOUBLE PRECISION NOT NULL,
    heartbeat_at DOUBLE PRECISION NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 1,
    version INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (tenant_id, scope_id, lease_id)
);
ALTER TABLE gateway_leases ENABLE ROW LEVEL SECURITY;
ALTER TABLE gateway_leases FORCE ROW LEVEL SECURITY;
CREATE POLICY gateway_leases_scope ON gateway_leases USING (current_setting('app.admin', true) = 'true' OR (tenant_id = current_setting('app.tenant_id', true) AND scope_id = current_setting('app.scope_id', true)));

CREATE TABLE IF NOT EXISTS gateway_vectors (
    tenant_id TEXT NOT NULL,
    scope_id TEXT NOT NULL,
    id TEXT NOT NULL,
    embedding VECTOR NOT NULL,
    payload TEXT NOT NULL DEFAULT '{}',
    updated_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (tenant_id, scope_id, id)
);
-- HNSW requires fixed dimensions; unbounded vectors use exact cosine scan.
DO $$
BEGIN
    IF (SELECT atttypmod FROM pg_attribute
        WHERE attrelid = 'gateway_vectors'::regclass AND attname = 'embedding') > 0 THEN
        EXECUTE 'CREATE INDEX IF NOT EXISTS gateway_vectors_hnsw ON gateway_vectors USING hnsw (embedding vector_cosine_ops)';
    END IF;
END $$;
ALTER TABLE gateway_vectors ENABLE ROW LEVEL SECURITY;
ALTER TABLE gateway_vectors FORCE ROW LEVEL SECURITY;
CREATE POLICY gateway_vectors_scope ON gateway_vectors USING (current_setting('app.admin', true) = 'true' OR (tenant_id = current_setting('app.tenant_id', true) AND scope_id = current_setting('app.scope_id', true)));

CREATE TABLE IF NOT EXISTS gateway_graph_edges (
    tenant_id TEXT NOT NULL,
    scope_id TEXT NOT NULL,
    edge_id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source TEXT NOT NULL,
    target TEXT NOT NULL,
    relation TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL
);
CREATE INDEX IF NOT EXISTS gateway_graph_edges_scope ON gateway_graph_edges (tenant_id, scope_id);
ALTER TABLE gateway_graph_edges ENABLE ROW LEVEL SECURITY;
ALTER TABLE gateway_graph_edges FORCE ROW LEVEL SECURITY;
CREATE POLICY gateway_graph_edges_scope ON gateway_graph_edges USING (current_setting('app.admin', true) = 'true' OR (tenant_id = current_setting('app.tenant_id', true) AND scope_id = current_setting('app.scope_id', true)));

CREATE TABLE IF NOT EXISTS gateway_documents (
    tenant_id TEXT NOT NULL,
    scope_id TEXT NOT NULL,
    path TEXT NOT NULL,
    content TEXT NOT NULL,
    version INTEGER NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (tenant_id, scope_id, path)
);
ALTER TABLE gateway_documents ENABLE ROW LEVEL SECURITY;
ALTER TABLE gateway_documents FORCE ROW LEVEL SECURITY;
CREATE POLICY gateway_documents_scope ON gateway_documents USING (current_setting('app.admin', true) = 'true' OR (tenant_id = current_setting('app.tenant_id', true) AND scope_id = current_setting('app.scope_id', true)));

CREATE TABLE IF NOT EXISTS gateway_blobs (
    tenant_id TEXT NOT NULL,
    scope_id TEXT NOT NULL,
    key TEXT NOT NULL,
    bucket TEXT NOT NULL,
    size_bytes INTEGER NOT NULL,
    sha256 TEXT NOT NULL,
    content_type TEXT NOT NULL DEFAULT 'application/octet-stream',
    updated_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (tenant_id, scope_id, key)
);
ALTER TABLE gateway_blobs ENABLE ROW LEVEL SECURITY;
ALTER TABLE gateway_blobs FORCE ROW LEVEL SECURITY;
CREATE POLICY gateway_blobs_scope ON gateway_blobs USING (current_setting('app.admin', true) = 'true' OR (tenant_id = current_setting('app.tenant_id', true) AND scope_id = current_setting('app.scope_id', true)));

CREATE TABLE IF NOT EXISTS gateway_usage_events (
    tenant_id TEXT NOT NULL,
    scope_id TEXT NOT NULL,
    event_id TEXT NOT NULL,
    payload TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (tenant_id, scope_id, event_id)
);
ALTER TABLE gateway_usage_events ENABLE ROW LEVEL SECURITY;
ALTER TABLE gateway_usage_events FORCE ROW LEVEL SECURITY;
CREATE POLICY gateway_usage_events_scope ON gateway_usage_events USING (current_setting('app.admin', true) = 'true' OR (tenant_id = current_setting('app.tenant_id', true) AND scope_id = current_setting('app.scope_id', true)));

CREATE TABLE IF NOT EXISTS gateway_quality_records (
    tenant_id TEXT NOT NULL,
    scope_id TEXT NOT NULL,
    record_id TEXT NOT NULL,
    payload TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (tenant_id, scope_id, record_id)
);
ALTER TABLE gateway_quality_records ENABLE ROW LEVEL SECURITY;
ALTER TABLE gateway_quality_records FORCE ROW LEVEL SECURITY;
CREATE POLICY gateway_quality_records_scope ON gateway_quality_records USING (current_setting('app.admin', true) = 'true' OR (tenant_id = current_setting('app.tenant_id', true) AND scope_id = current_setting('app.scope_id', true)));

CREATE TABLE IF NOT EXISTS gateway_project_graph (
    tenant_id TEXT NOT NULL,
    scope_id TEXT NOT NULL,
    node_id TEXT NOT NULL,
    payload TEXT NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (tenant_id, scope_id, node_id)
);
ALTER TABLE gateway_project_graph ENABLE ROW LEVEL SECURITY;
ALTER TABLE gateway_project_graph FORCE ROW LEVEL SECURITY;
CREATE POLICY gateway_project_graph_scope ON gateway_project_graph USING (current_setting('app.admin', true) = 'true' OR (tenant_id = current_setting('app.tenant_id', true) AND scope_id = current_setting('app.scope_id', true)));

CREATE TABLE IF NOT EXISTS gateway_policy_docs (
    tenant_id TEXT NOT NULL,
    scope_id TEXT NOT NULL,
    policy_id TEXT NOT NULL,
    payload TEXT NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (tenant_id, scope_id, policy_id)
);
ALTER TABLE gateway_policy_docs ENABLE ROW LEVEL SECURITY;
ALTER TABLE gateway_policy_docs FORCE ROW LEVEL SECURITY;
CREATE POLICY gateway_policy_docs_scope ON gateway_policy_docs USING (current_setting('app.admin', true) = 'true' OR (tenant_id = current_setting('app.tenant_id', true) AND scope_id = current_setting('app.scope_id', true)));
