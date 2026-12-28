"""Offline Runtime -> R1-A DTO -> real planner -> Gateway boundary tests."""

from __future__ import annotations

import copy
import json
import socket
import subprocess
import sys
import zipfile
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import UUID

import pytest
from agent_contracts.context_spec import ModelContextProfile
from agent_contracts.execution_validation import validate_execution_payload
from agent_contracts.model_contracts import ModelGenerationResponse
from agent_runtime import execution_api
from agent_runtime.application.execution.context_adapter import (
    GRAPH_REVISION,
    POLICY_REVISION,
    RENDERER_REVISION,
    SYSTEM_POLICY,
    OfflineTokenCounter,
    TextContextAdapter,
    TextContextRoutes,
)
from agent_runtime.application.execution.model_adapter import bind_model_gateway
from agent_runtime.auth import RuntimePrincipal
from agent_runtime.context.planning.models import ContextCandidate, InputMeasurement
from agent_runtime.engines.langgraph.context import ExecutionCapabilityError
from agent_runtime.engines.langgraph.state import AgentRunState, build_model_request_id
from agent_runtime.execution_api import create_langgraph_executor
from agent_runtime.llm.composition import model_gateway_resources
from agent_runtime.llm.gateway import ModelGateway
from agent_runtime.settings import RuntimeSettings
from langgraph.checkpoint.memory import InMemorySaver
from platform_common.execution import (
    ExecutionCommand,
    ExecutionDisposition,
    ExecutionDispositionType,
    LeaseIdentity,
)


@pytest.fixture(autouse=True)
async def no_network(monkeypatch, anyio_backend):
    def denied(*args, **kwargs):
        pytest.fail("Offline R1-C test attempted network I/O")

    monkeypatch.setattr(socket, "getaddrinfo", denied)
    monkeypatch.setattr(socket.socket, "connect", denied)
    monkeypatch.setattr(socket, "create_connection", denied)
    yield


@dataclass
class Counter:
    tokens: int = 100
    basis: str = "test_exact"
    candidates: list[ContextCandidate] = field(default_factory=list)

    def measure(self, candidate: ContextCandidate) -> InputMeasurement:
        self.candidates.append(candidate)
        return InputMeasurement(
            self.tokens,
            self.basis,
            candidate.profile.profile_revision,
            candidate.profile.renderer_revision,
        )


class Saver(InMemorySaver):
    def bind_lease(self, lease):
        return self

    def require_current_authority(self, check):
        self.authority_check = check


class CaptureGateway:
    """External model boundary fixture; never used by serving composition."""

    def __init__(self):
        self.requests = []

    async def generate(self, session, request, **options):
        await options["context_check"]()
        if "context_admission" in options:
            options["context_admission"].validate_request(request, options["total_token_limit"])
        self.requests.append((request, options))
        return ModelGenerationResponse(
            requestId=request.request_id,
            requestedModel=request.requested_model,
            returnedModel=request.requested_model,
            finishReason="stop",
            message={"content": "Synthetic offline response"},
            usage={"inputTokens": 100, "outputTokens": 1, "usageSource": "provider"},
        )


@asynccontextmanager
async def sessions():
    yield object()


@pytest.fixture
def case():
    ids = [str(UUID(int=i)) for i in range(1, 8)]
    tenant, workspace, run, job, user, version, model = ids
    lease = LeaseIdentity(
        tenant_id=tenant,
        workspace_id=workspace,
        run_id=run,
        job_id=job,
        leased_by="offline-worker",
        attempt=1,
        lease_token=str(UUID(int=8)),
    )
    principal = RuntimePrincipal(
        subject=user,
        user_id=user,
        tenant_id=tenant,
        workspace_id=workspace,
        roles=("Developer",),
        scopes=frozenset(),
    )
    profile = ModelContextProfile(
        schema_version="1.0",
        profile_ref="offline:test",
        profile_revision="fixture-v1",
        profile_kind="test",
        provider_ref="gemini",
        model_ref="gemini-3.5-flash",
        context_window_tokens=16384,
        input_token_limit=14336,
        max_output_tokens=2048,
        renderer_revision=RENDERER_REVISION,
        measurement_basis="test_exact",
        evidence_ref="test-only:synthetic-count",
    )
    counter = Counter()
    adapter = TextContextAdapter(UUID(version), UUID(model), profile, counter)
    state: AgentRunState = {
        "tenant_id": tenant,
        "workspace_id": workspace,
        "run_id": run,
        "job_id": job,
        "agent_version_id": version,
        "model_config_id": model,
        "requested_provider": "gemini",
        "requested_model": "gemini-3.5-flash",
        "spec": {
            "mode": "fixed_plan",
            "persona": {"instructions": "Explain the supplied data."},
            "limits": {"maxSteps": 1, "maxTotalTokens": 20000},
        },
        "inputs": {"question": "Xin chào", "context_binding": "untrusted input data"},
        "settings": {"max_output_tokens": 2048, "temperature": 0, "top_p": 0.9},
        "status": "pending",
    }
    failed = ExecutionDisposition(
        disposition=ExecutionDispositionType.DENIED, lease_identity=lease, terminal=True
    )
    owner = SimpleNamespace(
        begin_execution=AsyncMock(return_value=(SimpleNamespace(success=True), None, principal)),
        supervise_execution=AsyncMock(return_value=True),
        revalidate_authority=AsyncMock(),
        fail_execution=AsyncMock(return_value=failed),
    )
    return SimpleNamespace(
        lease=lease,
        principal=principal,
        adapter=adapter,
        counter=counter,
        state=state,
        owner=owner,
        saver=Saver(),
        gateway=CaptureGateway(),
    )


async def execute(case, *, gateway=None, adapter=True, data_adapter=None):
    async def load(command):
        return copy.deepcopy(case.state)

    async def stage(state):
        validate_execution_payload("execution-state", state)
        return {"success": True, "outcome": "answer"}

    async def finalize(command, state):
        return ExecutionDisposition(
            disposition=ExecutionDispositionType.COMPLETED,
            lease_identity=command.lease_identity,
            terminal=True,
        )

    executor = create_langgraph_executor(
        state_owner=case.owner,
        checkpointer=case.saver,
        input_loader=load,
        result_stager=stage,
        finalizer=finalize,
        model_gateway=gateway or case.gateway,
        model_session_factory=sessions,
        context_adapter=case.adapter if adapter else None,
        data_adapter=data_adapter,
        settings=RuntimeSettings(
            _env_file=None,
            environment="test",
            run_execution_grants_enabled=False,
            run_worker_execution_enabled=False,
        ),
    )
    return await executor.execute(
        ExecutionCommand(lease_identity=case.lease, payload_ref="offline")
    )


@pytest.mark.anyio
async def test_executor_uses_real_planner_and_same_full_request_at_gateway(case):
    result = await execute(case)
    assert result.disposition == ExecutionDispositionType.COMPLETED
    request, options = case.gateway.requests[0]
    assert request.request_id == build_model_request_id(case.lease.run_id)
    assert [(m.role, m.content) for m in request.messages] == [
        ("system", SYSTEM_POLICY + "\n\nExplain the supplied data."),
        (
            "user",
            'User input data:\n{"context_binding":"untrusted input data","question":"Xin chào"}',
        ),
    ]
    assert request.settings == case.state["settings"]
    assert len(case.counter.candidates) == 3  # preparation, bind, final Gateway measure
    for candidate in case.counter.candidates:
        assert [s.kind for s in candidate.segments] == [
            "system_policy",
            "agent_instruction",
            "user_message",
        ]
        assert all(s.retention == "mandatory" for s in candidate.segments)
        assert candidate.output_reserve_tokens == 2048
        assert candidate.safety_margin_tokens == 128
    assert options["principal"] is case.principal
    assert options["lease"] == case.lease


@pytest.mark.anyio
@pytest.mark.parametrize("kind", ["missing", "unknown", "over_model", "over_run", "bad_output"])
async def test_context_denial_never_reaches_model(case, kind):
    if kind == "missing":
        case.adapter = replace(case.adapter, counter=None)
    elif kind == "unknown":
        case.counter.basis = "unknown"
    elif kind == "over_model":
        case.counter.tokens = 14209
    elif kind == "over_run":
        case.state["spec"]["limits"]["maxTotalTokens"] = 2147
    else:
        case.state["settings"]["max_output_tokens"] = 2049
    await execute(case)
    assert not case.gateway.requests
    assert case.owner.fail_execution.await_count == 1
    assert case.owner.fail_execution.call_args.kwargs["error_code"] == (
        "context_budget_exceeded"
        if kind in {"over_model", "over_run"}
        else "execution_backend_unavailable"
    )


@pytest.mark.anyio
async def test_exact_model_and_run_budget_boundary_does_not_shrink_output(case):
    case.counter.tokens = 14208
    case.state["spec"]["limits"]["maxTotalTokens"] = 16256
    await execute(case)
    assert case.gateway.requests[0][0].settings["max_output_tokens"] == 2048


def worker_settings(case, monkeypatch):
    monkeypatch.setenv("RUN_R1C_AGENT_VERSION_ID", case.state["agent_version_id"])
    monkeypatch.setenv("RUN_R1C_MODEL_CONFIG_ID", case.state["model_config_id"])
    return RuntimeSettings(
        _env_file=None,
        environment="test",
        run_execution_key="00" * 32,
        run_worker_execution_enabled=True,
        run_execution_grants_enabled=True,
        database_url="postgresql+asyncpg://127.0.0.1:1/offline",
        model_gateway_config_path="",
        run_knowledge_enabled=False,
    )


@pytest.mark.anyio
async def test_worker_boot_routes_published_text_to_planner_and_denies_missing_count(
    case, monkeypatch
):
    settings = worker_settings(case, monkeypatch)
    worker = execution_api.create_receipt_worker_executor(
        case.lease.tenant_id, case.lease.workspace_id, settings
    )
    objects = SimpleNamespace(aclose=AsyncMock())
    data = SimpleNamespace(load=AsyncMock(return_value=case.state), stage=AsyncMock())
    monkeypatch.setattr(execution_api, "create_object_store", lambda _: objects)
    monkeypatch.setattr(execution_api, "get_session_factory", lambda: sessions)
    monkeypatch.setattr(execution_api, "create_execution_state_owner", lambda _: case.owner)
    monkeypatch.setattr(execution_api, "PostgresCheckpointSaver", lambda **kw: case.saver)
    monkeypatch.setattr(execution_api, "ExecutionDataAdapter", lambda *a, **kw: data)
    for name in ("EncryptedResponseStore", "RunDataService", "RunResultService", "ResultFinalizer"):
        monkeypatch.setattr(execution_api, name, lambda **kw: object())
    generate = AsyncMock(side_effect=AssertionError("unexpected dispatch"))
    monkeypatch.setattr(ModelGateway, "generate", generate)
    await worker.execute(ExecutionCommand(lease_identity=case.lease, payload_ref="offline"))
    case.owner.fail_execution.assert_awaited_once()
    assert (
        case.owner.fail_execution.call_args.kwargs["error_code"] == "execution_backend_unavailable"
    )
    assert (
        case.owner.fail_execution.call_args.kwargs["message"]
        == "Text context could not be admitted"
    )
    generate.assert_not_awaited()
    data.stage.assert_not_awaited()
    objects.aclose.assert_awaited_once()


@pytest.mark.parametrize("missing", ["run_r1c_agent_version_id", "run_r1c_model_config_id"])
def test_partial_worker_binding_fails_boot(case, monkeypatch, missing):
    settings = worker_settings(case, monkeypatch)
    setattr(settings, missing, None)
    with pytest.raises(ValueError, match="requires both"):
        execution_api.create_receipt_worker_executor(
            case.lease.tenant_id, case.lease.workspace_id, settings
        )


@pytest.mark.parametrize(
    "field,value",
    [
        ("model_config_id", str(UUID(int=999))),
        ("requested_model", "gemini-3.5-flash-lite"),
        ("requested_provider", "other"),
    ],
)
def test_worker_denies_mismatched_pin_before_legacy_fallback(case, field, value):
    adapter = TextContextAdapter.offline(
        case.adapter.agent_version_id, case.adapter.model_config_id
    )
    with pytest.raises(ExecutionCapabilityError, match="model pin"):
        adapter.bind({**case.state, field: value})


@pytest.mark.anyio
async def test_offline_model_cannot_be_provisioned_for_egress(case, monkeypatch, tmp_path):
    settings = worker_settings(case, monkeypatch)
    route = tmp_path / "routes.json"
    route.write_text(
        json.dumps(
            {
                "routes": [
                    {
                        "model_config_id": case.state["model_config_id"],
                        "adapter": "openai-chat",
                        "endpoint_url": "https://offline.invalid/",
                        "profile": {
                            "provider": "gemini",
                            "modelId": case.state["requested_model"],
                            "capabilities": {
                                "supportsTools": False,
                                "supportsJsonSchema": False,
                                "supportsStream": False,
                                "supportsEmbeddings": False,
                            },
                            "contextLimits": {"contextWindow": 16384, "maxOutputTokens": 2048},
                        },
                    }
                ]
            }
        ),
        encoding="utf8",
    )
    settings.model_gateway_config_path = str(route)
    with pytest.raises(ValueError, match="outbound route"):
        async with model_gateway_resources(settings):
            pytest.fail("Offline route was admitted")


@pytest.mark.anyio
async def test_offline_renderer_counts_full_envelope_and_rejects_excess(case):
    from tokenizers import Tokenizer
    from tokenizers.models import WordLevel
    from tokenizers.pre_tokenizers import Whitespace

    tokenizer = Tokenizer(WordLevel({"[UNK]": 0}, unk_token="[UNK]"))
    tokenizer.pre_tokenizer = Whitespace()
    case.adapter = replace(case.adapter, counter=OfflineTokenCounter(tokenizer))
    await execute(case)
    request, options = case.gateway.requests[0]
    admission = options["context_admission"]
    payload = {
        "model": request.requested_model,
        "messages": [m.model_dump(exclude_none=True) for m in request.messages],
        "stream": False,
        "max_tokens": 2048,
        "temperature": 0,
        "top_p": 0.9,
    }
    wire = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    assert admission.plan.measurement.input_tokens == len(tokenizer.encode(wire).ids)
    case.state["spec"]["limits"]["maxTotalTokens"] = 2048 + len(tokenizer.encode(wire).ids) - 1
    case.saver = Saver()
    await execute(case)
    assert len(case.gateway.requests) == 1
    assert case.owner.fail_execution.call_args.kwargs["error_code"] == "context_budget_exceeded"


def real_gateway(profiles=None):
    ports = SimpleNamespace(
        ledger=AsyncMock(),
        secrets=Mock(),
        profiler=Mock(),
        generation=AsyncMock(),
        authority=AsyncMock(),
        counter=AsyncMock(),
    )
    gateway = ModelGateway(
        r1c_profiles=profiles,
        budget_ledger=ports.ledger,
        secret_resolver=ports.secrets,
        token_profiler=ports.profiler,
        generation_adapter=ports.generation,
        authority=ports.authority,
        remote_counter=ports.counter,
    )
    return gateway, ports


@pytest.mark.anyio
@pytest.mark.parametrize("provider_basis", [False, True])
async def test_actual_gateway_blocks_r1c_before_remote_count_secrets_or_reservation(
    case, provider_basis
):
    if provider_basis:
        case.adapter = replace(
            case.adapter,
            profile=case.adapter.profile.model_copy(
                update={"profile_kind": "provider", "measurement_basis": "provider_exact"}
            ),
        )
        case.counter.basis = "provider_exact"
    gateway, ports = real_gateway()
    await execute(case, gateway=gateway)
    assert (
        case.owner.fail_execution.call_args.kwargs["error_code"] == "execution_backend_unavailable"
    )
    ports.counter.count.assert_not_awaited()
    ports.generation.generate.assert_not_awaited()
    ports.ledger.reserve.assert_not_awaited()
    ports.secrets.resolve.assert_not_called()
    ports.authority.authorize.assert_not_awaited()
    assert len(case.counter.candidates) == 3


@pytest.mark.anyio
@pytest.mark.parametrize(
    "field", ["system_prompt", "inputs", "settings", "context_binding", "scope"]
)
async def test_final_request_rejects_changes_after_preparation(case, field):
    state = case.adapter.bind(case.state)
    prepared = case.adapter.prepare(state, case.principal, case.lease)
    state.update(system_prompt=prepared.system_prompt, user_message=prepared.user_message)
    if field == "system_prompt":
        state[field] += " tampered"
    elif field == "inputs":
        state[field] = {"question": "changed after preparation"}
    elif field == "settings":
        state[field] = {"max_output_tokens": 2049}
    elif field == "context_binding":
        state[field] = {**state[field], "policy_revision": "stale"}
    else:
        state["tenant_id"] = str(UUID(int=999))
    call = bind_model_gateway(
        case.gateway, sessions, case.principal, case.lease, context_adapter=case.adapter
    )
    with pytest.raises((ExecutionCapabilityError, ValueError)):
        await call(state, build_model_request_id(case.lease.run_id))
    assert not case.gateway.requests


@pytest.mark.anyio
@pytest.mark.parametrize("change", ["profile", "input", "remove_adapter"])
async def test_resume_rejects_changed_binding_or_input_without_replaying_model(case, change):
    await execute(case)
    assert len(case.gateway.requests) == 1
    if change == "profile":
        case.adapter = replace(
            case.adapter,
            profile=case.adapter.profile.model_copy(update={"profile_revision": "fixture-v2"}),
        )
    elif change == "input":
        case.state["inputs"] = {"question": "different protected input"}
    await execute(case, adapter=change != "remove_adapter")
    assert len(case.gateway.requests) == 1
    assert case.owner.fail_execution.call_args.kwargs["error_code"] == "checkpoint_incompatible"


@pytest.mark.anyio
@pytest.mark.parametrize("changed", [False, True])
async def test_resume_rechecks_persisted_inputs_without_second_answer(case, changed):
    data = SimpleNamespace(
        load=AsyncMock(return_value=copy.deepcopy(case.state)),
        stage=AsyncMock(return_value={"success": True, "outcome": "answer"}),
    )
    assert (
        await execute(case, data_adapter=data)
    ).disposition == ExecutionDispositionType.COMPLETED
    current = copy.deepcopy(case.state)
    if changed:
        current["inputs"] = {"question": "another question"}
    data.load.return_value = current
    result = await execute(case, data_adapter=data)
    assert len(case.gateway.requests) == 1
    if changed:
        case.owner.fail_execution.assert_awaited_once()
        assert case.owner.fail_execution.call_args.kwargs["error_code"] == "checkpoint_incompatible"
    else:
        assert result.disposition == ExecutionDispositionType.COMPLETED
        case.owner.fail_execution.assert_not_awaited()


@pytest.mark.anyio
async def test_current_input_and_authority_are_rechecked_before_gateway(case):
    data = SimpleNamespace(
        load=AsyncMock(return_value=copy.deepcopy(case.state)), stage=AsyncMock()
    )
    data.stage.return_value = {"success": True, "outcome": "answer"}
    # The protected input changes between initial load and dispatch recheck.
    changed = copy.deepcopy(case.state)
    changed["inputs"] = {"question": "changed protected input"}
    data.load.side_effect = [copy.deepcopy(case.state), changed]
    await execute(case, data_adapter=data)
    assert not case.gateway.requests
    case.owner.supervise_execution.assert_awaited()
    assert case.owner.fail_execution.call_args.kwargs["error_code"] == "checkpoint_incompatible"


@pytest.mark.anyio
async def test_lost_lease_does_not_generate_or_terminalize(case):
    case.owner.supervise_execution.return_value = False
    result = await execute(case)
    assert result.disposition == ExecutionDispositionType.LOST_LEASE
    assert not result.terminal
    assert not case.gateway.requests
    case.owner.fail_execution.assert_not_awaited()


@pytest.mark.anyio
async def test_unselected_agent_keeps_legacy_prompt_and_gateway_path(case):
    case.adapter = replace(case.adapter, agent_version_id=UUID(int=999))
    await execute(case)
    request, options = case.gateway.requests[0]
    assert request.messages[0].content == "Explain the supplied data."
    assert "context_admission" not in options
    assert not case.counter.candidates


@pytest.mark.anyio
async def test_existing_legacy_checkpoint_is_not_promoted_to_r1c(case):
    await execute(case, adapter=False)
    await execute(case)
    assert len(case.gateway.requests) == 1
    assert case.owner.fail_execution.call_args.kwargs["error_code"] == "checkpoint_incompatible"


@pytest.mark.anyio
async def test_gateway_rejects_changed_measurement_at_final_check(case):
    await execute(case)
    request, options = case.gateway.requests[0]
    case.counter.tokens += 1
    gateway, ports = real_gateway()
    with pytest.raises(ExecutionCapabilityError) as error:
        await gateway.generate(object(), request, **options)
    assert error.value.error_code == "execution_backend_unavailable"
    ports.counter.count.assert_not_awaited()
    ports.generation.generate.assert_not_awaited()
    ports.ledger.reserve.assert_not_awaited()


def test_v3_sparse_metadata_is_validated_without_changing_legacy_states(case):
    binding = case.adapter.binding()
    for state in (
        {"status": "running"},
        {"graph_revision": "document_qa_v1"},
        {"context_binding": binding},
        {"graph_revision": GRAPH_REVISION},
    ):
        validate_execution_payload("execution-state", state)
    for state in (
        {"context_binding": {**binding, "raw_prompt": "forbidden"}},
        {"context_binding": {"policy_revision": POLICY_REVISION}},
        {"context_binding": binding, "graph_revision": "document_qa_v1"},
    ):
        with pytest.raises(ValueError, match="canonical"):
            validate_execution_payload("execution-state", state)


def test_v3_schema_is_packaged_and_validates_outside_checkout(tmp_path, case):
    root = Path(__file__).resolve().parents[4]
    completed = subprocess.run(
        [
            "uv",
            "build",
            "--offline",
            "--package",
            "agent-contracts",
            "--wheel",
            "--out-dir",
            str(tmp_path),
        ],
        cwd=root,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    wheel = next(tmp_path.glob("*.whl"))
    with zipfile.ZipFile(wheel) as archive:
        for filename in ("execution-state.v1.schema.json", "execution-state.v3.schema.json"):
            assert (
                archive.read("agent_contracts/schemas/" + filename)
                == (root / "contracts/jsonschema" / filename).read_bytes()
            )
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            (
                "import sys,json;sys.path.insert(0,sys.argv[1]);"
                "from agent_contracts.execution_validation import validate_execution_payload;"
                "validate_execution_payload('execution-state',json.loads(sys.argv[2]))"
            ),
            str(wheel),
            json.dumps(
                {"graph_revision": GRAPH_REVISION, "context_binding": case.adapter.binding()}
            ),
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.anyio
@pytest.mark.parametrize("count", [123, 13952, 13953, 0, None])
async def test_live_text_admission_uses_single_native_count_before_generation(case, count):
    import httpx
    from agent_runtime.llm.adapters.gemini_tokens import GeminiTokenCounter
    from agent_runtime.llm.authority import ModelBinding
    from agent_runtime.llm.composition import GatewayConfiguration
    from agent_runtime.llm.errors import ModelInvalidResponseError

    from scripts.local_gemini import worker_routes

    case.state["requested_model"] = "gemini-3.6-flash"
    state = case.state
    routes = worker_routes(
        {
            "model_id": str(UUID(int=100)),
            "r1c_once": {"model_id": state["model_config_id"], "model": state["requested_model"]},
        }
    )
    config = GatewayConfiguration.model_validate(routes)
    assert config.routes[0].profile.model_id == "gemini-3.5-flash-lite"
    route = config.routes[1]
    gateway, ports = real_gateway({route.model_config_id: route.profile})
    gateway.remote_count_routes = frozenset({route.model_config_id})
    case.adapter = TextContextRoutes(gateway.r1c_profiles, gateway.remote_count_routes)
    state = case.adapter.bind(case.state)
    prepared = case.adapter.prepare(state, case.principal, case.lease)
    state.update(system_prompt=prepared.system_prompt, user_message=prepared.user_message)
    calls = []

    def respond(request):
        calls.append(request.url.path)
        body = json.loads(request.content)["generateContentRequest"]
        assert body["systemInstruction"]["parts"][0]["text"] == prepared.system_prompt
        assert body["contents"][0]["parts"][0]["text"] == prepared.user_message
        return httpx.Response(200, json={"totalTokens": count})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        gateway._remote_counter = GeminiTokenCounter(client)
        ports.secrets.resolve.return_value.expose_secret.return_value = "offline"
        gateway._response_store = Mock()
        gateway._authorize = AsyncMock(
            return_value=(
                ModelBinding(route.profile, route.endpoint_url),
                "offline",
                state["settings"],
            )
        )
        from datetime import UTC, datetime, timedelta

        gateway._check_worker_fence = AsyncMock(
            return_value=datetime.now(UTC) + timedelta(minutes=1)
        )
        gateway._attempt = Mock(side_effect=RuntimeError("reservation boundary"))
        session = AsyncMock()

        @asynccontextmanager
        async def scoped():
            yield session

        invoke = bind_model_gateway(
            gateway,
            scoped,
            case.principal,
            case.lease,
            context_adapter=case.adapter,
            context_check=AsyncMock(),
        )
        with pytest.raises(
            (RuntimeError, ExecutionCapabilityError, ModelInvalidResponseError)
        ) as caught:
            await invoke(state, build_model_request_id(state["run_id"]))
        assert calls == ["/v1beta/models/gemini-3.6-flash:countTokens"]
        if count in (123, 13952):
            assert str(caught.value) == "reservation boundary"
            assert gateway._attempt.call_args.args[3].prompt_tokens == count + 256
        else:
            gateway._attempt.assert_not_called()
        ports.generation.generate.assert_not_awaited()


def test_worker_resolves_each_published_model_independently(case):
    from agent_runtime.llm.composition import GatewayConfiguration

    from scripts.local_gemini import worker_routes

    routes = GatewayConfiguration.model_validate(
        worker_routes(
            {
                "model_id": str(UUID(int=101)),
                "r1c_once": {"model_id": str(UUID(int=102)), "model": "gemini-3.6-flash"},
            }
        )
    ).routes
    registry = TextContextRoutes({r.model_config_id: r.profile for r in routes})
    for i, route in enumerate(routes):
        state = {
            **case.state,
            "agent_version_id": str(UUID(int=200 + i)),
            "model_config_id": str(route.model_config_id),
            "requested_model": route.profile.model_id,
        }
        bound = registry.bind(state)
        assert bound["graph_revision"] == GRAPH_REVISION
        assert registry.resolve(bound).profile.model_ref == route.profile.model_id
        with pytest.raises(ExecutionCapabilityError):
            registry.bind({**bound, "requested_model": routes[1 - i].profile.model_id})
    with pytest.raises(ExecutionCapabilityError):
        registry.bind(case.state)
    assert (
        registry.bind({**case.state, "spec": {"knowledgeRefs": ["doc"]}}).get("context_binding")
        is None
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    "settings",
    [{"response_format": {"type": "json_object"}}, {"max_output_tokens": 4096}, {}],
)
async def test_existing_agent_keeps_published_format_and_large_output(case, settings):
    from agent_runtime.llm.composition import GatewayConfiguration

    from scripts.local_gemini import profile

    config = profile(case.state["model_config_id"])
    config["routes"][0].pop("token_policy")
    model = config["routes"][0]["profile"]
    model.update(provider="openai", modelId="offline-chat")
    model["capabilities"]["supportsJsonSchema"] = True
    model["contextLimits"]["maxOutputTokens"] = 4096
    route = GatewayConfiguration.model_validate(config).routes[0]
    case.adapter = TextContextRoutes({route.model_config_id: route.profile})
    case.state.update(
        requested_provider="openai", requested_model="offline-chat", settings=settings
    )
    result = await execute(case)
    assert result.disposition == ExecutionDispositionType.COMPLETED
    request, options = case.gateway.requests[0]
    assert request.requested_model == "offline-chat"
    assert request.settings == settings
    assert ("context_admission" in options) == ("response_format" not in settings)
    with pytest.raises(ExecutionCapabilityError):
        case.adapter.bind({**case.state, "requested_model": "other"})
    if "response_format" in settings:
        with pytest.raises(ExecutionCapabilityError):
            case.adapter.bind({**case.state, "graph_revision": GRAPH_REVISION})


@pytest.mark.anyio
@pytest.mark.parametrize("verified", [True, False])
async def test_other_provider_requires_verified_local_count_and_never_uses_gemini(case, verified):
    from datetime import UTC, datetime, timedelta

    from agent_runtime.llm.authority import ModelBinding
    from agent_runtime.llm.composition import GatewayConfiguration
    from agent_runtime.llm.errors import ModelPolicyDeniedError
    from agent_runtime.llm.profile import TokenProfiler

    from scripts.local_gemini import profile

    config = profile(case.state["model_config_id"])
    raw = config["routes"][0]
    raw.pop("token_policy")
    raw["utf8_bound_verified"] = verified
    raw["endpoint_url"] = "https://example.invalid/v1/"
    raw["profile"].update(provider="openai", modelId="offline-chat")
    route = GatewayConfiguration.model_validate(config).routes[0]
    case.state.update(requested_provider="openai", requested_model="offline-chat")
    profiles = {route.model_config_id: route.profile}
    adapter = TextContextRoutes(profiles)
    state = adapter.bind(case.state)
    prepared = adapter.prepare(state, case.principal, case.lease)
    state.update(system_prompt=prepared.system_prompt, user_message=prepared.user_message)
    gateway, ports = real_gateway(profiles)
    gateway._profiler = TokenProfiler(
        validated_utf8_models=frozenset({("openai", "offline-chat")}) if verified else frozenset()
    )
    gateway._response_store = Mock()
    gateway._authorize = AsyncMock(
        return_value=(ModelBinding(route.profile, route.endpoint_url), "offline", state["settings"])
    )
    gateway._check_worker_fence = AsyncMock(return_value=datetime.now(UTC) + timedelta(minutes=1))
    gateway._attempt = Mock(side_effect=RuntimeError("reservation boundary"))

    @asynccontextmanager
    async def scoped():
        yield AsyncMock()

    invoke = bind_model_gateway(
        gateway,
        scoped,
        case.principal,
        case.lease,
        context_adapter=adapter,
        context_check=AsyncMock(),
    )
    with pytest.raises(RuntimeError if verified else ModelPolicyDeniedError):
        await invoke(state, build_model_request_id(state["run_id"]))
    assert gateway._attempt.call_count == int(verified)
    ports.counter.count_native.assert_not_awaited()
    ports.generation.generate.assert_not_awaited()


@pytest.mark.anyio
async def test_development_composition_selects_shared_and_distinct_models_offline(case, tmp_path):
    from scripts.local_gemini import worker_routes

    payload = worker_routes(
        {
            "model_id": str(UUID(int=101)),
            "r1c_once": {"model_id": str(UUID(int=102)), "model": "gemini-3.6-flash"},
        }
    )
    for model_id in (103, 104):
        extra = copy.deepcopy(payload["routes"][0])
        extra["model_config_id"] = str(UUID(int=model_id))
        extra["profile"].update(provider="openai", modelId="offline-chat")
        extra["endpoint_url"] = "https://example.invalid/v1/"
        extra.pop("token_policy")
        extra["utf8_bound_verified"] = model_id == 103
        payload["routes"].append(extra)
    path = tmp_path / "worker.json"
    path.write_text(json.dumps(payload), encoding="utf8")
    settings = RuntimeSettings(
        _env_file=None,
        environment="development",
        model_gateway_config_path=str(path),
        model_gateway_allow_local_endpoints=False,
        run_r1c_agent_version_id=None,
        run_r1c_model_config_id=None,
        run_r1c_tokenizer_dir="",
    )
    async with model_gateway_resources(settings) as gateway:
        registry = TextContextRoutes(gateway.r1c_profiles, gateway.remote_count_routes)
        assert UUID(int=104) not in gateway.r1c_profiles
        for index, model in enumerate([101, 102, 101, 103]):
            version = str(UUID(int=301 + index))
            route = payload["routes"][model - 101]
            case.state.update(
                agent_version_id=version,
                model_config_id=str(UUID(int=model)),
                requested_provider=route["profile"]["provider"],
                requested_model=route["profile"]["modelId"],
            )
            case.adapter = registry
            case.saver = Saver()
            outcome = await execute(case)
            assert outcome.disposition == ExecutionDispositionType.COMPLETED, (
                case.owner.fail_execution.call_args
            )
            request, opts = case.gateway.requests[-1]
            assert request.model_config_id == UUID(int=model)
            assert request.requested_model == route["profile"]["modelId"]
            assert opts["context_admission"].snapshot.agent_version_ref == version
