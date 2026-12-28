"""Internal user-session model boundary; short transactions, durable unknown outcomes."""

from __future__ import annotations

import asyncio
import hashlib
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import aclosing, asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

from agent_contracts.manifest import canonicalize_json
from agent_contracts.model_contracts import (
    ModelEmbeddingRequest,
    ModelEmbeddingResponse,
    ModelGenerationRequest,
    ModelGenerationResponse,
    ModelMessage,
    ModelPricing,
    ModelProfile,
    ModelStreamingDelta,
    ModelUsage,
    TokenMeasurement,
)
from platform_common.execution import LeaseIdentity
from platform_common.rls import set_rls_context
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from agent_runtime.auth import RuntimePrincipal
from agent_runtime.llm.authority import (
    IngestModelScope,
    ModelAuthority,
    ModelBinding,
    QueryModelScope,
)
from agent_runtime.llm.budget import (
    AdmissionEnvelope,
    calculate_admission_envelope,
    compute_settlement_cost,
)
from agent_runtime.llm.budget_ledger import (
    BudgetReservation,
    BudgetReservationRequest,
    PostgresModelBudgetLedger,
)
from agent_runtime.llm.errors import (
    IdempotencyConflictError,
    ModelContextTooLargeError,
    ModelOutcomeUnknownError,
    ModelPolicyDeniedError,
    ModelTimeoutError,
    ModelUnavailableError,
)
from agent_runtime.llm.ports import (
    ContextAdmissionPort,
    EmbeddingPort,
    GenerationPort,
    RemoteTokenCounter,
    StreamingPort,
    TokenProfilePort,
)
from agent_runtime.llm.request_measurement import measure_generation_request
from agent_runtime.llm.response_receipt import (
    ReceiptIdentity,
    ResponseReceiptPort,
    StagedReceipt,
)
from agent_runtime.llm.secrets import ScopedSecretResolver

logger = logging.getLogger(__name__)
Request = ModelGenerationRequest | ModelEmbeddingRequest
CLEANUP_TIMEOUT_SECONDS = 5.0


@dataclass(frozen=True)
class _Call:
    reservation: BudgetReservation
    dispatch_token: UUID
    binding: ModelBinding
    auth_header: str | None
    request_hash: str
    recovered_response: ModelGenerationResponse | None = None


class ModelGateway:
    async def measure_evidence_tokens(
        self,
        model_config_id: UUID,
        content: str,
        *,
        principal: RuntimePrincipal,
        run_id: UUID,
        job_id: UUID,
    ) -> int:
        """Measure evidence with the same token policy used by full model admission."""
        profile = self._authority.profile_for_measurement(model_config_id)
        if self._admitted_routes is not None and model_config_id not in self._admitted_routes:
            raise ModelContextTooLargeError("Unverified evidence route")
        if model_config_id in self.remote_count_routes:
            if self._session_factory is None:
                raise ModelUnavailableError("Scoped counting session unavailable")
            async with self._session_factory() as session:
                binding, secret_ref, _ = await self._authority.authorize(
                    session,
                    principal=principal,
                    tenant_id=UUID(principal.tenant_id),
                    workspace_id=UUID(principal.workspace_id),
                    caller_id=UUID(principal.user_id),
                    model_config_id=model_config_id,
                    run_id=run_id,
                    job_id=job_id,
                )
                await session.commit()
            measurement = await self._count_remote(
                binding, secret_ref, principal, [ModelMessage(role="user", content=content)]
            )
        else:
            measurement = self.local_token_profiler(model_config_id).measure(profile, content)
        if measurement.basis == "unknown" and model_config_id not in self.remote_count_routes:
            raise ModelContextTooLargeError("Verified evidence token profile required")
        return measurement.input_tokens

    async def _count_remote(
        self,
        binding: ModelBinding,
        secret_ref: str | None,
        principal: RuntimePrincipal,
        messages: list[ModelMessage],
    ) -> TokenMeasurement:
        if self._remote_counter is None or not secret_ref or not binding.endpoint_url:
            raise ModelUnavailableError("Scoped remote token counter unavailable")
        secret = self._secrets.resolve(
            "model-gateway", UUID(principal.tenant_id), UUID(principal.workspace_id), secret_ref
        )
        return await self._remote_counter.count(
            messages,
            model=binding.profile.model_id,
            endpoint=binding.endpoint_url,
            auth_header="Bearer " + secret.expose_secret(),
        )

    async def embed_query(
        self, session: AsyncSession, query: str, scope: QueryModelScope
    ) -> list[float]:
        from .query_embedding import embed_query

        try:
            async with asyncio.timeout(self._timeout):
                return await embed_query(
                    session,
                    query,
                    scope,
                    authority=self._authority,
                    ledger=self._ledger,
                    adapter=self._embedding,
                )
        except TimeoutError:
            raise ModelTimeoutError() from None

    async def embed_ingest(
        self,
        session: AsyncSession,
        request: ModelEmbeddingRequest,
        scope: IngestModelScope,
    ) -> ModelEmbeddingResponse:
        from .ingest_embedding import embed_ingest

        try:
            return await embed_ingest(
                session,
                request,
                scope,
                authority=self._authority,
                ledger=self._ledger,
                adapter=self._embedding,
                timeout_seconds=self._timeout,
            )
        except TimeoutError:
            raise ModelTimeoutError() from None

    def __init__(
        self,
        *,
        budget_ledger: PostgresModelBudgetLedger,
        secret_resolver: ScopedSecretResolver,
        token_profiler: TokenProfilePort,
        generation_adapter: GenerationPort | None,
        authority: ModelAuthority,
        streaming_adapter: StreamingPort | None = None,
        embedding_adapter: EmbeddingPort | None = None,
        timeout_seconds: float = 60,
        ready_capabilities: frozenset[str] = frozenset(),
        response_store: ResponseReceiptPort | None = None,
        session_factory: async_sessionmaker[AsyncSession] | None = None,
        remote_counter: RemoteTokenCounter | None = None,
        remote_count_routes: frozenset[UUID] = frozenset(),
        admitted_routes: frozenset[UUID] | None = None,
        route_profilers: dict[UUID, TokenProfilePort] | None = None,
        counter_evidence: dict[UUID, str] | None = None,
        r1c_profiles: dict[UUID, ModelProfile] | None = None,
        knowledge_compaction_profiles: dict[UUID, ModelProfile] | None = None,
    ) -> None:
        if not 0 < timeout_seconds <= 300:
            raise ValueError("Model timeout must be in (0, 300]")
        self._ledger = budget_ledger
        self._secrets = secret_resolver
        self._profiler = token_profiler
        self._route_profilers = dict(route_profilers or {})
        self.counter_evidence = dict(counter_evidence or {})
        self._generation = generation_adapter
        self._streaming = streaming_adapter
        self._embedding = embedding_adapter
        self._authority = authority
        self._timeout = timeout_seconds
        self._ready_capabilities = ready_capabilities
        self._response_store = response_store
        self._session_factory = session_factory
        self._remote_counter = remote_counter
        self.remote_count_routes = remote_count_routes
        self._admitted_routes = admitted_routes
        self.r1c_profiles = dict(r1c_profiles or {})
        self._context_profiles = self.r1c_profiles | (knowledge_compaction_profiles or {})
        self.knowledge_compaction_profiles = dict(knowledge_compaction_profiles or {})

    def local_token_profiler(self, model_config_id: UUID) -> TokenProfilePort:
        return self._route_profilers.get(model_config_id, self._profiler)

    @property
    def ready_capabilities(self) -> frozenset[str]:
        """Local startup readiness, not provider/billing verification."""
        return self._ready_capabilities

    async def _authorize(
        self,
        session: AsyncSession,
        request: Request,
        principal: RuntimePrincipal,
        run_id: UUID | None,
        job_id: UUID | None,
    ) -> tuple[ModelBinding, str | None, dict[str, Any]]:
        if request.model_config_id is None:
            raise ModelPolicyDeniedError("Model configuration is required")
        return await self._authority.authorize(
            session,
            principal=principal,
            tenant_id=request.tenant_id,
            workspace_id=request.workspace_id,
            caller_id=UUID(principal.user_id),
            model_config_id=request.model_config_id,
            run_id=run_id,
            job_id=job_id,
            embedding=isinstance(request, ModelEmbeddingRequest),
        )

    async def _commit_receipt(
        self,
        session: AsyncSession,
        request: Request,
        call: _Call,
        staged: StagedReceipt,
        known: bool,
    ) -> None:
        try:
            await session.commit()
            return
        except (SQLAlchemyError, OSError):
            # An exception cannot establish rollback: resolve on a new connection.
            await session.invalidate()
            if self._session_factory is None:
                raise ModelUnavailableError("Receipt commit is not confirmed") from None
        async with self._session_factory() as fresh:
            await set_rls_context(
                fresh, tenant_id=str(request.tenant_id), workspace_id=str(request.workspace_id)
            )
            row = (
                (
                    await fresh.execute(
                        text("""
                SELECT r.status,a.response_ref,a.response_sha256,a.response_size_bytes,a.response_key_id,
                       EXISTS(SELECT 1 FROM ops.model_usage u WHERE u.tenant_id=r.tenant_id
                         AND u.workspace_id=r.workspace_id AND u.reservation_id=r.id AND u.attempt_id=a.id) AS has_usage
                FROM ops.model_reservations r JOIN ops.model_attempts a
                  ON (a.tenant_id,a.workspace_id,a.reservation_id)=(r.tenant_id,r.workspace_id,r.id)
                WHERE r.tenant_id=:tenant AND r.workspace_id=:workspace AND r.id=:reservation
                  AND a.id=:attempt AND a.dispatch_token=:token
            """),
                        {
                            "tenant": request.tenant_id,
                            "workspace": request.workspace_id,
                            "reservation": call.reservation.id,
                            "attempt": call.reservation.attempt_id,
                            "token": call.dispatch_token,
                        },
                    )
                )
                .mappings()
                .one_or_none()
            )
            if (
                row is None
                or (
                    row["response_ref"],
                    row["response_sha256"],
                    row["response_size_bytes"],
                    row["response_key_id"],
                )
                != (staged.ref, staged.sha256, staged.size_bytes, staged.key_id)
                or row["status"] != ("settled" if known else "unknown")
                or (known and not row["has_usage"])
            ):
                raise ModelUnavailableError("Receipt commit is not confirmed")

    async def _check_worker_fence(
        self,
        session: AsyncSession,
        lease: LeaseIdentity,
        request: Request,
        run_id: UUID | None,
        job_id: UUID | None,
    ) -> datetime:
        """Fence releases and dispatches against the current active run/job lease."""
        if (lease.tenant_id, lease.workspace_id, lease.run_id, lease.job_id) != (
            str(request.tenant_id),
            str(request.workspace_id),
            str(run_id),
            str(job_id),
        ):
            raise ModelPolicyDeniedError("Worker lease scope mismatch")
        await set_rls_context(
            session, tenant_id=str(request.tenant_id), workspace_id=str(request.workspace_id)
        )
        params = {
            "tenant": request.tenant_id,
            "workspace": request.workspace_id,
            "run": run_id,
            "job": job_id,
            "worker": lease.leased_by,
            "token": UUID(lease.lease_token),
            "attempt": lease.attempt,
        }
        # Explicit run -> job lock ordering; evaluate the database clock only
        # after both lock waits, so an expired predicate cannot grant a lease.
        await session.execute(
            text("""SELECT id FROM runtime.runs WHERE tenant_id=:tenant
                AND workspace_id=:workspace AND id=:run FOR SHARE"""),
            params,
        )
        await session.execute(
            text("""SELECT id FROM runtime.jobs WHERE tenant_id=:tenant
                AND workspace_id=:workspace AND id=:job AND run_id=:run FOR SHARE"""),
            params,
        )
        valid = (
            await session.execute(
                text("""
            SELECT r.execution_deadline_at FROM runtime.runs r JOIN runtime.jobs j
              ON (j.tenant_id,j.workspace_id,j.run_id)=(r.tenant_id,r.workspace_id,r.id)
            WHERE r.tenant_id=:tenant AND r.workspace_id=:workspace AND r.id=:run
              AND r.status='running' AND r.execution_deadline_at > clock_timestamp()
              AND (r.authority_expires_at IS NULL OR r.authority_expires_at > clock_timestamp())
              AND j.id=:job AND j.status='leased' AND j.leased_by=:worker
              AND j.lease_token=:token AND j.attempt=:attempt AND j.leased_until > clock_timestamp()
        """),
                params,
            )
        ).scalar_one_or_none()
        if not isinstance(valid, datetime):
            raise ModelPolicyDeniedError("Worker lease or execution deadline expired")
        return valid

    async def _bind_model_step(
        self,
        session: AsyncSession,
        request: Request,
        lease: LeaseIdentity,
        reservation: BudgetReservation,
        request_hash: str,
    ) -> None:
        """Pin all claim attempts of this occurrence to the original ledger identity."""
        run_id = UUID(str(lease.run_id))
        conflict = (
            await session.execute(
                text("""
            SELECT id FROM runtime.run_steps WHERE tenant_id=:tenant
              AND workspace_id=:workspace AND run_id=:run AND step_key='generate_answer'
              AND model_request_id IS NOT NULL
              AND (model_request_id<>:request OR model_request_sha256<>:hash
                   OR model_reservation_id<>:reservation OR model_attempt_id<>:attempt)
            LIMIT 1
        """),
                {
                    "tenant": request.tenant_id,
                    "workspace": request.workspace_id,
                    "run": run_id,
                    "request": request.request_id,
                    "hash": request_hash,
                    "reservation": reservation.id,
                    "attempt": reservation.attempt_id,
                },
            )
        ).scalar_one_or_none()
        if conflict is not None:
            raise IdempotencyConflictError("Logical step model identity changed")
        step = (
            await session.execute(
                text("""
            INSERT INTO runtime.run_steps
                (tenant_id,workspace_id,run_id,step_key,attempt,status,model_request_id,
                 model_request_sha256,model_reservation_id,model_attempt_id)
            VALUES (:tenant,:workspace,:run,'generate_answer',:claim_attempt,'running',:request,
                    :hash,:reservation,:attempt)
            ON CONFLICT (tenant_id,workspace_id,run_id,step_key,attempt) DO UPDATE
            SET model_request_id=EXCLUDED.model_request_id,
                model_request_sha256=EXCLUDED.model_request_sha256,
                model_reservation_id=EXCLUDED.model_reservation_id,
                model_attempt_id=EXCLUDED.model_attempt_id
            WHERE (run_steps.model_request_id IS NULL OR
                  (run_steps.model_request_id=EXCLUDED.model_request_id AND
                   run_steps.model_request_sha256=EXCLUDED.model_request_sha256))
              AND (run_steps.model_reservation_id IS NULL OR
                  (run_steps.model_reservation_id=EXCLUDED.model_reservation_id AND
                   run_steps.model_attempt_id=EXCLUDED.model_attempt_id))
            RETURNING id
        """),
                {
                    "tenant": request.tenant_id,
                    "workspace": request.workspace_id,
                    "run": run_id,
                    "request": request.request_id,
                    "hash": request_hash,
                    "reservation": reservation.id,
                    "attempt": reservation.attempt_id,
                    "claim_attempt": lease.attempt,
                },
            )
        ).scalar_one_or_none()
        if step is None:
            raise IdempotencyConflictError("Logical step model identity changed")

    @asynccontextmanager
    async def _attempt(
        self,
        session: AsyncSession,
        request: Request,
        binding: ModelBinding,
        envelope: AdmissionEnvelope,
        principal: RuntimePrincipal,
        run_id: UUID | None,
        job_id: UUID | None,
        lease: LeaseIdentity | None = None,
    ) -> AsyncIterator[_Call]:
        assert request.model_config_id is not None
        payload = request.model_dump(mode="json", exclude={"deadline"})
        payload.update(actor_id=principal.user_id, run_id=str(run_id), job_id=str(job_id))
        request_hash = hashlib.sha256(canonicalize_json(payload)).hexdigest()
        if lease is not None:
            # Acquire run/job before ledger locks. A stale worker cannot even
            # reserve new budget; accounting after dispatch is a separate path.
            await self._authorize(session, request, principal, run_id, job_id)
            await self._check_worker_fence(session, lease, request, run_id, job_id)
        reservation = await self._ledger.reserve(
            session,
            BudgetReservationRequest(
                tenant_id=request.tenant_id,
                workspace_id=request.workspace_id,
                caller_kind="user",
                caller_id=UUID(principal.user_id),
                model_config_id=request.model_config_id,
                operation_key=str(request.request_id),
                request_hash=request_hash,
                envelope=envelope,
                run_id=run_id,
                job_id=job_id,
                expires_at=datetime.now(UTC) + timedelta(seconds=self._timeout + 30),
            ),
        )
        if lease is not None:
            try:
                await self._bind_model_step(session, request, lease, reservation, request_hash)
            except (IdempotencyConflictError, SQLAlchemyError):
                # A rejected new key must not leave an admitted reservation in
                # the caller's transaction for an accidental later commit.
                await session.rollback()
                raise
        await session.commit()
        token: UUID | None = None
        if reservation.replayed and reservation.status == "settled" and lease is not None:
            if self._response_store is None or run_id is None or job_id is None:
                raise ModelUnavailableError("Receipt storage is unavailable")
            await self._authorize(session, request, principal, run_id, job_id)
            await self._check_worker_fence(session, lease, request, run_id, job_id)
            row = (
                (
                    await session.execute(
                        text("""
                SELECT response_ref,response_sha256,response_size_bytes,response_key_id,dispatch_token
                FROM ops.model_attempts WHERE tenant_id=:tenant AND workspace_id=:workspace
                  AND reservation_id=:reservation AND id=:attempt AND status='settled'
            """),
                        {
                            "tenant": request.tenant_id,
                            "workspace": request.workspace_id,
                            "reservation": reservation.id,
                            "attempt": reservation.attempt_id,
                        },
                    )
                )
                .mappings()
                .one_or_none()
            )
            if row is None or any(
                row[key] is None
                for key in (
                    "response_ref",
                    "response_sha256",
                    "response_size_bytes",
                    "response_key_id",
                    "dispatch_token",
                )
            ):
                raise ModelUnavailableError("Settled response receipt is unavailable")
            staged = StagedReceipt(
                row["response_ref"],
                row["response_sha256"],
                row["response_size_bytes"],
                row["response_key_id"],
            )
            token = row["dispatch_token"]
            await session.commit()
            identity = ReceiptIdentity(
                request.tenant_id,
                request.workspace_id,
                run_id,
                job_id,
                request.request_id,
                request_hash,
                reservation.id,
                reservation.attempt_id,
            )
            response = await self._response_store.read(identity, staged)
            if (
                response.usage.usage_source == "unknown"
                or response.usage.input_tokens is None
                or response.usage.output_tokens is None
            ):
                raise ModelOutcomeUnknownError()
            await self._authorize(session, request, principal, run_id, job_id)
            await self._check_worker_fence(session, lease, request, run_id, job_id)
            await session.commit()
            yield _Call(reservation, token, binding, None, request_hash, response)
            return
        if (
            reservation.replayed
            and lease is not None
            and reservation.status in {"dispatched", "unknown"}
        ):
            await self._authorize(session, request, principal, run_id, job_id)
            await self._check_worker_fence(session, lease, request, run_id, job_id)
            if reservation.status == "dispatched":
                token = (
                    await session.execute(
                        text("""
                    SELECT dispatch_token FROM ops.model_attempts
                    WHERE tenant_id=:tenant AND workspace_id=:workspace
                      AND reservation_id=:reservation AND id=:attempt AND status='dispatched'
                """),
                        {
                            "tenant": request.tenant_id,
                            "workspace": request.workspace_id,
                            "reservation": reservation.id,
                            "attempt": reservation.attempt_id,
                        },
                    )
                ).scalar_one_or_none()
                if token is None:
                    raise ModelUnavailableError("Attempt state changed during recovery")
                await self._ledger.mark_unknown(
                    session,
                    tenant_id=request.tenant_id,
                    workspace_id=request.workspace_id,
                    reservation_id=reservation.id,
                    attempt_id=reservation.attempt_id,
                    dispatch_token=token,
                )
            await session.commit()
            raise ModelOutcomeUnknownError()
        if reservation.replayed and not (lease is not None and reservation.status == "reserved"):
            raise IdempotencyConflictError(
                "Operation already admitted; inspect its durable receipt"
            )
        finished = False
        failed = False
        unresolved = False
        try:
            current, secret_ref, _ = await self._authorize(
                session, request, principal, run_id, job_id
            )
            if current != binding:
                raise ModelPolicyDeniedError("Model routing changed")
            header = None
            if secret_ref:
                secret = self._secrets.resolve(
                    "model-gateway", request.tenant_id, request.workspace_id, secret_ref
                )
                header = f"Bearer {secret.expose_secret()}"
            if lease is not None:
                await self._check_worker_fence(session, lease, request, run_id, job_id)
            token = await self._ledger.mark_dispatched(
                session,
                tenant_id=request.tenant_id,
                workspace_id=request.workspace_id,
                reservation_id=reservation.id,
                attempt_id=reservation.attempt_id,
            )
            await session.commit()
            yield _Call(reservation, token, binding, header, request_hash)
            finished = True
        except Exception:
            failed = True
            raise
        finally:
            if not finished:
                try:
                    async with asyncio.timeout(CLEANUP_TIMEOUT_SECONDS):
                        await session.rollback()
                        if token is None and not reservation.replayed and lease is None:
                            await self._ledger.release_before_dispatch(
                                session,
                                tenant_id=request.tenant_id,
                                workspace_id=request.workspace_id,
                                reservation_id=reservation.id,
                            )
                        elif token is not None:
                            await set_rls_context(
                                session,
                                tenant_id=str(request.tenant_id),
                                workspace_id=str(request.workspace_id),
                            )
                            state: str = (
                                await session.execute(
                                    text(
                                        "SELECT status FROM ops.model_reservations WHERE tenant_id=:tenant "
                                        "AND workspace_id=:workspace AND id=:id"
                                    ),
                                    {
                                        "tenant": request.tenant_id,
                                        "workspace": request.workspace_id,
                                        "id": reservation.id,
                                    },
                                )
                            ).scalar_one()
                            unresolved = state in {"dispatched", "unknown"}
                            if state == "dispatched":
                                await self._ledger.mark_unknown(
                                    session,
                                    tenant_id=request.tenant_id,
                                    workspace_id=request.workspace_id,
                                    reservation_id=reservation.id,
                                    attempt_id=reservation.attempt_id,
                                    dispatch_token=token,
                                )
                        await session.commit()
                except (Exception, asyncio.CancelledError):  # noqa: BLE001
                    logger.error("Model cleanup unavailable; durable reservation retained")
                    # Do not retry rollback outside the bounded cleanup context.
                    # Keep the durable reservation for recovery; caller owns disposal.
                    unresolved = token is not None
                if failed and unresolved and lease is not None:
                    # Once dispatched, lack of confirmed durable evidence is not
                    # an ordinary retryable infrastructure error. Cancellation
                    # itself still propagates; stale workers cannot terminalize.
                    raise ModelOutcomeUnknownError() from None

    async def _settle(
        self,
        session: AsyncSession,
        request: Request,
        call: _Call,
        usage: ModelUsage,
        *,
        commit: bool = True,
    ) -> None:
        if (
            usage.usage_source == "unknown"
            or usage.input_tokens is None
            or usage.output_tokens is None
        ):
            raise ModelUnavailableError("Usage unavailable; reconciliation required")
        await set_rls_context(
            session, tenant_id=str(request.tenant_id), workspace_id=str(request.workspace_id)
        )
        snapshot: dict[str, str] = (
            await session.execute(
                text(
                    "SELECT pricing_snapshot FROM ops.model_reservations "
                    "WHERE tenant_id=:tenant AND workspace_id=:workspace AND id=:id"
                ),
                {
                    "tenant": request.tenant_id,
                    "workspace": request.workspace_id,
                    "id": call.reservation.id,
                },
            )
        ).scalar_one()
        try:
            pricing = ModelPricing.model_validate(
                {
                    "pricingVersion": snapshot["pricing_version"],
                    "costPerPromptTokenUsd": Decimal(snapshot["cost_per_prompt_token_usd"]),
                    "costPerCompletionTokenUsd": Decimal(snapshot["cost_per_completion_token_usd"]),
                }
            )
            cost = compute_settlement_cost(
                pricing, usage.input_tokens, usage.output_tokens, usage.usage_source
            )
        except (ArithmeticError, KeyError, TypeError, ValueError):
            raise ModelUnavailableError("Invalid reservation pricing snapshot") from None
        if cost is None:
            raise ModelUnavailableError("Settlement price unavailable")
        await self._ledger.settle(
            session,
            tenant_id=request.tenant_id,
            workspace_id=request.workspace_id,
            reservation_id=call.reservation.id,
            attempt_id=call.reservation.attempt_id,
            dispatch_token=call.dispatch_token,
            provider=call.binding.profile.provider,
            model_id=call.binding.profile.model_id,
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
            usage_source=usage.usage_source,
            cost_usd=cost,
        )
        if commit:
            await session.commit()

    def _duration(self, request: Request) -> float:
        deadline = request.deadline if isinstance(request, ModelGenerationRequest) else None
        if deadline is None:
            return self._timeout
        if deadline.tzinfo is None:
            raise ModelPolicyDeniedError("Deadline must include timezone")
        remaining = min(self._timeout, (deadline - datetime.now(UTC)).total_seconds())
        if remaining <= 0:
            raise ModelTimeoutError("Deadline expired before dispatch")
        return remaining

    async def _admit_text(
        self,
        binding: ModelBinding,
        secret_ref: str | None,
        request: ModelGenerationRequest,
        admission: ContextAdmissionPort,
        total: int | None,
    ) -> int:
        if self._remote_counter is None or not secret_ref or not binding.endpoint_url:
            raise ModelUnavailableError("Remote counting unavailable")
        secret = self._secrets.resolve(
            "model-gateway", request.tenant_id, request.workspace_id, secret_ref
        )
        count = await self._remote_counter.count_native(
            request.messages,
            model=binding.profile.model_id,
            endpoint=binding.endpoint_url,
            auth_header="Bearer " + secret.expose_secret(),
        )
        admission.admit_native(count, total, self._remote_counter.framing_reserve)
        logger.info(
            "R1-C request=%s native_tokens=%d framing_reserve=%d",
            request.request_id,
            count,
            self._remote_counter.framing_reserve,
        )
        return count + self._remote_counter.framing_reserve

    async def _prepare(
        self,
        session: AsyncSession,
        request: ModelGenerationRequest,
        principal: RuntimePrincipal,
        run_id: UUID | None,
        job_id: UUID | None,
        *,
        stream: bool = False,
        total_token_limit: int | None = None,
        lease: LeaseIdentity | None = None,
        context_admission: ContextAdmissionPort | None = None,
    ) -> tuple[ModelGenerationRequest, ModelBinding, AdmissionEnvelope]:
        binding, secret_ref, settings = await self._authorize(
            session, request, principal, run_id, job_id
        )
        if lease is not None:
            pinned_deadline = await self._check_worker_fence(
                session, lease, request, run_id, job_id
            )
            request = request.model_copy(
                update={
                    "deadline": min(request.deadline, pinned_deadline)
                    if request.deadline
                    else pinned_deadline
                }
            )
        if binding.endpoint_url is None:
            raise ModelPolicyDeniedError("Generation requires a provisioned HTTP route")
        profile = binding.profile
        if (request.requested_provider, request.requested_model) != (
            profile.provider,
            profile.model_id,
        ):
            raise ModelPolicyDeniedError("Requested model identity does not match")
        if request.settings and request.settings != settings:
            raise ModelPolicyDeniedError("Settings must match the published snapshot")
        fmt = settings.get("response_format")
        if request.response_format is not None and request.response_format != fmt:
            raise ModelPolicyDeniedError("Response format must match the published snapshot")
        uses_tools = bool(request.tools) or any(
            message.role == "tool" or message.tool_calls or message.tool_call_id
            for message in request.messages
        )
        if (uses_tools and not profile.capabilities.supports_tools) or (
            fmt and not profile.capabilities.supports_json_schema
        ):
            raise ModelPolicyDeniedError("Unsupported model capability")
        if stream and (not profile.capabilities.supports_stream or self._streaming is None):
            raise ModelPolicyDeniedError("Streaming is unavailable")
        if context_admission is not None:
            if (
                stream
                or fmt
                or request.tools
                or self._context_profiles.get(request.model_config_id) != profile
            ):
                raise ModelPolicyDeniedError("Unsupported R1-C turn")
            context_admission.validate_request(request, total_token_limit)
        if (
            self._admitted_routes is not None
            and request.model_config_id not in self._admitted_routes
        ):
            raise ModelPolicyDeniedError("Verified counting profile is required")
        remote = request.model_config_id in self.remote_count_routes
        if remote and (request.tools or fmt or stream):
            raise ModelPolicyDeniedError("Remote counter requires a text envelope")
        if context_admission is not None and remote:
            await session.commit()
            measured = await self._admit_text(
                binding, secret_ref, request, context_admission, total_token_limit
            )
        else:
            # Include roles, names, tool IDs and schema, not just message content.
            if remote:
                await session.commit()
                measurement = await self._count_remote(
                    binding, secret_ref, principal, request.messages
                )
            else:
                measurement = measure_generation_request(
                    self.local_token_profiler(request.model_config_id), profile, request, fmt
                )
            if measurement.basis == "unknown" and not remote:
                raise ModelPolicyDeniedError("Verified counting profile is required")
            measured = measurement.input_tokens
            if context_admission is not None:
                if (
                    measurement.basis != "validated_upper_bound"
                    or measurement.profile_revision != profile.schema_version
                ):
                    raise ModelPolicyDeniedError("Verified model counter required")
                context_admission.admit_native(measured, total_token_limit, 0)

        requested_output = settings.get("max_output_tokens")
        if context_admission is not None:
            requested_output = requested_output or profile.context_limits.max_output_tokens
        elif total_token_limit is not None:
            if type(total_token_limit) is not int or total_token_limit <= measured:
                raise ModelContextTooLargeError("Mandatory context exhausts the run token budget")
            requested_output = min(
                requested_output or profile.context_limits.max_output_tokens,
                total_token_limit - measured,
            )
        envelope = calculate_admission_envelope(profile, measured, requested_output)
        if measured > profile.calculate_allowance(output_reserve=envelope.max_output_tokens):
            raise ModelContextTooLargeError()
        if context_admission is not None and envelope.max_output_tokens != requested_output:
            raise ModelPolicyDeniedError("R1-C output reserve changed")
        request = request.model_copy(
            deep=True,
            update={
                "settings": {**settings, "max_output_tokens": envelope.max_output_tokens},
                "response_format": fmt,
            },
        )
        await session.commit()
        return request, binding, envelope

    async def generate(
        self,
        session: AsyncSession,
        request: ModelGenerationRequest,
        *,
        principal: RuntimePrincipal,
        run_id: UUID | None = None,
        job_id: UUID | None = None,
        total_token_limit: int | None = None,
        lease: LeaseIdentity | None = None,
        context_check: Callable[[], Awaitable[None]] | None = None,
        context_admission: ContextAdmissionPort | None = None,
    ) -> ModelGenerationResponse:
        if context_admission is not None:
            context_admission.validate_request(request, total_token_limit)
            if (
                request.model_config_id not in self._context_profiles
                or lease is None
                or context_check is None
                or request.tenant_id != UUID(principal.tenant_id)
                or request.workspace_id != UUID(principal.workspace_id)
                or str(run_id) != lease.run_id
                or str(job_id) != lease.job_id
            ):
                raise ModelUnavailableError("R1-C dispatch disabled")

        if lease is not None and self._response_store is None:
            raise ModelUnavailableError("Worker receipt storage is unavailable")
        try:
            async with asyncio.timeout(self._duration(request)) as deadline_guard:
                # Remote token counting releases the same document text as
                # generation, so it needs the source recheck before _prepare too.
                if (
                    context_check is not None
                    and request.model_config_id in self.remote_count_routes
                ):
                    await context_check()
                request, binding, envelope = await self._prepare(
                    session,
                    request,
                    principal,
                    run_id,
                    job_id,
                    total_token_limit=total_token_limit,
                    context_admission=context_admission,
                    lease=lease,
                )
                if lease is not None:
                    current_limit = deadline_guard.when()
                    assert current_limit is not None
                    deadline_guard.reschedule(
                        min(
                            current_limit,
                            asyncio.get_running_loop().time() + self._duration(request),
                        )
                    )
                if self._generation is None:
                    raise ModelUnavailableError("Generation is not configured")
                async with self._attempt(
                    session, request, binding, envelope, principal, run_id, job_id, lease
                ) as call:
                    if context_check is not None:
                        await context_check()
                    if call.recovered_response is not None:
                        return call.recovered_response
                    response = await self._generation.generate(
                        request, auth_header=call.auth_header, endpoint_url=binding.endpoint_url
                    )
                    if (
                        self._response_store is not None
                        and run_id is not None
                        and job_id is not None
                    ):
                        identity = ReceiptIdentity(
                            tenant_id=request.tenant_id,
                            workspace_id=request.workspace_id,
                            run_id=run_id,
                            job_id=job_id,
                            request_id=request.request_id,
                            request_sha256=call.request_hash,
                            reservation_id=call.reservation.id,
                            attempt_id=call.reservation.attempt_id,
                        )
                        staged = await self._response_store.stage(identity, response)
                        usage = response.usage
                        known = (
                            usage.usage_source != "unknown"
                            and usage.input_tokens is not None
                            and usage.output_tokens is not None
                        )
                        if known:
                            await self._settle(session, request, call, usage, commit=False)
                        else:
                            await self._ledger.mark_unknown(
                                session,
                                tenant_id=request.tenant_id,
                                workspace_id=request.workspace_id,
                                reservation_id=call.reservation.id,
                                attempt_id=call.reservation.attempt_id,
                                dispatch_token=call.dispatch_token,
                            )
                        await self._ledger.attach_response_receipt(
                            session,
                            tenant_id=request.tenant_id,
                            workspace_id=request.workspace_id,
                            reservation_id=call.reservation.id,
                            attempt_id=call.reservation.attempt_id,
                            dispatch_token=call.dispatch_token,
                            response_ref=staged.ref,
                            response_sha256=staged.sha256,
                            response_size_bytes=staged.size_bytes,
                            response_key_id=staged.key_id,
                        )
                        await self._commit_receipt(session, request, call, staged, known)
                        if not known:
                            if lease is not None:
                                raise ModelOutcomeUnknownError()
                            raise ModelUnavailableError(
                                "Usage unavailable; reconciliation required"
                            )
                    else:
                        await self._settle(session, request, call, response.usage)
                    await self._authorize(session, request, principal, run_id, job_id)
                    if lease is not None:
                        await self._check_worker_fence(session, lease, request, run_id, job_id)
                    await session.commit()
                    if context_check is not None:
                        await context_check()
                    return response
        except TimeoutError:
            raise ModelTimeoutError() from None

    async def stream(
        self,
        session: AsyncSession,
        request: ModelGenerationRequest,
        *,
        principal: RuntimePrincipal,
        run_id: UUID | None = None,
        job_id: UUID | None = None,
    ) -> AsyncIterator[ModelStreamingDelta]:
        # Buffer until completion/validation. Knowledge ACL policy is a separate
        # owner; this boundary never exposes raw partial provider output.
        try:
            async with asyncio.timeout(self._duration(request)):
                request, binding, envelope = await self._prepare(
                    session, request, principal, run_id, job_id, stream=True
                )
                assert self._streaming is not None
                async with self._attempt(
                    session, request, binding, envelope, principal, run_id, job_id
                ) as call:
                    buffered: list[ModelStreamingDelta] = []
                    size = 0
                    final: ModelStreamingDelta | None = None
                    async with aclosing(
                        self._streaming.stream(
                            request, auth_header=call.auth_header, endpoint_url=binding.endpoint_url
                        )
                    ) as source:
                        while True:
                            next_delta = asyncio.create_task(anext(source))
                            try:
                                while not next_delta.done():
                                    done, _ = await asyncio.wait({next_delta}, timeout=2.0)
                                    if not done:
                                        await self._authorize(
                                            session, request, principal, run_id, job_id
                                        )
                                        await session.commit()
                                try:
                                    delta = next_delta.result()
                                except StopAsyncIteration:
                                    break
                            finally:
                                if not next_delta.done():
                                    next_delta.cancel()
                                await asyncio.gather(next_delta, return_exceptions=True)
                            if (
                                delta.sequence != len(buffered)
                                or delta.request_id != request.request_id
                                or final is not None
                                or delta.delta_type == "error"
                            ):
                                raise ModelUnavailableError("Invalid stream ordering or outcome")
                            size += len(delta.model_dump_json().encode())
                            if size > 1_048_576 or len(buffered) >= 8192:
                                raise ModelUnavailableError("Stream buffer limit exceeded")
                            buffered.append(delta)
                            if delta.delta_type == "finish":
                                final = delta
                    if final is None or final.usage is None:
                        raise ModelUnavailableError("Stream completion or usage unavailable")
                    await self._settle(session, request, call, final.usage)
            # Never leave an asyncio timeout attached to the consumer task while
            # this async generator is suspended at yield.
            for delta in buffered:
                await self._authorize(session, request, principal, run_id, job_id)
                await session.commit()
                yield delta
        except TimeoutError:
            raise ModelTimeoutError() from None

    async def embed(
        self,
        session: AsyncSession,
        request: ModelEmbeddingRequest,
        *,
        principal: RuntimePrincipal,
        run_id: UUID | None = None,
        job_id: UUID | None = None,
    ) -> ModelEmbeddingResponse:
        try:
            async with asyncio.timeout(self._timeout):
                binding, _, _ = await self._authorize(session, request, principal, run_id, job_id)
                profile = binding.profile
                if (
                    not profile.capabilities.supports_embeddings
                    or self._embedding is None
                    or request.model_id != profile.model_id
                ):
                    raise ModelPolicyDeniedError("Embedding model is unavailable")
                # Explicit local tariff: zero provider bill does not mean CPU/RAM
                # cost is zero. Token usage comes from the actual E5 tokenizer.
                if (
                    profile.pricing is None
                    or profile.pricing.cost_per_prompt_token_usd != 0
                    or profile.pricing.cost_per_completion_token_usd != 0
                ):
                    raise ModelPolicyDeniedError(
                        "Local embedding requires explicit zero provider tariff"
                    )
                await session.commit()
                tokens = await self._embedding.count_tokens(request)
                envelope = AdmissionEnvelope(
                    tokens,
                    0,
                    tokens,
                    Decimal(0),
                    profile.pricing.pricing_version,
                    Decimal(0),
                    Decimal(0),
                    {
                        "pricing_version": profile.pricing.pricing_version,
                        "cost_per_prompt_token_usd": "0",
                        "cost_per_completion_token_usd": "0",
                    },
                )
                await session.commit()
                async with self._attempt(
                    session, request, binding, envelope, principal, run_id, job_id
                ) as call:
                    response = await self._embedding.embed(request)
                    if response.usage.input_tokens != tokens:
                        raise ModelUnavailableError("Embedding tokenizer usage mismatch")
                    await self._settle(session, request, call, response.usage)
                    await self._authorize(session, request, principal, run_id, job_id)
                    await session.commit()
                    return response
        except TimeoutError:
            raise ModelTimeoutError() from None
