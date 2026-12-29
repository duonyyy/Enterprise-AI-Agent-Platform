"""Evidence exports preserve actual answers and exclude preliminary scores."""

import hashlib
import json

import pytest

from evals.document_qa_evidence import export_evidence


def fixture_outputs(directory):
    directory.mkdir()
    text = "Synthetic passage."
    source = {
        "content_sha256": hashlib.sha256(text.encode()).hexdigest(),
        "chunk_id": "synthetic-chunk",
        "locators": [{"start": 0, "end": len(text)}],
    }
    case = {
        "case_id": "QA02",
        "question": "What is supplied?",
        "lane": "generation",
        "required_facts": ["Synthetic passage"],
        "forbidden_claims": [],
        "expected_class": "answer",
        "expected_sources": [],
    }
    dataset = {"corpus": {"text": text}, "cases": [case]}
    row = {
        "case_id": "QA02",
        "answer": "A synthetic passage.",
        "sources": [source],
        "status": "PASS",
        "reason": "DO_NOT_EXPORT_PRELIMINARY_REASON",
        "dispatched_envelope": {"untrusted_document_evidence": [{"source": source, "text": text}]},
    }
    (directory / "dataset-used.json").write_text(json.dumps(dataset))
    (directory / "rubric-used.md").write_text("Rubric v1.0")
    (directory / "per-case.json").write_text(json.dumps({"cases": [row]}))
    (directory / "provider-response-01.json").write_text(
        json.dumps({"choices": [{"message": {"content": row["answer"]}}]})
    )


def test_packet_contains_verbatim_answer_exact_passages_and_manifest(tmp_path):
    source = tmp_path / "retained"
    output = tmp_path / "packet"
    fixture_outputs(source)
    export_evidence(source, output)
    packet = json.loads((output / "QA02.json").read_bytes())
    assert packet["answer_verbatim"] == "A synthetic passage."
    assert packet["exact_dispatched_evidence"][0]["text"] == "Synthetic passage."
    assert packet["exact_dispatched_evidence"][0]["source"]["locators"] == [{"start": 0, "end": 18}]
    assert "DO_NOT_EXPORT_PRELIMINARY_REASON" not in (output / "QA02.json").read_text()
    assert {path.name for path in output.iterdir()} == {"QA02.json", "rubric.md", "manifest.json"}
    case = json.loads((output / "manifest.json").read_bytes())["cases"][0]
    assert case["case_id"] == "QA02"
    assert case["packet_sha256"] == hashlib.sha256((output / "QA02.json").read_bytes()).hexdigest()
    with pytest.raises(FileExistsError):
        export_evidence(source, output)


def test_packet_rejects_answer_substitution_and_corrupted_passage(tmp_path):
    source = tmp_path / "retained"
    fixture_outputs(source)
    row_path = source / "per-case.json"
    rows = json.loads(row_path.read_bytes())
    rows["cases"][0]["answer"] = "A better looking replacement."
    row_path.write_text(json.dumps(rows))
    with pytest.raises(AssertionError, match="QA02"):
        export_evidence(source, tmp_path / "substituted")
    rows["cases"][0]["answer"] = "A synthetic passage."
    rows["cases"][0]["dispatched_envelope"]["untrusted_document_evidence"][0]["text"] = "Changed"
    row_path.write_text(json.dumps(rows))
    with pytest.raises(AssertionError):
        export_evidence(source, tmp_path / "corrupted")


def test_missing_browser_dispatch_is_explicit_and_never_reconstructed(tmp_path):
    source = tmp_path / "retained"
    fixture_outputs(source)
    rows = json.loads((source / "per-case.json").read_bytes())
    del rows["cases"][0]["dispatched_envelope"]
    (source / "per-case.json").write_text(json.dumps(rows))
    export_evidence(source, tmp_path / "packet")
    packet = json.loads((tmp_path / "packet/QA02.json").read_bytes())
    assert packet["exact_dispatched_evidence"] is None
    assert packet["reference_corpus"] == "Synthetic passage."
    assert "must not be labelled actual dispatch evidence" in packet["evidence_limitation"]
