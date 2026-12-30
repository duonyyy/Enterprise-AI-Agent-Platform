"""Verify durable END intent and receipts before the state owner's terminal transaction."""

from typing import Any
from uuid import UUID

from agent_contracts.document_qa import KnowledgeContext
from platform_common.approval_lifecycle import PROFILE
from platform_common.execution import ExecutionCommand, ExecutionDisposition, LeaseIdentity
from sqlalchemy import text

from agent_runtime.application.execution.knowledge import evidence_provenance
from agent_runtime.application.execution.state_owner import ExecutionStateOwner
from agent_runtime.application.run_data_service import RunDataService
from agent_runtime.application.run_result import (
    ResultPointer,
    VerifiedFinalization,
    VerifiedToolFinalization,
)
from agent_runtime.application.run_result_service import RunResultService
from agent_runtime.auth import RuntimePrincipal
from agent_runtime.engines.langgraph.state import AgentRunState, build_model_request_id
from agent_runtime.llm.response_receipt import ReceiptIdentity, ResponseReceiptPort, StagedReceipt
from agent_runtime.persistence.checkpoint_saver import PostgresCheckpointSaver, build_thread_id
from agent_runtime.tools import ToolDispatcher
from agent_runtime.tools.receipts import VerifiedToolReceipt


class ResultFinalizer:
    def __init__(
        self,
        *,
        owner: ExecutionStateOwner,
        results: RunResultService,
        receipts: ResponseReceiptPort,
    ) -> None:
        self.owner = owner
        self.results = results
        self.receipts = receipts

    async def finalize(
        self,
        command: ExecutionCommand,
        state: AgentRunState,
        principal: RuntimePrincipal,
        saver: PostgresCheckpointSaver,
    ) -> ExecutionDisposition:
        lease = command.lease_identity
        run = str(lease.run_id)
        if (
            state.get("tenant_id"),
            state.get("workspace_id"),
            state.get("run_id"),
            state.get("job_id"),
        ) != (
            lease.tenant_id,
            lease.workspace_id,
            lease.run_id,
            lease.job_id,
        ) or (principal.tenant_id, principal.workspace_id) != (lease.tenant_id, lease.workspace_id):
            raise ValueError("Result scope mismatch")
        head = await saver.aget_tuple(
            {
                "configurable": {
                    "thread_id": build_thread_id(
                        tenant_id=lease.tenant_id,
                        workspace_id=lease.workspace_id,
                        run_id=run,
                    )
                }
            }
        )
        if head is None or state.get("status") != "completed":
            raise ValueError("Durable END unavailable")
        values = head.checkpoint["channel_values"]
        if (
            values.get("status") != "completed"
            or values.get("__next__")
            or values.get("finalization_intent") != state.get("finalization_intent")
            or values.get("generation_output") != state.get("generation_output")
            or values.get("knowledge_context") != state.get("knowledge_context")
            or values.get("graph_revision") != state.get("graph_revision")
            or head.pending_writes
        ):
            raise ValueError("Durable END intent mismatch")
        intent = state["finalization_intent"]
        if not isinstance(intent, dict) or intent.get("success") is not True:
            raise ValueError("Result intent is not successful")
        pointer = ResultPointer(
            intent["output_ref"], intent["output_sha256"], intent["output_size_bytes"]
        )
        manifest = await self.results.read_manifest(
            pointer,
            tenant=lease.tenant_id,
            workspace=lease.workspace_id,
            run=run,
            creator=principal.user_id,
        )
        async with self.results.sessions(
            lease.tenant_id, lease.workspace_id, principal.user_id
        ) as session:
            receipt = (
                (
                    await session.execute(
                        text("""
                SELECT b.id,b.operation_key,b.request_hash,a.id AS attempt_id,a.response_ref,
                       a.response_sha256,a.response_size_bytes,a.response_key_id
                FROM ops.model_reservations b JOIN ops.model_attempts a ON
                  (a.tenant_id,a.workspace_id,a.reservation_id)=(b.tenant_id,b.workspace_id,b.id)
                WHERE b.tenant_id=:t AND b.workspace_id=:w AND b.run_id=:r AND b.job_id=:j
                  AND b.operation_key=:request AND b.status='settled' AND a.status='settled'
            """),
                        {
                            "t": UUID(lease.tenant_id),
                            "w": UUID(lease.workspace_id),
                            "r": UUID(run),
                            "j": UUID(lease.job_id),
                            "request": str(build_model_request_id(run)),
                        },
                    )
                )
                .mappings()
                .one()
            )
        response = await self.receipts.read(
            ReceiptIdentity(
                UUID(lease.tenant_id),
                UUID(lease.workspace_id),
                UUID(run),
                UUID(lease.job_id),
                UUID(receipt["operation_key"]),
                receipt["request_hash"],
                receipt["id"],
                receipt["attempt_id"],
            ),
            StagedReceipt(
                receipt["response_ref"],
                receipt["response_sha256"],
                receipt["response_size_bytes"],
                receipt["response_key_id"],
            ),
        )
        outcome = "refusal" if response.finish_reason == "refusal" else "answer"
        content = response.message.refusal if outcome == "refusal" else response.message.content
        expected_output: dict[str, object] = {"text": content}
        if state.get("spec", {}).get("knowledgeRefs"):
            context = KnowledgeContext.model_validate(state.get("knowledge_context"))
            expected_output["sources"] = [
                item.source.model_dump(mode="json") for item in context.items
            ]
            if manifest["provenance"] != evidence_provenance(state, context):
                raise ValueError("Result provenance differs from durable evidence")
        if (
            response.finish_reason not in {"stop", "refusal"}
            or response.message.tool_calls
            or not content
            or response.usage.usage_source == "unknown"
            or response.usage.input_tokens is None
            or response.usage.output_tokens is None
            or response.requested_model != state["requested_model"]
            or response.returned_model != state["requested_model"]
            or manifest["outcome"] != outcome
            or manifest["output"] != expected_output
        ):
            raise ValueError("Result differs from settled generation")
        return await self.owner.finalize_result(
            lease=lease,
            principal=principal,
            verified=VerifiedFinalization(
                pointer,
                head.checkpoint["id"],
                str(receipt["id"]),
                str(receipt["attempt_id"]),
                receipt["response_ref"],
                receipt["response_sha256"],
                state["agent_version_id"],
                state["model_config_id"],
                state["requested_provider"],
                state["requested_model"],
            ),
        )

    @staticmethod
    def _tool_output(receipt: VerifiedToolReceipt) -> dict[str, str]:
        if "draftId" in receipt.output:
            return {"text": receipt.output["draftId"]}
        return {"text": "DEMO-01 còn hàng." if receipt.output["available"] else "DEMO-01 hết hàng."}

    @staticmethod
    def _tool_provenance(receipt: VerifiedToolReceipt) -> dict[str, str]:
        return {
            "kind": "tool", "operationId": str(receipt.operation_id),
            "toolVersionId": str(receipt.tool_version_id),
        }

    @staticmethod
    def _check_tool_actor(
        principal: RuntimePrincipal, lease: LeaseIdentity, receipt: VerifiedToolReceipt,
    ) -> None:
        if (
            (principal.tenant_id, principal.workspace_id) != (lease.tenant_id, lease.workspace_id)
            or principal.user_id != str(receipt.actor_id)
        ):
            raise ValueError("Tool result creator scope mismatch")

    async def stage_tool(
        self, *, gateway: ToolDispatcher, data: RunDataService, principal: RuntimePrincipal,
        lease: LeaseIdentity,
    ) -> dict[str, object]:
        receipt = await gateway.verified_tool_receipt(lease)
        self._check_tool_actor(principal, lease, receipt)
        staged = await data.stage_run_result(
            tenant_id=lease.tenant_id, workspace_id=lease.workspace_id, run_id=str(lease.run_id),
            initiated_by=principal.user_id, attempt=lease.attempt, outcome="answer",
            output=self._tool_output(receipt), provenance=self._tool_provenance(receipt),
        )
        return {
            "success": True, "outcome": "answer", "operationId": str(receipt.operation_id),
            "receiptSha256": receipt.pointer.sha256, "output_ref": staged.receipt.ref,
            "output_sha256": staged.receipt.sha256, "output_size_bytes": staged.receipt.size_bytes,
        }

    async def finalize_tool(
        self, *, gateway: ToolDispatcher, lease: LeaseIdentity, state: dict[str, Any],
        principal: RuntimePrincipal, saver: PostgresCheckpointSaver,
    ) -> ExecutionDisposition:
        """Activate only a durable END matching the protected Tool receipt and manifest."""
        if lease.run_id is None:
            raise ValueError("Tool run lease required")
        fields = ("tenant_id", "workspace_id", "run_id", "job_id", "graph_revision", "status")
        expected = (lease.tenant_id, lease.workspace_id, lease.run_id, lease.job_id, PROFILE, "completed")
        if tuple(state.get(field) for field in fields) != expected:
            raise ValueError("Tool END scope mismatch")
        head = await saver.aget_tuple({"configurable": {"thread_id": build_thread_id(
            tenant_id=lease.tenant_id, workspace_id=lease.workspace_id, run_id=lease.run_id,
        )}})
        if head is None or head.pending_writes:
            raise ValueError("Durable Tool END unavailable")
        values = head.checkpoint["channel_values"]
        intent = state.get("finalization_intent")
        if (
            tuple(values.get(field) for field in fields) != expected or values.get("__next__")
            or values.get("generation_output") is not None
            or not isinstance(intent, dict) or values.get("finalization_intent") != intent
            or intent.get("success") is not True or intent.get("outcome") != "answer"
        ):
            raise ValueError("Durable Tool END does not match")
        receipt = await gateway.verified_tool_receipt(lease)
        self._check_tool_actor(principal, lease, receipt)
        parent = (head.parent_config or {}).get("configurable", {}).get("checkpoint_id")
        if parent != receipt.parent_id or set(values) != {*fields, "finalization_intent"}:
            raise ValueError("Tool END lineage differs")
        if (intent.get("operationId"), intent.get("receiptSha256")) != (
            str(receipt.operation_id), receipt.pointer.sha256,
        ):
            raise ValueError("Tool END receipt differs")
        pointer = ResultPointer(intent["output_ref"], intent["output_sha256"], intent["output_size_bytes"])
        manifest = await self.results.read_manifest(
            pointer, tenant=lease.tenant_id, workspace=lease.workspace_id, run=lease.run_id,
            creator=principal.user_id,
        )
        if (
            manifest["schemaVersion"] != "1.0" or manifest["outcome"] != "answer"
            or manifest["output"] != self._tool_output(receipt)
            or manifest["provenance"] != self._tool_provenance(receipt)
        ):
            raise ValueError("Tool END manifest differs")
        return await self.owner.finalize_result(
            lease=lease, principal=principal,
            verified=VerifiedToolFinalization(
                output=pointer, checkpoint_id=head.checkpoint["id"],
                operation_id=str(receipt.operation_id), receipt_sha256=receipt.pointer.sha256,
                receipt_ref=receipt.pointer.ref, receipt_size_bytes=receipt.pointer.size_bytes,
                grant_id=str(receipt.grant_id), tool_version_id=str(receipt.tool_version_id),
                request_hash=receipt.request_hash, parent_id=receipt.parent_id,
                approval_id=str(receipt.approval_id) if receipt.approval_id else None,
            ),
        )
