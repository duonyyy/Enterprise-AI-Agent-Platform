"""Fresh PDF->renderer->actual bilingual OCR; fixed independent holdout."""

import asyncio
import hashlib
import json
import shutil
from fractions import Fraction
from pathlib import Path

import pytest
from jobs_worker.knowledge.bilingual_ocr import BilingualRasterSandbox
from jobs_worker.knowledge.ocr_quality import ScoringLimits, score_text
from jobs_worker.knowledge.pdf_ocr import ocr_artifact
from jobs_worker.knowledge.pdf_ocr_sandbox import PdfOcrSandbox
from jobs_worker.knowledge.pdf_sandbox import PdfSandbox, PdfSandboxError
from jobs_worker.knowledge.text_core import Span

from tests.fixtures.docker_context import docker_context
from tests.fixtures.step08c4.pdf_gold import Page, pdf
from tests.fixtures.step08c5.pdf_gold import scanned_pdf
from tests.fixtures.step08c6.evidence import EVIDENCE, GOLD

ROOT = Path(__file__).resolve().parents[2]
pytestmark = pytest.mark.integration


def sandbox(journal):
    raw = (ROOT / "infra/knowledge-ocr/qualified-resources.json").read_bytes()
    config = json.loads(raw)
    executable = Path(shutil.which("docker"))
    return PdfOcrSandbox(
        PdfSandbox(
            executable,
            image_id=config["pdf_image"],
            context=docker_context(),
            journal_path=journal.with_name(journal.stem + "-pdf.json"),
        ),
        BilingualRasterSandbox(
            executable,
            vietnamese_image_id=config["vietnamese_image"],
            english_image_id=config["english_image"],
            context=docker_context(),
            vietnamese_journal=journal.with_name(journal.stem + "-vi.json"),
            english_journal=journal.with_name(journal.stem + "-en.json"),
        ),
        config_bytes=raw,
    )


def gold(language, stratum):
    labels_path = ROOT / "tests/fixtures/step08c5/pdf_holdout_labels.json"
    labels = json.loads(labels_path.read_bytes())
    frozen = json.loads((GOLD / "manifest.json").read_text(encoding="utf-8-sig"))
    assert hashlib.sha256(labels_path.read_bytes()).hexdigest() == frozen["labels_sha256"]
    case = next(c for c in labels["cases"] if c["language"] == language)
    record = next(c for c in frozen["cases"] if c["id"] == case["id"] and c["stratum"] == stratum)
    png = (GOLD / record["file"]).read_bytes()
    assert hashlib.sha256(png).hexdigest() == record["sha256"]
    return case, png


@pytest.mark.parametrize("language", ["en", "vi"])
@pytest.mark.parametrize("stratum", ["clean", "contrast", "skew", "noise"])
def test_actual_pdf_ocr_independent_holdout_quality_and_exact_source(tmp_path, language, stratum):
    case, png = gold(language, stratum)
    original = scanned_pdf(png, mixed=True)
    (EVIDENCE / "gold" / f"{language}-{stratum}.pdf").write_bytes(original)

    async def run():
        backend = sandbox((tmp_path / "holdout.json").resolve())
        try:
            assert await backend.check_ready()
            observed = await backend.prepare(original)
            assert observed.document is not None, "Incomplete native/region/layout result"
            assert observed.pdf.assessment.pages[0].kind == "mixed"
            assert len(observed.pdf.required_regions) == len(observed.observations) == 1
            text = observed.document.text
            assert text.startswith("Native heading\n") and text.count("Native heading") == 1
            hypothesis = text.removeprefix("Native heading\n")
            quality = score_text(case["text"], hypothesis, limits=ScoringLimits(10000, 10000000))
            record = {
                "language": language,
                "stratum": stratum,
                "original_sha256": hashlib.sha256(original).hexdigest(),
                "characters": quality.character.reference_units,
                "character_edits": quality.character.edits,
                "words": quality.word.reference_units,
                "word_edits": quality.word.edits,
                "critical_missing": [v for v in case["critical"] if v not in hypothesis],
                "renderer_image": backend.image_id,
                "ocr_images": backend.ocr.image_ids,
                "config_sha256": backend.config_sha256,
            }
            (EVIDENCE / f"holdout-{language}-{stratum}.json").write_text(
                json.dumps(record, indent=2) + "\n"
            )
            (EVIDENCE / f"holdout-{language}-{stratum}.txt").write_text(text, encoding="utf-8")
            cer = Fraction(1, 100) if stratum == "clean" else Fraction(5, 100)
            wer = Fraction(3, 100) if stratum == "clean" else Fraction(1, 10)
            assert quality.character.rate <= cer and quality.word.rate <= wer
            assert record["critical_missing"] == []
            locators = observed.locators(Span(0, len(text)))
            native = [x for x in locators if x["kind"] == "pdf_page_span"]
            ocr = [x for x in locators if x["kind"] == "pdf_ocr_span"]
            assert len(native) == 1 and len(ocr) == len(observed.observations[0].observation.words)
            region = observed.pdf.required_regions[0].region
            assert region.page.number == 1 and region.ordinal == 0
            for loc, word in zip(ocr, observed.observations[0].observation.words, strict=True):
                assert loc["page"] == 1 and loc["region_ordinal"] == 0
                assert loc["box"] == {
                    "x0": word.box.x0,
                    "y0": word.box.y0,
                    "x1": word.box.x1,
                    "y1": word.box.y1,
                }
                assert loc["raw_tsv_sha256"] == observed.observations[0].observation.tsv_sha256
                assert (
                    loc["text_sha256"]
                    == hashlib.sha256(text[loc["start"] : loc["end"]].encode()).hexdigest()
                )
            source = next(x for x in ocr if x["end"] - x["start"] > 2)
            assert "box" not in observed.locators(Span(source["start"] + 1, source["end"]))[0]
            scope = {
                k: "00000000-0000-4000-8000-000000000001"
                for k in (
                    "tenant_id",
                    "workspace_id",
                    "base_id",
                    "document_id",
                    "document_version_id",
                )
            }
            raw = ocr_artifact(scope, "a" * 64, observed)
            parsed = json.loads(raw)
            assert parsed["complete"] and parsed["text_sha256"] == observed.document.text_sha256
            assert (
                parsed["regions"][0]["raw_tsv_base64"]
                and parsed["pdf"]["original_sha256"] == hashlib.sha256(original).hexdigest()
            )
            assert any(p["locator"] is None for p in parsed["pieces"])
        finally:
            await backend.aclose()

    asyncio.run(run())


def test_empty_required_image_is_incomplete_and_does_not_erase_selectable_text(tmp_path):
    async def run():
        backend = sandbox((tmp_path / "empty.json").resolve())
        try:
            observed = await backend.prepare(pdf((Page(image=True),)))
            assert observed.document is None
            assert observed.pdf.text.text == "Alpha page 1"
            assert observed.pdf.required_regions and not observed.observations[0].observation.words
        finally:
            await backend.aclose()

    asyncio.run(run())


def test_ocr_renderer_enforces_page_limit_before_raster_allocation(tmp_path):
    async def run():
        backend = sandbox((tmp_path / "pages.json").resolve())
        try:
            with pytest.raises(PdfSandboxError):
                await backend.prepare(pdf(tuple(Page(content=b"q Q") for _ in range(101))))
        finally:
            await backend.aclose()

    asyncio.run(run())


@pytest.mark.parametrize("kind", ["ruled-table", "two-columns"])
def test_required_unsupported_layout_is_not_complete_text(tmp_path, kind):
    frozen = json.loads((GOLD / "layouts.json").read_text(encoding="utf-8-sig"))
    data = (GOLD / (kind + ".png")).read_bytes()
    assert hashlib.sha256(data).hexdigest() == next(
        c["sha256"] for c in frozen["cases"] if c["kind"] == kind
    )

    async def run():
        backend = sandbox((tmp_path / (kind + ".json")).resolve())
        try:
            if kind == "ruled-table":
                with pytest.raises(PdfSandboxError, match="pdf_reading_order_unsupported"):
                    await backend.prepare(scanned_pdf(data))
            else:
                result = await backend.prepare(scanned_pdf(data))
                assert result.document is None and result.pdf.required_regions
        finally:
            await backend.aclose()

    asyncio.run(run())
