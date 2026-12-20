"""Host profile rejection, worker lifecycle and evidence isolation regressions.

Consumer ports below are unit seams, not parser or database qualification.
"""

import asyncio
import copy
import json
import unicodedata
from importlib.metadata import version
from types import SimpleNamespace
from uuid import UUID

import pytest
from agent_contracts.knowledge_intake import canonical_intake
from agent_contracts.knowledge_processing import ProcessingContractError
from jobs_worker.knowledge import processing_profile
from jobs_worker.knowledge.ocr_best_assets import TESSDATA_BEST_PINS
from jobs_worker.knowledge.office_consumer import OfficeProcessingConsumer
from jobs_worker.knowledge.office_sandbox import OFFICE_CONFIG_SHA256
from jobs_worker.knowledge.pdf_consumer import PdfProcessingConsumer
from jobs_worker.knowledge.pdf_ocr_consumer import PdfOcrProcessingConsumer
from jobs_worker.knowledge.pdf_ocr_sandbox import OCR_CONFIG_SHA256
from jobs_worker.knowledge.pdf_sandbox import PDF_CONFIG_SHA256
from jobs_worker.knowledge.processing_artifacts import digest
from jobs_worker.knowledge.text_adapters import TOKENIZER_ASSETS
from jobs_worker.knowledge.text_consumer import TextProcessingConsumer
from jobs_worker.knowledge.text_sandbox import TEXT_CONFIG_SHA256
from jobs_worker.worker import JobWorker

from tests.fixtures.step08c6.evidence import QUALIFIED, evidence_directory

TENANT, WORKSPACE = UUID(int=1), UUID(int=2)
CASES = [
    ("text", TextProcessingConsumer, "fixed-text-markdown", "1.0", TEXT_CONFIG_SHA256),
    ("office", OfficeProcessingConsumer, "fixed-ooxml", "1.0", OFFICE_CONFIG_SHA256),
    ("pdf", PdfProcessingConsumer, "docling-pdfium-text", "2.155.0", PDF_CONFIG_SHA256),
    ("ocr", PdfOcrProcessingConsumer, "docling-pdfium-ocr", "2.155.0", OCR_CONFIG_SHA256),
]


def ocr_pin():
    return {
        "engine": "tesseract",
        "version": "5.5.5",
        "languages": ["eng", "vie"],
        "eng_sha256": TESSDATA_BEST_PINS[0].sha256,
        "vie_sha256": TESSDATA_BEST_PINS[1].sha256,
    }


def fixture(case):
    name, consumer, parser, parser_version, config = case
    profile = {
        "parser_id": parser,
        "parser_version": parser_version,
        "parser_config_sha256": config,
        "image_sha256": "a" * 64,
        "normalization_revision": "nfc-lf-v1",
        "chunker_revision": "c2-structure-grapheme-v1",
        "chunker_config_sha256": digest(canonical_intake({"target": 384, "overlap": 48})),
        "embedding_model": "intfloat/multilingual-e5-small",
        "embedding_revision": "614241f622f53c4eeff9890bdc4f31cfecc418b3",
        "tokenizer_sha256": TOKENIZER_ASSETS["tokenizer.json"][1],
        "ocr": ocr_pin() if name == "ocr" else None,
        "tokenizer_assets": {k: v[1] for k, v in TOKENIZER_ASSETS.items()},
        "dependencies": {
            k: version(k) for k in ("markdown-it-py", "regex", "tokenizers", "transformers")
        },
        "unicode_data_version": unicodedata.unidata_version,
        "passage_prefix": "passage: ",
        "target_tokens": 384,
        "overlap_tokens": 48,
        "hard_cap_tokens": 512,
        "max_passage_bytes": 32768,
    }
    repository = SimpleNamespace(lease_seconds=30)
    sandbox = SimpleNamespace(
        image_id="sha256:" + "a" * 64, has_durable_cleanup=True, config_sha256=config
    )
    storage = SimpleNamespace(
        repository=repository,
        text_preparation=sandbox,
        office_preparation=sandbox,
        pdf=sandbox,
        pdf_ocr_preparation=sandbox,
    )

    def create(raw=None, *, heartbeat=5, wrong_hash=False):
        raw = canonical_intake(profile) if raw is None else raw
        repository.profile_sha256 = "b" * 64 if wrong_hash else digest(raw)
        return consumer(
            repository, storage, sandbox, profile_bytes=raw, heartbeat_seconds=heartbeat
        )

    return name, profile, storage, create


@pytest.mark.parametrize("case", CASES, ids=lambda c: c[0])
def test_existing_canonical_format_profiles_still_construct(case):
    name, _profile, _storage, create = fixture(case)
    observed = create()
    assert (
        observed.extensions
        == {
            "text": (".txt", ".md"),
            "office": (".docx", ".pptx"),
            "pdf": (".pdf",),
            "ocr": (".pdf",),
        }[name]
    )


@pytest.mark.parametrize("case", CASES, ids=lambda c: c[0])
@pytest.mark.parametrize(
    "fault",
    [
        "parser_id",
        "parser_version",
        "parser_config_sha256",
        "image_sha256",
        "unicode_data_version",
        "tokenizer_assets",
        "tokenizer_sha256",
        "chunker_revision",
        "chunker_config_sha256",
        "ocr",
        "profile_hash",
        "canonical",
    ],
)
def test_schema_valid_but_unbound_profile_is_rejected_by_every_consumer(case, fault):
    name, profile, _storage, create = fixture(case)
    if fault == "tokenizer_assets":
        profile[fault]["tokenizer.json"] = "b" * 64
    elif fault == "ocr":
        profile[fault] = None if name == "ocr" else ocr_pin()
    elif fault not in ("profile_hash", "canonical"):
        profile[fault] = "b" * 64 if fault.endswith("sha256") else "different-runtime"
    raw = json.dumps(profile).encode() if fault == "canonical" else canonical_intake(profile)
    with pytest.raises(ValueError, match=f"^{name}_profile_runtime_mismatch$"):
        create(raw, wrong_hash=fault == "profile_hash")


@pytest.mark.parametrize("case", CASES, ids=lambda c: c[0])
def test_bad_profile_short_circuits_runtime_dependency_inspection(case, monkeypatch):
    name, profile, _storage, create = fixture(case)

    def unavailable(_package):
        raise LookupError("unit metadata port unavailable")

    monkeypatch.setattr(processing_profile, "version", unavailable)
    original = copy.deepcopy(profile)
    profile["image_sha256"] = "b" * 64
    with pytest.raises(ValueError, match=f"^{name}_profile_runtime_mismatch$"):
        create()
    profile.update(original)
    with pytest.raises(LookupError, match="metadata port unavailable"):
        create()


@pytest.mark.parametrize("case", CASES, ids=lambda c: c[0])
def test_existing_owner_vs_schema_rejection_order_is_preserved(case):
    name, _profile, storage, create = fixture(case)
    storage.text_preparation = storage.office_preparation = storage.pdf = (
        storage.pdf_ocr_preparation
    ) = None
    if name == "ocr":
        with pytest.raises(ProcessingContractError):
            create(b"{}")
    else:
        with pytest.raises(ValueError, match=f"^{name}_processing_owner_mismatch$"):
            create(b"{}")


@pytest.mark.parametrize("case", CASES, ids=lambda c: c[0])
def test_existing_heartbeat_vs_profile_rejection_order_is_preserved(case):
    name, profile, _storage, create = fixture(case)
    profile["parser_id"] = "wrong-runtime"
    reason = "pdf_heartbeat_invalid" if name == "pdf" else f"{name}_profile_runtime_mismatch"
    with pytest.raises(ValueError, match=f"^{reason}$"):
        create(heartbeat=0)


class ConsumerPort:
    def __init__(self, name, events, *, succeeds=False, close_error=None):
        self.name, self.events = name, events
        self.succeeds, self.close_error = succeeds, close_error
        self.repository = SimpleNamespace(tenant_id=TENANT, workspace_id=WORKSPACE)

    async def run_once(self, worker):
        self.events.append(("run", self.name, worker))
        return self.succeeds

    def stop(self):
        self.events.append(("stop", self.name))

    async def aclose(self):
        self.events.append(("close", self.name))
        if self.close_error is not None:
            raise self.close_error


def worker(events, *, pdf_kind="pdf", successful=None, close_error=None):
    ports = {
        name: ConsumerPort(
            name,
            events,
            succeeds=name == successful,
            close_error=close_error if name == pdf_kind else None,
        )
        for name in ("text", "office", pdf_kind)
    }
    return JobWorker(
        "postgresql://unit-host/unused",
        str(TENANT),
        str(WORKSPACE),
        worker_id="unit-worker",
        engine=SimpleNamespace(dispose=lambda: events.append(("dispose",))),
        text_processing=ports["text"],
        office_processing=ports["office"],
        **{"pdf_processing" if pdf_kind == "pdf" else "pdf_ocr_processing": ports[pdf_kind]},
    )


@pytest.mark.parametrize("pdf_kind", ["pdf", "ocr"])
@pytest.mark.parametrize("successful_index", [None, 0, 1, 2])
def test_worker_keeps_dispatch_priority_and_stops_after_one_claim(pdf_kind, successful_index):
    order = ["text", "office", pdf_kind]
    successful = None if successful_index is None else order[successful_index]
    events = []
    instance = worker(events, pdf_kind=pdf_kind, successful=successful)
    assert asyncio.run(instance.process_ingest_once()) == (successful is not None)
    expected = order if successful_index is None else order[: successful_index + 1]
    assert events == [("run", name, "unit-worker") for name in expected]
    asyncio.run(instance.aclose())


@pytest.mark.parametrize("pdf_kind", ["pdf", "ocr"])
@pytest.mark.parametrize("failure", [None, ValueError, asyncio.CancelledError])
def test_worker_closes_remaining_consumers_and_engine_even_after_failure(pdf_kind, failure):
    events = []
    instance = worker(events, pdf_kind=pdf_kind, close_error=failure() if failure else None)
    instance.stop()
    order = ["pdf", "text", "office"] if pdf_kind == "pdf" else ["text", "office", "ocr"]
    assert events == [("stop", name) for name in order]
    events.clear()
    if failure:
        with pytest.raises(failure):
            asyncio.run(instance.aclose())
    else:
        asyncio.run(instance.aclose())
    assert events == [("close", name) for name in order] + [("dispose",)]


@pytest.mark.parametrize("failure", [RuntimeError, asyncio.CancelledError])
def test_runtime_close_failure_still_closes_consumers_before_engine(monkeypatch, failure):
    from agent_runtime import execution_api

    events = []
    instance = worker(events)
    instance._async_run_executor = object()  # Executor is never invoked in this unit test.

    async def close_runtime():
        events.append(("runtime-close",))
        raise failure()

    monkeypatch.setattr(execution_api, "close_execution_resources", close_runtime)
    with pytest.raises(failure):
        asyncio.run(instance.aclose())
    assert events == [
        ("runtime-close",),
        ("close", "pdf"),
        ("close", "text"),
        ("close", "office"),
        ("dispose",),
    ]


def test_worker_without_ingestion_consumers_keeps_false_and_closes_engine():
    events = []
    instance = JobWorker(
        "postgresql://unit-host/unused",
        str(TENANT),
        str(WORKSPACE),
        engine=SimpleNamespace(dispose=lambda: events.append(("dispose",))),
    )
    assert asyncio.run(instance.process_ingest_once()) is False
    instance.stop()
    asyncio.run(instance.aclose())
    assert events == [("dispose",)]


def test_c6_default_outputs_are_unique_and_qualified_inputs_are_read_only(monkeypatch):
    monkeypatch.delenv("C6_EVIDENCE_DIR", raising=False)
    first, second = evidence_directory(), evidence_directory()
    assert first != second and not first.is_relative_to(QUALIFIED)
    assert first.joinpath("gold").is_dir() and second.joinpath("gold").is_dir()


def test_c6_explicit_output_writes_only_to_selected_directory(tmp_path, monkeypatch):
    monkeypatch.setenv("C6_EVIDENCE_DIR", str(tmp_path))
    output = evidence_directory()
    output.joinpath("result.json").write_text('{"synthetic":true}')
    assert output == tmp_path.resolve()
    assert tmp_path.joinpath("result.json").read_text() == '{"synthetic":true}'


@pytest.mark.parametrize("suffix", ["", "gold", "nested/results"])
def test_c6_rejects_output_in_historical_qualification(suffix, monkeypatch):
    monkeypatch.setenv("C6_EVIDENCE_DIR", str(QUALIFIED / suffix))
    with pytest.raises(ValueError, match="c6_evidence_would_overwrite_qualified_inputs"):
        evidence_directory()
