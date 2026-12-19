"""Short-lived, principal/scope/filter-bound opaque keyset cursors."""

import base64
import hmac
import json
import time
from uuid import UUID

from control_api.modules.knowledge.dto.validation import canonical
from control_api.modules.knowledge.models.contracts import Actor, KnowledgeError


def binding(actor: Actor, resource: str) -> str:
    return f"{actor.tenant_id}:{actor.workspace_id}:{actor.user_id}:{resource}"


def encode(secret: str, scope: str, position: tuple[str, str]) -> str:
    body = canonical({"scope": scope, "position": list(position), "exp": int(time.time()) + 900})
    mac = hmac.digest(secret.encode(), body, "sha256")
    return base64.urlsafe_b64encode(body + mac).decode().rstrip("=")


def decode(secret: str, scope: str, cursor: str | None) -> tuple[str, str] | None:
    if cursor is None:
        return None
    try:
        if len(cursor) > 2048:
            raise ValueError("length")
        raw = base64.b64decode(cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True)
        body, mac = raw[:-32], raw[-32:]
        if not hmac.compare_digest(mac, hmac.digest(secret.encode(), body, "sha256")):
            raise ValueError("signature")
        data = json.loads(body)
        if data["scope"] != scope:
            raise KnowledgeError("not_found", 404)
        position = data["position"]
        if data["exp"] <= time.time() or not isinstance(position, list) or len(position) != 2:
            raise ValueError("expired")
        UUID(position[1])
        return str(position[0]), str(position[1])
    except (ValueError, KeyError, TypeError, IndexError) as exc:
        raise KnowledgeError("invalid_request", 400) from exc
