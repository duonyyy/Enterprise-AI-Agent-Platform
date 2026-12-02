"""
Knowledge utilities and scoped E5/Qdrant retrieval adapters.
"""

from typing import TYPE_CHECKING

from .citation_verifier import CitationVerifier, InvalidCitationError
from .embeddings import E5EmbeddingModel, EmbeddingUnavailable
from .hybrid_retriever import HybridRetriever
from .ingestion_quarantine import (
    IngestionBatchResult,
    IngestionDataContractGate,
    QuarantineCode,
    QuarantineRecord,
    ValidatedDocument,
)
from .qdrant_index import QdrantVectorIndex
from .retrieval_types import (
    KnowledgeAuthorization,
    KnowledgeChunk,
    RetrievalHit,
    RetrievalScope,
    RetrievalUnavailable,
)

if TYPE_CHECKING:
    from .delta_audit_ledger import DeltaAuditLedger
    from .feast_store import FeastDualStore


def __getattr__(name: str) -> object:
    """Retain explicit lab imports without loading them on retrieval startup."""
    if name == "DeltaAuditLedger":
        from .delta_audit_ledger import DeltaAuditLedger

        return DeltaAuditLedger
    if name == "FeastDualStore":
        from .feast_store import FeastDualStore

        return FeastDualStore
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))


__all__ = [
    "CitationVerifier",
    "DeltaAuditLedger",
    "E5EmbeddingModel",
    "EmbeddingUnavailable",
    "FeastDualStore",
    "HybridRetriever",
    "IngestionBatchResult",
    "IngestionDataContractGate",
    "InvalidCitationError",
    "KnowledgeAuthorization",
    "KnowledgeChunk",
    "QdrantVectorIndex",
    "QuarantineCode",
    "QuarantineRecord",
    "RetrievalHit",
    "RetrievalScope",
    "RetrievalUnavailable",
    "ValidatedDocument",
]
