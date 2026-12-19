"""Optional local tokenizer/grapheme adapters. Never load weights or use network."""

from __future__ import annotations

import hashlib
from collections.abc import Iterator
from importlib.metadata import version
from pathlib import Path
from tempfile import TemporaryDirectory

from platform_common.e5_identity import EMBEDDING_REVISION

from .text_core import TextPreparationError

# File from the existing pinned E5 revision, not a newly selected model.
E5_TOKENIZER_SHA256 = "0b44a9d7b51c3c62626640cda0e2c2f70fdacdc25bbbd68038369d14ebdf4c39"
E5_TOKENIZER_BYTES = 17_082_730
TOKENIZER_ASSETS = {
    "tokenizer.json": (E5_TOKENIZER_BYTES, E5_TOKENIZER_SHA256),
    "tokenizer_config.json": (
        443,
        "a1d6bc8734a6f635dc158508bef000f8e2e5a759c7d92f984b2c86e5ff53425b",
    ),
    "special_tokens_map.json": (
        167,
        "d05497f1da52c5e09554c0cd874037a083e1dc1b9cfd48034d1c717f1afc07a7",
    ),
}


class LocalE5Tokenizer:
    def __init__(self, snapshot: Path, *, immutable_snapshot: bool = False) -> None:
        if snapshot.name != EMBEDDING_REVISION:
            raise TextPreparationError("tokenizer_revision_mismatch")
        verified: dict[str, bytes] = {}
        for name, (size, digest) in TOKENIZER_ASSETS.items():
            try:
                with (snapshot / name).open("rb") as stream:
                    data = stream.read(size + 1)
            except OSError:
                raise TextPreparationError("tokenizer_assets_unavailable") from None
            if len(data) != size or hashlib.sha256(data).hexdigest() != digest:
                raise TextPreparationError("tokenizer_asset_mismatch")
            verified[name] = data
        try:
            from transformers import AutoTokenizer
        except ImportError:
            raise TextPreparationError("tokenizer_dependency_unavailable") from None
        if version("tokenizers") != "0.22.2" or version("transformers") != "5.10.2":
            raise TextPreparationError("tokenizer_dependency_mismatch")
        # Runtime uses Transformers: raw tokenizer.json counts whitespace
        # differently. Only verified copies are loaded, avoiding path TOCTOU.
        try:
            if immutable_snapshot:
                # Only the fixed runner opts in: assets are inside its pinned
                # read-only image/rootfs, with no mounts or writable ancestor.
                # Host callers retain verified private copies against TOCTOU.
                tokenizer = AutoTokenizer.from_pretrained(
                    str(snapshot), local_files_only=True, trust_remote_code=False
                )
            else:
                with TemporaryDirectory(prefix="eap-e5-tokenizer-") as directory:
                    for name, data in verified.items():
                        (Path(directory) / name).write_bytes(data)
                    tokenizer = AutoTokenizer.from_pretrained(
                        directory, local_files_only=True, trust_remote_code=False
                    )
            self._tokenizer = tokenizer.backend_tokenizer
        except (OSError, RuntimeError, ValueError):
            raise TextPreparationError("tokenizer_load_failed") from None
        self._tokenizer.no_truncation()
        self._tokenizer.no_padding()

    def count(self, text: str, *, special_tokens: bool) -> int:
        try:
            return len(self._tokenizer.encode(text, add_special_tokens=special_tokens).ids)
        except (ValueError, UnicodeError):
            raise TextPreparationError("tokenizer_input_invalid") from None


class UnicodeGraphemes:
    def __init__(self) -> None:
        try:
            import regex
        except ImportError:
            raise TextPreparationError("grapheme_dependency_unavailable") from None
        if version("regex") != "2026.9.29":
            raise TextPreparationError("grapheme_dependency_mismatch")
        self._pattern = regex.compile(r"\X", regex.VERSION1)

    def ends(self, text: str, start: int, end: int) -> Iterator[int]:
        for match in self._pattern.finditer(text, pos=start, endpos=end):
            yield match.end()
