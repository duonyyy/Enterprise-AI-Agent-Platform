"""Offline Markdown source-map adapter. It parses tokens, never renders HTML.

Original normalized syntax/whitespace survives verbatim. Tables have exact row
spans; no cell columns/merged-cell locators are fabricated from parser output.
"""

from dataclasses import replace
from importlib.metadata import version

from .text_core import (
    DEFAULT_TEXT_LIMITS,
    BlockKind,
    Checkpoint,
    PreparedText,
    Span,
    TextBlock,
    TextLimits,
    TextPreparationError,
    no_checkpoint,
    validate_text,
)


def analyze_markdown(
    document: PreparedText,
    *,
    limits: TextLimits = DEFAULT_TEXT_LIMITS,
    checkpoint: Checkpoint = no_checkpoint,
) -> PreparedText:
    validate_text(document, limits=limits)
    checkpoint()
    try:
        from markdown_it import MarkdownIt
    except ImportError:
        raise TextPreparationError("markdown_dependency_unavailable") from None

    if version("markdown-it-py") != "4.2.0":
        raise TextPreparationError("markdown_dependency_mismatch")

    # HTML is recognized to preserve native block boundaries, never rendered.
    parser = MarkdownIt("commonmark", {"html": True, "maxNesting": 32}).enable("table")
    tokens = parser.parse(document.text)
    checkpoint()
    offsets = [0]
    for line in document.text.split("\n"):
        offsets.append(min(offsets[-1] + len(line) + 1, len(document.text)))
    blocks: list[TextBlock] = []
    headings: list[tuple[int, str]] = []
    list_depth = 0
    covered = 0
    for index, token in enumerate(tokens):
        checkpoint()
        if token.type in {"bullet_list_open", "ordered_list_open"}:
            list_depth += 1
        elif token.type in {"bullet_list_close", "ordered_list_close"}:
            list_depth -= 1
        if token.map is None or token.type not in {
            "heading_open",
            "paragraph_open",
            "fence",
            "code_block",
            "table_open",
            "html_block",
        }:
            continue
        first, last = token.map
        start, end = offsets[first], offsets[last]
        if start < covered or start == end:
            continue
        if start > covered:
            blocks.append(
                TextBlock(Span(covered, start), heading_path=tuple(h for _, h in headings))
            )
        kind: BlockKind = "text"
        rows: tuple[Span, ...] = ()
        if token.type == "heading_open":
            level = int(token.tag[1:])
            heading = tokens[index + 1].content
            headings = [(depth, text) for depth, text in headings if depth < level]
            headings.append((level, heading))
            kind = "heading"
        elif token.type in {"fence", "code_block"}:
            kind = "code"
        elif token.type == "table_open":
            kind = "table"
            # Include separator syntax in source coverage, but don't label it a row.
            row_maps = []
            for child in tokens[index + 1 :]:
                if child.type == "table_close":
                    break
                if child.type == "tr_open" and child.map is not None:
                    row_maps.append(Span(offsets[child.map[0]], offsets[child.map[1]]))
            rows = tuple(row_maps)
        elif list_depth:
            kind = "list"
        block = TextBlock(
            Span(start, end),
            kind,
            tuple(text for _, text in headings),
            (first, last),
            rows,
        )
        blocks.append(block)
        covered = end
        if len(blocks) > limits.max_blocks:
            raise TextPreparationError("text_block_limit")
    if covered < len(document.text):
        blocks.append(
            TextBlock(Span(covered, len(document.text)), heading_path=tuple(h for _, h in headings))
        )
    result = replace(document, blocks=tuple(blocks))
    validate_text(result, limits=limits)
    checkpoint()
    return result
