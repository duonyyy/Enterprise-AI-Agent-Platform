"""Contract and hostile admission boundaries, no real parser or provider calls."""

import hashlib
import io
import json
import zipfile
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
import yaml
from agent_contracts.knowledge import schema, validate_knowledge
from control_api.modules.knowledge.api.cursors import binding, decode, encode
from control_api.modules.knowledge.api.multipart import parse_upload
from control_api.modules.knowledge.api.router import router
from control_api.modules.knowledge.dto.validation import inspect_bytes, metadata_plan, revision
from control_api.modules.knowledge.models.contracts import Actor, KnowledgeError


def metadata(data=b"hello", filename="note.txt", mime="text/plain"):
    return {
        "title": "Synthetic",
        "filename": filename,
        "declared_mime": mime,
        "size_bytes": len(data),
        "checksum_sha256": hashlib.sha256(data).hexdigest(),
    }


def test_canonical_operations_match_intake_and_approved_publication_routes():
    canonical = yaml.safe_load(Path("contracts/openapi/control-api.openapi.yaml").read_text())
    expected = {
        (method.upper(), path): op["operationId"]
        for path, methods in canonical["paths"].items()
        if "/knowledge/" in path
        for method, op in methods.items()
        if method in ("get", "post", "put", "patch", "delete")
    }
    actual = {(method, r.path): r.operation_id for r in router.routes for method in r.methods}
    assert actual == expected
    assert sum(path.endswith(("/search", "/source")) for _, path in actual) == 2
    assert {"KnowledgeVersionPage", "KnowledgeLifecycle"} <= set(schema()["$defs"])


@pytest.mark.parametrize(
    ("filename", "mime", "data", "code"),
    [
        ("bad.exe", "text/plain", b"x", "unsupported_format"),
        ("../bad.txt", "text/plain", b"x", "invalid_request"),
        ("x\u202etxt.txt", "text/plain", b"x", "invalid_request"),
        ("x.txt", "text/plain", b"\xff", "invalid_encoding"),
        ("x.txt", "text/plain", b"\x00x", "invalid_encoding"),
        ("x.txt", "text/plain", b"   ", "empty_document"),
        ("x.txt", "text/plain", b"%PDF-test", "mime_mismatch"),
        ("x.pdf", "application/pdf", b"not pdf", "mime_mismatch"),
        ("x.pdf", "application/pdf", b"%PDF-1.7", "corrupt_document"),
        (
            "x.docx",
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            b"not zip",
            "mime_mismatch",
        ),
    ],
)
def test_hostile_admission(filename, mime, data, code):
    m = metadata(data, filename, mime)
    with pytest.raises(KnowledgeError) as exc:
        metadata_plan(m)
        inspect_bytes(data, m)
    assert exc.value.code == code


@pytest.mark.parametrize("ext", [".txt", ".md", ".pdf", ".docx", ".pptx"])
def test_five_exact_extensions_pin_admission_plan_without_claiming_processing(ext):
    from control_api.modules.knowledge.dto.validation import MIMES

    m = metadata(filename="file" + ext, mime=MIMES[ext][0])
    plan = metadata_plan(m)
    validate_knowledge("AdmissionPlan", plan)
    assert plan["leaf_formats"] == (["pdf_text", "pdf_ocr"] if ext == ".pdf" else [ext[1:]])
    assert "weights" not in plan


def test_multipart_roundtrip_rejects_duplicate_parts_and_preserves_crlf():
    data = b"hello\r\n"
    m = metadata(data)
    request = httpx.Request(
        "POST",
        "http://fixture/upload",
        files={
            "metadata": (None, json.dumps(m), "application/json"),
            "file": ("client-name.txt", data, "text/plain"),
        },
    )
    body = request.read()
    assert parse_upload(request.headers["content-type"], body) == (m, data)
    boundary = request.headers["content-type"].split("boundary=")[1].encode()
    forged = body.replace(b'name="file"', b'name="metadata"')
    with pytest.raises(KnowledgeError):
        parse_upload(request.headers["content-type"], forged)
    assert boundary in body


def test_archive_budget_and_embedded_macros_rejected_without_extraction():
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as z:
        for name in (
            "[Content_Types].xml",
            "_rels/.rels",
            "word/document.xml",
            "word/vbaProject.bin",
        ):
            z.writestr(name, b"<fixture/>")
    data = stream.getvalue()
    m = metadata(
        data, "x.docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    )
    with pytest.raises(KnowledgeError, match="unsupported_content"):
        inspect_bytes(data, m)


@pytest.mark.parametrize(
    ("value", "status"),
    [
        (None, 428),
        ("r1", 400),
        ('"r0"', 400),
        ('W/"r1"', 400),
        ("*", 400),
        ('"r9223372036854775808"', 400),
    ],
)
def test_revision_preconditions(value, status):
    with pytest.raises(KnowledgeError) as exc:
        revision(value)
    assert exc.value.status == status


def test_cursor_binds_actor_scope_filter_and_signature():
    a = Actor(uuid4(), uuid4(), uuid4())
    scope = binding(a, "documents:base:false")
    position = ("2026-12-04T00:00:00+00:00", str(uuid4()))
    cursor = encode("synthetic-secret", scope, position)
    assert decode("synthetic-secret", scope, cursor) == position
    with pytest.raises(KnowledgeError, match="not_found"):
        decode("synthetic-secret", scope + "other", cursor)
    with pytest.raises(KnowledgeError):
        decode("synthetic-secret", scope, cursor[:-3] + "xxx")
