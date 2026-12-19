"""Author synthetic PNG-backed PDFs with known geometry; no host PDF parser."""

import struct
import zlib


def rgb_png(data):
    width, height, depth, color = struct.unpack_from(">IIBB", data, 16)
    assert depth == 8 and color in (2, 6)
    channels = 3 if color == 2 else 4
    compressed = bytearray()
    position = 8
    while position < len(data):
        size = struct.unpack_from(">I", data, position)[0]
        if data[position + 4 : position + 8] == b"IDAT":
            compressed.extend(data[position + 8 : position + 8 + size])
        position += size + 12
    raw = zlib.decompress(compressed)
    stride = width * channels
    previous = bytearray(stride)
    rgb = bytearray()
    for y in range(height):
        start = y * (stride + 1)
        kind, row = raw[start], bytearray(raw[start + 1 : start + 1 + stride])
        assert kind in range(5)
        for i in range(stride):
            a = row[i - channels] if i >= channels else 0
            b = previous[i]
            c = previous[i - channels] if i >= channels else 0
            if kind == 1:
                correction = a
            elif kind == 2:
                correction = b
            elif kind == 3:
                correction = (a + b) // 2
            elif kind == 4:
                p = a + b - c
                distances = abs(p - a), abs(p - b), abs(p - c)
                correction = (a, b, c)[distances.index(min(distances))]
            else:
                correction = 0
            row[i] = (row[i] + correction) & 255
        if channels == 3:
            rgb.extend(row)
        else:
            for i in range(0, stride, 4):
                assert row[i + 3] == 255
                rgb.extend(row[i : i + 3])
        previous = row
    return width, height, bytes(rgb)


def scanned_pdf(png, *, mixed=False, rotation=0):
    width, height, rgb = rgb_png(png)
    encoded = zlib.compress(rgb)
    stream = b"q 576 0 0 384 12 20 cm /Im1 Do Q"
    if mixed:
        stream = b"BT /F1 12 Tf 20 435 Td (Native heading) Tj ET\n" + stream
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Count 1 /Kids [3 0 R] >>",
        f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 600 460] /Rotate {rotation} /Resources << /Font << /F1 4 0 R >> /XObject << /Im1 5 0 R >> >> /Contents 6 0 R >>".encode(),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        f"<< /Type /XObject /Subtype /Image /Width {width} /Height {height} /ColorSpace /DeviceRGB /BitsPerComponent 8 /Filter /FlateDecode /Length {len(encoded)} >>\nstream\n".encode()
        + encoded
        + b"\nendstream",
        f"<< /Length {len(stream)} >>\nstream\n".encode() + stream + b"\nendstream",
    ]
    output = bytearray(b"%PDF-1.7\n")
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
