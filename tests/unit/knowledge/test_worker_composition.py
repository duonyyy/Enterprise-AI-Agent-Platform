"""Startup configuration checks; these unit fixtures do not prove backend execution."""

import asyncio
import base64
import hashlib
import json
from pathlib import Path
from uuid import UUID

import pytest
from agent_contracts.knowledge_intake import canonical_intake
from jobs_worker.knowledge.composition import (
    PARSER_FLAGS,
    KnowledgeWorkerConfiguration,
    KnowledgeWorkerConfigurationError,
    _keys,
    load_configuration,
    worker_resources,
)
from jobs_worker.worker import JobWorker

from tests.fixtures.knowledge_processing_profile import (
    PROCESSING_CASES,
    make_processing_profile,
)


def configuration(tmp_path):
    _, profile, _, _ = make_processing_profile(PROCESSING_CASES[0])
    profile_path = tmp_path / "profile.json"
    raw = canonical_intake(profile)
    profile_path.write_bytes(raw)
    value = {
        "schema_version": "1.0",
        "profile_path": str(profile_path),
        "profile_sha256": hashlib.sha256(raw).hexdigest(),
        "grant_key_env": {"v1": "KNOWLEDGE_INGEST_KEY_V1"},
    }
    path = tmp_path / "worker.json"
    path.write_text(json.dumps(value), encoding="utf-8")
    return path, value


def test_configuration_binds_canonical_profile(tmp_path):
    path, value = configuration(tmp_path)
    config, raw = load_configuration(path)
    assert hashlib.sha256(raw).hexdigest() == config.profile_sha256 == value["profile_sha256"]


def test_worker_configuration_matches_versioned_schema(tmp_path):
    from jsonschema import Draft202012Validator

    root = Path(__file__).resolve().parents[3]
    schema = json.loads((root / "contracts/jsonschema/knowledge-worker.v1.schema.json").read_text())
    assert schema == {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        **KnowledgeWorkerConfiguration.model_json_schema(),
    }
    _, value = configuration(tmp_path)
    Draft202012Validator.check_schema(schema)
    Draft202012Validator(schema).validate(value)


@pytest.mark.parametrize("fault", ["hash", "noncanonical", "unknown", "duplicate", "auth_key"])
def test_invalid_startup_configuration_is_rejected(tmp_path, fault):
    path, value = configuration(tmp_path)
    if fault == "hash":
        value["profile_sha256"] = "a" * 64
    elif fault == "noncanonical":
        from pathlib import Path

        profile = Path(value["profile_path"])
        profile.write_bytes(profile.read_bytes() + b"\n")
    elif fault == "unknown":
        value["trust_all_jobs"] = True
    elif fault == "auth_key":
        value["grant_key_env"] = {"v1": "SESSION_SECRET"}
    if fault == "duplicate":
        path.write_text('{"schema_version":"1.0","schema_version":"1.0"}', encoding="utf-8")
    else:
        path.write_text(json.dumps(value), encoding="utf-8")
    with pytest.raises(KnowledgeWorkerConfigurationError):
        load_configuration(path)


@pytest.mark.parametrize("secret", ["", "not-valid-base64!", base64.b64encode(b"short").decode()])
def test_missing_or_invalid_ingest_key_has_no_credential_fallback(tmp_path, monkeypatch, secret):
    path, _ = configuration(tmp_path)
    config, _ = load_configuration(path)
    monkeypatch.setenv("KNOWLEDGE_INGEST_KEY_V1", secret)
    monkeypatch.setenv("SESSION_SECRET", base64.b64encode(b"s" * 32).decode())
    with pytest.raises(KnowledgeWorkerConfigurationError, match="key_unavailable") as error:
        _keys(config, UUID(int=1), UUID(int=2))
    assert not secret or secret not in str(error.value)


def test_ingest_key_resolves_only_for_exact_scope_and_purpose(tmp_path, monkeypatch):
    path, _ = configuration(tmp_path)
    config, _ = load_configuration(path)
    monkeypatch.setenv("KNOWLEDGE_INGEST_KEY_V1", base64.b64encode(b"k" * 32).decode())
    keys = _keys(config, UUID(int=1), UUID(int=2))
    scope = {
        "service": "knowledge-processing",
        "tenant_id": UUID(int=1),
        "workspace_id": UUID(int=2),
        "purpose": "knowledge_parse_chunk",
        "key_id": "v1",
    }
    assert keys.resolve(**scope) == b"k" * 32
    for change in (
        {"workspace_id": UUID(int=3)},
        {"purpose": "runtime_execution"},
        {"key_id": "v0"},
    ):
        with pytest.raises(LookupError):
            keys.resolve(**{**scope, **change})
    keys.close()
    with pytest.raises(LookupError):
        keys.resolve(**scope)


def clear_flags(monkeypatch):
    for flag in [
        *PARSER_FLAGS.values(),
        "KNOWLEDGE_INDEX_PROCESSING_ENABLED",
        "KNOWLEDGE_REBUILD_ENABLED",
        "KNOWLEDGE_PURGE_ENABLED",
    ]:
        monkeypatch.setenv(flag, "false")


def test_disabled_knowledge_keeps_existing_worker_lifecycle(monkeypatch):
    clear_flags(monkeypatch)
    events = []

    class Worker:
        def stop(self):
            events.append("stop")

        async def aclose(self):
            events.append("close")

    monkeypatch.setattr(JobWorker, "from_environment", lambda: Worker())

    async def scenario():
        async with worker_resources():
            events.append("work")

    asyncio.run(scenario())
    assert events == ["work", "stop", "close"]


@pytest.mark.parametrize(
    "flag",
    ["KNOWLEDGE_INDEX_PROCESSING_ENABLED", "KNOWLEDGE_REBUILD_ENABLED", "KNOWLEDGE_PURGE_ENABLED"],
)
def test_enabled_knowledge_without_config_stops_before_worker_construction(monkeypatch, flag):
    clear_flags(monkeypatch)
    monkeypatch.setenv(flag, "true")
    monkeypatch.delenv("KNOWLEDGE_WORKER_CONFIG_PATH", raising=False)

    def forbidden_factory(**kwargs):
        raise AssertionError("No job may be claimed with missing configuration")

    monkeypatch.setattr(JobWorker, "from_environment", forbidden_factory)

    async def scenario():
        async with worker_resources():
            raise AssertionError("Worker must not start")

    with pytest.raises(KnowledgeWorkerConfigurationError):
        asyncio.run(scenario())


def test_configuration_schema_does_not_accept_runtime_authority_fields(tmp_path):
    _, value = configuration(tmp_path)
    from pydantic import ValidationError

    for key in ("user_id", "allowed_actions", "skip_session_check", "run_id"):
        with pytest.raises(ValidationError):
            KnowledgeWorkerConfiguration.model_validate({**value, key: "untrusted"})


def test_main_drains_signal_cancellation_on_the_resource_owner_loop(monkeypatch):
    from jobs_worker import main as entry

    monkeypatch.setenv("INVITATIONS_ENABLED", "false")
    handlers = {}
    events = []

    def register(signum, handler):
        previous = handlers.get(signum, entry.signal.SIG_DFL)
        handlers[signum] = handler
        return previous

    monkeypatch.setattr(entry.signal, "signal", register)

    class Worker:
        worker_id = "unit-worker"
        has_run_executor = False

        def __init__(self):
            self.loop = asyncio.get_running_loop()

        async def run_forever(self):
            handlers[entry.signal.SIGTERM](entry.signal.SIGTERM, None)
            raise asyncio.CancelledError

        def stop(self):
            events.append("stop")

        async def aclose(self):
            assert asyncio.get_running_loop() is self.loop
            events.append("close")

    entry.main(["--mode", "jobs"], job_worker_factory=Worker)
    assert events[-1] == "close" and events.count("close") == 1
    assert handlers[entry.signal.SIGTERM] == entry.signal.SIG_DFL
