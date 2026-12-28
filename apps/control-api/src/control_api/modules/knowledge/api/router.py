"""08-B control routes; processing, publication and retrieval are separate capabilities."""

import asyncio
import json
from collections.abc import AsyncIterator, Callable, Coroutine
from typing import Annotated, cast
from uuid import UUID, uuid4

from agent_contracts.knowledge_indexing import IndexArtifact, Publication, PublishRequest
from agent_contracts.knowledge_retrieval import SearchRequest
from control_api.core.auth import (
    SessionWorkspaceContext,
    get_current_authenticated_user,
    verify_csrf_or_origin,
)
from control_api.core.settings import settings
from control_api.modules.knowledge.api.cursors import binding, decode, encode
from control_api.modules.knowledge.api.dependencies import context, get_objects, get_repository
from control_api.modules.knowledge.api.multipart import parse_upload
from control_api.modules.knowledge.dto.validation import idempotency_key, revision, validate
from control_api.modules.knowledge.models.contracts import Actor, KnowledgeError, Payload
from control_api.modules.knowledge.repositories.index_verifier import PublicationIndexVerifier
from control_api.modules.knowledge.repositories.publication import PublicationRepository
from control_api.modules.knowledge.repositories.repository import KnowledgeRepository
from control_api.modules.knowledge.repositories.retrieval import RetrievalRepository
from control_api.modules.knowledge.repositories.storage import KnowledgeObjects
from control_api.modules.knowledge.services.intake import IntakeService
from control_api.modules.knowledge.services.maintenance import MaintenanceService
from control_api.modules.knowledge.services.publication import PublicationService
from control_api.modules.knowledge.services.retrieval import RetrievalService
from control_api.modules.knowledge.services.retry import RetryService
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from platform_common.ingest_authority import (
    IngestAuthorityDenied,
    SessionAuthorityUnavailable,
    SessionBinding,
)
from platform_common.ingest_sessions import RedisIngestSessionAuthority
from platform_common.knowledge_index import QdrantVectorIndex
from platform_common.knowledge_types import RetrievalUnavailable
from platform_common.object_contracts import (
    RunDataIntegrityError,
    RunDataStorageUnavailableError,
    RunDataValidationError,
)
from pydantic import JsonValue
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from starlette.requests import ClientDisconnect


class KnowledgeRoute(APIRoute):
    def get_route_handler(self) -> Callable[[Request], Coroutine[object, object, Response]]:
        original = super().get_route_handler()

        async def handler(request: Request) -> Response:
            request_id = str(uuid4())
            try:
                if not settings.knowledge_intake_enabled:
                    raise KnowledgeError("backend_unavailable", 503)
                if request.method not in ("GET", "HEAD", "OPTIONS"):
                    verify_csrf_or_origin(request)
                result = await original(request)
                result.headers["X-Content-Type-Options"] = "nosniff"
                result.headers["Cache-Control"] = "no-store"
                result.headers["X-Request-ID"] = request_id
                return result
            except KnowledgeError as exc:
                code, status = exc.code, exc.status
            except (RunDataIntegrityError, RunDataValidationError):
                code, status = "index_integrity", 409
            except IngestAuthorityDenied:
                code, status = "authority_denied", 403
            except (
                SessionAuthorityUnavailable,
                RetrievalUnavailable,
                RunDataStorageUnavailableError,
            ):
                code, status = "backend_unavailable", 503
            except HTTPException as exc:
                status = exc.status_code
                code = {
                    401: "unauthenticated",
                    403: "forbidden",
                    404: "not_found",
                    422: "invalid_request",
                    503: "backend_unavailable",
                }.get(status, "invalid_request")
            except (RequestValidationError, ValueError, TypeError, UnicodeError):
                code, status = "invalid_request", 422
            except IntegrityError as exc:
                sqlstate = getattr(exc.orig, "sqlstate", None)
                code, status = (
                    ("idempotency_hash_conflict", 409)
                    if sqlstate == "23505"
                    else ("invalid_request", 422)
                )
            except (SQLAlchemyError, TimeoutError, ClientDisconnect):
                code, status = "backend_unavailable", 503
            denied_actor = getattr(request.state, "knowledge_actor", None)
            if status in (403, 404) and isinstance(denied_actor, Actor):
                try:
                    denial_repository = request.state.knowledge_repository
                    await denial_repository.record_denied(denied_actor, code)
                except SQLAlchemyError:
                    code, status = "backend_unavailable", 503
            headers = {"Cache-Control": "no-store", "X-Request-ID": request_id}
            if status in (409, 429, 503):
                headers["Retry-After"] = "2"
            if status == 401:
                headers["WWW-Authenticate"] = "Bearer"
            return JSONResponse(
                status_code=status,
                headers=headers,
                content={
                    "detail": {"code": code, "message": code.replace("_", " ")},
                    "request_id": request_id,
                },
            )

        return handler


router = APIRouter(
    prefix="/v1/workspaces/{workspace_id}/knowledge", tags=["knowledge"], route_class=KnowledgeRoute
)


async def publication_service(
    repo: Annotated[KnowledgeRepository, Depends(get_repository)],
    objects: Annotated[KnowledgeObjects, Depends(get_objects)],
) -> AsyncIterator[PublicationService]:
    if not settings.knowledge_publication_enabled or not settings.knowledge_qdrant_url:
        raise KnowledgeError("backend_unavailable", 503)
    # The collection comes from the verified SQL plan per operation; no caller URL/collection.
    sessions = RedisIngestSessionAuthority(settings.redis_url)

    class ScopedVerifier:
        async def verify(self, artifact: IndexArtifact, chunks: tuple[Payload, ...]) -> None:
            with QdrantVectorIndex(
                url=settings.knowledge_qdrant_url,
                collection=artifact.plan.collection,
                api_key=settings.knowledge_qdrant_api_key.get_secret_value() or None,
                timeout_seconds=5,
            ) as selected:
                await PublicationIndexVerifier(selected).verify(artifact, chunks)

    try:
        yield PublicationService(PublicationRepository(repo), objects, ScopedVerifier(), sessions)
    finally:
        await sessions.aclose()


@router.get("/document-versions/{version_id}/preview", operation_id="review_knowledge_version")
async def review_version(
    version_id: UUID,
    request: Request,
    ctx: Annotated[SessionWorkspaceContext, Depends(context)],
    service: Annotated[PublicationService, Depends(publication_service)],
    offset: Annotated[int, Query(ge=0, lt=10000)] = 0,
    limit: Annotated[int, Query(ge=1, le=20)] = 20,
) -> JSONResponse:
    async with asyncio.timeout(settings.knowledge_publication_timeout_seconds), _publications:
        result = await service.review(actor(ctx), version_id, offset=offset, limit=limit)
    return JSONResponse(result, headers={"ETag": f'"r{result["revision"]}"'})


@router.post(
    "/document-versions/{version_id}/publish",
    response_model=Publication,
    operation_id="publish_knowledge_version",
)
async def publish_version(
    version_id: UUID,
    data: PublishRequest,
    request: Request,
    ctx: Annotated[SessionWorkspaceContext, Depends(context)],
    service: Annotated[PublicationService, Depends(publication_service)],
) -> Publication:
    if len(request.headers.getlist("if-match")) > 1:
        raise KnowledgeError("invalid_request", 400)
    expected = revision(request.headers.get("if-match"))
    async with asyncio.timeout(settings.knowledge_publication_timeout_seconds), _publications:
        if data.compaction_annotations is not None:
            return await service.publish(
                actor(ctx), version_id, expected, data.compaction_annotations
            )
        return await service.publish(actor(ctx), version_id, expected)


Repo = Annotated[KnowledgeRepository, Depends(get_repository)]
Context = Annotated[SessionWorkspaceContext, Depends(context)]
Objects = Annotated[KnowledgeObjects, Depends(get_objects)]
_uploads = asyncio.Semaphore(settings.knowledge_upload_concurrency)
_publications = asyncio.Semaphore(settings.knowledge_upload_concurrency)


def actor(ctx: SessionWorkspaceContext) -> Actor:
    p = ctx.principal
    session = ctx.session_user.session_data
    binding = (
        None
        if session is None
        else SessionBinding(
            session.session_id,
            UUID(p.user_id),
            session.issuer,
            session.subject,
            session.rotation_version,
        )
    )
    return Actor(UUID(p.tenant_id), UUID(p.workspace_id), UUID(p.user_id), binding)


async def bounded_body(request: Request, maximum: int) -> bytes:
    length = request.headers.get("content-length")
    if length is not None and (not length.isdigit() or int(length) > maximum):
        raise KnowledgeError("parser_limit", 413)
    result = bytearray()
    async for chunk in request.stream():
        if len(result) + len(chunk) > maximum:
            raise KnowledgeError("parser_limit", 413)
        result.extend(chunk)
    return bytes(result)


async def json_body(request: Request, schema_name: str) -> Payload:
    if request.headers.get("content-type", "").split(";")[0].strip() != "application/json":
        raise KnowledgeError("invalid_request", 415)
    data = json.loads(await bounded_body(request, 16384))
    validate(schema_name, data)
    return cast(Payload, data)


def page_args(request: Request, a: Actor, resource: str) -> tuple[int, tuple[str, str] | None, str]:
    limit = int(request.query_params.get("limit", "20"))
    if not 1 <= limit <= 100:
        raise KnowledgeError("invalid_request", 400)
    scope = binding(a, resource)
    pos = decode(
        settings.jwt_secret_key.get_secret_value(), scope, request.query_params.get("cursor")
    )
    return limit, pos, scope


def page(items: list[Payload], limit: int, scope: str, *, grants: bool = False) -> Payload:
    cursor = None
    if len(items) > limit:
        last = items[limit - 1]
        cursor = encode(
            settings.jwt_secret_key.get_secret_value(),
            scope,
            ("" if grants else str(last["created_at"]), str(last["id"])),
        )
    return {"items": cast(list[JsonValue], items[:limit]), "next_cursor": cursor}


def etag(response: Response, value: int | JsonValue) -> None:
    response.headers["ETag"] = f'"r{value}"'


@router.post("/bases", status_code=201, operation_id="create_base")
async def create_base(request: Request, response: Response, ctx: Context, repo: Repo) -> Payload:
    result = await repo.create_base(actor(ctx), await json_body(request, "BaseCreate"))
    etag(response, result["revision"])
    return result


@router.get("/bases", operation_id="list_bases")
async def list_bases(request: Request, ctx: Context, repo: Repo) -> Payload:
    a = actor(ctx)
    limit, pos, scope = page_args(request, a, "bases")
    return page(await repo.list_bases(a, limit, pos), limit, scope)


@router.get("/bases/{base_id}", operation_id="get_base")
async def get_base(base_id: UUID, response: Response, ctx: Context, repo: Repo) -> Payload:
    result = await repo.get_base(actor(ctx), base_id)
    etag(response, result["revision"])
    return result


@router.patch("/bases/{base_id}", operation_id="update_base")
async def update_base(
    base_id: UUID, request: Request, response: Response, ctx: Context, repo: Repo
) -> Payload:
    expected = revision(request.headers.get("if-match"))
    result = await repo.update_base(
        actor(ctx), base_id, await json_body(request, "BaseUpdate"), expected
    )
    etag(response, result["revision"])
    return result


@router.get("/bases/{base_id}/grants", operation_id="list_grants")
async def list_grants(
    base_id: UUID, request: Request, response: Response, ctx: Context, repo: Repo
) -> Payload:
    a = actor(ctx)
    limit, pos, scope = page_args(request, a, f"grants:{base_id}")
    rows, rev = await repo.grants(a, base_id, limit, pos[1] if pos else None)
    etag(response, rev)
    return page(rows, limit, scope, grants=True)


@router.put("/bases/{base_id}/grants", operation_id="put_grant")
async def put_grant(
    base_id: UUID, request: Request, response: Response, ctx: Context, repo: Repo
) -> Payload:
    expected = revision(request.headers.get("if-match"))
    result, created, rev = await repo.put_grant(
        actor(ctx), base_id, await json_body(request, "GrantRequest"), expected
    )
    response.status_code = 201 if created else 200
    etag(response, rev)
    return result


@router.delete("/bases/{base_id}/grants/{grant_id}", status_code=204, operation_id="revoke_grant")
async def revoke_grant(
    base_id: UUID, grant_id: UUID, request: Request, ctx: Context, repo: Repo
) -> Response:
    rev = await repo.revoke_grant(
        actor(ctx), base_id, grant_id, revision(request.headers.get("if-match"))
    )
    return Response(status_code=204, headers={"ETag": f'"r{rev}"'})


@router.get("/bases/{base_id}/documents", operation_id="list_document_controls")
async def list_documents(base_id: UUID, request: Request, ctx: Context, repo: Repo) -> Payload:
    a = actor(ctx)
    deleted = request.query_params.get("include_deleted", "false")
    if deleted not in ("true", "false"):
        raise KnowledgeError("invalid_request", 400)
    limit, pos, scope = page_args(request, a, f"documents:{base_id}:{deleted}")
    return page(await repo.documents(a, base_id, limit, pos, deleted == "true"), limit, scope)


@router.get("/documents/{document_id}", operation_id="get_document_control")
async def get_document(document_id: UUID, response: Response, ctx: Context, repo: Repo) -> Payload:
    result = await repo.document(actor(ctx), document_id)
    etag(response, result["revision"])
    return result


@router.get("/documents/{document_id}/versions", operation_id="list_knowledge_versions")
async def list_versions(
    document_id: UUID,
    request: Request,
    response: Response,
    ctx: Context,
    repo: Repo,
) -> Payload:
    try:
        limit = int(request.query_params.get("limit", "20"))
    except ValueError:
        raise KnowledgeError("invalid_request", 400) from None
    if not 1 <= limit <= 100 or set(request.query_params) - {"limit", "cursor"}:
        raise KnowledgeError("invalid_request", 400)
    if len(request.query_params.multi_items()) != len(request.query_params):
        raise KnowledgeError("invalid_request", 400)
    result = await repo.versions(
        actor(ctx),
        document_id,
        limit,
        request.query_params.get("cursor"),
        settings.jwt_secret_key.get_secret_value(),
    )
    etag(response, result["revision"])
    return result


@router.get("/documents/{document_id}/lifecycle", operation_id="get_knowledge_lifecycle")
async def document_lifecycle(
    document_id: UUID, response: Response, ctx: Context, repo: Repo
) -> Payload:
    result = await repo.lifecycle(actor(ctx), document_id)
    etag(response, result["revision"])
    return result


@router.delete("/documents/{document_id}", operation_id="delete_knowledge_document")
async def delete_document(
    document_id: UUID,
    request: Request,
    response: Response,
    ctx: Context,
    repo: Repo,
) -> Payload:
    if len(request.headers.getlist("if-match")) > 1 or await bounded_body(request, 1):
        raise KnowledgeError("invalid_request", 400)
    result = await repo.delete_document(
        actor(ctx), document_id, revision(request.headers.get("if-match"))
    )
    etag(response, result["revision"])
    return result


@router.post("/documents/{document_id}/restore", operation_id="restore_knowledge_document")
async def restore_document(
    document_id: UUID,
    request: Request,
    response: Response,
    ctx: Context,
    service: Annotated[PublicationService, Depends(publication_service)],
) -> Payload:
    if len(request.headers.getlist("if-match")) > 1:
        raise KnowledgeError("invalid_request", 400)
    expected = revision(request.headers.get("if-match"))
    await json_body(request, "KnowledgeRestoreRequest")
    async with asyncio.timeout(settings.knowledge_publication_timeout_seconds), _publications:
        result = await service.restore(actor(ctx), document_id, expected)
    etag(response, result["revision"])
    return result


async def upload(
    request: Request,
    ctx: SessionWorkspaceContext,
    repo: KnowledgeRepository,
    objects: KnowledgeObjects,
    base_id: UUID | None,
    document_id: UUID | None,
) -> Payload:
    a = actor(ctx)
    key = idempotency_key(request.headers.get("idempotency-key"))
    resolved = await repo.authorize_upload(a, base_id, document_id)
    if _uploads.locked():
        raise KnowledgeError("quota_exceeded", 429)
    async with _uploads, asyncio.timeout(settings.knowledge_upload_timeout_seconds):
        body = await bounded_body(request, 26214400 + 20480)
        metadata, data = parse_upload(request.headers.get("content-type", ""), body)

        async def recheck() -> None:
            await get_current_authenticated_user(request, request.headers.get("authorization"))

        result = await IntakeService(repo, objects).upload(
            a, resolved, document_id, key, metadata, data, recheck
        )
        if result["receipt_phase"] in ("failed", "expired"):
            raise KnowledgeError(str(result["error_code"]), 409)
        return result


@router.post("/bases/{base_id}/documents", status_code=202, operation_id="upload_document")
async def upload_document(
    base_id: UUID, request: Request, ctx: Context, repo: Repo, objects: Objects
) -> Payload:
    return await upload(request, ctx, repo, objects, base_id, None)


@router.post("/documents/{document_id}/versions", status_code=202, operation_id="upload_version")
async def upload_version(
    document_id: UUID, request: Request, ctx: Context, repo: Repo, objects: Objects
) -> Payload:
    return await upload(request, ctx, repo, objects, None, document_id)


@router.get("/bases/{base_id}/upload-receipt", operation_id="lookup_upload_receipt")
async def lookup_receipt(base_id: UUID, request: Request, ctx: Context, repo: Repo) -> Payload:
    return await repo.receipt(
        actor(ctx), base_id=base_id, key=idempotency_key(request.headers.get("idempotency-key"))
    )


@router.get("/document-versions/{version_id}/receipt", operation_id="get_receipt")
async def get_receipt(version_id: UUID, ctx: Context, repo: Repo) -> Payload:
    return await repo.receipt(actor(ctx), version_id=version_id)


@router.get("/ingestion-jobs/{job_id}", operation_id="get_job")
async def get_job(job_id: UUID, ctx: Context, repo: Repo) -> Payload:
    return await repo.job(actor(ctx), job_id)


@router.post(
    "/document-versions/{version_id}/ingest", status_code=202, operation_id="retry_knowledge_ingest"
)
async def retry_ingest(
    version_id: UUID, request: Request, ctx: Context, repo: Repo, objects: Objects
) -> Payload:
    if (
        len(request.headers.getlist("if-match")) > 1
        or len(request.headers.getlist("idempotency-key")) > 1
    ):
        raise KnowledgeError("invalid_request", 400)
    expected = revision(request.headers.get("if-match"))
    key = idempotency_key(request.headers.get("idempotency-key"))
    body = await json_body(request, "KnowledgeRetryRequest")
    return await RetryService(repo, objects).retry(
        actor(ctx), version_id, expected, key, str(body["reason"])
    )


@router.post(
    "/document-versions/{version_id}/rebuild-index",
    status_code=202,
    operation_id="rebuild_knowledge_index",
)
async def rebuild_index(version_id: UUID, request: Request, ctx: Context, repo: Repo) -> Payload:
    if not settings.knowledge_rebuild_enabled:
        raise KnowledgeError("backend_unavailable", 503)
    if (
        len(request.headers.getlist("if-match")) > 1
        or len(request.headers.getlist("idempotency-key")) > 1
    ):
        raise KnowledgeError("invalid_request", 400)
    expected = revision(request.headers.get("if-match"))
    key = idempotency_key(request.headers.get("idempotency-key"))
    await json_body(request, "KnowledgeRestoreRequest")
    return await MaintenanceService(repo).rebuild(actor(ctx), version_id, expected, key)


@router.get("/maintenance/operations/{operation_id}", operation_id="get_knowledge_maintenance")
async def maintenance_operation(operation_id: UUID, ctx: Context, repo: Repo) -> Payload:
    return await MaintenanceService(repo).operation(actor(ctx), operation_id)


_retrievals = asyncio.Semaphore(2)


async def retrieval_service(
    request: Request, repo: Repo, objects: Objects
) -> AsyncIterator[RetrievalService]:
    if not settings.knowledge_retrieval_enabled:
        raise KnowledgeError("backend_unavailable", 503)
    sessions = RedisIngestSessionAuthority(settings.redis_url)
    try:
        yield RetrievalService(
            RetrievalRepository(repo),
            objects,
            sessions,
            getattr(request.app.state, "knowledge_gateway", None),
            settings.knowledge_qdrant_url,
            settings.knowledge_qdrant_api_key.get_secret_value() or None,
        )
    finally:
        await sessions.aclose()


@router.post("/bases/{base_id}/search", operation_id="search_knowledge_base")
async def search_base(
    base_id: UUID,
    request: Request,
    ctx: Context,
    service: Annotated[RetrievalService, Depends(retrieval_service)],
) -> JSONResponse:
    async with asyncio.timeout(settings.knowledge_retrieval_timeout_seconds), _retrievals:
        if request.query_params:
            raise KnowledgeError("invalid_request", 422)
        if request.headers.get("content-type", "").split(";")[0].strip() != "application/json":
            raise KnowledgeError("invalid_request", 415)
        data = SearchRequest.model_validate_json(await bounded_body(request, 65536))
        try:
            return JSONResponse(await service.search(actor(ctx), base_id, data))
        except RetrievalUnavailable as exc:
            if str(exc) in {"qdrant_request_unconfirmed", "retrieval_bm25_dependency_missing"}:
                raise KnowledgeError("backend_unavailable", 503) from None
            raise KnowledgeError("index_integrity", 409) from None
        except (ValueError, TypeError, KeyError):
            raise KnowledgeError("index_integrity", 409) from None


@router.get("/document-versions/{version_id}/source", operation_id="open_knowledge_source")
async def open_source(
    version_id: UUID,
    chunk_id: UUID,
    request: Request,
    ctx: Context,
    service: Annotated[RetrievalService, Depends(retrieval_service)],
) -> JSONResponse:
    if len(request.query_params.multi_items()) != 1:
        raise KnowledgeError("invalid_request", 422)
    async with asyncio.timeout(settings.knowledge_retrieval_timeout_seconds), _retrievals:
        try:
            return JSONResponse(await service.source(actor(ctx), version_id, chunk_id))
        except (ValueError, TypeError, KeyError):
            raise KnowledgeError("index_integrity", 409) from None
