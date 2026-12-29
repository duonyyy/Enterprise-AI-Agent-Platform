"""Explicitly scoped intent reader for the 10-B isolated test profile."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, SecretStr

from platform_common.approval_intent import PURPOSE, ApprovalIntentReader
from platform_common.ingest_sessions import RedisIngestSessionAuthority
from platform_common.object_store import S3SigV4ObjectStore
from platform_common.runtime_keys import ScopedRuntimeKeyResolver


class ApprovalTestReaderSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tenant_id: UUID
    workspace_id: UUID
    key_id: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    intent_key_hex: SecretStr
    endpoint: SecretStr
    bucket: str
    access_key: SecretStr
    secret_key: SecretStr


@asynccontextmanager
async def approval_test_reader(
    config: ApprovalTestReaderSettings,
    *,
    environment: str,
    service: str,
    redis_url: str,
) -> AsyncIterator[tuple[ApprovalIntentReader, RedisIngestSessionAuthority]]:
    endpoint = config.endpoint.get_secret_value()
    if environment != "test" or any(
        urlsplit(value).hostname not in {"127.0.0.1", "::1", "localhost"}
        for value in (endpoint, redis_url)
    ):
        raise ValueError("Approval reader requires an isolated loopback test fixture")
    scope = (service, config.tenant_id, config.workspace_id, PURPOSE, config.key_id)
    try:
        keys = ScopedRuntimeKeyResolver({
            scope: bytes.fromhex(config.intent_key_hex.get_secret_value())
        })
    except ValueError:
        raise ValueError("Invalid scoped approval intent key") from None
    store = S3SigV4ObjectStore(
        endpoint=endpoint,
        bucket=config.bucket,
        access_key=config.access_key.get_secret_value(),
        secret_key=config.secret_key.get_secret_value(),
    )
    parents = RedisIngestSessionAuthority(redis_url)
    try:
        yield ApprovalIntentReader(store, keys, service), parents
    finally:
        keys.close()
        try:
            await parents.aclose()
        finally:
            await store.aclose()
