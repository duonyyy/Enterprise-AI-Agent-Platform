"""Bounded OPC parsing inside the fixed Office image; never extract paths.

Local records and central records are reconciled before any native content is
interpreted. Expanded bytes and CRC are measured from the actual DEFLATE stream.
"""

from __future__ import annotations

import struct
import zlib
from dataclasses import dataclass
from xml.etree.ElementTree import Element, TreeBuilder
from xml.parsers import expat

from .ooxml_guards import (
    ArchiveGuard,
    ArchiveLimits,
    EntryHeader,
    OoxmlPolicyError,
    resolve_internal_target,
)

ARCHIVE_LIMITS = ArchiveLimits(5000, 32 * 1048576, 100 * 1048576, 100, 16, 1024, 65536)
REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
CT_NS = "http://schemas.openxmlformats.org/package/2006/content-types"
REL_BASE = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/"
_RELATIONSHIPS = frozenset(
    REL_BASE + name
    for name in (
        "officeDocument",
        "extended-properties",
        "custom-properties",
        "thumbnail",
        "styles",
        "stylesWithEffects",
        "numbering",
        "settings",
        "webSettings",
        "fontTable",
        "theme",
        "header",
        "footer",
        "footnotes",
        "endnotes",
        "comments",
        "slide",
        "slideLayout",
        "slideMaster",
        "notesSlide",
        "notesMaster",
        "handoutMaster",
        "presProps",
        "viewProps",
        "tableStyles",
        "image",
        "chart",
        "diagramData",
        "diagramLayout",
        "diagramQuickStyle",
        "diagramColors",
        "hyperlink",
    )
) | frozenset(
    {
        "http://schemas.openxmlformats.org/package/2006/relationships/metadata/core-properties",
        "http://schemas.openxmlformats.org/package/2006/relationships/metadata/thumbnail",
    }
)
_CONTENT_TYPES = frozenset(
    "application/vnd.openxmlformats-officedocument." + name
    for name in (
        "wordprocessingml.document.main+xml",
        "wordprocessingml.styles+xml",
        "wordprocessingml.stylesWithEffects+xml",
        "wordprocessingml.numbering+xml",
        "wordprocessingml.settings+xml",
        "wordprocessingml.webSettings+xml",
        "wordprocessingml.fontTable+xml",
        "wordprocessingml.header+xml",
        "wordprocessingml.footer+xml",
        "wordprocessingml.footnotes+xml",
        "wordprocessingml.endnotes+xml",
        "wordprocessingml.comments+xml",
        "presentationml.presentation.main+xml",
        "presentationml.slide+xml",
        "presentationml.slideLayout+xml",
        "presentationml.slideMaster+xml",
        "presentationml.notesSlide+xml",
        "presentationml.notesMaster+xml",
        "presentationml.handoutMaster+xml",
        "presentationml.presProps+xml",
        "presentationml.viewProps+xml",
        "presentationml.tableStyles+xml",
        "theme+xml",
        "extended-properties+xml",
        "custom-properties+xml",
        "drawingml.chart+xml",
        "drawingml.diagramData+xml",
        "drawingml.diagramLayout+xml",
        "drawingml.diagramStyle+xml",
        "drawingml.diagramColors+xml",
    )
) | frozenset(
    {
        "application/vnd.openxmlformats-package.relationships+xml",
        "application/vnd.openxmlformats-package.core-properties+xml",
        "application/xml",
        "text/xml",
        "image/png",
        "image/jpeg",
        "image/gif",
        "image/tiff",
        "image/x-emf",
        "image/x-wmf",
        "image/svg+xml",
    }
)
_CENTRAL = struct.Struct("<4s6H3I5H2I")
_LOCAL = struct.Struct("<4s5H3I2H")
_END = struct.Struct("<4s4H2IH")


def _extras(content: bytes) -> None:
    position = 0
    while position < len(content):
        if position + 4 > len(content):
            raise OoxmlPolicyError("archive_extra_invalid")
        kind, size = struct.unpack_from("<HH", content, position)
        position += 4 + size
        if kind in (1, 0x9901) or position > len(content):
            raise OoxmlPolicyError("archive_extra_unsupported")


@dataclass(frozen=True, slots=True)
class _Member:
    header: EntryHeader
    name_bytes: bytes
    offset: int


def read_archive(original: bytes) -> dict[str, bytes]:
    """Only the sandbox calls this on document bytes, including gold fixtures."""
    if not 22 <= len(original) <= 25 * 1048576:
        raise OoxmlPolicyError("archive_input_limit")
    end = original.rfind(b"PK\x05\x06", max(0, len(original) - 65557))
    if end < 0 or end + _END.size > len(original):
        raise OoxmlPolicyError("archive_end_invalid")
    _, disk, central_disk, disk_count, count, central_size, central_start, comment = (
        _END.unpack_from(original, end)
    )
    if (
        disk
        or central_disk
        or disk_count != count
        or not 0 < count <= 5000
        or end + 22 + comment != len(original)
        or central_start + central_size != end
    ):
        raise OoxmlPolicyError("archive_directory_invalid")
    members: list[_Member] = []
    position = central_start
    for _ in range(count):
        if position + 46 > end:
            raise OoxmlPolicyError("archive_directory_invalid")
        record = _CENTRAL.unpack_from(original, position)
        (
            signature,
            made,
            needed,
            flags,
            method,
            _,
            _,
            crc,
            compressed,
            expanded,
            namesize,
            extra,
            note,
            member_disk,
            _,
            mode,
            offset,
        ) = record
        stop = position + 46 + namesize + extra + note
        if signature != b"PK\x01\x02" or member_disk or needed > 20 or stop > end:
            raise OoxmlPolicyError("archive_directory_invalid")
        name_bytes = original[position + 46 : position + 46 + namesize]
        try:
            name = name_bytes.decode("utf-8" if flags & 0x800 else "cp437", errors="strict")
        except UnicodeDecodeError:
            raise OoxmlPolicyError("archive_name_invalid") from None
        _extras(original[position + 46 + namesize : position + 46 + namesize + extra])
        members.append(
            _Member(
                EntryHeader(
                    name,
                    compressed,
                    expanded,
                    crc,
                    flags,
                    mode >> 16 if made >> 8 == 3 else 0,
                    method,
                ),
                name_bytes,
                offset,
            )
        )
        position = stop
    if position != end:
        raise OoxmlPolicyError("archive_directory_invalid")
    guard = ArchiveGuard(ARCHIVE_LIMITS)
    result: dict[str, bytes] = {}
    position = 0
    for member in sorted(members, key=lambda item: item.offset):
        header = member.header
        if member.offset != position or position + 30 > central_start:
            raise OoxmlPolicyError("archive_overlap_or_gap")
        signature, needed, flags, method, _, _, crc, compressed, expanded, namesize, extra = (
            _LOCAL.unpack_from(original, position)
        )
        if (
            signature != b"PK\x03\x04"
            or needed > 20
            or flags != header.flags
            or method != header.compression_method
        ):
            raise OoxmlPolicyError("archive_local_mismatch")
        name_start = position + 30
        start = name_start + namesize + extra
        stop = start + header.compressed_bytes
        if (
            stop > central_start
            or original[name_start : name_start + namesize] != member.name_bytes
        ):
            raise OoxmlPolicyError("archive_local_mismatch")
        _extras(original[name_start + namesize : start])
        if flags & 8:
            if any(
                actual not in (0, expected)
                for actual, expected in zip(
                    (crc, compressed, expanded),
                    (header.crc32, header.compressed_bytes, header.expanded_bytes),
                    strict=True,
                )
            ):
                raise OoxmlPolicyError("archive_local_mismatch")
        elif (crc, compressed, expanded) != (
            header.crc32,
            header.compressed_bytes,
            header.expanded_bytes,
        ):
            raise OoxmlPolicyError("archive_local_mismatch")
        guard.begin_entry(header)
        chunks: list[bytes] = []
        consumed = 0
        decoder = zlib.decompressobj(-15) if method == 8 else None
        cursor = start
        try:
            while cursor < stop:
                pending = original[cursor : min(stop, cursor + 65536)]
                cursor += len(pending)
                if decoder is None:
                    guard.feed_expanded(pending)
                    chunks.append(pending)
                    consumed += len(pending)
                    continue
                while pending:
                    expanded_chunk = decoder.decompress(pending, 65536)
                    used = len(pending) - len(decoder.unconsumed_tail) - len(decoder.unused_data)
                    consumed += used
                    guard.feed_expanded(expanded_chunk)
                    chunks.append(expanded_chunk)
                    if decoder.unused_data or (not used and not expanded_chunk):
                        raise OoxmlPolicyError("archive_stream_mismatch")
                    pending = decoder.unconsumed_tail
            if decoder is not None and (
                not decoder.eof or decoder.unused_data or decoder.unconsumed_tail
            ):
                raise OoxmlPolicyError("archive_stream_mismatch")
        except zlib.error:
            raise OoxmlPolicyError("archive_stream_invalid") from None
        guard.finish_entry(compressed_bytes_observed=consumed)
        position = stop
        if flags & 8:
            if original[position : position + 4] == b"PK\x07\x08":
                position += 4
            if position + 12 > central_start or struct.unpack_from("<III", original, position) != (
                header.crc32,
                header.compressed_bytes,
                header.expanded_bytes,
            ):
                raise OoxmlPolicyError("archive_descriptor_mismatch")
            position += 12
        result[header.name] = b"".join(chunks)
    if position != central_start:
        raise OoxmlPolicyError("archive_overlap_or_gap")
    guard.finish_archive()
    return result


@dataclass(slots=True)
class XmlBudget:
    nodes: int = 0
    codepoints: int = 0


def read_xml(content: bytes, budget: XmlBudget) -> Element:
    """Expat has no DTD/entity/remote capability in this fixed configuration."""
    builder = TreeBuilder()
    parser = expat.ParserCreate(namespace_separator="}")
    depth = 0
    nodes = 0

    def reject(*args: object) -> None:
        raise OoxmlPolicyError("office_xml_feature_unsupported")

    def external(*args: object) -> int:
        raise OoxmlPolicyError("office_xml_feature_unsupported")

    def start(name: str, attrs: dict[str, str]) -> None:
        nonlocal depth, nodes
        depth += 1
        nodes += 1
        budget.nodes += 1
        if depth > 64 or nodes > 250000 or budget.nodes > 500000 or len(attrs) > 64:
            raise OoxmlPolicyError("office_xml_limit")
        if name.startswith("http://www.w3.org/2001/XInclude}"):
            reject()
        builder.start(
            "{" + name if "}" in name else name,
            {("{" + k if "}" in k else k): v for k, v in attrs.items()},
        )

    def end(name: str) -> None:
        nonlocal depth
        builder.end("{" + name if "}" in name else name)
        depth -= 1

    def data(text: str) -> None:
        budget.codepoints += len(text)
        if budget.codepoints > 2000000:
            raise OoxmlPolicyError("office_xml_text_limit")
        builder.data(text)

    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parser.CharacterDataHandler = data
    parser.StartDoctypeDeclHandler = reject
    parser.EntityDeclHandler = reject
    parser.ExternalEntityRefHandler = external
    parser.ProcessingInstructionHandler = reject
    parser.SetParamEntityParsing(expat.XML_PARAM_ENTITY_PARSING_NEVER)
    try:
        for offset in range(0, len(content), 65536):
            parser.Parse(content[offset : offset + 65536], False)
        parser.Parse(b"", True)
        return builder.close()
    except OoxmlPolicyError:
        raise
    except (expat.ExpatError, ValueError):
        raise OoxmlPolicyError("office_xml_invalid") from None


@dataclass(frozen=True, slots=True)
class Relationship:
    id: str
    type: str
    target: str


@dataclass(frozen=True, slots=True)
class OfficePackage:
    members: dict[str, bytes]
    xml: dict[str, Element]
    relationships: dict[str, tuple[Relationship, ...]]
    content_types: dict[str, str]

    def related(self, part: str, kind: str) -> tuple[Relationship, ...]:
        return tuple(r for r in self.relationships.get(part, ()) if r.type == REL_BASE + kind)


def read_package(original: bytes) -> OfficePackage:
    members = read_archive(original)
    budget = XmlBudget()
    xml = {
        name: read_xml(content, budget)
        for name, content in members.items()
        if name.endswith((".xml", ".rels"))
    }
    types = xml.get("[Content_Types].xml")
    if types is None or types.tag != "{" + CT_NS + "}Types":
        raise OoxmlPolicyError("office_content_types_invalid")
    defaults: dict[str, str] = {}
    overrides: dict[str, str] = {}
    for child in types:
        if child.tag == "{" + CT_NS + "}Default":
            key = child.get("Extension", "")
            target = defaults
        elif child.tag == "{" + CT_NS + "}Override":
            key = child.get("PartName", "")
            if not key.startswith("/"):
                raise OoxmlPolicyError("office_content_types_invalid")
            key = key[1:]
            target = overrides
            if key not in members:
                raise OoxmlPolicyError("office_content_types_invalid")
        else:
            raise OoxmlPolicyError("office_content_types_invalid")
        value = child.get("ContentType", "")
        if (
            not key
            or key in target
            or not value
            or any(s in value.casefold() for s in ("macro", "activex", "oleobject", "vbaproject"))
        ):
            raise OoxmlPolicyError("office_content_types_unsupported")
        target[key] = value
    resolved: dict[str, str] = {}
    for name in members:
        if name.endswith("/") or name == "[Content_Types].xml":
            continue
        value = overrides.get(name, defaults.get(name.rsplit(".", 1)[-1], ""))
        if not value:
            raise OoxmlPolicyError("office_content_type_missing")
        if value not in _CONTENT_TYPES:
            raise OoxmlPolicyError("office_content_types_unsupported")
        resolved[name] = value
        if (value.endswith("+xml") or value in ("application/xml", "text/xml")) and name not in xml:
            xml[name] = read_xml(members[name], budget)
    relationships: dict[str, tuple[Relationship, ...]] = {}
    for name, root in xml.items():
        if not name.endswith(".rels"):
            continue
        if name == "_rels/.rels":
            source = ""
        else:
            parent, _, leaf = name.rpartition("/_rels/")
            source = parent + "/" + leaf.removesuffix(".rels")
            if not parent or source not in members:
                raise OoxmlPolicyError("office_relationship_owner_invalid")
        if root.tag != "{" + REL_NS + "}Relationships":
            raise OoxmlPolicyError("office_relationship_invalid")
        entries: list[Relationship] = []
        seen: set[str] = set()
        for child in root:
            identity, kind = child.get("Id", ""), child.get("Type", "")
            if kind not in _RELATIONSHIPS:
                raise OoxmlPolicyError("office_relationship_type_unsupported")
            if (
                child.tag != "{" + REL_NS + "}Relationship"
                or not identity
                or identity in seen
                or len(identity) > 128
            ):
                raise OoxmlPolicyError("office_relationship_invalid")
            if (
                any(s in kind.casefold() for s in ("vbaproject", "oleobject", "activex"))
                or kind.rsplit("/", 1)[-1] == "package"
            ):
                raise OoxmlPolicyError("office_relationship_unsupported")
            resolved_target = resolve_internal_target(
                source_part=source or None,
                target=child.get("Target", ""),
                target_mode=child.get("TargetMode"),
                members=frozenset(members),
                limits=ARCHIVE_LIMITS,
            )
            entries.append(Relationship(identity, kind, resolved_target))
            seen.add(identity)
        relationships[source] = tuple(entries)
    # A package cannot hide an extra native part by leaving it outside the
    # relationships graph. Relationship parts are owned by their source part.
    reached: set[str] = set()
    pending = [""]
    while pending:
        owner = pending.pop()
        for relation in relationships.get(owner, ()):
            if relation.target not in reached:
                reached.add(relation.target)
                pending.append(relation.target)
    if any(name not in reached for name in resolved if not name.endswith(".rels")):
        raise OoxmlPolicyError("office_part_membership_invalid")
    relationship_namespace = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
    for name, root in xml.items():
        identities = {r.id for r in relationships.get(name, ())}
        if any(
            value not in identities
            for node in root.iter()
            for key, value in node.attrib.items()
            if key.startswith(relationship_namespace)
        ):
            raise OoxmlPolicyError("office_relationship_reference_invalid")
    return OfficePackage(members, xml, relationships, resolved)
