"""Resource resolution regression tests without changing validator policy."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from agent_contracts import (
    _schema_resources,
    document_qa,
    execution_validation,
    knowledge,
    knowledge_processing,
    validation,
)
from jsonschema import SchemaError

ROOT = Path(__file__).resolve().parents[3]
PACKAGE = ROOT / "libs/python/agent-contracts/src/agent_contracts"
PROBE = ROOT / "tests/helpers/agent_contracts_resource_probe.py"


@pytest.fixture(autouse=True)
def clear_owner_caches():
    owners = (
        document_qa.canonical_schema,
        document_qa.qa_registry,
        knowledge.schema,
        knowledge_processing.processing_schema,
        execution_validation.execution_validator,
        validation.load_canonical_agent_spec_schema,
        validation.get_agent_spec_validator,
    )
    for owner in owners:
        owner.cache_clear()
    yield
    for owner in owners:
        owner.cache_clear()


def _isolated_package(tmp_path: Path) -> Path:
    package = tmp_path / "checkout/libs/python/agent-contracts/src/agent_contracts"
    shutil.copytree(PACKAGE, package, ignore=shutil.ignore_patterns("__pycache__", "schemas"))
    return package


def _run_isolated(package: Path, script: str, cwd: Path) -> None:
    env = os.environ.copy()
    env.pop("AGENT_SPEC_SCHEMA_PATH", None)
    prefix = f"import sys; sys.path.insert(0, {str(package.parent)!r})\n"
    prefix += (
        "import agent_contracts; "
        f"assert agent_contracts.__file__ == {str(package / '__init__.py')!r}\n"
    )
    result = subprocess.run(
        [sys.executable, "-I", "-c", prefix + script],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_source_checkout_fallback_and_ref_closure(tmp_path: Path) -> None:
    package = _isolated_package(tmp_path)
    shutil.copytree(ROOT / "contracts/jsonschema", tmp_path / "checkout/contracts/jsonschema")
    assert not (package / "schemas").exists()
    _run_isolated(package, PROBE.read_text(encoding="utf-8"), tmp_path)


def test_missing_schemas_keep_owner_errors_without_repo_access(tmp_path: Path) -> None:
    package = _isolated_package(tmp_path)
    _run_isolated(
        package,
        """
from agent_contracts.document_qa import canonical_schema
from agent_contracts.execution_validation import execution_validator
from agent_contracts.knowledge import schema
from agent_contracts.knowledge_processing import processing_schema
from agent_contracts.validation import load_canonical_agent_spec_schema
cases = (
    (lambda: canonical_schema('document-qa.v1.schema.json'), 'Required QA contract unavailable'),
    (schema, 'Knowledge canonical schema is missing'),
    (processing_schema, 'Knowledge processing canonical schema missing'),
    (lambda: execution_validator('run-result'),
     'Required canonical execution contract is unavailable'),
    (load_canonical_agent_spec_schema,
     "Canonical schema 'agent-spec.v1.schema.json' could not be located. "
     'Ensure the package is installed with packaged schemas or AGENT_SPEC_SCHEMA_PATH is set.'),
)
for load, message in cases:
    try:
        load()
    except FileNotFoundError as error:
        assert str(error) == message
    else:
        raise AssertionError('Schema unexpectedly found outside isolated package')
""",
        tmp_path,
    )


def test_package_precedence_and_owner_cache_keys(tmp_path: Path, monkeypatch) -> None:
    packaged = tmp_path / "package/schemas"
    packaged.mkdir(parents=True)
    source = tmp_path / "checkout/contracts/jsonschema"
    source.mkdir(parents=True)
    monkeypatch.setattr(_schema_resources, "files", lambda _: packaged.parent)
    monkeypatch.setattr(_schema_resources, "__file__", str(source.parent.parent / "loader.py"))
    for name in ("knowledge-api.v1.schema.json", "knowledge-processing.v1.schema.json"):
        (packaged / name).write_text('{"origin": "package"}', encoding="utf-8")
        (source / name).write_text('{"origin": "source"}', encoding="utf-8")
    for load, name in (
        (knowledge.schema, "knowledge-api.v1.schema.json"),
        (knowledge_processing.processing_schema, "knowledge-processing.v1.schema.json"),
    ):
        first = load()
        assert first == {"origin": "package"}
        (packaged / name).write_text('{"origin": "changed"}', encoding="utf-8")
        assert load() is first
        load.cache_clear()
        assert load() == {"origin": "changed"}
        (packaged / name).unlink()
        load.cache_clear()
        assert load() == {"origin": "source"}
    for name in ("first.json", "second.json"):
        (packaged / name).write_text(json.dumps({"name": name}), encoding="utf-8")
    first = document_qa.canonical_schema("first.json")
    assert first == {"name": "first.json"}
    assert document_qa.canonical_schema("second.json") == {"name": "second.json"}
    assert document_qa.canonical_schema("first.json") is first
    # No helper-level cache survives an owner's cache_clear().
    (packaged / "first.json").write_text('{"changed": true}', encoding="utf-8")
    document_qa.canonical_schema.cache_clear()
    assert document_qa.canonical_schema("first.json") == {"changed": True}


@pytest.mark.parametrize("content", ["{invalid", b"\xff"])
def test_broken_packaged_schema_is_not_hidden_by_source_fallback(
    tmp_path: Path,
    monkeypatch,
    content: str | bytes,
) -> None:
    packaged = tmp_path / "package/schemas"
    packaged.mkdir(parents=True)
    source = tmp_path / "checkout/contracts/jsonschema"
    source.mkdir(parents=True)
    name = "knowledge-api.v1.schema.json"
    (source / name).write_text("{}", encoding="utf-8")
    (packaged / name).write_bytes(content.encode() if isinstance(content, str) else content)
    monkeypatch.setattr(_schema_resources, "files", lambda _: packaged.parent)
    monkeypatch.setattr(_schema_resources, "__file__", str(source.parent.parent / "loader.py"))
    with pytest.raises(json.JSONDecodeError if isinstance(content, str) else UnicodeDecodeError):
        knowledge.schema()


def test_execution_still_checks_schema_before_building_validator(tmp_path: Path, monkeypatch):
    packaged = tmp_path / "schemas"
    packaged.mkdir()
    (packaged / "run-result.v1.schema.json").write_text('{"type": 42}', encoding="utf-8")
    monkeypatch.setattr(_schema_resources, "files", lambda _: tmp_path)
    with pytest.raises(SchemaError):
        execution_validation.execution_validator("run-result")


def test_agent_spec_override_and_cache_policy_unchanged(tmp_path: Path, monkeypatch):
    override = tmp_path / "override.json"
    override.write_text('{"type": "object", "required": ["owned"]}', encoding="utf-8")
    monkeypatch.setenv("AGENT_SPEC_SCHEMA_PATH", str(override))
    assert validation.validate_agent_spec_raw({"owned": True}) == []
    with pytest.raises(validation.AgentSpecValidationError, match="owned"):
        validation.validate_agent_spec_raw({})
    override.write_text('{"type": "object", "required": ["changed"]}', encoding="utf-8")
    assert validation.validate_agent_spec_raw({"owned": True}) == []
    validation.load_canonical_agent_spec_schema.cache_clear()
    validation.get_agent_spec_validator.cache_clear()
    assert validation.validate_agent_spec_raw({"changed": True}) == []
    monkeypatch.setenv("AGENT_SPEC_SCHEMA_PATH", str(tmp_path / "absent.json"))
    validation.load_canonical_agent_spec_schema.cache_clear()
    validation.get_agent_spec_validator.cache_clear()
    assert validation.load_canonical_agent_spec_schema()["title"] == "AgentSpec"
    # Other owners never consult AgentSpec's override.
    assert knowledge.schema()["title"] == "Knowledge intake API v1"
