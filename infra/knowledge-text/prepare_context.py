"""Copy reviewed pure core and exactly three verified local assets into the build.

Run with the repository Python environment and an explicit, preprovisioned E5
snapshot. Never download weights, load remote code, or copy private documents.
"""

from __future__ import annotations

import argparse
import hashlib
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "apps/jobs-worker/src"))
sys.path.insert(0, str(ROOT / "libs/python/platform-common/src"))

from jobs_worker.knowledge.text_adapters import TOKENIZER_ASSETS
from platform_common.e5_identity import EMBEDDING_REVISION


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--snapshot", type=Path, required=True)
    args = parser.parse_args()
    snapshot = args.snapshot.resolve()
    if snapshot.name != EMBEDDING_REVISION:
        raise ValueError("tokenizer_revision_mismatch")
    verified = {}
    for name, (size, digest) in TOKENIZER_ASSETS.items():
        with (snapshot / name).open("rb") as stream:
            data = stream.read(size + 1)
        if len(data) != size or hashlib.sha256(data).hexdigest() != digest:
            raise ValueError("tokenizer_asset_mismatch")
        verified[name] = data
    target = Path(__file__).resolve().parent
    shutil.copy2(ROOT / "infra/parser-runtime/build_runtime.py", target / "build_runtime.py")
    assets = target / "assets" / EMBEDDING_REVISION
    assets.mkdir(parents=True, exist_ok=True)
    for name, data in verified.items():
        (assets / name).write_bytes(data)
    code = target / "code"
    for package in ("jobs_worker", "jobs_worker/knowledge", "platform_common"):
        (code / package).mkdir(parents=True, exist_ok=True)
        (code / package / "__init__.py").write_text("")
    for name in ("text_core", "text_adapters", "markdown_adapter", "chunking"):
        shutil.copy2(
            ROOT / "apps/jobs-worker/src/jobs_worker/knowledge" / (name + ".py"),
            code / "jobs_worker/knowledge" / (name + ".py"),
        )
    shutil.copy2(
        ROOT / "libs/python/platform-common/src/platform_common/e5_identity.py",
        code / "platform_common/e5_identity.py",
    )


if __name__ == "__main__":
    main()
