"""Fixed PDF backend, strict preflight and observed display-plane raster crops.

No DocumentConverter, layout model, OCR, external resource fetch or repair mode.
The wire result is an internal observation, never a processing authority/result.
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import logging
import math
import re
import sys
import unicodedata
from collections import Counter

import pypdf.filters
import pypdfium2 as pdfium
from docling.backend.pypdfium2_backend import PyPdfiumPageBackend
from docling_core.types.doc import BoundingBox
from pypdf import PdfReader
from pypdf.errors import LimitReachedError, PdfReadError, PdfStreamError
from pypdf.generic import (
    ArrayObject,
    ContentStream,
    DictionaryObject,
    IndirectObject,
    StreamObject,
)
from pypdfium2 import PdfiumError

MAX_INPUT = 25 * 1048576
MAX_OUTPUT = 32 * 1048576
MAX_PAGES = 200
MAX_OBJECTS = 50000
MAX_NODES = 500000
MAX_STREAM = 32 * 1048576
MAX_DECODED = 100 * 1048576
MAX_PIXELS = 20000000
MAX_FILE_PIXELS = 1000000000
SCALE = 300 / 72
# Guard Flate decoding before its buffer can grow beyond the approved ceiling.
pypdf.filters.ZLIB_MAX_OUTPUT_LENGTH = MAX_STREAM


class Rejected(ValueError):
    pass


class Warnings(logging.Handler):
    """Native parsing warnings are a failure, never repaired success or logs."""

    def emit(self, record: logging.LogRecord) -> None:
        if record.levelno >= logging.WARNING:
            raise Rejected("pdf_parser_warning")


logging.getLogger().handlers = [Warnings()]
logging.getLogger().setLevel(logging.WARNING)

FORBIDDEN = {
    "/AA",
    "/OpenAction",
    "/JS",
    "/JavaScript",
    "/Launch",
    "/URI",
    "/GoToR",
    "/GoToE",
    "/SubmitForm",
    "/ImportData",
    "/RichMedia",
    "/EmbeddedFiles",
    "/EmbeddedFile",
    "/Filespec",
    "/EF",
    "/XFA",
    "/AcroForm",
    "/Annots",
    "/OCProperties",
    "/OC",
    "/Movie",
    "/Sound",
    "/Rendition",
    "/3D",
    "/Alternates",
    "/OPI",
    "/F",
    "/FFilter",
    "/FDecodeParms",
}
# /F is also a normal font descriptor flags key. It is checked only on streams.
FORBIDDEN.remove("/F")


def preflight(data: bytes) -> tuple[PdfReader, list[DictionaryObject]]:
    if not data.startswith(b"%PDF-") or not re.search(rb"startxref\s+\d+\s+%%EOF\s*\Z", data):
        raise Rejected("pdf_structure_invalid")
    reader = PdfReader(io.BytesIO(data), strict=True)
    if reader.is_encrypted:
        raise Rejected("pdf_encrypted")
    seen: set[tuple[int, int]] = set()
    nodes = decoded = 0

    def visit(value: object, depth: int) -> None:
        nonlocal nodes, decoded
        nodes += 1
        if depth > 64 or nodes > MAX_NODES:
            raise Rejected("pdf_traversal_limit")
        if isinstance(value, IndirectObject):
            key = value.idnum, value.generation
            if key in seen:
                return
            seen.add(key)
            if len(seen) > MAX_OBJECTS:
                raise Rejected("pdf_object_limit")
            resolved = value.get_object()
            if resolved is None:
                raise Rejected("pdf_reference_missing")
            visit(resolved, depth + 1)
        elif isinstance(value, DictionaryObject):
            if any(str(key) in FORBIDDEN for key in value) or str(value.get("/S")) in FORBIDDEN:
                raise Rejected("pdf_active_or_external_content")
            if isinstance(value, StreamObject):
                if "/F" in value:
                    raise Rejected("pdf_active_or_external_content")
                # Image decode dimensions are independent from its displayed size.
                if value.get("/Subtype") == "/Image":
                    w, h = int(value.get("/Width", 0)), int(value.get("/Height", 0))
                    if min(w, h) <= 0 or max(w, h) > 20000 or w * h > MAX_PIXELS:
                        raise Rejected("pdf_image_pixel_limit")
                stream = value.get_data()
                if len(stream) > MAX_STREAM:
                    raise Rejected("pdf_stream_limit")
                decoded += len(stream)
                if decoded > MAX_DECODED:
                    raise Rejected("pdf_decoded_limit")
            for child in value.values():
                visit(child, depth + 1)
        elif isinstance(value, ArrayObject):
            for child in value:
                visit(child, depth + 1)

    # Inspect even orphan xref objects; an unreachable action is still rejected.
    references = [
        (n, gen) for gen, group in reader.xref.items() if gen != 65535 for n in group if n
    ]
    references += [(n, 0) for n in reader.xref_objStm]
    if len(references) > MAX_OBJECTS:
        raise Rejected("pdf_object_limit")
    visit(reader.trailer, 0)
    for number, generation in references:
        visit(IndirectObject(number, generation, reader), 0)

    # Separate page-tree walk: do not trust len(extracted_pages) or repair /Count.
    pages: list[DictionaryObject] = []
    page_ids: set[tuple[int, int]] = set()

    def page_tree(reference: object, depth: int) -> int:
        if depth > 64 or not isinstance(reference, IndirectObject):
            raise Rejected("pdf_page_tree_invalid")
        key = reference.idnum, reference.generation
        if key in page_ids:
            raise Rejected("pdf_page_tree_invalid")
        page_ids.add(key)
        node = reference.get_object()
        if not isinstance(node, DictionaryObject):
            raise Rejected("pdf_page_tree_invalid")
        if node.get("/Type") == "/Page":
            pages.append(node)
            if len(pages) > MAX_PAGES:
                raise Rejected("pdf_page_limit")
            return 1
        if node.get("/Type") != "/Pages" or "/Kids" not in node:
            raise Rejected("pdf_page_tree_invalid")
        count = sum(page_tree(child, depth + 1) for child in node["/Kids"])
        if type(node.get("/Count")) is bool or int(node.get("/Count", -1)) != count:
            raise Rejected("pdf_page_tree_invalid")
        return count

    root = reader.trailer["/Root"]
    count = page_tree(root.raw_get("/Pages"), 0)
    if not 1 <= count <= MAX_PAGES or len(reader.pages) != count:
        raise Rejected("pdf_page_tree_invalid")
    return reader, pages


def box_values(box: BoundingBox, width: float, height: float) -> list[float]:
    values = [float(box.l), float(box.t), float(box.r), float(box.b)]
    if not all(math.isfinite(v) for v in values) or not (
        0 <= values[0] < values[2] <= width and 0 <= values[1] < values[3] <= height
    ):
        raise Rejected("pdf_coordinate_unsupported")
    return values


def overlaps(a: list[float], b: list[float]) -> bool:
    return max(a[0], b[0]) < min(a[2], b[2]) and max(a[1], b[1]) < min(a[3], b[3])


def inspect_page(reader: PdfReader, number: int) -> str | None:
    page = reader.pages[number - 1]
    if float(page.get("/UserUnit", 1)) != 1 or int(page.get("/Rotate", 0)) % 90:
        return "pdf_geometry_unsupported"
    # DictionaryObject.__getitem__ resolves indirect references; dict.get does
    # not. Both /Resources and /Font are commonly indirect in real PDFs.
    resources = page["/Resources"] if "/Resources" in page else DictionaryObject()
    if not isinstance(resources, DictionaryObject):
        raise Rejected("pdf_structure_invalid")
    if any(key in resources for key in ("/ExtGState", "/Shading", "/Pattern")):
        return "pdf_graphics_unsupported"
    fonts = resources["/Font"] if "/Font" in resources else DictionaryObject()
    if not isinstance(fonts, DictionaryObject):
        raise Rejected("pdf_structure_invalid")
    if any(font.get_object().get("/Subtype") == "/Type3" for font in fonts.values()):
        return "pdf_font_unsupported"
    xobjects = resources["/XObject"] if "/XObject" in resources else DictionaryObject()
    if not isinstance(xobjects, DictionaryObject):
        raise Rejected("pdf_structure_invalid")
    allowed = {
        b"q",
        b"Q",
        b"cm",
        b"BT",
        b"ET",
        b"Tf",
        b"Tm",
        b"Td",
        b"TD",
        b"T*",
        b"Tj",
        b"TJ",
        b"'",
        b'"',
        b"Tc",
        b"Tw",
        b"Tz",
        b"TL",
        b"Ts",
        b"Tr",
        b"Do",
        b"rg",
        b"RG",
        b"g",
        b"G",
        b"k",
        b"K",
        b"w",
        b"J",
        b"j",
        b"M",
        b"d",
        b"ri",
        b"i",
    }
    content = page.get_contents()
    if content is None:
        return None
    for operands, operator in ContentStream(content, reader).operations:
        if operator not in allowed:
            return "pdf_graphics_unsupported"
        if operator == b"Tr" and (len(operands) != 1 or int(operands[0]) != 0):
            return "pdf_hidden_or_stroked_text"
        if operator == b"Tf" and (len(operands) != 2 or operands[0] not in fonts):
            raise Rejected("pdf_reference_missing")
        if operator == b"Do":
            if len(operands) != 1 or operands[0] not in xobjects:
                raise Rejected("pdf_reference_missing")
            target = xobjects[operands[0]]
            if not isinstance(target, StreamObject) or target.get("/Subtype") != "/Image":
                return "pdf_graphics_unsupported"
    return None


def extract(data: bytes) -> dict[str, object]:
    reader, inventory = preflight(data)
    native = pdfium.PdfDocument(data)
    if len(native) != len(inventory):
        native.close()
        raise Rejected("pdf_page_count_mismatch")
    pages: list[dict[str, object]] = []
    total_pixels = total_text = encoded_images = total_blocks = total_regions = 0
    original_sha256 = hashlib.sha256(data).hexdigest()
    try:
        for number in range(1, len(inventory) + 1):
            backend = PyPdfiumPageBackend(native, original_sha256, number - 1)
            try:
                if not backend.is_valid():
                    raise Rejected("pdf_page_missing")
                size = backend.get_size()
                width, height = float(size.width), float(size.height)
                raw_page = backend._require_page()  # Pinned backend lifecycle, no conversion/model.
                rotation = raw_page.get_rotation()
                result: dict[str, object] = {
                    "number": number,
                    "frame": [width, height, rotation],
                    "kind": "unsupported",
                    "reason": inspect_page(reader, number),
                    "cells": [],
                    "regions": [],
                }
                pages.append(result)
                if result["reason"]:
                    continue
                if any(obj.type not in (1, 3) for obj in raw_page.get_objects(max_depth=64)):
                    result["reason"] = "pdf_graphics_unsupported"
                    continue
                cells = []
                for cell in backend.get_text_cells():
                    text = unicodedata.normalize(
                        "NFC", cell.text.replace("\r\n", "\n").replace("\r", "\n")
                    )
                    if not text.strip() or "\ufffd" in text or "\x00" in text:
                        raise Rejected("pdf_text_layer_invalid")
                    if any(
                        unicodedata.bidirectional(c)
                        in (
                            "R",
                            "AL",
                            "RLE",
                            "RLO",
                            "LRE",
                            "LRO",
                            "PDF",
                            "RLI",
                            "LRI",
                            "FSI",
                            "PDI",
                        )
                        for c in text
                    ):
                        result["reason"] = "pdf_reading_order_unsupported"
                        break
                    total_text += len(text)
                    total_blocks += 1
                    if total_text > 2000000 or total_blocks > 50000:
                        raise Rejected("pdf_text_limit")
                    cells.append(
                        {
                            "text": text,
                            "box": box_values(cell.rect.to_bounding_box(), width, height),
                        }
                    )
                if result["reason"]:
                    continue
                # No lost/duplicated glyphs from cell merging. Whitespace is retained in
                # cells; comparison alone ignores PDFium's generated line separators.
                plain = unicodedata.normalize("NFC", backend.text_page.get_text_range())
                if Counter(c for c in plain if not c.isspace()) != Counter(
                    c for cell in cells for c in cell["text"] if not c.isspace()
                ):
                    raise Rejected("pdf_text_coverage_mismatch")
                images = [box_values(box, width, height) for box in backend.get_bitmap_rects()]
                total_regions += len(images)
                if total_regions > 50000:
                    raise Rejected("pdf_output_limit")
                # Support a proven single-column order only. Other layouts stay incomplete.
                ordered = all(
                    cells[i]["box"][1] >= cells[i - 1]["box"][3] for i in range(1, len(cells))
                )
                if not ordered:
                    result["reason"] = "pdf_reading_order_unsupported"
                    continue
                if any(overlaps(image, cell["box"]) for image in images for cell in cells) or any(
                    overlaps(a, b) for i, a in enumerate(images) for b in images[i + 1 :]
                ):
                    result["reason"] = "pdf_overlapping_layers_unsupported"
                    continue
                result["cells"] = cells
                result["kind"] = (
                    "mixed"
                    if images and cells
                    else "scan"
                    if images
                    else "text"
                    if cells
                    else "blank"
                )
                if not images and cells:
                    continue
                pw, ph = round(width * SCALE), round(height * SCALE)
                if min(pw, ph) <= 0 or max(pw, ph) > 20000 or pw * ph > MAX_PIXELS:
                    raise Rejected("pdf_raster_limit")
                total_pixels += pw * ph
                if total_pixels > MAX_FILE_PIXELS:
                    raise Rejected("pdf_file_pixel_limit")
                # Docling renders at 1.5x then resizes. Both allocations are inside
                # the cgroup; the returned plane is exactly this measured 300DPI plane.
                bitmap = backend.get_page_image(scale=SCALE)
                try:
                    if bitmap.size != (pw, ph):
                        raise Rejected("pdf_render_geometry_mismatch")
                    if not images and bitmap.convert("RGB").getextrema() != (
                        (255, 255),
                        (255, 255),
                        (255, 255),
                    ):
                        raise Rejected("pdf_blank_unproven")
                    regions = []
                    for ordinal, box in enumerate(images):
                        left, top = (
                            math.floor(box[0] / width * pw),
                            math.floor(box[1] / height * ph),
                        )
                        right, bottom = (
                            math.ceil(box[2] / width * pw),
                            math.ceil(box[3] / height * ph),
                        )
                        crop = bitmap.crop((left, top, right, bottom))
                        output = io.BytesIO()
                        crop.save(output, format="PNG")
                        crop.close()
                        png = output.getvalue()
                        encoded_images += 4 * math.ceil(len(png) / 3)
                        if encoded_images > MAX_OUTPUT - 1048576 or len(regions) >= 50000:
                            raise Rejected("pdf_output_limit")
                        regions.append(
                            {
                                "ordinal": ordinal,
                                "page_pixels": [pw, ph],
                                "crop": [left, top, right - left, bottom - top],
                                "sha256": hashlib.sha256(png).hexdigest(),
                                "png": base64.b64encode(png).decode("ascii"),
                            }
                        )
                    result["regions"] = regions
                finally:
                    bitmap.close()
            finally:
                backend.unload()
    finally:
        native.close()
    return {
        "revision": 1,
        "original_sha256": original_sha256,
        "expected_pages": len(inventory),
        "pages": pages,
    }


def main() -> None:
    data = sys.stdin.buffer.read(MAX_INPUT + 1)
    try:
        if not data or len(data) > MAX_INPUT:
            raise Rejected("pdf_input_limit")
        result = extract(data)
        output = json.dumps(result, ensure_ascii=True, separators=(",", ":")).encode()
        if len(output) > MAX_OUTPUT:
            raise Rejected("pdf_output_limit")
    except Rejected as exc:
        output = json.dumps({"error": str(exc)}).encode()
    except LimitReachedError:
        output = b'{"error":"pdf_stream_limit"}'
    except (
        PdfReadError,
        PdfStreamError,
        PdfiumError,
        ValueError,
        TypeError,
        KeyError,
        IndexError,
        OverflowError,
        RecursionError,
        OSError,
        NotImplementedError,
    ):
        output = b'{"error":"pdf_structure_invalid"}'
    sys.stdout.buffer.write(output)


if __name__ == "__main__":
    main()
