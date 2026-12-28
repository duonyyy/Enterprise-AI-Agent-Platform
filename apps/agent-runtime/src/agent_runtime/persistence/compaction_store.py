"""Encrypted run-local compaction staging and fenced activation."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import datetime
from hashlib import sha256
from typing import Any
from uuid import UUID

from agent_contracts.compaction_spec import (
    ActivationReceipt,
    CompactionArtifactRef,
    CompactionCandidate,
    CompactionRequest,
    CompactionValidationError,
    ContextCompactionState,
)
from agent_contracts.manifest import canonicalize_json
from platform_common.compaction_envelope import CompactionEnvelope, CompactionScope
from platform_common.object_contracts import (
    RunDataAccessDeniedError,
    RunDataConflictError,
    RunDataIntegrityError,
    RunDataRetentionError,
    RunDataStorageUnavailableError,
)
from platform_common.object_store import S3SigV4ObjectStore
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncSession

from agent_runtime.application.execution.context_adapter import SYSTEM_POLICY
from agent_runtime.application.execution.knowledge_compaction_context import (
    POLICY_REVISION as KNOWLEDGE_POLICY_REVISION,
)
from agent_runtime.application.execution.knowledge_compaction_context import (
    SYSTEM_POLICY as KNOWLEDGE_SYSTEM_POLICY,
)
from agent_runtime.application.run_data import parse_scoped_object_ref
from agent_runtime.application.run_data_service import RunDataService
from agent_runtime.auth import ParentSessionVerifierProtocol
from agent_runtime.context.compaction_validation import validate_candidate
from agent_runtime.llm.ports import SecretResolverPort
from agent_runtime.persistence.checkpoint_crypto import MAX_SNAPSHOTS_PER_RUN
from agent_runtime.persistence.checkpoint_saver import (
    CheckpointConflictError,
    PostgresCheckpointSaver,
)
from agent_runtime.persistence.compaction_attempts import (
    AttemptIdentity,
    ReservationRecipe,
    ReservationUnknownError,
    read_state,
)
from agent_runtime.persistence.compaction_authority import (
    Validity,
    load_grant,
    load_run_prompts,
    lock_authority,
    lock_sources,
    message_refs,
    require_quiet_head,
    verify_parent,
    verify_run_input,
)
from agent_runtime.persistence.compaction_keys import compaction_envelope
from agent_runtime.persistence.execution_repository import LostLeaseError
from agent_runtime.persistence.knowledge_compaction_authority import KnowledgeCompactionAuthority
from agent_runtime.settings import RuntimeSettings


class ActivationUnknownError(Exception):
    """No authoritative receipt could be confirmed after losing the commit response."""


class _Artifact(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)
    expires_at: str
    candidate_digest: str = Field(repr=False)
    candidate: CompactionCandidate = Field(repr=False)


@dataclass(frozen=True, slots=True, repr=False)
class _Boundary:
    session: AsyncSession
    run: RowMapping
    payload: dict[str, Any]
    state: ContextCompactionState
    validity: Validity
    receipt: ActivationReceipt | None


def _key(scope: CompactionScope) -> str:
    return (
        f"tenant/{scope.tenant}/workspace/{scope.workspace}/run/{scope.run}/"
        f"compaction/{scope.request}"
    )


def _digest(candidate: CompactionCandidate) -> str:
    return sha256(canonicalize_json(candidate.model_dump(mode="json"))).hexdigest()


def _validate_handle(handle: CompactionArtifactRef, boundary: _Boundary) -> None:
    try:
        expires = datetime.fromisoformat(handle.expires_at)
    except ValueError:
        raise RunDataIntegrityError("Invalid artifact expiry") from None
    if (
        expires.tzinfo is None
        or not boundary.validity.checked_at < expires <= boundary.validity.expires_at
    ):
        raise RunDataRetentionError("Compaction artifact expired or authority shortened")
    if boundary.receipt and boundary.receipt.artifact != handle:
        raise RunDataConflictError("Conflicting activation receipt")


class CompactionStore:
    """Use one lease-bound saver. External reads always run outside its transaction."""

    def __init__(
        self,
        saver: PostgresCheckpointSaver,
        objects: S3SigV4ObjectStore,
        envelope: CompactionEnvelope,
        settings: RuntimeSettings,
        sessions: ParentSessionVerifierProtocol,
        knowledge: KnowledgeCompactionAuthority | None = None,
    ):
        lease = saver._lease_identity
        if not lease or not lease.run_id:
            raise LostLeaseError("Compaction requires a bound run")
        self._saver = saver
        self._lease = lease
        self._run = UUID(lease.run_id)
        self._objects = objects
        self._envelope = envelope
        self._settings = settings
        self._sessions = sessions
        self._knowledge = knowledge
        self._inputs = RunDataService(
            object_store=objects,
            bucket=objects.default_bucket,
            max_input_bytes=settings.run_data_max_input_bytes,
            default_retention_days=settings.run_data_default_retention_days,
        )

    @classmethod
    @asynccontextmanager
    async def provision(
        cls,
        saver: PostgresCheckpointSaver,
        objects: S3SigV4ObjectStore,
        settings: RuntimeSettings,
        sessions: ParentSessionVerifierProtocol,
        secrets: SecretResolverPort,
        *,
        primary: str,
        previous: tuple[str, ...] = (),
        knowledge: KnowledgeCompactionAuthority | None = None,
    ) -> AsyncIterator[CompactionStore]:
        """Open a lease-bound adapter with a trusted, operator-supplied key allowlist."""
        lease = saver._lease_identity
        if not lease or not lease.run_id:
            raise LostLeaseError("Compaction requires a bound run")
        if (
            objects.default_bucket != settings.s3_bucket
            or await objects.bucket_versioning() != "Enabled"
        ):
            raise RunDataStorageUnavailableError("Expected a versioned runtime bucket")
        with compaction_envelope(
            secrets,
            tenant_id=UUID(lease.tenant_id),
            workspace_id=UUID(lease.workspace_id),
            primary=primary,
            previous=previous,
        ) as envelope:
            yield cls(saver, objects, envelope, settings, sessions, knowledge)

    def _scope(self, request: CompactionRequest) -> CompactionScope:
        return CompactionScope(
            UUID(self._lease.tenant_id),
            UUID(self._lease.workspace_id),
            self._run,
            request.request_id,
        )

    def _ref(self, scope: CompactionScope) -> str:
        # CP-01 caps private refs at 160 characters. Always reconstruct the key server-side.
        identity = canonicalize_json([self._objects.default_bucket, _key(scope)])
        return "compaction:" + sha256(identity).hexdigest()

    @asynccontextmanager
    async def _authorized_session(
        self,
        request: CompactionRequest,
        *,
        message_sources: dict[UUID, tuple[str, str]] | None = None,
    ) -> AsyncIterator[tuple[AsyncSession, RowMapping, Validity, str]]:
        saver, lease = self._saver, self._lease
        proofs = None
        if request.context.policy_revision == KNOWLEDGE_POLICY_REVISION:
            if self._knowledge is None:
                raise CompactionValidationError("source_invalid")
            proofs = await self._knowledge.check(request, masked=message_sources is not None)
        await saver._recheck_authority()
        async with saver._checkpoint_session(lease) as session:
            grant = await load_grant(session, lease, self._settings)
        live = await verify_parent(grant, self._sessions)
        async with saver._write_lock, saver._checkpoint_session(lease) as session:
            await session.execute(text("SET LOCAL lock_timeout = '1s'"))
            await session.execute(text("SET LOCAL statement_timeout = '2s'"))
            authority = await lock_authority(session, request, live)
            refs = (
                message_refs(request, self._objects.default_bucket)
                if message_sources is None
                else message_sources
            )
            run = await saver._lock_run(session, lease)
            validity = await lock_sources(
                session, request, run, live, refs, authority, self._inputs
            )
            if proofs is not None:
                assert self._knowledge is not None
                bound_bases = authority.spec.get("knowledgeRefs")
                if not isinstance(bound_bases, list) or any(
                    str(proof.item.source.base_id) not in bound_bases for proof in proofs
                ):
                    raise CompactionValidationError("source_invalid")
                await self._knowledge.lock(session, proofs)
                validity = replace(
                    validity, expires_at=self._knowledge.expiry(proofs, validity.expires_at)
                )
                if validity.checked_at >= validity.expires_at:
                    raise RunDataRetentionError("Knowledge annotation expired")
            yield session, run, validity, authority.revision

    @asynccontextmanager
    async def _boundary(self, request: CompactionRequest) -> AsyncIterator[_Boundary]:
        identity = AttemptIdentity.from_request(request)
        saver, lease = self._saver, self._lease
        async with self._authorized_session(request) as (session, run, validity, revision):
            if request.authority_revision != revision:
                raise RunDataAccessDeniedError("Authority revision changed")
            head = run["active_checkpoint_id"]
            if not head:
                raise CheckpointConflictError("Missing active checkpoint")
            snapshot = await saver._read_snapshot(session, lease, head, run["checkpoint_revision"])
            if snapshot is None:
                raise CheckpointConflictError("Missing checkpoint")
            payload = snapshot[1]
            state = read_state(payload["checkpoint"]["channel_values"])
            receipt = next(
                (r for r in state.activation_receipts if r.request_id == request.request_id), None
            )
            expected = request.expected_head
            if receipt:
                # A later ordinary snapshot carries the ledger, not the original planner input.
                original = await saver._read_snapshot(session, lease, expected.checkpoint_ref, None)
                if (
                    not original
                    or original[1].get("reservation_digest") != identity.pinned_digest
                    or identity.receipt not in state.attempt_receipts
                ):
                    raise CheckpointConflictError("Conflicting original request")
            elif (
                head != expected.checkpoint_ref
                or state.context_revision != expected.context_revision
                or not state.attempt_receipts
                or state.attempt_receipts[-1] != identity.receipt
                or payload.get("reservation_digest") != identity.pinned_digest
            ):
                raise CheckpointConflictError("Missing or stale reservation")
            if not receipt:
                await require_quiet_head(session, lease, head)
            yield _Boundary(session, run, payload, state, validity, receipt)

    async def reserve_attempt(self, request: CompactionRequest) -> CompactionRequest:
        """Pin the live authority revision server-side before reserving an attempt."""
        request = CompactionRequest.model_validate_json(request.model_dump_json())
        async with self._authorized_session(request) as (session, run, source, checked_revision):
            await require_quiet_head(session, self._lease, run["active_checkpoint_id"])
        await self._verify_objects(request, source)
        pinned = None
        try:
            async with self._authorized_session(request) as (session, run, validity, revision):
                if revision != checked_revision or source.run_input != validity.run_input:
                    raise RunDataAccessDeniedError("Source authority changed during reservation")
                prepared = request.model_copy(update={"authority_revision": revision})
                identity = AttemptIdentity.from_request(prepared)
                await require_quiet_head(session, self._lease, run["active_checkpoint_id"])
                pinned = await self._saver._reserve_locked(
                    session,
                    self._lease,
                    prepared,
                    identity,
                    resolve_only=False,
                    locked_run=run,
                    expires_at=validity.expires_at,
                    message_sources=message_refs(prepared, self._objects.default_bucket),
                )
            return pinned
        except Exception:
            if pinned is None:
                raise
        try:
            async with self._boundary(pinned):
                return pinned
        except Exception:  # noqa: BLE001 - unconfirmed commit
            raise ReservationUnknownError("Reservation commit unknown") from None

    async def recover_reservation(self) -> CompactionRequest:
        """Rebuild an in-flight request from the canonical head without reserving again."""
        head, _, payload = await self._load_recovery_head()
        recipe = self._recipe(payload)
        if recipe is None:
            raise CheckpointConflictError("Current head lacks a recoverable reservation")
        return await self._restore_request(recipe, head, head, pending=True)

    async def recover_active(self) -> tuple[CompactionRequest, CompactionCandidate] | None:
        """Return the current artifact and its reauthorized request for a compatible reader."""
        head, parent, payload = await self._load_recovery_head()
        state = read_state(payload["checkpoint"]["channel_values"])
        if state.active_artifact is None:
            return None
        if (
            not state.activation_receipts
            or state.activation_receipts[-1].artifact != state.active_artifact
            or state.activation_receipts[-1].context_revision != state.context_revision
        ):
            raise CheckpointConflictError("Active compaction receipt is missing or inconsistent")
        receipt = state.activation_receipts[-1]
        reservation_head, recipe = await self._find_active_recipe(parent, receipt.request_id)
        request = await self._restore_request(recipe, reservation_head, head, pending=False)
        return request, await self.read(request, receipt.artifact, require_active=True)

    async def _find_active_recipe(
        self, parent: str | None, request_id: UUID
    ) -> tuple[str, ReservationRecipe]:
        saver, lease = self._saver, self._lease
        # Ordinary graph checkpoints carry the receipt; the original recipe
        # stays on the immutable reservation snapshot. Follow canonical parents.
        async with saver._checkpoint_session(lease) as session:
            for _ in range(MAX_SNAPSHOTS_PER_RUN):
                if parent is None:
                    break
                reservation_head = parent
                snapshot = await saver._read_snapshot(session, lease, reservation_head, None)
                if snapshot is None:
                    break
                parent, payload = snapshot
                recipe = self._recipe(payload)
                if recipe and recipe.request.request_id == request_id:
                    return reservation_head, recipe
        raise CheckpointConflictError("Missing original compaction reservation")

    @staticmethod
    def _recipe(payload: dict[str, Any]) -> ReservationRecipe | None:
        if "reservation_recipe_v1" not in payload:
            return None
        return ReservationRecipe.model_validate_json(
            canonicalize_json(payload["reservation_recipe_v1"])
        )

    async def _load_recovery_head(self) -> tuple[str, str | None, dict[str, Any]]:
        saver, lease = self._saver, self._lease
        await saver._recheck_authority()
        async with saver._checkpoint_session(lease) as session:
            run = await saver._lock_run(session, lease)
            head = run["active_checkpoint_id"]
            if not head:
                raise CheckpointConflictError("Missing compaction head")
            snapshot = await saver._read_snapshot(session, lease, head, run["checkpoint_revision"])
            if snapshot is None:
                raise CheckpointConflictError("Missing compaction snapshot")
            parent, payload = snapshot
            return str(head), parent, payload

    async def _restore_request(
        self, recipe: ReservationRecipe, reservation_head: str, head: str, *, pending: bool
    ) -> CompactionRequest:
        lease = self._lease
        masked = recipe.request
        async with self._authorized_session(masked, message_sources=recipe.messages) as (
            session,
            run,
            validity,
            revision,
        ):
            if run["active_checkpoint_id"] != head:
                raise CheckpointConflictError("Reservation head changed")
            if masked.authority_revision != revision:
                raise RunDataAccessDeniedError("Authority revision changed")
            if pending:
                await require_quiet_head(session, lease, head)

        instruction, task, input_revision = await load_run_prompts(self._inputs, validity)
        input_ref = f"run:{self._run}:input"
        if not any(
            segment.source_ref == input_ref and segment.source_revision == input_revision
            for segment in masked.context.segments
        ):
            raise CompactionValidationError("source_invalid")
        contents = {
            "runtime-policy:r1c-text": SYSTEM_POLICY,
            masked.context.agent_version_ref: instruction,
            input_ref: task,
        }
        if masked.context.policy_revision == KNOWLEDGE_POLICY_REVISION:
            if self._knowledge is None:
                raise CompactionValidationError("source_invalid")
            contents["runtime-policy:document-qa"] = KNOWLEDGE_SYSTEM_POLICY
            contents.update(await self._knowledge.contents())
        for message_id, (_, ref) in recipe.messages.items():
            raw = await self._load_message(ref)
            content = json.loads(raw)
            if not isinstance(content, str) or canonicalize_json(content) != raw:
                raise RunDataIntegrityError("Invalid compaction message body")
            contents[f"message:{message_id}"] = content
        request = recipe.restore(contents, reservation_head)
        if message_refs(request, self._objects.default_bucket) != recipe.messages:
            raise RunDataIntegrityError("Compaction source references changed")
        async with self._boundary(request) as checked:
            if checked.validity.run_input != validity.run_input:
                raise RunDataAccessDeniedError("Run input authority changed during recovery")
            return request

    async def _load_message(self, ref: str) -> bytes:
        bucket = self._objects.default_bucket
        source = parse_scoped_object_ref(
            ref,
            expected_bucket=bucket,
            expected_tenant_id=self._lease.tenant_id,
            expected_workspace_id=self._lease.workspace_id,
            expected_run_id=str(self._run),
        )
        return await self._objects.get_verified_object(
            bucket=bucket,
            key=source.key,
            expected_sha256=source.expected_sha256,
            expected_size_bytes=source.expected_size_bytes,
            max_bytes=source.expected_size_bytes,
        )

    async def _verify_objects(self, request: CompactionRequest, validity: Validity) -> None:
        # The surrounding DB guards verify the same immutable message pointers.
        # All HTTP reads are between transactions.
        bucket = self._objects.default_bucket
        await verify_run_input(request, self._inputs, validity)
        for _, ref in message_refs(request, bucket).values():
            await self._load_message(ref)

    async def _fetch(
        self, request: CompactionRequest, version: str, validity: Validity
    ) -> tuple[CompactionArtifactRef, CompactionCandidate]:
        scope = self._scope(request)
        data = await self._objects.get_verified_object(
            bucket=self._objects.default_bucket,
            key=_key(scope),
            version_id=version,
            max_bytes=request.policy.candidate_max_bytes + 1024,
        )
        raw = self._envelope.open(scope, data)
        await self._verify_objects(request, validity)
        try:
            body = _Artifact.model_validate_json(raw)
            if (
                canonicalize_json(body.model_dump(mode="json")) != raw
                or _digest(body.candidate) != body.candidate_digest
                or datetime.fromisoformat(body.expires_at).tzinfo is None
                or not 1 <= len(version) <= 160
            ):
                raise ValueError
            validate_candidate(request, body.candidate)
        except ValueError:
            raise RunDataIntegrityError("Invalid compaction artifact") from None
        handle = CompactionArtifactRef(
            object_ref=self._ref(scope),
            object_version=version,
            candidate_digest=body.candidate_digest,
            expires_at=body.expires_at,
        )
        return handle, body.candidate

    async def materialize(
        self, request: CompactionRequest, candidate: CompactionCandidate
    ) -> CompactionArtifactRef:
        request = CompactionRequest.model_validate_json(request.model_dump_json())
        candidate = CompactionCandidate.model_validate_json(candidate.model_dump_json())
        validate_candidate(request, candidate)
        digest = _digest(candidate)
        async with self._boundary(request) as boundary:
            expires = boundary.validity.expires_at
            prior = boundary.receipt
        if prior:
            if prior.candidate_digest != digest:
                raise RunDataConflictError("Candidate differs from receipt")
            await self.read(request, prior.artifact)
            return prior.artifact
        scope = self._scope(request)
        await self._verify_objects(request, boundary.validity)
        body = _Artifact(
            expires_at=expires.isoformat(), candidate_digest=digest, candidate=candidate
        )
        data = self._envelope.seal(scope, canonicalize_json(body.model_dump(mode="json")))
        key = _key(scope)
        try:
            version = await self._objects.create_versioned_object(
                key=key, data=data, expected_sha256=sha256(data).hexdigest()
            )
        except (RunDataConflictError, RunDataStorageUnavailableError):
            if await self._objects.bucket_versioning() != "Enabled":
                raise
            recovered = await self._objects.current_object_version(key=key)
            if not recovered:
                raise
            version = recovered
        handle, _ = await self._fetch(request, version, boundary.validity)
        if handle.candidate_digest != digest:
            raise RunDataConflictError("Different candidate for the same request")
        async with self._boundary(request) as checked:
            _validate_handle(handle, checked)
        return handle

    async def read(
        self,
        request: CompactionRequest,
        handle: CompactionArtifactRef,
        *,
        require_active: bool = False,
    ) -> CompactionCandidate:
        request = CompactionRequest.model_validate_json(request.model_dump_json())
        if handle.object_ref != self._ref(self._scope(request)):
            raise RunDataAccessDeniedError("Artifact scope mismatch")
        async with self._boundary(request) as before:
            _validate_handle(handle, before)
            if require_active and before.state.active_artifact != handle:
                raise CheckpointConflictError("Active compaction changed")
        actual, candidate = await self._fetch(request, handle.object_version, before.validity)
        if actual != handle:
            raise RunDataIntegrityError("Artifact handle mismatch")
        async with self._boundary(request) as after:
            _validate_handle(actual, after)
            if require_active and after.state.active_artifact != actual:
                raise CheckpointConflictError("Active compaction changed")
        return candidate

    async def resolve(self, request: CompactionRequest) -> ActivationReceipt | None:
        request = CompactionRequest.model_validate_json(request.model_dump_json())
        async with self._boundary(request) as boundary:
            if boundary.receipt:
                _validate_handle(boundary.receipt.artifact, boundary)
            return boundary.receipt

    async def activate(
        self, request: CompactionRequest, handle: CompactionArtifactRef
    ) -> ActivationReceipt:
        request = CompactionRequest.model_validate_json(request.model_dump_json())
        await self.read(request, handle)
        result = None
        try:
            async with self._boundary(request) as b:
                _validate_handle(handle, b)
                if b.receipt:
                    return b.receipt
                if b.state.activation_count >= request.policy.max_activations_per_run:
                    raise CompactionValidationError("activation_limit")
                revision = b.state.context_revision + 1
                receipt = ActivationReceipt(
                    request_id=request.request_id,
                    candidate_digest=handle.candidate_digest,
                    context_revision=revision,
                    artifact=handle,
                )
                updated = b.state.model_copy(
                    update={
                        "context_revision": revision,
                        "active_artifact": handle,
                        "activation_count": b.state.activation_count + 1,
                        "activation_receipts": [*b.state.activation_receipts, receipt],
                    }
                )
                checked = ContextCompactionState.model_validate_json(updated.model_dump_json())
                await self._saver._write_context(
                    b.session,
                    self._lease,
                    b.run,
                    b.payload,
                    checked,
                    expires_at=datetime.fromisoformat(handle.expires_at),
                )
                result = receipt
            return result
        except Exception:
            if result is None:
                raise
        try:
            confirmed = await self.resolve(request)
        except Exception:  # noqa: BLE001 - no definitive outcome after lost commit ACK
            raise ActivationUnknownError("Activation commit unknown") from None
        if confirmed != result:
            raise ActivationUnknownError("Activation commit unknown")
        return confirmed
