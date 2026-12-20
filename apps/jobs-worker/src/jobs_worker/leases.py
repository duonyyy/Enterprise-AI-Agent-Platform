"""Queue fence for worker-owned transactions; never an execution credential.

Domain writers must acquire their domain locks first, then call this function
on the SAME connection before activation. No network work belongs in this scope.
"""

from platform_common.execution import LeaseIdentity
from sqlalchemy import text
from sqlalchemy.engine import Connection


class LostJobLeaseError(RuntimeError):
    """The exact claim no longer owns the queue row."""


def require_current_lease(connection: Connection, lease: LeaseIdentity) -> None:
    """Lock the scoped job, then evaluate DB time AFTER any lock wait."""
    params = {
        "tenant": lease.tenant_id,
        "workspace": lease.workspace_id,
        "job": lease.job_id,
        "run": lease.run_id,
        "worker": lease.leased_by,
        "token": lease.lease_token,
        "attempt": lease.attempt,
    }
    connection.execute(
        text("""SELECT id FROM runtime.jobs
            WHERE tenant_id=CAST(:tenant AS uuid) AND workspace_id=CAST(:workspace AS uuid)
              AND id=CAST(:job AS uuid) FOR UPDATE"""),
        params,
    )
    valid = connection.execute(
        text("""SELECT EXISTS(SELECT 1 FROM runtime.jobs
            WHERE tenant_id=CAST(:tenant AS uuid) AND workspace_id=CAST(:workspace AS uuid)
              AND id=CAST(:job AS uuid) AND run_id IS NOT DISTINCT FROM CAST(:run AS uuid)
              AND status='leased' AND leased_by=:worker
              AND lease_token=CAST(:token AS uuid) AND attempt=:attempt
              AND leased_until > clock_timestamp())"""),
        params,
    ).scalar_one()
    if not valid:
        raise LostJobLeaseError("Current job lease required")
