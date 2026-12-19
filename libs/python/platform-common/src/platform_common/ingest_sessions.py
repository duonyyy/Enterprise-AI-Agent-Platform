"""Read-only CT-025 Redis adapter for Knowledge; no touch, rotation or host clock fallback."""

from __future__ import annotations

import json
from time import monotonic

from pydantic import JsonValue
from redis.asyncio import Redis
from redis.exceptions import RedisError

from platform_common.ingest_authority import (
    IngestAuthorityDenied,
    SessionAuthorityUnavailable,
    SessionBinding,
    SessionEvidence,
    utc_epoch,
)


def _session_pairs(pairs: list[tuple[str, JsonValue]]) -> dict[str, JsonValue]:
    result: dict[str, JsonValue] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate_session_field")
        result[key] = value
    return result


class RedisIngestSessionAuthority:
    def __init__(self, url: str) -> None:
        self._client = Redis.from_url(
            url, decode_responses=True, socket_timeout=1, socket_connect_timeout=1
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def verify(self, binding: SessionBinding) -> SessionEvidence:
        # Age includes the Redis round trip, not merely time since response.
        observed = monotonic()
        try:
            async with self._client.pipeline(transaction=True) as pipe:
                pipe.get(f"revocation:session:{binding.session_id}")
                pipe.get(f"revocation:user:{binding.user_id}")
                pipe.get(f"auth:session:{binding.session_id}")
                pipe.time()
                revoked, cutoff, raw, server_time = await pipe.execute()
        except (RedisError, OSError):
            raise SessionAuthorityUnavailable("session_store_unavailable") from None
        except UnicodeError:
            # Corrupt authoritative bytes must not retain decoder previews in
            # the exception chain or escape as an unexpected worker error.
            raise IngestAuthorityDenied("parent_session_denied") from None
        try:
            if not isinstance(raw, str) or len(raw.encode()) > 16384:
                raise ValueError
            state = json.loads(raw, object_pairs_hook=_session_pairs)
            now = int(server_time[0])
            if not isinstance(state, dict) or (revoked is not None and int(revoked) >= now):
                raise ValueError
            for key in ("created_at", "idle_expires_at", "absolute_expires_at", "rotation_version"):
                if type(state.get(key)) is not int or state[key] < 1:
                    raise ValueError
            if (
                state.get("session_id") != binding.session_id
                or state.get("user_id") != str(binding.user_id)
                or state.get("issuer") != binding.issuer
                or state.get("subject") != binding.subject
                or state["rotation_version"] != binding.rotation_version
                or (cutoff is not None and state["created_at"] <= int(cutoff))
                or not state["created_at"]
                <= now
                < min(state["idle_expires_at"], state["absolute_expires_at"])
            ):
                raise ValueError
            result = SessionEvidence(
                binding,
                utc_epoch(state["idle_expires_at"]),
                utc_epoch(state["absolute_expires_at"]),
                observed,
            )
            result.require_fresh()
            return result
        except (ValueError, TypeError, KeyError, IndexError, OverflowError, RecursionError):
            raise IngestAuthorityDenied("parent_session_denied") from None
