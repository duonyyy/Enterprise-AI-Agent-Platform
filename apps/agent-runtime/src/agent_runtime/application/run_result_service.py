"""Creator-only reads of immutable results, outside database locks."""

from collections.abc import Callable
from datetime import datetime, timedelta
from uuid import UUID

from agent_contracts.execution_validation import validate_execution_payload
from platform_common.knowledge_read import KnowledgeReadError
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from agent_runtime.application.execution.knowledge import knowledge_resources
from agent_runtime.application.execution.state_owner import SessionFactory
from agent_runtime.application.run_data import (
    ObjectStorePort,
    RunArtifactKind,
    RunDataError,
    deserialize_and_verify_manifest,
    parse_scoped_object_ref,
)
from agent_runtime.application.run_result import (
    EvidenceResultOutputDTO,
    ResultOutputDTO,
    ResultPointer,
    RunResultError,
    RunResultResponseDTO,
)
from agent_runtime.auth import (
    RuntimePrincipal,
    RuntimeStreamAuthError,
    revalidate_runtime_authorization,
)
from agent_runtime.persistence.database import RuntimeDatabaseUnavailable
from agent_runtime.persistence.run_data_repository import RunDataRepository
from agent_runtime.settings import RuntimeSettings


class RunResultService:
    def __init__(
        self,
        *,
        session_factory: SessionFactory,
        object_store: ObjectStorePort,
        bucket: str,
        settings: RuntimeSettings,
        unscoped_sessions: Callable[[], AsyncSession] | None = None,
    ) -> None:
        self.sessions = session_factory
        self.objects = object_store
        self.bucket = bucket
        self.settings = settings
        self.unscoped_sessions = unscoped_sessions

    async def read_manifest(
        self,
        pointer: ResultPointer,
        *,
        tenant: str,
        workspace: str,
        run: str,
        creator: str,
    ) -> dict[str, object]:
        parsed = parse_scoped_object_ref(
            pointer.ref,
            expected_bucket=self.bucket,
            expected_tenant_id=tenant,
            expected_workspace_id=workspace,
            expected_run_id=run,
        )
        if parsed.kind != RunArtifactKind.OUTPUT or (
            parsed.expected_sha256,
            parsed.expected_size_bytes,
        ) != (pointer.sha256, pointer.size_bytes):
            raise RunResultError(503, "result_integrity_unavailable")
        raw = await self.objects.get_verified_object(
            bucket=self.bucket,
            key=parsed.key,
            expected_sha256=pointer.sha256,
            expected_size_bytes=pointer.size_bytes,
            max_bytes=4194304,
        )
        manifest = deserialize_and_verify_manifest(
            raw,
            expected_sha256=pointer.sha256,
            expected_size_bytes=pointer.size_bytes,
            expected_tenant_id=tenant,
            expected_workspace_id=workspace,
            expected_run_id=run,
            expected_initiated_by=creator,
        )
        validate_execution_payload("run-result", manifest)
        return manifest

    async def _authorize(self, principal: RuntimePrincipal) -> None:
        principal.require_scope("run:read")
        try:
            await revalidate_runtime_authorization(
                principal,
                required_scope="run:read",
                session_factory=self.sessions,
                settings=self.settings,
                timeout_seconds=1.5,
            )
        except RuntimeStreamAuthError as exc:
            raise RunResultError(
                503 if exc.code == "authorization_unavailable" else 403, exc.code
            ) from exc

    async def _check_retention(
        self,
        session: AsyncSession,
        principal: RuntimePrincipal,
        finished: datetime | None,
    ) -> None:
        policy = await RunDataRepository().get_retention_policy(
            session,
            tenant_id=principal.tenant_id,
            workspace_id=principal.workspace_id,
        )
        now: datetime = (await session.execute(text("SELECT clock_timestamp()"))).scalar_one()
        if (
            finished
            and not policy.legal_hold
            and now >= finished + timedelta(days=policy.retention_days)
        ):
            raise RunResultError(410, "run_content_expired")

    async def get_result(self, *, principal: RuntimePrincipal, run_id: str) -> RunResultResponseDTO:
        await self._authorize(principal)
        try:
            run_id = str(UUID(run_id))
        except ValueError as exc:
            raise RunResultError(400, "invalid_uuid") from exc
        try:
            async with self.sessions(
                principal.tenant_id, principal.workspace_id, principal.user_id
            ) as session:
                row = (
                    (
                        await session.execute(
                            text("""
                    SELECT status,initiated_by,finished_at,output_ref,output_sha256,
                           output_size_bytes,clock_timestamp() AS now
                    FROM runtime.runs WHERE tenant_id=:t AND workspace_id=:w AND id=:r
                """),
                            {
                                "t": UUID(principal.tenant_id),
                                "w": UUID(principal.workspace_id),
                                "r": UUID(run_id),
                            },
                        )
                    )
                    .mappings()
                    .one_or_none()
                )
                if row is None or str(row["initiated_by"]) != principal.user_id:
                    raise RunResultError(404, "run_not_found")
                finished: datetime | None = row["finished_at"]
                await self._check_retention(session, principal, finished)
                if row["status"] in {"queued", "running", "waiting_approval"}:
                    raise RunResultError(409, "result_not_ready")
                if row["status"] != "succeeded":
                    raise RunResultError(409, "result_unavailable")
                if not row["output_ref"] or finished is None:
                    raise RunResultError(503, "result_integrity_unavailable")
                pointer = ResultPointer(
                    row["output_ref"], row["output_sha256"], row["output_size_bytes"]
                )
            manifest = await self.read_manifest(
                pointer,
                tenant=principal.tenant_id,
                workspace=principal.workspace_id,
                run=run_id,
                creator=principal.user_id,
            )
            output = (
                EvidenceResultOutputDTO if manifest["schemaVersion"] == "2.0" else ResultOutputDTO
            ).model_validate(manifest["output"])
            if isinstance(output, EvidenceResultOutputDTO):
                if self.unscoped_sessions is None:
                    raise RunResultError(503, "knowledge_backend_unavailable")
                async with knowledge_resources(
                    self.settings, self.unscoped_sessions, self.objects, None
                ) as knowledge:
                    if knowledge is None:
                        raise RunResultError(503, "knowledge_backend_unavailable")
                    await knowledge.recheck_sources(
                        principal, output.sources, lambda: self._authorize(principal)
                    )
            # A logout/revocation during object I/O cannot release protected text.
            await self._authorize(principal)
            async with self.sessions(
                principal.tenant_id, principal.workspace_id, principal.user_id
            ) as release:
                owner = (
                    await release.execute(
                        text(
                            "SELECT initiated_by FROM runtime.runs WHERE tenant_id=:t AND workspace_id=:w AND id=:r"
                        ),
                        {
                            "t": UUID(principal.tenant_id),
                            "w": UUID(principal.workspace_id),
                            "r": UUID(run_id),
                        },
                    )
                ).scalar_one_or_none()
                if str(owner) != principal.user_id:
                    raise RunResultError(404, "run_not_found")
                await self._check_retention(release, principal, finished)
            return RunResultResponseDTO.model_validate(
                {
                    "run_id": run_id,
                    "status": "succeeded",
                    "outcome": manifest["outcome"],
                    "output": output,
                    "finished_at": finished,
                }
            )
        except RunResultError:
            raise
        except KnowledgeReadError as exc:
            raise RunResultError(
                403 if exc.denied else 503,
                "knowledge_access_denied" if exc.denied else "knowledge_backend_unavailable",
            ) from None
        except (
            SQLAlchemyError,
            RuntimeDatabaseUnavailable,
            RunDataError,
            OSError,
            TimeoutError,
            ValueError,
        ) as exc:
            raise RunResultError(503, "result_backend_unavailable") from exc
