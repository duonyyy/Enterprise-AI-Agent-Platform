"""Missing/consumed authority must fail before any outbound generation or counting."""

import hashlib
import json

import pytest

from tests.helpers.live_gemini_acceptance import LiveGeminiProvider
from tests.helpers.step09c_ui_authority import AUTHORITY_DIRECTORY, AUTHORITY_ID, load_approval


def approval_files(root):
    directory = root / AUTHORITY_DIRECTORY
    directory.mkdir(parents=True)
    request = b'{"synthetic_test_request":true}'
    (directory / "authority-request.json").write_bytes(request)
    approval = {
        "status": "APPROVED",
        "authority_id": AUTHORITY_ID,
        "request_sha256": hashlib.sha256(request).hexdigest(),
        "approved_by": "synthetic test identity",
        "approved_at_utc": "2026-12-27T00:00:00Z",
    }
    path = directory / f"{AUTHORITY_ID}.approval.json"
    path.write_text(json.dumps(approval))
    return directory, path, approval


def test_missing_approval_is_blocked(tmp_path):
    with pytest.raises(RuntimeError, match="approval has not been supplied"):
        load_approval(tmp_path)


@pytest.mark.parametrize(
    "field,value",
    [
        ("authority_id", "20261226-12calls-0.10usd"),
        ("request_sha256", "0" * 64),
        ("approved_by", None),
        ("status", "PENDING"),
    ],
)
def test_wrong_authority_or_reviewed_scope_is_blocked(tmp_path, field, value):
    _, path, approval = approval_files(tmp_path)
    approval[field] = value
    path.write_text(json.dumps(approval))
    with pytest.raises(RuntimeError, match="missing/mismatched"):
        load_approval(tmp_path)


def test_consumed_authority_is_independent_of_evidence_directory(tmp_path):
    directory, _, _ = approval_files(tmp_path)
    approval, marker = load_approval(tmp_path)
    assert approval["authority_id"] == AUTHORITY_ID
    marker.write_text('{"started":true}')
    (directory / "different-evidence-directory").mkdir()
    with pytest.raises(RuntimeError, match="already started"):
        load_approval(tmp_path)


def test_explicit_consumed_journal_does_not_fall_back_to_legacy_permission(tmp_path, monkeypatch):
    for key, value in {
        "RUN_LIVE_MODEL_TESTS": "1",
        "MODEL_LIVE_PROVIDER": "gemini",
        "MODEL_LIVE_MODEL": "gemini-3.5-flash-lite",
        "MODEL_LIVE_BASE_URL": "https://generativelanguage.googleapis.com/v1beta/openai",
        "MODEL_LIVE_MAX_CALLS": "1",
        "MODEL_LIVE_MAX_USD": "0.02",
        "MODEL_LIVE_API_KEY": "synthetic-test-placeholder",
    }.items():
        monkeypatch.setenv(key, value)
    legacy = tmp_path / "legacy.json"
    explicit = tmp_path / "new-generation-consumed.json"
    explicit.write_text('{"consumed":true}')
    monkeypatch.setenv("STEP09A_LIVE_CALL_JOURNAL", str(legacy))
    with pytest.raises(RuntimeError, match="already consumed"):
        LiveGeminiProvider(tmp_path / "evidence", journal=explicit)
    assert not legacy.exists()
    assert explicit.read_text() == '{"consumed":true}'
