"""Host runtime checks shared by the four qualified format consumers.

This checks an existing immutable profile; it never creates, updates or qualifies
one. Keep the schema/canonical/hash checks before inspecting runtime dependencies.
"""

import unicodedata
from importlib.metadata import version

from agent_contracts.knowledge_intake import canonical_intake
from agent_contracts.knowledge_processing import parse_processing
from pydantic import JsonValue

from .processing_artifacts import digest
from .text_adapters import TOKENIZER_ASSETS


def profile_matches_runtime(
    profile_bytes: bytes,
    *,
    profile_sha256: str,
    image_id: str,
    parser_id: str,
    parser_version: str,
    config_sha256: str,
    ocr: dict[str, JsonValue] | None = None,
) -> bool:
    profile = parse_processing("ProfilePin", profile_bytes, limit_bytes=65536)
    return not (
        canonical_intake(profile) != profile_bytes
        or digest(profile_bytes) != profile_sha256
        or profile["image_sha256"] != image_id.removeprefix("sha256:")
        or profile["parser_id"] != parser_id
        or profile["parser_version"] != parser_version
        or profile["parser_config_sha256"] != config_sha256
        or profile["ocr"] != ocr
        or profile["unicode_data_version"] != unicodedata.unidata_version
        or profile["tokenizer_assets"] != {k: v[1] for k, v in TOKENIZER_ASSETS.items()}
        or profile["tokenizer_sha256"] != TOKENIZER_ASSETS["tokenizer.json"][1]
        or profile["chunker_revision"] != "c2-structure-grapheme-v1"
        or profile["chunker_config_sha256"]
        != digest(canonical_intake({"target": 384, "overlap": 48}))
        or profile["dependencies"]
        != {k: version(k) for k in ("markdown-it-py", "regex", "tokenizers", "transformers")}
    )
