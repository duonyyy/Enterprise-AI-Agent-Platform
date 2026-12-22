"""Local-only ingestion accounting. No run, fake principal or remote retry path."""

from __future__ import annotations

import asyncio
import hashlib
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID

from agent_contracts.manifest import canonicalize_json
from agent_contracts.model_contracts import ModelEmbeddingRequest, ModelEmbeddingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from .authority import IngestModelScope, ModelAuthority
from .budget import AdmissionEnvelope
from .budget_ledger import BudgetReservationRequest, PostgresModelBudgetLedger
from .errors import ModelPolicyDeniedError, ModelUnavailableError
from .ports import EmbeddingPort


async def embed_ingest(
    session: AsyncSession,
    request: ModelEmbeddingRequest,
    scope: IngestModelScope,
    *,
    authority: ModelAuthority,
    ledger: PostgresModelBudgetLedger,
    adapter: EmbeddingPort | None,
    timeout_seconds: float,
) -> ModelEmbeddingResponse:
    lease = scope.lease
    if (
        request.model_config_id is None
        or request.purpose != "passage"
        or (str(request.tenant_id), str(request.workspace_id))
        != (lease.tenant_id, lease.workspace_id)
    ):
        raise ModelPolicyDeniedError("Invalid ingestion embedding binding")
    if adapter is None:
        raise ModelUnavailableError("Embedding backend unavailable")
    async with asyncio.timeout(timeout_seconds):
        binding = await authority.authorize_ingest(session, scope, request.model_config_id)
        profile = binding.profile
        if (
            request.model_id != profile.model_id
            or profile.model_id != "intfloat/multilingual-e5-small"
            or not profile.capabilities.supports_embeddings
            or (
                profile.pricing is None
                or profile.pricing.cost_per_prompt_token_usd != 0
                or profile.pricing.cost_per_completion_token_usd != 0
            )
        ):
            raise ModelPolicyDeniedError("Explicit local zero embedding tariff required")
        await session.commit()
        tokens = await adapter.count_tokens(request)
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
        await authority.authorize_ingest(session, scope, request.model_config_id)
        request_hash = hashlib.sha256(
            canonicalize_json(
                {
                    **request.model_dump(mode="json"),
                    "job_id": lease.job_id,
                    "actor_id": str(scope.user_id),
                    "embedding_revision": "614241f622f53c4eeff9890bdc4f31cfecc418b3",
                }
            )
        ).hexdigest()
        reserved = await ledger.reserve(
            session,
            BudgetReservationRequest(
                request.tenant_id,
                request.workspace_id,
                "job",
                UUID(lease.job_id),
                request.model_config_id,
                str(request.request_id),
                request_hash,
                envelope,
                job_id=UUID(lease.job_id),
                expires_at=datetime.now(UTC) + timedelta(seconds=timeout_seconds + 30),
            ),
        )
        # Release ledger FK locks before the ingest owner rechecks its domain locks.
        await session.commit()
        await authority.authorize_ingest(session, scope, request.model_config_id)
        token = await ledger.local_ingest_dispatch(
            session,
            tenant_id=request.tenant_id,
            workspace_id=request.workspace_id,
            reservation_id=reserved.id,
            attempt_id=reserved.attempt_id,
            job_id=UUID(lease.job_id),
        )
        await session.commit()
        result = await adapter.embed(request)
        if (
            result.request_id != request.request_id
            or result.model_id != request.model_id
            or result.dimensions != 384
            or len(result.embeddings) != len(request.inputs)
            or result.usage.input_tokens != tokens
            or result.usage.output_tokens != 0
        ):
            raise ModelUnavailableError("Embedding result or measured usage mismatch")
        # Account for completed computation even if permission was revoked while it ran.
        await ledger.settle(
            session,
            tenant_id=request.tenant_id,
            workspace_id=request.workspace_id,
            reservation_id=reserved.id,
            attempt_id=reserved.attempt_id,
            dispatch_token=token,
            provider=profile.provider,
            model_id=profile.model_id,
            input_tokens=tokens,
            output_tokens=0,
            usage_source="estimated",
            cost_usd=Decimal(0),
        )
        await session.commit()
        await authority.authorize_ingest(session, scope, request.model_config_id)
        await session.commit()
        return result
