"""Shared owned-container transport for fixed native parsers and OCR.

Only the trusted adapter supplies an immutable image and fixed resource arguments.
No caller document can supply commands, mounts, credentials or Docker options.
"""

import asyncio
import json
import os
import re
from pathlib import Path
from uuid import uuid4

from platform_common.parser_sandbox import ParserLimits

from .container_journal import ContainerJournal, ContainerJournalError, journal_io

_CONTROL_TIMEOUT_SECONDS = 10
_RECONCILE_TIMEOUT_SECONDS = 30


class OwnedContainerTransport:
    def __init__(
        self,
        docker: Path,
        *,
        context: str,
        image_id: str,
        owner_label: str,
        error: type[RuntimeError],
        reason_prefix: str,
        journal: ContainerJournal | None = None,
    ) -> None:
        self._docker = str(docker)
        self._context = context
        self._image_id = image_id
        self._owner_label = owner_label
        self._error = error
        self._reason_prefix = reason_prefix
        self._quarantined = False
        self._journal = journal
        self._journal_ready = False
        self._journal_slot = asyncio.Lock()

    async def reconcile(self) -> None:
        """Reconcile only this execution host's locked durable identities."""
        async with self._journal_slot:
            if self._journal_ready or self._journal is None:
                return
            try:
                record = await journal_io(self._journal.acquire)
                if record is not None:
                    await self._cleanup(
                        str(record["name"]),
                        str(record["owner"]),
                        wait_for_creation=not bool(record["created"]),
                    )
                    await journal_io(self._journal.clear)
                self._journal_ready = True
            except (ContainerJournalError, OSError):
                raise self._error(f"{self._reason_prefix}_cleanup_unconfirmed") from None

    async def aclose(self) -> None:
        if self._journal is not None:
            await journal_io(self._journal.close)

    async def run_fixed(
        self, content: bytes, limits: ParserLimits, *, name_prefix: str, reason_prefix: str
    ) -> bytes:
        """Run an image's fixed ENTRYPOINT; reap on every exit, including lost ACK.

        The adapter owns validation and serialization. These options come only
        from its reviewed server configuration, never from the document.
        """
        if self._quarantined:
            raise self._error(f"{reason_prefix}_cleanup_unconfirmed")
        await self.reconcile()
        owner = uuid4().hex
        name = f"{name_prefix}-{owner}"
        creation: asyncio.Task[tuple[int, bytes]] | None = None
        journal = self._journal
        try:
            if journal is not None:
                await journal_io(lambda: journal.write(name, owner, created=False))
            async with asyncio.timeout(limits.wall_time_seconds):
                creation = asyncio.create_task(
                    self._create_owned(
                        (
                            "create",
                            "--name",
                            name,
                            "--label",
                            f"{self._owner_label}={owner}",
                            "--pull",
                            "never",
                            "--interactive",
                            "--init",
                            "--log-driver",
                            "none",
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
                            str(limits.pids),
                            "--cpus",
                            "1",
                            "--memory",
                            str(limits.memory_bytes),
                            "--memory-swap",
                            str(limits.memory_bytes),
                            "--ulimit",
                            f"cpu={limits.cpu_seconds}:{limits.cpu_seconds}",
                            "--tmpfs",
                            f"/tmp:rw,noexec,nosuid,nodev,size={limits.temp_bytes},mode=1777",
                            self._image_id,
                        )
                    )
                )
                status, _ = await asyncio.shield(creation)
                if status:
                    raise self._error(f"{reason_prefix}_dependency_unavailable")
                if journal is not None:
                    await journal_io(lambda: journal.write(name, owner, created=True))
                status, output = await self._command(
                    ("start", "--attach", "--interactive", name),
                    content=content,
                    max_output=limits.output_bytes,
                )
                if status:
                    inspect_status, state_bytes = await self._command(
                        ("inspect", "--format", "{{json .State}}", name)
                    )
                    if inspect_status:
                        raise self._error(f"{reason_prefix}_engine_outcome_unconfirmed")
                    try:
                        state: object = json.loads(state_bytes)
                    except (ValueError, UnicodeDecodeError):
                        raise self._error(f"{reason_prefix}_engine_outcome_unconfirmed") from None
                    if not isinstance(state, dict) or type(state.get("OOMKilled")) is not bool:
                        raise self._error(f"{reason_prefix}_engine_outcome_unconfirmed")
                    reason = "memory_limit" if state["OOMKilled"] else "engine_failed"
                    raise self._error(f"{reason_prefix}_{reason}")
                return output
        except TimeoutError:
            raise self._error(f"{reason_prefix}_timeout") from None
        finally:
            # A cancelled Docker create may still commit at the daemon. Drain it
            # before exact-label reconciliation; repeated cancellation cannot
            # abandon either the create or cleanup operation.
            cancelled = False

            async def finish() -> None:
                acknowledged = creation is None
                if creation is not None:
                    await asyncio.gather(creation, return_exceptions=True)
                    if not creation.cancelled() and creation.exception() is None:
                        acknowledged = creation.result()[0] == 0
                try:
                    await self._cleanup(name, owner, wait_for_creation=not acknowledged)
                    if journal is not None:
                        await journal_io(journal.clear)
                except self._error:
                    # An ambiguous daemon create is not confirmed absent by one
                    # empty ps response. Stop this adapter until reconciliation.
                    self._quarantined = True
                    raise

            cleanup = asyncio.create_task(finish())
            while not cleanup.done():
                try:
                    await asyncio.shield(cleanup)
                except asyncio.CancelledError:
                    cancelled = True
            cleanup.result()
            if cancelled:
                raise asyncio.CancelledError

    async def _command(
        self, args: tuple[str, ...], *, content: bytes | None = None, max_output: int = 4096
    ) -> tuple[int, bytes]:
        # Docker context credentials remain on the orchestrator. No host env is
        # forwarded into the container; no registry pull is allowed at runtime.
        env = {
            key: value
            for key, value in os.environ.items()
            if key.upper()
            in {
                "SYSTEMROOT",
                "WINDIR",
                "PATH",
                "USERPROFILE",
                "APPDATA",
                "LOCALAPPDATA",
                "PROGRAMDATA",
                "TEMP",
                "TMP",
                "HOME",
            }
        }
        try:
            process = await asyncio.create_subprocess_exec(
                self._docker,
                "--context",
                self._context,
                *args,
                stdin=asyncio.subprocess.PIPE
                if content is not None
                else asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
            )
        except OSError:
            raise self._error(f"{self._reason_prefix}_dependency_unavailable") from None
        assert process.stdout is not None and process.stderr is not None

        async def read(stream: asyncio.StreamReader, limit: int, *, keep: bool) -> bytes:
            result = bytearray()
            size = 0
            while part := await stream.read(32768):
                size += len(part)
                if size > limit:
                    raise self._error(f"{self._reason_prefix}_output_limit")
                if keep:
                    result.extend(part)
            return bytes(result)

        async def write() -> None:
            if process.stdin is None or content is None:
                return
            try:
                for start in range(0, len(content), 32768):
                    process.stdin.write(content[start : start + 32768])
                    await process.stdin.drain()
            except (BrokenPipeError, ConnectionResetError):
                # Engine may reject input before consuming stdin. Exit status
                # and stderr bounds still decide failure; do not retry a write.
                return
            finally:
                process.stdin.close()

        output_task = asyncio.create_task(read(process.stdout, max_output, keep=True))
        error_task = asyncio.create_task(read(process.stderr, 65536, keep=False))
        write_task = asyncio.create_task(write())
        wait_task = asyncio.create_task(process.wait())
        tasks = (output_task, error_task, write_task, wait_task)
        try:
            await asyncio.gather(*tasks)
            return wait_task.result(), output_task.result()
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            if process.returncode is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass  # The CLI already exited; it is still reaped below.

            async def drain() -> None:
                await asyncio.gather(*tasks, return_exceptions=True)
                await process.wait()

            drained = asyncio.create_task(drain())
            cancelled = False
            while not drained.done():
                try:
                    await asyncio.shield(drained)
                except asyncio.CancelledError:
                    cancelled = True
            drained.result()
            if cancelled:
                raise asyncio.CancelledError

    async def _cleanup(self, name: str, owner: str, *, wait_for_creation: bool = False) -> None:
        try:
            await self._cleanup_owned(name, owner, wait_for_creation=wait_for_creation)
        except (TimeoutError, UnicodeDecodeError):
            raise self._error(f"{self._reason_prefix}_cleanup_unconfirmed") from None

    async def _cleanup_owned(
        self, name: str, owner: str, *, wait_for_creation: bool = False
    ) -> None:
        async with asyncio.timeout(
            _RECONCILE_TIMEOUT_SECONDS if wait_for_creation else _CONTROL_TIMEOUT_SECONDS
        ):
            filters = (
                "ps",
                "-aq",
                "--no-trunc",
                "--filter",
                f"name=^/{name}$",
                "--filter",
                f"label={self._owner_label}={owner}",
            )
            while True:
                status, output = await self._command(filters)
                if status:
                    raise self._error(f"{self._reason_prefix}_cleanup_unconfirmed")
                identity = output.decode("ascii", errors="strict").strip()
                if identity:
                    break
                if not wait_for_creation:
                    return
                await asyncio.sleep(0.1)
            if re.fullmatch(r"[0-9a-f]{64}", identity) is None:
                raise self._error(f"{self._reason_prefix}_cleanup_identity_invalid")
            if self._journal is not None:
                inspect_status, raw = await self._command(
                    ("inspect", "--format", "{{.Image}}", identity)
                )
                if inspect_status or raw.decode("ascii").strip() != self._image_id:
                    raise self._error(f"{self._reason_prefix}_cleanup_identity_invalid")
            # Delete only the exact owned container ID, never a name/volume/glob.
            status, _ = await self._command(("rm", "--force", identity))
            check_status, remaining = await self._command(filters)
            if status or check_status or remaining.strip():
                raise self._error(f"{self._reason_prefix}_cleanup_unconfirmed")

    async def _create_owned(self, args: tuple[str, ...]) -> tuple[int, bytes]:
        # Do not abandon create on caller cancellation: the daemon may commit
        # the container after losing the client ACK. Wait for this bounded
        # control operation before reconciling/removing the owned identity.
        async with asyncio.timeout(_CONTROL_TIMEOUT_SECONDS):
            return await self._command(args)
