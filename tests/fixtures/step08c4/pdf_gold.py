"""Deterministic synthetic PDF bytes authored without running a host PDF parser."""

import struct
import zlib
from dataclasses import dataclass


@dataclass(frozen=True)
class Page:
    content: bytes = b"BT /F1 12 Tf 50 260 Td (Alpha page 1) Tj ET"
    image: bool = False
    rotation: int = 0
    crop: tuple[int, int, int, int] = (0, 0, 300, 300)
    extra: bytes = b""
    compressed: bool = False
    resources_indirect: bool = False
    media: tuple[int, int] = (300, 300)


def pdf(
    pages: tuple[Page, ...] = (Page(),), *, catalog: bytes = b"", count: int | None = None
) -> bytes:
    objects: list[bytes] = [b"", b"", b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    page_ids = []
    for page in pages:
        content_id = len(objects) + 1
        stream = page.content
        if page.image:
            stream += b"\nq 120 0 0 60 60 60 cm /Im1 Do Q"
        if page.compressed:
            stream = zlib.compress(stream)
        objects.append(
            b"<< /Length "
            + str(len(stream)).encode()
            + (b" /Filter /FlateDecode" if page.compressed else b"")
            + b" >>\nstream\n"
            + stream
            + b"\nendstream"
        )
        image_id = 0
        if page.image:
            image_id = len(objects) + 1
            # Solid red image: the crop must contain these pixels, regardless of
            # PDF rotation/crop offsets. It is mandatory, never called decorative.
            encoded = zlib.compress(bytes((255, 0, 0)) * 16 * 8)
            objects.append(
                b"<< /Type /XObject /Subtype /Image /Width 16 /Height 8 /ColorSpace /DeviceRGB /BitsPerComponent 8 /Filter /FlateDecode /Length "
                + str(len(encoded)).encode()
                + b" >>\nstream\n"
                + encoded
                + b"\nendstream"
            )
        resources = b"<< /Font << /F1 3 0 R >>"
        if image_id:
            resources += f" /XObject << /Im1 {image_id} 0 R >>".encode()
        resources += b" >>"
        if page.resources_indirect:
            font_dictionary = len(objects) + 1
            objects.append(b"<< /F1 3 0 R >>")
            resources = resources.replace(b"<< /F1 3 0 R >>", f"{font_dictionary} 0 R".encode())
            resources_id = len(objects) + 1
            objects.append(resources)
            resources = f"{resources_id} 0 R".encode()
        page_id = len(objects) + 1
        page_ids.append(page_id)
        crop = " ".join(str(n) for n in page.crop)
        objects.append(
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {page.media[0]} {page.media[1]}] /CropBox [{crop}] /Rotate {page.rotation} /Resources ".encode()
            + resources
            + f" /Contents {content_id} 0 R ".encode()
            + page.extra
            + b" >>"
        )
    objects[0] = b"<< /Type /Catalog /Pages 2 0 R " + catalog + b" >>"
    objects[1] = (
        f"<< /Type /Pages /Count {len(pages) if count is None else count} /Kids [".encode()
        + b" ".join(f"{n} 0 R".encode() for n in page_ids)
        + b"] >>"
    )
    output = bytearray(b"%PDF-1.7\n%\xe2\xe3\xcf\xd3\n")
    offsets = [0]
    for number, value in enumerate(objects, 1):
        offsets.append(len(output))
        output.extend(f"{number} 0 obj\n".encode() + value + b"\nendobj\n")
    xref = len(output)
    output.extend(f"xref\n0 {len(offsets)}\n0000000000 65535 f \n".encode())
    for offset in offsets[1:]:
        output.extend(f"{offset:010} 00000 n \n".encode())
    output.extend(
        f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    )
    return bytes(output)


def unicode_pdf(font: bytes, text: str) -> bytes:
    """Embed a trusted test TTF with explicit glyph/CID/Unicode maps.

    Fixture construction only. Never parses user PDF bytes. The font is not
    committed or provisioned into the parser image.
    """
    tables = {}
    for i in range(struct.unpack_from(">H", font, 4)[0]):
        tag, _, offset, size = struct.unpack_from(">4sIII", font, 12 + i * 16)
        tables[tag] = font[offset : offset + size]
    cmap = tables[b"cmap"]
    maps = []
    for i in range(struct.unpack_from(">H", cmap, 2)[0]):
        _, _, offset = struct.unpack_from(">HHI", cmap, 4 + i * 8)
        if struct.unpack_from(">H", cmap, offset)[0] == 4:
            maps.append(cmap[offset:])
    assert maps, "Test font must provide a Unicode BMP cmap"
    cmap = maps[-1]
    segments = struct.unpack_from(">H", cmap, 6)[0] // 2

    def glyph(code):
        for i in range(segments):
            end = struct.unpack_from(">H", cmap, 14 + i * 2)[0]
            start = struct.unpack_from(">H", cmap, 16 + segments * 2 + i * 2)[0]
            if start <= code <= end:
                delta = struct.unpack_from(">h", cmap, 16 + segments * 4 + i * 2)[0]
                pos = 16 + segments * 6 + i * 2
                shift = struct.unpack_from(">H", cmap, pos)[0]
                value = (
                    code
                    if not shift
                    else struct.unpack_from(">H", cmap, pos + shift + (code - start) * 2)[0]
                )
                return (value + delta) & 65535 if value else 0
        return 0

    chars = list(dict.fromkeys(text))
    gids = [glyph(ord(c)) for c in chars]
    assert all(gids), "Gold needs actual glyphs; missing font coverage is an error"
    mapping = b"\0\0" + b"".join(struct.pack(">H", n) for n in gids)
    pairs = b"\n".join(
        f"<{i:04x}> <{c.encode('utf-16-be').hex()}>".encode() for i, c in enumerate(chars, 1)
    )
    unicode_map = (
        b"/CIDInit /ProcSet findresource begin 12 dict begin begincmap /CIDSystemInfo << /Registry (Adobe) /Ordering (UCS) /Supplement 0 >> def /CMapName /Gold def /CMapType 2 def 1 begincodespacerange <0000> <ffff> endcodespacerange "
        + str(len(chars)).encode()
        + b" beginbfchar\n"
        + pairs
        + b"\nendbfchar endcmap CMapName currentdict /CMap defineresource pop end end"
    )
    content = (
        b"BT /F1 10 Tf 20 260 Td <"
        + b"".join(f"{chars.index(c) + 1:04x}".encode() for c in text)
        + b"> Tj ET"
    )

    def stream(data, extra=b""):
        compressed = zlib.compress(data)
        return (
            b"<< /Filter /FlateDecode /Length "
            + str(len(compressed)).encode()
            + b" "
            + extra
            + b" >>\nstream\n"
            + compressed
            + b"\nendstream"
        )

    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Count 1 /Kids [3 0 R] >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 300] /Resources << /Font << /F1 4 0 R >> >> /Contents 9 0 R >>",
        b"<< /Type /Font /Subtype /Type0 /BaseFont /Gold /Encoding /Identity-H /DescendantFonts [5 0 R] /ToUnicode 8 0 R >>",
        b"<< /Type /Font /Subtype /CIDFontType2 /BaseFont /Gold /CIDSystemInfo << /Registry (Adobe) /Ordering (Identity) /Supplement 0 >> /FontDescriptor 6 0 R /DW 1000 /CIDToGIDMap 10 0 R >>",
        b"<< /Type /FontDescriptor /FontName /Gold /Flags 32 /FontBBox [-1000 -1000 3000 3000] /ItalicAngle 0 /Ascent 1000 /Descent -300 /CapHeight 700 /StemV 80 /FontFile2 7 0 R >>",
        stream(font, b"/Length1 " + str(len(font)).encode()),
        stream(unicode_map),
        stream(content),
        stream(mapping),
    ]
    out = bytearray(b"%PDF-1.7\n")
    offsets = [0]
    for i, o in enumerate(objects, 1):
        offsets.append(len(out))
        out.extend(f"{i} 0 obj\n".encode() + o + b"\nendobj\n")
    xref = len(out)
    out.extend(f"xref\n0 {len(offsets)}\n0000000000 65535 f \n".encode())
    for offset in offsets[1:]:
        out.extend(f"{offset:010} 00000 n \n".encode())
    out.extend(
        f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    )
    return bytes(out)


def png_center_rgb(data: bytes) -> tuple[int, int, int]:
    """Independent stdlib pixel oracle for bounded RGB/RGBA gold crops."""
    width, height, depth, color = struct.unpack_from(">IIBB", data, 16)
    assert depth == 8 and color in (2, 6)
    channels = 3 if color == 2 else 4
    compressed = bytearray()
    position = 8
    while position < len(data):
        size = struct.unpack_from(">I", data, position)[0]
        if data[position + 4 : position + 8] == b"IDAT":
            compressed.extend(data[position + 8 : position + 8 + size])
        position += 12 + size
    raw = zlib.decompress(compressed)
    stride = width * channels
    previous = bytearray(stride)
    for y in range(height // 2 + 1):
        start = y * (stride + 1)
        kind = raw[start]
        row = bytearray(raw[start + 1 : start + 1 + stride])
        assert kind in range(5)
        for i in range(stride):
            left = row[i - channels] if i >= channels else 0
            up = previous[i]
            upper_left = previous[i - channels] if i >= channels else 0
            if kind == 1:
                value = left
            elif kind == 2:
                value = up
            elif kind == 3:
                value = (left + up) // 2
            elif kind == 4:
                p = left + up - upper_left
                distances = (abs(p - left), abs(p - up), abs(p - upper_left))
                value = (left, up, upper_left)[distances.index(min(distances))]
            else:
                value = 0
            row[i] = (row[i] + value) & 255
        previous = row
    i = width // 2 * channels
    return row[i], row[i + 1], row[i + 2]
