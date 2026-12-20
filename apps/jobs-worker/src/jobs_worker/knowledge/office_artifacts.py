"""Office evidence serialization and exact native/normalized intersections."""

from bisect import bisect_right
from dataclasses import asdict
from typing import cast

from agent_contracts.knowledge_intake import canonical_intake
from agent_contracts.knowledge_processing import validate_processing
from pydantic import JsonValue

from .office_native import NativeOffice
from .text_core import Span

Payload = dict[str, JsonValue]


def office_coverage(office: NativeOffice) -> Payload:
    expected: list[JsonValue] = [u.unit_id for u in office.units]
    covered: list[JsonValue] = [u.unit_id for u in office.units if u.outcome != "unsupported"]
    missing: list[JsonValue] = list(office.missing)
    return {
        "expected_units": expected,
        "covered_units": covered,
        "missing_units": missing,
        "complete": not missing and office.document is not None,
    }


def office_artifact(scope: Payload, profile_hash: str, office: NativeOffice) -> bytes:
    units: list[JsonValue] = []
    for unit in office.units:
        value = cast(Payload, asdict(unit))
        value["group_path"] = list(unit.group_path)
        validate_processing("OfficeNativeUnit", value)
        units.append(value)
    result: Payload = {
        "schema_version": "1.0",
        **scope,
        "format": office.format,
        "original_sha256": office.original_sha256,
        "processing_profile_sha256": profile_hash,
        "text_sha256": office.document.text_sha256 if office.document else None,
        "units": units,
        "coverage": office_coverage(office),
    }
    validate_processing("OfficeNativeArtifact", result)
    return canonical_intake(result)


class OfficeLocatorIndex:
    """Index once per artifact set; never scan all units for every block/chunk."""

    def __init__(self, office: NativeOffice) -> None:
        if office.document is None:
            raise ValueError("office_coverage_incomplete")
        self.text_sha256 = office.document.text_sha256
        self.units = tuple(u for u in office.units if u.start is not None and u.end is not None)
        previous_end = 0
        starts: list[int] = []
        ends: list[int] = []
        for unit in self.units:
            assert unit.start is not None and unit.end is not None
            if not previous_end <= unit.start < unit.end <= len(office.document.text):
                raise ValueError("office_native_span_order_invalid")
            starts.append(unit.start)
            ends.append(unit.end)
            previous_end = unit.end
        self.starts, self.ends = tuple(starts), tuple(ends)

    def locators(self, span: Span) -> list[JsonValue]:
        values: list[JsonValue] = []
        position = bisect_right(self.ends, span.start)
        while position < len(self.units) and self.starts[position] < span.end:
            values.append(
                {
                    "kind": "office_unit_span",
                    "artifact_sha256": self.text_sha256,
                    "unit_id": self.units[position].unit_id,
                    "start": max(span.start, self.starts[position]),
                    "end": min(span.end, self.ends[position]),
                }
            )
            position += 1
        if not values:
            raise ValueError("office_locator_missing")
        return values
