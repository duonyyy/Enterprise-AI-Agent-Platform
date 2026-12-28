"""Explicit, one-generation 09-A acceptance; never load application DB credentials."""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path

from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parents[2]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--execute", action="store_true")
    args = parser.parse_args()
    values = dotenv_values(ROOT / ".env")
    names = (
        "MODEL_LIVE_PROVIDER",
        "MODEL_LIVE_MODEL",
        "MODEL_LIVE_BASE_URL",
        "MODEL_LIVE_API_KEY",
        "MODEL_LIVE_MAX_USD",
        "MODEL_LIVE_MAX_CALLS",
        "E5_MODEL_SNAPSHOT",
    )
    selected = {name: values.get(name) or "" for name in names}
    if not selected["MODEL_LIVE_API_KEY"]:
        raise SystemExit("Missing local model key (value redacted)")
    snapshot = Path(selected["E5_MODEL_SNAPSHOT"])
    if not (snapshot / "model.safetensors").is_file():
        raise SystemExit("Provisioned offline E5 snapshot missing")
    evidence = ROOT / "artifacts/evidence/step09a-gemini-20261224-onecall"
    evidence.mkdir(parents=True, exist_ok=True)
    env = {
        **os.environ,
        **selected,
        "DOCKER_CONTEXT": "desktop-linux",
        "STEP09A_BROWSER_EVIDENCE": str(evidence),
        "STEP09A_LIVE_CALL_JOURNAL": str(evidence / "generation-permission-consumed.json"),
        "STEP09A_LIVE_GEMINI": "1",
        "RUN_LIVE_MODEL_TESTS": "1",
        "HF_HUB_OFFLINE": "1",
        "TRANSFORMERS_OFFLINE": "1",
    }
    if not args.execute:
        print("PRECHECK: local key present; offline E5 available; no provider request sent")
        return 0
    if Path(env["STEP09A_LIVE_CALL_JOURNAL"]).exists():
        raise SystemExit("Generation permission consumed; automatic rerun denied")
    return subprocess.call(
        [
            sys.executable,
            "-m",
            "pytest",
            (
                "tests/integration/knowledge/indexing/test_index_publication.py::"
                "test_real_c_handoff_to_index_review_and_publish[document_qa]"
            ),
            "-q",
            "--tb=short",
            "--no-header",
            "--import-mode=importlib",
            "--override-ini=addopts=",
            f"--junitxml={evidence / 'live-acceptance.xml'}",
        ],
        cwd=ROOT,
        env=env,
    )


if __name__ == "__main__":
    raise SystemExit(main())
