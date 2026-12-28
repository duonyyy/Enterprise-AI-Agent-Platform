"""Build real bound processing profiles against test resource ports."""

import unicodedata
from importlib.metadata import version
from types import SimpleNamespace

from agent_contracts.knowledge_intake import canonical_intake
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

PROCESSING_CASES = [
    ("text", TextProcessingConsumer, "fixed-text-markdown", "1.0", TEXT_CONFIG_SHA256),
    ("office", OfficeProcessingConsumer, "fixed-ooxml", "1.0", OFFICE_CONFIG_SHA256),
    ("pdf", PdfProcessingConsumer, "docling-pdfium-text", "2.155.0", PDF_CONFIG_SHA256),
    ("ocr", PdfOcrProcessingConsumer, "docling-pdfium-ocr", "2.155.0", OCR_CONFIG_SHA256),
]


def make_ocr_pin():
    return {
        "engine": "tesseract",
        "version": "5.5.5",
        "languages": ["eng", "vie"],
        "eng_sha256": TESSDATA_BEST_PINS[0].sha256,
        "vie_sha256": TESSDATA_BEST_PINS[1].sha256,
    }


def make_processing_profile(case):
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
        "ocr": make_ocr_pin() if name == "ocr" else None,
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
