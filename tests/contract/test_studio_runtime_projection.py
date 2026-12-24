"""The committed Studio DTO projection must follow the canonical Runtime contract."""

from scripts.generate_runtime_client import TARGET, generate


def test_studio_runtime_dtos_match_openapi():
    assert TARGET.read_text(encoding="utf-8") == generate()
