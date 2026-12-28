"""Shared HTTP parameter and correlation helpers for Agents and Models."""

from __future__ import annotations

from uuid import UUID

from fastapi import HTTPException, Request, status


def extract_correlation_ids(request: Request) -> tuple[str | None, str | None]:
    """Extract x-request-id and x-trace-id correlation headers."""
    request_id = request.headers.get("x-request-id")
    trace_id = request.headers.get("x-trace-id") or request.headers.get("traceparent")
    return request_id, trace_id


def parse_uuid_param(param_value: str, param_name: str) -> UUID:
    """Validate and parse a UUID string parameter, raising 422 if malformed."""
    try:
        return UUID(param_value)
    except (ValueError, TypeError) as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={
                "code": "invalid_identifier",
                "message": f"Parameter '{param_name}' must be a valid UUID",
            },
        ) from exc
