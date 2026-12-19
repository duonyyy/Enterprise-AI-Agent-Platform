"""Typed result of fixed text preparation; no authority or durable success."""

from dataclasses import dataclass
from typing import Literal, Protocol

from .chunking import TextChunk
from .text_core import PreparedText

TextFormat = Literal["txt", "md"]


@dataclass(frozen=True, slots=True)
class TextPreparation:
    document: PreparedText
    chunks: tuple[TextChunk, ...]


class TextPreparationPort(Protocol):
    async def prepare(self, original: bytes, format: TextFormat) -> TextPreparation: ...
