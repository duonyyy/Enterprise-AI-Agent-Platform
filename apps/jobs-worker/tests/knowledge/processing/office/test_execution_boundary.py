"""Wire/startup/contract denials, distinct from actual image qualification."""

import asyncio
import json
import time
import unicodedata
from dataclasses import asdict
from importlib.metadata import version

import pytest
from control_api.core.settings import Settings, settings
from control_api.main import app, health_ready
from fastapi import Response
from jobs_worker.knowledge.office_artifacts import OfficeLocatorIndex
from jobs_worker.knowledge.office_native import NativeOffice, OfficeUnit
from jobs_worker.knowledge.office_sandbox import OfficeSandboxError, decode_office
from jobs_worker.knowledge.text_core import PreparedText, Span, TextBlock
from jobs_worker.worker import JobWorker


def wire():
    unit = OfficeUnit(
        "office:0",
        "docx_paragraph",
        "word/document.xml",
        "body",
        paragraph=0,
        start=0,
        end=4,
        outcome="covered",
    )
    return {
        "revision": 1,
        "format": "docx",
        "original_sha256": "1" * 64,
        "unicode_data_version": unicodedata.unidata_version,
        "dependencies": {
            k: version(k) for k in ("markdown-it-py", "regex", "tokenizers", "transformers")
        },
        "text": "body",
        "transformations": [],
        "units": [asdict(unit)],
        "blocks": [
            {"span": [0, 4], "kind": "text", "heading_path": [], "lines": None, "table_rows": []}
        ],
        "chunks": [{"span": [0, 4], "context": "", "token_count": 5}],
    }


@pytest.mark.parametrize(
    "fault",
    [
        "hash",
        "format",
        "unit_id",
        "native_span",
        "missing_span",
        "missing_text",
        "mixed_kind",
        "mixed_slide",
        "extra",
        "bool",
        "duplicate",
        "raw_error",
        "dependencies",
        "unicode",
    ],
)
def test_office_wire_refuses_malformed_or_unbound_result(fault):
    data = wire()
    if fault == "hash":
        data["original_sha256"] = "2" * 64
    elif fault == "format":
        data["format"] = "pptx"
    elif fault == "unit_id":
        data["units"][0]["unit_id"] = "office:1"
    elif fault == "native_span":
        data["units"][0]["start"] = 1
    elif fault == "missing_span":
        data["units"][0]["start"] = data["units"][0]["end"] = None
    elif fault == "missing_text":
        data["units"][0]["text"] = "different"
    elif fault == "mixed_kind":
        data["units"][0]["kind"] = "pptx_shape"
    elif fault == "mixed_slide":
        data["units"][0]["slide"] = 1
    elif fault == "extra":
        data["units"][0]["execute"] = "untrusted"
    elif fault == "bool":
        data["units"][0]["paragraph"] = True
    elif fault == "raw_error":
        data = {"error": "synthetic document secret should never echo"}
    elif fault == "dependencies":
        data["dependencies"] = {}
    elif fault == "unicode":
        data["unicode_data_version"] = "other"
    raw = json.dumps(data).encode()
    if fault == "duplicate":
        raw = raw.replace(b'"revision": 1', b'"revision": 1,"revision": 1')
    with pytest.raises(OfficeSandboxError, match=r"^office_[a-z_]+$") as captured:
        decode_office(raw, original_sha256="1" * 64, format="docx")
    assert "secret" not in str(captured.value)


def test_office_flag_defaults_off_and_enabled_requires_trusted_resources(monkeypatch):
    assert Settings.model_fields["knowledge_office_processing_enabled"].default is False
    monkeypatch.setenv("KNOWLEDGE_OFFICE_PROCESSING_ENABLED", "true")
    monkeypatch.setenv("KNOWLEDGE_TEXT_PROCESSING_ENABLED", "false")
    monkeypatch.setenv("KNOWLEDGE_PDF_TEXT_PROCESSING_ENABLED", "false")
    monkeypatch.setenv("RUN_WORKER_EXECUTION_ENABLED", "false")
    with pytest.raises(
        RuntimeError, match="Office processing requires trusted execution-host resources"
    ):
        JobWorker.from_environment()
    monkeypatch.setattr(settings, "knowledge_office_processing_enabled", True)
    monkeypatch.setattr(app.state, "knowledge_office_processing_admission", None, raising=False)
    response = Response()
    assert (
        asyncio.run(health_ready(response))["status"] == "not_ready" and response.status_code == 503
    )


def test_office_native_index_maps_50000_repeated_units_without_quadratic_scan():
    count = 50000
    text = "\n".join(["same"] * count)
    units = tuple(
        OfficeUnit(
            f"office:{i}",
            "docx_paragraph",
            "word/document.xml",
            "same",
            paragraph=i,
            start=i * 5,
            end=i * 5 + 4,
            outcome="covered",
        )
        for i in range(count)
    )
    document = PreparedText(text, (), (TextBlock(Span(0, len(text))),))
    native = NativeOffice("docx", "1" * 64, units, document)
    started = time.perf_counter()
    index = OfficeLocatorIndex(native)
    digest = document.text_sha256
    for i in range(count):
        assert index.locators(Span(i * 5, i * 5 + 4)) == [
            {
                "kind": "office_unit_span",
                "artifact_sha256": digest,
                "unit_id": f"office:{i}",
                "start": i * 5,
                "end": i * 5 + 4,
            }
        ]
    # A generous local algorithm regression bound; not an end-to-end parser SLA.
    assert time.perf_counter() - started < 10
    with pytest.raises(ValueError, match="office_native_span_order_invalid"):
        OfficeLocatorIndex(NativeOffice("docx", "1" * 64, (units[1], units[0]), document))
