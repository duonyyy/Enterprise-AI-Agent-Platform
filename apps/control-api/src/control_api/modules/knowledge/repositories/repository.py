"""Short RLS-scoped transactions for Knowledge control and durable intake admission."""

import hashlib
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from typing import cast
from uuid import UUID, uuid4, uuid5

from agent_contracts.knowledge_intake import canonical_intake
from agent_contracts.knowledge_processing import parse_processing, validate_processing
from control_api.core.audit import AuditEventWrite, write_audit_event
from control_api.modules.knowledge.api.cursors import binding, decode, encode
from control_api.modules.knowledge.dto.validation import canonical, validate
from control_api.modules.knowledge.models.contracts import (
    AcceptanceUnconfirmedError,
    Actor,
    KnowledgeError,
    Payload,
    Reservation,
)
from control_api.modules.knowledge.models.processing import ProcessingAdmission
from platform_common.event_bus import PostgresOutboxEventBus
from platform_common.ingest_authority import IngestAuthorityDenied, SessionAuthorityUnavailable
from platform_common.rls import set_rls_context
from pydantic import JsonValue
from sqlalchemy import text
from sqlalchemy.engine import RowMapping
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

Row = RowMapping
SCOPE = "tenant_id=:tenant_id AND workspace_id=:workspace_id"


def timestamp(value: object) -> str | None:
    return value.isoformat() if isinstance(value, datetime) else None


def job_diagnostics(status: str, manifest: object, error_code: str | None) -> Payload:
    return {
        "stage": "queued"
        if status == "queued"
        else (
            ("chunk" if manifest is not None else "parse") if status == "running" else "terminal"
        ),
        "error_code": {
            "integrity_mismatch": "corrupt_document",
            "outcome_unknown": "unsafe_retry",
        }.get(error_code or "", error_code),
    }


def receipt_view(row: Row) -> Payload:
    expires = row["receipt_expires_at"]
    now = row.get("db_now")
    if isinstance(expires, datetime) and isinstance(now, datetime) and expires <= now:
        raise KnowledgeError("receipt_expired", 409)
    value: Payload = {
        "schema_version": "1.0",
        "document_id": str(row["document_id"]),
        "document_version_id": str(row["id"]),
        "version": int(str(row["version"])),
        "receipt_phase": str(row["receipt_phase"]),
        "ingestion_job_id": str(row["initial_ingestion_job_id"])
        if row["initial_ingestion_job_id"]
        else None,
        "checksum_sha256": str(row["checksum_sha256"]).strip(),
        "accepted_at": timestamp(row["accepted_at"]),
        "receipt_expires_at": timestamp(expires),
        "error_code": str(row["receipt_error_code"]) if row["receipt_error_code"] else None,
    }
    validate("UploadReceipt", value)
    return value


class KnowledgeRepository:
    def __init__(
        self,
        factory: Callable[[], AsyncSession],
        processing: ProcessingAdmission | None = None,
        pdf_processing: ProcessingAdmission | None = None,
        office_processing: ProcessingAdmission | None = None,
        *,
        track_writes: bool = False,
    ) -> None:
        self.factory = factory
        self.processing = processing
        self.pdf_processing = pdf_processing
        self.office_processing = office_processing
        self.track_writes = track_writes

    @asynccontextmanager
    async def upload_write(
        self,
        actor: Actor,
        reservation: Reservation,
        key: str,
        sha256: str,
        size: int,
    ) -> AsyncIterator[None]:
        if not reservation.track_writes:
            yield
            return
        token = uuid4()
        params = {
            **actor.params(),
            "version": reservation.version_id,
            "reservation": reservation.token,
            "token": token,
            "ref": key,
            "hash": sha256,
            "size": size,
        }
        async with self.transaction(actor) as (session, role):
            doc, actions = await self.locked_document(session, actor, role, reservation.document_id)
            if doc["deleted_at"] is not None or "write" not in actions:
                raise KnowledgeError("authority_denied", 403)
            row = (
                (
                    await session.execute(
                        text("""
                SELECT knowledge_write_tracked FROM knowledge.document_versions WHERE
                  tenant_id=:tenant_id AND workspace_id=:workspace_id AND id=:version
                  AND reservation_token=:reservation AND uploader_id=:user_id
                  AND receipt_phase IN ('reserved','unknown')
                  AND reservation_until>clock_timestamp() FOR UPDATE
            """),
                        params,
                    )
                )
                .mappings()
                .one_or_none()
            )
            if row is None:
                raise KnowledgeError("lease_lost", 409)
            tracked = bool(row["knowledge_write_tracked"])
            if tracked:
                await session.execute(
                    text("""
                    UPDATE knowledge.document_versions SET
                        knowledge_write_unconfirmed=knowledge_write_unconfirmed OR knowledge_write_token IS NOT NULL,
                        knowledge_write_token=:token,knowledge_write_epoch=:epoch,
                        knowledge_write_ref=:ref,knowledge_write_sha256=:hash,knowledge_write_size_bytes=:size
                    WHERE tenant_id=:tenant_id AND workspace_id=:workspace_id AND id=:version
                """),
                    {**params, "epoch": doc["deletion_epoch"]},
                )
        yield
        if tracked:
            async with self.transaction(actor) as (session, role):
                await self.locked_document(session, actor, role, reservation.document_id)
                await session.execute(
                    text("""
                    UPDATE knowledge.document_versions SET knowledge_write_token=NULL,knowledge_write_epoch=NULL,
                        knowledge_write_ref=NULL,knowledge_write_sha256=NULL,knowledge_write_size_bytes=NULL
                    WHERE tenant_id=:tenant_id AND workspace_id=:workspace_id AND id=:version
                      AND knowledge_write_token=:token
                """),
                    params,
                )

    async def record_denied(self, actor: Actor, code: str) -> None:
        # A previously authenticated actor can lose membership during admission.
        # Audit only the denial in its trusted original scope, without reading content.
        async with self.factory() as s, s.begin():
            await set_rls_context(
                s,
                tenant_id=str(actor.tenant_id),
                workspace_id=str(actor.workspace_id),
                user_id=str(actor.user_id),
            )
            await write_audit_event(
                s,
                AuditEventWrite(
                    tenant_id=actor.tenant_id,
                    workspace_id=actor.workspace_id,
                    actor_subject=str(actor.user_id),
                    action="knowledge.request.denied",
                    resource_type="knowledge",
                    resource_id=str(actor.workspace_id),
                    outcome="denied",
                    reason_code=code,
                ),
            )

    @asynccontextmanager
    async def transaction(
        self, actor: Actor, *, processing: bool = False, repeatable: bool = False
    ) -> AsyncIterator[tuple[AsyncSession, str]]:
        async with self.factory() as session, session.begin():
            if repeatable:
                await session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"))
            await session.execute(text("SET LOCAL TIME ZONE 'UTC'"))
            await set_rls_context(
                session,
                tenant_id=str(actor.tenant_id),
                workspace_id=str(actor.workspace_id),
                user_id=str(actor.user_id),
            )
            if processing:
                await session.execute(text("SET LOCAL lock_timeout='1s'"))
                await session.execute(text("SET LOCAL statement_timeout='2s'"))
            else:
                await session.execute(text("SET LOCAL lock_timeout='5s'"))
                await session.execute(text("SET LOCAL statement_timeout='10s'"))
            result = await session.execute(
                text("""
                SELECT m.role FROM iam.memberships m
                JOIN iam.workspaces w ON w.tenant_id=m.tenant_id AND w.id=m.workspace_id
                JOIN iam.tenants t ON t.id=m.tenant_id
                WHERE m.tenant_id=:tenant_id AND m.workspace_id=:workspace_id AND m.user_id=:user_id
                AND m.status='active' AND w.status='active' AND t.status='active' FOR SHARE OF m,w,t
            """),
                actor.params(),
            )
            role = result.scalar_one_or_none()
            if role is None:
                raise KnowledgeError("forbidden", 403)
            yield session, str(role)

    async def audit(
        self, session: AsyncSession, actor: Actor, action: str, resource_id: UUID
    ) -> None:
        await write_audit_event(
            session,
            AuditEventWrite(
                tenant_id=actor.tenant_id,
                workspace_id=actor.workspace_id,
                actor_subject=str(actor.user_id),
                action=action,
                resource_type="knowledge",
                resource_id=str(resource_id),
            ),
        )

    async def base(
        self,
        session: AsyncSession,
        actor: Actor,
        role: str,
        base_id: UUID,
        required: str | None = None,
        *,
        read_lock: bool = False,
    ) -> tuple[Row, set[str]]:
        p = {**actor.params(), "base_id": base_id, "user_key": str(actor.user_id), "role": role}
        row = (
            (
                await session.execute(
                    text(
                        "SELECT * FROM knowledge.bases WHERE "
                        + SCOPE
                        + (
                            " AND id=:base_id FOR SHARE"
                            if read_lock
                            else " AND id=:base_id FOR UPDATE"
                        )
                    ),
                    p,
                )
            )
            .mappings()
            .one_or_none()
        )
        if row is None:
            raise KnowledgeError("not_found", 404)
        grants = (
            (
                await session.execute(
                    text(
                        """SELECT permission FROM knowledge.base_grants WHERE """
                        + SCOPE
                        + """
            AND base_id=:base_id AND ((principal_kind='user' AND principal_key=:user_key)
            OR (principal_kind='role' AND principal_key=:role)) ORDER BY id FOR SHARE"""
                    ),
                    p,
                )
            )
            .scalars()
            .all()
        )
        actions = {str(g) for g in grants}
        if row["visibility"] == "workspace":
            actions.add("read")
        if not actions:
            raise KnowledgeError("not_found", 404)
        if required and required not in actions:
            raise KnowledgeError("forbidden", 403)
        return row, actions

    @staticmethod
    def base_view(row: Row, actions: set[str]) -> Payload:
        value: Payload = {k: str(row[k]) for k in ("id", "slug", "name", "visibility")}
        value.update(
            revision=int(str(row["revision"])),
            created_at=timestamp(row["created_at"]),
            effective_actions=cast(
                list[JsonValue],
                sorted(actions | ({"publish"} if {"read", "manage"} <= actions else set())),
            ),
        )
        validate("Base", value)
        return value

    @staticmethod
    def cas(row: Row, expected: int) -> None:
        if row["revision"] != expected:
            raise KnowledgeError("revision_stale", 412)

    async def create_base(self, actor: Actor, data: Payload) -> Payload:
        async with self.transaction(actor) as (s, role):
            if role not in ("owner", "admin"):
                raise KnowledgeError("forbidden", 403)
            base_id = uuid4()
            p = {
                **actor.params(),
                **data,
                "id": base_id,
                "visibility": data.get("visibility", "restricted"),
            }
            row = (
                (
                    await s.execute(
                        text("""INSERT INTO knowledge.bases(tenant_id,workspace_id,id,slug,name,visibility)
                VALUES(:tenant_id,:workspace_id,:id,:slug,:name,:visibility) RETURNING *"""),
                        p,
                    )
                )
                .mappings()
                .one()
            )
            for permission in ("read", "write", "manage"):
                await s.execute(
                    text("""INSERT INTO knowledge.base_grants(tenant_id,workspace_id,base_id,principal_kind,principal_key,permission)
                    VALUES(:tenant_id,:workspace_id,:id,'user',:principal_key,:permission)"""),
                    {**p, "principal_key": str(actor.user_id), "permission": permission},
                )
            await self.audit(s, actor, "knowledge.base.created", base_id)
            return self.base_view(row, {"read", "write", "manage"})

    async def get_base(self, actor: Actor, base_id: UUID) -> Payload:
        async with self.transaction(actor) as (s, role):
            row, actions = await self.base(s, actor, role, base_id)
            return self.base_view(row, actions)

    async def list_bases(
        self, actor: Actor, limit: int, before: tuple[str, str] | None
    ) -> list[Payload]:
        async with self.transaction(actor) as (s, role):
            p = {
                **actor.params(),
                "role": role,
                "user_key": str(actor.user_id),
                "limit": limit + 1,
                "before_time": datetime.fromisoformat(before[0]) if before else None,
                "before_id": UUID(before[1]) if before else None,
            }
            rows = (
                (
                    await s.execute(
                        text("""SELECT b.*, ARRAY(SELECT DISTINCT g.permission FROM knowledge.base_grants g
                    WHERE g.tenant_id=b.tenant_id AND g.workspace_id=b.workspace_id AND g.base_id=b.id
                    AND ((g.principal_kind='user' AND g.principal_key=:user_key)
                    OR (g.principal_kind='role' AND g.principal_key=:role))) AS actions FROM knowledge.bases b
                WHERE b.tenant_id=:tenant_id AND b.workspace_id=:workspace_id
                AND (b.visibility='workspace' OR EXISTS (SELECT 1 FROM knowledge.base_grants g
                    WHERE g.tenant_id=b.tenant_id AND g.workspace_id=b.workspace_id AND g.base_id=b.id
                    AND ((g.principal_kind='user' AND g.principal_key=:user_key) OR (g.principal_kind='role' AND g.principal_key=:role))))
                AND (CAST(:before_time AS timestamptz) IS NULL OR (b.created_at,b.id)<(:before_time,:before_id))
                ORDER BY b.created_at DESC,b.id DESC LIMIT :limit"""),
                        p,
                    )
                )
                .mappings()
                .all()
            )
            result: list[Payload] = []
            for r in rows:
                actions = {str(value) for value in cast(list[str], r["actions"])}
                if r["visibility"] == "workspace":
                    actions.add("read")
                result.append(self.base_view(r, actions))
            return result

    async def update_base(
        self, actor: Actor, base_id: UUID, data: Payload, expected: int
    ) -> Payload:
        async with self.transaction(actor) as (s, role):
            row, actions = await self.base(s, actor, role, base_id, "manage")
            self.cas(row, expected)
            if row["name"] == data["name"] and row["visibility"] == data["visibility"]:
                return self.base_view(row, actions)
            row = (
                (
                    await s.execute(
                        text(
                            "UPDATE knowledge.bases SET name=:name,visibility=:visibility,revision=revision+1 WHERE "
                            + SCOPE
                            + " AND id=:base_id RETURNING *"
                        ),
                        {**actor.params(), **data, "base_id": base_id},
                    )
                )
                .mappings()
                .one()
            )
            await self.audit(s, actor, "knowledge.base.updated", base_id)
            _, actions = await self.base(s, actor, role, base_id)
            return self.base_view(row, actions)

    @staticmethod
    def grant_view(row: Row) -> Payload:
        return {k: str(row[k]) for k in ("id", "principal_kind", "principal_key", "permission")}

    async def grants(
        self, actor: Actor, base_id: UUID, limit: int, after: str | None
    ) -> tuple[list[Payload], int]:
        async with self.transaction(actor) as (s, role):
            row, _ = await self.base(s, actor, role, base_id, "manage")
            rows = (
                (
                    await s.execute(
                        text(
                            "SELECT id,principal_kind,principal_key,permission FROM knowledge.base_grants WHERE "
                            + SCOPE
                            + """ AND base_id=:base_id
                AND (CAST(:after AS uuid) IS NULL OR id>:after) ORDER BY id LIMIT :limit"""
                        ),
                        {
                            **actor.params(),
                            "base_id": base_id,
                            "after": UUID(after) if after else None,
                            "limit": limit + 1,
                        },
                    )
                )
                .mappings()
                .all()
            )
            return [self.grant_view(r) for r in rows], int(str(row["revision"]))

    async def put_grant(
        self, actor: Actor, base_id: UUID, data: Payload, expected: int
    ) -> tuple[Payload, bool, int]:
        async with self.transaction(actor) as (s, role):
            row, _ = await self.base(s, actor, role, base_id, "manage")
            self.cas(row, expected)
            principal_key = str(data["principal_key"])
            if data["principal_kind"] == "user":
                principal_key = str(UUID(principal_key))
                member = (
                    await s.execute(
                        text(
                            "SELECT id FROM iam.memberships WHERE "
                            + SCOPE
                            + " AND user_id=:target AND status='active' FOR SHARE"
                        ),
                        {**actor.params(), "target": UUID(principal_key)},
                    )
                ).scalar_one_or_none()
                if member is None:
                    raise KnowledgeError("invalid_request", 422)
            p = {**actor.params(), **data, "principal_key": principal_key, "base_id": base_id}
            existing = (
                (
                    await s.execute(
                        text(
                            "SELECT * FROM knowledge.base_grants WHERE "
                            + SCOPE
                            + " AND base_id=:base_id AND principal_kind=:principal_kind AND principal_key=:principal_key AND permission=:permission"
                        ),
                        p,
                    )
                )
                .mappings()
                .one_or_none()
            )
            if existing is not None:
                return self.grant_view(existing), False, expected
            grant = (
                (
                    await s.execute(
                        text("""INSERT INTO knowledge.base_grants(tenant_id,workspace_id,base_id,principal_kind,principal_key,permission)
                VALUES(:tenant_id,:workspace_id,:base_id,:principal_kind,:principal_key,:permission) RETURNING *"""),
                        p,
                    )
                )
                .mappings()
                .one()
            )
            await s.execute(
                text(
                    "UPDATE knowledge.bases SET revision=revision+1 WHERE "
                    + SCOPE
                    + " AND id=:base_id"
                ),
                p,
            )
            await self.audit(s, actor, "knowledge.grant.created", UUID(str(grant["id"])))
            return self.grant_view(grant), True, expected + 1

    async def revoke_grant(self, actor: Actor, base_id: UUID, grant_id: UUID, expected: int) -> int:
        async with self.transaction(actor) as (s, role):
            row, _ = await self.base(s, actor, role, base_id, "manage")
            self.cas(row, expected)
            p = {**actor.params(), "base_id": base_id, "grant_id": grant_id}
            grant = (
                (
                    await s.execute(
                        text(
                            "SELECT * FROM knowledge.base_grants WHERE "
                            + SCOPE
                            + " AND base_id=:base_id AND id=:grant_id FOR UPDATE"
                        ),
                        p,
                    )
                )
                .mappings()
                .one_or_none()
            )
            if grant is None:
                raise KnowledgeError("not_found", 404)
            if grant["principal_kind"] == "user" and grant["permission"] == "manage":
                managers = (
                    (
                        await s.execute(
                            text("""SELECT g.id FROM knowledge.base_grants g JOIN iam.memberships m
                    ON m.tenant_id=g.tenant_id AND m.workspace_id=g.workspace_id AND m.user_id::text=g.principal_key
                    WHERE g.tenant_id=:tenant_id AND g.workspace_id=:workspace_id AND g.base_id=:base_id
                    AND g.principal_kind='user' AND g.permission='manage' AND m.status='active'
                    ORDER BY m.id FOR SHARE OF m"""),
                            p,
                        )
                    )
                    .scalars()
                    .all()
                )
                if grant_id in managers and len(managers) <= 1:
                    raise KnowledgeError("forbidden", 403)
            await s.execute(
                text(
                    "DELETE FROM knowledge.base_grants WHERE "
                    + SCOPE
                    + " AND base_id=:base_id AND id=:grant_id"
                ),
                p,
            )
            await s.execute(
                text(
                    "UPDATE knowledge.bases SET revision=revision+1 WHERE "
                    + SCOPE
                    + " AND id=:base_id"
                ),
                p,
            )
            await self.audit(s, actor, "knowledge.grant.revoked", grant_id)
            return expected + 1

    async def authorize_upload(
        self, actor: Actor, base_id: UUID | None, document_id: UUID | None
    ) -> UUID:
        async with self.transaction(actor) as (s, role):
            if base_id is None:
                base_id = (
                    await s.execute(
                        text(
                            "SELECT base_id FROM knowledge.documents WHERE "
                            + SCOPE
                            + " AND id=:document_id"
                        ),
                        {**actor.params(), "document_id": document_id},
                    )
                ).scalar_one_or_none()
            if base_id is None:
                raise KnowledgeError("not_found", 404)
            await self.base(s, actor, role, base_id, "write")
            if document_id:
                row = (
                    (
                        await s.execute(
                            text(
                                "SELECT deleted_at FROM knowledge.documents WHERE "
                                + SCOPE
                                + " AND id=:document_id AND base_id=:base_id"
                            ),
                            {**actor.params(), "document_id": document_id, "base_id": base_id},
                        )
                    )
                    .mappings()
                    .one_or_none()
                )
                if row is None:
                    raise KnowledgeError("not_found", 404)
                if row["deleted_at"] is not None:
                    raise KnowledgeError("document_deleted", 409)
            return base_id

    async def reserve(
        self,
        actor: Actor,
        base_id: UUID,
        document_id: UUID | None,
        key: str,
        request_hash: str,
        metadata: Payload,
        plan: Payload,
        profile_hash: str,
    ) -> Reservation:
        processing_profile = None
        admission = (
            self.pdf_processing
            if plan["extension"] == ".pdf"
            else self.office_processing
            if plan["extension"] in (".docx", ".pptx")
            else self.processing
        )
        if admission is not None and plan["extension"] in admission.extensions:
            if actor.session is None:
                raise KnowledgeError("authority_denied", 403)
            await admission.sessions.verify(actor.session)
            processing_profile = parse_processing(
                "ProfilePin", admission.profile_bytes, limit_bytes=65536
            )
        async with self.transaction(actor) as (s, role):
            await self.base(s, actor, role, base_id, "write")
            p = {**actor.params(), "base_id": base_id, "key": key}
            existing = (
                (
                    await s.execute(
                        text(
                            "SELECT *,clock_timestamp() AS db_now FROM knowledge.document_versions WHERE "
                            + SCOPE
                            + " AND base_id=:base_id AND upload_key=:key FOR UPDATE"
                        ),
                        p,
                    )
                )
                .mappings()
                .one_or_none()
            )
            acquired = True
            reconcile = False
            if existing is not None:
                if existing["uploader_id"] != actor.user_id:
                    raise KnowledgeError("not_found", 404)
                if existing["request_sha256"] != request_hash:
                    raise KnowledgeError("idempotency_hash_conflict", 409)
                receipt_view(existing)
                if existing["receipt_phase"] in ("accepted", "failed", "expired"):
                    return self.reservation(actor, existing, False, False)
                if cast(datetime, existing["reservation_until"]) > cast(
                    datetime, existing["db_now"]
                ):
                    raise KnowledgeError("receipt_in_progress", 409)
                existing = (
                    (
                        await s.execute(
                            text(
                                "UPDATE knowledge.document_versions SET reservation_token=:token,reservation_until=clock_timestamp()+interval '15 minutes' WHERE "
                                + SCOPE
                                + " AND id=:id RETURNING *,clock_timestamp() AS db_now"
                            ),
                            {**actor.params(), "id": existing["id"], "token": uuid4()},
                        )
                    )
                    .mappings()
                    .one()
                )
                reconcile = True
            else:
                if document_id is None:
                    document_id = uuid4()
                    await s.execute(
                        text("""INSERT INTO knowledge.documents(tenant_id,workspace_id,id,base_id,title,source_uri)
                        VALUES(:tenant_id,:workspace_id,:document_id,:base_id,:title,:source_uri)"""),
                        {
                            **p,
                            "document_id": document_id,
                            "title": metadata["title"],
                            "source_uri": metadata.get("source_uri"),
                        },
                    )
                doc = (
                    (
                        await s.execute(
                            text(
                                "SELECT * FROM knowledge.documents WHERE "
                                + SCOPE
                                + " AND id=:document_id AND base_id=:base_id FOR UPDATE"
                            ),
                            {**p, "document_id": document_id},
                        )
                    )
                    .mappings()
                    .one_or_none()
                )
                if doc is None:
                    raise KnowledgeError("not_found", 404)
                if doc["deleted_at"] is not None:
                    raise KnowledgeError("document_deleted", 409)
                ordinal = (
                    await s.execute(
                        text(
                            "SELECT COALESCE(max(version),0)+1 FROM knowledge.document_versions WHERE "
                            + SCOPE
                            + " AND document_id=:document_id"
                        ),
                        {**p, "document_id": document_id},
                    )
                ).scalar_one()
                version_id = uuid4()
                original_key = f"tenants/{actor.tenant_id}/workspaces/{actor.workspace_id}/knowledge/{base_id}/{document_id}/{version_id}/original/{metadata['checksum_sha256']}"
                existing = (
                    (
                        await s.execute(
                            text("""INSERT INTO knowledge.document_versions
                    (tenant_id,workspace_id,id,document_id,base_id,version,object_key,checksum_sha256,
                     upload_key,request_sha256,uploader_id,upload_metadata,admission_plan,profile_sha256,
                     format_profile_id,file_size_bytes,receipt_phase,reservation_token,reservation_until,
                     intake_contract_version,processing_profile,processing_profile_sha256,knowledge_write_tracked)
                    VALUES(:tenant_id,:workspace_id,:id,:document_id,:base_id,:version,:object_key,:checksum,
                     :key,:request_hash,:user_id,CAST(:metadata AS jsonb),CAST(:plan AS jsonb),:profile_hash,
                     :profile_id,:size,'reserved',:token,clock_timestamp()+interval '15 minutes',
                     :contract_version,CAST(:processing_profile AS jsonb),:processing_profile_hash,:track_writes) RETURNING *,clock_timestamp() AS db_now"""),
                            {
                                **p,
                                "id": version_id,
                                "document_id": document_id,
                                "version": ordinal,
                                "object_key": original_key,
                                "checksum": metadata["checksum_sha256"],
                                "request_hash": request_hash,
                                "metadata": canonical(metadata).decode(),
                                "plan": canonical(plan).decode(),
                                "profile_hash": profile_hash,
                                "profile_id": plan["plan_id"],
                                "track_writes": self.track_writes,
                                "size": metadata["size_bytes"],
                                "token": uuid4(),
                                "contract_version": "2.0"
                                if processing_profile is not None
                                else None,
                                "processing_profile": canonical(processing_profile).decode()
                                if processing_profile is not None
                                else None,
                                "processing_profile_hash": hashlib.sha256(
                                    canonical(processing_profile)
                                ).hexdigest()
                                if processing_profile is not None
                                else None,
                            },
                        )
                    )
                    .mappings()
                    .one()
                )
                await s.execute(
                    text(
                        "UPDATE knowledge.documents SET revision=revision+1 WHERE "
                        + SCOPE
                        + " AND id=:document_id"
                    ),
                    {**p, "document_id": document_id},
                )
            return self.reservation(actor, existing, acquired, reconcile)

    @staticmethod
    def reservation(actor: Actor, row: Row, acquired: bool, reconcile: bool) -> Reservation:
        version_id = UUID(str(row["id"]))
        document_id = UUID(str(row["document_id"]))
        base_id = UUID(str(row["base_id"]))
        snapshot: Payload = {
            "schema_version": "2.0" if row.get("intake_contract_version") == "2.0" else "1.0",
            "tenant_id": str(actor.tenant_id),
            "workspace_id": str(actor.workspace_id),
            "base_id": str(base_id),
            "document_id": str(document_id),
            "document_version_id": str(version_id),
            "uploader_id": str(row["uploader_id"]),
            "ingestion_job_id": str(uuid5(version_id, "ingestion")),
            "runtime_job_id": str(uuid5(version_id, "runtime")),
            "metadata": cast(Payload, row["upload_metadata"]),
            "admission_plan": cast(Payload, row["admission_plan"]),
            "profile_sha256": str(row["profile_sha256"]),
            "original": {
                "key": str(row["object_key"]),
                "sha256": str(row["checksum_sha256"]).strip(),
                "size_bytes": int(str(row["file_size_bytes"])),
            },
            "authority_ref": None,
        }
        if snapshot["schema_version"] == "2.0":
            snapshot["authority_ref"] = "urn:eap:ingest-grant:v1:" + str(
                uuid5(version_id, "runtime")
            )
            validate_processing("IntakeArtifactV2", snapshot)
        else:
            validate("IntakeArtifact", snapshot)
        return Reservation(
            version_id,
            document_id,
            base_id,
            UUID(str(row["reservation_token"])),
            str(row["object_key"]),
            snapshot,
            receipt_view(row),
            acquired,
            reconcile,
            bool(row.get("knowledge_write_tracked")),
        )

    async def finalize(
        self,
        actor: Actor,
        reservation: Reservation,
        mime: str,
        intake_key: str,
        intake_hash: str,
        intake_size: int,
        payload_ref: str,
    ) -> Payload:
        try:
            return await self._finalize(
                actor, reservation, mime, intake_key, intake_hash, intake_size, payload_ref
            )
        except SQLAlchemyError as exc:
            raise AcceptanceUnconfirmedError("Acceptance could not be confirmed") from exc

    async def _finalize(
        self,
        actor: Actor,
        reservation: Reservation,
        mime: str,
        intake_key: str,
        intake_hash: str,
        intake_size: int,
        payload_ref: str,
    ) -> Payload:
        # Redis verification is OUTSIDE the SQL transaction; freshness is checked
        # again after domain locks and before commit. Never renew the parent.
        parent = None
        extension = cast(Payload, reservation.snapshot["admission_plan"])["extension"]
        admission = (
            self.pdf_processing
            if extension == ".pdf"
            else self.office_processing
            if extension in (".docx", ".pptx")
            else self.processing
        )
        if reservation.snapshot["schema_version"] == "2.0":
            if admission is None or actor.session is None:
                raise KnowledgeError("authority_denied", 403)
            try:
                parent = await admission.sessions.verify(actor.session)
            except IngestAuthorityDenied:
                raise KnowledgeError("authority_denied", 403) from None
            except SessionAuthorityUnavailable:
                raise KnowledgeError("backend_unavailable", 503) from None
        async with self.transaction(
            actor, processing=reservation.snapshot["schema_version"] == "2.0"
        ) as (s, role):
            r = reservation
            if parent is not None:
                identity = await s.execute(
                    text("""SELECT id FROM iam.users WHERE id=:user_id
                      AND issuer=:ingest_issuer AND subject=:ingest_subject FOR SHARE"""),
                    {
                        **actor.params(),
                        "ingest_issuer": parent.binding.issuer,
                        "ingest_subject": parent.binding.subject,
                    },
                )
                if identity.scalar_one_or_none() is None:
                    raise KnowledgeError("authority_denied", 403)
            p = {
                **actor.params(),
                "base_id": r.base_id,
                "document_id": r.document_id,
                "id": r.version_id,
                "token": r.token,
            }
            await self.base(s, actor, role, r.base_id, "write")
            doc = (
                (
                    await s.execute(
                        text(
                            "SELECT * FROM knowledge.documents WHERE "
                            + SCOPE
                            + " AND id=:document_id AND base_id=:base_id FOR UPDATE"
                        ),
                        p,
                    )
                )
                .mappings()
                .one()
            )
            if doc["deleted_at"] is not None:
                raise KnowledgeError("document_deleted", 409)
            row = (
                (
                    await s.execute(
                        text(
                            "SELECT *,clock_timestamp() AS db_now FROM knowledge.document_versions WHERE "
                            + SCOPE
                            + " AND id=:id AND document_id=:document_id FOR UPDATE"
                        ),
                        p,
                    )
                )
                .mappings()
                .one()
            )
            if row["receipt_phase"] == "accepted":
                return receipt_view(row)
            if canonical(self.reservation(actor, row, True, False).snapshot) != canonical(
                r.snapshot
            ):
                raise KnowledgeError("corrupt_document", 422)
            if (
                row["reservation_token"] != r.token
                or cast(datetime, row["reservation_until"]) <= cast(datetime, row["db_now"])
                or row["receipt_phase"] not in ("reserved", "unknown")
                or row["uploader_id"] != actor.user_id
            ):
                raise KnowledgeError("lease_lost", 409)
            initial = uuid5(r.version_id, "ingestion")
            runtime = uuid5(r.version_id, "runtime")
            grant_params: dict[str, object] = {
                "ciphertext": None,
                "key_id": None,
                "issued": None,
                "expiry": None,
                "payload_hash": None,
                "payload_size": None,
            }
            if row["intake_contract_version"] == "2.0":
                if admission is None or parent is None:
                    raise KnowledgeError("authority_denied", 403)
                exact_intake = canonical(r.snapshot)
                exact_intake_hash = hashlib.sha256(exact_intake).hexdigest()
                exact_prefix = r.original_key.split("/original/", 1)[0]
                if (
                    intake_hash != exact_intake_hash
                    or intake_size != len(exact_intake)
                    or intake_key != exact_prefix + "/intake/" + exact_intake_hash + ".json"
                ):
                    raise KnowledgeError("corrupt_document", 422)
                # Reconstruct exactly the object that the service has written
                # and read back. It contains no envelope, avoiding circular hashes.
                payload: Payload = {
                    k: r.snapshot[k]
                    for k in (
                        "schema_version",
                        "tenant_id",
                        "workspace_id",
                        "base_id",
                        "document_id",
                        "document_version_id",
                        "runtime_job_id",
                        "ingestion_job_id",
                        "uploader_id",
                        "profile_sha256",
                        "authority_ref",
                    )
                }
                payload.update(
                    intake={"key": intake_key, "sha256": intake_hash, "size_bytes": intake_size},
                    original_sha256=str(row["checksum_sha256"]).strip(),
                )
                validate_processing("IngestionPayloadV2", payload)
                raw_payload = canonical_intake(payload)
                digest = hashlib.sha256(raw_payload).hexdigest()
                prefix = r.original_key.split("/original/", 1)[0]
                if payload_ref != prefix + "/job/" + digest + ".json":
                    raise KnowledgeError("corrupt_document", 422)
                now = (await s.execute(text("SELECT clock_timestamp()"))).scalar_one()
                aad: Payload = {
                    "purpose": "knowledge_parse_chunk",
                    "revision": "1.0",
                    "key_id": admission.key_id,
                    **{
                        k: payload[k]
                        for k in (
                            "tenant_id",
                            "workspace_id",
                            "base_id",
                            "document_id",
                            "document_version_id",
                            "runtime_job_id",
                            "ingestion_job_id",
                        )
                    },
                    "user_id": str(actor.user_id),
                    "deletion_epoch": int(doc["deletion_epoch"]),
                    "original_sha256": payload["original_sha256"],
                    "intake_sha256": intake_hash,
                    "payload_sha256": digest,
                    "admission_plan_sha256": str(row["profile_sha256"]),
                    "processing_profile_sha256": str(row["processing_profile_sha256"]),
                }
                # The immutable SQL pin must match the current trusted issuer;
                # never repin an existing reservation after configuration change.
                if (
                    hashlib.sha256(admission.profile_bytes).hexdigest()
                    != row["processing_profile_sha256"]
                ):
                    raise KnowledgeError("backend_unavailable", 503)
                envelope = admission.cipher.issue(aad, parent, now=now)
                grant_params = {
                    "ciphertext": envelope.ciphertext,
                    "key_id": envelope.key_id,
                    "issued": envelope.issued_at,
                    "expiry": envelope.expires_at,
                    "payload_hash": digest,
                    "payload_size": len(raw_payload),
                }
            await s.execute(
                text("""INSERT INTO runtime.jobs(tenant_id,workspace_id,id,job_type,payload_ref,max_attempts,
                  ingest_authority_ciphertext,ingest_authority_key_id,ingest_authority_issued_at,
                  ingest_authority_expires_at,ingest_payload_sha256,ingest_payload_size_bytes)
                VALUES(:tenant_id,:workspace_id,:runtime,'ingest',:payload_ref,3,
                  :ciphertext,:key_id,:issued,:expiry,:payload_hash,:payload_size)"""),
                {**p, "runtime": runtime, "payload_ref": payload_ref, **grant_params},
            )
            await s.execute(
                text("""INSERT INTO knowledge.ingestion_jobs(tenant_id,workspace_id,id,document_version_id,runtime_job_id)
                VALUES(:tenant_id,:workspace_id,:initial,:id,:runtime)"""),
                {**p, "initial": initial, "runtime": runtime},
            )
            # New queue identities have no pre-existing locks; all inserts share this commit.
            now = cast(datetime, row["db_now"])
            await s.execute(
                text(
                    """UPDATE knowledge.document_versions SET receipt_phase='accepted',accepted_at=:now,
                receipt_terminal_at=:now,receipt_expires_at=:expires,receipt_error_code=NULL,
                detected_mime=:mime,intake_ref=:intake_ref,intake_sha256=:intake_hash,intake_size_bytes=:intake_size,
                initial_ingestion_job_id=:initial WHERE """
                    + SCOPE
                    + " AND id=:id AND reservation_token=:token"
                ),
                {
                    **p,
                    "now": now,
                    "expires": now + timedelta(days=30),
                    "mime": mime,
                    "intake_ref": intake_key,
                    "intake_hash": intake_hash,
                    "intake_size": intake_size,
                    "initial": initial,
                },
            )
            await self.audit(s, actor, "knowledge.upload.accepted", r.version_id)
            event: Payload = {
                "schema_version": "1.0",
                "event_id": str(uuid5(r.version_id, "accepted-event")),
                "event_type": "knowledge.upload.accepted.v1",
                "tenant_id": str(actor.tenant_id),
                "workspace_id": str(actor.workspace_id),
                "base_id": str(r.base_id),
                "document_id": str(r.document_id),
                "document_version_id": str(r.version_id),
                "ingestion_job_id": str(initial),
                "runtime_job_id": str(runtime),
                "checksum_sha256": str(row["checksum_sha256"]).strip(),
                "accepted_at": now.isoformat(),
            }
            validate("IngestionAcceptedEvent", event)
            await PostgresOutboxEventBus(self.factory).publish_in_transaction(
                s,
                "knowledge.upload.accepted",
                f"{actor.tenant_id}:{actor.workspace_id}",
                event,
                aggregate_type="knowledge.document_version",
                aggregate_id=r.version_id,
                event_id=str(event["event_id"]),
                event_type="knowledge.upload.accepted.v1",
            )
            updated = (
                (
                    await s.execute(
                        text(
                            "SELECT *,clock_timestamp() AS db_now FROM knowledge.document_versions WHERE "
                            + SCOPE
                            + " AND id=:id"
                        ),
                        p,
                    )
                )
                .mappings()
                .one()
            )
            if parent is not None:
                parent.require_fresh()
            return receipt_view(updated)

    async def recover_acceptance(
        self, actor: Actor, reservation: Reservation, key: str, request_hash: str
    ) -> Payload:
        """Confirm this exact upload after an uncertain commit, with fresh authority."""
        async with self.transaction(actor) as (s, role):
            await self.base(s, actor, role, reservation.base_id, "write")
            row = (
                (
                    await s.execute(
                        text(
                            "SELECT *,clock_timestamp() AS db_now FROM knowledge.document_versions WHERE "
                            + SCOPE
                            + " AND id=:id FOR UPDATE"
                        ),
                        {**actor.params(), "id": reservation.version_id},
                    )
                )
                .mappings()
                .one_or_none()
            )
            if row is None:
                raise KnowledgeError("backend_unavailable", 503)
            if row["uploader_id"] != actor.user_id:
                raise KnowledgeError("not_found", 404)
            if (
                row["base_id"] != reservation.base_id
                or row["document_id"] != reservation.document_id
                or row["upload_key"] != key
            ):
                raise KnowledgeError("backend_unavailable", 503)
            if row["request_sha256"] != request_hash:
                raise KnowledgeError("idempotency_hash_conflict", 409)
            if row["receipt_phase"] != "accepted":
                raise KnowledgeError("backend_unavailable", 503)
            return receipt_view(row)

    async def mark_problem(
        self, actor: Actor, reservation: Reservation, code: str, unknown: bool
    ) -> None:
        async with self.transaction(actor) as (s, role):
            r = reservation
            await self.base(s, actor, role, r.base_id, "write")
            p = {**actor.params(), "id": r.version_id, "token": r.token, "code": code}
            if unknown:
                sql = (
                    "UPDATE knowledge.document_versions SET receipt_phase='unknown',receipt_error_code='backend_unavailable' WHERE "
                    + SCOPE
                    + " AND id=:id AND reservation_token=:token AND receipt_phase IN ('reserved','unknown') AND reservation_until>clock_timestamp()"
                )
            else:
                sql = (
                    "UPDATE knowledge.document_versions SET receipt_phase='failed',receipt_error_code=:code,receipt_terminal_at=clock_timestamp(),receipt_expires_at=clock_timestamp()+interval '30 days' WHERE "
                    + SCOPE
                    + " AND id=:id AND reservation_token=:token AND receipt_phase IN ('reserved','unknown') AND reservation_until>clock_timestamp()"
                )
                # One DB timestamp for exact retention equality.
                sql = sql.replace("clock_timestamp()", "statement_timestamp()")
            await s.execute(text(sql), p)

    async def receipt(
        self,
        actor: Actor,
        *,
        version_id: UUID | None = None,
        base_id: UUID | None = None,
        key: str | None = None,
    ) -> Payload:
        async with self.transaction(actor) as (s, role):
            p = {**actor.params(), "id": version_id, "base_id": base_id, "key": key}
            selector = "id=:id" if version_id else "base_id=:base_id AND upload_key=:key"
            row = (
                (
                    await s.execute(
                        text(
                            "SELECT *,clock_timestamp() AS db_now FROM knowledge.document_versions WHERE "
                            + SCOPE
                            + " AND "
                            + selector
                        ),
                        p,
                    )
                )
                .mappings()
                .one_or_none()
            )
            if row is None or row["receipt_phase"] is None:
                raise KnowledgeError("not_found", 404)
            _, actions = await self.base(s, actor, role, UUID(str(row["base_id"])))
            if "manage" not in actions and not (
                "write" in actions and row["uploader_id"] == actor.user_id
            ):
                raise KnowledgeError("not_found", 404)
            return receipt_view(row)

    @staticmethod
    def control_view(row: Row) -> Payload:
        deleted = cast(datetime | None, row["deleted_at"])
        return {
            "id": str(row["id"]),
            "base_id": str(row["base_id"]),
            "revision": int(str(row["revision"])),
            "created_at": timestamp(row["created_at"]),
            "deleted_at": timestamp(deleted),
            "restore_until": timestamp(deleted + timedelta(days=30)) if deleted else None,
        }

    async def document(self, actor: Actor, document_id: UUID) -> Payload:
        async with self.transaction(actor) as (s, role):
            row = (
                (
                    await s.execute(
                        text(
                            "SELECT * FROM knowledge.documents WHERE "
                            + SCOPE
                            + " AND id=:document_id"
                        ),
                        {**actor.params(), "document_id": document_id},
                    )
                )
                .mappings()
                .one_or_none()
            )
            if row is None:
                raise KnowledgeError("not_found", 404)
            _, actions = await self.base(s, actor, role, UUID(str(row["base_id"])))
            if row["deleted_at"] and "manage" not in actions:
                raise KnowledgeError("not_found", 404)
            return self.control_view(row)

    async def locked_document(
        self, session: AsyncSession, actor: Actor, role: str, document_id: UUID
    ) -> tuple[Row, set[str]]:
        params = {**actor.params(), "document_id": document_id}
        scope = " FROM knowledge.documents WHERE " + SCOPE + " AND id=:document_id"
        base_id = (
            await session.execute(text("SELECT base_id" + scope), params)
        ).scalar_one_or_none()
        if base_id is None:
            raise KnowledgeError("not_found", 404)
        _, actions = await self.base(session, actor, role, base_id)
        row = (
            (await session.execute(text("SELECT *" + scope + " FOR UPDATE"), params))
            .mappings()
            .one_or_none()
        )
        if row is None:
            raise KnowledgeError("not_found", 404)
        return row, actions

    @staticmethod
    def lifecycle_view(row: Row, now: datetime) -> Payload:
        deleted = cast(datetime | None, row["deleted_at"])
        deadline = deleted + timedelta(hours=720) if deleted else None
        state = "active"
        if deleted is not None:
            state = "deleted"
        if row["purge_claim_id"] is not None:
            state = "purge_claimed"
        if row["purged_at"] is not None:
            state = "purged"
        result: Payload = {
            "document_id": str(row["id"]),
            "base_id": str(row["base_id"]),
            "revision": int(row["revision"]),
            "deleted_at": timestamp(deleted),
            "restore_until": timestamp(deadline),
            "purged_at": timestamp(row["purged_at"]),
            "publication_suspended": bool(row["publication_suspended"]),
            "state": state,
            "restore_eligible_by_time": bool(state == "deleted" and deadline and now < deadline),
        }
        validate("KnowledgeLifecycle", result)
        return result

    async def lifecycle(self, actor: Actor, document_id: UUID) -> Payload:
        async with self.transaction(actor) as (session, role):
            document, actions = await self.locked_document(session, actor, role, document_id)
            if "manage" not in actions:
                raise KnowledgeError("forbidden", 403)
            now = (await session.execute(text("SELECT clock_timestamp()"))).scalar_one()
            return self.lifecycle_view(document, now)

    async def record_lifecycle(
        self, session: AsyncSession, actor: Actor, row: Row, action: str
    ) -> None:
        event_type = f"knowledge.document.{action}"
        await self.audit(session, actor, event_type, row["id"])
        payload: Payload = {
            "schema_version": "1.0",
            "tenant_id": str(actor.tenant_id),
            "workspace_id": str(actor.workspace_id),
            "document_id": str(row["id"]),
            "revision": int(row["revision"]),
            "deletion_epoch": int(row["deletion_epoch"]),
            "action": action,
        }
        validate("KnowledgeLifecycleEvent", payload)
        await PostgresOutboxEventBus(self.factory).publish_in_transaction(
            session,
            event_type,
            f"{actor.tenant_id}:{actor.workspace_id}",
            payload,
            aggregate_type="knowledge.document",
            aggregate_id=row["id"],
            event_type=f"{event_type}.v1",
        )

    async def delete_document(self, actor: Actor, document_id: UUID, expected: int) -> Payload:
        async with self.transaction(actor) as (session, role):
            doc, actions = await self.locked_document(session, actor, role, document_id)
            if "manage" not in actions:
                raise KnowledgeError("forbidden", 403)
            self.cas(doc, expected)
            now = (await session.execute(text("SELECT clock_timestamp()"))).scalar_one()
            if doc["deleted_at"] is not None:
                return self.lifecycle_view(doc, now)
            params = {**actor.params(), "document_id": document_id, "now": now}
            versions = (
                (
                    await session.execute(
                        text("""
                SELECT id, status FROM knowledge.document_versions
                WHERE tenant_id=:tenant_id AND workspace_id=:workspace_id AND document_id=:document_id
                ORDER BY id FOR UPDATE
            """),
                        params,
                    )
                )
                .mappings()
                .all()
            )
            params["versions"] = [version["id"] for version in versions]
            jobs = (
                (
                    await session.execute(
                        text("""
                SELECT id,runtime_job_id FROM knowledge.ingestion_jobs
                WHERE tenant_id=:tenant_id AND workspace_id=:workspace_id
                  AND document_version_id=ANY(CAST(:versions AS uuid[])) AND status IN ('queued','running')
                ORDER BY id FOR UPDATE
            """),
                        params,
                    )
                )
                .mappings()
                .all()
            )
            params["jobs"] = [job["id"] for job in jobs]
            params["runtime"] = [
                job["runtime_job_id"] for job in jobs if job["runtime_job_id"] is not None
            ]
            await session.execute(
                text("""
                SELECT id FROM runtime.jobs WHERE tenant_id=:tenant_id AND workspace_id=:workspace_id
                  AND id=ANY(CAST(:runtime AS uuid[])) ORDER BY id FOR UPDATE
            """),
                params,
            )
            params["suspend"] = any(version["status"] == "published" for version in versions)
            updated = (
                (
                    await session.execute(
                        text("""
                UPDATE knowledge.documents SET deleted_at=:now, revision=revision+1,
                  deletion_epoch=deletion_epoch+1, publication_suspended=publication_suspended OR :suspend
                WHERE tenant_id=:tenant_id AND workspace_id=:workspace_id AND id=:document_id
                RETURNING *
            """),
                        params,
                    )
                )
                .mappings()
                .one()
            )
            await session.execute(
                text("""
                UPDATE knowledge.document_versions SET status='failed'
                WHERE tenant_id=:tenant_id AND workspace_id=:workspace_id
                  AND id=ANY(CAST(:versions AS uuid[])) AND status IN ('draft','ingesting')
                  AND id IN (SELECT document_version_id FROM knowledge.ingestion_jobs
                      WHERE tenant_id=:tenant_id AND workspace_id=:workspace_id
                        AND id=ANY(CAST(:jobs AS uuid[])))
            """),
                params,
            )
            await session.execute(
                text("""
                UPDATE knowledge.ingestion_jobs SET status='failed',error_code='document_deleted',finished_at=:now
                WHERE tenant_id=:tenant_id AND workspace_id=:workspace_id AND id=ANY(CAST(:jobs AS uuid[]))
            """),
                params,
            )
            await session.execute(
                text("""
                UPDATE runtime.jobs SET status='dead',leased_by=NULL,leased_until=NULL,lease_token=NULL,
                     closed_reason=CASE WHEN attempt>0 THEN 'outcome_unknown' ELSE 'authority_denied' END
                WHERE tenant_id=:tenant_id AND workspace_id=:workspace_id
                  AND id=ANY(CAST(:runtime AS uuid[])) AND status IN ('queued','leased')
            """),
                params,
            )
            await self.record_lifecycle(session, actor, updated, "deleted")
            return self.lifecycle_view(updated, now)

    async def versions(
        self, actor: Actor, document_id: UUID, limit: int, cursor: str | None, secret: str
    ) -> Payload:
        async with self.transaction(actor) as (session, role):
            doc, actions = await self.locked_document(session, actor, role, document_id)
            if doc["deleted_at"] is not None:
                raise KnowledgeError("not_found", 404)
            if not {"read", "manage"} & actions:
                raise KnowledgeError("forbidden", 403)
            manage = "manage" in actions
            scope = binding(
                actor, f"versions:{doc['base_id']}:{document_id}:{','.join(sorted(actions))}"
            )
            position = decode(secret, scope, cursor)
            revision = int(doc["revision"])
            before_version = None
            before_id = None
            if position:
                page_revision, before = position[0].split(":")
                if int(page_revision) != revision:
                    raise KnowledgeError("stale_version", 409)
                before_version, before_id = int(before), UUID(position[1])
            params = {
                **actor.params(),
                "document_id": document_id,
                "limit": limit + 1,
                "manage": manage,
                "write": "write" in actions,
                "before": before_version,
                "before_id": before_id,
            }
            published = (
                await session.execute(
                    text(
                        "SELECT id FROM knowledge.document_versions WHERE "
                        + SCOPE
                        + " AND document_id=:document_id AND status='published'"
                    ),
                    params,
                )
            ).scalar_one_or_none()
            rows = (
                (
                    await session.execute(
                        text("""
                    SELECT v.id, v.version, v.status, v.created_at, v.published_at, v.parse_manifest_ref,
                           j.id AS job_id, j.status AS job_status, j.attempt, j.error_code, j.finished_at
                    FROM knowledge.document_versions v
                    LEFT JOIN knowledge.ingestion_jobs j ON
                        (j.tenant_id,j.workspace_id,j.document_version_id,j.id)
                        =(v.tenant_id,v.workspace_id,v.id,COALESCE(v.active_ingestion_job_id,v.initial_ingestion_job_id))
                        AND (:manage OR (:write AND v.uploader_id=:user_id))
                    WHERE v.tenant_id=:tenant_id AND v.workspace_id=:workspace_id
                      AND v.document_id=:document_id
                      AND (v.receipt_phase='accepted' OR v.receipt_phase IS NULL)
                      AND (:manage OR v.status IN ('published','superseded') OR v.uploader_id=:user_id)
                      AND (CAST(:before AS integer) IS NULL OR (v.version,v.id)<(:before,:before_id))
                    ORDER BY v.version DESC, v.id DESC LIMIT :limit
                """),
                        params,
                    )
                )
                .mappings()
                .all()
            )
            if not manage and not rows and position is None:
                raise KnowledgeError("not_found", 404)
            items: list[JsonValue] = []
            for row in rows[:limit]:
                job: Payload | None = None
                if row["job_id"] is not None:
                    status = str(row["job_status"])
                    job = {
                        "ingestion_job_id": str(row["job_id"]),
                        "status": status,
                        "attempt": int(row["attempt"]),
                        "finished_at": timestamp(row["finished_at"]),
                        **job_diagnostics(status, row["parse_manifest_ref"], row["error_code"]),
                    }
                items.append(
                    {
                        "version_id": str(row["id"]),
                        "version": int(row["version"]),
                        "status": str(row["status"]),
                        "created_at": timestamp(row["created_at"]),
                        "published_at": timestamp(row["published_at"]),
                        "latest_ingestion_job": job,
                    }
                )
            next_cursor = None
            if len(rows) > limit:
                last = rows[limit - 1]
                next_cursor = encode(
                    secret, scope, (f"{revision}:{last['version']}", str(last["id"]))
                )
            published_id = str(published) if published else None
            suspended = bool(doc["publication_suspended"])
            result: Payload = {
                "schema_version": "1.0",
                "document_id": str(document_id),
                "revision": revision,
                "publication_suspended": suspended,
                "published_version_id": published_id,
                "serving_version_id": None if suspended else published_id,
                "items": items,
                "next_cursor": next_cursor,
            }
            validate("KnowledgeVersionPage", result)
            return result

    async def documents(
        self,
        actor: Actor,
        base_id: UUID,
        limit: int,
        before: tuple[str, str] | None,
        include_deleted: bool,
    ) -> list[Payload]:
        async with self.transaction(actor) as (s, role):
            _, actions = await self.base(s, actor, role, base_id)
            if not ({"read", "manage"} & actions) or (include_deleted and "manage" not in actions):
                raise KnowledgeError("forbidden", 403)
            p = {
                **actor.params(),
                "base_id": base_id,
                "manage": "manage" in actions,
                "deleted": include_deleted,
                "limit": limit + 1,
                "before_time": datetime.fromisoformat(before[0]) if before else None,
                "before_id": UUID(before[1]) if before else None,
            }
            rows = (
                (
                    await s.execute(
                        text("""SELECT d.* FROM knowledge.documents d
                WHERE d.tenant_id=:tenant_id AND d.workspace_id=:workspace_id AND d.base_id=:base_id
                AND (:deleted OR d.deleted_at IS NULL) AND (:manage OR EXISTS (
                  SELECT 1 FROM knowledge.document_versions v WHERE v.tenant_id=d.tenant_id AND v.workspace_id=d.workspace_id
                  AND v.document_id=d.id AND (v.status IN ('published','superseded') OR v.uploader_id=:user_id)))
                AND (CAST(:before_time AS timestamptz) IS NULL OR (d.created_at,d.id)<(:before_time,:before_id))
                ORDER BY d.created_at DESC,d.id DESC LIMIT :limit"""),
                        p,
                    )
                )
                .mappings()
                .all()
            )
            return [self.control_view(r) for r in rows]

    async def job(self, actor: Actor, job_id: UUID) -> Payload:
        async with self.transaction(actor) as (s, role):
            row = (
                (
                    await s.execute(
                        text(
                            "SELECT * FROM knowledge.ingestion_jobs WHERE " + SCOPE + " AND id=:id"
                        ),
                        {**actor.params(), "id": job_id},
                    )
                )
                .mappings()
                .one_or_none()
            )
            if row is None:
                raise KnowledgeError("not_found", 404)
            version = (
                (
                    await s.execute(
                        text(
                            "SELECT * FROM knowledge.document_versions WHERE "
                            + SCOPE
                            + " AND id=:id"
                        ),
                        {**actor.params(), "id": row["document_version_id"]},
                    )
                )
                .mappings()
                .one()
            )
            _, actions = await self.base(s, actor, role, UUID(str(version["base_id"])))
            if "manage" not in actions and not (
                "write" in actions and version["uploader_id"] == actor.user_id
            ):
                raise KnowledgeError("not_found", 404)
            result: Payload = {
                "ingestion_job_id": str(row["id"]),
                "document_version_id": str(row["document_version_id"]),
                "status": str(row["status"]),
                # There is no durable D substage in C. Expose only the C
                # milestone actually observed; a running job is not terminal.
                "stage": "queued"
                if row["status"] == "queued"
                else (
                    ("chunk" if version["parse_manifest_ref"] is not None else "parse")
                    if row["status"] == "running"
                    else "terminal"
                ),
                "attempt": int(str(row["attempt"])),
                # Processing diagnostics have a separate internal vocabulary.
                # Project into the existing public contract; no new endpoint,
                # enum or leaked parser exception is needed for these failures.
                "error_code": {
                    "integrity_mismatch": "corrupt_document",
                    "outcome_unknown": "unsafe_retry",
                }.get(str(row["error_code"]), cast(str | None, row["error_code"])),
                "missing_units": [],
                "finished_at": timestamp(row["finished_at"]),
            }
            validate("JobView", result)
            return result
