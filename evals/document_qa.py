"""Small 09-C file-based dataset checks; no evaluation service or judge."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DATASET = ROOT / "evals/datasets/document_qa.v1.json"
RUBRIC = ROOT / "evals/rubrics/document_qa.v1.md"


def load_dataset():
    data = json.loads(DATASET.read_text(encoding="utf8"))
    ids = set()
    for case in data["cases"]:
        if case["case_id"] in ids:
            raise ValueError("Duplicate case")
        ids.add(case["case_id"])
        if case["fixture"] != data["corpus"]["id"]:
            raise ValueError("Unresolved fixture")
        for source in case["expected_sources"]:
            if source["quote"] not in data["corpus"]["text"]:
                raise ValueError("Gold quote absent from authored corpus")
        if not case["question"].strip() or case["split"] not in {"development", "final"}:
            raise ValueError("Invalid question or split")
    return data


def identity():
    return {
        "dataset_sha256": hashlib.sha256(DATASET.read_bytes()).hexdigest(),
        "rubric_sha256": hashlib.sha256(RUBRIC.read_bytes()).hexdigest(),
        "corpus_text_sha256": hashlib.sha256(
            load_dataset()["corpus"]["text"].encode("utf8")
        ).hexdigest(),
    }


def retrieval_metrics(expected, actual):
    if not expected:
        return {"status": "NOT_EVALUATED", "reason": "no positive source labels"}
    found = set(expected) & set(actual)
    return {
        "status": "PASS" if found == set(expected) else "FAIL",
        "expected_chunks": len(set(expected)),
        "retrieved_chunks": len(set(actual)),
        "relevant_retrieved_chunks": len(found),
        "recall_at_5": len(found) / len(set(expected)),
        "precision_at_5": len(found) / len(set(actual)) if actual else 0.0,
    }
