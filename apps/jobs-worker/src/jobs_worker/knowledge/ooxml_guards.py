"""Internal C3 policy core; no ZIP/XML parser, filesystem access or execution.

A future qualified sandbox adapter must supply ORIGINAL entry names, reconcile
local headers/descriptors, count compressed bytes consumed, and stream expanded
bytes here before buffering them. These checks alone do not qualify an OOXML
package, validate XML/content types, preserve native units or authorize a job.
Limits are explicit caller inputs, not an approved production profile.
"""

from __future__ import annotations

import stat
import unicodedata
import zlib
from dataclasses import dataclass
from typing import NoReturn


class OoxmlPolicyError(ValueError):
    """Fixed internal reason only; never include document text, names or URLs."""


@dataclass(frozen=True, slots=True)
class ArchiveLimits:
    max_entries: int
    max_entry_bytes: int
    max_expanded_bytes: int
    max_ratio: int
    max_path_depth: int
    max_name_codepoints: int
    max_chunk_bytes: int

    def __post_init__(self) -> None:
        if (
            min(
                self.max_entries,
                self.max_entry_bytes,
                self.max_expanded_bytes,
                self.max_ratio,
                self.max_path_depth,
                self.max_name_codepoints,
                self.max_chunk_bytes,
            )
            <= 0
        ):
            raise ValueError("archive_limits_invalid")


@dataclass(frozen=True, slots=True)
class EntryHeader:
    name: str
    compressed_bytes: int
    expanded_bytes: int
    crc32: int
    flags: int = 0
    unix_mode: int = 0
    compression_method: int = 8


@dataclass(frozen=True, slots=True)
class ArchiveObservation:
    entries: int
    expanded_bytes: int
    compressed_bytes: int


_NESTED_MAGIC = (
    b"PK\x03\x04",
    b"PK\x05\x06",
    b"PK\x07\x08",
    b"\x1f\x8b",
    b"BZh",
    b"\xfd7zXZ\x00",
    b"7z\xbc\xaf\x27\x1c",
    b"Rar!",
    b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1",
    b"MZ",
    b"\x7fELF",
)
_FORBIDDEN_SUFFIXES = (
    ".zip",
    ".docx",
    ".pptx",
    ".xlsx",
    ".docm",
    ".pptm",
    ".xlsm",
    ".bin",
    ".exe",
    ".dll",
    ".com",
    ".jar",
    ".gz",
    ".bz2",
    ".xz",
    ".7z",
    ".rar",
    ".tar",
    ".cab",
)


def _part_path(name: str, limits: ArchiveLimits) -> tuple[str, ...]:
    # Reject ambiguous spellings instead of repairing a document's part names.
    if (
        not name
        or len(name) > limits.max_name_codepoints
        or name.startswith("/")
        or any(c in name for c in "\\:%?#")
        or any(unicodedata.category(c).startswith("C") for c in name)
        or unicodedata.normalize("NFC", name) != name
    ):
        raise OoxmlPolicyError("archive_path_invalid")
    parts = tuple(name.split("/"))
    if len(parts) > limits.max_path_depth or any(
        p in ("", ".", "..") or p.endswith((" ", ".")) for p in parts
    ):
        raise OoxmlPolicyError("archive_path_invalid")
    return parts


class ArchiveGuard:
    """Sequential bounded observation, permanently failed after any rejection.

    No buffering beyond eight prefix bytes per active entry. An observation is
    NOT package completeness, a processing receipt or permission to activate.
    Adapter cancellation/time/resource/process isolation remain separate gates.
    """

    def __init__(self, limits: ArchiveLimits) -> None:
        self._limits = limits
        self._names: set[str] = set()
        self._files: set[str] = set()
        self._directories: set[str] = set()
        self._active: EntryHeader | None = None
        self._entry_bytes = 0
        self._entry_crc = 0
        self._prefix = b""
        self._expanded_bytes = 0
        self._compressed_bytes = 0
        self._failed = False
        self._finished = False

    def _reject(self, reason: str) -> NoReturn:
        self._failed = True
        raise OoxmlPolicyError(reason)

    def _require_open(self) -> None:
        if self._failed or self._finished:
            self._reject("archive_guard_closed")

    def begin_entry(self, header: EntryHeader) -> None:
        self._require_open()
        if self._active is not None:
            self._reject("archive_entry_unfinished")
        try:
            parts = _part_path(header.name.removesuffix("/"), self._limits)
        except OoxmlPolicyError:
            self._reject("archive_path_invalid")
        key = "/".join(parts).casefold()
        parents = tuple("/".join(parts[:n]).casefold() for n in range(1, len(parts)))
        is_directory = header.name.endswith("/")
        if key in self._names or any(parent in self._files for parent in parents):
            self._reject("archive_path_collision")
        if not is_directory and key in self._directories:
            self._reject("archive_path_collision")
        if len(self._names) >= self._limits.max_entries:
            self._reject("archive_entry_limit")
        # Windows stat.S_IFMT raises OverflowError for out-of-range modes.
        # Validate first so malformed metadata follows the same safe rejection.
        if not 0 <= header.unix_mode <= 0xFFFF:
            self._reject("archive_entry_type_unsupported")
        file_type = stat.S_IFMT(header.unix_mode)
        expected_type = stat.S_IFDIR if is_directory else stat.S_IFREG
        if (
            file_type not in (0, expected_type)
            or header.flags < 0
            or header.flags & ~0x0808
            or header.compression_method not in (0, 8)
        ):
            self._reject("archive_entry_type_unsupported")
        if (
            min(header.compressed_bytes, header.expanded_bytes) < 0
            or not 0 <= header.crc32 <= 0xFFFFFFFF
            or (is_directory and header.expanded_bytes != 0)
        ):
            self._reject("archive_header_invalid")
        if (
            header.expanded_bytes > self._limits.max_entry_bytes
            or self._expanded_bytes + header.expanded_bytes > self._limits.max_expanded_bytes
            or header.expanded_bytes > self._limits.max_ratio * max(1, header.compressed_bytes)
        ):
            self._reject("archive_expansion_limit")
        if (
            any(p.casefold() in ("activex", "embeddings") for p in parts)
            or any("vbaproject" in p.casefold() or "vbadata" in p.casefold() for p in parts)
            or key.endswith(_FORBIDDEN_SUFFIXES)
        ):
            self._reject("archive_embedded_content_unsupported")
        self._names.add(key)
        self._directories.update(parents)
        (self._directories if is_directory else self._files).add(key)
        self._active = header
        self._entry_bytes = self._entry_crc = 0
        self._prefix = b""

    def feed_expanded(self, chunk: bytes) -> None:
        """Observe bounded bytes AFTER decompression, BEFORE retaining output."""
        self._require_open()
        header = self._active
        if header is None:
            self._reject("archive_no_active_entry")
        if len(chunk) > self._limits.max_chunk_bytes:
            self._reject("archive_chunk_limit")
        if (
            self._entry_bytes + len(chunk)
            > min(header.expanded_bytes, self._limits.max_entry_bytes)
            or self._expanded_bytes + len(chunk) > self._limits.max_expanded_bytes
        ):
            self._reject("archive_expansion_limit")
        self._prefix = (self._prefix + chunk[:8])[:8]
        if any(self._prefix.startswith(magic) for magic in _NESTED_MAGIC):
            self._reject("archive_embedded_content_unsupported")
        self._entry_crc = zlib.crc32(chunk, self._entry_crc)
        self._entry_bytes += len(chunk)
        self._expanded_bytes += len(chunk)

    def finish_entry(self, *, compressed_bytes_observed: int) -> None:
        """Observed compressed count comes from the sandbox stream, not ZIP sizes."""
        self._require_open()
        header = self._active
        if header is None:
            self._reject("archive_no_active_entry")
        if (
            compressed_bytes_observed < 0
            or compressed_bytes_observed != header.compressed_bytes
            or self._entry_bytes != header.expanded_bytes
            or self._entry_crc != header.crc32
        ):
            self._reject("archive_stream_mismatch")
        if self._entry_bytes > self._limits.max_ratio * max(1, compressed_bytes_observed):
            self._reject("archive_expansion_limit")
        self._compressed_bytes += compressed_bytes_observed
        self._active = None

    def finish_archive(self) -> ArchiveObservation:
        self._require_open()
        if self._active is not None or not self._names:
            self._reject("archive_incomplete")
        if self._expanded_bytes > self._limits.max_ratio * max(1, self._compressed_bytes):
            self._reject("archive_expansion_limit")
        self._finished = True
        return ArchiveObservation(len(self._names), self._expanded_bytes, self._compressed_bytes)


def resolve_internal_target(
    *,
    source_part: str | None,
    target: str,
    target_mode: str | None,
    members: frozenset[str],
    limits: ArchiveLimits,
) -> str:
    """Resolve a sandbox-extracted OPC relationship without fetch or URI decoding.

    Source is the owning PART, not the .rels filename; None denotes package root.
    Conservative internal subset: no external mode, absolute/encoded URI, query
    or fragment. Broader legitimate OPC features need explicit profile review.
    Membership is exact case; no guessed case-insensitive target correction.
    """
    if target_mode not in (None, "Internal"):
        raise OoxmlPolicyError("relationship_external_or_mode_unsupported")
    if (
        not target
        or len(target) > limits.max_name_codepoints
        or target.startswith("/")
        or any(c in target for c in "\\:%?#")
        or any(unicodedata.category(c).startswith("C") for c in target)
        or unicodedata.normalize("NFC", target) != target
    ):
        raise OoxmlPolicyError("relationship_target_invalid")
    parts = [] if source_part is None else list(_part_path(source_part, limits)[:-1])
    for component in target.split("/"):
        if component == "..":
            if not parts:
                raise OoxmlPolicyError("relationship_root_escape")
            parts.pop()
        elif component in ("", "."):
            raise OoxmlPolicyError("relationship_target_invalid")
        else:
            parts.append(component)
    resolved = "/".join(parts)
    _part_path(resolved, limits)
    if resolved not in members:
        raise OoxmlPolicyError("relationship_target_missing")
    return resolved
