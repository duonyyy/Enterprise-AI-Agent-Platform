"""CP-03 version transport against owned MinIO, using only synthetic opaque bytes."""

from hashlib import sha256
from uuid import uuid4

import httpx
import pytest
from platform_common.object_contracts import (
    RunDataConflictError,
    RunDataIntegrityError,
    RunDataNotFoundError,
    RunDataStorageUnavailableError,
)
from platform_common.object_store import S3SigV4ObjectStore

from tests.integration.runtime.execution.test_admission import (
    TEST_BUCKET,
    docker,
    owned_minio_cluster,
)


@pytest.mark.integration
@pytest.mark.anyio
async def test_versioned_conditional_create_ack_recovery_and_exact_read_real_minio() -> None:
    key = f"tenant/{uuid4()}/workspace/{uuid4()}/run/{uuid4()}/compaction/{uuid4()}"
    original = b"synthetic opaque bytes"
    original_digest = sha256(original).hexdigest()
    newer = b"newer synthetic bytes"
    newer_digest = sha256(newer).hexdigest()
    lose_next_put_ack = False
    put_statuses: list[int] = []

    async def record_response(response: httpx.Response) -> None:
        nonlocal lose_next_put_ack
        if response.request.method == "PUT":
            put_statuses.append(response.status_code)
            if lose_next_put_ack and response.status_code == 200:
                lose_next_put_ack = False
                raise httpx.ReadTimeout("Synthetic lost PUT response", request=response.request)

    with owned_minio_cluster() as fixture:
        async with httpx.AsyncClient(
            timeout=10,
            trust_env=False,
            event_hooks={"response": [record_response]},
        ) as client:
            store = S3SigV4ObjectStore(
                endpoint=fixture["url"],
                access_key=fixture["app_user"],
                secret_key=fixture["app_secret"],
                bucket=TEST_BUCKET,
                client=client,
            )
            assert await store.bucket_versioning() == "Unversioned"
            with pytest.raises(RunDataStorageUnavailableError, match="enabled bucket versioning"):
                await store.create_versioned_object(
                    key=key,
                    data=original,
                    expected_sha256=original_digest,
                )
            assert put_statuses == []
            assert await store.current_object_version(key=key) is None
            docker(
                "exec", fixture["container_id"], "mc", "version", "enable", f"fixture/{TEST_BUCKET}"
            )
            assert await store.bucket_versioning() == "Enabled"

            version = await store.create_versioned_object(
                key=key,
                data=original,
                expected_sha256=original_digest,
            )
            assert await store.current_object_version(key=key) == version
            for value, digest in ((original, original_digest), (newer, newer_digest)):
                with pytest.raises(RunDataConflictError):
                    await store.create_versioned_object(key=key, data=value, expected_sha256=digest)
                assert await store.current_object_version(key=key) == version

            second_key = key.rsplit("/", 1)[0] + f"/{uuid4()}"
            lose_next_put_ack = True
            with pytest.raises(
                RunDataStorageUnavailableError, match="Object storage request failed"
            ):
                await store.create_versioned_object(
                    key=second_key,
                    data=original,
                    expected_sha256=original_digest,
                )
            assert not lose_next_put_ack
            recovered_version = await store.current_object_version(key=second_key)
            assert recovered_version is not None
            assert (
                await store.get_verified_object(
                    bucket=TEST_BUCKET,
                    key=second_key,
                    version_id=recovered_version,
                    expected_sha256=original_digest,
                    expected_size_bytes=len(original),
                    max_bytes=len(original),
                )
                == original
            )
            assert len(put_statuses) == 4

            # Emulate a later write by a separately privileged operator in the
            # disposable fixture. The exact-version reader must still return v1.
            privileged_store = S3SigV4ObjectStore(
                endpoint=fixture["url"],
                access_key=fixture["root_user"],
                secret_key=fixture["root_secret"],
                bucket=TEST_BUCKET,
                client=client,
            )
            put = await privileged_store._request("PUT", TEST_BUCKET, key, payload=newer)
            assert put.status_code == 200
            latest = await store.current_object_version(key=key)
            assert latest is not None and latest != version
            assert (
                await store.get_verified_object(
                    bucket=TEST_BUCKET,
                    key=key,
                    version_id=version,
                    expected_sha256=original_digest,
                    max_bytes=len(original),
                )
                == original
            )
            with pytest.raises(RunDataIntegrityError, match="SHA-256 mismatch"):
                await store.get_verified_object(
                    bucket=TEST_BUCKET,
                    key=key,
                    version_id=latest,
                    expected_sha256=original_digest,
                )
            with pytest.raises(RunDataNotFoundError):
                await store.get_verified_object(
                    bucket=TEST_BUCKET,
                    key=key,
                    version_id=recovered_version,
                )
