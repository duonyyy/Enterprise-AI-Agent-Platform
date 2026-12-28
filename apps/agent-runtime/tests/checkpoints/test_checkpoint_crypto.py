"""Unit tests for checkpoint encryption, serializer allowlist, and quota limits (G7-B05)."""

from __future__ import annotations

import hashlib
import os
import pickle
from dataclasses import replace
from uuid import UUID, uuid4

import pytest
from agent_runtime.persistence.checkpoint_crypto import (
    DEFAULT_KEY_ID,
    MAX_WRITE_CIPHERTEXT_BYTES,
    CheckpointCorruptError,
    CheckpointKeyring,
    CheckpointKeyUnavailableError,
    CheckpointLimitExceededError,
    CheckpointTamperError,
    build_checkpoint_aad,
    build_write_aad,
    decrypt_checkpoint_payload,
    decrypt_write_value,
    encrypt_checkpoint_payload,
    encrypt_write_value,
)
from agent_runtime.persistence.checkpoint_saver import PostgresCheckpointSaver
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from platform_common.execution import LeaseIdentity
from platform_common.runtime_keys import ScopedRuntimeKeyResolver

SAMPLE_KEY = b"01234567890123456789012345678901"
ALT_KEY = b"abcdefghijklmnopqrstuvwxyz012345"


def test_write_aad_cannot_alias_delimited_identities() -> None:
    scope = {
        "tenant_id": str(uuid4()),
        "workspace_id": str(uuid4()),
        "run_id": str(uuid4()),
        "idx": 0,
    }
    assert build_write_aad(
        **scope, checkpoint_id="cp;task_id=first", task_id="last"
    ) != build_write_aad(**scope, checkpoint_id="cp", task_id="first;task_id=last")


def test_checkpoint_keyring_requires_aes256_and_unique_reference() -> None:
    with pytest.raises(ValueError, match="32 bytes"):
        CheckpointKeyring(primary_key=b"short")
    with pytest.raises(ValueError, match="shadowed"):
        CheckpointKeyring(primary_key=SAMPLE_KEY, secondary_keys={DEFAULT_KEY_ID: ALT_KEY})


def test_scoped_runtime_key_resolution_and_rotation_do_not_use_credentials() -> None:
    lease = LeaseIdentity(
        tenant_id=str(uuid4()),
        workspace_id=str(uuid4()),
        run_id=str(uuid4()),
        job_id=str(uuid4()),
        leased_by="worker",
        attempt=1,
        lease_token=str(uuid4()),
    )
    scope = ("agent-runtime", UUID(lease.tenant_id), UUID(lease.workspace_id), "runtime_execution")
    resolver = ScopedRuntimeKeyResolver({(*scope, "v1"): SAMPLE_KEY, (*scope, "v2"): ALT_KEY})
    saver = PostgresCheckpointSaver(
        key_resolver=resolver, primary_key_id="v2", lease_identity=lease
    )
    assert saver._resolve_key() == ALT_KEY
    assert saver._resolve_key("v1") == SAMPLE_KEY
    assert repr(SAMPLE_KEY) not in repr(saver._resolve_keyring())
    with pytest.raises(CheckpointKeyUnavailableError):
        saver.bind_lease(replace(lease, workspace_id=str(uuid4())))._resolve_key("v1")
    resolver.close()
    with pytest.raises(CheckpointKeyUnavailableError):
        saver._resolve_key()


def test_checkpoint_payload_encryption_roundtrip() -> None:
    tenant_id = str(uuid4())
    workspace_id = str(uuid4())
    run_id = str(uuid4())
    checkpoint_id = "chk-step-1"

    payload = {
        "checkpoint": {
            "v": 1,
            "id": checkpoint_id,
            "ts": "2026-11-28T12:00:00Z",
            "channel_values": {
                "messages": [{"role": "user", "content": "hello"}],
                "status": "running",
            },
            "channel_versions": {"messages": 1, "status": 1},
            "versions_seen": {"node": {"messages": 1}},
            "updated_channels": ["messages"],
        },
        "metadata": {"source": "loop", "step": 1},
        "new_versions": {"messages": 1},
    }

    ct, key_id, sha256 = encrypt_checkpoint_payload(
        payload,
        SAMPLE_KEY,
        tenant_id=tenant_id,
        workspace_id=workspace_id,
        run_id=run_id,
        checkpoint_id=checkpoint_id,
    )

    assert key_id == DEFAULT_KEY_ID
    assert len(ct) > 0
    assert len(sha256) == 64

    decrypted = decrypt_checkpoint_payload(
        ct,
        SAMPLE_KEY,
        expected_sha256=sha256,
        tenant_id=tenant_id,
        workspace_id=workspace_id,
        run_id=run_id,
        checkpoint_id=checkpoint_id,
    )

    assert decrypted == payload


def test_write_value_encryption_roundtrip() -> None:
    tenant_id = str(uuid4())
    workspace_id = str(uuid4())
    run_id = str(uuid4())
    checkpoint_id = "chk-step-1"
    task_id = "task-gen"
    idx = 0
    value = {"result": "partial answer", "step": 1}

    ct, key_id, sha256 = encrypt_write_value(
        value,
        SAMPLE_KEY,
        tenant_id=tenant_id,
        workspace_id=workspace_id,
        run_id=run_id,
        checkpoint_id=checkpoint_id,
        task_id=task_id,
        idx=idx,
    )

    assert key_id == DEFAULT_KEY_ID

    decrypted = decrypt_write_value(
        ct,
        SAMPLE_KEY,
        expected_sha256=sha256,
        tenant_id=tenant_id,
        workspace_id=workspace_id,
        run_id=run_id,
        checkpoint_id=checkpoint_id,
        task_id=task_id,
        idx=idx,
    )

    assert decrypted == value


def test_tampered_ciphertext_fails_closed() -> None:
    tenant_id = str(uuid4())
    workspace_id = str(uuid4())
    run_id = str(uuid4())
    checkpoint_id = "chk-1"

    payload = {"data": "secure"}
    ct, _, sha256 = encrypt_checkpoint_payload(
        payload,
        SAMPLE_KEY,
        tenant_id=tenant_id,
        workspace_id=workspace_id,
        run_id=run_id,
        checkpoint_id=checkpoint_id,
    )

    # Flip a byte in the encrypted portion
    tampered = bytearray(ct)
    tampered[-1] ^= 0xFF

    with pytest.raises(CheckpointTamperError):
        decrypt_checkpoint_payload(
            bytes(tampered),
            SAMPLE_KEY,
            expected_sha256=sha256,
            tenant_id=tenant_id,
            workspace_id=workspace_id,
            run_id=run_id,
            checkpoint_id=checkpoint_id,
        )


def test_cross_scope_aad_mismatch_fails_closed() -> None:
    tenant_id = str(uuid4())
    workspace_id = str(uuid4())
    run_id = str(uuid4())
    checkpoint_id = "chk-1"

    ct, _, sha256 = encrypt_checkpoint_payload(
        {"x": 1},
        SAMPLE_KEY,
        tenant_id=tenant_id,
        workspace_id=workspace_id,
        run_id=run_id,
        checkpoint_id=checkpoint_id,
    )

    # Decrypt with different tenant_id
    different_tenant = str(uuid4())
    with pytest.raises(CheckpointTamperError):
        decrypt_checkpoint_payload(
            ct,
            SAMPLE_KEY,
            expected_sha256=sha256,
            tenant_id=different_tenant,
            workspace_id=workspace_id,
            run_id=run_id,
            checkpoint_id=checkpoint_id,
        )

    # Decrypt with different run_id
    different_run = str(uuid4())
    with pytest.raises(CheckpointTamperError):
        decrypt_checkpoint_payload(
            ct,
            SAMPLE_KEY,
            expected_sha256=sha256,
            tenant_id=tenant_id,
            workspace_id=workspace_id,
            run_id=different_run,
            checkpoint_id=checkpoint_id,
        )


def test_wrong_key_fails_closed() -> None:
    tenant_id = str(uuid4())
    workspace_id = str(uuid4())
    run_id = str(uuid4())
    checkpoint_id = "chk-1"

    ct, _, sha256 = encrypt_checkpoint_payload(
        {"x": 1},
        SAMPLE_KEY,
        tenant_id=tenant_id,
        workspace_id=workspace_id,
        run_id=run_id,
        checkpoint_id=checkpoint_id,
    )

    with pytest.raises(CheckpointTamperError):
        decrypt_checkpoint_payload(
            ct,
            ALT_KEY,
            expected_sha256=sha256,
            tenant_id=tenant_id,
            workspace_id=workspace_id,
            run_id=run_id,
            checkpoint_id=checkpoint_id,
        )


def test_hash_integrity_mismatch_fails_closed() -> None:
    tenant_id = str(uuid4())
    workspace_id = str(uuid4())
    run_id = str(uuid4())
    checkpoint_id = "chk-1"

    ct, _, _ = encrypt_checkpoint_payload(
        {"x": 1},
        SAMPLE_KEY,
        tenant_id=tenant_id,
        workspace_id=workspace_id,
        run_id=run_id,
        checkpoint_id=checkpoint_id,
    )

    wrong_sha256 = "0" * 64
    with pytest.raises(CheckpointCorruptError):
        decrypt_checkpoint_payload(
            ct,
            SAMPLE_KEY,
            expected_sha256=wrong_sha256,
            tenant_id=tenant_id,
            workspace_id=workspace_id,
            run_id=run_id,
            checkpoint_id=checkpoint_id,
        )


def test_keyring_resolution() -> None:
    keyring = CheckpointKeyring(
        primary_key=SAMPLE_KEY,
        primary_key_id="key-v1",
        secondary_keys={"key-v2": ALT_KEY},
    )

    assert keyring.resolve_key("key-v1") == SAMPLE_KEY
    assert keyring.resolve_key("key-v2") == ALT_KEY

    with pytest.raises(CheckpointKeyUnavailableError):
        keyring.resolve_key("key-unknown")


def test_oversized_write_rejected() -> None:
    tenant_id = str(uuid4())
    workspace_id = str(uuid4())
    run_id = str(uuid4())

    # Create value exceeding 1MiB
    oversized = "x" * (MAX_WRITE_CIPHERTEXT_BYTES + 100)

    with pytest.raises(CheckpointLimitExceededError):
        encrypt_write_value(
            oversized,
            SAMPLE_KEY,
            tenant_id=tenant_id,
            workspace_id=workspace_id,
            run_id=run_id,
            checkpoint_id="chk-1",
            task_id="task-1",
            idx=0,
        )


def test_oversized_snapshot_rejected() -> None:
    with pytest.raises(CheckpointLimitExceededError):
        encrypt_checkpoint_payload(
            {"data": "x" * (4 * 1024 * 1024)},
            SAMPLE_KEY,
            tenant_id=str(uuid4()),
            workspace_id=str(uuid4()),
            run_id=str(uuid4()),
            checkpoint_id="large",
        )


@pytest.mark.parametrize("value", [object(), float("nan"), {1: "nonstring key"}])
def test_unsupported_graph_values_are_rejected_before_encryption(value) -> None:
    with pytest.raises(TypeError, match="Unsupported checkpoint"):
        encrypt_checkpoint_payload(
            {"value": value},
            SAMPLE_KEY,
            tenant_id=str(uuid4()),
            workspace_id=str(uuid4()),
            run_id=str(uuid4()),
            checkpoint_id="unsupported",
        )


@pytest.mark.parametrize(
    "packed",
    [
        b"pickle\n" + pickle.dumps({"fixture": "never load pickle"}),
        b'json\n{"lc":2,"type":"constructor","id":["untrusted","module","Class"],"args":[]}',
    ],
)
def test_authenticated_envelope_still_rejects_disallowed_deserialization(packed) -> None:
    scope = {
        "tenant_id": str(uuid4()),
        "workspace_id": str(uuid4()),
        "run_id": str(uuid4()),
        "checkpoint_id": "serde-fixture",
    }
    nonce = os.urandom(12)
    ciphertext = nonce + AESGCM(SAMPLE_KEY).encrypt(nonce, packed, build_checkpoint_aad(**scope))
    with pytest.raises(CheckpointCorruptError):
        decrypt_checkpoint_payload(
            ciphertext, SAMPLE_KEY, expected_sha256=hashlib.sha256(packed).hexdigest(), **scope
        )
