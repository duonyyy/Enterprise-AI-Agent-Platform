"""Canonical PDF source evidence. No PDF SDK, authority or SQL in this module."""

from __future__ import annotations

import base64
from collections.abc import Mapping
from typing import cast

from agent_contracts.knowledge_intake import canonical_intake
from agent_contracts.knowledge_processing import validate_processing
from pydantic import JsonValue

from .pdf_coverage import NormalizedBox, PageFrame
from .pdf_native import NativePdf
from .text_core import PreparedText, Span

Payload = dict[str, JsonValue]


def frame_value(frame: PageFrame | None) -> Payload:
    if frame is None:
        raise ValueError("pdf_frame_missing")
    return {
        "width_points": frame.width_points,
        "height_points": frame.height_points,
        "source_rotation": frame.source_rotation,
    }


def box_value(box: NormalizedBox) -> Payload:
    return {"x0": box.x0, "y0": box.y0, "x1": box.x1, "y1": box.y1}


def native_artifact(scope: Mapping[str, JsonValue], profile_hash: str, pdf: NativePdf) -> bytes:
    value: Payload = {
        "schema_version": "1.0",
        **scope,
        "format": "pdf",
        "original_sha256": pdf.original_sha256,
        "processing_profile_sha256": profile_hash,
        "text_sha256": pdf.text.text_sha256 if pdf.text is not None else None,
        "expected_pages": pdf.assessment.expected_pages,
        "route": pdf.assessment.route,
        "pages": [
            {
                "number": p.number,
                "kind": p.kind,
                "extraction": p.extraction,
                "inspected": p.inspected,
                "missing_units": p.missing_units,
                "frame": frame_value(p.frame),
                "blocks": [
                    {
                        "ordinal": b.ordinal,
                        "start": b.span.start,
                        "end": b.span.end,
                        "box": box_value(b.box) if b.box else None,
                    }
                    for b in p.blocks
                ],
            }
            for p in pdf.assessment.pages
        ],
        "required_regions": [
            {
                "page": r.region.page.number,
                "ordinal": r.region.ordinal,
                "page_width": r.region.page.width,
                "page_height": r.region.page.height,
                "left": r.region.left,
                "top": r.region.top,
                "width": r.region.width,
                "height": r.region.height,
                "dpi": 300,
                "png_sha256": r.png_sha256,
                "png_base64": base64.b64encode(r.png).decode("ascii"),
            }
            for r in pdf.required_regions
        ],
        "unsupported_reasons": [
            {"page": page, "code": code} for page, code in pdf.unsupported_reasons
        ],
    }
    validate_processing("PdfNativeArtifact", value)
    return canonical_intake(value)


def native_locators(pdf: NativePdf, document: PreparedText, span: Span) -> list[JsonValue]:
    if pdf.text_map is None or pdf.text != document or pdf.required_regions:
        raise ValueError("pdf_coverage_incomplete")
    result: list[JsonValue] = []
    for part in pdf.text_map.locate(document, span):
        locator: Payload = {
            "kind": "pdf_page_span",
            "artifact_sha256": document.text_sha256,
            "page": part.page_number,
            "block_ordinal": part.block_ordinal,
            "start": part.span.start,
            "end": part.span.end,
            "text_sha256": part.text_sha256,
            "frame": frame_value(part.frame),
        }
        if part.box:
            locator["box"] = box_value(part.box)
        validate_processing("PdfLocator", locator)
        result.append(cast(JsonValue, locator))
    return result
