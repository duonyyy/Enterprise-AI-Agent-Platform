"""One owned RAG crash barrier: durable END/receipt, before final activation."""

import asyncio
import json
import os
from pathlib import Path

from agent_runtime.application.execution.result_finalizer import ResultFinalizer
from jobs_worker.main import main

original = ResultFinalizer.finalize


def write_marker(state):
    path = Path(os.environ["STEP09C_CRASH_MARKER"])
    pending = path.with_suffix(".pending")
    with pending.open("x", encoding="utf8") as stream:
        json.dump(
            {
                "pid": os.getpid(),
                "run_id": state["run_id"],
                "graph_revision": state["graph_revision"],
                "sources": [item["source"] for item in state["knowledge_context"]["items"]],
            },
            stream,
        )
        stream.flush()
        os.fsync(stream.fileno())
    pending.rename(path)


async def barrier(self, command, state, principal, saver):
    if state["run_id"] != os.environ["STEP09C_CRASH_RUN"]:
        raise RuntimeError("Owned crash target mismatch")
    assert state["knowledge_context"] and state["graph_revision"] == "document_qa_v1"
    await asyncio.to_thread(write_marker, state)
    await asyncio.Event().wait()
    return await original(self, command, state, principal, saver)


if __name__ == "__main__":
    ResultFinalizer.finalize = barrier
    main()
