"""The committed Studio DTO projection must follow the canonical Runtime contract."""

from scripts.generate_runtime_client import EVENT_TARGET, TARGET, generate, generate_event


def test_studio_runtime_dtos_match_openapi():
    assert TARGET.read_text(encoding="utf-8") == generate()


def test_studio_event_projection_matches_canonical_schema():
    assert EVENT_TARGET.read_text(encoding="utf-8") == generate_event()
