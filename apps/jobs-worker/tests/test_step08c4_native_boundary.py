"""Strict internal wire validation; not native-parser qualification."""

import asyncio
import copy
import json
import sys
from dataclasses import replace
from pathlib import Path

import pytest
from jobs_worker.knowledge.pdf_sandbox import (
    PDF_LIMITS,
    PdfSandbox,
    PdfSandboxError,
    decode_pdf_observations,
)


def record():
    return {
        "revision": 1,
        "original_sha256": "a" * 64,
        "expected_pages": 1,
        "pages": [
            {
                "number": 1,
                "kind": "text",
                "reason": None,
                "frame": [300.0, 300.0, 0],
                "cells": [{"text": "Native text", "box": [10.0, 20.0, 100.0, 40.0]}],
                "regions": [],
            }
        ],
    }


def test_valid_observations_are_not_processing_authority_or_activation():
    result = decode_pdf_observations(json.dumps(record()).encode(), original_sha256="a" * 64)
    assert result.assessment.route == "text_covered"
    assert result.text.text == "Native text"
    assert not hasattr(result, "authority")
    assert not hasattr(result, "activate")


@pytest.mark.parametrize(
    "mutate",
    [
        lambda x: x.update(original_sha256="b" * 64),
        lambda x: x.update(expected_pages=2),
        lambda x: x.update(pages=[]),
        lambda x: x["pages"][0].update(number=True),
        lambda x: x["pages"][0].update(number=2),
        lambda x: x["pages"][0].update(kind="blank"),
        lambda x: x["pages"][0].update(reason="raw document content"),
        lambda x: x["pages"][0].update(frame=[float("nan"), 300, 0]),
        lambda x: x["pages"][0].update(frame=[300, 300, 45]),
        lambda x: x["pages"][0]["cells"][0].update(text="bad\rtext"),
        lambda x: x["pages"][0]["cells"][0].update(box=[10, 20, 400, 50]),
        lambda x: x.update(unreviewed="ignored?"),
    ],
)
def test_missing_or_forged_native_units_cannot_bind(mutate):
    source = copy.deepcopy(record())
    mutate(source)
    with pytest.raises(PdfSandboxError):
        decode_pdf_observations(json.dumps(source).encode(), original_sha256="a" * 64)


@pytest.mark.parametrize(
    "source",
    [
        b'{"error":"raw-preview"}',
        b'{"error":"pdf_encrypted","extra":1}',
        b'{"revision":1,"revision":1}',
        b"\xff",
        b"{}",
    ],
)
def test_unknown_errors_duplicate_members_and_bad_encoding_are_safe(source):
    with pytest.raises(PdfSandboxError, match="^pdf_output_invalid$"):
        decode_pdf_observations(source, original_sha256="a" * 64)


@pytest.mark.parametrize(
    "change",
    [
        {"pids": True},
        {"pids": 33},
        {"wall_time_seconds": 181},
        {"output_bytes": 32 * 1048576 + 1},
        {"memory_bytes": 2048 * 1048576 + 1},
    ],
)
def test_raising_reviewed_limits_is_rejected_before_any_execution(change):
    sandbox = PdfSandbox(Path(sys.executable), image_id="sha256:" + "a" * 64, context="default")
    with pytest.raises(PdfSandboxError, match="^pdf_sandbox_limits_invalid$"):
        asyncio.run(sandbox.extract(b"%PDF-1.7\n", replace(PDF_LIMITS, **change)))


def test_unconfirmed_cleanup_blocks_reuse_instead_of_claiming_absence():
    class Unconfirmed(PdfSandbox):
        calls = 0

        async def _create_owned(self, args):
            self.calls += 1
            raise TimeoutError

        async def _cleanup(self, name, owner, *, wait_for_creation=False):
            assert wait_for_creation
            raise PdfSandboxError("pdf_cleanup_unconfirmed")

    async def run():
        adapter = Unconfirmed(
            Path(sys.executable), image_id="sha256:" + "a" * 64, context="default"
        )
        for _ in range(2):
            with pytest.raises(PdfSandboxError, match="^pdf_cleanup_unconfirmed$"):
                await adapter.extract(b"%PDF-1.7\n")
        assert adapter.calls == 1 and adapter._quarantined

    asyncio.run(run())
