"""A new finite authority, fixed outside rehearsal directories. No outbound I/O here."""

import hashlib
import json
from pathlib import Path

AUTHORITY_ID = "09c-ui-20261227-01"
AUTHORITY_DIRECTORY = "artifacts/evidence/step09c-ui-review-20261226/provider-permission"


def load_approval(root: Path) -> tuple[dict[str, object], Path]:
    directory = root / AUTHORITY_DIRECTORY
    request = directory / "authority-request.json"
    approval = directory / f"{AUTHORITY_ID}.approval.json"
    if not approval.is_file():
        raise RuntimeError("BLOCKED: new explicit paid-call approval has not been supplied")
    data = json.loads(approval.read_bytes())
    expected = hashlib.sha256(request.read_bytes()).hexdigest()
    if (
        data.get("status") != "APPROVED"
        or data.get("authority_id") != AUTHORITY_ID
        or data.get("request_sha256") != expected
        or not isinstance(data.get("approved_by"), str)
        or not data["approved_by"].strip()
        or not isinstance(data.get("approved_at_utc"), str)
        or not data["approved_at_utc"].strip()
    ):
        raise RuntimeError("BLOCKED: approval identity or reviewed scope is missing/mismatched")
    marker = directory / f"{AUTHORITY_ID}.started.json"
    if marker.exists():
        raise RuntimeError("BLOCKED: new authority already started; no resume or directory bypass")
    return data, marker
