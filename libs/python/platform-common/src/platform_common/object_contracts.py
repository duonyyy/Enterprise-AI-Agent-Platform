"""Shared immutable object contracts; no application imports."""

from dataclasses import dataclass


class RunDataError(RuntimeError):
    """Base error for durable run-data operations."""


class RunDataValidationError(RunDataError):
    """Raised on invalid input, oversized payload, or unsafe object reference."""


class RunDataStorageUnavailableError(RunDataError):
    """Raised when object storage is unconfigured, unreachable, or fails closed."""


class RunDataNotFoundError(RunDataError):
    """Raised when a run, conversation, or object does not exist in scope."""


class RunDataIntegrityError(RunDataError):
    """Raised when object bytes fail SHA-256, size, or manifest scope verification."""


class RunDataAccessDeniedError(RunDataError):
    """Raised when caller lacks creator/scope authority to access run content (D6-01)."""


class RunDataRetentionError(RunDataError):
    """Raised when run content is expired past retention or blocked by legal hold (D6-02)."""


class RunDataConflictError(RunDataError):
    """Raised when attempting to overwrite an immutable object with different content."""


@dataclass(frozen=True, slots=True)
class StoredObjectReceipt:
    """Receipt returned after writing and verifying an immutable object."""

    ref: str
    bucket: str
    key: str
    sha256: str
    size_bytes: int
    content_type: str
