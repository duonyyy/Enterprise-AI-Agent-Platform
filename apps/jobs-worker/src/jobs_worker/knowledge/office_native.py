"""Native Office evidence, independent of SQL, vendor SDKs and authority."""

from dataclasses import dataclass
from typing import Literal, TypedDict

from .text_core import PreparedText

OfficeFormat = Literal["docx", "pptx"]
UnitKind = Literal[
    "docx_paragraph",
    "docx_table_cell",
    "pptx_shape",
    "pptx_table_cell",
    "pptx_notes",
    "slide",
    "unsupported",
]


class Coordinates(TypedDict, total=False):
    table: int | None
    row: int | None
    column: int | None
    row_span: int
    column_span: int
    header: bool
    slide: int | None
    slide_id: int | None
    shape_id: int | None
    group_path: tuple[int, ...]
    hidden: bool


@dataclass(frozen=True, slots=True)
class OfficeUnit:
    unit_id: str
    kind: UnitKind
    part: str
    text: str
    paragraph: int | None = None
    table: int | None = None
    row: int | None = None
    column: int | None = None
    row_span: int = 1
    column_span: int = 1
    header: bool = False
    slide: int | None = None
    slide_id: int | None = None
    shape_id: int | None = None
    group_path: tuple[int, ...] = ()
    hidden: bool = False
    start: int | None = None
    end: int | None = None
    outcome: Literal["covered", "blank", "unsupported"] = "blank"
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class NativeOffice:
    format: OfficeFormat
    original_sha256: str
    units: tuple[OfficeUnit, ...]
    document: PreparedText | None

    @property
    def missing(self) -> tuple[str, ...]:
        return tuple(u.unit_id for u in self.units if u.outcome == "unsupported")
