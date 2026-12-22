"""Compatibility imports; the single Qdrant adapter is shared with Control/Worker."""

from platform_common.knowledge_index import QdrantVectorIndex, VectorPayload, vector_payload

__all__ = ["QdrantVectorIndex", "VectorPayload", "vector_payload"]
