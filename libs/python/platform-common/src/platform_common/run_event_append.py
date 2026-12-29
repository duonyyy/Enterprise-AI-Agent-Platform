"""Shared append primitive for a run row already locked by its state owner."""

import json
from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


async def persist_run_event(
    session: AsyncSession,
    tenant_id: UUID,
    workspace_id: UUID,
    run_id: UUID,
    sequence: int,
    event_type: str,
    projected: dict[str, Any],
) -> tuple[str, datetime]:
    args = {
        "event_id": uuid4(), "tenant_id": tenant_id, "workspace_id": workspace_id,
        "run_id": run_id, "sequence": sequence, "event_type": event_type,
        "redacted_payload": json.dumps(projected, sort_keys=True, separators=(",", ":")),
    }
    result = await session.execute(
        text("""
            INSERT INTO runtime.run_events
                (id,tenant_id,workspace_id,run_id,sequence,event_type,redacted_payload,created_at)
            VALUES
                (:event_id,:tenant_id,:workspace_id,:run_id,:sequence,:event_type,
                 CAST(:redacted_payload AS jsonb),clock_timestamp())
            RETURNING created_at
        """),
        args,
    )
    sequence_update = await session.execute(
        text("""
            UPDATE runtime.runs SET next_event_seq=next_event_seq+1
            WHERE tenant_id=:tenant_id AND workspace_id=:workspace_id AND id=:run_id
              AND next_event_seq=:sequence
            RETURNING id
        """),
        args,
    )
    sequence_update.scalar_one()
    return str(args["event_id"]), result.scalar_one()
