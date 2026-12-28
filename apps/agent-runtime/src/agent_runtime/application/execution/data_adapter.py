"""Scoped, verified run-input and result-staging adapters for graph execution."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from typing import Any
from uuid import UUID

from agent_contracts.document_qa import KnowledgeContext
from agent_contracts.execution_validation import validate_execution_payload
from platform_common.execution import ExecutionCommand, LeaseIdentity
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from agent_runtime.application.run_data import RunDataValidationError
from agent_runtime.application.run_data_service import RunDataService
from agent_runtime.auth import RuntimePrincipal
from agent_runtime.engines.langgraph.context import validate_fixed_plan_spec, validate_inputs
from agent_runtime.engines.langgraph.state import AgentRunState
from agent_runtime.persistence.compaction_attempts import COMPACTION_CHANNEL

SessionFactory = Callable[[str, str, str | None], AbstractAsyncContextManager[AsyncSession]]


class ExecutionDataAdapter:
    """Resolve input and immutable pins using a verified principal and scoped sessions."""

    def __init__(
        self,
        service: RunDataService,
        session_factory: SessionFactory,
        *,
        knowledge_enabled: bool = False,
    ) -> None:
        self._service = service
        self._session_factory = session_factory
        self._knowledge_enabled = knowledge_enabled

    async def load(self, command: ExecutionCommand, principal: RuntimePrincipal) -> AgentRunState:
        lease = command.lease_identity
        if lease.run_id is None or (principal.tenant_id, principal.workspace_id) != (
            lease.tenant_id,
            lease.workspace_id,
        ):
            raise RunDataValidationError("Execution scope mismatch")
        async with self._session_factory(
            lease.tenant_id, lease.workspace_id, principal.user_id
        ) as session:
            authorized = await self._service.authorize_run_input_read(
                session, principal=principal, run_id=lease.run_id
            )
            row = (
                (
                    await session.execute(
                        text(
                            "SELECT v.frozen_spec, v.bundle_manifest, v.model_config_id, v.bindings_sealed_at, "
                            "a.archived_at, r.input_ref, r.input_sha256, r.input_size_bytes "
                            "FROM catalog.agent_versions v JOIN catalog.agents a "
                            "ON (a.tenant_id,a.workspace_id,a.id)=(v.tenant_id,v.workspace_id,v.agent_id) "
                            "JOIN runtime.runs r ON (r.tenant_id,r.workspace_id,r.agent_version_id)="
                            "(v.tenant_id,v.workspace_id,v.id) "
                            "WHERE v.tenant_id=:tenant AND v.workspace_id=:workspace "
                            "AND v.id=:version AND r.id=:run"
                        ),
                        {
                            "tenant": UUID(lease.tenant_id),
                            "workspace": UUID(lease.workspace_id),
                            "version": UUID(authorized.run.agent_version_id),
                            "run": UUID(lease.run_id),
                        },
                    )
                )
                .mappings()
                .one_or_none()
            )
            if row is None or row["bindings_sealed_at"] is None or row["archived_at"] is not None:
                raise RunDataValidationError("Published agent version is unavailable")
            if (
                command.payload_ref != authorized.parsed_ref.ref
                or row["input_ref"] != authorized.parsed_ref.ref
                or row["input_sha256"] != authorized.expected_sha256
                or row["input_size_bytes"] != authorized.expected_size_bytes
            ):
                raise RunDataValidationError("Job input reference does not match run")
            spec = dict(row["frozen_spec"] or {})
            bundle = dict(row["bundle_manifest"] or {})
            model = bundle.get("dependencies", {}).get("model")
            if not isinstance(model, dict) or str(row["model_config_id"]) != model.get(
                "modelConfigId"
            ):
                raise RunDataValidationError("Published model pin is invalid")
            provider = model.get("provider")
            provider_model = model.get("providerModelId")
            settings = model.get("effectiveSettings")
            if (
                not isinstance(provider, str)
                or not provider
                or not isinstance(provider_model, str)
                or not provider_model
                or not isinstance(settings, dict)
            ):
                raise RunDataValidationError("Published model identity/settings are invalid")
        manifest = await self._service.load_authorized_manifest(authorized)
        if manifest.get("agentVersionId") != authorized.run.agent_version_id or manifest.get(
            "attachments"
        ):
            raise RunDataValidationError("Input manifest does not match supported published run")
        inputs = manifest.get("inputs")
        validate_fixed_plan_spec(spec, knowledge_enabled=self._knowledge_enabled)
        if not isinstance(inputs, dict):
            raise RunDataValidationError("Input manifest must contain an inputs object")
        validate_inputs(inputs)
        result: AgentRunState = {
            "tenant_id": lease.tenant_id,
            "workspace_id": lease.workspace_id,
            "run_id": lease.run_id,
            "job_id": lease.job_id,
            "agent_version_id": authorized.run.agent_version_id,
            "spec": spec,
            "inputs": inputs,
            "model_config_id": str(row["model_config_id"]),
            "requested_provider": provider,
            "requested_model": provider_model,
            "settings": settings,
            "status": "pending",
        }
        if spec.get("knowledgeRefs"):
            result["graph_revision"] = "document_qa_v1"
        return result

    async def stage(
        self, state: AgentRunState, principal: RuntimePrincipal, lease: LeaseIdentity
    ) -> dict[str, Any]:
        validate_execution_payload(
            "execution-state",
            {key: value for key, value in state.items() if key != COMPACTION_CHANNEL},
        )
        if (state.get("run_id"), state.get("tenant_id"), state.get("workspace_id")) != (
            lease.run_id,
            lease.tenant_id,
            lease.workspace_id,
        ):
            raise RunDataValidationError("Result scope mismatch")
        if (principal.tenant_id, principal.workspace_id) != (lease.tenant_id, lease.workspace_id):
            raise RunDataValidationError("Result principal scope mismatch")
        output = state.get("generation_output")
        if (
            not isinstance(output, dict)
            or not isinstance(output.get("text"), str)
            or not output["text"]
        ):
            raise RunDataValidationError("Result text is unavailable")
        outcome = output.get("outcome")
        if outcome not in ("answer", "refusal"):
            raise RunDataValidationError("Result outcome is invalid")
        result_output: dict[str, Any] = {"text": output["text"]}
        provenance = None
        if state.get("spec", {}).get("knowledgeRefs"):
            from agent_runtime.application.execution.knowledge import evidence_provenance

            context = KnowledgeContext.model_validate(state.get("knowledge_context"))
            if state.get("graph_revision") != "document_qa_v1":
                raise RunDataValidationError("Knowledge graph revision unavailable")
            result_output["sources"] = [
                item.source.model_dump(mode="json") for item in context.items
            ]
            provenance = evidence_provenance(state, context)
        staged = await self._service.stage_run_result(
            tenant_id=lease.tenant_id,
            workspace_id=lease.workspace_id,
            run_id=str(lease.run_id),
            initiated_by=principal.user_id,
            attempt=lease.attempt,
            outcome=outcome,
            output=result_output,
            provenance=provenance,
        )
        return {
            "success": True,
            "outcome": outcome,
            "output_ref": staged.receipt.ref,
            "output_sha256": staged.receipt.sha256,
            "output_size_bytes": staged.receipt.size_bytes,
        }
