"""A queue poll may be deferred without bypassing policy or replaying a job."""

import asyncio
from datetime import UTC, datetime, timedelta
from time import monotonic
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from jobs_worker.db_errors import is_recoverable_db_error
from jobs_worker.worker import JobWorker
from platform_common.ingest_authority import (
    IngestAuthorityDenied,
    SessionAuthorityUnavailable,
    SessionBinding,
    SessionEvidence,
)
from sqlalchemy.exc import DBAPIError, ProgrammingError


class DatabaseError(Exception):
    def __init__(self, sqlstate: str) -> None:
        super().__init__(sqlstate)
        self.sqlstate = sqlstate


def make_worker() -> JobWorker:
    return JobWorker(
        "postgresql://127.0.0.1/unused",
        str(uuid4()),
        str(uuid4()),
        engine=Mock(),
    )


@pytest.mark.parametrize(
    "failure",
    [
        SessionAuthorityUnavailable("session_store_unavailable"),
        DBAPIError(None, None, DatabaseError("55000")),
        DBAPIError("SELECT", {}, DatabaseError("08006")),
    ],
)
def test_worker_resumes_poll_after_temporary_authority_or_db_failure(failure, monkeypatch):
    worker = make_worker()
    monkeypatch.setattr(worker, "lease_next_job", lambda: None)
    calls = 0

    async def ingest():
        nonlocal calls
        calls += 1
        if calls == 1:
            raise failure
        worker.stop()
        return False

    monkeypatch.setattr(worker, "process_ingest_once", ingest)
    monkeypatch.setattr(worker, "reclaim_expired_leases", Mock(return_value=0))
    asyncio.run(worker.run_forever(0))
    assert calls == 2


@pytest.mark.parametrize("code", ["42501", "42P01", "23505", "55000"])
def test_worker_propagates_permanent_query_failure(code, monkeypatch):
    worker = make_worker()
    failure = ProgrammingError("SELECT", {}, DatabaseError(code))
    assert not is_recoverable_db_error(failure)
    monkeypatch.setattr(worker, "lease_next_job", lambda: None)
    ingest = AsyncMock(side_effect=failure)
    monkeypatch.setattr(worker, "process_ingest_once", ingest)
    with pytest.raises(ProgrammingError):
        asyncio.run(worker.run_forever(0))
    ingest.assert_awaited_once()


def test_stale_session_observation_cannot_authorize_but_is_retryable():
    binding = SessionBinding("fixture-session", uuid4(), "issuer", "subject", 1)
    expires = datetime.now(UTC) + timedelta(minutes=5)
    now = monotonic()
    SessionEvidence(binding, expires, expires, now).require_fresh()
    with pytest.raises(SessionAuthorityUnavailable, match="session_evidence_stale"):
        SessionEvidence(binding, expires, expires, now - 3).require_fresh()
    with pytest.raises(IngestAuthorityDenied, match="session_evidence_invalid"):
        SessionEvidence(binding, expires, expires, now + 60).require_fresh()
