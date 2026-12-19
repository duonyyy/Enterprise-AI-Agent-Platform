"""Real owned Docker + Tesseract raster tests; not PDF/SQL activation proof.

Requires the explicitly built image.json and frozen PNG gold manifest. Missing
dependencies fail rather than skip. Run only this owned fixture suite elevated
when Windows restricts Docker's named pipe; never use an application DSN.
"""

import asyncio
import hashlib
import json
import os
import shutil
import struct
import subprocess
import time
import zlib
from dataclasses import replace
from fractions import Fraction
from itertools import pairwise
from pathlib import Path

import pytest
from jobs_worker.knowledge.bilingual_ocr import BilingualRasterSandbox
from jobs_worker.knowledge.chunking import ChunkOptions, plan_chunks
from jobs_worker.knowledge.ocr_quality import ScoringLimits, exact_critical_fields, score_text
from jobs_worker.knowledge.ocr_raster import RasterPage, RasterRegion
from jobs_worker.knowledge.ocr_text import prepare_ocr_text
from jobs_worker.knowledge.ocr_tsv import assess_ocr_regions
from jobs_worker.knowledge.tesseract_sandbox import OcrSandboxError, TesseractRasterSandbox
from jobs_worker.knowledge.text_adapters import LocalE5Tokenizer, UnicodeGraphemes
from jobs_worker.knowledge.text_core import TextLimits
from platform_common.e5_identity import EMBEDDING_REVISION
from platform_common.parser_sandbox import ParserLimits

from tests.fixtures.docker_context import docker_context

ROOT = Path(__file__).resolve().parents[2]
EVIDENCE = Path(os.environ.get("C5_OCR_EVIDENCE_DIR", str(ROOT / "artifacts/evidence/step08c5")))
LIMITS = ParserLimits(30, 30, 3072 * 1048576, 1024 * 1048576, 32 * 1048576, 32)


@pytest.fixture(scope="module")
def image():
    record = json.loads((EVIDENCE / "image.json").read_text(encoding="utf-8-sig"))
    executable = shutil.which("docker")
    assert executable is not None, "Docker CLI unavailable"
    return Path(executable), record["Id"]


def adapter(image):
    executable, identity = image
    record = json.loads((EVIDENCE / "image.json").read_text(encoding="utf-8-sig"))
    if "EnglishImageId" in record:
        return BilingualRasterSandbox(
            executable,
            vietnamese_image_id=identity,
            english_image_id=record["EnglishImageId"],
            context=docker_context(),
        )
    return TesseractRasterSandbox(executable, image_id=identity, context=docker_context())


def owned_containers(image):
    executable, _ = image
    output = subprocess.check_output(
        [
            str(executable),
            "--context",
            docker_context(),
            "ps",
            "-aq",
            "--no-trunc",
            "--filter",
            "label=eap.c5.owner",
        ],
        timeout=10,
    )
    return set(output.decode("ascii").split())


def golden(case_id):
    labels_path = ROOT / "tests/fixtures/step08c5/gold_labels.json"
    manifest = json.loads(
        (ROOT / "artifacts/step08c5-gold/manifest.json").read_text(encoding="utf-8-sig")
    )
    assert hashlib.sha256(labels_path.read_bytes()).hexdigest() == manifest["labels_sha256"]
    labels = json.loads(labels_path.read_text(encoding="utf-8"))
    case = next(c for c in labels["cases"] if c["id"] == case_id)
    frozen = next(c for c in manifest["cases"] if c["id"] == case_id)
    data = (
        ROOT / "artifacts/step08c5-gold" / frozen["path"].replace("\\", "/").rsplit("/", 1)[-1]
    ).read_bytes()
    assert hashlib.sha256(data).hexdigest() == frozen["sha256"]
    region = RasterRegion(
        RasterPage(7, labels["width"], labels["height"]), 0, 0, 0, labels["width"], labels["height"]
    )
    return case, data, region


def scoring_view(words):
    # Evaluation view only: synthetic spaces/newlines have NO native geometry.
    lines = []
    current = []
    previous = None
    for word in words:
        identity = word.block, word.paragraph, word.line
        if previous is not None and identity != previous:
            lines.append(" ".join(current))
            current = []
        current.append(word.text)
        previous = identity
    if current:
        lines.append(" ".join(current))
    return "\n".join(lines) + ("\n" if lines else "")


@pytest.mark.parametrize(
    "case_id", ["clean-en", "clean-vi", "contrast-en", "contrast-vi", "skew-en", "skew-vi"]
)
def test_real_engine_frozen_gold_rubric_counts_and_native_crop_mapping(image, case_id):
    before = owned_containers(image)
    case, data, region = golden(case_id)
    start = time.monotonic()
    output = asyncio.run(adapter(image).recognize(data, region, limits=LIMITS))
    elapsed = time.monotonic() - start
    assert output.words and all(0 <= w.box.x0 < w.box.x1 <= 1 for w in output.words)
    assessment = assess_ocr_regions((region,), (output,), (), max_regions=1)
    assert not assessment.missing and not assessment.failed and not assessment.empty
    hypothesis = scoring_view(output.words)
    score = score_text(case["text"], hypothesis, limits=ScoringLimits(10000, 10000000))
    # Fixed gold-specific extraction of labelled fields, NOT an application API
    # or a claim of general critical-field recognition from arbitrary documents.
    values = tuple(case["critical_fields"].items())
    observed = tuple((name, value) for name, value in values if value in hypothesis)
    errors = exact_critical_fields(values, observed, limits=ScoringLimits(10000, 10000000))
    result = {
        "case": case_id,
        "engine": "5.5.5",
        "image_id": image[1],
        "elapsed_seconds": elapsed,
        "reference_characters": score.character.reference_units,
        "character_edits": score.character.edits,
        "reference_words": score.word.reference_units,
        "word_edits": score.word.edits,
        "critical_field_expected": len(values),
        "critical_field_failed_ids": errors,
        "word_count": len(output.words),
        "scope": "actual raster OCR only, not PDF/storage qualification",
    }
    (EVIDENCE / f"quality-{case_id}.json").write_text(
        json.dumps(result, indent=2), encoding="utf-8"
    )
    # Keep the raw synthetic engine evidence private for failure investigation.
    (EVIDENCE / f"ocr-{case_id}.txt").write_text(hypothesis, encoding="utf-8")
    assert owned_containers(image) == before
    threshold_cer = Fraction(1, 100) if case["stratum"] == "clean" else Fraction(5, 100)
    threshold_wer = Fraction(3, 100) if case["stratum"] == "clean" else Fraction(10, 100)
    assert score.character.rate is not None and score.character.rate <= threshold_cer
    assert score.word.rate is not None and score.word.rate <= threshold_wer
    assert errors == ()


def test_actual_output_limit_kills_owned_container_and_next_good_file_runs(image):
    before = owned_containers(image)
    _, data, region = golden("clean-en")
    with pytest.raises(OcrSandboxError, match="^ocr_output_limit$"):
        asyncio.run(adapter(image).recognize(data, region, limits=replace(LIMITS, output_bytes=16)))
    assert owned_containers(image) == before
    assert asyncio.run(adapter(image).recognize(data, region, limits=LIMITS)).words
    assert owned_containers(image) == before


def test_actual_small_memory_engine_failure_is_not_success_and_cleans_up(image):
    before = owned_containers(image)
    _, data, region = golden("clean-en")
    with pytest.raises(OcrSandboxError, match="^ocr_memory_limit$"):
        asyncio.run(
            adapter(image).recognize(data, region, limits=replace(LIMITS, memory_bytes=8 * 1048576))
        )
    assert owned_containers(image) == before


def test_actual_timeout_cleans_up_without_cancelling_other_fixtures(image):
    before = owned_containers(image)
    data = (ROOT / "artifacts/step08c5-gold/stress.png").read_bytes()
    region = RasterRegion(RasterPage(7, 2000, 10000), 0, 0, 0, 2000, 10000)
    with pytest.raises(OcrSandboxError, match="^ocr_timeout$"):
        asyncio.run(
            adapter(image).recognize(data, region, limits=replace(LIMITS, wall_time_seconds=1))
        )
    assert owned_containers(image) == before
    # Includes create/start time; this alone is not a busy-child kill proof.


def white_png(width, height):
    def chunk(kind, content):
        return (
            struct.pack(">I", len(content))
            + kind
            + content
            + struct.pack(">I", zlib.crc32(kind + content))
        )

    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress((b"\0" + b"\xff" * width) * height))
        + chunk(b"IEND", b"")
    )


def test_actual_empty_engine_output_does_not_mark_required_region_blank(image):
    region = RasterRegion(RasterPage(9, 1000, 1000), 0, 0, 0, 1000, 1000)
    output = asyncio.run(adapter(image).recognize(white_png(1000, 1000), region, limits=LIMITS))
    assert output.words == ()
    assessment = assess_ocr_regions((region,), (output,), (), max_regions=1)
    assert assessment.empty == ((9, 0),)


def test_async_heartbeat_runs_during_real_ocr_and_task_cancellation_cleans_up(image, monkeypatch):
    from tests.fixtures.docker_input_barrier import hold_docker_input

    data = (ROOT / "artifacts/step08c5-gold/stress.png").read_bytes()
    frozen = json.loads(
        (ROOT / "artifacts/step08c5-gold/stress.json").read_text(encoding="utf-8-sig")
    )
    assert hashlib.sha256(data).hexdigest() == frozen["sha256"]
    region = RasterRegion(RasterPage(7, 2000, 10000), 0, 0, 0, 2000, 10000)
    before = owned_containers(image)

    async def scenario():
        ticks = []
        started, _release = hold_docker_input(monkeypatch)

        async def heartbeat():
            while True:
                ticks.append(time.perf_counter())
                await asyncio.sleep(0.01)

        beat = asyncio.create_task(heartbeat())
        engine = adapter(image)
        task = asyncio.create_task(engine.recognize(data, region, limits=LIMITS))
        inspected = False
        try:
            async with asyncio.timeout(20):
                await started.get()
            for _ in range(150):
                await asyncio.sleep(0.02)
                if task.done():
                    break
                current = await asyncio.to_thread(owned_containers, image)
                created = current - before
                if created:
                    identity = next(iter(created))
                    executable, _ = image
                    raw = await asyncio.to_thread(
                        subprocess.check_output,
                        [str(executable), "--context", docker_context(), "inspect", identity],
                        timeout=10,
                    )
                    record = json.loads(raw)[0]
                    if record["State"]["Running"]:
                        settings = record["HostConfig"]
                        assert settings["NetworkMode"] == "none" and settings["ReadonlyRootfs"]
                        assert settings["Memory"] == LIMITS.memory_bytes
                        assert settings["MemorySwap"] == LIMITS.memory_bytes
                        assert settings["PidsLimit"] == LIMITS.pids
                        assert settings["NanoCpus"] == 1_000_000_000
                        assert settings["Init"]
                        assert "no-new-privileges=true" in settings["SecurityOpt"]
                        assert set(settings["Tmpfs"]) == {"/tmp"}
                        assert all(
                            flag in settings["Tmpfs"]["/tmp"]
                            for flag in ("noexec", "nosuid", "nodev", f"size={LIMITS.temp_bytes}")
                        )
                        assert settings["CapDrop"] == ["ALL"]
                        assert settings["LogConfig"]["Type"] == "none"
                        assert record["Config"]["User"] == "65532:65532"
                        assert record["Mounts"] == []
                        (EVIDENCE / "actual-container-settings.json").write_text(
                            json.dumps(
                                {
                                    "host_config": settings,
                                    "user": record["Config"]["User"],
                                    "image": record["Image"],
                                },
                                indent=2,
                            ),
                            encoding="utf-8",
                        )
                        inspected = True
                        break
            async with asyncio.timeout(5):
                while len(ticks) < 2:
                    await asyncio.sleep(0.01)
            assert len(ticks) >= 2 and inspected and not task.done()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            beat.cancel()
            await asyncio.gather(beat, return_exceptions=True)
            await engine.aclose()
        return ticks

    ticks = asyncio.run(scenario())
    # Docker read-only inspection round trips occur on a thread, so no maximum
    # tick gap is inferred across those await points. Require live loop progress.
    assert all(b > a for a, b in pairwise(ticks))
    assert owned_containers(image) == before
    # A running owned container was observed before cancellation. This proves
    # container cleanup, not grandchild/PID/temp/network-canary qualification.


def test_actual_ocr_to_shared_text_real_e5_chunks_and_exact_sources(image):
    _, data, region = golden("clean-vi")
    engine = adapter(image)
    output = asyncio.run(engine.recognize(data, region, limits=LIMITS))
    mapped = prepare_ocr_text(
        (region,), (output,), limits=TextLimits(), max_regions=1, max_words=50000
    )
    assert (
        mapped.document.text
        == "HÓA ĐƠN\nNgày 15/12/2026\nTổng tiền 1000.50 VND\nKhối lượng 25 kg\nMã số TEST-2026-015"
    )
    counter = LocalE5Tokenizer(ROOT / "artifacts/step08c2-assets" / EMBEDDING_REVISION)
    chunks = plan_chunks(mapped.document, counter, UnicodeGraphemes(), ChunkOptions(384, 48))
    assert chunks
    covered = [False] * len(mapped.document.text)
    for chunk in chunks:
        assert chunk.token_count == counter.count(
            chunk.embedding_input(mapped.document), special_tokens=True
        )
        assert chunk.token_count <= 384
        sources = mapped.locate(chunk.span)
        assert "".join(
            mapped.document.text[s.span.start : s.span.end] for s in sources
        ) == chunk.cited_text(mapped.document)
        for source in sources:
            assert (
                source.text_sha256
                == hashlib.sha256(
                    mapped.document.text[source.span.start : source.span.end].encode()
                ).hexdigest()
            )
            if source.source is None:
                assert source.box is None
            else:
                assert source.source.region == region
                assert source.source.raw_tsv_sha256 == output.tsv_sha256
        covered[chunk.span.start : chunk.span.end] = [True] * (chunk.span.end - chunk.span.start)
    assert all(covered)


def test_bilingual_branches_share_one_total_output_budget_and_cleanup(image):
    record = json.loads((EVIDENCE / "image.json").read_text(encoding="utf-8-sig"))
    assert "EnglishImageId" in record, "Explicit bilingual candidate required"
    before = owned_containers(image)
    _, data, region = golden("clean-en")
    executable, identity = image
    probe = asyncio.run(
        TesseractRasterSandbox(executable, image_id=identity, context=docker_context()).recognize(
            data, region, limits=LIMITS
        )
    )
    assert probe.tsv_size_bytes > 16
    with pytest.raises(OcrSandboxError, match="^ocr_output_limit$"):
        asyncio.run(
            adapter(image).recognize(
                data, region, limits=replace(LIMITS, output_bytes=probe.tsv_size_bytes + 16)
            )
        )
    assert owned_containers(image) == before
