"""Behavior of the public legacy citation helper, without a simulated run lifecycle."""

import pytest
from agent_runtime.knowledge.citation_verifier import CitationVerifier, InvalidCitationError


def test_citation_ids_must_belong_to_supplied_evidence() -> None:
    verifier = CitationVerifier()
    evidence = [{"chunk_id": "chunk-policy-01", "content": "Synthetic policy."}]

    assert verifier.verify_citations("Policy [chunk-policy-01].", evidence) == {"chunk-policy-01"}
    with pytest.raises(InvalidCitationError, match="unverified citation"):
        verifier.verify_citations("Policy [chunk-other-01].", evidence)
