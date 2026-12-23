"""Workspace governance for Knowledge content hold."""

from uuid import UUID

from control_api.core.audit import AuditEventWrite, write_audit_event
from control_api.modules.knowledge.api.router import (
    Context,
    KnowledgeRoute,
    Repo,
    actor,
    etag,
    json_body,
)
from control_api.modules.knowledge.dto.validation import revision, validate
from control_api.modules.knowledge.models.contracts import KnowledgeError, Payload
from fastapi import APIRouter, Request, Response
from sqlalchemy import text
from sqlalchemy.engine import RowMapping

router = APIRouter(
    prefix="/v1/workspaces/{workspace_id}/governance",
    tags=["governance"],
    route_class=KnowledgeRoute,
)

POLICY_SCOPE = """
    WHERE tenant_id=:tenant_id AND workspace_id=:workspace_id AND data_class='knowledge_content'
"""
POLICY = "SELECT legal_hold,revision FROM governance.retention_policies" + POLICY_SCOPE


def policy_view(row: RowMapping) -> Payload:
    result: Payload = {
        "data_class": "knowledge_content",
        "retention_days": 30,
        "legal_hold": bool(row["legal_hold"]),
        "revision": int(row["revision"]),
    }
    validate("KnowledgeRetentionPolicy", result)
    return result


@router.get("/retention-policies/knowledge_content", operation_id="get_knowledge_content_hold")
async def get_policy(response: Response, ctx: Context, repo: Repo) -> Payload:
    principal = actor(ctx)
    async with repo.transaction(principal) as (session, role):
        if role != "owner":
            raise KnowledgeError("forbidden", 403)
        row = (await session.execute(text(POLICY), principal.params())).mappings().one_or_none()
        if row is None:
            raise KnowledgeError("not_found", 404)
        result = policy_view(row)
    etag(response, result["revision"])
    return result


@router.put("/retention-policies/knowledge_content", operation_id="put_knowledge_content_hold")
async def put_policy(request: Request, response: Response, ctx: Context, repo: Repo) -> Payload:
    if_match = request.headers.getlist("if-match")
    if_none_match = request.headers.getlist("if-none-match")
    if (
        len(if_match) > 1
        or len(if_none_match) > 1
        or (if_none_match and (if_match or if_none_match != ["*"]))
    ):
        raise KnowledgeError("invalid_request", 400)
    creating = bool(if_none_match)
    expected = None if creating else revision(if_match[0] if if_match else None)
    data = await json_body(request, "KnowledgeRetentionUpdate")
    principal = actor(ctx)
    conflict = False
    async with repo.transaction(principal) as (session, role):
        if role != "owner":
            raise KnowledgeError("forbidden", 403)
        params = {**principal.params(), "hold": data["legal_hold"]}
        await session.execute(
            text("SELECT governance.lock_knowledge_retention(:tenant_id,:workspace_id)"), params
        )
        row = (await session.execute(text(POLICY + " FOR UPDATE"), params)).mappings().one_or_none()
        if creating and row is not None:
            raise KnowledgeError("revision_stale", 412)
        if not creating:
            if row is None:
                raise KnowledgeError("not_found", 404)
            if expected is None or row["revision"] != expected:
                raise KnowledgeError("revision_stale", 412)
        old_hold = row["legal_hold"] if row is not None else None
        if data["legal_hold"] is True:
            conflict = (
                await session.execute(
                    text("""
                SELECT EXISTS (SELECT 1 FROM knowledge.documents
                    WHERE tenant_id=:tenant_id AND workspace_id=:workspace_id
                      AND purge_claim_id IS NOT NULL AND purged_at IS NULL)
            """),
                    params,
                )
            ).scalar_one()
        if not conflict and creating:
            row = (
                (
                    await session.execute(
                        text("""
                INSERT INTO governance.retention_policies (tenant_id,workspace_id,data_class,retention_days,legal_hold)
                VALUES(:tenant_id,:workspace_id,'knowledge_content',30,:hold) RETURNING legal_hold,revision
            """),
                        params,
                    )
                )
                .mappings()
                .one()
            )
            response.status_code = 201
        elif not conflict and row is not None and old_hold != data["legal_hold"]:
            row = (
                (
                    await session.execute(
                        text(
                            "UPDATE governance.retention_policies SET legal_hold=:hold,revision=revision+1"
                            + POLICY_SCOPE
                            + " RETURNING legal_hold,revision"
                        ),
                        params,
                    )
                )
                .mappings()
                .one()
            )
        if conflict or creating or old_hold != data["legal_hold"]:
            await write_audit_event(
                session,
                AuditEventWrite(
                    tenant_id=principal.tenant_id,
                    workspace_id=principal.workspace_id,
                    actor_subject=str(principal.user_id),
                    action="governance.knowledge_content.hold",
                    resource_type="workspace",
                    resource_id=str(principal.workspace_id),
                    outcome="denied" if conflict else "succeeded",
                    reason_code="purge_in_progress" if conflict else None,
                    details_redacted={
                        "change_ref": str(UUID(str(data["change_ref"]))),
                        "before": old_hold,
                        "requested": data["legal_hold"],
                        "revision": row["revision"] if row is not None else None,
                    },
                ),
            )
        if not conflict and row is not None:
            result = policy_view(row)
    if conflict:
        raise KnowledgeError("purge_in_progress", 409)
    etag(response, result["revision"])
    return result
