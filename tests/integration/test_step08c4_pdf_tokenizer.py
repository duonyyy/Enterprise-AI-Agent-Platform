"""Real offline E5 + synthetic page observations. No PDF parser/storage qualification."""

import hashlib
import os
from pathlib import Path

import pytest
from jobs_worker.knowledge.chunking import ChunkOptions, plan_chunks
from jobs_worker.knowledge.pdf_coverage import (
    PageBlock,
    PageObservation,
    PdfCoverageLimits,
    assess_pdf_pages,
    bind_pdf_text,
)
from jobs_worker.knowledge.text_adapters import LocalE5Tokenizer, UnicodeGraphemes
from jobs_worker.knowledge.text_core import Span, TextLimits, decode_text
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


@pytest.mark.parametrize(
    "source",
    [
        "Tiếng Việt 👩‍💻 qua trang giữ nguyên.",
        "Header same evidence " * 300 + "END",
    ],
)
@pytest.mark.parametrize("overlap", [0, 48])
def test_real_chunker_keeps_every_page_mapping_exact_hash_and_no_inference(
    counter, source, overlap
):
    document = decode_text(source.encode())
    # Native page boundary inside ONE semantic paragraph: no synthetic LF/formfeed.
    boundary = source.index(" ") + 1
    limits = PdfCoverageLimits(3, 3)
    observations = (
        PageObservation(1, "text", "extracted", True, 0, (PageBlock(0, Span(0, boundary)),)),
        PageObservation(2, "blank", "not_attempted", True, 0),
        PageObservation(
            3, "text", "extracted", True, 0, (PageBlock(0, Span(boundary, len(source))),)
        ),
    )
    assessment = assess_pdf_pages(3, observations, limits=limits)
    mapping = bind_pdf_text(document, assessment, limits=limits, text_limits=TextLimits())
    chunks = plan_chunks(document, counter, UnicodeGraphemes(), ChunkOptions(384, overlap))
    assert len(chunks) >= 1
    assert [s.page_number for s in mapping.locate(document, chunks[0].span)] == [1, 3]
    covered = [False] * len(source)
    for chunk in chunks:
        sources = mapping.locate(document, chunk.span)
        assert "".join(
            document.text[s.span.start : s.span.end] for s in sources
        ) == chunk.cited_text(document)
        assert sources[0].span.start == chunk.span.start
        assert sources[-1].span.end == chunk.span.end
        assert chunk.token_count == counter.count(
            chunk.embedding_input(document), special_tokens=True
        )
        assert chunk.token_count <= 384
        for fragment in sources:
            assert (
                fragment.text_sha256
                == hashlib.sha256(
                    source[fragment.span.start : fragment.span.end].encode()
                ).hexdigest()
            )
            assert fragment.box is None and fragment.frame is None
        covered[chunk.span.start : chunk.span.end] = [True] * (chunk.span.end - chunk.span.start)
    assert all(covered)
    assert document.text == source
