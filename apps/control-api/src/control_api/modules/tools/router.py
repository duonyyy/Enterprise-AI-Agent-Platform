"""Tool management only. Request validation never echoes raw tool payloads."""

from typing import Annotated
from uuid import UUID

from agent_contracts.tool_spec import CreateGrant, CreateTool, Document, parse_tool_body
from control_api.core.auth import verify_csrf_or_origin
from control_api.core.dependencies import CurrentUser, DBSession
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from sqlalchemy.exc import SQLAlchemyError

from .registry import Registry

router = APIRouter(prefix="/v1/workspaces/{workspace_id}/tools", tags=["tools"])
type Limit = Annotated[int, Query(ge=1, le=100)]
type Cursor = Annotated[str | None, Query(max_length=512)]


async def registry(
    workspace_id: UUID, principal: CurrentUser, session: DBSession, response: Response
):
    if str(workspace_id) != str(principal.workspace_id) or not principal.roles:
        raise HTTPException(403, "Permission denied")
    response.headers["Cache-Control"] = "no-store"
    try:
        yield Registry(session, principal)
    except SQLAlchemyError:
        raise HTTPException(503, "Registry unavailable") from None


RegistryDep = Annotated[Registry, Depends(registry)]


async def read_document(request: Request) -> Document:
    verify_csrf_or_origin(request)
    if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
        raise HTTPException(422, "JSON required")
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > 65536:
            raise HTTPException(413, "Body too large")
        raw.extend(chunk)
    try:
        return parse_tool_body(bytes(raw))
    except ValueError:
        raise HTTPException(422, "Invalid JSON") from None


@router.get("")
async def list_tools(repo: RegistryDep, limit: Limit = 25, cursor: Cursor = None) -> Document:
    return await repo.page("tools", None, limit, cursor)


@router.post("")
async def create_tool(request: Request, response: Response, repo: RegistryDep) -> Document:
    try:
        tool = CreateTool.model_validate(await read_document(request))
        item, created = await repo.create(tool)
    except ValueError:
        raise HTTPException(422, "Invalid tool") from None
    response.status_code = 201 if created else 200
    return item


@router.get("/{tool_id}/versions")
async def list_tool_versions(
    tool_id: UUID, repo: RegistryDep, limit: Limit = 25, cursor: Cursor = None
) -> Document:
    return await repo.page("tool_versions", tool_id, limit, cursor)


@router.post("/{tool_id}/versions")
async def publish_tool_version(
    tool_id: UUID, request: Request, response: Response, repo: RegistryDep
) -> Document:
    try:
        item, created = await repo.publish(tool_id, await read_document(request))
    except ValueError:
        raise HTTPException(422, "Invalid version") from None
    response.status_code = 201 if created else 200
    return item


@router.get("/{tool_id}/grants")
async def list_grants(
    tool_id: UUID, repo: RegistryDep, response: Response, limit: Limit = 25, cursor: Cursor = None
) -> Document:
    page, tag = await repo.grant_page(tool_id, limit, cursor)
    response.headers["ETag"] = tag
    return page


@router.post("/{tool_id}/grants")
async def create_grant(
    tool_id: UUID, repo: RegistryDep, request: Request, response: Response
) -> Document:
    try:
        payload = CreateGrant.model_validate(await read_document(request))
    except ValueError:
        raise HTTPException(422, "Invalid grant") from None
    grant_id, response.status_code, response.headers["ETag"] = await repo.mutate(
        tool_id, request.headers.get("if-match"), payload
    )
    return {"id": grant_id}


@router.delete("/{tool_id}/grants/{grant_id}", status_code=204)
async def revoke_grant(
    tool_id: UUID, grant_id: UUID, repo: RegistryDep, request: Request, response: Response
) -> None:
    verify_csrf_or_origin(request)
    async for chunk in request.stream():
        if chunk:
            raise HTTPException(422, "Unexpected body")
    _, _, response.headers["ETag"] = await repo.mutate(
        tool_id, request.headers.get("if-match"), grant_id
    )
