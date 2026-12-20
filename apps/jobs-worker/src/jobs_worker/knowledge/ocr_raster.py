"""Observed raster bounds and crop mapping, independent of rendering/execution.

Raster coordinates refer to the full page DISPLAY plane after PDF CropBox and
rotation. The future qualified renderer must prove that correspondence. Skew,
deskew, perspective and further rotations need an explicit verified transform;
they cannot use this translation-only crop mapper.
"""

from dataclasses import dataclass

from .pdf_coverage import NormalizedBox
from .text_core import Checkpoint, no_checkpoint


class OcrRasterError(ValueError):
    """Allowlisted reason code only."""


def _positive(*values: int) -> bool:
    return all(type(value) is int and value > 0 for value in values)


@dataclass(frozen=True, slots=True)
class RasterLimits:
    """Explicit local test/validation bounds, not an enabled production profile."""

    max_pages: int
    max_dimension: int
    max_page_pixels: int
    max_file_pixels: int
    max_regions: int

    def __post_init__(self) -> None:
        if not _positive(
            self.max_pages,
            self.max_dimension,
            self.max_page_pixels,
            self.max_file_pixels,
            self.max_regions,
        ):
            raise OcrRasterError("ocr_raster_limits_invalid")


@dataclass(frozen=True, slots=True)
class RasterPage:
    number: int  # Native PDF page number, 1-based, never TSV page_num.
    width: int
    height: int

    def __post_init__(self) -> None:
        if not _positive(self.number, self.width, self.height):
            raise OcrRasterError("ocr_raster_page_invalid")


@dataclass(frozen=True, slots=True)
class RasterRegion:
    page: RasterPage
    ordinal: int  # Independent native region inventory, 0-based within page.
    left: int
    top: int
    width: int
    height: int

    def __post_init__(self) -> None:
        if (
            any(
                type(value) is not int or value < 0 for value in (self.ordinal, self.left, self.top)
            )
            or not _positive(self.width, self.height)
            or self.left + self.width > self.page.width
            or self.top + self.height > self.page.height
        ):
            raise OcrRasterError("ocr_raster_region_invalid")

    def map_box(self, left: int, top: int, width: int, height: int) -> NormalizedBox:
        """Translate actual crop pixels to normalized full display-page pixels.

        No clipping or inferred character geometry; out-of-crop boxes fail.
        This does not prove the supplied OCR box encloses the correct text.
        """
        if (
            any(type(value) is not int or value < 0 for value in (left, top))
            or not _positive(width, height)
            or left + width > self.width
            or top + height > self.height
        ):
            raise OcrRasterError("ocr_word_box_out_of_region")
        return NormalizedBox(
            (self.left + left) / self.page.width,
            (self.top + top) / self.page.height,
            (self.left + left + width) / self.page.width,
            (self.top + top + height) / self.page.height,
        )


class RasterBudget:
    """Observe measured dimensions BEFORE allocation; no raster is allocated here.

    Counts whole rendered pages once, even when several OCR crops use one page.
    finish compares an independent render-page inventory, not PDF completeness.
    Enforcement of hard RSS/temp/CPU/process limits belongs to the sandbox.
    """

    def __init__(self, limits: RasterLimits) -> None:
        self._limits = limits
        self._pages: list[RasterPage] = []
        self._regions: list[RasterRegion] = []
        self._pixels = 0

    @property
    def total_pixels(self) -> int:
        return self._pixels

    def observe_page(self, page: RasterPage, *, checkpoint: Checkpoint = no_checkpoint) -> None:
        checkpoint()
        pixels = page.width * page.height  # Python integers do not wrap on overflow.
        if (
            len(self._pages) >= self._limits.max_pages
            or max(page.width, page.height) > self._limits.max_dimension
            or pixels > self._limits.max_page_pixels
            or self._pixels + pixels > self._limits.max_file_pixels
        ):
            raise OcrRasterError("ocr_raster_limit")
        if self._pages and page.number <= self._pages[-1].number:
            raise OcrRasterError("ocr_raster_page_order")
        self._pages.append(page)
        self._pixels += pixels

    def observe_region(
        self, region: RasterRegion, *, checkpoint: Checkpoint = no_checkpoint
    ) -> None:
        checkpoint()
        if len(self._regions) >= self._limits.max_regions:
            raise OcrRasterError("ocr_region_limit")
        if not self._pages or region.page != self._pages[-1]:
            raise OcrRasterError("ocr_region_page_mismatch")
        expected = sum(r.page.number == region.page.number for r in self._regions)
        if region.ordinal != expected:
            raise OcrRasterError("ocr_region_order")
        # Conservative: overlapping requested crops would duplicate evidence.
        # A future reviewed segmentation adapter must resolve text/image overlap.
        for previous in self._regions:
            checkpoint()
            if previous.page == region.page and (
                max(previous.left, region.left)
                < min(previous.left + previous.width, region.left + region.width)
                and max(previous.top, region.top)
                < min(previous.top + previous.height, region.top + region.height)
            ):
                raise OcrRasterError("ocr_region_overlap")
        self._regions.append(region)

    def finish(
        self, expected_pages: tuple[int, ...], *, checkpoint: Checkpoint = no_checkpoint
    ) -> None:
        checkpoint()
        if (
            not expected_pages
            or any(type(n) is not int or n <= 0 for n in expected_pages)
            or tuple(sorted(set(expected_pages))) != expected_pages
            or tuple(p.number for p in self._pages) != expected_pages
        ):
            raise OcrRasterError("ocr_render_inventory_incomplete")
