"""Transaction-local checkpoint scope shared by the saver and result finalizer."""

from hashlib import sha256
from uuid import UUID

from platform_common.execution import LeaseIdentity
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


async def bind_checkpoint_scope(session: AsyncSession, lease: LeaseIdentity) -> None:
    if not lease.run_id:
        raise ValueError("Run lease required")
    run = str(UUID(lease.run_id))
    await session.execute(
        text("""
        SELECT set_config('app.checkpoint_run_id', :run, true),
               set_config('app.checkpoint_job_id', :job, true),
               set_config('app.checkpoint_attempt', :attempt, true),
               set_config('app.checkpoint_worker', :worker, true),
               set_config('app.checkpoint_claim', :claim, true)
    """),
        {
            "run": run,
            "job": lease.job_id,
            "attempt": str(lease.attempt),
            "worker": lease.leased_by,
            "claim": sha256(str(UUID(lease.lease_token)).encode()).hexdigest(),
        },
    )
