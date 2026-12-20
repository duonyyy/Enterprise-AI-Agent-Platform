"""Actual pinned Office image; document bytes are never parsed on the host."""

import asyncio
import json
import os
import shutil
import struct
import unicodedata
import zipfile
from dataclasses import asdict
from pathlib import Path

import pytest
from jobs_worker.knowledge.office_sandbox import OfficeSandbox, OfficeSandboxError
from platform_common.parser_sandbox import ParserLimits

from tests.fixtures.docker_context import docker_context
from tests.fixtures.step08c3.office_gold import (
    DOCX_TEXT,
    PPTX_TEXT,
    archive,
    docx_parts,
    gold,
    pptx_parts,
    shape,
)

pytestmark = pytest.mark.integration
ROOT = Path(__file__).resolve().parents[2]
EVIDENCE = Path(
    os.environ.get(
        "C3_OFFICE_EVIDENCE_DIR", str(ROOT / "artifacts/evidence/step08c3-office-worker")
    )
)


@pytest.fixture
def sandbox(tmp_path):
    image = json.loads((EVIDENCE / "image.json").read_bytes())["Id"]
    return OfficeSandbox(
        Path(shutil.which("docker")),
        image_id=image,
        context=docker_context(),
        journal_path=(tmp_path / "office.json").resolve(),
    )


@pytest.mark.parametrize("format,expected", [("docx", DOCX_TEXT), ("pptx", PPTX_TEXT)])
def test_native_gold_exact_text_units_spans_and_chunks(sandbox, format, expected):
    async def run():
        try:
            result = await sandbox.prepare(gold(format), format)
            native = result.native
            assert not native.missing
            assert native.document.text == expected
            assert [u.unit_id for u in native.units] == [
                f"office:{i}" for i in range(len(native.units))
            ]
            if format == "docx":
                expected_units = [
                    "Tiếng Việt 👩‍💻",
                    "",
                    "same",
                    "Header",
                    "B",
                    "Vertical",
                    "same",
                    "E",
                    "same",
                    "F",
                    "same",
                    "List item",
                ]
                body = [u for u in native.units if u.kind == "docx_paragraph"]
                assert [u.paragraph for u in body] == [0, 1, 2, 3, 4]
                assert body[1].text == "" and body[1].outcome == "blank"
                cells = [u for u in native.units if u.kind == "docx_table_cell"]
                assert {
                    (u.row, u.column, u.row_span, u.column_span, u.header, u.text) for u in cells
                } == {
                    (0, 0, 1, 2, True, "Header"),
                    (0, 2, 1, 1, True, "B"),
                    (1, 0, 2, 1, False, "Vertical"),
                    (1, 1, 1, 1, False, "same"),
                    (1, 2, 1, 1, False, "E"),
                    (2, 1, 1, 1, False, "same"),
                    (2, 2, 1, 1, False, "F"),
                }
            else:
                expected_units = [
                    None,
                    "Tiếng Việt",
                    "Nested 👩‍💻",
                    "Merged",
                    "L",
                    "R",
                    None,
                    "Hidden same",
                    "Speaker notes same",
                ]
                slides = [u for u in native.units if u.kind == "slide"]
                assert [(u.slide, u.slide_id, u.part, u.hidden) for u in slides] == [
                    (1, 513, "ppt/slides/slide9.xml", False),
                    (2, 257, "ppt/slides/slide1.xml", True),
                ]
                assert [
                    (u.shape_id, u.group_path, u.text) for u in native.units if u.group_path
                ] == [(9, (8,), "Nested 👩‍💻")]
                assert [
                    (u.slide, u.shape_id, u.part, u.text, u.hidden)
                    for u in native.units
                    if u.kind == "pptx_notes"
                ] == [(2, 5, "ppt/notesSlides/notesSlide42.xml", "Speaker notes same", True)]
                assert {
                    (u.row, u.column, u.column_span, u.header, u.text)
                    for u in native.units
                    if u.kind == "pptx_table_cell"
                } == {(0, 0, 2, True, "Merged"), (1, 0, 1, False, "L"), (1, 1, 1, False, "R")}
            assert len(native.units) == len(expected_units)
            position = 0
            text_units = 0
            for unit, raw in zip(native.units, expected_units, strict=True):
                if raw is None:
                    assert (
                        unit.kind == "slide"
                        and unit.text == ""
                        and unit.start is None
                        and unit.end is None
                    )
                    continue
                assert unit.text == raw
                if text_units:
                    position += 1
                text_units += 1
                normalized = unicodedata.normalize("NFC", raw)
                if normalized:
                    assert (unit.start, unit.end) == (position, position + len(normalized))
                    position += len(normalized)
                else:
                    assert unit.start is None and unit.end is None and unit.outcome == "blank"
            assert position == len(expected)
            assert result.chunks and all(c.token_count <= 512 for c in result.chunks)
            assert result.chunks[0].span.start == 0 and result.chunks[-1].span.end == len(expected)
            (EVIDENCE / (format + "-gold.json")).write_text(
                json.dumps(
                    {
                        "text": expected,
                        "units": [u.unit_id for u in native.units],
                        "chunks": len(result.chunks),
                        "original_sha256": native.original_sha256,
                        "image": sandbox.image_id,
                        "native_units": [asdict(u) for u in native.units],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
        finally:
            await sandbox.aclose()

    asyncio.run(run())


@pytest.mark.parametrize("resource", ["memory", "cpu", "wall", "output", "isolation"])
def test_actual_office_os_caps_network_and_readonly_root(sandbox, resource):
    scripts = {
        "memory": 'x=bytearray(1200*1048576);print("unexpected")',
        "cpu": "while True: pass",
        "wall": "import time;time.sleep(60)",
        "output": 'print("x"*4096)',
        "isolation": """import errno,json,pathlib,socket,subprocess,sys
checks={}
try:pathlib.Path('/opt/text/forbidden').write_text('x')
except OSError as e:checks['root_readonly']=e.errno==errno.EROFS
sock=socket.socket();sock.settimeout(.2)
try:sock.connect(('198.51.100.1',443))
except OSError as e:checks['no_route']=e.errno==errno.ENETUNREACH
finally:sock.close()
try:pathlib.Path('/tmp/full').write_bytes(b'x'*(257*1048576))
except OSError as e:checks['tmp_limited']=e.errno==errno.ENOSPC
children=[]
try:
 for i in range(40):
  try:children.append(subprocess.Popen([sys.executable,'-I','-c','import time;time.sleep(60)']))
  except OSError as e:
   checks['pids_limited']=e.errno==errno.EAGAIN;break
finally:
 for child in children:child.kill()
 for child in children:child.wait()
checks['children']=len(children)
print(json.dumps(checks,sort_keys=True))
""",
    }
    create = sandbox._create_owned

    async def diagnostic(args):
        # Fixed, benign qualification source chosen by the test, never a
        # document-controlled command or production execution option.
        result = await create(
            (*args[:-1], "--entrypoint", "python", args[-1], "-I", "-c", scripts[resource])
        )
        status, observed = await sandbox._command(
            ("inspect", "--format", "{{json .HostConfig}}", args[2])
        )
        assert status == 0
        config = json.loads(observed)
        assert config["NetworkMode"] == "none" and config["ReadonlyRootfs"]
        assert config["Memory"] == config["MemorySwap"] == 1073741824 and config["PidsLimit"] == 32
        assert config["NanoCpus"] == 1000000000 and config["CapDrop"] == ["ALL"]
        assert "no-new-privileges=true" in config["SecurityOpt"]
        (EVIDENCE / ("host-config-" + resource + ".json")).write_text(
            json.dumps(config, indent=2), encoding="utf-8"
        )
        return result

    sandbox._create_owned = diagnostic
    limits = ParserLimits(
        1 if resource == "wall" else 15,
        1 if resource == "cpu" else 120,
        1073741824,
        268435456,
        32 if resource == "output" else 4096,
        32,
    )

    async def run():
        try:
            if resource == "isolation":
                checks = json.loads(
                    await sandbox.run_fixed(
                        b"fixture", limits, name_prefix="eap-c3", reason_prefix="office"
                    )
                )
                assert (
                    checks["root_readonly"]
                    and checks["no_route"]
                    and checks["tmp_limited"]
                    and checks["pids_limited"]
                )
                assert 0 < checks["children"] < 32
                (EVIDENCE / "hard-isolation.json").write_text(json.dumps(checks), encoding="utf-8")
            else:
                reason = {
                    "memory": "office_memory_limit",
                    "cpu": "office_engine_failed",
                    "wall": "office_timeout",
                    "output": "office_output_limit",
                }[resource]
                with pytest.raises(OfficeSandboxError, match="^" + reason + "$"):
                    await sandbox.run_fixed(
                        b"fixture", limits, name_prefix="eap-c3", reason_prefix="office"
                    )
            assert not sandbox._journal.path.exists()
        finally:
            await sandbox.aclose()

    asyncio.run(run())


def _damage(format, fault):
    parts = docx_parts() if format == "docx" else pptx_parts()
    main = "word/document.xml" if format == "docx" else "ppt/presentation.xml"
    rel = "word/_rels/document.xml.rels" if format == "docx" else "ppt/_rels/presentation.xml.rels"
    if fault == "duplicate":
        with pytest.warns(UserWarning, match="Duplicate name"):
            return archive([*parts.items(), next(iter(parts.items()))])
    if fault == "dtd":
        parts[main] = '<!DOCTYPE root [<!ENTITY internal "DO_NOT_EXPAND">]>' + parts[main]
    elif fault == "dtd_utf16":
        parts[main] = (
            '<?xml version="1.0" encoding="utf-16"?><!DOCTYPE root [<!ENTITY internal "DO_NOT_EXPAND">]>'
            + parts[main]
        ).encode("utf-16")
    elif fault == "xml_truncated":
        parts[main] = parts[main][:-7]
    elif fault == "xml_depth":
        parts[main] = "<x>" * 65 + "</x>" * 65
    elif fault == "xml_attributes":
        parts[main] = "<x " + " ".join(f'a{i}="v"' for i in range(65)) + "/>"
    elif fault == "processing_instruction":
        parts[main] = "<?external executable?>" + parts[main]
    elif fault == "xinclude":
        parts[main] = (
            '<xi:include xmlns:xi="http://www.w3.org/2001/XInclude" href="https://example.invalid"/>'
        )
    elif fault == "external":
        parts[rel] = parts[rel].replace(
            'Target="', 'TargetMode="External" Target="https://example.invalid/'
        )
    elif fault == "missing_target":
        parts[rel] = parts[rel].replace('Target="', 'Target="missing/')
    elif fault == "unknown_relationship":
        parts[rel] = parts[rel].replace("/relationships/", "/unknown/relationships/", 1)
    elif fault == "traversal":
        parts["../escape.xml"] = "<x/>"
    elif fault == "case_collision":
        parts[main.upper()] = "<x/>"
    elif fault == "macro":
        parts["word/vbaProject.bin"] = b"MZfixture"
    elif fault == "nested_archive":
        parts["extra.xml"] = b"PK\x03\x04fixture"
    elif fault == "orphan_part":
        parts["extra.xml"] = "<x/>"
    elif fault == "expansion":
        parts["extra.xml"] = "x" * 100000
    elif fault == "content_type":
        parts["[Content_Types].xml"] = parts["[Content_Types].xml"].replace(
            ".main+xml", ".macroEnabled.main+xml"
        )
    original = bytearray(archive(parts))
    if fault == "zip_truncated":
        return bytes(original[:-10])
    if fault in ("crc", "local_name", "encrypted", "false_size", "local_method", "symlink"):
        central = original.find(b"PK\x01\x02")
        if fault == "crc":
            struct.pack_into("<I", original, 14, 123)
            struct.pack_into("<I", original, central + 16, 123)
        elif fault == "local_name":
            original[30] ^= 1
        elif fault == "encrypted":
            struct.pack_into("<H", original, 6, 1)
            struct.pack_into("<H", original, central + 8, 1)
        elif fault == "false_size":
            struct.pack_into("<I", original, 22, 1)
            struct.pack_into("<I", original, central + 24, 1)
        elif fault == "symlink":
            struct.pack_into("<H", original, central + 4, 3 * 256 + 20)
            struct.pack_into("<I", original, central + 38, 0o120777 << 16)
        else:
            struct.pack_into("<H", original, 8, 0)
    return bytes(original)


@pytest.mark.parametrize("format", ["docx", "pptx"])
@pytest.mark.parametrize(
    "fault",
    [
        "zip_truncated",
        "crc",
        "local_name",
        "encrypted",
        "false_size",
        "local_method",
        "symlink",
        "duplicate",
        "dtd",
        "dtd_utf16",
        "xml_truncated",
        "xml_depth",
        "xml_attributes",
        "processing_instruction",
        "xinclude",
        "external",
        "missing_target",
        "unknown_relationship",
        "traversal",
        "case_collision",
        "macro",
        "nested_archive",
        "orphan_part",
        "expansion",
        "content_type",
    ],
)
def test_actual_archive_xml_policy_rejects_unsafe_original(sandbox, format, fault):
    async def run():
        try:
            reason = (
                r"^office_xml_limit$"
                if fault in ("xml_depth", "xml_attributes")
                else r"^(office|archive|relationship)_[a-z_]+$"
            )
            with pytest.raises(OfficeSandboxError, match=reason):
                await sandbox.prepare(_damage(format, fault), format)
        finally:
            await sandbox.aclose()

    asyncio.run(run())


@pytest.mark.parametrize("format", ["docx", "pptx"])
@pytest.mark.parametrize("fault", ["meaningful", "unknown_native_text", "alternate"])
def test_unsupported_native_units_never_become_complete(sandbox, format, fault):
    parts = docx_parts() if format == "docx" else pptx_parts()
    main = "word/document.xml" if format == "docx" else "ppt/slides/slide9.xml"
    if fault == "meaningful":
        if format == "docx":
            addition = "<w:p><w:r><w:drawing/></w:r></w:p>"
        else:
            addition = (
                '<p:pic><p:nvPicPr><p:cNvPr id="42" name="meaningful-image"/></p:nvPicPr></p:pic>'
            )
    elif fault == "unknown_native_text":
        addition = (
            "<w:unknown><w:t>Unmapped evidence</w:t></w:unknown>"
            if format == "docx"
            else "<p:extLst><a:t>Unmapped evidence</a:t></p:extLst>"
        )
    else:
        addition = '<mc:AlternateContent xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006"><mc:Choice Requires="x"/></mc:AlternateContent>'
    end = "</w:body>" if format == "docx" else "</p:spTree>"
    parts[main] = parts[main].replace(end, addition + end)

    async def run():
        try:
            result = await sandbox.prepare(archive(parts), format)
            assert result.native.document is None and not result.chunks
            assert result.native.missing
            assert all(u.start is None and u.end is None for u in result.native.units)
            assert all(
                u.reason.startswith("office_")
                for u in result.native.units
                if u.outcome == "unsupported"
            )
        finally:
            await sandbox.aclose()

    asyncio.run(run())


def test_actual_office_parser_output_over_32mib_fails_without_partial_result(sandbox):
    parts = pptx_parts()
    old = "ppt/slides/slide9.xml"
    new = "ppt/slides/" + "n" * 900 + ".xml"
    paragraph = "<a:p><a:r><a:t>x</a:t></a:r><a:unsupported/></a:p>"
    shapes = "".join(
        shape(i + 2, "x").replace("<a:p><a:r><a:t>x</a:t></a:r></a:p>", paragraph * 10)
        for i in range(4000)
    )
    prefix = parts.pop(old).split("<p:grpSpPr/>", 1)[0] + "<p:grpSpPr/>"
    parts[new] = prefix + shapes + "</p:spTree></p:cSld></p:sld>"
    parts["[Content_Types].xml"] = parts["[Content_Types].xml"].replace(old, new)
    parts["ppt/_rels/presentation.xml.rels"] = parts["ppt/_rels/presentation.xml.rels"].replace(
        "slides/slide9.xml", new.removeprefix("ppt/")
    )
    original = archive(parts, compression=zipfile.ZIP_STORED)
    assert len(original) < 25 * 1048576

    async def run():
        try:
            with pytest.raises(OfficeSandboxError, match="^office_output_limit$"):
                await sandbox.prepare(original, "pptx")
            assert not sandbox._journal.path.exists()
        finally:
            await sandbox.aclose()

    asyncio.run(run())


@pytest.mark.parametrize("depth", [16, 17])
def test_actual_pptx_group_depth_is_bounded_without_losing_native_path(sandbox, depth):
    parts = pptx_parts()
    nested = shape(9, "Nested 👩‍💻")
    for i in range(depth - 1):
        nested = f'<p:grpSp><p:nvGrpSpPr><p:cNvPr id="{100 + i}" name="group"/></p:nvGrpSpPr><p:grpSpPr/>{nested}</p:grpSp>'
    parts["ppt/slides/slide9.xml"] = parts["ppt/slides/slide9.xml"].replace(
        shape(9, "Nested 👩‍💻"), nested
    )

    async def run():
        try:
            if depth == 17:
                with pytest.raises(OfficeSandboxError, match="^office_group_limit$"):
                    await sandbox.prepare(archive(parts), "pptx")
            else:
                result = await sandbox.prepare(archive(parts), "pptx")
                assert result.native.document.text == PPTX_TEXT
                assert len(next(u for u in result.native.units if u.shape_id == 9).group_path) == 16
        finally:
            await sandbox.aclose()

    asyncio.run(run())


@pytest.mark.parametrize(
    "fault", ["header", "footer", "footnotes", "tracked_change", "textbox", "unused_image"]
)
def test_word_nonbody_revision_and_image_content_persists_missing_units(sandbox, fault):
    from tests.fixtures.step08c3.office_gold import R, W, wp

    parts = docx_parts()
    if fault in ("header", "footer", "footnotes"):
        tag = {"header": "hdr", "footer": "ftr", "footnotes": "footnotes"}[fault]
        name = f"word/{fault}1.xml"
        parts[name] = f'<w:{tag} xmlns:w="{W}">{wp("Required extra evidence")}</w:{tag}>'
        relation = f'<Relationship Id="extra" Type="{R}/{fault}" Target="{fault}1.xml"/>'
        parts["word/_rels/document.xml.rels"] = parts["word/_rels/document.xml.rels"].replace(
            "</Relationships>", relation + "</Relationships>"
        )
    elif fault == "unused_image":
        parts["word/media/picture.png"] = b"\x89PNG\r\n\x1a\nfixture"
        parts["[Content_Types].xml"] = parts["[Content_Types].xml"].replace(
            "</Types>", '<Default Extension="png" ContentType="image/png"/></Types>'
        )
        parts["word/_rels/document.xml.rels"] = parts["word/_rels/document.xml.rels"].replace(
            "</Relationships>",
            f'<Relationship Id="image" Type="{R}/image" Target="media/picture.png"/></Relationships>',
        )
    else:
        extra = (
            "<w:ins>" + wp("Changed evidence") + "</w:ins>"
            if fault == "tracked_change"
            else "<w:p><w:r><w:pict><w:txbxContent>"
            + wp("Textbox evidence")
            + "</w:txbxContent></w:pict></w:r></w:p>"
        )
        parts["word/document.xml"] = parts["word/document.xml"].replace(
            "</w:body>", extra + "</w:body>"
        )

    async def run():
        try:
            result = await sandbox.prepare(archive(parts), "docx")
            assert result.native.document is None and result.native.missing and not result.chunks
            assert all(u.start is None and u.end is None for u in result.native.units)
        finally:
            await sandbox.aclose()

    asyncio.run(run())


@pytest.mark.parametrize("kind", ["chart", "smartart", "vector_shape", "master_vector"])
def test_actual_pptx_graphics_are_missing_units_not_complete_text(sandbox, kind):
    parts = pptx_parts()
    graphic = f'<p:graphicFrame><p:nvGraphicFramePr><p:cNvPr id="99" name="{kind}"/></p:nvGraphicFramePr><a:graphic><a:graphicData uri="{kind}"/></a:graphic></p:graphicFrame>'
    if kind in ("vector_shape", "master_vector"):
        graphic = shape(99, "").replace(
            "<p:spPr/>",
            '<p:spPr><a:prstGeom prst="rect"/><a:solidFill><a:srgbClr val="FF0000"/></a:solidFill></p:spPr>',
        )
    if kind == "master_vector":
        from tests.fixtures.step08c3.office_gold import rels

        root = (
            parts["ppt/slides/slide9.xml"].split("<p:grpSpPr/>", 1)[0]
            + "<p:grpSpPr/>"
            + graphic
            + "</p:spTree></p:cSld></p:sld>"
        )
        parts["ppt/slideLayouts/layout9.xml"] = root.replace("p:sld", "p:sldLayout")
        parts["ppt/slides/_rels/slide9.xml.rels"] = rels(
            ("layout", "slideLayout", "../slideLayouts/layout9.xml")
        )
    else:
        parts["ppt/slides/slide9.xml"] = parts["ppt/slides/slide9.xml"].replace(
            "</p:spTree>", graphic + "</p:spTree>"
        )

    async def run():
        try:
            result = await sandbox.prepare(archive(parts), "pptx")
            assert result.native.document is None and not result.chunks
            assert (
                any(u.reason == "office_inherited_content_unsupported" for u in result.native.units)
                if kind == "master_vector"
                else any(
                    u.shape_id == 99
                    and u.reason
                    in ("office_graphic_content_unsupported", "office_shape_content_unsupported")
                    for u in result.native.units
                )
            )
        finally:
            await sandbox.aclose()

    asyncio.run(run())


@pytest.mark.parametrize("format", ["docx", "pptx"])
@pytest.mark.parametrize("corrupt", [False, True])
def test_actual_streaming_zip_descriptors_match_measured_bytes_and_crc(sandbox, format, corrupt):
    parts = docx_parts() if format == "docx" else pptx_parts()
    original = bytearray(archive(parts, descriptor=True))
    assert struct.unpack_from("<H", original, 6)[0] & 8
    if corrupt:
        offset = original.find(b"PK\x07\x08")
        assert offset > 0
        original[offset + 4] ^= 1

    async def run():
        try:
            if corrupt:
                with pytest.raises(OfficeSandboxError, match="^archive_descriptor_mismatch$"):
                    await sandbox.prepare(bytes(original), format)
            else:
                result = await sandbox.prepare(bytes(original), format)
                assert result.native.document.text == (DOCX_TEXT if format == "docx" else PPTX_TEXT)
                assert not result.native.missing
        finally:
            await sandbox.aclose()

    asyncio.run(run())
