"""Validation of processing profiles at worker consumer boundaries."""

import copy
import json

import pytest
from agent_contracts.knowledge_intake import canonical_intake
from agent_contracts.knowledge_processing import ProcessingContractError
from jobs_worker.knowledge import processing_profile

from tests.fixtures.knowledge_processing_profile import (
    PROCESSING_CASES,
    make_ocr_pin,
    make_processing_profile,
)


@pytest.mark.parametrize("case", PROCESSING_CASES, ids=lambda c: c[0])
def test_existing_canonical_format_profiles_still_construct(case):
    name, _profile, _storage, create = make_processing_profile(case)
    observed = create()
    assert (
        observed.extensions
        == {
            "text": (".txt", ".md"),
            "office": (".docx", ".pptx"),
            "pdf": (".pdf",),
            "ocr": (".pdf",),
        }[name]
    )


@pytest.mark.parametrize("case", PROCESSING_CASES, ids=lambda c: c[0])
@pytest.mark.parametrize(
    "fault",
    [
        "parser_id",
        "parser_version",
        "parser_config_sha256",
        "image_sha256",
        "unicode_data_version",
        "tokenizer_assets",
        "tokenizer_sha256",
        "chunker_revision",
        "chunker_config_sha256",
        "ocr",
        "profile_hash",
        "canonical",
    ],
)
def test_schema_valid_but_unbound_profile_is_rejected_by_every_consumer(case, fault):
    name, profile, _storage, create = make_processing_profile(case)
    if fault == "tokenizer_assets":
        profile[fault]["tokenizer.json"] = "b" * 64
    elif fault == "ocr":
        profile[fault] = None if name == "ocr" else make_ocr_pin()
    elif fault not in ("profile_hash", "canonical"):
        profile[fault] = "b" * 64 if fault.endswith("sha256") else "different-runtime"
    raw = json.dumps(profile).encode() if fault == "canonical" else canonical_intake(profile)
    with pytest.raises(ValueError, match=f"^{name}_profile_runtime_mismatch$"):
        create(raw, wrong_hash=fault == "profile_hash")


@pytest.mark.parametrize("case", PROCESSING_CASES, ids=lambda c: c[0])
def test_bad_profile_short_circuits_runtime_dependency_inspection(case, monkeypatch):
    name, profile, _storage, create = make_processing_profile(case)

    def unavailable(_package):
        raise LookupError("unit metadata port unavailable")

    monkeypatch.setattr(processing_profile, "version", unavailable)
    original = copy.deepcopy(profile)
    profile["image_sha256"] = "b" * 64
    with pytest.raises(ValueError, match=f"^{name}_profile_runtime_mismatch$"):
        create()
    profile.update(original)
    with pytest.raises(LookupError, match="metadata port unavailable"):
        create()


@pytest.mark.parametrize("case", PROCESSING_CASES, ids=lambda c: c[0])
def test_existing_owner_vs_schema_rejection_order_is_preserved(case):
    name, _profile, storage, create = make_processing_profile(case)
    storage.text_preparation = storage.office_preparation = storage.pdf = (
        storage.pdf_ocr_preparation
    ) = None
    if name == "ocr":
        with pytest.raises(ProcessingContractError):
            create(b"{}")
    else:
        with pytest.raises(ValueError, match=f"^{name}_processing_owner_mismatch$"):
            create(b"{}")


@pytest.mark.parametrize("case", PROCESSING_CASES, ids=lambda c: c[0])
def test_existing_heartbeat_vs_profile_rejection_order_is_preserved(case):
    name, profile, _storage, create = make_processing_profile(case)
    profile["parser_id"] = "wrong-runtime"
    reason = "pdf_heartbeat_invalid" if name == "pdf" else f"{name}_profile_runtime_mismatch"
    with pytest.raises(ValueError, match=f"^{reason}$"):
        create(heartbeat=0)
