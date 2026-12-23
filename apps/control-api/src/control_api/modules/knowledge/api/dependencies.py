"""Composition boundary using current active-session IAM and shared storage."""

from collections.abc import AsyncIterator
from typing import Annotated
from uuid import UUID

from agent_contracts.knowledge_processing import parse_processing
from control_api.core.auth import (
    AuthenticatedUserContext,
    SessionWorkspaceContext,
    get_current_authenticated_user,
    get_current_session_workspace_context,
)
from control_api.core.database import AsyncSessionLocal
from control_api.core.settings import settings
from control_api.modules.knowledge.models.contracts import Actor, KnowledgeError
from control_api.modules.knowledge.models.processing import ProcessingAdmission
from control_api.modules.knowledge.repositories.repository import KnowledgeRepository
from control_api.modules.knowledge.repositories.storage import KnowledgeObjects
from fastapi import Depends, Request
from platform_common.object_store import S3SigV4ObjectStore


def get_repository(request: Request) -> KnowledgeRepository:
    if (
        settings.knowledge_pdf_text_processing_enabled
        and settings.knowledge_pdf_ocr_processing_enabled
    ):
        raise KnowledgeError("backend_unavailable", 503)
    processing = None
    if settings.knowledge_text_processing_enabled:
        processing = getattr(request.app.state, "knowledge_processing_admission", None)
        if not isinstance(processing, ProcessingAdmission):
            raise KnowledgeError("backend_unavailable", 503)
    pdf_processing = None
    if settings.knowledge_pdf_text_processing_enabled:
        pdf_processing = getattr(request.app.state, "knowledge_pdf_processing_admission", None)
        if not isinstance(pdf_processing, ProcessingAdmission) or pdf_processing.extensions != (
            ".pdf",
        ):
            raise KnowledgeError("backend_unavailable", 503)
        if (
            parse_processing("ProfilePin", pdf_processing.profile_bytes, limit_bytes=65536)["ocr"]
            is not None
        ):
            raise KnowledgeError("backend_unavailable", 503)
    if settings.knowledge_pdf_ocr_processing_enabled:
        pdf_processing = getattr(request.app.state, "knowledge_pdf_ocr_processing_admission", None)
        if (
            not isinstance(pdf_processing, ProcessingAdmission)
            or pdf_processing.extensions != (".pdf",)
            or parse_processing("ProfilePin", pdf_processing.profile_bytes, limit_bytes=65536)[
                "ocr"
            ]
            is None
        ):
            raise KnowledgeError("backend_unavailable", 503)
    office_processing = None
    if settings.knowledge_office_processing_enabled:
        office_processing = getattr(
            request.app.state, "knowledge_office_processing_admission", None
        )
        if not isinstance(
            office_processing, ProcessingAdmission
        ) or office_processing.extensions != (".docx", ".pptx"):
            raise KnowledgeError("backend_unavailable", 503)
    return KnowledgeRepository(
        AsyncSessionLocal,
        processing,
        pdf_processing,
        office_processing,
        track_writes=settings.knowledge_purge_tracking_enabled,
    )


async def context(
    request: Request,
    workspace_id: str,
    auth_user: Annotated[AuthenticatedUserContext, Depends(get_current_authenticated_user)],
    repo: Annotated[KnowledgeRepository, Depends(get_repository)],
) -> SessionWorkspaceContext:
    # Close the IAM transaction before reading the upload or contacting S3.
    async with repo.factory() as session, session.begin():
        ctx = await get_current_session_workspace_context(workspace_id, auth_user, session)
    request.state.knowledge_actor = Actor(
        UUID(ctx.principal.tenant_id), UUID(ctx.principal.workspace_id), UUID(ctx.principal.user_id)
    )
    request.state.knowledge_repository = repo
    return ctx


async def get_objects() -> AsyncIterator[KnowledgeObjects]:
    store = S3SigV4ObjectStore(
        endpoint=settings.s3_endpoint,
        access_key=settings.s3_access_key.get_secret_value(),
        secret_key=settings.s3_secret_key.get_secret_value(),
        bucket=settings.s3_bucket,
        region=settings.s3_region,
        timeout_seconds=settings.s3_timeout_seconds,
    )
    try:
        yield KnowledgeObjects(store)
    finally:
        await store.aclose()
