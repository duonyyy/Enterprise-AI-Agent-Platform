from typing import Literal

from platform_common.principal import AuthenticatedPrincipal

_APPROVER_BY_RISK = {"read": "operator", "write": "operator", "high_impact": "owner"}


def can_review_approval(
    principal: AuthenticatedPrincipal,
    *,
    initiator_id: str,
    risk: str,
    required_role: str,
    permission: Literal["approval:read", "approval:decide"],
) -> bool:
    return (
        not principal.is_service_account
        and principal.user_id != initiator_id
        and _APPROVER_BY_RISK.get(risk) == required_role
        and principal.roles == [required_role]
        and (permission in principal.permissions or "approval:*" in principal.permissions)
    )
