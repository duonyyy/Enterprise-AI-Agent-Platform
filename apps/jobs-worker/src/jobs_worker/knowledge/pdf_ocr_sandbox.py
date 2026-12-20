"""One pinned compound PDF/OCR backend under existing owned-container ports."""

from __future__ import annotations

import asyncio
import hashlib
import json

from agent_contracts.knowledge_intake import canonical_intake
from platform_common.parser_sandbox import ParserLimits

from .bilingual_ocr import BilingualRasterSandbox
from .pdf_ocr import PdfOcrError, PreparedPdfOcr, prepare_pdf_ocr
from .pdf_sandbox import PDF_LIMITS, PdfSandbox
from .processing_consumer import drained_cpu
from .tesseract_sandbox import OcrSandboxError

OCR_LIMITS = ParserLimits(30, 30, 3072 * 1048576, 1024 * 1048576, 32 * 1048576, 32)
OCR_CONFIG_SHA256 = "a087de44ea663637914499fc23f9b3758f8af132c6f07756bdd2f0306e565e4d"


class PdfOcrSandbox:
    def __init__(
        self, pdf: PdfSandbox, ocr: BilingualRasterSandbox, *, config_bytes: bytes
    ) -> None:
        config = json.loads(config_bytes)
        if (
            canonical_intake(config) != config_bytes
            or hashlib.sha256(config_bytes).hexdigest() != OCR_CONFIG_SHA256
            or config["pdf_image"] != pdf.image_id
            or (config["vietnamese_image"], config["english_image"]) != ocr.image_ids
            or config["revision"] != "c5-pdf-ocr-v1"
            or not pdf.has_durable_cleanup
            or not ocr.has_durable_cleanup
        ):
            raise ValueError("ocr_compound_configuration_invalid")
        self.pdf, self.ocr = pdf, ocr
        self.config_sha256 = hashlib.sha256(config_bytes).hexdigest()
        self.config_bytes = config_bytes

    @property
    def image_id(self) -> str:
        return self.pdf.image_id

    async def reconcile(self) -> None:
        await self.pdf.reconcile()
        await self.ocr.reconcile()

    async def check_ready(self) -> bool:
        return await self.pdf.check_ready() and await self.ocr.check_ready()

    async def aclose(self) -> None:
        try:
            await self.pdf.aclose()
        finally:
            await self.ocr.aclose()

    async def prepare(self, original: bytes) -> PreparedPdfOcr:
        # A conservative30s envelope around the ENTIRE render+recognize
        # preparation also enforces the30s per-page ceiling, including time
        # inside blocking native libraries. The external transport reaps them.
        # The600s owner ceiling additionally includes replay/object/SQL work.
        async with asyncio.timeout(30):
            native = await self.pdf.extract(original, PDF_LIMITS)
            if native.assessment.route == "incomplete" or native.assessment.expected_pages > 100:
                return PreparedPdfOcr(native, None, (), ())
            traces = []
            captured = 0
            for rendered in native.required_regions:
                trace = await self.ocr.recognize_with_trace(
                    rendered.png, rendered.region, limits=OCR_LIMITS
                )
                captured += trace.observation.tsv_size_bytes
                if trace.probe_tsv_sha256 != trace.observation.tsv_sha256:
                    captured += len(trace.probe_tsv)
                if captured > OCR_LIMITS.output_bytes:
                    raise OcrSandboxError("ocr_output_limit")
                traces.append(trace)
            try:
                return await drained_cpu(lambda: prepare_pdf_ocr(native, tuple(traces)))
            except PdfOcrError:
                return PreparedPdfOcr(native, None, tuple(traces), ())
