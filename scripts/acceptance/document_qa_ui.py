"""Owned continuous UI rehearsal. No paid lane is authorized by default."""

import argparse
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parents[2]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--execute", action="store_true")
    parser.add_argument("--live", action="store_true")
    args = parser.parse_args()
    if args.live:
        sys.path.insert(0, str(ROOT))
        from tests.helpers.step09c_ui_authority import load_approval

        load_approval(ROOT)  # Block before reading a key or sending any count request.
    values = dotenv_values(ROOT / ".env")
    snapshot = values.get("E5_MODEL_SNAPSHOT") or os.environ.get("E5_MODEL_SNAPSHOT", "")
    if not snapshot or not (Path(snapshot) / "model.safetensors").is_file():
        raise SystemExit("BLOCKED: pinned offline E5 snapshot missing")
    if not args.execute:
        return 0
    parent = ROOT / "artifacts/evidence/step09c-ui-review-20261226"
    attempts = parent / ("live" if args.live else "controlled")
    attempts.mkdir(parents=True, exist_ok=True)
    # Preserve each failure, configuration and browser evidence; never overwrite a rehearsal.
    index = 1
    while (attempts / f"attempt-{index:02d}").exists():
        index += 1
    evidence = attempts / f"attempt-{index:02d}"
    evidence.mkdir()
    source_paths = subprocess.check_output(["git", "ls-files", "-z"], cwd=ROOT).decode().split("\0")
    source_paths += (
        subprocess.check_output(
            ["git", "ls-files", "--others", "--exclude-standard", "-z"], cwd=ROOT
        )
        .decode()
        .split("\0")
    )
    manifest = {
        p: hashlib.sha256((ROOT / p).read_bytes()).hexdigest()
        for p in sorted(set(source_paths))
        if p and (ROOT / p).is_file()
    }
    (evidence / "source-before.json").write_text(json.dumps(manifest, indent=2), encoding="utf8")
    env = {
        **os.environ,
        "DOCKER_CONTEXT": "desktop-linux",
        "E5_MODEL_SNAPSHOT": snapshot,
        "HF_HUB_OFFLINE": "1",
        "TRANSFORMERS_OFFLINE": "1",
        "STEP09C_UI_EVIDENCE": str(evidence),
        "MODEL_LIVE_API_KEY": "",
        "STEP09A_LIVE_GEMINI": "0",
        "RUN_LIVE_MODEL_TESTS": "0",
        "STEP09C_UI_LIVE": "0",
    }
    if args.live:
        if not values.get("MODEL_LIVE_API_KEY"):
            raise SystemExit("BLOCKED: locally provisioned scoped Gemini key missing")
        env.update(
            STEP09C_UI_LIVE="1",
            RUN_LIVE_MODEL_TESTS="1",
            MODEL_LIVE_API_KEY=values["MODEL_LIVE_API_KEY"],
            MODEL_LIVE_PROVIDER="gemini",
            MODEL_LIVE_MODEL="gemini-3.5-flash-lite",
            MODEL_LIVE_BASE_URL="https://generativelanguage.googleapis.com/v1beta/openai",
            MODEL_LIVE_MAX_CALLS="1",
            MODEL_LIVE_MAX_USD="0.02",
        )
    with (evidence / "pytest.log").open("wb") as log:
        return subprocess.call(
            [
                sys.executable,
                "-m",
                "pytest",
                "tests/integration/knowledge/indexing/test_index_publication.py::test_real_c_handoff_to_index_review_and_publish[continuous_ui]",
                "-q",
                "--tb=short",
                f"--junitxml={evidence / 'acceptance.xml'}",
            ],
            cwd=ROOT,
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
        )


if __name__ == "__main__":
    raise SystemExit(main())
