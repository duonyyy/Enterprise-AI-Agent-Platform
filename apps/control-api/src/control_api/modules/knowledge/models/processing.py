"""Trusted composition for the approved v2 admission path; never request configuration."""

from dataclasses import dataclass

from agent_contracts.knowledge_intake import canonical_intake
from agent_contracts.knowledge_processing import parse_processing
from platform_common.ingest_authority import IngestGrantCipher, SessionAuthorityPort


@dataclass(frozen=True, slots=True)
class ProcessingAdmission:
    # Canonical exact qualified profile, provisioned by the execution-host owner.
    # This class validates shape, not image/security qualification or permission to deploy.
    profile_bytes: bytes
    key_id: str
    cipher: IngestGrantCipher
    sessions: SessionAuthorityPort
    extensions: tuple[str, ...] = (".txt", ".md")

    @property
    def is_pdf_ocr(self) -> bool:
        return (
            self.extensions == (".pdf",)
            and parse_processing("ProfilePin", self.profile_bytes, limit_bytes=65536)["ocr"]
            is not None
        )

    def __post_init__(self) -> None:
        profile = parse_processing("ProfilePin", self.profile_bytes, limit_bytes=65536)
        if canonical_intake(profile) != self.profile_bytes:
            raise ValueError("ingest_profile_not_canonical")
        if not 1 <= len(self.key_id) <= 128:
            raise ValueError("ingest_key_reference_invalid")
        if (
            not self.extensions
            or len(set(self.extensions)) != len(self.extensions)
            or any(
                extension not in (".txt", ".md", ".pdf", ".docx", ".pptx")
                for extension in self.extensions
            )
        ):
            raise ValueError("ingest_format_invalid")
        if ".pdf" in self.extensions and (
            self.extensions != (".pdf",)
            or profile["parser_id"] not in ("docling-pdfium-text", "docling-pdfium-ocr")
            or profile["parser_version"] != "2.155.0"
            or (profile["parser_id"] == "docling-pdfium-text") != (profile["ocr"] is None)
        ):
            raise ValueError("ingest_pdf_profile_invalid")
        if any(e in (".docx", ".pptx") for e in self.extensions) and (
            self.extensions != (".docx", ".pptx")
            or profile["parser_id"] != "fixed-ooxml"
            or profile["parser_version"] != "1.0"
            or profile["ocr"] is not None
        ):
            raise ValueError("ingest_office_profile_invalid")
