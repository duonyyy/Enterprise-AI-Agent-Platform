import asyncio
import time
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from typing import Any

from fastapi import FastAPI, Request, Response, status
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from platform_common.approval_test_reader import approval_test_reader
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from control_api.core.database import engine
from control_api.core.errors import RepositoryUnavailableError
from control_api.core.settings import settings
from control_api.modules.agents.api.router import router as agents_router
from control_api.modules.approvals.lifecycle import ApprovalAccess
from control_api.modules.approvals.router import router as approvals_router
from control_api.modules.identity.api.router import router as identity_router
from control_api.modules.identity.models.errors import SessionExpiredError
from control_api.modules.knowledge.api.retention import router as knowledge_retention_router
from control_api.modules.knowledge.api.router import router as knowledge_router
from control_api.modules.mcp.api.router import router as mcp_router
from control_api.modules.models.api.router import router as models_router
from control_api.modules.skills.api.router import router as skills_router
from control_api.modules.tools.router import router as tools_router
from control_api.modules.workspaces.api.invitation_accept_router import (
    router as invitation_accept_router,
)
from control_api.modules.workspaces.api.router import router as workspaces_router


@asynccontextmanager
async def lifespan(application: FastAPI) -> AsyncIterator[None]:
    async with AsyncExitStack() as stack:
        if settings.tool_approval_test_reader is not None:
            reader, parents = await stack.enter_async_context(approval_test_reader(
                settings.tool_approval_test_reader, environment=settings.environment,
                service="control-api", redis_url=settings.redis_url,
            ))
            application.state.tool_approval_access = ApprovalAccess(reader, parents)
            stack.callback(delattr, application.state, "tool_approval_access")
        if not settings.knowledge_retrieval_enabled:
            yield
            return
        from agent_runtime.knowledge_api import RuntimeSettings, model_gateway_resources

        config = RuntimeSettings()
        if (
            not config.model_gateway_config_path
            or not config.e5_model_snapshot
            or not settings.knowledge_qdrant_url
        ):
            raise ValueError("Knowledge retrieval requires provisioned E5 and Qdrant")
        async with model_gateway_resources(config) as gateway:
            application.state.knowledge_gateway = gateway
            try:
                yield
            finally:
                del application.state.knowledge_gateway


app = FastAPI(title=settings.app_name, version="2.0.0", lifespan=lifespan)


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok", "app": settings.app_name}


@app.get("/health/live")
def health_live() -> dict[str, object]:
    return {"status": "alive", "app": settings.app_name, "timestamp": time.time()}


@app.get("/health/ready")
async def health_ready(response: Response) -> dict[str, object]:
    start = time.perf_counter()
    try:
        if (
            settings.knowledge_text_processing_enabled
            or settings.knowledge_pdf_text_processing_enabled
            or settings.knowledge_office_processing_enabled
            or settings.knowledge_pdf_ocr_processing_enabled
        ):
            from control_api.modules.knowledge.models.processing import ProcessingAdmission

            text_config = getattr(app.state, "knowledge_processing_admission", None)
            pdf_config = getattr(app.state, "knowledge_pdf_processing_admission", None)
            office_config = getattr(app.state, "knowledge_office_processing_admission", None)
            ocr_config = getattr(app.state, "knowledge_pdf_ocr_processing_admission", None)
            if (
                (
                    settings.knowledge_text_processing_enabled
                    and not isinstance(text_config, ProcessingAdmission)
                )
                or (
                    settings.knowledge_pdf_text_processing_enabled
                    and (
                        not isinstance(pdf_config, ProcessingAdmission)
                        or pdf_config.extensions != (".pdf",)
                        or pdf_config.is_pdf_ocr
                    )
                )
                or (
                    settings.knowledge_office_processing_enabled
                    and (
                        not isinstance(office_config, ProcessingAdmission)
                        or office_config.extensions != (".docx", ".pptx")
                    )
                )
                or (
                    settings.knowledge_pdf_ocr_processing_enabled
                    and (
                        settings.knowledge_pdf_text_processing_enabled
                        or not isinstance(ocr_config, ProcessingAdmission)
                        or ocr_config.extensions != (".pdf",)
                        or not ocr_config.is_pdf_ocr
                    )
                )
            ):
                response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
                return {
                    "status": "not_ready",
                    "app": settings.app_name,
                    "timestamp": time.time(),
                    "components": [
                        {
                            "name": "knowledge_processing",
                            "status": "failed",
                            "latency_ms": None,
                            "is_critical": True,
                            "message": "Knowledge processing resources are not provisioned",
                        }
                    ],
                }

        async def _check_db() -> bool:
            async with engine.connect() as conn:
                result = await conn.execute(text("SELECT 1"))
                return result.scalar() == 1

        is_ok = await asyncio.wait_for(_check_db(), timeout=1.5)
        latency_ms = round((time.perf_counter() - start) * 1000.0, 2)
        if is_ok:
            response.status_code = status.HTTP_200_OK
            return {
                "status": "ready",
                "app": settings.app_name,
                "timestamp": time.time(),
                "components": [
                    {
                        "name": "database_postgres",
                        "status": "ok",
                        "latency_ms": latency_ms,
                        "is_critical": True,
                        "message": None,
                    }
                ],
            }
    except (SQLAlchemyError, TimeoutError, RuntimeError) as exc:
        latency_ms = round((time.perf_counter() - start) * 1000.0, 2)
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        return {
            "status": "not_ready",
            "app": settings.app_name,
            "timestamp": time.time(),
            "components": [
                {
                    "name": "database_postgres",
                    "status": "failed",
                    "latency_ms": latency_ms,
                    "is_critical": True,
                    "message": f"Database readiness check failed: {type(exc).__name__}",
                }
            ],
        }

    latency_ms = round((time.perf_counter() - start) * 1000.0, 2)
    response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    return {
        "status": "not_ready",
        "app": settings.app_name,
        "timestamp": time.time(),
        "components": [
            {
                "name": "database_postgres",
                "status": "failed",
                "latency_ms": latency_ms,
                "is_critical": True,
                "message": "Database probe returned unexpected result",
            }
        ],
    }


@app.exception_handler(RepositoryUnavailableError)
async def repository_unavailable_handler(
    _request: Request,
    exc: RepositoryUnavailableError,
) -> JSONResponse:
    """Translate backing-store unavailability errors from repositories into HTTP 503."""
    return JSONResponse(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        content={"detail": str(exc)},
    )


@app.exception_handler(RequestValidationError)
async def sanitized_validation_exception_handler(
    request: Request,
    exc: RequestValidationError,
) -> JSONResponse:
    """Scrub secret invitation proof inputs from HTTP 422 validation error responses."""
    is_handoff = request.url.path.endswith("/handoff")
    sanitized: list[dict[str, Any]] = []
    for err in exc.errors():
        cleaned = dict(err)
        loc = tuple(str(part) for part in cleaned.get("loc", ()))
        if is_handoff or any(k in loc for k in ("token", "proof", "secret", "password")):
            cleaned.pop("input", None)
        sanitized.append(cleaned)
    return JSONResponse(
        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        content={"detail": jsonable_encoder(sanitized)},
    )


@app.exception_handler(SessionExpiredError)
async def session_expired_handler(
    _request: Request,
    exc: SessionExpiredError,
) -> JSONResponse:
    """Translate domain session-expiration errors into HTTP 401 Bearer challenges."""
    return JSONResponse(
        status_code=status.HTTP_401_UNAUTHORIZED,
        content={"detail": str(exc)},
        headers={"WWW-Authenticate": "Bearer"},
    )


app.include_router(identity_router)
app.include_router(invitation_accept_router)
app.include_router(workspaces_router)
app.include_router(agents_router)
app.include_router(tools_router)
app.include_router(approvals_router)
app.include_router(skills_router)
app.include_router(mcp_router)
app.include_router(models_router)
app.include_router(knowledge_router)
app.include_router(knowledge_retention_router)
