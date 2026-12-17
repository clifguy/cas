-- Legacy table, column and index DDL (CAS-ADR-063).

CREATE TABLE IF NOT EXISTS documents (
    id text PRIMARY KEY,
    title text NOT NULL,
    source_type text NOT NULL,
    source_path text NOT NULL,
    lifecycle_status text NOT NULL DEFAULT 'active',
    version_label text,
    project text,
    tags jsonb,
    authority_scope text,
    doc_type text,
    source_content_hash text NOT NULL,
    stored_content_hash text,
    adapter_version text NOT NULL,
    created_by text NOT NULL,
    created_by_name text,
    created_at text NOT NULL,
    last_modified_by text NOT NULL,
    last_modified_by_name text,
    created_client text,
    created_agent jsonb,
    last_modified_client text,
    last_modified_agent jsonb,
    updated_at text NOT NULL,
    projected_at text,
    indexed_at text,
    source_modified_at text,
    document_date text,
    semantic_abstract text,
    pipeline_status text NOT NULL DEFAULT 'projection_complete',
    pipeline_error text,
    tier3_metadata jsonb,
    adapter_config jsonb,
    reprojection_skipped jsonb,
    passage_division_examined text,
    metadata_confirmed boolean NOT NULL DEFAULT false,
    is_chain_head boolean NOT NULL DEFAULT true,
    relocated_from jsonb,
    relocated_to jsonb,
    processing_coverage jsonb,
    media_properties jsonb,
    embedding_accounting jsonb,
    abstraction_state jsonb,
    processing_resume_stage text CHECK (processing_resume_stage IN ('indexing', 'abstraction')),
    version_token bigint NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS edges (
    id text PRIMARY KEY,
    source_id text NOT NULL,
    target_id text,
    edge_type text NOT NULL,
    resolution_policy text,
    source_valid_from_version text,
    target_valid_from_version text,
    valid_until_version text,
    retracted_edge_id text,
    created_at text NOT NULL,
    notes text,
    rationale text,
    rationale_kind text NOT NULL DEFAULT 'manual',
    synced_from_version text,
    synced_from_content_hash text,
    created_by text,
    created_by_name text,
    created_client text,
    created_agent jsonb,
    FOREIGN KEY (source_id) REFERENCES documents(id),
    FOREIGN KEY (target_id) REFERENCES documents(id)
);

CREATE TABLE IF NOT EXISTS staging_edges (
    id text PRIMARY KEY,
    source_id text NOT NULL,
    target_id text NOT NULL,
    edge_type text NOT NULL,
    inference_evidence text NOT NULL,
    confidence_tier integer NOT NULL DEFAULT 2,
    created_at text NOT NULL,
    FOREIGN KEY (source_id) REFERENCES documents(id),
    FOREIGN KEY (target_id) REFERENCES documents(id)
);

CREATE TABLE IF NOT EXISTS document_tags (
    document_id text NOT NULL,
    tag text NOT NULL,
    PRIMARY KEY (document_id, tag),
    FOREIGN KEY (document_id) REFERENCES documents(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS chunks (
    document_id text NOT NULL,
    heading_path text NOT NULL,
    indexed_structure text,
    content text NOT NULL,
    chunk_index integer NOT NULL,
    section_index integer,
    keyword_indexed boolean NOT NULL DEFAULT true,
    keyword_content text,
    embedding vector(768),
    doc_type text,
    lifecycle_status text,
    project text,
    tsv tsvector GENERATED ALWAYS AS (CASE WHEN keyword_indexed THEN setweight(to_tsvector('english', coalesce(indexed_structure, heading_path)), 'A') || setweight(to_tsvector('english', translate(coalesce(keyword_content, content), '<>', '  ')), 'D') ELSE ''::tsvector END) STORED
);

CREATE TABLE IF NOT EXISTS document_surface (
    document_id text NOT NULL,
    matchable text NOT NULL,
    orienting text NOT NULL,
    embedding vector(768),
    authored_embedding boolean NOT NULL DEFAULT false,
    doc_type text,
    lifecycle_status text,
    project text,
    tsv_match tsvector GENERATED ALWAYS AS (setweight(to_tsvector('english', translate(matchable, '<>', '  ')), 'A')) STORED,
    tsv_rank tsvector GENERATED ALWAYS AS (setweight(to_tsvector('english', translate(matchable, '<>', '  ')), 'A') || setweight(to_tsvector('english', translate(orienting, '<>', '  ')), 'D')) STORED
);

ALTER TABLE documents ADD COLUMN IF NOT EXISTS stored_content_hash text;

ALTER TABLE documents ADD COLUMN IF NOT EXISTS processing_coverage jsonb;

ALTER TABLE documents ADD COLUMN IF NOT EXISTS media_properties jsonb;

ALTER TABLE documents ADD COLUMN IF NOT EXISTS embedding_accounting jsonb;

ALTER TABLE documents ADD COLUMN IF NOT EXISTS abstraction_state jsonb;

ALTER TABLE chunks ADD COLUMN IF NOT EXISTS keyword_indexed boolean NOT NULL DEFAULT true;

ALTER TABLE document_surface ADD COLUMN IF NOT EXISTS authored_embedding boolean NOT NULL DEFAULT false;

ALTER TABLE documents ADD COLUMN IF NOT EXISTS processing_resume_stage text CHECK (processing_resume_stage IN ('indexing', 'abstraction'));

ALTER TABLE chunks ADD COLUMN IF NOT EXISTS indexed_structure text;

ALTER TABLE chunks ADD COLUMN IF NOT EXISTS section_index integer;

ALTER TABLE documents ADD COLUMN IF NOT EXISTS relocated_from jsonb;

ALTER TABLE documents ADD COLUMN IF NOT EXISTS relocated_to jsonb;

ALTER TABLE documents ADD COLUMN IF NOT EXISTS adapter_config jsonb;

ALTER TABLE documents ADD COLUMN IF NOT EXISTS reprojection_skipped jsonb;

ALTER TABLE documents ADD COLUMN IF NOT EXISTS passage_division_examined text;

ALTER TABLE chunks ADD COLUMN IF NOT EXISTS keyword_content text;

ALTER TABLE documents ADD COLUMN IF NOT EXISTS created_client text;

ALTER TABLE documents ADD COLUMN IF NOT EXISTS created_agent jsonb;

ALTER TABLE documents ADD COLUMN IF NOT EXISTS last_modified_client text;

ALTER TABLE documents ADD COLUMN IF NOT EXISTS last_modified_agent jsonb;

ALTER TABLE edges ADD COLUMN IF NOT EXISTS created_by text;

ALTER TABLE edges ADD COLUMN IF NOT EXISTS created_client text;

ALTER TABLE edges ADD COLUMN IF NOT EXISTS created_agent jsonb;

ALTER TABLE documents ADD COLUMN IF NOT EXISTS created_by_name text;

ALTER TABLE documents ADD COLUMN IF NOT EXISTS last_modified_by_name text;

ALTER TABLE edges ADD COLUMN IF NOT EXISTS created_by_name text;

ALTER TABLE documents ADD COLUMN IF NOT EXISTS version_token bigint NOT NULL DEFAULT 1;

CREATE INDEX IF NOT EXISTS idx_documents_source_path ON documents(source_path);

CREATE INDEX IF NOT EXISTS idx_documents_source_hash ON documents(source_content_hash);

CREATE INDEX IF NOT EXISTS idx_documents_stored_hash ON documents(stored_content_hash);

CREATE INDEX IF NOT EXISTS idx_documents_lifecycle ON documents(lifecycle_status);

CREATE INDEX IF NOT EXISTS idx_documents_pipeline ON documents(pipeline_status);

CREATE INDEX IF NOT EXISTS idx_documents_metadata_confirmed ON documents(metadata_confirmed);

CREATE INDEX IF NOT EXISTS idx_documents_doc_type ON documents(doc_type);

CREATE INDEX IF NOT EXISTS idx_documents_project ON documents(project);

CREATE INDEX IF NOT EXISTS idx_documents_doc_type_lifecycle ON documents(doc_type, lifecycle_status);

CREATE INDEX IF NOT EXISTS idx_edges_source_type ON edges(source_id, edge_type);

CREATE INDEX IF NOT EXISTS idx_edges_target_type ON edges(target_id, edge_type);

CREATE INDEX IF NOT EXISTS idx_edges_type ON edges(edge_type);

CREATE INDEX IF NOT EXISTS idx_edges_rationale_kind ON edges(rationale_kind);

CREATE INDEX IF NOT EXISTS idx_edges_synced_from_content_hash ON edges(synced_from_content_hash);

CREATE INDEX IF NOT EXISTS idx_staging_edges_source ON staging_edges(source_id);

CREATE INDEX IF NOT EXISTS idx_staging_edges_target ON staging_edges(target_id);

CREATE INDEX IF NOT EXISTS idx_tier3_ticket_id ON documents((tier3_metadata->>'ticket_id'));

CREATE INDEX IF NOT EXISTS idx_tier3_failure_id ON documents((tier3_metadata->>'failure_id'));

CREATE INDEX IF NOT EXISTS idx_tier3_tool_name ON documents((tier3_metadata->>'tool_name'));

CREATE INDEX IF NOT EXISTS idx_document_tags_tag ON document_tags(tag);

CREATE INDEX IF NOT EXISTS idx_document_tags_tag_doc ON document_tags(tag, document_id);

CREATE UNIQUE INDEX IF NOT EXISTS idx_edges_uniq_natural_key ON edges(source_id, target_id, edge_type);

CREATE UNIQUE INDEX IF NOT EXISTS idx_staging_edges_uniq_natural_key ON staging_edges(source_id, target_id, edge_type);

CREATE INDEX IF NOT EXISTS idx_chunks_document_id ON chunks(document_id);

CREATE INDEX IF NOT EXISTS idx_chunks_tsv_gin ON chunks USING GIN (tsv);

CREATE UNIQUE INDEX IF NOT EXISTS idx_document_surface_document_id ON document_surface(document_id);

CREATE INDEX IF NOT EXISTS idx_document_surface_tsv_match_gin ON document_surface USING GIN (tsv_match);

CREATE INDEX IF NOT EXISTS idx_document_surface_tsv_rank_gin ON document_surface USING GIN (tsv_rank);
