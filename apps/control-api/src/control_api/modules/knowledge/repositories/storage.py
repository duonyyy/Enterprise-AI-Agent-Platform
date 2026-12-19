"""Knowledge facade over the existing shared immutable S3 implementation."""

import hashlib

from platform_common.object_store import S3SigV4ObjectStore


class KnowledgeObjects:
    def __init__(self, store: S3SigV4ObjectStore) -> None:
        self.store = store

    async def put(self, key: str, data: bytes, content_type: str) -> None:
        await self.store.put_immutable_object(
            bucket=self.store.default_bucket,
            key=key,
            data=data,
            content_type=content_type,
            expected_sha256=hashlib.sha256(data).hexdigest(),
        )

    async def get(self, key: str, sha256: str, size: int) -> bytes:
        return await self.store.get_verified_object(
            bucket=self.store.default_bucket,
            key=key,
            expected_sha256=sha256,
            expected_size_bytes=size,
            max_bytes=size,
        )
