"""Fixed OCR renderer profile: C4 backend with100-page cap and grid denial.

Imported module/path/options are build-owned. No document-controlled import.
Detected table rules are unsupported evidence; no invented table cell mapping.
"""

import base64
import io
import json
import runpy
import sys

from PIL import Image

backend = runpy.run_path("/opt/pdf/entry.py")
extract = backend["extract"]
extract.__globals__["MAX_PAGES"] = 100


def has_rules(png):
    with Image.open(io.BytesIO(png)) as image:
        image = image.convert("L")
        width, height = image.size
        # Downsample is used only to reject possible grid evidence, never to
        # recognize text or generate coordinates/quality scores.
        image.thumbnail((1000, 1000))
        width, height = image.size
        pixels = image.load()
        horizontal = sum(
            sum(pixels[x, y] < 210 for x in range(width)) > width * 0.55 for y in range(height)
        )
        vertical = sum(
            sum(pixels[x, y] < 210 for y in range(height)) > height * 0.55 for x in range(width)
        )
        # A uniformly filled image is unresolved OCR evidence, not a ruled
        # table. Rules occupy narrow bands separated by unruled background.
        return 2 <= horizontal < height * 0.2 and 2 <= vertical < width * 0.2


def main():
    data = sys.stdin.buffer.read(25 * 1048576 + 1)
    try:
        if not 8 <= len(data) <= 25 * 1048576:
            raise backend["Rejected"]("pdf_input_limit")
        value = extract(data)
        for page in value["pages"]:
            for region in page["regions"]:
                if has_rules(base64.b64decode(region["png"], validate=True)):
                    raise backend["Rejected"]("pdf_reading_order_unsupported")
        output = json.dumps(value, ensure_ascii=True, separators=(",", ":")).encode()
        if len(output) > 32 * 1048576:
            raise backend["Rejected"]("pdf_output_limit")
    except backend["Rejected"] as exc:
        output = json.dumps({"error": str(exc)}).encode()
    except (ValueError, TypeError, KeyError, IndexError, OverflowError, RecursionError, OSError):
        output = b'{"error":"pdf_structure_invalid"}'
    sys.stdout.buffer.write(output)


if __name__ == "__main__":
    main()
