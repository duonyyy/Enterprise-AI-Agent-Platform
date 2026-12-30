"""Public composition facade for background worker execution (DEC-07 D7-02 / DATA-07).

This is the only runtime module jobs-worker is permitted to import.
Internal repositories, routers, LLM internals, and Control API are strictly encapsulated.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from uuid import UUID

from platform_common.approval_test_reader import approval_test_reader
from platform_common.execution import (
    AsyncRunExecutor,
    ExecutionCommand,
    ExecutionDisposition,
    ExecutionDispositionType,
    LeaseIdentity,
)
from platform_common.rls import set_rls_context
from platform_common.runtime_keys import ScopedRuntimeKeyResolver
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from agent_runtime.application.execution.context_adapter import (
    TextContextAdapter,
    TextContextRoutes,
)
from agent_runtime.application.execution.data_adapter import ExecutionDataAdapter
from agent_runtime.application.execution.grant import (
    ExecutionGrant,
    normalize_encryption_key,
)
from agent_runtime.application.execution.graph_executor import (
    ExecutionFinalizer,
    ExecutionInputLoader,
    LangGraphRunExecutor,
)
from agent_runtime.application.execution.knowledge import RunKnowledge, knowledge_resources
from agent_runtime.application.execution.knowledge_compaction import KnowledgeCompaction
from agent_runtime.application.execution.result_finalizer import ResultFinalizer
from agent_runtime.application.execution.state_owner import ExecutionStateOwner
from agent_runtime.application.execution.tool_run import ToolRunProfile
from agent_runtime.application.run_data_service import RunDataService
from agent_runtime.application.run_result_service import RunResultService
from agent_runtime.auth import close_shared_parent_session_verifier
from agent_runtime.engines.langgraph.graph import (
    ModelCaller,
    ResultStager,
    build_execution_graph,
    compile_execution_graph,
)
from agent_runtime.llm.composition import model_gateway_resources
from agent_runtime.llm.gateway import ModelGateway
from agent_runtime.llm.response_receipt import EncryptedResponseStore
from agent_runtime.persistence.checkpoint_saver import (
    PostgresCheckpointSaver,
    build_thread_id,
    parse_thread_id,
)
from agent_runtime.persistence.database import close_database, get_session_factory, scoped_session
from agent_runtime.persistence.execution_repository import (
    ClaimedJobRecord,
    ExecutionRepository,
    LostLeaseError,
    RunAlreadyTerminalError,
)
from agent_runtime.persistence.object_store import create_object_store
from agent_runtime.settings import RuntimeSettings, get_settings

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class WorkerConfiguration:
    """Validated queue settings exposed without leaking Runtime internals or secrets."""

    lease_duration_seconds: int
    heartbeat_interval_seconds: int
    max_attempts: int
    workspace_concurrency_cap: int


def get_worker_configuration() -> WorkerConfiguration:
    """Read the existing Runtime settings bounds even when RUN execution is disabled."""
    settings = get_settings()
    return WorkerConfiguration(
        lease_duration_seconds=settings.run_lease_duration_seconds,
        heartbeat_interval_seconds=settings.run_heartbeat_interval_seconds,
        max_attempts=settings.run_max_claim_attempts,
        workspace_concurrency_cap=settings.run_workspace_concurrency_cap,
    )


async def close_execution_resources() -> None:
    """Release process-owned pools after the worker has drained execution."""
    close_shared_parent_session_verifier()
    await close_database()


async def reclaim_run_leases(
    tenant_id: str, workspace_id: str, database_url: str, *, max_attempts: int = 3,
) -> int:
    """Worker recovery facade with a connection pool owned by this invocation/event loop."""
    # Worker uses synchronous psycopg; runtime uses the pinned asyncpg driver,
    # including on Windows ProactorEventLoop where async psycopg is unsupported.
    engine = create_async_engine(make_url(database_url).set(drivername="postgresql+asyncpg"))
    factory = async_sessionmaker(engine, expire_on_commit=False)

    @asynccontextmanager
    async def scoped(tenant: str, workspace: str, user: str | None) -> AsyncIterator[AsyncSession]:
        async with factory() as session, session.begin():
            await set_rls_context(session, tenant_id=tenant, workspace_id=workspace, user_id=user)
            yield session

    try:
        from platform_common.event_bus import PostgresOutboxEventBus

        from agent_runtime.application.execution.tool_approval import sweep_approval_waits

        config = get_settings()
        reader_config = config.tool_approval_test_reader
        async with AsyncExitStack() as stack:
            reader = parents = None
            if reader_config is not None and (
                reader_config.tenant_id, reader_config.workspace_id
            ) == (UUID(tenant_id), UUID(workspace_id)):
                reader, parents = await stack.enter_async_context(approval_test_reader(
                    reader_config, environment=config.environment, service="agent-runtime",
                    redis_url=config.redis_url,
                ))
            expired = await sweep_approval_waits(
                scoped, PostgresOutboxEventBus(factory), UUID(tenant_id), UUID(workspace_id),
                reader=reader, parents=parents,
            )
        requeued = await ExecutionStateOwner(session_factory=scoped).reclaim_expired_leases(
            tenant_id=tenant_id, workspace_id=workspace_id, max_attempts=max_attempts,
        )
        return expired + requeued
    finally:
        await engine.dispose()


def validate_execution_configuration(settings: RuntimeSettings | None = None) -> None:
    """Fail-closed configuration check. If execution flag is enabled, required keys/configs must be present."""
    s = settings or get_settings()
    if s.run_execution_grants_enabled:
        if not s.run_execution_key:
            raise ValueError(
                "run_execution_grants_enabled=True requires RUN_EXECUTION_KEY to be configured"
            )
        normalize_encryption_key(s.run_execution_key)
    if s.run_worker_execution_enabled:
        if not s.database_url:
            raise ValueError(
                "run_worker_execution_enabled=True requires DATABASE_URL to be configured"
            )
        if s.run_execution_grants_enabled and not s.run_execution_key:
            raise ValueError("Worker execution with grants enabled requires RUN_EXECUTION_KEY")


class SentinelRunExecutor:
    """Sentinel executor proving async port, lease fencing, and state owner transitions (07-A).

    Proves the full worker->runtime port, lease fencing, heartbeat, and state ownership
    without claiming real LangGraph generation (which is Step 07-B).
    """

    def __init__(
        self,
        state_owner: ExecutionStateOwner,
        settings: RuntimeSettings | None = None,
    ) -> None:
        self._state_owner = state_owner
        self._settings = settings or get_settings()

    async def execute(self, command: ExecutionCommand) -> ExecutionDisposition:
        """Execute run lifecycle transition under active lease fencing. None is never success."""
        # 1. Begin execution: transition queued -> running, pin started/deadline, re-verify grant
        begin_res, _grant, _principal = await self._state_owner.begin_execution(
            lease_identity=command.lease_identity,
            max_wall_time_seconds=self._settings.run_execution_max_wall_time_seconds,
            require_grant=self._settings.run_execution_grants_enabled,
        )

        if not begin_res.success:
            if begin_res.timed_out:
                return ExecutionDisposition(
                    disposition=ExecutionDispositionType.BLOCKED_UNKNOWN,
                    lease_identity=command.lease_identity,
                    error_code=begin_res.error_code or "execution_deadline_exceeded",
                    message="Execution deadline exceeded during begin",
                    terminal=True,
                )
            return ExecutionDisposition(
                disposition=ExecutionDispositionType.DENIED,
                lease_identity=command.lease_identity,
                error_code=begin_res.error_code or "execution_authority_denied",
                message="Execution authority denied during begin",
                terminal=True,
            )

        # 2. Complete execution: transition running -> succeeded, job -> done under lease fence
        return await self._state_owner.complete_execution(
            lease_identity=command.lease_identity,
        )


def create_execution_state_owner(
    settings: RuntimeSettings | None = None,
) -> ExecutionStateOwner:
    """Factory creating the authoritative ExecutionStateOwner."""
    active_settings = settings or get_settings()
    validate_execution_configuration(active_settings)
    return ExecutionStateOwner(settings=active_settings)


def create_sentinel_executor(
    state_owner: ExecutionStateOwner | None = None,
    settings: RuntimeSettings | None = None,
) -> AsyncRunExecutor:
    """Factory creating the SentinelRunExecutor for 07-A verification."""
    active_settings = settings or get_settings()
    owner = state_owner or create_execution_state_owner(active_settings)
    return SentinelRunExecutor(state_owner=owner, settings=active_settings)


def create_langgraph_executor(
    state_owner: ExecutionStateOwner | None = None,
    checkpointer: PostgresCheckpointSaver | None = None,
    model_caller: ModelCaller | None = None,
    input_loader: ExecutionInputLoader | None = None,
    result_stager: ResultStager | None = None,
    finalizer: ExecutionFinalizer | None = None,
    result_finalizer: ResultFinalizer | None = None,
    data_adapter: ExecutionDataAdapter | None = None,
    model_gateway: ModelGateway | None = None,
    model_session_factory: async_sessionmaker[AsyncSession] | None = None,
    settings: RuntimeSettings | None = None,
    knowledge: RunKnowledge | None = None,
    context_adapter: TextContextAdapter | TextContextRoutes | None = None,
    knowledge_compaction: KnowledgeCompaction | None = None,
) -> AsyncRunExecutor:
    """Factory creating the LangGraphRunExecutor for Step 07-B."""
    active_settings = settings or get_settings()
    validate_execution_configuration(active_settings)
    owner = state_owner or create_execution_state_owner(active_settings)
    saver = checkpointer or PostgresCheckpointSaver()
    return LangGraphRunExecutor(
        state_owner=owner,
        checkpointer=saver,
        model_caller=model_caller,
        input_loader=input_loader,
        result_stager=result_stager,
        finalizer=finalizer,
        result_finalizer=result_finalizer,
        data_adapter=data_adapter,
        model_gateway=model_gateway,
        model_session_factory=model_session_factory,
        settings=active_settings,
        knowledge=knowledge,
        context_adapter=context_adapter,
        knowledge_compaction=knowledge_compaction,
    )


class ReceiptWorkerExecutor:
    """Own per-execution network resources inside the worker's active event loop."""

    def __init__(self, tenant_id: str, workspace_id: str, settings: RuntimeSettings) -> None:
        self._tenant = UUID(tenant_id)
        self._workspace = UUID(workspace_id)
        self._settings = settings
        validate_execution_configuration(settings)
        version = settings.run_r1c_agent_version_id
        model = settings.run_r1c_model_config_id
        if (version is None) != (model is None):
            raise ValueError("R1-C requires both AgentVersion and model configuration IDs")
        if settings.environment not in {"development", "test"} and (
            version or model or settings.run_r1c_tokenizer_dir
        ):
            raise ValueError("Offline text pins require development/test")
        self._context_adapter = self._offline_adapter(
            version, model, settings.run_r1c_tokenizer_dir
        )
        # Provision an exact scope at composition; the resolver has no fallback.
        self._key = normalize_encryption_key(settings.run_execution_key)

    @staticmethod
    def _offline_adapter(
        version: UUID | None, model: UUID | None, directory: str
    ) -> TextContextAdapter | None:
        return (
            TextContextAdapter.offline(version, model, directory)
            if version is not None and model is not None
            else None
        )

    async def execute(self, command: ExecutionCommand) -> ExecutionDisposition:
        lease = command.lease_identity
        if (lease.tenant_id, lease.workspace_id) != (str(self._tenant), str(self._workspace)):
            raise ValueError("Worker execution scope mismatch")
        settings = self._settings
        keys = ScopedRuntimeKeyResolver(
            {
                (
                    "agent-runtime",
                    self._tenant,
                    self._workspace,
                    "runtime_execution",
                    settings.run_execution_key_id,
                ): self._key
            }
        )
        async with AsyncExitStack() as resources:
            resources.callback(keys.close)
            objects = create_object_store(settings)
            resources.push_async_callback(objects.aclose)
            receipts = EncryptedResponseStore(
                store=objects,
                bucket=settings.s3_bucket,
                key_resolver=keys,
                primary_key_id=settings.run_execution_key_id,
            )
            async with model_gateway_resources(
                settings, response_store=receipts, session_factory=get_session_factory()
            ) as gateway:
                knowledge = await resources.enter_async_context(
                    knowledge_resources(settings, get_session_factory(), objects, gateway)
                )
                owner = create_execution_state_owner(settings)
                executor = create_langgraph_executor(
                    state_owner=owner,
                    settings=settings,
                    checkpointer=PostgresCheckpointSaver(
                        key_resolver=keys, primary_key_id=settings.run_execution_key_id
                    ),
                    model_gateway=gateway,
                    model_session_factory=get_session_factory(),
                    context_adapter=TextContextRoutes(
                        gateway.r1c_profiles, gateway.remote_count_routes, gateway.counter_evidence
                    )
                    if settings.run_context_enabled
                    and gateway.r1c_profiles
                    and self._context_adapter is None
                    else self._context_adapter,
                    knowledge=knowledge,
                    knowledge_compaction=(
                        KnowledgeCompaction(knowledge, gateway, objects, settings)
                        if knowledge is not None
                        else None
                    ),
                    data_adapter=ExecutionDataAdapter(
                        RunDataService(object_store=objects, bucket=settings.s3_bucket),
                        scoped_session,
                        knowledge_enabled=knowledge is not None,
                    ),
                    result_finalizer=ResultFinalizer(
                        owner=owner,
                        receipts=receipts,
                        results=RunResultService(
                            session_factory=scoped_session,
                            unscoped_sessions=get_session_factory(),
                            object_store=objects,
                            bucket=settings.s3_bucket,
                            settings=settings,
                        ),
                    ),
                )
                return await executor.execute(command)


def create_receipt_worker_executor(
    tenant_id: str, workspace_id: str, settings: RuntimeSettings | None = None
) -> AsyncRunExecutor:
    """Compose the 07-C worker; terminal result activation remains the 07-D owner."""
    return ReceiptWorkerExecutor(tenant_id, workspace_id, settings or get_settings())


__all__ = [
    "AsyncRunExecutor",
    "ClaimedJobRecord",
    "ExecutionCommand",
    "ExecutionDisposition",
    "ExecutionDispositionType",
    "ExecutionGrant",
    "ExecutionRepository",
    "ExecutionStateOwner",
    "LangGraphRunExecutor",
    "LeaseIdentity",
    "LostLeaseError",
    "ModelCaller",
    "PostgresCheckpointSaver",
    "RunAlreadyTerminalError",
    "SentinelRunExecutor",
    "ToolRunProfile",
    "WorkerConfiguration",
    "build_execution_graph",
    "build_thread_id",
    "close_execution_resources",
    "compile_execution_graph",
    "create_execution_state_owner",
    "create_langgraph_executor",
    "create_receipt_worker_executor",
    "create_sentinel_executor",
    "get_worker_configuration",
    "parse_thread_id",
    "reclaim_run_leases",
    "validate_execution_configuration",
]
