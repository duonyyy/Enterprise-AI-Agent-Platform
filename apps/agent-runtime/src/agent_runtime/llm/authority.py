"""Trusted runtime identity and server-provisioned model routing; no public inference API."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from agent_contracts.model_contracts import ModelProfile
from platform_common.execution import LeaseIdentity
from platform_common.rls import set_rls_context
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from agent_runtime.auth import (
    RuntimePrincipal,
    RuntimeStreamAuthError,
    revalidate_runtime_authorization,
)
from agent_runtime.llm.errors import ModelPolicyDeniedError, ModelUnavailableError


@dataclass(frozen=True)
class ModelBinding:
    """Provisioned by the maintainer, never constructed from a model request."""

    profile: ModelProfile
    endpoint_url: str | None = None


PrincipalCheck = Callable[[RuntimePrincipal], Awaitable[RuntimePrincipal]]


@dataclass(frozen=True, slots=True)
class IngestModelScope:
    """Trusted host injection; not a request DTO and never made from a run token."""

    lease: LeaseIdentity
    user_id: UUID
    revalidate: Callable[[], Awaitable[object]]


@dataclass(frozen=True, slots=True)
class QueryModelScope:
    """Control-owned current session and publication snapshot recheck."""

    tenant_id: UUID
    workspace_id: UUID
    user_id: UUID
    base_id: UUID
    model_config_id: UUID
    revalidate: Callable[[], Awaitable[None]]
    request_id: UUID | None = None
    run_id: UUID | None = None
    job_id: UUID | None = None


async def check_runtime_principal(principal: RuntimePrincipal) -> RuntimePrincipal:
    return await revalidate_runtime_authorization(principal, required_scope="run:start")


class ModelAuthority:
    def profile_for_measurement(self, model_config_id: UUID) -> ModelProfile:
        """Read a provisioned profile for context sizing; conveys no dispatch permission."""
        binding = self._bindings.get(model_config_id)
        if binding is None:
            raise ModelUnavailableError("Model profile unavailable")
        return binding.profile.model_copy(deep=True)

    def __init__(
        self,
        bindings: Mapping[UUID, ModelBinding],
        *,
        principal_check: PrincipalCheck = check_runtime_principal,
    ) -> None:
        self._bindings = {
            key: ModelBinding(value.profile.model_copy(deep=True), value.endpoint_url)
            for key, value in bindings.items()
        }
        self._principal_check = principal_check

    async def authorize_query(self, session: AsyncSession, scope: QueryModelScope) -> ModelBinding:
        await scope.revalidate()
        await set_rls_context(
            session,
            tenant_id=str(scope.tenant_id),
            workspace_id=str(scope.workspace_id),
            user_id=str(scope.user_id),
        )
        binding = self._bindings.get(scope.model_config_id)
        if (
            binding is None
            or binding.endpoint_url is not None
            or binding.profile.provider != "local"
        ):
            raise ModelUnavailableError("Local query model is not provisioned")
        active = await session.scalar(
            text("""
            SELECT id FROM catalog.model_configs WHERE tenant_id=:tenant AND workspace_id=:workspace
            AND id=:model AND status='active' AND provider='local' AND provider_model_id=:name
            AND secret_ref IS NULL FOR SHARE"""),
            {
                "tenant": scope.tenant_id,
                "workspace": scope.workspace_id,
                "model": scope.model_config_id,
                "name": binding.profile.model_id,
            },
        )
        if active is None:
            raise ModelUnavailableError("Local query model is unavailable")
        return ModelBinding(binding.profile.model_copy(deep=True))

    async def authorize_ingest(
        self, session: AsyncSession, scope: IngestModelScope, model_config_id: UUID
    ) -> ModelBinding:
        """D1: grant/session checks stay with the ingest owner, run checks stay unchanged."""
        lease = scope.lease
        if lease.run_id is not None:
            raise ModelPolicyDeniedError("Ingestion cannot use a run association")
        await scope.revalidate()
        await set_rls_context(
            session,
            tenant_id=lease.tenant_id,
            workspace_id=lease.workspace_id,
            user_id=str(scope.user_id),
        )
        binding = self._bindings.get(model_config_id)
        if (
            binding is None
            or binding.endpoint_url is not None
            or binding.profile.provider != "local"
        ):
            raise ModelPolicyDeniedError("Local ingestion model is not provisioned")
        row = (
            (
                await session.execute(
                    text("""
          SELECT m.provider,m.provider_model_id,m.secret_ref FROM runtime.jobs j
          JOIN knowledge.ingestion_jobs i ON (i.tenant_id,i.workspace_id,i.runtime_job_id)=(j.tenant_id,j.workspace_id,j.id)
          JOIN knowledge.document_versions v ON (v.tenant_id,v.workspace_id,v.id)=(i.tenant_id,i.workspace_id,i.document_version_id)
          JOIN knowledge.documents d ON (d.tenant_id,d.workspace_id,d.id)=(v.tenant_id,v.workspace_id,v.document_id)
          JOIN catalog.model_configs m ON (m.tenant_id,m.workspace_id,m.id)=(j.tenant_id,j.workspace_id,:model)
          WHERE j.tenant_id=:tenant AND j.workspace_id=:workspace AND j.id=:job
            AND j.run_id IS NULL AND j.job_type='ingest' AND j.status='leased'
            AND j.leased_by=:worker AND j.lease_token=:token AND j.attempt=:attempt
            AND j.leased_until>clock_timestamp() AND j.ingest_authority_expires_at>clock_timestamp()
            AND i.id=COALESCE(v.active_ingestion_job_id,v.initial_ingestion_job_id)
            AND COALESCE(i.retry_actor_id,v.uploader_id)=:actor
            AND v.status='ingesting' AND d.deleted_at IS NULL
            AND v.index_plan->>'model_config_id'=:model_text AND m.status='active'
          FOR SHARE OF m
        """),
                    {
                        "tenant": UUID(lease.tenant_id),
                        "workspace": UUID(lease.workspace_id),
                        "job": UUID(lease.job_id),
                        "worker": lease.leased_by,
                        "token": UUID(lease.lease_token),
                        "attempt": lease.attempt,
                        "actor": scope.user_id,
                        "model": model_config_id,
                        "model_text": str(model_config_id),
                    },
                )
            )
            .mappings()
            .one_or_none()
        )
        if (
            row is None
            or (row["provider"], row["provider_model_id"])
            != (binding.profile.provider, binding.profile.model_id)
            or row["secret_ref"] is not None
        ):
            raise ModelPolicyDeniedError("Ingest model or current lease is unavailable")
        return ModelBinding(binding.profile.model_copy(deep=True))

    async def authorize(
        self,
        session: AsyncSession,
        *,
        principal: RuntimePrincipal | None,
        tenant_id: UUID,
        workspace_id: UUID,
        caller_id: UUID,
        model_config_id: UUID,
        run_id: UUID | None,
        job_id: UUID | None,
        embedding: bool = False,
    ) -> tuple[ModelBinding, str | None, dict[str, Any]]:
        try:
            async with asyncio.timeout(3):
                return await self._authorize(
                    session,
                    principal=principal,
                    tenant_id=tenant_id,
                    workspace_id=workspace_id,
                    caller_id=caller_id,
                    model_config_id=model_config_id,
                    run_id=run_id,
                    job_id=job_id,
                    embedding=embedding,
                )
        except TimeoutError:
            raise ModelUnavailableError("Model authorization timed out") from None

    async def _authorize(
        self,
        session: AsyncSession,
        *,
        principal: RuntimePrincipal | None,
        tenant_id: UUID,
        workspace_id: UUID,
        caller_id: UUID,
        model_config_id: UUID,
        run_id: UUID | None,
        job_id: UUID | None,
        embedding: bool = False,
    ) -> tuple[ModelBinding, str | None, dict[str, Any]]:
        if principal is None or (
            principal.tenant_id != str(tenant_id)
            or principal.workspace_id != str(workspace_id)
            or principal.user_id != str(caller_id)
        ):
            raise ModelPolicyDeniedError("Trusted runtime principal and scope are required")
        try:
            live = await self._principal_check(principal)
        except RuntimeStreamAuthError as exc:
            if exc.code == "authorization_unavailable":
                raise ModelUnavailableError("Authorization unavailable") from None
            raise ModelPolicyDeniedError("Authorization revoked") from None
        if (live.user_id, live.tenant_id, live.workspace_id) != (
            principal.user_id,
            principal.tenant_id,
            principal.workspace_id,
        ):
            raise ModelPolicyDeniedError("Principal changed scope")
        binding = self._bindings.get(model_config_id)
        if binding is None:
            raise ModelPolicyDeniedError("Model profile is not provisioned")
        await set_rls_context(
            session,
            tenant_id=str(tenant_id),
            workspace_id=str(workspace_id),
            user_id=str(caller_id),
        )
        params = {"tenant": tenant_id, "workspace": workspace_id, "model": model_config_id}
        row = (
            (
                await session.execute(
                    text(
                        "SELECT provider, provider_model_id, secret_ref FROM catalog.model_configs "
                        "WHERE tenant_id=:tenant AND workspace_id=:workspace AND id=:model "
                        "AND status='active' FOR SHARE"
                    ),
                    params,
                )
            )
            .mappings()
            .one_or_none()
        )
        if row is None or (row["provider"], row["provider_model_id"]) != (
            binding.profile.provider,
            binding.profile.model_id,
        ):
            raise ModelPolicyDeniedError("Model unavailable or identity changed")
        if run_id is None:
            # User sessions may only act on an owned run. A worker identity/lease
            # is a separate boundary; a caller cannot impersonate it with job_id.
            raise ModelPolicyDeniedError("An owned run association is required")
        run = (
            (
                await session.execute(
                    text(
                        "SELECT r.initiated_by, r.status, v.bundle_manifest, v.bindings_sealed_at "
                        "FROM runtime.runs r JOIN catalog.agent_versions v "
                        "ON (v.tenant_id,v.workspace_id,v.id)=(r.tenant_id,r.workspace_id,r.agent_version_id) "
                        "WHERE r.tenant_id=:tenant AND r.workspace_id=:workspace AND r.id=:run FOR SHARE OF r,v"
                    ),
                    {**params, "run": run_id},
                )
            )
            .mappings()
            .one_or_none()
        )
        if (
            run is None
            or run["initiated_by"] != caller_id
            or run["status"] not in {"queued", "running"}
            or run["bindings_sealed_at"] is None
        ):
            raise ModelPolicyDeniedError("Run is unavailable")
        if job_id is not None:
            job = (
                await session.execute(
                    text(
                        "SELECT id FROM runtime.jobs WHERE tenant_id=:tenant AND workspace_id=:workspace "
                        "AND id=:job AND run_id=:run AND status IN ('queued','leased') FOR SHARE"
                    ),
                    {**params, "job": job_id, "run": run_id},
                )
            ).scalar_one_or_none()
            if job is None:
                raise ModelPolicyDeniedError("Job association is unavailable")
        settings: dict[str, Any] = {}
        if not embedding:
            model = run["bundle_manifest"].get("dependencies", {}).get("model")
            if not isinstance(model, dict) or (
                model.get("modelConfigId"),
                model.get("provider"),
                model.get("providerModelId"),
            ) != (str(model_config_id), binding.profile.provider, binding.profile.model_id):
                raise ModelPolicyDeniedError("Published model snapshot does not match")
            settings = model.get("effectiveSettings", {})
            if not isinstance(settings, dict):
                raise ModelPolicyDeniedError("Invalid published model settings")
        return (
            ModelBinding(binding.profile.model_copy(deep=True), binding.endpoint_url),
            row["secret_ref"],
            dict(settings),
        )
