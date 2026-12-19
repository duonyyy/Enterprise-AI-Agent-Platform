"""Fixed offline preparation executable. stdin is format LF original bytes."""

import hashlib
import json
import sys
import unicodedata
from importlib.metadata import version
from pathlib import Path

# Fixed build-owned package tree. No document-controlled path/import/argv.
sys.path.insert(0, "/opt/text/code")

from jobs_worker.knowledge.chunking import ChunkOptions, plan_chunks
from jobs_worker.knowledge.markdown_adapter import analyze_markdown
from jobs_worker.knowledge.text_adapters import TOKENIZER_ASSETS, UnicodeGraphemes
from jobs_worker.knowledge.text_core import TextPreparationError, decode_text
from platform_common.e5_identity import EMBEDDING_REVISION


class FixedCounter:
    def __init__(self) -> None:
        from tokenizers import Tokenizer

        source = json.loads(Path("/opt/text/e5-backend-source.json").read_bytes())
        data = Path("/opt/text/e5-backend.json").read_bytes()
        if source != {
            "revision": EMBEDDING_REVISION,
            "source_assets": {k: v[1] for k, v in TOKENIZER_ASSETS.items()},
            "transformers": version("transformers"),
            "tokenizers": version("tokenizers"),
            "backend_sha256": hashlib.sha256(data).hexdigest(),
        }:
            raise TextPreparationError("tokenizer_asset_mismatch")
        # Both files and source assets are immutable parts of the image. Loading
        # from the file avoids an extra UTF-8/Python-string copy at peak memory.
        del data
        self.backend = Tokenizer.from_file("/opt/text/e5-backend.json")
        self.backend.no_truncation()
        self.backend.no_padding()

    def count(self, text: str, *, special_tokens: bool) -> int:
        return len(self.backend.encode(text, add_special_tokens=special_tokens).ids)


def run() -> None:
    header = sys.stdin.buffer.readline(5)
    if header not in (b"txt\n", b"md\n"):
        raise TextPreparationError("text_format_invalid")
    original = sys.stdin.buffer.read(5 * 1048576 + 1)
    document = decode_text(original)
    if header == b"md\n":
        document = analyze_markdown(document)
    counter = FixedCounter()
    chunks = plan_chunks(document, counter, UnicodeGraphemes(), ChunkOptions(384, 48))
    result = {
        "revision": 1,
        "format": header[:2].decode() if header == b"md\n" else "txt",
        "original_sha256": hashlib.sha256(original).hexdigest(),
        "unicode_data_version": unicodedata.unidata_version,
        "dependencies": {
            name: version(name)
            for name in ("markdown-it-py", "regex", "tokenizers", "transformers")
        },
        "text": document.text,
        "transformations": document.transformations,
        "blocks": [
            {
                "span": [b.span.start, b.span.end],
                "kind": b.kind,
                "heading_path": b.heading_path,
                "lines": b.lines,
                "table_rows": [[r.start, r.end] for r in b.table_rows],
            }
            for b in document.blocks
        ],
        "chunks": [
            {"span": [c.span.start, c.span.end], "context": c.context, "token_count": c.token_count}
            for c in chunks
        ],
    }
    data = json.dumps(
        result, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode()
    if len(data) > 33554432:
        raise TextPreparationError("text_output_limit")
    sys.stdout.buffer.write(data)


if __name__ == "__main__":
    try:
        run()
    except TextPreparationError as exc:
        sys.stdout.buffer.write(json.dumps({"error": str(exc)}).encode())
