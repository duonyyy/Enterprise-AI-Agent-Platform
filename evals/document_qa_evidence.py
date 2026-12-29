"""Export retained Document QA evidence and verify it against provider responses."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def export_evidence(source: Path, output: Path) -> None:
    dataset_bytes = (source / "dataset-used.json").read_bytes()
    rubric_bytes = (source / "rubric-used.md").read_bytes()
    dataset = json.loads(dataset_bytes)
    rows = {
        row["case_id"]: row for row in json.loads((source / "per-case.json").read_bytes())["cases"]
    }
    output.mkdir(parents=True, exist_ok=False)
    manifest = {
        "dataset_sha256": sha256(dataset_bytes),
        "rubric_sha256": sha256(rubric_bytes),
        "corpus_text_sha256": sha256(dataset["corpus"]["text"].encode()),
        "cases": [],
    }
    for index, case in enumerate(
        (c for c in dataset["cases"] if c["lane"] in {"browser", "generation"}), 1
    ):
        case_id = case["case_id"]
        response_path = source / f"provider-response-{index:02d}.json"
        response_bytes = response_path.read_bytes()
        answer = json.loads(response_bytes)["choices"][0]["message"]["content"]
        row = rows[case_id]
        if "answer" in row:
            assert answer == row["answer"], case_id
        envelope = row.get("dispatched_envelope")
        passages = envelope["untrusted_document_evidence"] if envelope else None
        if passages:
            assert [p["source"] for p in passages] == row["sources"], case_id
            for passage in passages:
                assert sha256(passage["text"].encode()) == passage["source"]["content_sha256"]
        packet = {
            "case_id": case_id,
            "question": case["question"],
            "answer_verbatim": answer,
            "required_facts": case["required_facts"],
            "forbidden_claims": case["forbidden_claims"],
            "expected_class": case["expected_class"],
            "expected_source_quotes": case["expected_sources"],
            "exact_dispatched_evidence": passages,
            "evidence_limitation": None
            if passages
            else "Retained browser case did not export the dispatched envelope or exact source list. "
            "The corpus below is reference material only; it must not be labelled actual dispatch evidence.",
            "reference_corpus": dataset["corpus"]["text"] if not passages else None,
            "source_descriptors_are_not_claim_level_citations": True,
        }
        content = json.dumps(packet, ensure_ascii=False, indent=2).encode()
        (output / f"{case_id}.json").write_bytes(content)
        manifest["cases"].append(
            {
                "case_id": case_id,
                "packet_sha256": sha256(content),
                "provider_output_sha256": sha256(response_bytes),
                "answer_sha256": sha256(answer.encode()),
                "exact_evidence_sha256": sha256(
                    json.dumps(passages, sort_keys=True, ensure_ascii=False).encode()
                )
                if passages
                else None,
            }
        )
    (output / "rubric.md").write_bytes(rubric_bytes)
    (output / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf8")
