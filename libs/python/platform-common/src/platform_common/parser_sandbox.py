"""Binary parser boundary. No host subprocess fallback is permitted.

The production backend is deliberately unavailable until the sandbox ADR is
accepted. A bounded coroutine is not proof of PID/RSS/network isolation.
"""

import hashlib
from dataclasses import dataclass
from typing import Protocol


class ParserSandboxUnavailable(RuntimeError):
    """The parser sandbox has not been approved and qualified."""


@dataclass(frozen=True, slots=True)
class ParserLimits:
    wall_time_seconds: int
    cpu_seconds: int
    memory_bytes: int
    temp_bytes: int
    output_bytes: int
    pids: int

    def __post_init__(self) -> None:
        if (
            min(
                self.wall_time_seconds,
                self.cpu_seconds,
                self.memory_bytes,
                self.temp_bytes,
                self.output_bytes,
                self.pids,
            )
            <= 0
        ):
            raise ValueError("Parser limits must all be positive")


class ParserSandbox(Protocol):
    """Adapter identity/config is server-pinned; documents never supply argv.

    A qualified backend must enforce no network/credentials, non-root,
    read-only input/rootfs, all limits and process-tree kill on cancellation.
    Windows development may use an owned Linux container backend; that backend
    and its exact executable/assets still require approval and qualification.
    """

    async def extract(self, original: bytes, limits: ParserLimits) -> bytes: ...


class DisabledParserSandbox:
    async def extract(self, original: bytes, limits: ParserLimits) -> bytes:
        raise ParserSandboxUnavailable("Binary parser sandbox approval required")


def validate_parser_output(output: bytes, *, limit_bytes: int, expected_sha256: str) -> None:
    """Hard output bound and integrity check; IR validation is a separate gate."""
    if limit_bytes <= 0 or not output or len(output) > limit_bytes:
        raise ValueError("Parser output byte limit")
    if hashlib.sha256(output).hexdigest() != expected_sha256:
        raise ValueError("Parser output integrity mismatch")
