"""09-C owned fixtures. Live spending needs the separate, consumed batch authority."""

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from evals.document_qa import identity, load_dataset


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--execute", action="store_true")
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--recovery", action="store_true")
    parser.add_argument(
        "--recovery-case", choices=["receipt_end", "cancel_end", "deleted_source_end"]
    )
    args = parser.parse_args()
    if args.live and args.recovery:
        raise SystemExit("Crash injection is controlled-only")
    if args.recovery_case and not args.recovery:
        raise SystemExit("A focused recovery case needs --recovery")
    values = dotenv_values(ROOT / ".env")
    snapshot = values.get("E5_MODEL_SNAPSHOT") or os.environ.get("E5_MODEL_SNAPSHOT", "")
    if not snapshot or not (Path(snapshot) / "model.safetensors").is_file():
        raise SystemExit("Provisioned offline E5 snapshot missing")
    load_dataset()
    evidence = (
        ROOT
        / "artifacts/evidence/step09c-20261226"
        / (
            "live"
            if args.live
            else ("rag-recovery-" + args.recovery_case)
            if args.recovery_case
            else "rag-recovery"
            if args.recovery
            else "controlled"
        )
    )
    evidence.mkdir(parents=True, exist_ok=True)
    if args.live and not values.get("MODEL_LIVE_API_KEY"):
        raise SystemExit("Missing local key (redacted)")
    if args.live and (evidence / "09c-authorization-started.json").exists():
        raise SystemExit("09-C batch already started. No automatic rerun/reset permitted")
    (evidence / "preflight-identity.json").write_text(
        json.dumps(identity(), indent=2), encoding="utf8"
    )
    if not args.execute:
        print(json.dumps({"status": "PRECHECK_PASS", "provider_requests": 0, **identity()}))
        return 0
    env = {
        **os.environ,
        "DOCKER_CONTEXT": "desktop-linux",
        "E5_MODEL_SNAPSHOT": snapshot,
        "STEP09C_EVAL": "1",
        "STEP09A_BROWSER_EVIDENCE": str(evidence),
        "HF_HUB_OFFLINE": "1",
        "TRANSFORMERS_OFFLINE": "1",
        "STEP09A_LIVE_GEMINI": "1" if args.live else "0",
        "STEP09C_RECOVERY_ONLY": "1" if args.recovery else "0",
        "STEP09C_RECOVERY_SCENARIO": args.recovery_case or "",
    }
    if args.live:
        env.update(
            MODEL_LIVE_API_KEY=values["MODEL_LIVE_API_KEY"],
            MODEL_LIVE_PROVIDER="gemini",
            MODEL_LIVE_MODEL="gemini-3.5-flash-lite",
            MODEL_LIVE_BASE_URL="https://generativelanguage.googleapis.com/v1beta/openai",
            MODEL_LIVE_MAX_USD="0.10",
            MODEL_LIVE_MAX_CALLS="1",
            RUN_LIVE_MODEL_TESTS="1",
            STEP09C_LIVE_AUTHORITY="20261226-12calls-0.10usd",
            STEP09A_LIVE_CALL_JOURNAL=str(evidence / "unused-parent-permission.json"),
        )
    return subprocess.call(
        [
            sys.executable,
            "-m",
            "pytest",
            "tests/integration/knowledge/indexing/test_index_publication.py::test_real_c_handoff_to_index_review_and_publish[document_qa]",
            "-q",
            "--tb=short",
            f"--junitxml={evidence / 'acceptance.xml'}",
        ],
        cwd=ROOT,
        env=env,
    )


if __name__ == "__main__":
    raise SystemExit(main())
