"""Gateway receipt ordering; isolated doubles do not establish crash recovery."""

from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from agent_contracts.model_contracts import (
    ModelGenerationRequest,
    ModelGenerationResponse,
    ModelMessage,
    ModelProfile,
    ModelResponseMessage,
    ModelUsage,
)
from agent_runtime.auth import RuntimePrincipal
from agent_runtime.llm.authority import ModelAuthority, ModelBinding
from agent_runtime.llm.budget import AdmissionEnvelope
from agent_runtime.llm.budget_ledger import BudgetReservation, PostgresModelBudgetLedger
from agent_runtime.llm.errors import ModelPolicyDeniedError, ModelUnavailableError
from agent_runtime.llm.gateway import ModelGateway
from agent_runtime.llm.profile import TokenProfiler
from agent_runtime.llm.response_receipt import StagedReceipt
from agent_runtime.llm.secrets import ScopedSecretResolver


@pytest.mark.anyio
@pytest.mark.parametrize("known", [True, False])
async def test_receipt_committed_before_post_call_authorization(known):
    req = ModelGenerationRequest(
        requestId=uuid4(),
        tenantId=uuid4(),
        workspaceId=uuid4(),
        modelConfigId=uuid4(),
        requestedProvider="fixture",
        requestedModel="fixture",
        messages=[ModelMessage(role="user", content="fixture")],
    )
    profile = ModelProfile.model_validate(
        {
            "provider": "fixture",
            "modelId": "fixture",
            "capabilities": {
                "supportsTools": False,
                "supportsJsonSchema": False,
                "supportsStream": False,
                "supportsEmbeddings": False,
            },
            "contextLimits": {"contextWindow": 4096, "maxOutputTokens": 64},
        }
    )
    binding = ModelBinding(profile, "https://approved.example/v1")
    envelope = AdmissionEnvelope(10, 10, 20, Decimal("0.01"), "test", Decimal(0), Decimal(0), {})
    response = ModelGenerationResponse(
        request_id=req.request_id,
        requested_model="fixture",
        returned_model="fixture",
        finish_reason="stop",
        message=ModelResponseMessage(content="fixture"),
        usage=ModelUsage(input_tokens=1, output_tokens=1, usage_source="provider")
        if known
        else ModelUsage(usage_source="unknown"),
    )
    ledger = AsyncMock(spec=PostgresModelBudgetLedger)
    ledger.reserve.return_value = BudgetReservation(
        uuid4(), uuid4(), "reserved", Decimal("0.01"), False
    )
    ledger.mark_dispatched.return_value = uuid4()
    session = AsyncMock()
    session.execute.return_value = MagicMock()
    session.execute.return_value.scalar_one.return_value = "settled"
    adapter = AsyncMock()
    adapter.generate.return_value = response
    store = AsyncMock()
    store.stage.return_value = StagedReceipt("s3://fixture/key", "a" * 64, 100, "fixture")
    events = []

    async def stage(*args):
        events.append("stage")
        return store.stage.return_value

    async def attach(*args, **kwargs):
        events.append("attach")

    async def mark_unknown(*args, **kwargs):
        events.append("unknown")

    async def commit():
        events.append("commit")

    async def settle(*args, **kwargs):
        events.append("settle")

    async def authorize(*args):
        events.append("authorize")
        if events.count("authorize") == 2:
            raise ModelPolicyDeniedError("revoked")
        return binding, None, {}

    store.stage.side_effect = stage
    ledger.attach_response_receipt.side_effect = attach
    ledger.mark_unknown.side_effect = mark_unknown
    session.commit.side_effect = commit
    gateway = ModelGateway(
        budget_ledger=ledger,
        secret_resolver=ScopedSecretResolver(),
        token_profiler=TokenProfiler(),
        generation_adapter=adapter,
        authority=ModelAuthority({}),
        response_store=store,
    )
    gateway._prepare = AsyncMock(return_value=(req, binding, envelope))
    gateway._authorize = AsyncMock(side_effect=authorize)
    gateway._settle = AsyncMock(side_effect=settle)
    principal = RuntimePrincipal(
        subject="fixture",
        user_id=str(uuid4()),
        tenant_id=str(req.tenant_id),
        workspace_id=str(req.workspace_id),
        roles=("developer",),
        scopes=frozenset({"run:start"}),
    )
    with pytest.raises(ModelPolicyDeniedError if known else ModelUnavailableError):
        await gateway.generate(session, req, principal=principal, run_id=uuid4(), job_id=uuid4())
    assert (
        events.index("stage")
        < events.index("settle" if known else "unknown")
        < events.index("attach")
    )
    assert events[events.index("attach") + 1] == "commit"
    if known:
        assert events.index("attach") < len(events) - 1 - events[::-1].index("authorize")
    else:
        assert events.count("authorize") == 1
