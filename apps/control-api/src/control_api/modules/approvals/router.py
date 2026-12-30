"""Workspace-scoped approvals. Lifecycle writes require a verified intent reader."""

from collections.abc import Awaitable, Callable
from typing import Annotated, Literal
from uuid import UUID

from agent_contracts.tool_spec import parse_tool_body
from control_api.core.auth import get_current_principal, verify_csrf_or_origin
from control_api.core.authorization import require_permission
from control_api.core.database import AsyncSessionLocal, scoped_session
from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response
from platform_common.approval_lifecycle import ApprovalConflict
from platform_common.governance_audit import AuditEventWrite, write_audit_event
from platform_common.ingest_authority import IngestAuthorityDenied, SessionAuthorityUnavailable
from platform_common.principal import AuthenticatedPrincipal
from sqlalchemy import text
from sqlalchemy.engine import RowMapping
from sqlalchemy.exc import SQLAlchemyError

from .lifecycle import ApprovalAccess, decide, preview, snapshot
from .permissions import can_review_approval
from .schemas import DecisionInputDTO

router = APIRouter(prefix="/v1/workspaces/{workspace_id}/approvals", tags=["approvals"])


async def _actor(
    workspace_id: str, request: Request,
    authorization: Annotated[str | None, Header()] = None,
) -> AuthenticatedPrincipal:
    async with AsyncSessionLocal() as session, session.begin():
        return await get_current_principal(workspace_id, request, authorization, session)


CurrentUser = Annotated[AuthenticatedPrincipal, Depends(_actor)]


def _scope(workspace_id: UUID, principal: CurrentUser, response: Response) -> dict[str, UUID]:
    if str(workspace_id) != principal.workspace_id or principal.is_service_account:
        raise HTTPException(403, "Permission denied")
    response.headers["Cache-Control"] = "no-store"
    return {"tenant": UUID(principal.tenant_id), "workspace": workspace_id}


def _visible(
    principal: AuthenticatedPrincipal, row: RowMapping,
    permission: Literal["approval:read", "approval:decide"],
) -> bool:
    return can_review_approval(
        principal,
        initiator_id=str(row["initiated_by"]),
        risk=row["risk"],
        required_role=row["approver_role"],
        permission=permission,
    )


@router.get("")
async def list_pending_approvals(
    workspace_id: UUID,
    principal: CurrentUser,
    response: Response,
) -> list[dict]:
    scope = _scope(workspace_id, principal, response)
    require_permission(principal, "approval:read")
    async with scoped_session(principal.tenant_id, principal.workspace_id, principal.user_id) as session:
        rows = await session.execute(
            text("""
                SELECT a.id, a.run_id, a.step_key, a.action_hash, a.status, a.approver_role, a.revision,
                       a.expires_at, a.created_at, r.initiated_by, v.risk
                FROM runtime.approval_requests a
                JOIN runtime.runs r ON (r.tenant_id,r.workspace_id,r.id) = (a.tenant_id,a.workspace_id,a.run_id)
                JOIN catalog.tool_versions v
                  ON (v.tenant_id,v.workspace_id,v.id) = (a.tenant_id,a.workspace_id,a.tool_version_id)
                WHERE a.tenant_id=:tenant AND a.workspace_id=:workspace AND a.status='pending'
                  AND r.tool_profile_revision='tool_action_v1' AND r.status='waiting_approval'
                  AND a.expires_at > clock_timestamp()
                ORDER BY a.created_at, a.id
            """),
            scope,
        )
    return [
        {
            "id": str(row["id"]),
            "run_id": str(row["run_id"]),
            "step_key": row["step_key"],
            "action_hash": row["action_hash"],
            "status": row["status"],
            "approver_role": row["approver_role"],
            "revision": row["revision"],
            "expires_at": row["expires_at"].isoformat().replace("+00:00", "Z"),
            "created_at": row["created_at"].isoformat().replace("+00:00", "Z"),
        }
        for row in rows.mappings()
        if _visible(principal, row, "approval:read")
    ]


async def _decision_input(request: Request) -> DecisionInputDTO:
    verify_csrf_or_origin(request)
    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
        raise HTTPException(422, "JSON required")
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > 1024:
            raise HTTPException(413, "Body too large")
        raw.extend(chunk)
    try:
        return DecisionInputDTO.model_validate(parse_tool_body(bytes(raw)))
    except ValueError:
        raise HTTPException(422, "Invalid approval decision") from None


def _access(request: Request) -> ApprovalAccess:
    access = getattr(request.app.state, "tool_approval_access", None)
    if not isinstance(access, ApprovalAccess):
        raise HTTPException(503, "Approval intent unavailable")
    return access


@router.get("/{approval_id}")
async def get_approval_preview(
    workspace_id: UUID, approval_id: UUID, request: Request,
    principal: CurrentUser, response: Response,
) -> dict:
    scope = _scope(workspace_id, principal, response)
    require_permission(principal, "approval:read")
    try:
        async with scoped_session(principal.tenant_id, principal.workspace_id, principal.user_id) as session:
            row = await snapshot(session, scope, approval_id, principal, "approval:read")
        return await preview(_access(request), scope, row, principal)
    except (ApprovalConflict, IngestAuthorityDenied):
        raise HTTPException(409, "Approval intent or authority changed") from None
    except (SessionAuthorityUnavailable, SQLAlchemyError):
        raise HTTPException(503, "Approval temporarily unavailable") from None


def _decision_recheck(
    workspace_id: UUID, request: Request, principal: CurrentUser,
) -> Callable[[], Awaitable[None]]:
    async def recheck() -> None:
        current = await _actor(str(workspace_id), request, request.headers.get("Authorization"))
        require_permission(current, "approval:decide")
        if current != principal:
            raise HTTPException(403, "Approval authority changed")
    return recheck


async def _audit_denial(who: AuthenticatedPrincipal, approval: UUID) -> None:
    async with scoped_session(who.tenant_id, who.workspace_id, who.user_id) as session:
        await write_audit_event(session, AuditEventWrite(
            tenant_id=UUID(who.tenant_id), workspace_id=UUID(who.workspace_id), actor_subject=who.user_id,
            action="approval.decision_denied", resource_type="approval_request", resource_id=str(approval),
            outcome="denied",
        ))


@router.post("/{approval_id}/decision")
async def commit_decision(
    workspace_id: UUID, approval_id: UUID, request: Request,
    principal: CurrentUser, response: Response,
    recheck: Annotated[Callable[[], Awaitable[None]], Depends(_decision_recheck)],
) -> dict:
    try:
        scope = _scope(workspace_id, principal, response)
        require_permission(principal, "approval:decide")
        dto = await _decision_input(request)
        async with scoped_session(principal.tenant_id, principal.workspace_id, principal.user_id) as session:
            row = await snapshot(session, scope, approval_id, principal, "approval:decide")
        return await decide(_access(request), scope, row, principal, dto, recheck)
    except (HTTPException, ApprovalConflict, IngestAuthorityDenied) as exc:
        if isinstance(exc, HTTPException) and exc.status_code not in (401, 403, 404, 409):
            raise
        # Use the authenticated scope even when the route's workspace was rejected.
        # The decision transaction has exited, so its rollback cannot erase this audit.
        try:
            await _audit_denial(principal, approval_id)
        except SQLAlchemyError:
            raise HTTPException(503, "Approval temporarily unavailable") from None
        if isinstance(exc, HTTPException):
            raise
        raise HTTPException(409, "Approval intent or authority changed") from None
    except (SessionAuthorityUnavailable, SQLAlchemyError):
        raise HTTPException(503, "Approval temporarily unavailable") from None
