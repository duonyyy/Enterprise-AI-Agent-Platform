"""RF14: each public reader rejects gaps/count errors and accepts bounded pages."""

import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from agent_runtime.application.run_event_service import RunEventService
from agent_runtime.application.run_events import RunEventHistoryInconsistentError
from agent_runtime.auth import RuntimePrincipal


@pytest.mark.parametrize("reader", ["history", "preflight", "next"])
@pytest.mark.parametrize(
    "case",
    [
        "missing_tail",
        "gap",
        "duplicate",
        "reversed",
        "extra",
        "empty",
        "complete",
        "paged",
        "at_head",
    ],
)
def test_readers_share_complete_batch_validation(reader: str, case: str) -> None:
    user, tenant, workspace, run = (str(uuid4()) for _ in range(4))
    principal = RuntimePrincipal(
        subject="fixture",
        user_id=user,
        tenant_id=tenant,
        workspace_id=workspace,
        roles=("developer",),
        scopes=frozenset({"run:read"}),
        session_id=str(uuid4()),
        token_scopes=frozenset({"run:read"}),
    )
    admission = AsyncMock()
    admission.verify_active_workspace_membership.return_value = "developer"
    repository = AsyncMock()
    repository.get_run_authority.return_value = {"initiated_by": user}
    head = 60 if case == "paged" else (0 if case == "at_head" else 3)
    repository.get_run_snapshot.return_value = {
        "head": head,
        "oldest": 1,
        "prefix_floor": 0,
        "status": "running",
        "initiated_by": user,
        "trace_id": None,
    }
    sequences = {
        "missing_tail": [1, 2],
        "gap": [1, 3, 4],
        "duplicate": [1, 1, 3],
        "reversed": [3, 2, 1],
        "extra": [1, 2, 3, 4],
        "empty": [],
        "complete": [1, 2, 3],
        "paged": list(range(1, 51)),
        "at_head": [],
    }[case]
    repository.fetch_events_batch.return_value = [
        {
            "id": str(uuid4()),
            "sequence": seq,
            "event_type": "run.started",
            "created_at": datetime(2026, 1, 1, tzinfo=UTC),
            "projected_data": {"status": "running"},
        }
        for seq in sequences
    ]

    @asynccontextmanager
    async def session_factory(*args: object):
        yield AsyncMock()

    service = RunEventService(
        session_factory=session_factory, event_repository=repository, admission_repository=admission
    )

    async def read() -> list[int]:
        if reader == "history":
            result = await service.get_history(principal=principal, run_id=run, limit=50)
            return [event.sequence for event in result.events]
        if reader == "preflight":
            result = await service.get_stream_preflight(
                principal=principal, run_id=run, query_cursor=None, header_cursor=None
            )
            return [event.sequence for event in result[-1]]
        _, events = await service.fetch_next_events(
            principal=principal, run_id=run, cursor_seq=0, limit=50
        )
        return [event.sequence for event in events]

    if case in {"complete", "paged", "at_head"}:
        assert asyncio.run(read()) == sequences
    else:
        with pytest.raises(RunEventHistoryInconsistentError) as error:
            asyncio.run(read())
        assert error.value.code == "event_history_inconsistent"
