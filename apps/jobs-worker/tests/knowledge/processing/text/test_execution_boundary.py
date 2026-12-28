"""Pure wire/composition denials; these do not qualify a runtime image."""

import json
import unicodedata
from importlib.metadata import version
from uuid import uuid4

import pytest
from jobs_worker.knowledge.container_journal import ContainerJournal, ContainerJournalError
from jobs_worker.knowledge.text_sandbox import TextSandboxError, decode_preparation
from jobs_worker.worker import JobWorker


@pytest.mark.parametrize(
    "fault",
    [
        "scope_hash",
        "format",
        "unicode",
        "dependencies",
        "bool_offset",
        "gap",
        "extra",
        "duplicate",
        "raw_reason",
    ],
)
def test_fixed_runner_wire_rejects_unbound_or_malformed_data(fault):
    data = {
        "revision": 1,
        "format": "txt",
        "original_sha256": "1" * 64,
        "unicode_data_version": unicodedata.unidata_version,
        "dependencies": {
            k: version(k) for k in ("markdown-it-py", "regex", "tokenizers", "transformers")
        },
        "text": "body",
        "transformations": [],
        "blocks": [
            {"span": [0, 4], "kind": "text", "heading_path": [], "lines": None, "table_rows": []}
        ],
        "chunks": [{"span": [0, 4], "context": "", "token_count": 5}],
    }
    if fault == "scope_hash":
        data["original_sha256"] = "2" * 64
    elif fault == "format":
        data["format"] = "md"
    elif fault == "unicode":
        data["unicode_data_version"] = "unknown"
    elif fault == "dependencies":
        data["dependencies"] = {}
    elif fault == "bool_offset":
        data["blocks"][0]["span"][0] = False
    elif fault == "gap":
        data["blocks"][0]["span"][0] = 1
    elif fault == "extra":
        data["execute"] = "untrusted"
    elif fault == "raw_reason":
        data = {"error": "body SECRET"}
    raw = json.dumps(data).encode()
    if fault == "duplicate":
        raw = raw.replace(b'"revision": 1', b'"revision": 1,"revision": 1')
    with pytest.raises(TextSandboxError, match="^text_output_(invalid|binding_mismatch)$"):
        decode_preparation(raw, original_sha256="1" * 64, format="txt")


def test_current_text_environment_flag_requires_trusted_composition(monkeypatch):
    monkeypatch.setenv("KNOWLEDGE_TEXT_PROCESSING_ENABLED", "true")
    monkeypatch.setenv("KNOWLEDGE_PDF_TEXT_PROCESSING_ENABLED", "false")
    monkeypatch.setenv("RUN_WORKER_EXECUTION_ENABLED", "false")
    with pytest.raises(
        RuntimeError, match="Text processing requires trusted execution-host resources"
    ):
        JobWorker.from_environment()


def test_text_journal_survives_new_adapter_and_cannot_select_pdf_identity(tmp_path):
    path = (tmp_path / "journal.json").resolve()
    image = "sha256:" + "1" * 64
    owner = uuid4().hex
    original = ContainerJournal(path, image_id=image, name_prefix="eap-c2")
    assert original.acquire() is None
    original.write("eap-c2-" + owner, owner, created=True)
    original.close()
    other = ContainerJournal(path, image_id=image)
    try:
        with pytest.raises(ContainerJournalError, match="container_journal_invalid"):
            other.acquire()
    finally:
        other.close()
    current = ContainerJournal(path, image_id=image, name_prefix="eap-c2")
    assert current.acquire()["owner"] == owner
    current.clear()
    current.close()
