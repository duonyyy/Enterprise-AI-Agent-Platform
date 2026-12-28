"""Security properties of the receipt encryption adapter (no live S3 claims)."""

from __future__ import annotations

from dataclasses import replace
from uuid import uuid4

import pytest
from agent_contracts.model_contracts import (
    ModelGenerationResponse,
    ModelResponseMessage,
    ModelUsage,
)
from agent_runtime.application.run_data import StoredObjectReceipt
from agent_runtime.llm.response_receipt import (
    EncryptedResponseStore,
    ReceiptIdentity,
    ReceiptIntegrityError,
)
from platform_common.runtime_keys import ScopedRuntimeKeyResolver


class MemoryObjects:
    def __init__(self):
        self.data = {}

    async def put_immutable_object(self, *, bucket, key, data, expected_sha256, content_type):
        self.data[(bucket, key)] = data
        return StoredObjectReceipt(
            ref=f"s3://{bucket}/{key}",
            bucket=bucket,
            key=key,
            sha256=expected_sha256,
            size_bytes=len(data),
            content_type=content_type,
        )

    async def get_verified_object(self, *, bucket, key, **kwargs):
        return self.data[(bucket, key)]

    async def head_object(self, **kwargs):
        raise NotImplementedError

    async def delete_object(self, **kwargs):
        raise NotImplementedError

    async def aclose(self):
        pass


def make_receipt():
    identity = ReceiptIdentity(
        tenant_id=uuid4(),
        workspace_id=uuid4(),
        run_id=uuid4(),
        job_id=uuid4(),
        request_id=uuid4(),
        request_sha256="a" * 64,
        reservation_id=uuid4(),
        attempt_id=uuid4(),
    )
    objects = MemoryObjects()
    resolver = ScopedRuntimeKeyResolver(
        {
            (
                "agent-runtime",
                identity.tenant_id,
                identity.workspace_id,
                "runtime_execution",
                "test-key",
            ): bytes(range(32))
        }
    )
    store = EncryptedResponseStore(
        store=objects, bucket="fixture-bucket", key_resolver=resolver, primary_key_id="test-key"
    )
    response = ModelGenerationResponse(
        request_id=identity.request_id,
        requested_model="fixture",
        returned_model="fixture",
        finish_reason="stop",
        message=ModelResponseMessage(content="private fixture text"),
        usage=ModelUsage(usage_source="unknown"),
    )
    return identity, objects, store, response


@pytest.mark.anyio
async def test_receipt_roundtrip_preserves_unknown_without_plaintext():
    identity, objects, store, response = make_receipt()
    staged = await store.stage(identity, response)
    assert await store.read(identity, staged) == response
    assert b"private fixture text" not in next(iter(objects.data.values()))
    assert response.usage.input_tokens is None


@pytest.mark.anyio
async def test_tamper_and_cross_scope_fail_closed():
    identity, objects, store, response = make_receipt()
    staged = await store.stage(identity, response)
    with pytest.raises(ReceiptIntegrityError):
        await store.read(replace(identity, run_id=uuid4()), staged)
    key = next(iter(objects.data))
    payload = objects.data[key]
    objects.data[key] = payload[:-1] + bytes([payload[-1] ^ 1])
    with pytest.raises(ReceiptIntegrityError):
        await store.read(identity, staged)


@pytest.mark.anyio
async def test_response_request_id_cannot_be_swapped():
    identity, _, store, response = make_receipt()
    with pytest.raises(ValueError, match="identities differ"):
        await store.stage(identity, response.model_copy(update={"request_id": uuid4()}))


@pytest.mark.anyio
async def test_rotated_primary_can_read_old_receipt_only_with_old_scoped_key():
    identity, objects, old_store, response = make_receipt()
    staged = await old_store.stage(identity, response)
    scope = ("agent-runtime", identity.tenant_id, identity.workspace_id, "runtime_execution")
    with_old = ScopedRuntimeKeyResolver(
        {(*scope, "test-key"): bytes(range(32)), (*scope, "new-key"): bytes(reversed(range(32)))}
    )
    current = EncryptedResponseStore(
        store=objects, bucket="fixture-bucket", key_resolver=with_old, primary_key_id="new-key"
    )
    assert await current.read(identity, staged) == response
    with_old.close()
    missing_old = ScopedRuntimeKeyResolver({(*scope, "new-key"): bytes(reversed(range(32)))})
    current = EncryptedResponseStore(
        store=objects, bucket="fixture-bucket", key_resolver=missing_old, primary_key_id="new-key"
    )
    with pytest.raises(LookupError):
        await current.read(identity, staged)
    missing_old.close()


@pytest.mark.anyio
async def test_oversized_response_is_not_uploaded():
    identity, objects, store, response = make_receipt()
    response = response.model_copy(
        update={"message": ModelResponseMessage(content="x" * 1_048_576)}
    )
    with pytest.raises(ReceiptIntegrityError, match="size limit"):
        await store.stage(identity, response)
    assert objects.data == {}
