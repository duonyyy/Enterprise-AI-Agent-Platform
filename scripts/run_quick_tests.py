"""Run the quick Python suite with the same isolated settings used for verification."""

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TEST_ROOTS = (
    "tests/contract",
    "tests/security",
    "tests/unit",
    "apps/control-api/tests",
    "apps/agent-runtime/tests",
    "apps/jobs-worker/tests",
)


def main() -> int:
    env = {
        **os.environ,
        "ENVIRONMENT": "test",
        "DATABASE_URL": "postgresql+psycopg://platform_app:test-fixture-only@127.0.0.1:1/unit_imports_only",
        "JWT_SECRET_KEY": "ci-jwt-secret-key-at-least-32-characters-long",
        "JWT_ISSUER": "http://localhost:8080/realms/enterprise",
        "JWT_AUDIENCE": "enterprise-control-api",
        "RUNTIME_JWT_SECRET": "ci-runtime-jwt-secret-at-least-32-characters",
        "RUNTIME_JWT_ISSUER": "http://localhost:8080/realms/enterprise",
        "REDIS_URL": "redis://localhost:6379/0",
        "MODEL_GATEWAY_CONFIG_PATH": "",
        "RUN_LIVE_MODEL_TESTS": "0",
        "RUN_LOCAL_QWEN_CONTEXT": "0",
        "HF_HUB_OFFLINE": "1",
        "TRANSFORMERS_OFFLINE": "1",
        "KNOWLEDGE_RETRIEVAL_ENABLED": "false",
        "KNOWLEDGE_REBUILD_ENABLED": "false",
        "KNOWLEDGE_PUBLICATION_ENABLED": "false",
        "KNOWLEDGE_TEXT_PROCESSING_ENABLED": "false",
        "KNOWLEDGE_PDF_TEXT_PROCESSING_ENABLED": "false",
        "KNOWLEDGE_OFFICE_PROCESSING_ENABLED": "false",
        "KNOWLEDGE_PDF_OCR_PROCESSING_ENABLED": "false",
    }
    return subprocess.run(
        [sys.executable, "-m", "pytest", *TEST_ROOTS, "-q", "--tb=short", *sys.argv[1:]],
        cwd=ROOT,
        env=env,
        check=False,
    ).returncode


if __name__ == "__main__":
    raise SystemExit(main())
