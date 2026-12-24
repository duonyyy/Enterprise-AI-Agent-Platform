"""One authenticated Knowledge query, one durable local-only dispatch."""

import asyncio
import hashlib
from decimal import Decimal
from uuid import uuid4

from agent_contracts.manifest import canonicalize_json
from agent_contracts.model_contracts import ModelEmbeddingRequest
from platform_common.e5_identity import EMBEDDING_DIMENSIONS, EMBEDDING_MODEL, EMBEDDING_REVISION
from sqlalchemy.ext.asyncio import AsyncSession

from .authority import ModelAuthority, QueryModelScope
from .budget import AdmissionEnvelope
from .budget_ledger import BudgetReservationRequest, PostgresModelBudgetLedger
from .errors import ModelOutcomeUnknownError, ModelUnavailableError
from .ports import EmbeddingPort


async def embed_query(
    session: AsyncSession,
    query: str,
    scope: QueryModelScope,
    *,
    authority: ModelAuthority,
    ledger: PostgresModelBudgetLedger,
    adapter: EmbeddingPort | None,
) -> list[float]:
    if adapter is None:
        raise ModelUnavailableError("E5 unavailable")
    request = ModelEmbeddingRequest(
        request_id=scope.request_id or uuid4(),
        tenant_id=scope.tenant_id,
        workspace_id=scope.workspace_id,
        model_config_id=scope.model_config_id,
        model_id=EMBEDDING_MODEL,
        inputs=[query],
        purpose="query",
    )
    profile = (await authority.authorize_query(session, scope)).profile
    price = profile.pricing
    if (
        profile.model_id != EMBEDDING_MODEL
        or not profile.capabilities.supports_embeddings
        or price is None
        or price.cost_per_prompt_token_usd != 0
        or price.cost_per_completion_token_usd != 0
    ):
        raise ModelUnavailableError("Explicit local zero embedding tariff required")
    await session.commit()
    try:
        tokens = await adapter.count_tokens(request)
    except RuntimeError:
        raise ModelUnavailableError("E5 tokenizer unavailable") from None
    zero = Decimal(0)
    envelope = AdmissionEnvelope(
        tokens,
        0,
        tokens,
        zero,
        price.pricing_version,
        zero,
        zero,
        {
            "pricing_version": price.pricing_version,
            "cost_per_prompt_token_usd": "0",
            "cost_per_completion_token_usd": "0",
        },
    )
    digest = hashlib.sha256(
        canonicalize_json(
            {
                **request.model_dump(mode="json"),
                "actor": str(scope.user_id),
                "base": str(scope.base_id),
                "revision": EMBEDDING_REVISION,
            }
        )
    ).hexdigest()
    await authority.authorize_query(session, scope)
    reserved = await ledger.reserve(
        session,
        BudgetReservationRequest(
            scope.tenant_id,
            scope.workspace_id,
            "user",
            scope.user_id,
            scope.model_config_id,
            f"knowledge-query:{request.request_id}",
            digest,
            envelope,
            query_base_id=scope.base_id,
            run_id=scope.run_id,
            job_id=scope.job_id,
        ),
    )
    if reserved.replayed:
        await session.commit()
        if reserved.status != "settled":
            # An interrupted query is not permission to open another attempt.
            raise ModelOutcomeUnknownError()
        # E5 is pure, pinned, local and explicitly zero-priced. Recompute its
        # vector after a pre-checkpoint crash without another ledger dispatch/usage.
        result = await adapter.embed(request)
        if (
            result.request_id != request.request_id
            or result.model_id != EMBEDDING_MODEL
            or result.dimensions != EMBEDDING_DIMENSIONS
            or len(result.embeddings) != 1
            or result.usage.input_tokens != tokens
            or result.usage.output_tokens != 0
        ):
            raise ModelUnavailableError("E5 replay result mismatch")
        await scope.revalidate()
        return result.embeddings[0]
    ids = {
        "tenant_id": scope.tenant_id,
        "workspace_id": scope.workspace_id,
        "reservation_id": reserved.id,
        "attempt_id": reserved.attempt_id,
    }
    token = await ledger.mark_dispatched(
        session,
        tenant_id=scope.tenant_id,
        workspace_id=scope.workspace_id,
        reservation_id=reserved.id,
        attempt_id=reserved.attempt_id,
    )
    await session.commit()
    try:
        result = await adapter.embed(request)
        if (
            result.request_id != request.request_id
            or result.model_id != EMBEDDING_MODEL
            or result.dimensions != EMBEDDING_DIMENSIONS
            or len(result.embeddings) != 1
            or result.usage.input_tokens != tokens
            or result.usage.output_tokens != 0
        ):
            raise ModelUnavailableError("E5 result mismatch")
    except (Exception, asyncio.CancelledError):
        await ledger.mark_unknown(session, **ids, dispatch_token=token)
        await session.commit()
        raise
    await ledger.settle(
        session,
        **ids,
        dispatch_token=token,
        provider="local",
        model_id=EMBEDDING_MODEL,
        input_tokens=tokens,
        output_tokens=0,
        usage_source="estimated",
        cost_usd=zero,
    )
    await session.commit()
    await scope.revalidate()
    return result.embeddings[0]
