"""Restore hash-pinned test resources explicitly before offline Knowledge tests.

Release assets contain synthetic gold, licensed tokenizer/traineddata bytes and
the previously tested immutable Docker images. No runtime downloads occur in jobs.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import urllib.request
import zipfile
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[1]
MANIFEST = ROOT / "tests/fixtures/knowledge-ci-resources.json"
TOKENIZER_IMAGES = {
    "text": "C2_TEXT_EVIDENCE_DIR",
    "office": "C3_OFFICE_EVIDENCE_DIR",
}


def download(url: str, destination: Path, size: int, digest: str) -> None:
    if destination.exists():
        if destination.stat().st_size == size and file_digest(destination) == digest:
            return
        raise ValueError(f"Existing resource hash mismatch: {destination.name}")
    temporary = destination.with_suffix(destination.suffix + ".partial")
    observed = hashlib.sha256()
    total = 0
    try:
        with urllib.request.urlopen(url, timeout=120) as response, temporary.open("wb") as out:
            while chunk := response.read(1048576):
                total += len(chunk)
                if total > size:
                    raise ValueError("Resource exceeds pinned size")
                observed.update(chunk)
                out.write(chunk)
        if total != size or observed.hexdigest() != digest:
            raise ValueError(f"Downloaded resource hash mismatch: {destination.name}")
        temporary.replace(destination)
    finally:
        temporary.unlink(missing_ok=True)


def file_digest(path: Path) -> str:
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def restore_data(archive: Path, files: list[dict[str, object]], root: Path) -> None:
    with zipfile.ZipFile(archive) as source:
        names = [entry.filename for entry in source.infolist()]
        if len(names) != len(set(names)) or set(names) != {row["path"] for row in files}:
            raise ValueError("Unexpected or duplicate resource entries")
        for row in files:
            name, size, digest = str(row["path"]), int(row["bytes"]), str(row["sha256"])
            relative = PurePosixPath(name)
            if relative.is_absolute() or ".." in relative.parts or "\\" in name:
                raise ValueError("Unsafe resource path")
            if not name.startswith(("artifacts/step08c", "artifacts/evidence/step08c-ci-inputs/")):
                raise ValueError("Resource outside fixture directories")
            destination = root.joinpath(*relative.parts)
            if not destination.resolve().is_relative_to(root.resolve()):
                raise ValueError("Resource path escapes workspace")
            entry = source.getinfo(name)
            if entry.file_size != size or size > 32 * 1048576:
                raise ValueError("Unexpected resource entry size")
            content = source.read(entry)
            if hashlib.sha256(content).hexdigest() != digest:
                raise ValueError("Resource entry hash mismatch")
            if destination.exists():
                if destination.read_bytes() != content:
                    raise ValueError(f"Existing fixture differs: {name}")
            else:
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_bytes(content)


def build_tokenizer_images(docker: list[str], evidence: Path) -> dict[str, str]:
    snapshot = ROOT / "artifacts/step08c2-assets/614241f622f53c4eeff9890bdc4f31cfecc418b3"
    subprocess.run(
        [
            sys.executable,
            str(ROOT / "infra/knowledge-office/prepare_context.py"),
            "--snapshot",
            str(snapshot),
        ],
        check=True,
    )
    evidence.mkdir(parents=True, exist_ok=True)
    images = {}
    for name, key in TOKENIZER_IMAGES.items():
        iidfile = evidence / f"{name}.iid"
        iidfile.unlink(missing_ok=True)
        subprocess.run(
            [*docker, "build", "--iidfile", str(iidfile), str(ROOT / f"infra/knowledge-{name}")],
            check=True,
        )
        identity = iidfile.read_text(encoding="utf-8").strip()
        observed = subprocess.check_output(
            [*docker, "image", "inspect", "--format", "{{.Id}}", identity],
            text=True,
            timeout=30,
        ).strip()
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", observed):
            raise ValueError("Invalid rebuilt Docker image identity")
        images[key] = observed
    return images


def prepare(
    cache: Path, *, context: str, load_images: bool = True, rebuild_tokenizer_images: bool = False
) -> dict[str, str]:
    if rebuild_tokenizer_images and not load_images:
        raise ValueError("Rebuilding tokenizer images requires Docker image loading")
    manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
    cache.mkdir(parents=True, exist_ok=True)
    base = (
        "https://github.com/duonyyy/Enterprise-AI-Agent-Platform/releases/download/"
        + manifest["release"]
        + "/"
    )
    docker = ["docker", "--context", context]
    for asset in manifest["assets"]:
        if rebuild_tokenizer_images and asset["name"] in ("text.tar.gz", "office.tar.gz"):
            continue
        path = cache / asset["name"]
        print("Verifying", path.name, flush=True)
        download(base + asset["name"], path, asset["bytes"], asset["sha256"])
        if "image" in asset:
            if not load_images:
                continue
            subprocess.run([*docker, "load", "--input", str(path)], check=True)
            observed = subprocess.check_output(
                [*docker, "image", "inspect", "--format", "{{.Id}}", asset["image"]],
                text=True,
                timeout=30,
            ).strip()
            if observed != asset["image"]:
                raise ValueError("Loaded Docker image identity differs")
        else:
            restore_data(path, manifest["files"], ROOT)
    evidence = ROOT / "artifacts/evidence/step08c-ci"
    rebuilt_images = {}
    if rebuild_tokenizer_images:
        evidence = evidence.with_name("step08c-ci-rebuilt-tokenizers")
        rebuilt_images = build_tokenizer_images(docker, evidence)
    env = {"DOCKER_CONTEXT": context, "HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1"}
    for key, resource in manifest["evidence"].items():
        directory = evidence / resource["directory"]
        directory.mkdir(parents=True, exist_ok=True)
        image = resource["image"]
        if key in rebuilt_images:
            image = {**image, "Id": rebuilt_images[key]}
        (directory / "image.json").write_text(json.dumps(image), encoding="utf-8")
        env[key] = str(directory)
    env["C6_GOLD_DIR"] = str(ROOT / "artifacts/evidence/step08c-ci-inputs/gold")
    env["C6_EVIDENCE_DIR"] = str(evidence / "c6")
    for font in (
        Path("C:/Windows/Fonts/arial.ttf"),
        Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
    ):
        if font.is_file():
            env["C4_GOLD_FONT_FILE"] = str(font)
            break
    if "C4_GOLD_FONT_FILE" not in env:
        raise ValueError("A local Unicode test font must be provisioned")
    for value in env.values():
        if "\n" in value or "\r" in value:
            raise ValueError("Invalid environment value")
    return env


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--context", required=True)
    parser.add_argument("--cache", type=Path, default=ROOT / "artifacts/knowledge-ci-downloads")
    parser.add_argument("--env-json", type=Path)
    parser.add_argument("--rebuild-tokenizer-images", action="store_true")
    args = parser.parse_args()
    env = prepare(
        args.cache,
        context=args.context,
        rebuild_tokenizer_images=args.rebuild_tokenizer_images,
    )
    if github_env := os.environ.get("GITHUB_ENV"):
        with Path(github_env).open("a", encoding="utf-8") as target:
            target.writelines(f"{key}={value}\n" for key, value in env.items())
    if args.env_json:
        args.env_json.write_text(json.dumps(env, indent=2), encoding="utf-8")
    print("Verified Knowledge test resources restored", flush=True)


if __name__ == "__main__":
    main()
