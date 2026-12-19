"""Bounded readiness synchronization for isolated MinIO test containers."""

from __future__ import annotations

import time
from threading import Event

from test_postgres_fixture import docker


def configure_minio_alias(container_id: str, root_secret: str) -> None:
    """Wait for alias initialization; health/ready can precede admin readiness."""
    deadline = time.monotonic() + 40
    while True:
        try:
            docker(
                "exec",
                container_id,
                "mc",
                "alias",
                "set",
                "fixture",
                "http://127.0.0.1:9000",
                "fixture_root",
                root_secret,
                timeout=max(1, min(10, int(deadline - time.monotonic()))),
            )
            return
        except RuntimeError as exc:
            if "Server not initialized yet, please try again." not in str(exc):
                raise
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RuntimeError("Owned MinIO fixture admin readiness timed out") from None
            Event().wait(min(0.3, remaining))
