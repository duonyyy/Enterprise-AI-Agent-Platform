"""Execution-host cleanup intent, persisted before Docker create.

One trusted local path per worker instance. OS locking survives interpreter
crashes; records contain identities only, never content, grants or credentials.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import sys
from collections.abc import Callable
from pathlib import Path
from typing import BinaryIO, Literal, cast


async def journal_io[T](function: Callable[[], T]) -> T:
    """Do not abandon a file write/lock in a thread on repeated cancellation."""
    task = asyncio.create_task(asyncio.to_thread(function))
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
    if cancelled:
        await asyncio.gather(task, return_exceptions=True)
        raise asyncio.CancelledError
    return task.result()


class ContainerJournalError(RuntimeError):
    pass


def _pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate_journal_member")
        result[key] = value
    return result


class ContainerJournal:
    def __init__(
        self,
        path: Path,
        *,
        image_id: str,
        name_prefix: Literal["eap-c2", "eap-c3", "eap-c4", "eap-c5"] = "eap-c4",
    ) -> None:
        if not path.is_absolute() or path.suffix != ".json" or path.is_symlink():
            raise ContainerJournalError("container_journal_path_invalid")
        self.path, self.image_id = path, image_id
        if name_prefix not in ("eap-c2", "eap-c3", "eap-c4", "eap-c5"):
            raise ContainerJournalError("container_journal_prefix_invalid")
        self.name_prefix = name_prefix
        self._lock: BinaryIO | None = None

    def acquire(self) -> dict[str, object] | None:
        if self._lock is not None:
            return self.read()
        # The directory is provisioned by the execution host, never by input.
        if not self.path.parent.is_dir() or self.path.parent.resolve() != self.path.parent:
            raise ContainerJournalError("container_journal_path_invalid")
        stream = self.path.with_suffix(".lock").open("a+b")
        try:
            if sys.platform == "win32":
                import msvcrt

                stream.seek(0)
                if not stream.read(1):
                    stream.write(b"\0")
                    stream.flush()
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            stream.close()
            raise ContainerJournalError("container_journal_in_use") from None
        self._lock = stream
        return self.read()

    def read(self) -> dict[str, object] | None:
        if not self.path.exists():
            return None
        try:
            with self.path.open("rb") as stream:
                raw = stream.read(4097)
            record = json.loads(raw, object_pairs_hook=_pairs)
            if (
                len(raw) > 4096
                or not isinstance(record, dict)
                or set(record) != {"revision", "name", "owner", "image", "created"}
            ):
                raise ValueError
            if (
                type(record["revision"]) is not int
                or record["revision"] != 1
                or type(record["created"]) is not bool
                or record["image"] != self.image_id
                or not isinstance(record["owner"], str)
                or not re.fullmatch(r"[0-9a-f]{32}", record["owner"])
                or record["name"] != self.name_prefix + "-" + record["owner"]
            ):
                raise ValueError
            return cast(dict[str, object], record)
        except (ValueError, OSError):
            raise ContainerJournalError("container_journal_invalid") from None

    def write(self, name: str, owner: str, *, created: bool) -> None:
        if self._lock is None:
            raise ContainerJournalError("container_journal_unlocked")
        record = {
            "revision": 1,
            "name": name,
            "owner": owner,
            "image": self.image_id,
            "created": created,
        }
        raw = json.dumps(record, sort_keys=True, separators=(",", ":")).encode()
        temporary = self.path.with_suffix(".pending")
        with temporary.open("wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, self.path)
        self._sync_directory()

    def clear(self) -> None:
        if self._lock is None:
            raise ContainerJournalError("container_journal_unlocked")
        self.path.unlink(missing_ok=True)
        self._sync_directory()

    def _sync_directory(self) -> None:
        if sys.platform != "win32":
            descriptor = os.open(self.path.parent, os.O_RDONLY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
        # Windows fsync above flushes file contents before atomic replacement.
        # Physical host/power loss durability is not claimed by this local log.

    def close(self) -> None:
        if self._lock is not None:
            self._lock.close()
            self._lock = None
