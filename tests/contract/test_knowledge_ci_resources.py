"""Regression checks for clean-checkout resource restoration and hash enforcement."""

import hashlib
import importlib.util
import json
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location(
    "prepare_knowledge_ci", ROOT / "scripts/prepare_knowledge_ci.py"
)
assert spec and spec.loader
provision = importlib.util.module_from_spec(spec)
spec.loader.exec_module(provision)


def fixture_archive(tmp_path, name="artifacts/step08c5-gold/sample.png", content=b"fixture"):
    archive = tmp_path / "fixtures.zip"
    with zipfile.ZipFile(archive, "w") as target:
        target.writestr(name, content)
    row = {"path": name, "bytes": len(content), "sha256": hashlib.sha256(content).hexdigest()}
    return archive, row


def test_restore_is_exact_idempotent_and_keeps_existing_different_fixture(tmp_path):
    archive, row = fixture_archive(tmp_path)
    workspace = tmp_path / "workspace"
    provision.restore_data(archive, [row], workspace)
    provision.restore_data(archive, [row], workspace)
    destination = workspace / row["path"]
    assert destination.read_bytes() == b"fixture"
    destination.write_bytes(b"different")
    with pytest.raises(ValueError, match="Existing fixture differs"):
        provision.restore_data(archive, [row], workspace)
    assert destination.read_bytes() == b"different"


@pytest.mark.parametrize(
    "name", ["../outside", "/outside", "artifacts/step08c5-gold/../../outside", ".env"]
)
def test_restore_rejects_paths_outside_fixture_directories(tmp_path, name):
    archive, row = fixture_archive(tmp_path, name)
    with pytest.raises(ValueError):
        provision.restore_data(archive, [row], tmp_path / "workspace")


def test_restore_rejects_corrupt_fixture_before_writing(tmp_path):
    archive, row = fixture_archive(tmp_path)
    row["sha256"] = "0" * 64
    with pytest.raises(ValueError, match="hash mismatch"):
        provision.restore_data(archive, [row], tmp_path / "workspace")
    assert not (tmp_path / "workspace" / row["path"]).exists()


def test_download_checks_existing_asset_before_using_it(tmp_path):
    path = tmp_path / "resource.zip"
    path.write_bytes(b"bad")
    with pytest.raises(ValueError, match="Existing resource hash mismatch"):
        provision.download("https://example.invalid", path, 3, "0" * 64)


def test_manifest_preserves_published_ocr_image_identities():
    manifest = json.loads(provision.MANIFEST.read_text())
    resources = json.loads((ROOT / "infra/knowledge-ocr/qualified-resources.json").read_text())
    images = {entry["image"] for entry in manifest["assets"] if "image" in entry}
    assert {resources[k] for k in ("pdf_image", "english_image", "vietnamese_image")} <= images
    assert all(len(entry["sha256"]) == 64 and entry["bytes"] > 0 for entry in manifest["assets"])


def test_pdf_profile_bytes_match_the_qualified_runtime_pin():
    from jobs_worker.knowledge.pdf_sandbox import PDF_CONFIG_SHA256

    raw = (ROOT / "infra/knowledge-pdf/qualification-profile.json").read_bytes()
    assert hashlib.sha256(raw).hexdigest() == PDF_CONFIG_SHA256
