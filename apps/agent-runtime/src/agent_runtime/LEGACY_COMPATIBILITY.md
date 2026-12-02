# Legacy helper compatibility

Production worker execution enters through `execution_api.py` and uses the durable
LangGraph executor, PostgreSQL checkpoints, model receipts and execution state owner.
Run timeline delivery uses `application/run_event_service.py` and the event repository.

These older teaching helpers are retained for compatibility, not used as production
implementations:

| Module | Known in-repository consumers |
|---|---|
| `application/state_graph.py` | `tests/recovery/test_resume_after_restart.py` (SQLite teaching fixture) and the explicit package export |
| `application/approval_manager.py` | Explicit package exports; in-memory helper, not trusted approval storage |
| `application/outbox_dispatcher.py` | Explicit package export; not the durable event repository |
| `knowledge/feast_store.py` | Explicit package export; in-memory lab feature store |
| `knowledge/delta_audit_ledger.py` | Explicit package export; local-file lab ledger |

The application and knowledge packages load those exports only on explicit access.
Existing direct imports and `from package import Name` remain compatible. No helper
is deleted: external consumers cannot be ruled out by a repository search.

`safety/ast_sandbox.py` is also an existing export. It is a static validation helper;
it does not authorize execution of arbitrary scripts or replace an approved sandbox.

Preserve the real `knowledge/embeddings.py`, `hybrid_retriever.py`, `qdrant_index.py`,
retrieval scope/authorization types and durable checkpoint implementations. Keeping
these modules does not claim that the Knowledge ingestion/answer workflow is wired.
Older module README snapshots may describe pre-Step-07 execution and should not be
used as evidence of the active worker path.
