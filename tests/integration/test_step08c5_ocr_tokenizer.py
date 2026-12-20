"""Real offline E5 over synthetic TSV text; not real engine/IR/storage proof."""

import hashlib
import os
import unicodedata
from pathlib import Path

import pytest
from jobs_worker.knowledge.chunking import ChunkOptions, plan_chunks
from jobs_worker.knowledge.ocr_raster import RasterPage, RasterRegion
from jobs_worker.knowledge.ocr_tsv import TSV_HEADER, TsvLimits, decode_tesseract_tsv
from jobs_worker.knowledge.text_adapters import LocalE5Tokenizer, UnicodeGraphemes
from jobs_worker.knowledge.text_core import decode_text
from platform_common.e5_identity import EMBEDDING_REVISION


@pytest.fixture(scope="module")
def counter():
    assets = Path(
        os.environ.get(
            "C2_E5_TOKENIZER_DIR",
            str(
                Path(__file__).resolve().parents[2]
                / "artifacts/step08c2-assets"
                / EMBEDDING_REVISION
            ),
        )
    )
    return LocalE5Tokenizer(assets)


@pytest.mark.parametrize("overlap", [0, 48])
@pytest.mark.parametrize("raw", ["e\u0301 👩‍💻 15/12/2026 1.000,50VND", "TiếngViệt" * 300])
def test_raw_ocr_to_shared_normalization_and_real_token_cap_no_inference(counter, raw, overlap):
    region = RasterRegion(RasterPage(9, 1000, 2000), 0, 0, 0, 1000, 2000)
    # Single observed word, kept intact in raw TSV. No inferred word separators.
    source = (
        TSV_HEADER
        + "\n1\t1\t0\t0\t0\t0\t0\t0\t1000\t2000\t-1\t\n"
        + "2\t1\t1\t0\t0\t0\t0\t0\t1000\t2000\t-1\t\n"
        + "3\t1\t1\t1\t0\t0\t0\t0\t1000\t2000\t-1\t\n"
        + "4\t1\t1\t1\t1\t0\t0\t0\t1000\t2000\t-1\t\n"
        + f"5\t1\t1\t1\t1\t1\t10\t20\t900\t100\t-1\t{raw}\n"
    ).encode()
    observed = decode_tesseract_tsv(source, region, limits=TsvLimits(65536, 20, 2, 10000))
    assert observed.words[0].text == raw and observed.region.page.number == 9
    assert observed.tsv_sha256 == hashlib.sha256(source).hexdigest()
    assert observed.words[0].raw_confidence is None
    document = decode_text(observed.words[0].text.encode())
    expected = unicodedata.normalize("NFC", raw)
    assert document.text == expected
    assert document.transformations == ("unicode_to_nfc",)
    chunks = plan_chunks(document, counter, UnicodeGraphemes(), ChunkOptions(384, overlap))
    covered = [False] * len(expected)
    for chunk in chunks:
        assert chunk.cited_text(document) == expected[chunk.span.start : chunk.span.end]
        assert chunk.token_count == counter.count(
            chunk.embedding_input(document), special_tokens=True
        )
        assert chunk.token_count <= 384
        covered[chunk.span.start : chunk.span.end] = [True] * (chunk.span.end - chunk.span.start)
    assert all(covered)
    if len(raw) > 1000:
        assert len(chunks) > 1
    # Full-word box is never claimed as character geometry for clipped chunks.
    # No serialized OCR native locator or activated processing result is issued.
