"""Pinned bilingual region routing within the same approved Tesseract/assets.

The Vietnamese probe preserves accented text. An ASCII-only region is recognized
with the English-priority branch. Both fixed image identities belong to ONE
server-owned profile before admission; retries cannot repin either branch.
Engine/asset/limit failures propagate. This never repairs recognized words,
looks up gold labels, averages confidence or grants document execution authority.
"""

import asyncio
import unicodedata
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal

from platform_common.parser_sandbox import ParserLimits

from .ocr_raster import RasterRegion
from .ocr_tsv import OcrObservation
from .tesseract_sandbox import OcrSandboxError, TesseractRasterSandbox

ROUTING_REVISION = "tesseract-bilingual-region-v1"
_VIETNAMESE_MARKED = frozenset(
    "àáảãạăằắẳẵặâầấẩẫậđèéẻẽẹêềếểễệìíỉĩịòóỏõọôồốổỗộơờớởỡợùúủũụưừứửữựỳýỷỹỵ"
)


def has_vietnamese_marks(observation: OcrObservation) -> bool:
    """A deterministic script signal, not language correctness/quality proof."""
    return any(
        letter.lower() in _VIETNAMESE_MARKED
        for word in observation.words
        for letter in unicodedata.normalize("NFC", word.text)
    )


@dataclass(frozen=True, slots=True)
class RoutedOcrResult:
    observation: OcrObservation
    language_order: Literal["vie+eng", "eng+vie", "empty"]
    probe_tsv_sha256: str
    selected_image_id: str
    routing_revision: str = ROUTING_REVISION
    probe_tsv: bytes = b""


class BilingualRasterSandbox:
    """One bounded region operation; explicit branches, no alternate engine.

    Both branches use best eng/vie at the approved immutable revision and PSM3.
    Script detection is untrusted document analysis, never a permission source.
    Full-file/workspace limits remain with the processing owner. Multilingual
    layouts still require their own gold/region/reading-order qualification.
    """

    def __init__(
        self,
        docker_executable: Path,
        *,
        vietnamese_image_id: str,
        english_image_id: str,
        context: str,
        vietnamese_journal: Path | None = None,
        english_journal: Path | None = None,
    ) -> None:
        self._vietnamese_image = vietnamese_image_id
        self._english_image = english_image_id
        self._vietnamese = TesseractRasterSandbox(
            docker_executable,
            image_id=vietnamese_image_id,
            context=context,
            journal_path=vietnamese_journal,
        )
        self._english = TesseractRasterSandbox(
            docker_executable,
            image_id=english_image_id,
            context=context,
            journal_path=english_journal,
        )
        self._semaphore = asyncio.Semaphore(1)

    @property
    def image_ids(self) -> tuple[str, str]:
        return self._vietnamese_image, self._english_image

    @property
    def has_durable_cleanup(self) -> bool:
        return self._vietnamese.has_durable_cleanup and self._english.has_durable_cleanup

    async def reconcile(self) -> None:
        await self._vietnamese.reconcile()
        await self._english.reconcile()

    async def check_ready(self) -> bool:
        return await self._vietnamese.check_ready() and await self._english.check_ready()

    async def aclose(self) -> None:
        try:
            await self._vietnamese.aclose()
        finally:
            await self._english.aclose()

    async def recognize_with_trace(
        self, png: bytes, region: RasterRegion, *, limits: ParserLimits
    ) -> RoutedOcrResult:
        async with self._semaphore, asyncio.timeout(limits.wall_time_seconds):
            probe = await self._vietnamese.recognize(png, region, limits=limits)
            if not probe.words:
                return RoutedOcrResult(
                    probe,
                    "empty",
                    probe.tsv_sha256,
                    self._vietnamese_image,
                    probe_tsv=probe.raw_tsv,
                )
            if await asyncio.to_thread(has_vietnamese_marks, probe):
                return RoutedOcrResult(
                    probe,
                    "vie+eng",
                    probe.tsv_sha256,
                    self._vietnamese_image,
                    probe_tsv=probe.raw_tsv,
                )
            # Bound total captured TSV across BOTH branches, not32MiB per branch.
            if not 0 < probe.tsv_size_bytes < limits.output_bytes:
                raise OcrSandboxError("ocr_output_limit")
            selected = await self._english.recognize(
                png,
                region,
                limits=replace(limits, output_bytes=limits.output_bytes - probe.tsv_size_bytes),
            )
            return RoutedOcrResult(
                selected, "eng+vie", probe.tsv_sha256, self._english_image, probe_tsv=probe.raw_tsv
            )

    async def recognize(
        self, png: bytes, region: RasterRegion, *, limits: ParserLimits
    ) -> OcrObservation:
        try:
            result = await self.recognize_with_trace(png, region, limits=limits)
        except TimeoutError:
            raise OcrSandboxError("ocr_timeout") from None
        return result.observation
