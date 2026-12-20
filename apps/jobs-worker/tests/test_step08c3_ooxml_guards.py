"""C3 pure policy oracles. No real ZIP/XML or vendor parser is executed here."""

import stat
from dataclasses import replace

import pytest
from jobs_worker.knowledge.ooxml_guards import (
    ArchiveGuard,
    ArchiveLimits,
    ArchiveObservation,
    EntryHeader,
    OoxmlPolicyError,
    resolve_internal_target,
)

# Small explicit TEST limits; not the candidate/approved DOCX or PPTX profile.
LIMITS = ArchiveLimits(4, 16, 24, 4, 5, 80, 8)
# Fixed external CRC oracle for b"123456789" (standard CRC-32 check vector).
HEADER = EntryHeader("word/document.xml", 9, 9, 0xCBF43926, compression_method=0)


def finish_vector(guard: ArchiveGuard, name: str = HEADER.name) -> None:
    guard.begin_entry(replace(HEADER, name=name))
    guard.feed_expanded(b"1234")
    guard.feed_expanded(b"56789")
    guard.finish_entry(compressed_bytes_observed=9)


def test_incremental_crc_and_observation_have_exact_independent_oracle():
    guard = ArchiveGuard(LIMITS)
    guard.begin_entry(EntryHeader("word/", 0, 0, 0, unix_mode=stat.S_IFDIR))
    guard.finish_entry(compressed_bytes_observed=0)
    finish_vector(guard)
    assert guard.finish_archive() == ArchiveObservation(2, 9, 9)
    with pytest.raises(OoxmlPolicyError, match="closed"):
        guard.finish_archive()


@pytest.mark.parametrize(
    "name",
    [
        "",
        "/word/a.xml",
        "//host/a",
        "../a",
        "word/../a",
        "word/./a",
        "word//a",
        "word\\a",
        "C:/a",
        "word/a:stream",
        "word/a%2f",
        "word/a?x",
        "word/a#x",
        "word/a\x00hidden",
        "word/a\x1f",
        "word/a\u202e",
        "word/a\ud800",
        "word/a.",
        "word/a ",
        "word/a//",
        "a/b/c/d/e/f",
        "x" * 81,
        "word/e\u0301.xml",
    ],
)
def test_ambiguous_or_unsafe_original_entry_names_poison_whole_archive(name):
    guard = ArchiveGuard(LIMITS)
    with pytest.raises(OoxmlPolicyError, match="archive_path_invalid"):
        guard.begin_entry(replace(HEADER, name=name))
    with pytest.raises(OoxmlPolicyError, match="closed"):
        finish_vector(guard)


@pytest.mark.parametrize(
    "first,second",
    [
        ("word/document.xml", "word/document.xml"),
        ("word/document.xml", "WORD/Document.XML"),
        ("word/Straße.xml", "word/STRASSE.xml"),
        ("word/document.xml", "word/document.xml/child"),
        ("word/document.xml", "word"),
        ("word/document.xml", "WORD"),
    ],
)
def test_duplicate_case_collisions_and_file_directory_shadowing_are_denied(first, second):
    guard = ArchiveGuard(LIMITS)
    finish_vector(guard, first)
    with pytest.raises(OoxmlPolicyError, match="collision"):
        guard.begin_entry(replace(HEADER, name=second))


@pytest.mark.parametrize(
    "changes",
    [
        {"flags": 1},
        {"flags": 0x40},
        {"flags": 0x2000},
        {"flags": -1},
        {"compression_method": 99},
        {"unix_mode": stat.S_IFLNK | 0o777},
        {"unix_mode": stat.S_IFIFO},
        {"unix_mode": stat.S_IFSOCK},
        {"unix_mode": stat.S_IFDIR},
        {"unix_mode": -1},
        {"unix_mode": 0x10000 | stat.S_IFREG},
    ],
)
def test_encryption_links_special_files_and_unknown_compression_are_denied(changes):
    guard = ArchiveGuard(LIMITS)
    with pytest.raises(OoxmlPolicyError, match="type_unsupported"):
        guard.begin_entry(replace(HEADER, **changes))


def test_utf8_and_descriptor_flags_are_not_treated_as_encryption():
    guard = ArchiveGuard(LIMITS)
    guard.begin_entry(replace(HEADER, flags=0x0808))
    guard.feed_expanded(b"1234")
    guard.feed_expanded(b"56789")
    guard.finish_entry(compressed_bytes_observed=9)
    assert guard.finish_archive().expanded_bytes == 9


@pytest.mark.parametrize(
    "name",
    [
        "word/vbaProject.bin",
        "word/VBADATA.xml",
        "word/ActiveX/a.xml",
        "word/embeddings/a.dat",
        "ppt/a.ZIP",
        "ppt/a.docx",
        "ppt/a.pptx",
        "ppt/a.bin",
        "ppt/a.exe",
        "ppt/a.jar",
        "ppt/a.tar",
        "ppt/a.gz",
        "ppt/a.7z",
    ],
)
def test_macros_activex_embeddings_and_nested_archive_names_are_denied(name):
    guard = ArchiveGuard(LIMITS)
    with pytest.raises(OoxmlPolicyError, match="embedded_content"):
        guard.begin_entry(replace(HEADER, name=name))


@pytest.mark.parametrize(
    "prefix",
    [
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
    ],
)
def test_embedded_archive_and_executable_prefixes_across_chunk_boundary_are_denied(prefix):
    guard = ArchiveGuard(LIMITS)
    guard.begin_entry(replace(HEADER, name="word/opaque.dat"))
    guard.feed_expanded(prefix[:1])
    with pytest.raises(OoxmlPolicyError, match="embedded_content"):
        guard.feed_expanded(prefix[1:])


@pytest.mark.parametrize(
    "changes,reason",
    [
        ({"expanded_bytes": -1}, "header_invalid"),
        ({"compressed_bytes": -1}, "header_invalid"),
        ({"crc32": -1}, "header_invalid"),
        ({"crc32": 0x100000000}, "header_invalid"),
        ({"expanded_bytes": 17}, "expansion_limit"),
        ({"compressed_bytes": 2}, "expansion_limit"),
        ({"name": "word/", "expanded_bytes": 1}, "header_invalid"),
    ],
)
def test_header_boundaries_reject_before_accepting_output(changes, reason):
    guard = ArchiveGuard(LIMITS)
    with pytest.raises(OoxmlPolicyError, match=reason):
        guard.begin_entry(replace(HEADER, **changes))


def test_observed_bytes_cannot_exceed_forged_small_header():
    guard = ArchiveGuard(LIMITS)
    guard.begin_entry(replace(HEADER, expanded_bytes=2))
    guard.feed_expanded(b"12")
    with pytest.raises(OoxmlPolicyError, match="expansion_limit"):
        guard.feed_expanded(b"3")
    with pytest.raises(OoxmlPolicyError, match="closed"):
        guard.finish_archive()


@pytest.mark.parametrize("size", [7, 8, 9])
def test_feed_chunk_limit_at_minus_one_exact_plus_one(size):
    guard = ArchiveGuard(LIMITS)
    guard.begin_entry(HEADER)
    if size > LIMITS.max_chunk_bytes:
        with pytest.raises(OoxmlPolicyError, match="chunk_limit"):
            guard.feed_expanded(b"1" * size)
    else:
        guard.feed_expanded(b"1" * size)


def test_entry_limit_counts_empty_directory_records_too():
    guard = ArchiveGuard(LIMITS)
    for index in range(LIMITS.max_entries):
        guard.begin_entry(EntryHeader(f"folder{index}/", 0, 0, 0))
        guard.finish_entry(compressed_bytes_observed=0)
    with pytest.raises(OoxmlPolicyError, match="entry_limit"):
        guard.begin_entry(EntryHeader("one-more/", 0, 0, 0))


@pytest.mark.parametrize("max_bytes", [17, 18, 19])
def test_aggregate_limit_counts_every_entry_at_boundary(max_bytes):
    guard = ArchiveGuard(replace(LIMITS, max_expanded_bytes=max_bytes))
    finish_vector(guard)
    if max_bytes < 18:
        with pytest.raises(OoxmlPolicyError, match="expansion_limit"):
            finish_vector(guard, "word/second.xml")
    else:
        finish_vector(guard, "word/second.xml")
        assert guard.finish_archive().expanded_bytes == 18


@pytest.mark.parametrize("compressed", [8, 9, 10, -1])
def test_compressed_consumption_must_match_header_exactly(compressed):
    guard = ArchiveGuard(LIMITS)
    guard.begin_entry(HEADER)
    guard.feed_expanded(b"1234")
    guard.feed_expanded(b"56789")
    if compressed == 9:
        guard.finish_entry(compressed_bytes_observed=compressed)
        assert guard.finish_archive().compressed_bytes == 9
    else:
        with pytest.raises(OoxmlPolicyError, match="stream_mismatch"):
            guard.finish_entry(compressed_bytes_observed=compressed)


@pytest.mark.parametrize("body", [b"12345678", b"123456788"])
def test_truncation_and_crc_mismatch_cannot_return_observation(body):
    guard = ArchiveGuard(LIMITS)
    guard.begin_entry(HEADER)
    guard.feed_expanded(body[:4])
    guard.feed_expanded(body[4:])
    with pytest.raises(OoxmlPolicyError, match="stream_mismatch"):
        guard.finish_entry(compressed_bytes_observed=9)
    with pytest.raises(OoxmlPolicyError, match="closed"):
        guard.finish_archive()


def test_empty_and_unfinished_archives_cannot_return_observation():
    with pytest.raises(OoxmlPolicyError, match="incomplete"):
        ArchiveGuard(LIMITS).finish_archive()
    guard = ArchiveGuard(LIMITS)
    guard.begin_entry(HEADER)
    with pytest.raises(OoxmlPolicyError, match="incomplete"):
        guard.finish_archive()


def test_entries_cannot_be_interleaved_or_fed_without_begin():
    with pytest.raises(OoxmlPolicyError, match="no_active_entry"):
        ArchiveGuard(LIMITS).feed_expanded(b"x")
    guard = ArchiveGuard(LIMITS)
    guard.begin_entry(HEADER)
    with pytest.raises(OoxmlPolicyError, match="unfinished"):
        guard.begin_entry(HEADER)


@pytest.mark.parametrize(
    "compressed,expanded,accepted", [(2, 7, True), (2, 8, True), (2, 9, False)]
)
def test_integer_ratio_boundary(compressed, expanded, accepted):
    guard = ArchiveGuard(LIMITS)
    header = replace(HEADER, compressed_bytes=compressed, expanded_bytes=expanded)
    if accepted:
        guard.begin_entry(header)
    else:
        with pytest.raises(OoxmlPolicyError, match="expansion_limit"):
            guard.begin_entry(header)


MEMBERS = frozenset(
    {"word/document.xml", "ppt/slides/slide1.xml", "ppt/notesSlides/notesSlide1.xml"}
)


@pytest.mark.parametrize(
    "source,target,expected",
    [
        (None, "word/document.xml", "word/document.xml"),
        ("word/document.xml", "document.xml", "word/document.xml"),
        (
            "ppt/slides/slide1.xml",
            "../notesSlides/notesSlide1.xml",
            "ppt/notesSlides/notesSlide1.xml",
        ),
    ],
)
def test_internal_relationship_uses_owning_part_and_exact_member(source, target, expected):
    assert (
        resolve_internal_target(
            source_part=source,
            target=target,
            target_mode="Internal",
            members=MEMBERS,
            limits=LIMITS,
        )
        == expected
    )


@pytest.mark.parametrize(
    "target,mode",
    [
        ("https://CANARY.invalid/a", "External"),
        ("document.xml", "External"),
        ("document.xml", "external"),
        ("https://CANARY.invalid/a", None),
        ("//CANARY/a", None),
        ("/word/document.xml", None),
        ("file:///CANARY", None),
        ("data:CANARY", None),
        ("document.xml?CANARY", None),
        ("document.xml#CANARY", None),
        ("%2e%2e/document.xml", None),
        ("..\\document.xml", None),
        ("../../word/document.xml", None),
        ("./document.xml", None),
        ("document.xml\x00CANARY", None),
        ("document.xml ", None),
        ("Document.xml", None),
        ("missing.xml", None),
        ("a" * 81, None),
    ],
)
def test_relationships_never_fetch_repair_or_expose_untrusted_target(target, mode):
    with pytest.raises(OoxmlPolicyError) as error:
        resolve_internal_target(
            source_part="word/document.xml",
            target=target,
            target_mode=mode,
            members=MEMBERS,
            limits=LIMITS,
        )
    assert "CANARY" not in str(error.value)
    assert target not in str(error.value)


@pytest.mark.parametrize("field", list(ArchiveLimits.__dataclass_fields__))
def test_nonpositive_limits_are_rejected(field):
    for invalid in (0, -1):
        with pytest.raises(ValueError, match="limits_invalid"):
            replace(LIMITS, **{field: invalid})
