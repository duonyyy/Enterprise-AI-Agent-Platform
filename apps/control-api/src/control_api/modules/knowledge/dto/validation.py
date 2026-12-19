"""Admission checks only; parsing/OCR and extraction belong to 08-C."""

import hashlib
import io
import json
import re
import unicodedata
import zipfile
from urllib.parse import urlsplit

from agent_contracts.knowledge import validate_knowledge
from control_api.modules.knowledge.models.contracts import KnowledgeError, Payload
from jsonschema import ValidationError
from pydantic import JsonValue

MIMES = {
    ".txt": ("text/plain",),
    ".md": ("text/markdown", "text/plain"),
    ".pdf": ("application/pdf",),
    ".docx": ("application/vnd.openxmlformats-officedocument.wordprocessingml.document",),
    ".pptx": ("application/vnd.openxmlformats-officedocument.presentationml.presentation",),
}
LIMITS = {".txt": 5242880, ".md": 5242880, ".pdf": 26214400, ".docx": 10485760, ".pptx": 26214400}


def canonical(value: JsonValue) -> bytes:
    # All identity fields are strings/integers; stable UTF-8 without float serialization.
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode("utf-8")


def validate(name: str, value: JsonValue) -> None:
    try:
        validate_knowledge(name, value)
    except ValidationError as exc:
        raise KnowledgeError("invalid_request", 422) from exc


def metadata_plan(metadata: Payload) -> Payload:
    validate("UploadMetadata", metadata)
    if len(canonical(metadata)) > 16384:
        raise KnowledgeError("invalid_request", 413)
    filename = str(metadata["filename"])
    if (
        filename != unicodedata.normalize("NFC", filename)
        or filename.strip() != filename
        or filename in (".", "..")
        or any(c in filename for c in "/\\:")
        or any(unicodedata.category(c).startswith("C") for c in filename)
        or len(filename.encode("utf-8")) > 512
    ):
        raise KnowledgeError("invalid_request", 422)
    extension = "." + filename.rsplit(".", 1)[-1].lower()
    if extension not in MIMES:
        raise KnowledgeError("unsupported_format", 415)
    if metadata["declared_mime"] not in MIMES[extension]:
        raise KnowledgeError("mime_mismatch", 415)
    if int(str(metadata["size_bytes"])) > LIMITS[extension]:
        raise KnowledgeError("parser_limit", 413)
    source = metadata.get("source_uri")
    if source is not None:
        parsed = urlsplit(str(source))
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
            or any(ord(c) < 33 for c in str(source))
        ):
            raise KnowledgeError("invalid_request", 422)
    leaves = ["pdf_text", "pdf_ocr"] if extension == ".pdf" else [extension[1:]]
    candidates: list[JsonValue] = [
        {
            "format": f,
            "package": (
                "python-pptx" if f == "pptx" else "stdlib" if f in ("txt", "md") else "docling"
            ),
            "version": ("1.0.2" if f == "pptx" else "utf8-v1" if f in ("txt", "md") else "2.155.0"),
        }
        for f in leaves
    ]
    plan: Payload = {
        "schema_version": "1.0",
        "plan_id": "pdf-router-v1" if extension == ".pdf" else extension[1:] + "-v1",
        "extension": extension,
        "declared_mime": metadata["declared_mime"],
        "leaf_formats": list(leaves),
        "max_bytes": LIMITS[extension],
        "resource_policy_revision": "knowledge-limits-v1",
        "parser_candidates": candidates,
        "embedding_model": "intfloat/multilingual-e5-small",
        "embedding_revision": "614241f622f53c4eeff9890bdc4f31cfecc418b3",
        "normalization_revision": "nfc-lf-v1",
        "chunker_revision": "e5-span-v1",
    }
    validate("AdmissionPlan", plan)
    return plan


def inspect_bytes(data: bytes, metadata: Payload) -> str:
    if (
        len(data) != metadata["size_bytes"]
        or hashlib.sha256(data).hexdigest() != metadata["checksum_sha256"]
    ):
        raise KnowledgeError("checksum_mismatch", 422)
    if not data:
        raise KnowledgeError("empty_document", 422)
    extension = "." + str(metadata["filename"]).rsplit(".", 1)[-1].lower()
    if extension in (".txt", ".md"):
        try:
            text = data.decode("utf-8-sig", errors="strict")
        except UnicodeDecodeError as exc:
            raise KnowledgeError("invalid_encoding", 422) from exc
        if "\x00" in text or any(ord(c) < 32 and c not in "\r\n\t\f" for c in text):
            raise KnowledgeError("invalid_encoding", 422)
        if not text.strip():
            raise KnowledgeError("empty_document", 422)
        if data.startswith((b"%PDF-", b"PK\x03\x04", b"MZ", b"\x7fELF")):
            raise KnowledgeError("mime_mismatch", 415)
    elif extension == ".pdf":
        if not data.startswith(b"%PDF-"):
            raise KnowledgeError("mime_mismatch", 415)
        # Container header admission, not extraction or whole-file qualification.
        if b"%%EOF" not in data[-2048:]:
            raise KnowledgeError("corrupt_document", 422)
    else:
        if not data.startswith(b"PK\x03\x04"):
            raise KnowledgeError("mime_mismatch", 415)
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                entries = archive.infolist()
                if len(entries) > 5000 or sum(e.file_size for e in entries) > 104857600:
                    raise KnowledgeError("parser_limit", 413)
                names = set()
                for entry in entries:
                    name = entry.filename
                    if (
                        name in names
                        or name.startswith("/")
                        or "\\" in name
                        or ":" in name
                        or ".." in name.split("/")
                        or entry.flag_bits & 1
                        or (entry.external_attr >> 16) & 0o170000 == 0o120000
                        or entry.file_size > 100 * max(1, entry.compress_size)
                    ):
                        raise KnowledgeError("unsupported_content", 422)
                    names.add(name)
                main = "word/document.xml" if extension == ".docx" else "ppt/presentation.xml"
                if not {"[Content_Types].xml", "_rels/.rels", main}.issubset(names):
                    raise KnowledgeError("mime_mismatch", 415)
                if any(
                    "vbaproject" in n.lower()
                    or "/embeddings/" in n.lower()
                    or n.lower().endswith(".exe")
                    for n in names
                ):
                    raise KnowledgeError("unsupported_content", 422)
        except (zipfile.BadZipFile, ValueError, OSError) as exc:
            raise KnowledgeError("corrupt_document", 422) from exc
    return str(metadata["declared_mime"])


def idempotency_key(value: str | None) -> str:
    if value is None or not re.fullmatch(r"[A-Za-z0-9_-]{16,128}", value, re.ASCII):
        raise KnowledgeError("invalid_request", 400)
    return value


def revision(value: str | None) -> int:
    if value is None:
        raise KnowledgeError("revision_required", 428)
    if not re.fullmatch(r'"r[1-9][0-9]{0,18}"', value) or int(value[2:-1]) > 9223372036854775807:
        raise KnowledgeError("invalid_request", 400)
    return int(value[2:-1])
