CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE IF NOT EXISTS documents (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    repo_id TEXT NOT NULL,
    source_uri TEXT NOT NULL,
    source_type TEXT NOT NULL
        CHECK (source_type IN ('external', 'internal')),
    metadata JSONB NOT NULL,
    raw_uri TEXT NOT NULL,
    is_current BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS chunks (
    document_id TEXT NOT NULL REFERENCES documents(id),
    position INTEGER NOT NULL,
    content TEXT NOT NULL,
    input_hash TEXT NOT NULL,
    embedding_model TEXT NOT NULL,
    embedding VECTOR(768) NOT NULL,
    search_text TSVECTOR GENERATED ALWAYS AS (
        to_tsvector('english', content)
    ) STORED,
    PRIMARY KEY (document_id, position)
);

CREATE INDEX IF NOT EXISTS documents_scope_idx
ON documents (tenant_id, repo_id, source_type, is_current);

CREATE INDEX IF NOT EXISTS chunks_embedding_cache_idx
ON chunks (embedding_model, input_hash);

CREATE INDEX IF NOT EXISTS chunks_search_text_idx
ON chunks USING GIN (search_text);