"""Reuse the unchanged C2 tokenizer build, adding only reviewed native code."""

import argparse
import hashlib
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--snapshot", type=Path, required=True)
    args = parser.parse_args()
    # C2 owns asset verification. Invoke its explicit build preparer, never a
    # script or path supplied by an uploaded document.
    import subprocess
    import sys

    subprocess.run(
        [
            sys.executable,
            str(ROOT / "infra/knowledge-text/prepare_context.py"),
            "--snapshot",
            str(args.snapshot.resolve()),
        ],
        check=True,
    )
    source = ROOT / "infra/knowledge-text"
    target = Path(__file__).resolve().parent
    snapshot = source / "assets" / args.snapshot.resolve().name
    assets = target / "assets" / snapshot.name
    assets.mkdir(parents=True, exist_ok=True)
    for path in snapshot.iterdir():
        if (
            path.name not in ("tokenizer.json", "tokenizer_config.json", "special_tokens_map.json")
            or not path.is_file()
        ):
            raise ValueError("office_build_assets_unreviewed")
        shutil.copy2(path, assets / path.name)
    modules = (
        "text_core",
        "text_adapters",
        "markdown_adapter",
        "chunking",
        "ooxml_guards",
        "ooxml_archive",
        "office_native",
        "office_parser",
    )
    allowed = {
        "jobs_worker/__init__.py",
        "jobs_worker/knowledge/__init__.py",
        "platform_common/__init__.py",
        "platform_common/e5_identity.py",
        *("jobs_worker/knowledge/" + n + ".py" for n in modules),
    }
    code = target / "code"
    if code.exists() and any(
        p.relative_to(code).as_posix() not in allowed for p in code.rglob("*") if p.is_file()
    ):
        raise ValueError("office_build_code_unreviewed")
    for package in ("jobs_worker", "jobs_worker/knowledge", "platform_common"):
        (code / package).mkdir(parents=True, exist_ok=True)
        (code / package / "__init__.py").write_bytes(b"")
    for name in ("requirements.lock", "build_runtime.py", "bake_tokenizer.py"):
        shutil.copy2(source / name, target / name)
    shutil.copy2(source / "entry.py", target / "text_entry.py")
    for name in modules:
        shutil.copy2(
            ROOT / "apps/jobs-worker/src/jobs_worker/knowledge" / (name + ".py"),
            target / "code/jobs_worker/knowledge" / (name + ".py"),
        )
    shutil.copy2(
        ROOT / "libs/python/platform-common/src/platform_common/e5_identity.py",
        code / "platform_common/e5_identity.py",
    )
    config = hashlib.sha256((target / "qualification-profile.json").read_bytes()).hexdigest()
    sandbox = ROOT / "apps/jobs-worker/src/jobs_worker/knowledge/office_sandbox.py"
    text = sandbox.read_text(encoding="utf-8")
    if "PENDING_PROFILE_HASH" in text:
        sandbox.write_text(text.replace("PENDING_PROFILE_HASH", config), encoding="utf-8")
    elif f'OFFICE_CONFIG_SHA256 = "{config}"' not in text:
        raise ValueError("office_config_source_mismatch")


if __name__ == "__main__":
    main()
