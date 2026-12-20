"""Native DOCX/PPTX node traversal. Called only in the fixed sandbox image."""

from __future__ import annotations

import hashlib
import unicodedata
from dataclasses import replace
from typing import Unpack
from xml.etree.ElementTree import Element

from .office_native import Coordinates, NativeOffice, OfficeFormat, OfficeUnit, UnitKind
from .ooxml_archive import REL_BASE, OfficePackage, read_package
from .ooxml_guards import OoxmlPolicyError
from .text_core import BlockKind, PreparedText, Span, TextBlock, validate_text

W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
P = "{http://schemas.openxmlformats.org/presentationml/2006/main}"
A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
R = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
_MC = "{http://schemas.openxmlformats.org/markup-compatibility/2006}"


def _integer(value: str | None, *, default: int = 0, maximum: int = 50000) -> int:
    if value is None:
        return default
    if not value.isascii() or not value.isdecimal() or len(value) > 10:
        raise OoxmlPolicyError("office_native_index_invalid")
    result = int(value)
    if not 0 <= result <= maximum:
        raise OoxmlPolicyError("office_native_index_invalid")
    return result


def _truth(value: str | None) -> bool:
    if value not in (None, "true", "false", "1", "0", "on", "off"):
        raise OoxmlPolicyError("office_native_boolean_invalid")
    return value in ("true", "1", "on")


def _value(node: Element, path: str) -> str | None:
    child = node.find(path)
    return child.get(W + "val") if child is not None else None


class _Builder:
    def __init__(self) -> None:
        self.units: list[OfficeUnit] = []
        self.styles: list[tuple[BlockKind, tuple[str, ...]]] = []
        self.heading: tuple[str, ...] = ()
        self.shapes = 0
        self.tables: dict[str, int] = {}
        self.seen_text: set[int] = set()

    def add(
        self,
        kind: UnitKind,
        part: str,
        text: str = "",
        *,
        paragraph: int | None = None,
        reason: str | None = None,
        block_kind: BlockKind = "text",
        **coordinates: Unpack[Coordinates],
    ) -> None:
        if len(self.units) >= 50000 or "\x00" in text:
            raise OoxmlPolicyError("office_unit_limit")
        # Call sites are native, fixed adapters. Explicit kwargs are checked by
        # the dataclass constructor and strict wire/schema at the boundary.
        self.units.append(
            OfficeUnit(
                f"office:{len(self.units)}",
                kind,
                part,
                text,
                paragraph=paragraph,
                reason=reason,
                outcome="unsupported" if reason else "blank",
                **coordinates,
            )
        )
        self.styles.append((block_kind, self.heading))

    def finish(self, format: OfficeFormat, original: bytes) -> NativeOffice:
        pieces: list[str] = []
        blocks: list[TextBlock] = []
        units: list[OfficeUnit] = []
        position = 0
        block_end = 0
        changes: list[str] = []
        text_units = 0
        for unit, (kind, heading) in zip(self.units, self.styles, strict=True):
            if unit.outcome == "unsupported" or unit.kind == "slide":
                units.append(unit)
                continue
            if text_units:
                pieces.append("\n")
                position += 1
            text_units += 1
            lf = unit.text.replace("\r\n", "\n").replace("\r", "\n")
            normalized = unicodedata.normalize("NFC", lf)
            if lf != unit.text and "newlines_to_lf" not in changes:
                changes.append("newlines_to_lf")
            if normalized != lf and "unicode_to_nfc" not in changes:
                changes.append("unicode_to_nfc")
            if normalized:
                start = position
                position += len(normalized)
                pieces.append(normalized)
                units.append(
                    replace(
                        unit,
                        start=start,
                        end=position,
                        outcome="covered" if normalized.strip() else "blank",
                    )
                )
                blocks.append(TextBlock(Span(block_end, position), kind, heading))
                block_end = position
            else:
                units.append(unit)
            if position > 2000000:
                raise OoxmlPolicyError("office_text_limit")
        text = "".join(pieces)
        document = None
        if text.strip() and not any(u.outcome == "unsupported" for u in units):
            if block_end < len(text):
                blocks[-1] = replace(blocks[-1], span=Span(blocks[-1].span.start, len(text)))
            document = PreparedText(text, tuple(changes), tuple(blocks))
            validate_text(document)
        if not units:
            raise OoxmlPolicyError("office_empty_evidence")
        if document is None:
            units = [replace(u, start=None, end=None) for u in units]
        return NativeOffice(format, hashlib.sha256(original).hexdigest(), tuple(units), document)


def _word_text(paragraph: Element) -> tuple[str, bool]:
    fragments: list[str] = []
    unsupported = False
    allowed = {
        "p",
        "pPr",
        "r",
        "rPr",
        "t",
        "tab",
        "br",
        "cr",
        "noBreakHyphen",
        "softHyphen",
        "lastRenderedPageBreak",
        "hyperlink",
        "bookmarkStart",
        "bookmarkEnd",
        "proofErr",
        "permStart",
        "permEnd",
    }
    for node in paragraph.iter():
        if node.tag in (W + "pPr", W + "rPr"):
            continue
        if node.tag == W + "t":
            fragments.append(node.text or "")
        elif node.tag == W + "tab":
            fragments.append("\t")
        elif node.tag in (W + "br", W + "cr"):
            fragments.append("\n")
        elif node.tag == W + "noBreakHyphen":
            fragments.append("\u2011")
        elif node.tag == W + "softHyphen":
            fragments.append("\u00ad")
        elif node.tag.startswith(W) and node.tag[len(W) :] not in allowed:
            # Formatting descendants have no text evidence; semantic constructs
            # outside pPr/rPr are checked separately below.
            continue
        elif not node.tag.startswith(W):
            unsupported = True

    def inspect(node: Element) -> None:
        nonlocal unsupported
        for child in node:
            if child.tag in (W + "pPr", W + "rPr"):
                if any(
                    x.tag in (W + "sectPr", W + "pPrChange", W + "rPrChange") for x in child.iter()
                ):
                    unsupported = True
                continue
            if child.tag not in {W + name for name in allowed}:
                unsupported = True
            inspect(child)

    inspect(paragraph)
    return "".join(fragments), unsupported


def _word_style(package: OfficePackage, paragraph: Element) -> tuple[int | None, bool]:
    roots = package.related("word/document.xml", "styles")
    styles = package.xml[roots[0].target] if roots else None
    style_map = (
        {s.get(W + "styleId"): s for s in styles.findall(W + "style")} if styles is not None else {}
    )
    chain = [paragraph]
    name = _value(paragraph, W + "pPr/" + W + "pStyle")
    seen: set[str] = set()
    while name is not None:
        if name in seen or len(seen) >= 32 or name not in style_map:
            raise OoxmlPolicyError("office_style_reference_invalid")
        seen.add(name)
        style = style_map[name]
        chain.append(style)
        name = _value(style, W + "basedOn")
    level = next(
        (
            _value(n, W + "pPr/" + W + "outlineLvl")
            for n in chain
            if _value(n, W + "pPr/" + W + "outlineLvl") is not None
        ),
        None,
    )
    number = next(
        (
            _value(n, W + "pPr/" + W + "numPr/" + W + "numId")
            for n in chain
            if _value(n, W + "pPr/" + W + "numPr/" + W + "numId") is not None
        ),
        None,
    )
    listed = number not in (None, "0")
    if listed:
        numbering = package.related("word/document.xml", "numbering")
        if len(numbering) != 1 or not any(
            n.get(W + "numId") == number
            for n in package.xml[numbering[0].target].findall(W + "num")
        ):
            raise OoxmlPolicyError("office_numbering_reference_invalid")
    outline = _integer(level, maximum=9) if level is not None else None
    return (outline if outline is not None and outline < 9 else None), listed


def _word_paragraph(
    builder: _Builder,
    package: OfficePackage,
    node: Element,
    part: str,
    *,
    kind: UnitKind = "docx_paragraph",
    paragraph: int,
    **coordinates: Unpack[Coordinates],
) -> None:
    text, unsupported = _word_text(node)
    builder.seen_text.update(id(n) for n in node.iter(W + "t"))
    level, listed = _word_style(package, node)
    block_kind: BlockKind = "table" if kind == "docx_table_cell" else "list" if listed else "text"
    if level is not None and text.strip():
        # Preserve heading text separately as context; cited text is unchanged.
        builder.heading = (*builder.heading[:level], unicodedata.normalize("NFC", text))
        block_kind = "heading"
    builder.add(
        kind,
        part,
        text,
        paragraph=paragraph,
        reason="office_word_content_unsupported" if unsupported else None,
        block_kind=block_kind,
        **coordinates,
    )


def _word_table(builder: _Builder, package: OfficePackage, table: Element, ordinal: int) -> None:
    grid = table.find(W + "tblGrid")
    columns = len(grid) if grid is not None else 0
    if not 0 < columns <= 1000:
        raise OoxmlPolicyError("office_table_grid_invalid")
    previous: dict[int, tuple[int, int, list[int]]] = {}
    rows = table.findall(W + "tr")
    for row_index, row in enumerate(rows):
        column = 0
        current: dict[int, tuple[int, int, list[int]]] = {}
        row_header = row.find(W + "trPr/" + W + "tblHeader")
        header = row_header is not None and row_header.get(W + "val") not in ("0", "false", "off")
        if _value(row, W + "trPr/" + W + "gridBefore") not in (None, "0") or _value(
            row, W + "trPr/" + W + "gridAfter"
        ) not in (None, "0"):
            raise OoxmlPolicyError("office_table_grid_unsupported")
        for cell in row.findall(W + "tc"):
            width = _integer(_value(cell, W + "tcPr/" + W + "gridSpan"), default=1, maximum=1000)
            if not width or column + width > columns:
                raise OoxmlPolicyError("office_table_grid_invalid")
            merge = cell.find(W + "tcPr/" + W + "vMerge")
            continuing = merge is not None and merge.get(W + "val") != "restart"
            if merge is not None and merge.get(W + "val") not in (None, "restart", "continue"):
                raise OoxmlPolicyError("office_table_merge_invalid")
            indices: list[int] = []
            if continuing:
                builder.seen_text.update(id(n) for n in cell.iter(W + "t"))
                origin = previous.get(column)
                if origin is None or origin[1] != width:
                    raise OoxmlPolicyError("office_table_merge_invalid")
                current[column] = origin
                for i in origin[2]:
                    builder.units[i] = replace(builder.units[i], row_span=row_index - origin[0] + 1)
                if any(x.text for x in cell.iter(W + "t")):
                    builder.add(
                        "unsupported",
                        "word/document.xml",
                        reason="office_merge_content_unsupported",
                        table=ordinal,
                        row=row_index,
                        column=column,
                    )
            for paragraph, child in enumerate(cell):
                if child.tag == W + "tcPr":
                    continue
                if child.tag != W + "p":
                    builder.add(
                        "unsupported",
                        "word/document.xml",
                        reason="office_cell_content_unsupported",
                        table=ordinal,
                        row=row_index,
                        column=column,
                    )
                    continue
                if continuing:
                    continue
                indices.append(len(builder.units))
                _word_paragraph(
                    builder,
                    package,
                    child,
                    "word/document.xml",
                    kind="docx_table_cell",
                    paragraph=len(indices) - 1,
                    table=ordinal,
                    row=row_index,
                    column=column,
                    column_span=width,
                    header=header,
                )
            if not indices and not continuing:
                builder.add(
                    "docx_table_cell",
                    "word/document.xml",
                    table=ordinal,
                    row=row_index,
                    column=column,
                    column_span=width,
                    header=header,
                )
                indices.append(len(builder.units) - 1)
            if merge is not None and not continuing:
                current[column] = (row_index, width, indices)
            column += width
        if column != columns:
            raise OoxmlPolicyError("office_table_grid_invalid")
        previous = current


def _docx(builder: _Builder, package: OfficePackage) -> None:
    root = package.xml.get("word/document.xml")
    if root is None or root.tag != W + "document":
        raise OoxmlPolicyError("office_document_invalid")
    body = root.find(W + "body")
    if body is None:
        raise OoxmlPolicyError("office_document_invalid")
    paragraph = table = 0
    for child in body:
        if child.tag == W + "p":
            _word_paragraph(builder, package, child, "word/document.xml", paragraph=paragraph)
            paragraph += 1
        elif child.tag == W + "tbl":
            _word_table(builder, package, child, table)
            table += 1
        elif child.tag != W + "sectPr":
            builder.add(
                "unsupported", "word/document.xml", reason="office_body_content_unsupported"
            )
    for part, node in package.xml.items():
        if (
            part.startswith("word/")
            and part != "word/document.xml"
            and node.tag
            in {
                W + s
                for s in ("hdr", "ftr", "footnotes", "endnotes", "comments", "glossaryDocument")
            }
        ) and (
            any((n.text or "").strip() for n in node.iter(W + "t"))
            or any(n.tag in (W + "drawing", W + "object", W + "pict") for n in node.iter())
        ):
            builder.add("unsupported", part, reason="office_nonbody_content_unsupported")


def _drawing_paragraph(node: Element) -> tuple[str, bool]:
    pieces: list[str] = []
    unsupported = False
    for child in node:
        if child.tag in (A + "pPr", A + "endParaRPr"):
            continue
        if child.tag == A + "br":
            pieces.append("\n")
        elif child.tag in (A + "r", A + "fld"):
            if any(n.tag not in (A + "rPr", A + "t") for n in child):
                unsupported = True
            pieces.extend(n.text or "" for n in child if n.tag == A + "t")
        else:
            unsupported = True
    return "".join(pieces), unsupported


def _pptx_table(builder: _Builder, node: Element, part: str, coordinates: Coordinates) -> None:
    grid = node.find(A + "tblGrid")
    columns = len(grid) if grid is not None else 0
    rows = node.findall(A + "tr")
    if not columns or columns > 1000 or len(rows) * columns > 100000:
        raise OoxmlPolicyError("office_table_grid_invalid")
    occupied: dict[tuple[int, int], tuple[int, int]] = {}
    props = node.find(A + "tblPr")
    header = props is not None and _truth(props.get("firstRow"))
    for row_index, row in enumerate(rows):
        cells = row.findall(A + "tc")
        if len(cells) != columns:
            raise OoxmlPolicyError("office_table_grid_invalid")
        for column, cell in enumerate(cells):
            merged = occupied.get((row_index, column))
            horizontal, vertical = _truth(cell.get("hMerge")), _truth(cell.get("vMerge"))
            if merged is not None:
                builder.seen_text.update(id(n) for n in cell.iter(A + "t"))
                if (
                    horizontal != (column > merged[1])
                    or vertical != (row_index > merged[0])
                    or any(n.text for n in cell.iter(A + "t"))
                ):
                    raise OoxmlPolicyError("office_table_merge_invalid")
                continue
            height = _integer(cell.get("rowSpan"), default=1)
            width = _integer(cell.get("gridSpan"), default=1)
            if (
                horizontal
                or vertical
                or not min(height, width)
                or row_index + height > len(rows)
                or column + width > columns
            ):
                raise OoxmlPolicyError("office_table_merge_invalid")
            for r in range(row_index, row_index + height):
                for c in range(column, column + width):
                    if (r, c) in occupied:
                        raise OoxmlPolicyError("office_table_merge_invalid")
                    occupied[r, c] = (row_index, column)
            paragraphs = cell.findall(A + "txBody/" + A + "p")
            if not paragraphs:
                raise OoxmlPolicyError("office_cell_text_missing")
            for ordinal, paragraph in enumerate(paragraphs):
                text, unsupported = _drawing_paragraph(paragraph)
                builder.seen_text.update(id(n) for n in paragraph.iter(A + "t"))
                cell_coordinates: Coordinates = {
                    **coordinates,
                    "row": row_index,
                    "column": column,
                    "row_span": height,
                    "column_span": width,
                    "header": header and row_index == 0,
                }
                builder.add(
                    "pptx_table_cell",
                    part,
                    text,
                    paragraph=ordinal,
                    block_kind="table",
                    reason="office_shape_content_unsupported" if unsupported else None,
                    **cell_coordinates,
                )


def _unread_graphic(shape: Element) -> bool:
    return not any((n.text or "").strip() for n in shape.iter(A + "t")) and any(
        n.tag in (A + "prstGeom", A + "custGeom", A + "solidFill", A + "gradFill", A + "pattFill")
        for n in shape.iter()
    )


def _shapes(
    builder: _Builder,
    tree: Element,
    part: str,
    base: Coordinates,
    *,
    notes: bool = False,
    group: tuple[int, ...] = (),
    seen: set[int] | None = None,
) -> None:
    if len(group) > 16:
        raise OoxmlPolicyError("office_group_limit")
    if seen is None:
        seen = set()
        root_identity = tree.find(P + "nvGrpSpPr/" + P + "cNvPr")
        root_id = _integer(
            root_identity.get("id") if root_identity is not None else None, maximum=4294967295
        )
        if not root_id:
            raise OoxmlPolicyError("office_shape_identity_invalid")
        seen.add(root_id)
    for shape in tree:
        if shape.tag in (P + "nvGrpSpPr", P + "grpSpPr"):
            continue
        if shape.tag not in (
            P + "sp",
            P + "grpSp",
            P + "pic",
            P + "graphicFrame",
            P + "cxnSp",
            P + "contentPart",
        ):
            builder.add("unsupported", part, reason="office_shape_content_unsupported", **base)
            continue
        builder.shapes += 1
        if builder.shapes > 10000:
            raise OoxmlPolicyError("office_shape_limit")
        identity = next(iter(shape.iter(P + "cNvPr")), None)
        shape_id = _integer(
            identity.get("id") if identity is not None else None, maximum=4294967295
        )
        if not shape_id or shape_id in seen:
            raise OoxmlPolicyError("office_shape_identity_invalid")
        seen.add(shape_id)
        coordinates: Coordinates = {**base, "shape_id": shape_id, "group_path": group}
        if shape.tag == P + "grpSp":
            _shapes(builder, shape, part, base, notes=notes, group=(*group, shape_id), seen=seen)
        elif shape.tag == P + "sp":
            txbody = shape.find(P + "txBody")
            paragraphs = txbody.findall(A + "p") if txbody is not None else []
            unread_graphic = _unread_graphic(shape)
            if not paragraphs:
                builder.add(
                    "pptx_notes" if notes else "pptx_shape",
                    part,
                    reason="office_shape_content_unsupported" if unread_graphic else None,
                    **coordinates,
                )
            for ordinal, paragraph in enumerate(paragraphs):
                text, unsupported = _drawing_paragraph(paragraph)
                builder.seen_text.update(id(n) for n in paragraph.iter(A + "t"))
                builder.add(
                    "pptx_notes" if notes else "pptx_shape",
                    part,
                    text,
                    paragraph=ordinal,
                    reason="office_shape_content_unsupported"
                    if unsupported or unread_graphic
                    else None,
                    **coordinates,
                )
        elif shape.tag == P + "graphicFrame":
            table = shape.find(A + "graphic/" + A + "graphicData/" + A + "tbl")
            if table is None:
                builder.add(
                    "unsupported", part, reason="office_graphic_content_unsupported", **coordinates
                )
            else:
                table_index = builder.tables.get(part, 0)
                builder.tables[part] = table_index + 1
                _pptx_table(builder, table, part, {**coordinates, "table": table_index})
        else:
            builder.add(
                "unsupported", part, reason="office_shape_content_unsupported", **coordinates
            )


def _pptx(builder: _Builder, package: OfficePackage) -> None:
    presentation = package.xml.get("ppt/presentation.xml")
    if presentation is None or presentation.tag != P + "presentation":
        raise OoxmlPolicyError("office_document_invalid")
    slides = presentation.findall(P + "sldIdLst/" + P + "sldId")
    if not 0 < len(slides) <= 200:
        raise OoxmlPolicyError("office_slide_limit")
    relations = {r.id: r for r in package.related("ppt/presentation.xml", "slide")}
    if len(relations) != len(slides):
        raise OoxmlPolicyError("office_slide_membership_invalid")
    seen_slides: set[int] = set()
    seen_parts: set[str] = set()
    for number, slide in enumerate(slides, 1):
        identity = _integer(slide.get("id"), maximum=4294967295)
        relation = relations.get(slide.get(R + "id", ""))
        if (
            not identity
            or identity in seen_slides
            or relation is None
            or relation.target in seen_parts
        ):
            raise OoxmlPolicyError("office_slide_identity_invalid")
        seen_slides.add(identity)
        seen_parts.add(relation.target)
        root = package.xml[relation.target]
        if root.tag != P + "sld":
            raise OoxmlPolicyError("office_slide_invalid")
        hidden = root.get("show") in ("0", "false", "off")
        if root.get("show") is not None:
            _truth(root.get("show"))
        base: Coordinates = {"slide": number, "slide_id": identity, "hidden": hidden}
        builder.add("slide", relation.target, **base)
        tree = root.find(P + "cSld/" + P + "spTree")
        if tree is None:
            raise OoxmlPolicyError("office_slide_invalid")
        _shapes(builder, tree, relation.target, base)
        for notes in package.related(relation.target, "notesSlide"):
            notes_root = package.xml[notes.target]
            tree = notes_root.find(P + "cSld/" + P + "spTree")
            if notes_root.tag != P + "notes" or tree is None:
                raise OoxmlPolicyError("office_notes_invalid")
            _shapes(builder, tree, notes.target, base, notes=True)
        # Static non-placeholder master/layout text or images contribute to the
        # rendered slide. Placeholder prompt text is editing metadata, not a
        # source paragraph; formatting inheritance does not supply slide text.
        for layout in package.related(relation.target, "slideLayout"):
            inherited = [
                layout.target,
                *(r.target for r in package.related(layout.target, "slideMaster")),
            ]
            for part in inherited:
                master_tree = package.xml[part].find(P + "cSld/" + P + "spTree")
                if master_tree is None:
                    raise OoxmlPolicyError("office_layout_invalid")
                for node in master_tree:
                    if node.tag in (P + "nvGrpSpPr", P + "grpSpPr"):
                        continue
                    placeholder = next(iter(node.iter(P + "ph")), None)
                    if placeholder is not None:
                        builder.seen_text.update(id(n) for n in node.iter(A + "t"))
                    if placeholder is None and (
                        any((n.text or "").strip() for n in node.iter(A + "t"))
                        or node.tag != P + "sp"
                    ):
                        builder.add(
                            "unsupported",
                            part,
                            reason="office_inherited_content_unsupported",
                            **base,
                        )


def parse_office(original: bytes, format: OfficeFormat) -> NativeOffice:
    if (
        format not in ("docx", "pptx")
        or not 0 < len(original) <= (10 if format == "docx" else 25) * 1048576
    ):
        raise OoxmlPolicyError("office_input_limit")
    package = read_package(original)
    main = package.related("", "officeDocument")
    part = "word/document.xml" if format == "docx" else "ppt/presentation.xml"
    expected_mime = "application/vnd.openxmlformats-officedocument." + (
        "wordprocessingml.document.main+xml"
        if format == "docx"
        else "presentationml.presentation.main+xml"
    )
    if len(main) != 1 or main[0].target != part or package.content_types.get(part) != expected_mime:
        raise OoxmlPolicyError("office_main_part_invalid")
    builder = _Builder()
    (_docx if format == "docx" else _pptx)(builder, package)
    for name, content_type in package.content_types.items():
        if content_type.startswith(
            ("image/", "application/vnd.openxmlformats-officedocument.drawingml.")
        ):
            builder.add("unsupported", name, reason="office_asset_content_unsupported")
    # No alternative markup, custom payload or hidden embedded package can be
    # silently omitted just because the main body happened to contain text.
    for name, root in package.xml.items():
        if root.tag in (
            P + "sldMaster",
            P + "sldLayout",
            P + "notesMaster",
            P + "handoutMaster",
        ) and any(
            next(iter(n.iter(P + "ph")), None) is None and _unread_graphic(n)
            for n in root.iter(P + "sp")
        ):
            builder.add("unsupported", name, reason="office_inherited_content_unsupported")
        if any(
            n.tag
            in {
                W + x
                for x in (
                    "drawing",
                    "pict",
                    "object",
                    "ins",
                    "del",
                    "moveFrom",
                    "moveTo",
                    "fldSimple",
                    "instrText",
                    "pPrChange",
                    "rPrChange",
                    "tblPrChange",
                    "tcPrChange",
                )
            }
            or n.tag in (A + "blip", P + "oleObj", P + "contentPart")
            for n in root.iter()
        ):
            builder.add(
                "unsupported", name, reason="office_embedded_or_revision_content_unsupported"
            )
        if any(n.tag in (_MC + "AlternateContent",) for n in root.iter()):
            builder.add("unsupported", name, reason="office_alternate_content_unsupported")
        if any(
            (n.tag in (W + "t", A + "t") and id(n) not in builder.seen_text)
            or (
                (n.tag.startswith(W) or n.tag.startswith(A))
                and n.tag not in (W + "t", A + "t")
                and (n.text or "").strip()
            )
            for n in root.iter()
        ):
            builder.add("unsupported", name, reason="office_unmapped_text_unsupported")
    for relations in package.relationships.values():
        for relation in relations:
            if not relation.type.startswith(REL_BASE) and not relation.type.endswith(
                "/metadata/core-properties"
            ):
                raise OoxmlPolicyError("office_relationship_type_unsupported")
    return builder.finish(format, original)
