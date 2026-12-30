"""Pure async execution port and typed data structures for worker-runtime execution (DEC-07 / DATA-07).

Deliberately free of framework dependencies (no FastAPI, SQLAlchemy, or LangGraph imports).
"""

from __future__ import annotations

import enum
from dataclasses import dataclass
from typing import Protocol

# Run columns are unambiguous in lifecycle queries, including joins to jobs.
# The deadline for ordinary runs remains the value pinned at begin.
EFFECTIVE_EXECUTION_DEADLINE = """
    CASE WHEN tool_profile_revision = 'tool_action_v1' THEN
        LEAST(execution_deadline_at,
              started_at + make_interval(secs => active_budget_seconds)
              + COALESCE(approval_wait_ended_at - approval_wait_started_at, interval '0 seconds'))
    ELSE execution_deadline_at END
"""


# The first claim precedes pinning tool_profile_revision. Recognize the
# sealed, single-Tool test plan on the server before an ordinary model worker
# can consume its budget. This is a queue filter, never authority to invoke.
TOOL_INITIAL_CANDIDATE = """
    j.job_type='run' AND r.conversation_id IS NULL AND EXISTS (
        SELECT 1 FROM catalog.agent_versions a
        JOIN catalog.agent_tool_bindings b ON
          (b.tenant_id,b.workspace_id,b.agent_version_id)=(a.tenant_id,a.workspace_id,a.id)
        JOIN catalog.tool_versions v ON
          (v.tenant_id,v.workspace_id,v.id)=(b.tenant_id,b.workspace_id,b.tool_version_id)
        WHERE (a.tenant_id,a.workspace_id,a.id)=(r.tenant_id,r.workspace_id,r.agent_version_id)
          AND a.bindings_sealed_at IS NOT NULL AND a.frozen_spec->>'mode'='fixed_plan'
          AND v.execution_config->>'schemaVersion'='2.0'
          AND v.execution_config->'target'->>'environment'='test'
          AND NOT EXISTS (
              SELECT 1 FROM catalog.agent_tool_bindings other
              WHERE (other.tenant_id,other.workspace_id,other.agent_version_id)=
                    (a.tenant_id,a.workspace_id,a.id) AND other.tool_version_id<>v.id
          )
    )
"""

# Shared SQL for claim, retry and expired-lease recovery. A parked attempt
# earns one continuation only with the original scoped approved decision.
TOOL_APPROVED_HANDOFF = """
    r.approval_wait_started_at IS NOT NULL AND r.approval_wait_ended_at IS NOT NULL
    AND j.approval_attempt_base BETWEEN 1 AND LEAST(j.max_attempts, :max_attempts, 3)
    AND j.attempt >= j.approval_attempt_base
    AND EXISTS (
        SELECT 1 FROM runtime.approval_decisions d
        JOIN runtime.approval_requests a
          ON (a.tenant_id,a.workspace_id,a.id)=(d.tenant_id,d.workspace_id,d.approval_request_id)
        WHERE (d.tenant_id,d.workspace_id,d.id)=(j.tenant_id,j.workspace_id,j.resume_decision_id)
          AND a.run_id=r.id AND a.step_key='tool' AND a.tool_version_id IS NOT NULL
          AND a.status='approved' AND d.decision='approved' AND a.decided_by=d.actor_id
          AND d.actor_id<>r.initiated_by AND d.expected_revision=a.revision-1
          AND d.decided_at=a.decided_at AND a.decided_at=r.approval_wait_ended_at
          AND d.decision_request_hash IS NOT NULL
          AND (r.status='running' OR (
              a.expires_at>clock_timestamp() AND a.checkpoint_head_id=r.active_checkpoint_id
              AND a.checkpoint_revision=r.checkpoint_revision
          ))
    )
"""

RUN_ATTEMPT_LIMIT = f"""
    CASE WHEN r.tool_profile_revision='tool_action_v1' THEN
        LEAST(j.max_attempts, :max_attempts, 3)
        + CASE WHEN ({TOOL_APPROVED_HANDOFF}) THEN 1 ELSE 0 END
    ELSE LEAST(j.max_attempts, :max_attempts) END
"""

TOOL_RESUME_CANDIDATE = f"""
    j.job_type = 'run' AND r.tool_profile_revision = 'tool_action_v1'
    AND r.status IN ('waiting_approval','running')
    AND r.execution_authority_ciphertext IS NOT NULL
    AND r.authority_expires_at > clock_timestamp()
    AND ({EFFECTIVE_EXECUTION_DEADLINE}) > clock_timestamp()
    AND ({TOOL_APPROVED_HANDOFF})
    AND j.attempt < LEAST(j.max_attempts, :max_attempts, 3) + 1
"""


class ExecutionDispositionType(enum.StrEnum):
    """Canonical typed execution dispositions returned by RunExecutor (DEC-07 D7-02)."""

    COMPLETED = "completed"
    RETRY_SCHEDULED = "retry_scheduled"
    BLOCKED_UNKNOWN = "blocked_unknown"
    LOST_LEASE = "lost_lease"
    DENIED = "denied"


@dataclass(frozen=True, slots=True)
class LeaseIdentity:
    """Fenced identity of a leased job claim (DEC-07 D7-04)."""

    tenant_id: str
    workspace_id: str
    job_id: str
    run_id: str | None
    leased_by: str
    attempt: int
    lease_token: str


@dataclass(frozen=True, slots=True)
class ExecutionCommand:
    """Command dispatched to the run executor under an active fenced lease."""

    lease_identity: LeaseIdentity
    payload_ref: str


@dataclass(frozen=True, slots=True)
class ExecutionDisposition:
    """Typed outcome returned by the run executor. None is never success."""

    disposition: ExecutionDispositionType
    lease_identity: LeaseIdentity
    error_code: str | None = None
    message: str | None = None
    retry_delay_seconds: float | None = None
    terminal: bool = False


class AsyncRunExecutor(Protocol):
    """Pure async executor protocol implemented by runtime and invoked by worker."""

    async def execute(self, command: ExecutionCommand) -> ExecutionDisposition:
        """Execute the pinned run and return a typed disposition. None is never success."""
        ...


class AsyncJobExecutor(Protocol):
    """Cooperative extension port; cancellation must drain owned work before return.

    COMPLETED means this queue work completed, never full Knowledge ingestion.
    Executors must return the exact command fence. Ingest composition remains gated
    on an approved issuer, verifier and processing state contract.
    """

    async def execute(self, command: ExecutionCommand) -> ExecutionDisposition: ...
