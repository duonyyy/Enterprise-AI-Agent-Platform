# Document QA checks

`datasets/document_qa.v1.json` contains a small synthetic corpus and authored
source/fact labels. `rubrics/document_qa.v1.md` separates retrieval, evidence
identity, answer review, authorization and recovery. `golden_tasks.v1.jsonl`
remains a historical sample; it is not this QA dataset.

Run the offline Document QA checks from the repository root.

```powershell
.venv/Scripts/python.exe -B scripts/run_quick_tests.py -k document_qa
```

These tests check dataset labels, retrieval metrics and evidence integrity
with live generation disabled. They do not exercise browser or worker recovery.
Passing them does not establish the quality of generated answers.

Keep historical evidence under `artifacts/evidence/step09c-20261226/` intact.
Preserve the batch and per-generation markers. Previous spending authorization
cannot be reused.
