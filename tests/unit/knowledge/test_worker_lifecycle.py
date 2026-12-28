"""Dispatch order, stop and close behavior for job worker consumers."""

import asyncio
from types import SimpleNamespace
from uuid import UUID

import pytest
from jobs_worker.worker import JobWorker

TENANT, WORKSPACE = UUID(int=1), UUID(int=2)


class ConsumerPort:
    def __init__(self, name, events, *, succeeds=False, close_error=None):
        self.name, self.events = name, events
        self.succeeds, self.close_error = succeeds, close_error
        self.repository = SimpleNamespace(tenant_id=TENANT, workspace_id=WORKSPACE)

    async def run_once(self, worker):
        self.events.append(("run", self.name, worker))
        return self.succeeds

    def stop(self):
        self.events.append(("stop", self.name))

    async def aclose(self):
        self.events.append(("close", self.name))
        if self.close_error is not None:
            raise self.close_error


def worker(events, *, pdf_kind="pdf", successful=None, close_error=None):
    ports = {
        name: ConsumerPort(
            name,
            events,
            succeeds=name == successful,
            close_error=close_error if name == pdf_kind else None,
        )
        for name in ("text", "office", pdf_kind)
    }
    return JobWorker(
        "postgresql://unit-host/unused",
        str(TENANT),
        str(WORKSPACE),
        worker_id="unit-worker",
        engine=SimpleNamespace(dispose=lambda: events.append(("dispose",))),
        text_processing=ports["text"],
        office_processing=ports["office"],
        **{"pdf_processing" if pdf_kind == "pdf" else "pdf_ocr_processing": ports[pdf_kind]},
    )


@pytest.mark.parametrize("pdf_kind", ["pdf", "ocr"])
@pytest.mark.parametrize("successful_index", [None, 0, 1, 2])
def test_worker_keeps_dispatch_priority_and_stops_after_one_claim(pdf_kind, successful_index):
    order = ["text", "office", pdf_kind]
    successful = None if successful_index is None else order[successful_index]
    events = []
    instance = worker(events, pdf_kind=pdf_kind, successful=successful)
    assert asyncio.run(instance.process_ingest_once()) == (successful is not None)
    expected = order if successful_index is None else order[: successful_index + 1]
    assert events == [("run", name, "unit-worker") for name in expected]
    asyncio.run(instance.aclose())


@pytest.mark.parametrize("pdf_kind", ["pdf", "ocr"])
@pytest.mark.parametrize("failure", [None, ValueError, asyncio.CancelledError])
def test_worker_closes_remaining_consumers_and_engine_even_after_failure(pdf_kind, failure):
    events = []
    instance = worker(events, pdf_kind=pdf_kind, close_error=failure() if failure else None)
    instance.stop()
    order = ["pdf", "text", "office"] if pdf_kind == "pdf" else ["text", "office", "ocr"]
    assert events == [("stop", name) for name in order]
    events.clear()
    if failure:
        with pytest.raises(failure):
            asyncio.run(instance.aclose())
    else:
        asyncio.run(instance.aclose())
    assert events == [("close", name) for name in order] + [("dispose",)]


@pytest.mark.parametrize("failure", [RuntimeError, asyncio.CancelledError])
def test_runtime_close_failure_still_closes_consumers_before_engine(monkeypatch, failure):
    from agent_runtime import execution_api

    events = []
    instance = worker(events)
    instance._async_run_executor = object()  # Executor is never invoked in this unit test.

    async def close_runtime():
        events.append(("runtime-close",))
        raise failure()

    monkeypatch.setattr(execution_api, "close_execution_resources", close_runtime)
    with pytest.raises(failure):
        asyncio.run(instance.aclose())
    assert events == [
        ("runtime-close",),
        ("close", "pdf"),
        ("close", "text"),
        ("close", "office"),
        ("dispose",),
    ]


def test_worker_without_ingestion_consumers_keeps_false_and_closes_engine():
    events = []
    instance = JobWorker(
        "postgresql://unit-host/unused",
        str(TENANT),
        str(WORKSPACE),
        engine=SimpleNamespace(dispose=lambda: events.append(("dispose",))),
    )
    assert asyncio.run(instance.process_ingest_once()) is False
    instance.stop()
    asyncio.run(instance.aclose())
    assert events == [("dispose",)]
