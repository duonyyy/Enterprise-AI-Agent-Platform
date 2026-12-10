"""Bounded strict two-part multipart intake, without framework eager disk spooling."""

import json
import re
from email import policy
from email.parser import BytesHeaderParser

from control_api.modules.knowledge.models.contracts import KnowledgeError, Payload


def parse_upload(content_type: str, body: bytes) -> tuple[Payload, bytes]:
    header = BytesHeaderParser(policy=policy.default).parsebytes(
        ("Content-Type: " + content_type + "\r\n\r\n").encode("ascii", "strict")
    )
    boundary = header.get_boundary()
    if (
        header.get_content_type() != "multipart/form-data"
        or not boundary
        or not re.fullmatch(r"[A-Za-z0-9\x27()+_,./:=?-]{1,70}", boundary)
    ):
        raise KnowledgeError("invalid_request", 400)
    delimiter = b"--" + boundary.encode("ascii")
    if not body.startswith(delimiter + b"\r\n") or not body.endswith(delimiter + b"--\r\n"):
        raise KnowledgeError("invalid_request", 400)
    parts = body[len(delimiter) + 2 : -len(delimiter) - 6].split(b"\r\n" + delimiter + b"\r\n")
    if len(parts) != 2:
        raise KnowledgeError("invalid_request", 422)
    values: dict[str, bytes] = {}
    for part in parts:
        raw_headers, sep, payload = part.partition(b"\r\n\r\n")
        if not sep or len(raw_headers) > 2048:
            raise KnowledgeError("invalid_request", 422)
        headers = BytesHeaderParser(policy=policy.default).parsebytes(raw_headers + b"\r\n\r\n")
        name = headers.get_param("name", header="content-disposition")
        if (
            headers.defects
            or headers.get_content_disposition() != "form-data"
            or name not in ("metadata", "file")
            or name in values
            or len(headers.get_all("content-disposition", [])) != 1
            or headers.get("content-transfer-encoding") is not None
        ):
            raise KnowledgeError("invalid_request", 422)
        if name == "metadata" and (
            len(payload) > 16384 or headers.get_content_type() != "application/json"
        ):
            raise KnowledgeError("invalid_request", 422)
        values[str(name)] = payload
    try:
        metadata = json.loads(values["metadata"].decode("utf-8"), object_pairs_hook=_unique_pairs)
        if not isinstance(metadata, dict):
            raise TypeError("metadata")
        return metadata, values["file"]
    except (ValueError, TypeError, KeyError, UnicodeDecodeError) as exc:
        raise KnowledgeError("invalid_request", 422) from exc


def _unique_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result
