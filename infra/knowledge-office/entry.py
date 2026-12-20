"""Fixed offline Office executable: format LF original; bounded JSON only."""

import hashlib
import json
import sys
import unicodedata
from dataclasses import asdict
from importlib.metadata import version

sys.path.insert(0, "/opt/text")
sys.path.insert(0, "/opt/text/code")
from jobs_worker.knowledge.chunking import ChunkOptions, plan_chunks
from jobs_worker.knowledge.office_parser import parse_office
from jobs_worker.knowledge.ooxml_guards import OoxmlPolicyError
from jobs_worker.knowledge.text_adapters import UnicodeGraphemes
from jobs_worker.knowledge.text_core import TextPreparationError
from text_entry import FixedCounter


def run() -> None:
    header = sys.stdin.buffer.readline(6)
    if header not in (b"docx\n", b"pptx\n"):
        raise OoxmlPolicyError("office_input_limit")
    format = "docx" if header == b"docx\n" else "pptx"
    original = sys.stdin.buffer.read((10 if format == "docx" else 25) * 1048576 + 1)
    office = parse_office(original, format)
    document = office.document
    chunks = (
        plan_chunks(document, FixedCounter(), UnicodeGraphemes(), ChunkOptions(384, 48))
        if document
        else ()
    )
    result = {
        "revision": 1,
        "format": format,
        "original_sha256": hashlib.sha256(original).hexdigest(),
        "unicode_data_version": unicodedata.unidata_version,
        "dependencies": {
            n: version(n) for n in ("markdown-it-py", "regex", "tokenizers", "transformers")
        },
        "units": [asdict(u) for u in office.units],
        "text": document.text if document else None,
        "transformations": document.transformations if document else (),
        "blocks": [
            {
                "span": [b.span.start, b.span.end],
                "kind": b.kind,
                "heading_path": b.heading_path,
                "lines": b.lines,
                "table_rows": [[r.start, r.end] for r in b.table_rows],
            }
            for b in document.blocks
        ]
        if document
        else [],
        "chunks": [
            {"span": [c.span.start, c.span.end], "context": c.context, "token_count": c.token_count}
            for c in chunks
        ],
    }
    raw = json.dumps(
        result, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode()
    if len(raw) > 33554432:
        raise OoxmlPolicyError("office_output_limit")
    sys.stdout.buffer.write(raw)


if __name__ == "__main__":
    try:
        run()
    except (OoxmlPolicyError, TextPreparationError) as exc:
        sys.stdout.buffer.write(json.dumps({"error": str(exc)}).encode())
