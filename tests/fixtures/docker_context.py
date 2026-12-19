"""Use the explicitly selected Docker context in parent and child test processes."""

import os
import subprocess
from functools import cache


@cache
def docker_context() -> str:
    configured = os.environ.get("DOCKER_CONTEXT")
    if configured:
        return configured
    return subprocess.check_output(["docker", "context", "show"], text=True, timeout=10).strip()
