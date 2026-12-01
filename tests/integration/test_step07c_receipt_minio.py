"""Receipt encryption against the ownership-labelled MinIO development fixture."""

from __future__ import annotations

from uuid import uuid4

import pytest
from agent_contracts.model_contracts import (
    ModelGenerationResponse,
    ModelResponseMessage,
    ModelUsage,
)
from agent_runtime.llm.response_receipt import EncryptedResponseStore, ReceiptIdentity
from agent_runtime.persistence.object_store import S3SigV4ObjectStore
from platform_common.runtime_keys import ScopedRuntimeKeyResolver

from tests.integration.test_run_admission_real_postgres import TEST_BUCKET, owned_minio_cluster


@pytest.mark.integration
@pytest.mark.anyio
async def test_scoped_encrypted_receipt_real_minio():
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
    response = ModelGenerationResponse(
        request_id=identity.request_id,
        requested_model="fixture",
        returned_model="fixture",
        finish_reason="stop",
        message=ModelResponseMessage(content="isolated fixture output"),
        usage=ModelUsage(input_tokens=1, output_tokens=1, usage_source="provider"),
    )
    keys = ScopedRuntimeKeyResolver(
        {
            (
                "agent-runtime",
                identity.tenant_id,
                identity.workspace_id,
                "runtime_execution",
                "fixture",
            ): bytes(range(32))
        }
    )
    with owned_minio_cluster() as fixture:
        objects = S3SigV4ObjectStore(
            endpoint=fixture["url"],
            access_key=fixture["app_user"],
            secret_key=fixture["app_secret"],
            bucket=TEST_BUCKET,
        )
        try:
            receipts = EncryptedResponseStore(
                store=objects, bucket=TEST_BUCKET, key_resolver=keys, primary_key_id="fixture"
            )
            staged = await receipts.stage(identity, response)
            assert await receipts.read(identity, staged) == response
            key = staged.ref.removeprefix(f"s3://{TEST_BUCKET}/")
            raw = await objects.get_verified_object(
                bucket=TEST_BUCKET,
                key=key,
                expected_sha256=staged.sha256,
                expected_size_bytes=staged.size_bytes,
                max_bytes=1_048_576,
            )
            assert b"isolated fixture output" not in raw
        finally:
            await objects.aclose()
            keys.close()
