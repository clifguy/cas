"""The vector indexes earlier releases built, for tests that need one present.

No release that ranks by exact distance creates them, so a test standing in for
a vault an earlier release provisioned, or one that needs an index-served plan
as its control, builds them here.
"""

from __future__ import annotations

from typing import Final

# Index name -> the statement the earlier bootstrap ran for it.
LEGACY_VECTOR_INDEXES: Final[dict[str, str]] = {
    "idx_chunks_embedding_hnsw": (
        "CREATE INDEX IF NOT EXISTS idx_chunks_embedding_hnsw "
        "ON chunks USING hnsw (embedding vector_cosine_ops)"
    ),
    "idx_document_surface_embedding_hnsw": (
        "CREATE INDEX IF NOT EXISTS idx_document_surface_embedding_hnsw "
        "ON document_surface USING hnsw (embedding vector_cosine_ops)"
    ),
}
