# Document QA checks

`datasets/document_qa.v1.json` contains a small synthetic corpus and authored
source/fact labels. `rubrics/document_qa.v1.md` separates retrieval, evidence
identity, answer review, authorization and recovery. `golden_tasks.v1.jsonl`
remains a historical sample; it is not this QA dataset.

Use the existing workspace environment and provisioned offline E5 snapshot:

```powershell
.venv/Scripts/python.exe scripts/acceptance/document_qa_evaluation.py
.venv/Scripts/python.exe scripts/acceptance/document_qa_evaluation.py --execute
.venv/Scripts/python.exe scripts/acceptance/document_qa_evaluation.py --execute --recovery
.venv/Scripts/python.exe scripts/acceptance/document_qa_evaluation.py --execute --recovery --recovery-case deleted_source_end
```

The first command only checks local inputs. The second runs real owned
PostgreSQL/Redis/MinIO/E5/Qdrant and Chromium with controlled HTTP generation.
The third kills only the marked fixture worker at durable RAG END, then checks
receipt reuse, cancellation and deleted-source reauthorization after recovery.
The optional focused command reruns one failure window and writes a separate
evidence directory. Keep earlier failed results; do not rename them to PASS.
No application database or existing service is used. Run these browser lanes
sequentially; stop Next dev before a Studio build.

Live `--execute --live` is a separately authorized manual lane, disabled in CI
by default. The dated batch permission is limited to 12 generations/0.10 USD
tariff and 2,048 output tokens per call, including failed dispatched calls.
The durable batch and per-generation markers prevent an automatic rerun. Do
not remove markers, reset budgets, retry failed answers or reuse development
authority. A fresh authorization needs a reviewed new journal/configuration.
The ledger is not an exact provider invoice cap.

Evidence is local under `artifacts/evidence/step09c-20261226/`. Free-form answer
quality starts as NEEDS_REVIEW, never PASS from keyword matching. Agent claim
review is preliminary. Final cases are known to the author and are not an
independently blind holdout. Operational cases require their own executed JUnit
evidence. Full Acceptance does not automatically execute this opt-in lane.
