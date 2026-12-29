"""SQL mutations for the Tool ledger, inside a caller's fence transaction."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Literal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncSession

if TYPE_CHECKING:
    from agent_runtime.tools.receipts import ToolReceipt


async def lock_operation(
    session: AsyncSession,
    values: dict[str, Any],
    *,
    lock: bool = True,
) -> RowMapping | None:
    lock_clause = "FOR UPDATE" if lock else ""
    result = await session.execute(
        text(f"""
        SELECT id, run_id, tool_version_id, step_key, actor_id, grant_id_snapshot,
               request_hash, action_hash, approval_request_id, status, owner_job_id,
               owner_attempt, dispatch_token, result_ref, result_sha256, result_size_bytes,
               created_at, reconciliation_revision
        FROM runtime.tool_operations
        WHERE tenant_id=:tenant AND workspace_id=:workspace AND operation_key=:key
        {lock_clause}
    """),
        values,
    )
    return result.mappings().one_or_none()


async def reserve_operation(session: AsyncSession, values: dict[str, Any]) -> UUID | None:
    result = await session.execute(
        text("""
        INSERT INTO runtime.tool_operations (
            tenant_id,workspace_id,run_id,tool_version_id,operation_key,request_hash,status,
            step_key,actor_id,grant_id_snapshot,action_hash,approval_request_id,owner_job_id,
            owner_attempt,reconciliation_revision,reconciliation_attempts)
        VALUES (:tenant,:workspace,:run,:version,:key,:request,'reserved',
                :step,:actor,:grant,:action,:approval,:job,:attempt,0,0)
        ON CONFLICT (tenant_id,workspace_id,operation_key) DO NOTHING RETURNING id
    """),
        values,
    )
    return result.scalar_one_or_none()


async def reclaim_reservation(
    session: AsyncSession, values: dict[str, Any], old_attempt: int
) -> bool:
    result = await session.execute(
        text("""
        UPDATE runtime.tool_operations SET owner_attempt=:attempt
        WHERE tenant_id=:tenant AND workspace_id=:workspace AND id=:operation
          AND run_id=:run AND request_hash=:request AND owner_job_id=:job
          AND owner_attempt=:old_attempt AND owner_attempt < :attempt
          AND status='reserved' AND dispatch_token IS NULL RETURNING id
    """),
        {**values, "old_attempt": old_attempt},
    )
    return result.scalar_one_or_none() is not None


async def start_operation(session: AsyncSession, values: dict[str, Any], token: UUID) -> bool:
    result = await session.execute(
        text("""
        UPDATE runtime.tool_operations
        SET status='executing', dispatch_token=:token, last_attempt_at=clock_timestamp()
        WHERE tenant_id=:tenant AND workspace_id=:workspace AND id=:operation
          AND run_id=:run AND request_hash=:request AND owner_job_id=:job
          AND owner_attempt=:attempt AND status='reserved' AND dispatch_token IS NULL
        RETURNING id
    """),
        {**values, "token": token},
    )
    return result.scalar_one_or_none() is not None


async def finish_operation(
    session: AsyncSession,
    values: dict[str, Any],
    token: UUID,
    status: Literal["succeeded", "failed", "unknown"],
    receipt: ToolReceipt | None,
) -> bool:
    result = await session.execute(
        text("""
        UPDATE runtime.tool_operations
        SET status=:status,result_ref=:ref,result_sha256=:digest,result_size_bytes=:size
        WHERE tenant_id=:tenant AND workspace_id=:workspace AND id=:operation
          AND run_id=:run AND request_hash=:request AND owner_job_id=:job
          AND owner_attempt=:attempt AND status='executing' AND dispatch_token=:token
        RETURNING id
    """),
        {
            **values,
            "token": token,
            "status": status,
            "ref": receipt.ref if receipt else None,
            "digest": receipt.sha256 if receipt else None,
            "size": receipt.size_bytes if receipt else None,
        },
    )
    return result.scalar_one_or_none() is not None
