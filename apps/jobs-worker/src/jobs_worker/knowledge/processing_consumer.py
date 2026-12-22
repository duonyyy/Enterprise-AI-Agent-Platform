"""Shared supervision for qualified parsers using the single processing owner."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from threading import Event
from typing import Protocol
from uuid import UUID

from platform_common.execution import LeaseIdentity
from platform_common.ingest_authority import IngestAuthorityDenied, SessionAuthorityUnavailable
from platform_common.object_contracts import RunDataStorageUnavailableError
from sqlalchemy.exc import SQLAlchemyError

from jobs_worker.leases import LostJobLeaseError

from .office_sandbox import OfficeSandboxError
from .pdf_sandbox import PdfSandboxError
from .processing_artifacts import ProcessingIntegrityError
from .processing_repository import ProcessingRepository
from .processing_storage import ProcessingCommitUnconfirmed, ProcessingStorage
from .tesseract_sandbox import OcrSandboxError
from .text_core import PreparationCancelled, TextPreparationError
from .text_sandbox import TextSandboxError


class ProcessingSandbox(Protocol):
    async def reconcile(self) -> None: ...
    async def check_ready(self) -> bool: ...
    async def aclose(self) -> None: ...


async def drained_cpu[T](function: Callable[[], T], *, cancellation: Event | None = None) -> T:
    task = asyncio.create_task(asyncio.to_thread(function))
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
            if cancellation is not None:
                cancellation.set()
        except PreparationCancelled:
            if cancelled:
                raise asyncio.CancelledError from None
            raise
    if cancelled:
        await asyncio.gather(task, return_exceptions=True)
        raise asyncio.CancelledError
    return task.result()


class ProcessingConsumer[Sandbox: ProcessingSandbox]:
    def __init__(
        self,
        repository: ProcessingRepository,
        storage: ProcessingStorage,
        sandbox: Sandbox,
        *,
        extensions: tuple[str, ...],
        heartbeat_seconds: float,
    ) -> None:
        if not 0 < heartbeat_seconds <= min(5, repository.lease_seconds / 3):
            raise ValueError("processing_heartbeat_invalid")
        if storage.repository is not repository:
            raise ValueError("processing_owner_mismatch")
        self.repository, self.storage, self.sandbox = repository, storage, sandbox
        self.extensions = extensions
        self.heartbeat_seconds = heartbeat_seconds
        self._active: asyncio.Task[None] | None = None
        self._slot = asyncio.Lock()

    async def _prepare(self, lease: LeaseIdentity) -> None:
        raise NotImplementedError

    async def run_once(self, worker_id: str) -> bool:
        async with self._slot:
            return await self._run_once(worker_id)

    async def _run_once(self, worker_id: str) -> bool:
        if not self.repository.enabled or not self.repository.backend_available:
            return False
        await self.sandbox.reconcile()  # Before consuming any job/attempt.
        if not await self.sandbox.check_ready():
            return False
        for job in await self.repository.candidates(expired=True, extensions=self.extensions):
            try:
                await self.repository.reclaim(job)
            except IngestAuthorityDenied:
                continue
        lease = await self._claim_next(worker_id)
        if lease is None:
            return False

        async def process() -> None:
            async def retry_or_fail() -> None:
                state = await self.repository.inspect(UUID(lease.job_id))
                if lease.attempt < min(int(state.row["max_attempts"]), 3):
                    await self.repository.retry(lease)
                else:
                    await self.storage.fail(lease, "attempts_exhausted")

            try:
                await self._prepare(lease)
            except IngestAuthorityDenied:
                await self.storage.fail(lease, "authority_denied")
            except (SessionAuthorityUnavailable, RunDataStorageUnavailableError):
                await retry_or_fail()
            except (PdfSandboxError, TextSandboxError, OfficeSandboxError, OcrSandboxError) as exc:
                reason = str(exc)
                if reason in (
                    "pdf_dependency_unavailable",
                    "text_dependency_unavailable",
                    "office_dependency_unavailable",
                    "ocr_dependency_unavailable",
                ):
                    await retry_or_fail()
                    return
                code = (
                    "outcome_unknown"
                    if "unconfirmed" in reason
                    else "embedding_limit"
                    if reason == "embedding_limit"
                    else "parser_limit"
                    if any(s in reason for s in ("limit", "timeout"))
                    else "empty_document"
                    if reason
                    in ("text_empty_evidence", "text_bytes_limit_or_empty", "office_empty_evidence")
                    else "invalid_encoding"
                    if reason in ("text_invalid_utf8", "text_invalid_codepoint")
                    else "unsupported_content"
                )
                await self.storage.fail(lease, code)
            except (ProcessingIntegrityError, TextPreparationError, ValueError):
                await self.storage.fail(lease, "integrity_mismatch")
            # Ambiguous SQL/storage commit is never converted into success
            # or blind-retried. Existing exact replay/lease recovery owns it.

        task = asyncio.create_task(process())
        self._active = task
        lost = False
        denied = False

        async def heartbeat() -> None:
            nonlocal lost, denied
            while True:
                await asyncio.sleep(self.heartbeat_seconds)
                try:
                    await self.repository.heartbeat(lease)
                except (
                    IngestAuthorityDenied,
                    SessionAuthorityUnavailable,
                    SQLAlchemyError,
                    LostJobLeaseError,
                ) as exc:
                    denied = isinstance(exc, IngestAuthorityDenied)
                    lost = True
                    task.cancel()
                    return

        beat = asyncio.create_task(heartbeat())
        try:
            await task
        except asyncio.CancelledError:
            if not lost:
                raise
            if denied:
                try:
                    await self.storage.fail(lease, "authority_denied")
                except LostJobLeaseError:
                    pass  # Exact stale fence still forbids writing the denial.
        except (
            LostJobLeaseError,
            ProcessingCommitUnconfirmed,
            SQLAlchemyError,
            SessionAuthorityUnavailable,
            RunDataStorageUnavailableError,
        ):
            return True  # Work was claimed, never implies successful activation.
        finally:
            beat.cancel()
            task.cancel()

            async def drain() -> None:
                await asyncio.gather(beat, task, return_exceptions=True)

            drained = asyncio.create_task(drain())
            cancelled = False
            while not drained.done():
                try:
                    await asyncio.shield(drained)
                except asyncio.CancelledError:
                    cancelled = True
            drained.result()
            self._active = None
            if cancelled:
                raise asyncio.CancelledError
        return True

    async def _claim_next(self, worker_id: str) -> LeaseIdentity | None:
        for job in await self.repository.candidates(extensions=self.extensions):
            try:
                lease = await self.repository.claim(job, worker_id)
            except IngestAuthorityDenied:
                await self.repository.deny_unleased(job)
                continue
            if lease is not None:
                return lease
        return None

    def stop(self) -> None:
        if self._active is not None:
            self._active.cancel()

    async def aclose(self) -> None:
        await self.sandbox.aclose()

    @property
    def profile_sha256(self) -> str:
        return self.repository.profile_sha256
