"""Explicit malformed credentials cannot select a different cookie identity."""

import asyncio
from unittest.mock import patch

import pytest
from control_api.core.auth import get_current_authenticated_user
from control_api.core.settings import settings
from control_api.modules.identity.services.session_service import session_manager
from fastapi import HTTPException, Request


@pytest.mark.parametrize(
    "authorization", ["Basic invalid", "Bearer", "", "invalid", "Bearer invalid"]
)
def test_user_auth_rejects_explicit_invalid_header_before_cookie_verification(authorization):
    request = Request(
        {
            "type": "http",
            "headers": [(b"cookie", f"{settings.session_cookie_name}=synthetic-cookie".encode())],
        }
    )
    with (
        patch.object(session_manager, "verify_session_token") as cookie,
        pytest.raises(HTTPException) as error,
    ):
        asyncio.run(get_current_authenticated_user(request, authorization))
    assert error.value.status_code == 401
    cookie.assert_not_called()
