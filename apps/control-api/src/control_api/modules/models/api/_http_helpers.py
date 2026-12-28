"""HTTP helpers and exception translation for the Models API."""

from __future__ import annotations

import logging

from control_api.core.errors import RepositoryUnavailableError
from control_api.core.http_helpers import (
    extract_correlation_ids,
    parse_uuid_param,
)
from control_api.modules.models.models.errors import (
    ModelAccessDeniedError,
    ModelConfigConflictError,
    ModelConfigDatabaseUnavailableError,
    ModelConfigNotFoundError,
    ModelConfigValidationError,
)
from fastapi import HTTPException, status
from sqlalchemy.exc import SQLAlchemyError

logger = logging.getLogger(__name__)

__all__ = ["extract_correlation_ids", "parse_uuid_param", "translate_model_error"]


def translate_model_error(exc: Exception) -> HTTPException:
    if isinstance(exc, ModelConfigNotFoundError):
        return HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": exc.code, "message": exc.message},
        )
    if isinstance(exc, ModelConfigConflictError):
        return HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": exc.code, "message": exc.message},
        )
    if isinstance(exc, ModelConfigValidationError):
        return HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={"code": exc.code, "message": exc.message},
        )
    if isinstance(exc, ModelAccessDeniedError):
        return HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": exc.code, "message": exc.message},
        )
    if isinstance(exc, (ModelConfigDatabaseUnavailableError, RepositoryUnavailableError, SQLAlchemyError)):
        return HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={"code": "database_unavailable", "message": "Model database service temporarily unavailable"},
        )
    return HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail={"code": "internal_error", "message": "An unexpected error occurred"},
    )
