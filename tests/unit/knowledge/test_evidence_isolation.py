"""Isolate evidence writes from qualified knowledge-processing inputs."""

import pytest

from tests.fixtures.step08c6.evidence import QUALIFIED, evidence_directory


def test_c6_default_outputs_are_unique_and_qualified_inputs_are_read_only(monkeypatch):
    monkeypatch.delenv("C6_EVIDENCE_DIR", raising=False)
    first, second = evidence_directory(), evidence_directory()
    assert first != second and not first.is_relative_to(QUALIFIED)
    assert first.joinpath("gold").is_dir() and second.joinpath("gold").is_dir()


def test_c6_explicit_output_writes_only_to_selected_directory(tmp_path, monkeypatch):
    monkeypatch.setenv("C6_EVIDENCE_DIR", str(tmp_path))
    output = evidence_directory()
    output.joinpath("result.json").write_text('{"synthetic":true}')
    assert output == tmp_path.resolve()
    assert tmp_path.joinpath("result.json").read_text() == '{"synthetic":true}'


@pytest.mark.parametrize("suffix", ["", "gold", "nested/results"])
def test_c6_rejects_output_in_historical_qualification(suffix, monkeypatch):
    monkeypatch.setenv("C6_EVIDENCE_DIR", str(QUALIFIED / suffix))
    with pytest.raises(ValueError, match="c6_evidence_would_overwrite_qualified_inputs"):
        evidence_directory()
