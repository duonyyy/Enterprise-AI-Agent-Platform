"""Fail-before-execution boundary tests; real Docker tests are separate."""

import asyncio
import struct
import sys
from dataclasses import replace
from pathlib import Path

import pytest
from jobs_worker.knowledge.ocr_raster import RasterPage, RasterRegion
from jobs_worker.knowledge.tesseract_sandbox import OcrSandboxError, TesseractRasterSandbox
from platform_common.parser_sandbox import ParserLimits

LIMITS = ParserLimits(30, 30, 3072 * 1048576, 1024 * 1048576, 32 * 1048576, 32)
REGION = RasterRegion(RasterPage(7, 10, 20), 0, 0, 0, 10, 20)


def header(width=10, height=20):
    # Not a valid PNG: only used to reach a limits denial before Docker starts.
    return b"\x89PNG\r\n\x1a\n\x00\x00\x00\x0dIHDR" + struct.pack(">II", width, height) + b"\0" * 9


def boundary():
    # No subprocess may be launched by these rejected requests. The existing
    # Python executable is just an existing absolute-file config value.
    return TesseractRasterSandbox(
        Path(sys.executable), image_id="sha256:" + "a" * 64, context="default"
    )


@pytest.mark.parametrize(
    "image", ["latest", "image:tag", "sha256:" + "a" * 63, "sha256:" + "A" * 64]
)
def test_unpinned_or_invalid_image_cannot_be_a_runtime_target(image):
    with pytest.raises(OcrSandboxError, match="^ocr_sandbox_configuration_invalid$"):
        TesseractRasterSandbox(Path(sys.executable), image_id=image, context="default")


def test_executable_and_context_come_from_fixed_trusted_config():
    with pytest.raises(OcrSandboxError, match="^ocr_sandbox_configuration_invalid$"):
        TesseractRasterSandbox(Path("docker"), image_id="sha256:" + "a" * 64, context="default")
    with pytest.raises(OcrSandboxError, match="^ocr_sandbox_configuration_invalid$"):
        TesseractRasterSandbox(
            Path(sys.executable), image_id="sha256:" + "a" * 64, context="document-context"
        )


@pytest.mark.parametrize("source", [b"", b"%PDF-original", header(11), header(10, 21), b"bad" * 20])
def test_bad_raster_or_wrong_dimensions_denied_before_execution(source):
    with pytest.raises(OcrSandboxError, match="^ocr_raster_input_invalid$"):
        asyncio.run(boundary().recognize(source, REGION, limits=LIMITS))


@pytest.mark.parametrize(
    "changes",
    [
        {"wall_time_seconds": 31},
        {"cpu_seconds": 31},
        {"memory_bytes": 3072 * 1048576 + 1},
        {"temp_bytes": 1024 * 1048576 + 1},
        {"output_bytes": 32 * 1048576 + 1},
        {"pids": 33},
        {"pids": True},
    ],
)
def test_callers_cannot_raise_reviewed_resource_ceiling(changes):
    with pytest.raises(OcrSandboxError, match="^ocr_sandbox_limits_invalid$"):
        asyncio.run(boundary().recognize(header(), REGION, limits=replace(LIMITS, **changes)))


def test_oversized_native_page_refused_even_when_requested_crop_is_small():
    page = RasterPage(9, 100000, 100000)
    region = RasterRegion(page, 0, 0, 0, 10, 20)
    with pytest.raises(OcrSandboxError, match="^ocr_raster_input_invalid$"):
        asyncio.run(boundary().recognize(header(), region, limits=LIMITS))
