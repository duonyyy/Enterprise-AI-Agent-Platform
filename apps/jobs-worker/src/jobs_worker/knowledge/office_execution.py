"""Office preparation port; result never implies authority or SQL activation."""

from dataclasses import dataclass
from typing import Protocol

from .chunking import TextChunk
from .office_native import NativeOffice, OfficeFormat


@dataclass(frozen=True, slots=True)
class OfficePreparation:
    native: NativeOffice
    chunks: tuple[TextChunk, ...]


class OfficePreparationPort(Protocol):
    async def prepare(self, original: bytes, format: OfficeFormat) -> OfficePreparation: ...
