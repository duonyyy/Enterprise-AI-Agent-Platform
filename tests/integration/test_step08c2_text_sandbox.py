"""Actual fixed Linux runner, frozen Unicode/Markdown gold and hard isolation."""

import asyncio
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
from jobs_worker.knowledge.chunking import passage_input
from jobs_worker.knowledge.text_adapters import LocalE5Tokenizer, UnicodeGraphemes
from jobs_worker.knowledge.text_sandbox import TextSandbox, TextSandboxError
from platform_common.e5_identity import EMBEDDING_REVISION
from platform_common.parser_sandbox import ParserLimits

from tests.fixtures.docker_context import docker_context

ROOT = Path(__file__).resolve().parents[2]
EVIDENCE = Path(
    os.environ.get("C2_TEXT_EVIDENCE_DIR", str(ROOT / "artifacts/evidence/step08c2-text-worker"))
)
pytestmark = pytest.mark.integration


def adapter(tmp_path):
    image = json.loads((EVIDENCE / "image.json").read_text(encoding="utf-8-sig"))["Id"]
    return TextSandbox(
        Path(shutil.which("docker")),
        image_id=image,
        context=docker_context(),
        journal_path=(tmp_path / "cleanup.json").resolve(),
    )


@pytest.mark.parametrize("format", ["txt", "md"])
def test_fixed_runner_unicode_gold_exact_spans_real_tokenizer(tmp_path, format):
    original = "\ufeff  Tiếng Việt\t👩‍💻\r\nsame same\rEND\n".encode()
    expected = "  Tiếng Việt\t👩‍💻\nsame same\nEND\n"
    sandbox = adapter(tmp_path)

    async def run():
        try:
            assert await sandbox.check_ready()
            result = await sandbox.prepare(original, format)
            assert result.document.text == expected
            assert result.document.transformations == (
                "leading_utf8_bom_removed",
                "newlines_to_lf",
                "unicode_to_nfc",
            )
            counter = LocalE5Tokenizer(ROOT / "artifacts/step08c2-assets" / EMBEDDING_REVISION)
            ends = {0, *UnicodeGraphemes().ends(expected, 0, len(expected))}
            coverage = set()
            for chunk in result.chunks:
                assert chunk.span.start in ends and chunk.span.end in ends
                assert chunk.token_count == counter.count(
                    passage_input(expected[chunk.span.start : chunk.span.end], chunk.context),
                    special_tokens=True,
                )
                coverage.update(range(chunk.span.start, chunk.span.end))
            assert coverage == set(range(len(expected)))
            assert not (tmp_path / "cleanup.json").exists()
        finally:
            await sandbox.aclose()

    asyncio.run(run())


def test_markdown_nested_list_table_code_html_remote_url_remain_inert(tmp_path):
    original = b"# Header\n\n- outer\n  - inner\n\n| a | b |\n|---|---|\n| c | d |\n\n```sh\ncurl https://example.invalid\n```\n\n<script>alert(1)</script>\n![remote](https://127.0.0.1/private)\n"
    sandbox = adapter(tmp_path)

    async def run():
        try:
            result = await sandbox.prepare(original, "md")
            assert result.document.text.encode() == original
            blocks = result.document.blocks
            assert {"heading", "list", "table", "code"} <= {b.kind for b in blocks}
            table = next(b for b in blocks if b.kind == "table")
            assert [result.document.text[s.start : s.end] for s in table.table_rows] == [
                "| a | b |\n",
                "| c | d |\n",
            ]
            assert any(
                c.context == "Header" and "curl" in c.cited_text(result.document)
                for c in result.chunks
            )
        finally:
            await sandbox.aclose()

    asyncio.run(run())


@pytest.mark.parametrize(
    "data,reason",
    [
        (b"\xff", "text_invalid_utf8"),
        (b"a\x00b", "text_invalid_codepoint"),
        (b"\xed\xa0\x80", "text_invalid_utf8"),
        (b" \t\r\n", "text_empty_evidence"),
        (b"\xef\xbb\xbf", "text_empty_evidence"),
    ],
)
@pytest.mark.parametrize("format", ["txt", "md"])
def test_actual_invalid_text_rejected_without_preview(tmp_path, data, reason, format):
    sandbox = adapter(tmp_path)

    async def run():
        try:
            with pytest.raises(TextSandboxError, match="^" + reason + "$"):
                await sandbox.prepare(data, format)
            assert not (tmp_path / "cleanup.json").exists()
        finally:
            await sandbox.aclose()

    asyncio.run(run())


def test_actual_container_configuration_has_no_network_mount_or_secrets(tmp_path):
    sandbox = adapter(tmp_path)
    observed = []
    create = sandbox._create_owned

    async def capture(args):
        status, output = await create(args)
        assert status == 0
        identity = output.decode().strip()
        info = json.loads(
            await asyncio.to_thread(
                subprocess.check_output,
                [str(sandbox._docker), "--context", docker_context(), "inspect", identity],
            )
        )[0]
        observed.append(info)
        return status, output

    sandbox._create_owned = capture

    async def run():
        try:
            await sandbox.prepare(b"benign", "txt")
        finally:
            await sandbox.aclose()

    asyncio.run(run())
    info = observed[0]
    config, host = info["Config"], info["HostConfig"]
    assert config["User"] == "65532:65532" and config["Entrypoint"] == [
        "python",
        "-I",
        "/opt/text/entry.py",
    ]
    assert host["NetworkMode"] == "none" and host["ReadonlyRootfs"]
    assert host["CapDrop"] == ["ALL"] and host["SecurityOpt"] == ["no-new-privileges=true"]
    assert host["Memory"] == host["MemorySwap"] == 536870912 and host["NanoCpus"] == 1000000000
    assert host["PidsLimit"] == 32 and host["LogConfig"]["Type"] == "none"
    assert host["Binds"] is None and not info["Mounts"]
    assert host["Tmpfs"] == {"/tmp": "rw,noexec,nosuid,nodev,size=16777216,mode=1777"}
    assert not any(
        any(s in e.upper() for s in ("TOKEN=", "SECRET=", "DATABASE_", "AWS_", "PASSWORD="))
        for e in config["Env"]
    )
    (EVIDENCE / "sandbox-inspect.json").write_text(json.dumps(info, indent=2))


@pytest.mark.parametrize("whole_input_tokens", [511, 512, 513])
@pytest.mark.parametrize("context", ["", "Header"])
def test_fixed_runner_real_prefix_context_special_token_edges(
    tmp_path, whole_input_tokens, context
):
    sandbox = adapter(tmp_path)
    counter = LocalE5Tokenizer(ROOT / "artifacts/step08c2-assets" / EMBEDDING_REVISION)
    # Production target stays384; input at511/512/513 must split without loss.
    # The pinned E5 vocabulary encodes Header as two tokens, not one.
    if context:
        assert counter.count(context, special_tokens=False) == 2
    body = " ".join(["a"] * (whole_input_tokens - 4 - (2 if context else 0)))
    assert counter.count(passage_input(body, context), special_tokens=True) == whole_input_tokens
    original = (("# Header\n\n" if context else "") + body).encode()

    async def run():
        try:
            result = await sandbox.prepare(original, "md" if context else "txt")
            assert result.document.text.encode() == original
            assert len(result.chunks) > 1
            for chunk in result.chunks:
                assert (
                    chunk.token_count
                    == counter.count(chunk.embedding_input(result.document), special_tokens=True)
                    <= 384
                )
        finally:
            await sandbox.aclose()

    asyncio.run(run())


@pytest.mark.parametrize("resource", ["memory", "cpu", "wall", "output", "isolation"])
def test_actual_hard_resource_limits_and_no_egress_or_writable_root(tmp_path, resource):
    sandbox = adapter(tmp_path)
    scripts = {
        "memory": 'x=bytearray(600*1048576);print("unexpected")',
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
try:pathlib.Path('/tmp/full').write_bytes(b'x'*(17*1048576))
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

    async def fixed_diagnostic(args):
        # Trusted fixed fixture source only. No production input selects argv.
        return await create(
            (*args[:-1], "--entrypoint", "python", args[-1], "-I", "-c", scripts[resource])
        )

    sandbox._create_owned = fixed_diagnostic
    limits = ParserLimits(
        1 if resource == "wall" else 15,
        1 if resource == "cpu" else 15,
        512 * 1048576,
        16 * 1048576,
        32 if resource == "output" else 4096,
        32,
    )

    async def run():
        try:
            if resource == "isolation":
                output = await sandbox.run_fixed(
                    b"benign", limits, name_prefix="eap-c2", reason_prefix="text"
                )
                checks = json.loads(output)
                assert (
                    checks["root_readonly"]
                    and checks["no_route"]
                    and checks["tmp_limited"]
                    and checks["pids_limited"]
                )
                assert 0 < checks["children"] < 32
                (EVIDENCE / "hard-isolation.json").write_text(json.dumps(checks, indent=2))
            else:
                reason = {
                    "memory": "text_memory_limit",
                    "cpu": "text_engine_failed",
                    "wall": "text_timeout",
                    "output": "text_output_limit",
                }[resource]
                with pytest.raises(TextSandboxError, match="^" + reason + "$"):
                    await sandbox.run_fixed(
                        b"benign", limits, name_prefix="eap-c2", reason_prefix="text"
                    )
            assert not (tmp_path / "cleanup.json").exists()
        finally:
            await sandbox.aclose()

    asyncio.run(run())
