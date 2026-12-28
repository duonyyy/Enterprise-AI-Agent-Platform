"""HTTP helpers and exception translation for the Agents API."""

from __future__ import annotations

import logging

from control_api.core.errors import RepositoryUnavailableError
from control_api.core.http_helpers import (
    extract_correlation_ids,
    parse_uuid_param,
)
from control_api.modules.agents.models.errors import (
    AgentAccessDeniedError,
    AgentArchivedError,
    AgentCapabilityUnavailableError,
    AgentDatabaseUnavailableError,
    AgentDomainError,
    AgentIdempotencyConflictError,
    AgentNotFoundError,
    AgentSlugConflictError,
    AgentStaleRevisionError,
    AgentValidationError,
)
from fastapi import HTTPException, status
from sqlalchemy.exc import SQLAlchemyError

logger = logging.getLogger(__name__)

__all__ = ["extract_correlation_ids", "parse_uuid_param", "translate_agent_error"]


def translate_agent_error(exc: Exception) -> HTTPException:
    """Translate domain exceptions to standard HTTP error envelopes."""
    if isinstance(exc, AgentNotFoundError):
        return HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": exc.code, "message": exc.message},
        )

    if isinstance(exc, (AgentSlugConflictError, AgentArchivedError, AgentIdempotencyConflictError)):
        return HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": exc.code, "message": exc.message},
        )

    if isinstance(exc, AgentStaleRevisionError):
        return HTTPException(
            status_code=status.HTTP_412_PRECONDITION_FAILED,
            detail={"code": exc.code, "message": exc.message},
        )

    if isinstance(exc, AgentValidationError):
        status_code = (
            status.HTTP_400_BAD_REQUEST
            if exc.code
            in (
                "invalid_cursor",
                "invalid_if_match",
                "missing_idempotency_key",
                "invalid_idempotency_key",
            )
            else status.HTTP_422_UNPROCESSABLE_CONTENT
        )
        return HTTPException(
            status_code=status_code,
            detail={"code": exc.code, "message": exc.message},
        )

    if isinstance(exc, AgentAccessDeniedError):
        return HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": exc.code, "message": exc.message},
        )

    if isinstance(exc, AgentCapabilityUnavailableError):
        return HTTPException(
            status_code=503,
            detail={"code": exc.code, "message": "Agent publishing is not available"},
        )

    if isinstance(
        exc, (AgentDatabaseUnavailableError, RepositoryUnavailableError, SQLAlchemyError)
    ):
        return HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={"code": "service_unavailable", "message": "Service temporarily unavailable"},
        )

    if isinstance(exc, AgentDomainError):
        return HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"code": exc.code, "message": exc.message},
        )

    logger.error("Unexpected exception in agent operations (%s)", type(exc).__name__)
    return HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail={"code": "internal_error", "message": "An unexpected server error occurred"},
    )
