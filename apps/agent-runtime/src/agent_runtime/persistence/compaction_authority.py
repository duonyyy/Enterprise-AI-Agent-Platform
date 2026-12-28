"""DB-backed source and access checks at the run checkpoint boundary."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from typing import Any
from uuid import UUID

from agent_contracts.compaction_spec import CompactionRequest, CompactionValidationError
from agent_contracts.manifest import canonicalize_json
from platform_common.execution import LeaseIdentity
from platform_common.object_contracts import RunDataAccessDeniedError, RunDataRetentionError
from sqlalchemy import text
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncSession

from agent_runtime.application.execution.context_adapter import POLICY_REVISION, SYSTEM_POLICY
from agent_runtime.application.execution.grant import (
    ExecutionGrant,
    decrypt_execution_grant,
    normalize_encryption_key,
)
from agent_runtime.application.execution.knowledge_compaction_context import (
    POLICY_REVISION as KNOWLEDGE_POLICY_REVISION,
)
from agent_runtime.application.execution.knowledge_compaction_context import (
    SYSTEM_POLICY as KNOWLEDGE_SYSTEM_POLICY,
)
from agent_runtime.application.run_data import RunArtifactKind, build_scoped_object_ref
from agent_runtime.application.run_data_service import AuthorizedRunRef, RunDataService
from agent_runtime.auth import (
    ParentSessionVerifierProtocol,
    RuntimePrincipal,
    has_effective_runtime_scope,
)
from agent_runtime.engines.langgraph.context import (
    compose_prompts,
    validate_fixed_plan_spec,
    validate_inputs,
)
from agent_runtime.persistence.run_admission_repository import RunAdmissionRepository
from agent_runtime.settings import RuntimeSettings


@dataclass(frozen=True, slots=True, repr=False)
class LiveGrant:
    grant: ExecutionGrant
    digest: str
    expires_at: datetime


@dataclass(frozen=True, slots=True, repr=False)
class Authority:
    revision: str
    principal: RuntimePrincipal
    spec: dict[str, Any]


@dataclass(frozen=True, slots=True, repr=False)
class Validity:
    checked_at: datetime
    expires_at: datetime
    run_input: AuthorizedRunRef
    spec: dict[str, Any]


async def load_grant(
    session: AsyncSession, lease: LeaseIdentity, settings: RuntimeSettings
) -> ExecutionGrant:
    row = (
        await session.execute(
            text("""
        SELECT execution_authority_ciphertext, execution_authority_key_id
        FROM runtime.runs WHERE tenant_id=:t AND workspace_id=:w AND id=:r AND status='running'
        AND 3 = (
            SELECT count(*) FROM pg_catalog.pg_policy p
            JOIN pg_catalog.pg_class c ON c.oid=p.polrelid
            WHERE c.relnamespace='runtime'::regnamespace
              AND (c.relname, p.polname) IN (
                  ('graph_checkpoints','checkpoint_run_scope'),
                  ('graph_checkpoint_writes','checkpoint_write_run_scope'),
                  ('checkpoint_refs','checkpoint_ref_run_scope'))
              AND NOT p.polpermissive AND p.polcmd='*' AND c.relforcerowsecurity
              AND pg_catalog.row_security_active(c.oid)
              AND 'platform_app'::regrole::oid = ANY(p.polroles)
              AND pg_catalog.pg_has_role(current_user, 'platform_app', 'USAGE')
        )
    """),
            {"t": lease.tenant_id, "w": lease.workspace_id, "r": lease.run_id},
        )
    ).one_or_none()
    if (
        not lease.run_id
        or not row
        or not row.execution_authority_ciphertext
        or row.execution_authority_key_id != settings.run_execution_key_id
    ):
        raise RunDataAccessDeniedError("Missing execution authority")
    return decrypt_execution_grant(
        bytes(row.execution_authority_ciphertext),
        normalize_encryption_key(settings.run_execution_key),
        tenant_id=lease.tenant_id,
        workspace_id=lease.workspace_id,
        run_id=lease.run_id,
    )


async def verify_parent(
    grant: ExecutionGrant, verifier: ParentSessionVerifierProtocol
) -> LiveGrant:
    # External session check immediately before taking database locks.
    status, data = await asyncio.to_thread(
        verifier.verify_parent_session, session_id=grant.parent_session_id, user_id=grant.user_id
    )
    if (
        status != "OK"
        or not isinstance(data, dict)
        or data["rotation_version"] != grant.parent_rotation_version
    ):
        raise RunDataAccessDeniedError("Parent session unavailable")
    expires = min(
        datetime.fromisoformat(grant.authority_expires_at),
        datetime.fromtimestamp(min(data["absolute_expires_at"], data["idle_expires_at"]), UTC),
    )
    return LiveGrant(grant, sha256(canonicalize_json(grant.to_dict())).hexdigest(), expires)


async def lock_authority(
    session: AsyncSession, request: CompactionRequest, live: LiveGrant
) -> Authority:
    grant = live.grant
    ctx = request.context
    if (
        str(ctx.scope.tenant_id),
        str(ctx.scope.workspace_id),
        ctx.run_ref,
        str(ctx.scope.user_id),
    ) != (grant.tenant_id, grant.workspace_id, grant.run_id, grant.user_id):
        raise RunDataAccessDeniedError("Compaction scope mismatch")
    principal = RuntimePrincipal(
        subject=grant.subject,
        user_id=grant.user_id,
        tenant_id=grant.tenant_id,
        workspace_id=grant.workspace_id,
        roles=(),
        scopes=frozenset(grant.original_scopes),
        session_id=grant.parent_session_id,
    )
    repo = RunAdmissionRepository()
    role = await repo.verify_active_workspace_membership(
        session,
        tenant_id=grant.tenant_id,
        workspace_id=grant.workspace_id,
        user_id=grant.user_id,
        for_share=True,
    )
    member = (
        await session.execute(
            text("""
        SELECT id, role, joined_at FROM iam.memberships
        WHERE tenant_id=:t AND workspace_id=:w AND user_id=:u AND status='active' FOR SHARE
    """),
            {"t": grant.tenant_id, "w": grant.workspace_id, "u": grant.user_id},
        )
    ).one_or_none()
    if (
        not member
        or member.role != role
        or not has_effective_runtime_scope(role, principal, "run:start")
    ):
        raise RunDataAccessDeniedError("Execution authority changed")
    version = await repo.validate_pinned_agent_version(
        session,
        tenant_id=grant.tenant_id,
        workspace_id=grant.workspace_id,
        agent_version_id=ctx.agent_version_ref,
        actor_user_id=grant.user_id,
        caller_role=role,
        for_share=True,
    )
    revision = sha256(
        canonicalize_json([live.digest, str(member.id), role, member.joined_at.isoformat()])
    ).hexdigest()
    return Authority(revision, principal, version.frozen_spec)


def message_refs(request: CompactionRequest, bucket: str) -> dict[UUID, tuple[str, str]]:
    """Identify pinned R1-C inputs and immutable run-local message bodies."""
    ctx = request.context
    if ctx.policy_revision not in (POLICY_REVISION, KNOWLEDGE_POLICY_REVISION):
        raise CompactionValidationError("source_invalid")
    expected: dict[UUID, tuple[str, str]] = {}
    policies = instructions = inputs = 0
    for segment in ctx.segments:
        if segment.kind == "system_policy":
            policies += 1
            if (
                segment.source_ref,
                segment.source_revision,
                segment.content,
                segment.retention,
            ) != (
                "runtime-policy:document-qa"
                if ctx.policy_revision == KNOWLEDGE_POLICY_REVISION
                else "runtime-policy:r1c-text",
                ctx.policy_revision,
                KNOWLEDGE_SYSTEM_POLICY
                if ctx.policy_revision == KNOWLEDGE_POLICY_REVISION
                else SYSTEM_POLICY,
                "mandatory",
            ):
                raise CompactionValidationError("source_invalid")
            continue
        if segment.kind == "agent_instruction":
            instructions += 1
            if (segment.source_ref, segment.source_revision, segment.retention) != (
                ctx.agent_version_ref,
                ctx.agent_version_ref,
                "mandatory",
            ):
                raise CompactionValidationError("source_invalid")
            continue
        if segment.kind == "user_message" and segment.source_ref == f"run:{ctx.run_ref}:input":
            inputs += 1
            if segment.retention != "mandatory":
                raise CompactionValidationError("source_invalid")
            continue
        if segment.kind not in ("user_message", "assistant_message"):
            if (
                ctx.policy_revision == KNOWLEDGE_POLICY_REVISION
                and segment.kind == "retrieved_data"
            ):
                continue
            raise CompactionValidationError("source_invalid")
        try:
            message_id = UUID(segment.source_ref.removeprefix("message:"))
        except ValueError:
            raise CompactionValidationError("source_invalid") from None
        body = canonicalize_json(segment.content)
        digest = sha256(body).hexdigest()
        if (
            message_id in expected
            or segment.source_ref != f"message:{message_id}"
            or segment.source_revision != digest
        ):
            raise CompactionValidationError("source_invalid")
        ref, _ = build_scoped_object_ref(
            bucket=bucket,
            tenant_id=str(ctx.scope.tenant_id),
            workspace_id=str(ctx.scope.workspace_id),
            run_id=ctx.run_ref,
            kind=RunArtifactKind.MESSAGE,
            sha256=digest,
            size_bytes=len(body),
        )
        expected[message_id] = (segment.kind.removesuffix("_message"), ref)
    if (policies, instructions, inputs) != (1, 1, 1):
        raise CompactionValidationError("source_invalid")
    return expected


async def lock_sources(
    session: AsyncSession,
    request: CompactionRequest,
    run: RowMapping,
    live: LiveGrant,
    expected: dict[UUID, tuple[str, str]],
    authority: Authority,
    inputs: RunDataService,
) -> Validity:
    grant = live.grant
    if (
        str(run["initiated_by"]) != grant.user_id
        or str(run["agent_version_id"]) != request.context.agent_version_ref
        or not run["authority_expires_at"]
    ):
        raise RunDataAccessDeniedError("Run identity changed")
    params = {"t": grant.tenant_id, "w": grant.workspace_id, "r": grant.run_id}
    validate_fixed_plan_spec(
        authority.spec,
        knowledge_enabled=request.context.policy_revision == KNOWLEDGE_POLICY_REVISION,
    )
    authorized = await inputs.authorize_run_input_read(
        session, principal=authority.principal, run_id=grant.run_id
    )
    ref = authorized.parsed_ref
    pin = (
        await session.execute(
            text("""
        SELECT r.input_ref, r.input_sha256, r.input_size_bytes, j.payload_ref
        FROM runtime.runs r JOIN runtime.jobs j
        ON (j.tenant_id,j.workspace_id,j.run_id)=(r.tenant_id,r.workspace_id,r.id)
        WHERE r.tenant_id=:t AND r.workspace_id=:w AND r.id=:r AND j.job_type='run'
    """),
            params,
        )
    ).one()
    if ref.kind != RunArtifactKind.INPUT or tuple(pin) != (
        ref.ref,
        ref.expected_sha256,
        ref.expected_size_bytes,
        ref.ref,
    ):
        raise CompactionValidationError("source_invalid")
    policy = (
        await session.execute(
            text("""
        SELECT data_class,retention_days FROM governance.retention_policies
        WHERE tenant_id=:t AND workspace_id=:w AND data_class IN ('context_compaction','run_content')
        ORDER BY data_class FOR SHARE
    """),
            params,
        )
    ).all()
    if not any(row.data_class == "context_compaction" for row in policy):
        raise RunDataRetentionError("Explicit compaction retention policy required")
    if (
        run["conversation_id"] is not None
        and not (
            await session.execute(
                text("""
        SELECT 1 FROM runtime.conversations WHERE tenant_id=:t AND workspace_id=:w
            AND id=:conversation AND status='active' AND external_subject=:creator FOR SHARE
    """),
                {**params, "conversation": run["conversation_id"], "creator": grant.user_id},
            )
        ).scalar_one_or_none()
    ):
        raise CompactionValidationError("source_invalid")
    rows = (
        await session.execute(
            text("""
        SELECT m.id, m.role, m.body_ref, m.created_at FROM runtime.messages m
        WHERE m.tenant_id=:t AND m.workspace_id=:w AND m.run_id=:r
          AND m.conversation_id=:conversation
          AND m.id = ANY(CAST(:ids AS uuid[]))
        ORDER BY m.id FOR SHARE OF m
    """),
            {**params, "conversation": run["conversation_id"], "ids": list(expected)},
        )
    ).all()
    if {row.id: (row.role, row.body_ref) for row in rows} != expected:
        raise CompactionValidationError("source_invalid")
    expires = min(
        min([run["created_at"], *(row.created_at for row in rows)])
        + timedelta(days=min(row.retention_days for row in policy)),
        datetime.fromisoformat(request.source_valid_until.upper()),
        run["authority_expires_at"],
        live.expires_at,
    )
    now = (await session.execute(text("SELECT clock_timestamp()"))).scalar_one()
    if now >= expires:
        raise RunDataRetentionError("Compaction no longer usable")
    return Validity(now, expires, authorized, authority.spec)


async def load_run_prompts(service: RunDataService, validity: Validity) -> tuple[str, str, str]:
    source = validity.run_input
    manifest = await service.load_authorized_manifest(source)
    inputs = manifest.get("inputs")
    if (
        manifest.get("kind") != "run_input"
        or manifest.get("attachments") != []
        or manifest.get("agentVersionId") != source.run.agent_version_id
        or manifest.get("conversationId") != source.run.conversation_id
        or not isinstance(inputs, dict)
    ):
        raise CompactionValidationError("source_invalid")
    instruction, task = compose_prompts(validity.spec, inputs)
    return instruction, task, sha256(validate_inputs(inputs)).hexdigest()


async def verify_run_input(
    request: CompactionRequest, service: RunDataService, validity: Validity
) -> None:
    segment = next(
        s
        for s in request.context.segments
        if s.source_ref == f"run:{validity.run_input.run.id}:input"
    )
    instruction, task, input_revision = await load_run_prompts(service, validity)
    if (
        instruction
        != next(s.content for s in request.context.segments if s.kind == "agent_instruction")
        or segment.source_revision != input_revision
        or segment.content != task
    ):
        raise CompactionValidationError("source_invalid")


async def require_quiet_head(session: AsyncSession, lease: LeaseIdentity, head: str) -> None:
    busy = (
        await session.execute(
            text("""
        SELECT EXISTS (SELECT 1 FROM runtime.graph_checkpoint_writes
            WHERE tenant_id=:t AND workspace_id=:w AND run_id=:r AND checkpoint_id=:head)
        OR EXISTS (SELECT 1 FROM runtime.tool_operations
            WHERE tenant_id=:t AND workspace_id=:w AND run_id=:r AND status IN ('reserved','executing','unknown'))
        OR EXISTS (SELECT 1 FROM ops.model_reservations
            WHERE tenant_id=:t AND workspace_id=:w AND run_id=:r AND status IN ('reserved','dispatched','unknown'))
        OR EXISTS (SELECT 1 FROM runtime.approval_requests
            WHERE tenant_id=:t AND workspace_id=:w AND run_id=:r AND status='pending')
    """),
            {"t": lease.tenant_id, "w": lease.workspace_id, "r": lease.run_id, "head": head},
        )
    ).scalar_one()
    if busy:
        raise CompactionValidationError("unsafe_boundary")
