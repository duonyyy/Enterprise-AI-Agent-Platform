from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from agent_contracts.model_contracts import (
    ModelGenerationRequest,
    ModelGenerationResponse,
    ModelMessage,
    ModelProfile,
    ModelResponseMessage,
    ModelUsage,
    TokenMeasurement,
)
from agent_runtime.application.execution.data_adapter import ExecutionDataAdapter
from agent_runtime.application.execution.model_adapter import bind_model_gateway
from agent_runtime.application.run_data import RunDataValidationError
from agent_runtime.auth import RuntimePrincipal
from agent_runtime.llm.errors import ModelContextTooLargeError, ModelPolicyDeniedError
from agent_runtime.llm.gateway import ModelGateway
from platform_common.execution import ExecutionCommand, LeaseIdentity


def identities():
    tenant, workspace, run, job, user = (str(uuid4()) for _ in range(5))
    lease = LeaseIdentity(
        tenant_id=tenant,
        workspace_id=workspace,
        run_id=run,
        job_id=job,
        leased_by="worker",
        attempt=1,
        lease_token=str(uuid4()),
    )
    principal = RuntimePrincipal(
        subject=user,
        user_id=user,
        tenant_id=tenant,
        workspace_id=workspace,
        roles=("Developer",),
        scopes=frozenset(),
    )
    return lease, principal


@pytest.mark.anyio
@pytest.mark.parametrize(
    "limit,basis,expected_output",
    [
        (120, "test_exact", 20),
        (100, "test_exact", None),
        (120, "unknown", None),
    ],
)
async def test_gateway_run_budget_uses_verified_profile_before_reservation(
    limit, basis, expected_output
):
    lease, principal = identities()
    profile = ModelProfile(
        provider="fixture",
        modelId="fixture-model",
        capabilities={
            "supportsTools": False,
            "supportsJsonSchema": False,
            "supportsStream": False,
            "supportsEmbeddings": False,
        },
        contextLimits={"contextWindow": 1000, "maxOutputTokens": 200},
        pricing={
            "pricingVersion": "fixture-v1",
            "costPerPromptTokenUsd": "0",
            "costPerCompletionTokenUsd": "0",
        },
    )
    authority = SimpleNamespace(
        authorize=AsyncMock(
            return_value=(
                SimpleNamespace(profile=profile, endpoint_url="https://fixture.invalid/v1"),
                None,
                {"max_output_tokens": 150},
            )
        )
    )
    ledger, generation, session = AsyncMock(), AsyncMock(), AsyncMock()
    gateway = ModelGateway(
        budget_ledger=ledger,
        secret_resolver=None,
        token_profiler=SimpleNamespace(
            measure=lambda *a, **kw: TokenMeasurement(
                inputTokens=100, basis=basis, profileRevision="fixture-v1"
            )
        ),
        generation_adapter=generation,
        authority=authority,
    )
    request = ModelGenerationRequest(
        request_id=uuid4(),
        tenant_id=UUID(lease.tenant_id),
        workspace_id=UUID(lease.workspace_id),
        model_config_id=uuid4(),
        requested_provider="fixture",
        requested_model="fixture-model",
        settings={"max_output_tokens": 150},
        messages=[ModelMessage(role="user", content="fixture")],
    )
    if expected_output is None:
        with pytest.raises(
            ModelPolicyDeniedError if basis == "unknown" else ModelContextTooLargeError
        ):
            await gateway.generate(
                session,
                request,
                principal=principal,
                run_id=UUID(lease.run_id),
                job_id=UUID(lease.job_id),
                total_token_limit=limit,
            )
        ledger.reserve.assert_not_awaited()
        generation.generate.assert_not_awaited()
    else:
        prepared, _, envelope = await gateway._prepare(
            session,
            request,
            principal,
            UUID(lease.run_id),
            UUID(lease.job_id),
            total_token_limit=limit,
        )
        assert prepared.settings["max_output_tokens"] == expected_output
        assert envelope.worst_case_tokens == limit


@pytest.mark.anyio
async def test_gateway_receives_bound_run_and_rejects_other_scope():
    lease, principal = identities()
    seen = []

    class Gateway:
        async def generate(
            self, session, request, *, principal, run_id, job_id, total_token_limit, lease
        ):
            assert lease.run_id == str(run_id)
            assert lease.job_id == str(job_id)
            assert total_token_limit == 16000
            seen.append((request, principal, run_id, job_id))
            return ModelGenerationResponse(
                requestId=request.request_id,
                requestedModel="model",
                returnedModel="model",
                finishReason="stop",
                message=ModelResponseMessage(content="answer"),
                usage=ModelUsage(inputTokens=3, outputTokens=2, usageSource="provider"),
            )

    @asynccontextmanager
    async def session_factory():
        yield object()

    call = bind_model_gateway(Gateway(), session_factory, principal, lease)
    state = {
        "tenant_id": lease.tenant_id,
        "workspace_id": lease.workspace_id,
        "run_id": lease.run_id,
        "model_config_id": str(uuid4()),
        "requested_provider": "provider",
        "requested_model": "model",
        "settings": {},
        "system_prompt": "system",
        "user_message": "user",
    }
    request_id = uuid4()
    result = await call(state, request_id)
    assert result["text"] == "answer"
    assert seen[0][2:] == (UUID(lease.run_id), UUID(lease.job_id))
    assert seen[0][0].request_id == request_id
    with pytest.raises(ValueError, match="scope mismatch"):
        await call({**state, "run_id": str(uuid4())}, request_id)
    assert len(seen) == 1


@pytest.mark.anyio
async def test_result_staging_checks_scope_and_uses_run_data_service():
    lease, principal = identities()
    calls = []

    class Service:
        async def stage_run_result(self, **kwargs):
            calls.append(kwargs)
            return SimpleNamespace(
                receipt=SimpleNamespace(ref="scoped-ref", sha256="a" * 64, size_bytes=99)
            )

    adapter = ExecutionDataAdapter(Service(), None)
    state = {
        "tenant_id": lease.tenant_id,
        "workspace_id": lease.workspace_id,
        "run_id": lease.run_id,
        "generation_output": {"outcome": "answer", "text": "result"},
    }
    result = await adapter.stage(state, principal, lease)
    assert result["output_ref"] == "scoped-ref"
    assert calls[0]["initiated_by"] == principal.user_id
    with pytest.raises(RunDataValidationError, match="scope mismatch"):
        await adapter.stage({**state, "run_id": str(uuid4())}, principal, lease)
    assert len(calls) == 1


@pytest.mark.anyio
async def test_input_loader_uses_verified_manifest_and_published_pin():
    lease, principal = identities()
    version, model = str(uuid4()), str(uuid4())
    manifest = {"agentVersionId": version, "attachments": [], "inputs": {"text": "hello"}}
    authorized = SimpleNamespace(
        run=SimpleNamespace(agent_version_id=version),
        parsed_ref=SimpleNamespace(ref="trusted-ref"),
        expected_sha256="a" * 64,
        expected_size_bytes=123,
    )

    class Service:
        async def authorize_run_input_read(self, session, *, principal, run_id):
            assert run_id == lease.run_id
            return authorized

        async def load_authorized_manifest(self, ref):
            assert ref is authorized
            return manifest

    class Rows:
        def mappings(self):
            return self

        def one_or_none(self):
            return {
                "frozen_spec": {"mode": "fixed_plan"},
                "model_config_id": UUID(model),
                "input_ref": "trusted-ref",
                "input_sha256": "a" * 64,
                "input_size_bytes": 123,
                "bindings_sealed_at": object(),
                "archived_at": None,
                "bundle_manifest": {
                    "dependencies": {
                        "model": {
                            "modelConfigId": model,
                            "provider": "p",
                            "providerModelId": "m",
                            "effectiveSettings": {},
                        }
                    }
                },
            }

    class Session:
        async def execute(self, sql, params):
            assert params["version"] == UUID(version)
            return Rows()

    @asynccontextmanager
    async def session_factory(tenant, workspace, user):
        assert (tenant, workspace, user) == (lease.tenant_id, lease.workspace_id, principal.user_id)
        yield Session()

    adapter = ExecutionDataAdapter(Service(), session_factory)
    command = ExecutionCommand(lease_identity=lease, payload_ref="trusted-ref")
    state = await adapter.load(command, principal)
    assert state["inputs"] == {"text": "hello"}
    assert state["model_config_id"] == model
    with pytest.raises(RunDataValidationError, match="input reference"):
        await adapter.load(ExecutionCommand(lease_identity=lease, payload_ref="wrong"), principal)
    manifest["attachments"] = [{"id": "unapproved"}]
    with pytest.raises(RunDataValidationError, match="manifest"):
        await adapter.load(command, principal)
