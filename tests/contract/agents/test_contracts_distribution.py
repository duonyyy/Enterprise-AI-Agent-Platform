"""Build and install real distributions without depending on a source checkout."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
SCHEMA_NAMES = (
    "agent-spec.v1.schema.json",
    "execution-grant.v1.schema.json",
    "execution-state.v1.schema.json",
    "execution-state.v2.schema.json",
    "execution-state.v3.schema.json",
    "run-result.v1.schema.json",
    "run-result.v2.schema.json",
    "document-qa.v1.schema.json",
    "tool-spec.v2.schema.json",
    "execution-grant.v2.schema.json",
    "tool-call.v1.schema.json",
    "tool-result.v1.schema.json",
    "knowledge-api.v1.schema.json",
    "knowledge-processing.v1.schema.json",
    "knowledge-indexing.v1.schema.json",
    "knowledge-compaction-annotations.v1.schema.json",
    "knowledge-compaction-receipt.v1.schema.json",
    "knowledge-publication-cloud-event.v1.schema.json",
    "knowledge-retrieval.v1.schema.json",
    "model-context-profile.v1.schema.json",
    "context-build-request.v1.schema.json",
    "context-build-result.v1.schema.json",
    "context-build-error.v1.schema.json",
    "compaction-candidate.v1.schema.json",
    "compaction-outcome.v1.schema.json",
    "compaction-request.v1.schema.json",
    "context-compaction-state.v1.schema.json",
    "extractive-summary.v1.schema.json",
)


def _run(command: list[str], cwd: Path, env: dict[str, str] | None = None) -> str:
    completed = subprocess.run(
        command, cwd=cwd, env=env, capture_output=True, text=True, timeout=120, check=False
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    return completed.stdout


def test_distributions_validate_outside_checkout(tmp_path: Path) -> None:
    uv = shutil.which("uv")
    assert uv is not None, "The project bootstrap requires uv"
    artifacts = tmp_path / "dist"
    # uv's default builds an sdist, then the wheel from that sdist.
    _run(
        [uv, "build", "--offline", "--package", "agent-contracts", "--out-dir", str(artifacts)],
        ROOT,
    )
    canonical = {name: (ROOT / "contracts/jsonschema" / name).read_bytes() for name in SCHEMA_NAMES}
    wheels = list(artifacts.glob("*.whl"))
    sdists = list(artifacts.glob("*.tar.gz"))
    assert len(wheels) == len(sdists) == 1
    with zipfile.ZipFile(wheels[0]) as archive:
        for name, content in canonical.items():
            assert archive.read(f"agent_contracts/schemas/{name}") == content
    with tarfile.open(sdists[0]) as archive:
        for name, content in canonical.items():
            member = next(m for m in archive.getmembers() if m.name.endswith(f"/schemas/{name}"))
            schema_file = archive.extractfile(member)
            assert schema_file is not None
            with schema_file:
                assert schema_file.read() == content

    environment = tmp_path / "venv"
    _run([uv, "venv", "--python", sys.executable, str(environment)], tmp_path)
    python = environment / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    requirements = tmp_path / "locked-dependencies.txt"
    _run(
        [
            uv,
            "export",
            "--locked",
            "--package",
            "agent-contracts",
            "--no-dev",
            "--no-emit-workspace",
            "--output-file",
            str(requirements),
        ],
        ROOT,
    )
    # A lock-based uv sync need not populate registry metadata for a later
    # unconstrained offline resolver. Exercise a cold installer cache instead:
    # fetch only locked, hash-verified dependencies, then install the wheel offline.
    cold_cache = tmp_path / "installer-cache"
    assert not cold_cache.exists()
    _run(
        [
            uv,
            "pip",
            "install",
            "--python",
            str(python),
            "--cache-dir",
            str(cold_cache),
            "--require-hashes",
            "--requirements",
            str(requirements),
        ],
        tmp_path,
    )
    _run(
        [uv, "pip", "install", "--offline", "--no-deps", "--python", str(python), str(wheels[0])],
        tmp_path,
    )
    _run([uv, "pip", "check", "--python", str(python)], tmp_path)
    env = os.environ.copy()
    env.pop("AGENT_SPEC_SCHEMA_PATH", None)
    # -I ignores PYTHONPATH, user site-packages, and the current directory.
    output = _run(
        [
            str(python),
            "-I",
            "-c",
            """
import hashlib
import importlib.resources
import pathlib
import sys
import agent_contracts
from agent_contracts import AgentSpecValidationError, validate_agent_spec_raw

from agent_contracts.tool_spec import validate_result
validate_result({"status": "succeeded", "operationId": "4285fa93-771e-4bc2-988e-58a7a208b778",
                 "output": {"draftId": "D-01"}, "replayed": False})
package = pathlib.Path(agent_contracts.__file__).parent
assert not package.is_relative_to(pathlib.Path(sys.argv[1]))
assert not any((parent / 'contracts/jsonschema').exists() for parent in package.parents)
assert not any(pathlib.Path(p).is_relative_to(pathlib.Path(sys.argv[1])) for p in sys.path)
resource = importlib.resources.files('agent_contracts').joinpath('schemas/agent-spec.v1.schema.json')
assert hashlib.sha256(resource.read_bytes()).hexdigest() == sys.argv[2]
spec = {'schemaVersion': '1.0', 'kind': 'Agent', 'metadata': {'name': 'package-check'},
        'mode': 'fixed_plan', 'modelRef': 'unresolved', 'persona': {'instructions': 'Fixture'},
        'limits': {'maxSteps': 1}}
assert validate_agent_spec_raw(spec) == []
spec['workflowRef'] = None
try:
    validate_agent_spec_raw(spec)
except AgentSpecValidationError:
    pass
else:
    raise AssertionError('Installed canonical validator accepted an invalid null')
"""
            + (ROOT / "tests/helpers/agent_contracts_resource_probe.py").read_text(
                encoding="utf-8"
            ),
            str(ROOT),
            hashlib.sha256(canonical["agent-spec.v1.schema.json"]).hexdigest(),
        ],
        tmp_path,
        env,
    )
    assert "RESOURCE_VALIDATION_PASS" in output
    fixture = json.loads(
        (ROOT / "tests/contract/context/fixtures/context_core_v1.json").read_text(encoding="utf-8")
    )
    # Keep subprocess arguments bounded on Windows; only four examples are needed.
    context_examples = {
        "request": fixture["requests"][0]["payload"],
        "result": fixture["result"],
        "error": fixture["error"],
    }
    _run(
        [
            str(python),
            "-I",
            "-c",
            """
import copy
import json
import sys
from agent_contracts.context_spec import (
    ContextBuildRequest, ContextBuildResult, ContextBuildError, ModelContextProfile,
    context_registry, context_validator,
)
from pydantic import ValidationError
from referencing.exceptions import Unresolvable
fixture = json.loads(sys.argv[1])
request = fixture['request']
for name, model, payload in (
    ('model-context-profile', ModelContextProfile, request['profile']),
    ('context-build-request', ContextBuildRequest, request),
    ('context-build-result', ContextBuildResult, fixture['result']),
    ('context-build-error', ContextBuildError, fixture['error']),
):
    validator = context_validator(name)
    validator.validate(payload)
    assert model.model_validate_json(json.dumps(payload)).model_dump(mode='json') == payload
    invalid = {**payload, 'authorized': True}
    assert not validator.is_valid(invalid)
    try:
        model.model_validate_json(json.dumps(invalid))
    except ValidationError:
        pass
    else:
        raise AssertionError('Installed DTO accepted an unknown field')
    if 'request_id' in payload:
        invalid = copy.deepcopy(payload)
        invalid['request_id'] = '11111111-1111-4111-8111-111111111111'.replace('1', '\uff11')
        assert not validator.is_valid(invalid), 'Packaged UUID schema accepted Unicode digits'
        try:
            model.model_validate_json(json.dumps(invalid))
        except ValidationError:
            pass
        else:
            raise AssertionError('Installed UUID DTO accepted Unicode digits')
try:
    context_registry().resolver().lookup('https://unprovided.invalid/schema.json')
except Unresolvable:
    pass
else:
    raise AssertionError('Unexpected network retrieval')
""",
            json.dumps(context_examples),
        ],
        tmp_path,
        env,
    )
    compaction = json.loads(
        (ROOT / "tests/contract/context/fixtures/compaction_v1.json").read_text(encoding="utf-8")
    )
    compaction_fixture = tmp_path / "compaction-examples.json"
    compaction_fixture.write_text(
        json.dumps(
            {
                "request": compaction["algorithm_cases"][1]["request"],
                "examples": compaction["valid_examples"],
            }
        ),
        encoding="utf-8",
    )
    _run(
        [
            str(python),
            "-I",
            "-c",
            """
import json
import pathlib
import sys
from agent_contracts.compaction_spec import (
    CompactionRequest, CompactionCandidate, ExtractiveSummary, CompactionOutcome,
    ContextCompactionState, compaction_validator, compaction_registry,
    validate_compaction_request, validate_compaction_candidate,
)
from pydantic import ValidationError
from referencing.exceptions import Unresolvable
fixture = json.loads(pathlib.Path(sys.argv[1]).read_text(encoding='utf-8'))
examples = fixture['examples']
candidate = examples['compaction-outcome']['candidate']
for name, model, payload in (
    ('compaction-request', CompactionRequest, fixture['request']),
    ('compaction-candidate', CompactionCandidate, candidate),
    ('extractive-summary', ExtractiveSummary, examples['extractive-summary']),
    ('compaction-outcome', CompactionOutcome, examples['compaction-outcome']),
    ('context-compaction-state', ContextCompactionState, examples['active_state']),
):
    compaction_validator(name).validate(payload)
    assert model.model_validate_json(json.dumps(payload)).model_dump(mode='json') == payload
    invalid = {**payload, 'authorized': True}
    assert not compaction_validator(name).is_valid(invalid)
    try:
        model.model_validate_json(json.dumps(invalid))
    except ValidationError:
        pass
    else:
        raise AssertionError('Installed compaction DTO accepted unknown field')
request = CompactionRequest.model_validate_json(json.dumps(fixture['request']))
validate_compaction_request(request)
validate_compaction_candidate(request, CompactionCandidate.model_validate_json(json.dumps(candidate)))
invalid = json.loads(json.dumps(examples['compaction-outcome']))
invalid['candidate']['projected_context']['profile']['context_window_tokens'] = True
assert not compaction_validator('compaction-outcome').is_valid(invalid)
try:
    compaction_registry().resolver().lookup('https://unprovided.invalid/schema.json')
except Unresolvable:
    pass
else:
    raise AssertionError('Unexpected network retrieval')
""",
            str(compaction_fixture),
        ],
        tmp_path,
        env,
    )
    # Damage only this test's freshly installed package, after successful
    # validation. No checkout schema may rescue an incomplete wheel install.
    _run(
        [
            str(python),
            "-I",
            "-c",
            """
from pathlib import Path
import agent_contracts
from agent_contracts.document_qa import canonical_schema
from agent_contracts.context_spec import context_registry, context_validator
from agent_contracts.compaction_spec import compaction_validator
from agent_contracts.execution_validation import execution_validator
from agent_contracts.knowledge import schema
from agent_contracts.knowledge_processing import processing_schema
package = Path(agent_contracts.__file__).parent
for filename, load, message in (
    ('compaction-request.v1.schema.json', lambda: compaction_validator('compaction-request'),
     'Required compaction contract unavailable'),
    ('context-build-request.v1.schema.json', lambda: context_validator('context-build-request'),
     'Required context contract unavailable'),
    ('document-qa.v1.schema.json', lambda: canonical_schema('document-qa.v1.schema.json'),
     'Required QA contract unavailable'),
    ('knowledge-api.v1.schema.json', schema, 'Knowledge canonical schema is missing'),
    ('knowledge-processing.v1.schema.json', processing_schema,
     'Knowledge processing canonical schema missing'),
    ('run-result.v1.schema.json', lambda: execution_validator('run-result'),
     'Required canonical execution contract is unavailable'),
):
    # Compaction's transitive registry loads R1-A. Missing-resource checks must
    # exercise a cold reader, rather than a valid previously cached registry.
    context_registry.cache_clear()
    context_validator.cache_clear()
    (package / 'schemas' / filename).unlink()
    try:
        load()
    except FileNotFoundError as error:
        assert str(error) == message
    else:
        raise AssertionError('Installed missing schema was silently recovered: ' + filename)
""",
        ],
        tmp_path,
        env,
    )
