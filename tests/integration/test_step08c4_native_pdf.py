"""Real Docling/PDFium in owned containers. No host binary-parser fallback."""

import asyncio
import hashlib
import json
import os
import shutil
import subprocess
from dataclasses import replace
from fractions import Fraction
from pathlib import Path

import pytest
from jobs_worker.knowledge.chunking import ChunkOptions, plan_chunks
from jobs_worker.knowledge.pdf_sandbox import PDF_LIMITS, PdfSandbox, PdfSandboxError
from jobs_worker.knowledge.text_adapters import LocalE5Tokenizer, UnicodeGraphemes
from jobs_worker.knowledge.text_core import Span
from platform_common.e5_identity import EMBEDDING_REVISION

from tests.fixtures.docker_context import docker_context
from tests.fixtures.step08c4.pdf_gold import Page, pdf, png_center_rgb, unicode_pdf

ROOT = Path(__file__).resolve().parents[2]
EVIDENCE = Path(
    os.environ.get("C4_PDF_EVIDENCE_DIR", str(ROOT / "artifacts/evidence/step08c4-native-pdf"))
)


@pytest.fixture(scope="module")
def sandbox():
    docker = shutil.which("docker")
    assert docker, "Docker required; no skipped qualification"
    identity = json.loads((EVIDENCE / "image.json").read_text(encoding="utf-8-sig"))["Id"]

    class RecordedSandbox(PdfSandbox):
        async def extract(self, original, limits=PDF_LIMITS):
            sha = hashlib.sha256(original).hexdigest()
            directory = EVIDENCE / "gold"
            directory.mkdir(exist_ok=True)
            frozen = directory / (sha + ".pdf")
            if frozen.exists():
                assert frozen.read_bytes() == original
            else:
                frozen.write_bytes(original)  # Freeze exact input BEFORE parsing.
            result = await super().extract(original, limits)
            observations = {
                "original_sha256": sha,
                "image_id": identity,
                "route": result.assessment.route,
                "pages": [
                    {
                        "number": p.number,
                        "kind": p.kind,
                        "frame": [
                            p.frame.width_points,
                            p.frame.height_points,
                            p.frame.source_rotation,
                        ],
                        "blocks": [
                            {
                                "ordinal": b.ordinal,
                                "span": [b.span.start, b.span.end],
                                "box": [b.box.x0, b.box.y0, b.box.x1, b.box.y1] if b.box else None,
                            }
                            for b in p.blocks
                        ],
                    }
                    for p in result.assessment.pages
                ],
                "regions": [
                    {
                        "page": r.region.page.number,
                        "ordinal": r.region.ordinal,
                        "page_pixels": [r.region.page.width, r.region.page.height],
                        "crop": [r.region.left, r.region.top, r.region.width, r.region.height],
                        "sha256": r.png_sha256,
                    }
                    for r in result.required_regions
                ],
            }
            (directory / (sha + ".json")).write_text(json.dumps(observations, indent=2))
            for r in result.required_regions:
                (directory / (r.png_sha256 + ".png")).write_bytes(r.png)
            return result

    return RecordedSandbox(Path(docker), image_id=identity, context=docker_context())


def test_real_text_blank_repeated_pages_and_exact_cross_page_chunk_sources(sandbox):
    data = pdf((Page(), Page(content=b"q Q"), Page()))
    result = asyncio.run(sandbox.extract(data))
    assert result.original_sha256 == hashlib.sha256(data).hexdigest()
    assert result.assessment.route == "text_covered"
    assert [p.kind for p in result.assessment.pages] == ["text", "blank", "text"]
    assert result.text.text == "Alpha page 1Alpha page 1"
    assert not result.required_regions
    tokenizer = LocalE5Tokenizer(ROOT / "artifacts/step08c2-assets" / EMBEDDING_REVISION)
    chunks = plan_chunks(result.text, tokenizer, UnicodeGraphemes(), ChunkOptions(384, 0))
    assert len(chunks) == 1
    sources = result.text_map.locate(result.text, chunks[0].span)
    assert [s.page_number for s in sources] == [1, 3]
    assert [s.span for s in sources] == [Span(0, 12), Span(12, 24)]
    assert all(s.box and s.frame.width_points == 300 for s in sources)
    assert all(s.text_sha256 == hashlib.sha256(b"Alpha page 1").hexdigest() for s in sources)
    partial = result.text_map.locate(result.text, Span(1, 5))
    assert partial[0].box is None


def test_actual_indirect_resource_and_font_dictionaries_are_resolved(sandbox):
    result = asyncio.run(sandbox.extract(pdf((Page(resources_indirect=True),))))
    assert result.assessment.route == "text_covered"
    assert result.text.text == "Alpha page 1"
    assert result.text_map.pages[0].number == 1


@pytest.mark.parametrize("content", [b"q /Missing Do Q", b"BT /Missing 12 Tf (lost) Tj ET"])
def test_missing_named_font_or_xobject_is_rejected(sandbox, content):
    with pytest.raises(PdfSandboxError, match="^pdf_reference_missing$"):
        asyncio.run(sandbox.extract(pdf((Page(content=content),))))


@pytest.mark.parametrize("count", [199, 200])
def test_actual_page_inventory_at_maximum_minus_one_and_exact_limit(sandbox, count):
    result = asyncio.run(sandbox.extract(pdf(tuple(Page() for _ in range(count)))))
    assert result.assessment.expected_pages == count
    assert result.assessment.route == "text_covered"
    assert [p.number for p in result.assessment.pages] == list(range(1, count + 1))
    assert result.text.text == "Alpha page 1" * count


def test_real_late_daemon_create_after_lost_ack_is_reconciled_before_return(sandbox):
    """Controlled ACK-loss seam around real Docker create, not a daemon crash."""

    class LostAck(PdfSandbox):
        async def _create_owned(self, args):
            self.owned_name = args[args.index("--name") + 1]

            async def late():
                await asyncio.sleep(0.3)
                return await super(LostAck, self)._create_owned(args)

            self.late = asyncio.create_task(late())
            raise TimeoutError

    async def run():
        adapter = LostAck(
            Path(shutil.which("docker")), image_id=sandbox._image_id, context=docker_context()
        )
        with pytest.raises(PdfSandboxError, match="^pdf_timeout$"):
            await adapter.extract(pdf())
        status, _ = await adapter.late
        assert status == 0
        assert adapter._quarantined is False
        return adapter.owned_name

    owned_name = asyncio.run(run())
    remaining = subprocess.check_output(
        [
            shutil.which("docker"),
            "--context",
            docker_context(),
            "ps",
            "-aq",
            "--filter",
            "label=eap.c4.owner",
            "--filter",
            f"name=^/{owned_name}$",
        ],
        timeout=10,
    )
    assert not remaining.strip()


@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
@pytest.mark.parametrize("crop", [(0, 0, 300, 300), (20, 20, 280, 280)])
def test_actual_crop_rotation_text_and_image_regions_are_in_one_display_plane(
    sandbox, rotation, crop
):
    data = pdf((Page(content=b"", image=True, rotation=rotation, crop=crop),))
    result = asyncio.run(sandbox.extract(data))
    assert result.assessment.route == "needs_ocr"
    assert result.assessment.ocr_pages == (1,)
    assert result.text is None and result.text_map is None
    assert len(result.required_regions) == 1
    rendered = result.required_regions[0]
    assert rendered.png_sha256 == hashlib.sha256(rendered.png).hexdigest()
    assert png_center_rgb(rendered.png) == (255, 0, 0)
    region = rendered.region
    display = crop[2] - crop[0]
    scale = Fraction(round(display * Fraction(300, 72)), display)
    # Independently computed PDF user-space -> CropBox/Rotate display-space oracle.
    corners = [(60 - crop[0], 60 - crop[1]), (180 - crop[0], 120 - crop[1])]

    def transform(x, y):
        return {
            0: (x, display - y),
            90: (y, x),
            180: (display - x, y),
            270: (display - y, display - x),
        }[rotation]

    mapped = [transform(x, y) for x, y in corners]
    box = (
        min(x for x, y in mapped),
        min(y for x, y in mapped),
        max(x for x, y in mapped),
        max(y for x, y in mapped),
    )
    import math

    assert (region.left, region.top, region.width, region.height) == (
        math.floor(box[0] * scale),
        math.floor(box[1] * scale),
        math.ceil(box[2] * scale) - math.floor(box[0] * scale),
        math.ceil(box[3] * scale) - math.floor(box[1] * scale),
    )
    frame = result.assessment.pages[0].frame
    assert frame.source_rotation == rotation
    assert (frame.width_points, frame.height_points) == (display, display)
    # Native identity, not the renderer's page 0 or OCR TSV page 1.
    assert region.page.number == 1 and region.ordinal == 0


def test_mixed_page_does_not_claim_text_only_completeness_or_duplicate_text_layer(sandbox):
    result = asyncio.run(sandbox.extract(pdf((Page(image=True),))))
    assert result.assessment.route == "needs_ocr"
    assert result.assessment.pages[0].kind == "mixed"
    assert result.text.text == "Alpha page 1"
    assert result.text_map is None
    assert len(result.required_regions) == 1
    assert result.required_regions[0].region.top > 700


@pytest.mark.parametrize(
    "page,reason",
    [
        (Page(content=b"0 0 30 40 re f"), "pdf_graphics_unsupported"),
        (
            Page(content=b"BT /F1 12 Tf 3 Tr 50 260 Td (hidden) Tj ET", image=True),
            "pdf_hidden_or_stroked_text",
        ),
        (
            Page(content=b"BT /F1 12 Tf 60 90 Td (overlap) Tj ET", image=True),
            "pdf_overlapping_layers_unsupported",
        ),
        (
            Page(content=b"BT /F1 12 Tf 50 260 Td (left) Tj 150 0 Td (right) Tj ET"),
            "pdf_reading_order_unsupported",
        ),
    ],
)
def test_unsupported_visual_content_never_becomes_blank_or_partial_success(sandbox, page, reason):
    result = asyncio.run(sandbox.extract(pdf((page,))))
    assert result.assessment.route == "incomplete"
    assert result.assessment.unsupported_pages == (1,)
    assert result.unsupported_reasons == ((1, reason),)
    assert result.text is None and not result.required_regions


@pytest.mark.parametrize(
    "catalog",
    [
        b"/OpenAction << /S /JavaScript /JS (canary) >>",
        b"/OpenAction << /S /URI /URI (http://127.0.0.1:18473/canary) >>",
        b"/Names << /EmbeddedFiles << /Names [] >> >>",
        b"/AcroForm << /Fields [] >>",
    ],
)
def test_active_external_attachment_and_form_content_rejected(sandbox, catalog):
    with pytest.raises(PdfSandboxError, match="^pdf_active_or_external_content$"):
        asyncio.run(sandbox.extract(pdf(catalog=catalog)))


@pytest.mark.parametrize(
    "data", [pdf()[:-10], pdf(count=2), pdf().replace(b"0000000015 00000 n", b"9999999999 00000 n")]
)
def test_corruption_truncation_and_wrong_independent_page_count_fail_closed(sandbox, data):
    with pytest.raises(
        PdfSandboxError, match="^pdf_(structure_invalid|page_tree_invalid|parser_warning)$"
    ):
        asyncio.run(sandbox.extract(data))


def test_page_limit_rejected_from_actual_structure(sandbox):
    with pytest.raises(PdfSandboxError, match="^pdf_page_limit$"):
        asyncio.run(sandbox.extract(pdf(tuple(Page(content=b"") for _ in range(201)))))


def test_real_embedded_vietnamese_native_text_is_exact_not_ocr(sandbox):
    font = Path(os.environ.get("C4_GOLD_FONT_FILE", "C:/Windows/Fonts/arial.ttf")).read_bytes()
    gold = "Tiếng Việt: 17/12/2026"
    data = unicode_pdf(font, gold)
    result = asyncio.run(sandbox.extract(data))
    assert result.assessment.route == "text_covered"
    assert result.text.text == gold
    assert result.text.text_sha256 == hashlib.sha256(gold.encode()).hexdigest()
    assert not result.required_regions
    (EVIDENCE / "vietnamese-font.json").write_text(
        json.dumps(
            {
                "sha256": hashlib.sha256(font).hexdigest(),
                "size": len(font),
                "license": "system test font; not redistributed or shipped in image",
            }
        )
    )


@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
def test_text_bbox_transform_matches_independent_rotation_and_nonzero_crop(sandbox, rotation):
    baseline = asyncio.run(sandbox.extract(pdf((Page(),))))
    base = baseline.assessment.pages[0].blocks[0].box
    assert 49 < base.x0 * 300 < 52 and 30 < base.y0 * 300 < 33
    result = asyncio.run(sandbox.extract(pdf((Page(rotation=rotation, crop=(20, 20, 280, 280)),))))
    assert result.assessment.route == "text_covered"
    assert result.text.text == "Alpha page 1"
    box = result.assessment.pages[0].blocks[0].box
    corners = [(base.x0 * 300 - 20, base.y0 * 300 - 20), (base.x1 * 300 - 20, base.y1 * 300 - 20)]

    def rotate(x, y):
        return {0: (x, y), 90: (260 - y, x), 180: (260 - x, 260 - y), 270: (y, 260 - x)}[rotation]

    mapped = [rotate(x, y) for x, y in corners]
    expected = (
        min(x for x, y in mapped) / 260,
        min(y for x, y in mapped) / 260,
        max(x for x, y in mapped) / 260,
        max(y for x, y in mapped) / 260,
    )
    assert (box.x0, box.y0, box.x1, box.y1) == pytest.approx(expected, abs=0.000001)


def test_decoded_stream_bomb_is_rejected_in_sandbox(sandbox):
    data = pdf((Page(content=b" " * (32 * 1048576 + 1), compressed=True),))
    assert len(data) < 1048576
    with pytest.raises(PdfSandboxError, match="^pdf_stream_limit$"):
        asyncio.run(sandbox.extract(data))


def test_reduced_rss_causes_actual_cgroup_oom_not_success(sandbox):
    with pytest.raises(PdfSandboxError, match="^pdf_memory_limit$"):
        asyncio.run(sandbox.extract(pdf(), replace(PDF_LIMITS, memory_bytes=32 * 1048576)))


def test_owned_actual_image_resource_and_egress_canaries(sandbox):
    """Trusted qualification probe, not an alternate document entrypoint."""
    import uuid

    owner = uuid.uuid4().hex
    name = "eap-c4-probe-" + owner
    docker = [shutil.which("docker"), "--context", docker_context()]
    code = """import errno,json,os,socket,subprocess,sys
r={"uid":os.getuid()}
try:
 open("/opt/forbidden-write", "wb").close()
except OSError as e:
 r["readonly_errno"]=e.errno
try:
 with open("/tmp/full", "wb") as f:
  for _ in range(10): f.write(b"0"*1048576);f.flush()
except OSError as e:
 r["temp_errno"]=e.errno
try:
 s=socket.socket();s.settimeout(1);s.connect(("198.51.100.1",9))
except OSError as e:
 r["network_errno"]=e.errno
children=[]
try:
 for _ in range(64):
  children.append(subprocess.Popen([sys.executable,"-c","import time;time.sleep(30)"],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL))
except OSError as e:
 r["pid_errno"]=e.errno
finally:
 for p in children:p.terminate()
 for p in children:p.wait(timeout=5)
r["children"]=len(children)
print(json.dumps(r))
"""
    identity = None
    try:
        identity = (
            subprocess.check_output(
                docker
                + [
                    "create",
                    "--name",
                    name,
                    "--label",
                    "eap.c4.probe=" + owner,
                    "--pull",
                    "never",
                    "--network",
                    "none",
                    "--read-only",
                    "--user",
                    "65532:65532",
                    "--cap-drop",
                    "ALL",
                    "--security-opt",
                    "no-new-privileges=true",
                    "--pids-limit",
                    "32",
                    "--cpus",
                    "1",
                    "--memory",
                    "2147483648",
                    "--memory-swap",
                    "2147483648",
                    "--init",
                    "--tmpfs",
                    "/tmp:rw,noexec,nosuid,nodev,size=8388608,mode=1777",
                    "--entrypoint",
                    "python",
                    sandbox._image_id,
                    "-I",
                    "-c",
                    code,
                ],
                timeout=20,
            )
            .decode()
            .strip()
        )
        result = json.loads(
            subprocess.check_output(docker + ["start", "--attach", identity], timeout=30)
        )
        observed = json.loads(subprocess.check_output(docker + ["inspect", identity], timeout=10))[
            0
        ]
        assert observed["Config"]["Labels"]["eap.c4.probe"] == owner
        assert observed["HostConfig"]["NetworkMode"] == "none"
        assert observed["HostConfig"]["ReadonlyRootfs"] is True
        assert not observed["Mounts"] or all(m["Type"] == "tmpfs" for m in observed["Mounts"])
        assert result["uid"] == 65532
        assert result["readonly_errno"] == 30
        assert result["temp_errno"] == 28
        assert result["network_errno"] == 101
        assert result["pid_errno"] == 11 and 1 <= result["children"] < 32
        (EVIDENCE / "resource-canary.json").write_text(
            json.dumps(
                {
                    "result": result,
                    "image": sandbox._image_id,
                    "host_config": observed["HostConfig"],
                },
                indent=2,
            )
        )
    finally:
        if identity is not None:
            inspected = json.loads(
                subprocess.check_output(docker + ["inspect", identity], timeout=10)
            )[0]
            assert inspected["Config"]["Labels"]["eap.c4.probe"] == owner
            subprocess.run(
                docker + ["rm", "--force", identity], check=True, timeout=20, capture_output=True
            )


def test_real_encrypted_pdf_rejected_without_password_or_repair(sandbox):
    # Generate a genuinely encrypted fixture only inside the qualified binary
    # container. The production fixed entrypoint never accepts a password.
    command = [
        shutil.which("docker"),
        "--context",
        docker_context(),
        "run",
        "--rm",
        "--network",
        "none",
        "--read-only",
        "--user",
        "65532:65532",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges=true",
        "--memory",
        "2147483648",
        "--pids-limit",
        "32",
        "--entrypoint",
        "python",
        sandbox._image_id,
        "-I",
        "-c",
        "import io,sys;from pypdf import PdfWriter;w=PdfWriter();w.add_blank_page(300,300);w.encrypt('fixture-only');b=io.BytesIO();w.write(b);sys.stdout.buffer.write(b.getvalue())",
    ]
    data = subprocess.check_output(command, timeout=20)
    with pytest.raises(PdfSandboxError, match="^pdf_encrypted$"):
        asyncio.run(sandbox.extract(data))


def test_real_parser_timeout_and_repeated_cancellation_leave_event_loop_and_cleanup_live(
    sandbox, monkeypatch
):
    from tests.fixtures.docker_input_barrier import hold_docker_input

    async def run():
        ticks = 0
        started, _release = hold_docker_input(monkeypatch)

        async def heartbeat():
            nonlocal ticks
            while True:
                ticks += 1
                await asyncio.sleep(0.01)

        beat = asyncio.create_task(heartbeat())
        try:
            with pytest.raises(PdfSandboxError, match="^pdf_timeout$"):
                await sandbox.extract(pdf((Page(),)), replace(PDF_LIMITS, wall_time_seconds=1))
            # Discard any start from the timed-out invocation. The next barrier
            # must belong to the cancellation invocation's real Docker CLI.
            while not started.empty():
                started.get_nowait()
            task = asyncio.create_task(sandbox.extract(pdf(tuple(Page() for _ in range(100)))))
            async with asyncio.timeout(20):
                await started.get()
                while ticks < 20:
                    await asyncio.sleep(0.01)
            assert not task.done()
            task.cancel()
            await asyncio.sleep(0.02)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert ticks >= 20
        finally:
            beat.cancel()
            await asyncio.gather(beat, return_exceptions=True)

    asyncio.run(run())
    remaining = subprocess.check_output(
        [
            shutil.which("docker"),
            "--context",
            docker_context(),
            "ps",
            "-aq",
            "--filter",
            "label=eap.c4.owner",
        ],
        timeout=10,
    )
    assert not remaining.strip()
