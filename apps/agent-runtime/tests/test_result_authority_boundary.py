"""The state owner independently enforces the principal/lease scope boundary."""

from contextlib import asynccontextmanager
from uuid import uuid4

import pytest
from agent_runtime.application.execution.state_owner import ExecutionStateOwner
from agent_runtime.application.run_result import ResultPointer, VerifiedFinalization
from agent_runtime.auth import RuntimePrincipal
from agent_runtime.persistence.execution_repository import LostLeaseError
from agent_runtime.settings import RuntimeSettings
from platform_common.execution import LeaseIdentity


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.anyio
@pytest.mark.parametrize("operation", ["supervise", "finalize"])
async def test_wrong_principal_scope_is_denied_before_authorization_or_database(operation):
    tenant, workspace, run, job, user = (str(uuid4()) for _ in range(5))
    lease = LeaseIdentity(tenant, workspace, job, run, "owned-worker", 1, str(uuid4()))
    principal = RuntimePrincipal(
        subject="owned-user",
        user_id=user,
        tenant_id=tenant,
        workspace_id=str(uuid4()),
        roles=("developer",),
        scopes=frozenset({"run:start", "run:read"}),
    )

    @asynccontextmanager
    async def forbidden_session(*_):
        raise AssertionError("Mismatched authority must not reach persistence")
        yield  # pragma: no cover

    owner = ExecutionStateOwner(
        session_factory=forbidden_session, settings=RuntimeSettings(_env_file=None)
    )
    if operation == "supervise":
        assert await owner.supervise_execution(lease, principal) is False
    else:
        verified = VerifiedFinalization(
            ResultPointer("s3://unavailable", "a" * 64, 1),
            "checkpoint",
            str(uuid4()),
            str(uuid4()),
            "unavailable",
            "b" * 64,
            str(uuid4()),
            str(uuid4()),
            "provider",
            "model",
        )
        with pytest.raises(LostLeaseError, match="principal scope mismatch"):
            await owner.finalize_result(lease=lease, principal=principal, verified=verified)
