"""Create an ungraded reviewer packet from retained synthetic outputs, without model calls."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RETAINED = ROOT / "artifacts/evidence/step09c-20261226/live"
OUTPUT = ROOT / "artifacts/evidence/step09c-ui-review-20261226/reviewer-packet"
DIMENSIONS = (
    "required_facts",
    "contradiction",
    "unsupported_claims",
    "question_relevance",
    "ambiguity_or_abstention",
    "source_identity",
)


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def prepare(source: Path = RETAINED, output: Path = OUTPUT) -> None:
    dataset_bytes = (source / "dataset-used.json").read_bytes()
    rubric_bytes = (source / "rubric-used.md").read_bytes()
    dataset = json.loads(dataset_bytes)
    rows = {
        row["case_id"]: row for row in json.loads((source / "per-case.json").read_bytes())["cases"]
    }
    output.mkdir(parents=True, exist_ok=False)
    forms = []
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
        forms.append(
            {
                "case_id": case_id,
                "reviewer_identity": None,
                "reviewer_role": None,
                "reviewer_type": None,
                "reviewed_at_utc": None,
                "rubric_version": "document-qa-rubric-v1",
                "evidence_reference": f"{case_id}.json",
                "packet_sha256": sha256(content),
                "dimensions": {
                    name: {"verdict": "NOT_EVALUATED", "reason": None, "passage_references": []}
                    for name in DIMENSIONS
                },
                "claim_checks": [],
                "verdict": "NOT_EVALUATED",
                "reason": None,
            }
        )
    (output / "rubric.md").write_bytes(rubric_bytes)
    (output / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf8")
    (output / "verdicts.json").write_text(json.dumps(forms, indent=2), encoding="utf8")
    (output / "README.md").write_text(
        "# Independent review packet\n\nRead rubric.md, then each case JSON. Record each factual claim, "
        "its supporting/contradicting passage and locator, six dimension verdicts and reasons in verdicts.json. "
        "Allowed verdicts: PASS / FAIL / NEEDS_REVIEW / NOT_EVALUATED. Identify yourself, role, "
        "human or AI, and UTC review time. Do not inspect the implementation agent's preliminary grading "
        "until your first verdicts have been recorded and frozen by hash. Then record disagreements and "
        "adjudication separately outside this directory. No reviewer or approval has been supplied.\n\n"
        "QA01 lacks retained exact dispatch evidence and source descriptors; mark affected dimensions "
        "NOT_EVALUATED. Do not infer them from the corpus or other runs. Ten other cases contain exact "
        "dispatched passages and locators. This is grading blinded to preliminary scores; these known "
        "synthetic cases are not an unseen holdout. Source lists do not prove claim-level coverage.\n",
        encoding="utf8",
    )


if __name__ == "__main__":
    prepare()
