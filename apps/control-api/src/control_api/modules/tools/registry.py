"""Workspace-scoped registry. Each mutation participates in the caller's transaction."""

import json
import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID

from agent_contracts.manifest import compute_bundle_sha256
from agent_contracts.tool_identity import version_identity
from agent_contracts.tool_spec import CreateGrant, CreateTool, Document, validate_tool_spec
from control_api.core.authorization import require_permission
from control_api.core.settings import settings
from fastapi import HTTPException
from platform_common.principal import AuthenticatedPrincipal
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

MANAGERS = ("owner", "admin")


def check_profile(spec: Document) -> None:
    validate_tool_spec(spec)
    code = {"type": "string", "enum": ["DEMO-01"]}

    def profile(**fields: Any) -> Document:
        return {
            "type": "object",
            "properties": fields,
            "required": list(fields),
            "additionalProperties": False,
        }

    if spec["kind"] == "builtin":
        key = "lookup_test_item"
        inputs = profile(itemCode=code)
        outputs = profile(itemCode=code, available={"type": "boolean"})
    else:
        key = "create_test_draft"
        inputs = profile(itemCode=code, quantity={"type": "integer", "minimum": 1, "maximum": 10})
        outputs = profile(draftId={"type": "string", "minLength": 1, "maxLength": 64})
    if (spec["toolKey"], spec["inputSchema"], spec["outputSchema"]) != (key, inputs, outputs):
        raise HTTPException(422, "Unsupported connector profile")


@dataclass
class Registry:
    session: AsyncSession
    actor: AuthenticatedPrincipal

    @property
    def scope(self) -> Document:
        return {
            "tenant": self.actor.tenant_id,
            "workspace": self.actor.workspace_id,
            "actor": self.actor.user_id,
            "role": self.actor.roles[0],
        }

    async def authorize(self, action: str) -> None:
        require_permission(self.actor, "tool:" + action)
        role = self.actor.roles[0]
        if role not in ("owner", "admin", "developer", "operator") or (
            action != "read" and role not in MANAGERS
        ):
            raise HTTPException(403, "Permission denied")
        result = await self.session.execute(
            text("""
            SELECT 1 FROM iam.memberships m
            JOIN iam.workspaces w ON w.tenant_id=m.tenant_id AND w.id=m.workspace_id
            JOIN iam.tenants t ON t.id=m.tenant_id
            WHERE m.tenant_id=:tenant AND m.workspace_id=:workspace AND m.user_id=:actor
            AND m.role=:role AND m.status='active' AND w.status='active' AND t.status='active'
            FOR SHARE OF m,w,t
        """),
            self.scope,
        )
        if not result.scalar_one_or_none():
            raise HTTPException(403, "Inactive membership")

    async def audit(self, action: str, resource: str) -> None:
        await self.session.execute(
            text("""
            INSERT INTO governance.audit_events
            (tenant_id,workspace_id,actor_subject,action,resource_type,resource_id,outcome)
            VALUES (:tenant,:workspace,:actor_subject,:action,'tool',:resource,'succeeded')
        """),
            dict(
                self.scope, actor_subject=str(self.actor.user_id), action=action, resource=resource
            ),
        )

    async def parent(self, tool_id: UUID, *, lock: bool = True) -> Document:
        sql = """SELECT * FROM catalog.tools
                 WHERE tenant_id=:tenant AND workspace_id=:workspace AND id=:tool"""
        if lock:
            sql += " FOR UPDATE"
        elif self.actor.roles[0] not in MANAGERS:
            sql += " AND " + VISIBLE
        row = (
            (await self.session.execute(text(sql), dict(self.scope, tool=tool_id)))
            .mappings()
            .one_or_none()
        )
        if not row:
            raise HTTPException(404, "Tool not found")
        return dict(row)

    async def create(self, tool: CreateTool) -> tuple[Document, bool]:
        await self.authorize("create")
        args = dict(self.scope, key=tool.toolKey, name=tool.displayName, kind=tool.kind)
        if (tool.toolKey, tool.kind) not in {
            ("lookup_test_item", "builtin"),
            ("create_test_draft", "http"),
        }:
            raise HTTPException(422, "Unsupported connector")
        inserted = (
            await self.session.execute(
                text("""
            INSERT INTO catalog.tools (tenant_id,workspace_id,tool_key,display_name,kind)
            VALUES (:tenant,:workspace,:key,:name,:kind)
            ON CONFLICT (tenant_id,workspace_id,tool_key) DO NOTHING RETURNING id
        """),
                args,
            )
        ).scalar_one_or_none()
        if inserted:
            await self.audit("tool.create", str(inserted))
        else:
            inserted = (
                await self.session.execute(
                    text("""
                SELECT id FROM catalog.tools WHERE tenant_id=:tenant AND workspace_id=:workspace
                AND tool_key=:key AND display_name=:name AND kind=:kind FOR SHARE
            """),
                    args,
                )
            ).scalar_one_or_none()
            if not inserted:
                raise HTTPException(409, "Tool identity conflict")
            return dict(id=str(inserted), **tool.model_dump()), False
        return dict(id=str(inserted), **tool.model_dump()), True

    async def target(self, spec: Document) -> Document:
        if spec["kind"] == "builtin":
            return {
                "builtinKey": "lookup_test_item",
                "implementationRevision": 1,
                "environment": settings.environment,
            }
        connection = spec["executionConfig"]["connectionId"]
        approved = settings.tool_test_targets.get(
            f"{self.actor.tenant_id}/{self.actor.workspace_id}/{connection}"
        )
        if (
            not approved
            or settings.environment not in {"development", "test"}
            or approved.get("environment") != settings.environment
            or approved.get("connectorProfile") != "synthetic-draft-v1"
            or str(UUID(approved.get("accountBindingId", ""))) != approved.get("accountBindingId")
        ):
            raise HTTPException(422, "Unapproved target")
        origin = urlsplit(approved.get("normalizedOrigin", ""))
        if (
            origin.scheme != "https"
            or not origin.hostname
            or origin.username
            or origin.password
            or origin.geturl() != f"https://{origin.hostname}"
            or not origin.hostname.endswith(".invalid")
        ):
            raise HTTPException(422, "Unsafe synthetic target")
        config = (
            await self.session.execute(
                text("""
            SELECT config FROM integration.connections WHERE tenant_id=:tenant AND workspace_id=:workspace
            AND id=:connection AND kind='http' AND status='active' FOR SHARE
        """),
                dict(self.scope, connection=UUID(connection)),
            )
        ).scalar_one_or_none()
        if config != approved or set(approved) != {
            "environment",
            "normalizedOrigin",
            "connectorProfile",
            "accountBindingId",
        }:
            raise HTTPException(422, "Invalid target")
        return dict(approved, connectionId=connection, method="POST", path="/drafts")

    async def publish(self, tool_id: UUID, spec: Document) -> tuple[Document, bool]:
        await self.authorize("publish")
        check_profile(spec)
        parent = await self.parent(tool_id)
        if (parent["tool_key"], parent["kind"]) != (spec["toolKey"], spec["kind"]):
            raise HTTPException(409, "Tool identity mismatch")
        target = await self.target(spec)
        identity = version_identity(spec, target)
        target_digest = identity["targetDigest"]
        digest = identity["toolDigest"]
        config = {
            "schemaVersion": spec["schemaVersion"],
            "executionConfig": spec["executionConfig"],
            "target": target,
            "targetDigest": target_digest,
        }
        args = dict(
            self.scope,
            tool=tool_id,
            version=spec["version"],
            risk=spec["risk"],
            digest=digest,
            inputs=json.dumps(spec["inputSchema"]),
            outputs=json.dumps(spec["outputSchema"]),
            config=json.dumps(config),
        )
        existing = (
            (
                await self.session.execute(
                    text("""
            SELECT version FROM catalog.tool_versions WHERE tenant_id=:tenant AND workspace_id=:workspace AND tool_id=:tool
            ORDER BY version DESC LIMIT 1
        """),
                    args,
                )
            )
            .mappings()
            .one_or_none()
        )
        if existing and existing["version"] >= spec["version"]:
            replay = (
                await self.session.execute(
                    text("""
                SELECT id FROM catalog.tool_versions WHERE tenant_id=:tenant AND workspace_id=:workspace
                AND tool_id=:tool AND version=:version AND sha256=:digest AND risk=:risk
                AND input_schema=CAST(:inputs AS jsonb) AND output_schema=CAST(:outputs AS jsonb)
                AND execution_config=CAST(:config AS jsonb)
            """),
                    args,
                )
            ).scalar_one_or_none()
            if not replay:
                raise HTTPException(409, "Version conflict")
            return {"id": str(replay), "version": spec["version"], "sha256": digest}, False
        version_id = (
            await self.session.execute(
                text("""
            INSERT INTO catalog.tool_versions
            (tenant_id,workspace_id,tool_id,version,input_schema,output_schema,execution_config,risk,sha256)
            VALUES (:tenant,:workspace,:tool,:version,CAST(:inputs AS jsonb),CAST(:outputs AS jsonb),
                    CAST(:config AS jsonb),:risk,:digest) RETURNING id
        """),
                args,
            )
        ).scalar_one()
        await self.audit("tool.publish", str(version_id))
        return {"id": str(version_id), "version": spec["version"], "sha256": digest}, True

    async def grant_page(
        self, tool_id: UUID, limit: int, cursor: str | None
    ) -> tuple[Document, str]:
        await self.authorize("grant")
        parent = await self.parent(tool_id)
        page = await self.page("tool_grants", tool_id, limit, cursor)
        return page, etag(parent)

    async def mutate(
        self, tool_id: UUID, match: str | None, request: CreateGrant | UUID
    ) -> tuple[str, int, str]:
        await self.authorize("grant")
        if match is None:
            raise HTTPException(428, "If-Match required")
        if not re.fullmatch(r'"[a-f0-9-]{36}:[0-9]{1,19}"', match):
            raise HTTPException(422, "Strong tag required")
        parent = await self.parent(tool_id)
        if etag(parent) != match:
            raise HTTPException(412, "Grant revision changed")
        # The database owns grant UUID allocation, revision CAS and the audit row.
        revoke = isinstance(request, UUID)
        row = (
            await self.session.execute(
                text("""
                    SELECT grant_id, revision
                    FROM catalog.mutate_tool_grant(:tool, :revision, :role, :revoke_id)
                """),
                {
                    "tool": tool_id,
                    "revision": parent["grant_revision"],
                    "role": None if isinstance(request, UUID) else request.principalKey,
                    "revoke_id": request if revoke else None,
                },
            )
        ).one_or_none()
        if row is None:
            raise HTTPException(404, "Grant not found")
        if row.revision == parent["grant_revision"]:
            return str(row.grant_id), 200, match
        next_tag = etag(dict(parent, grant_revision=row.revision))
        return str(row.grant_id), 204 if revoke else 201, next_tag

    async def page(
        self, collection: str, tool_id: UUID | None, limit: int, cursor: str | None
    ) -> Document:
        await self.authorize("grant" if collection == "tool_grants" else "read")
        if tool_id is not None and collection != "tool_grants":
            await self.parent(tool_id, lock=False)
        fields = {
            "tools": 'id,tool_key AS "toolKey",display_name AS "displayName",kind',
            "tool_versions": "id,version,risk,sha256",
            "tool_grants": "id,principal_key AS role,allowed_operation AS operation",
        }
        sql = f"SELECT {fields[collection]} FROM catalog.{collection} WHERE tenant_id=:tenant AND workspace_id=:workspace"
        args = dict(self.scope, tool=tool_id, n=limit + 1)
        if tool_id:
            sql += " AND tool_id=:tool"
        elif self.actor.roles[0] not in MANAGERS:
            sql += " AND " + VISIBLE
        if collection == "tool_grants":
            sql += " AND principal_kind='role' AND allowed_operation='invoke' AND principal_key IN ('owner','admin','developer','operator')"

        def marker(uid: UUID) -> str:
            return compute_bundle_sha256(
                dict(self.scope, collection=collection, tool=str(tool_id), last=str(uid))
            )

        if cursor is not None:
            try:
                last = UUID(cursor[:36])
            except ValueError:
                raise HTTPException(422, "Invalid cursor") from None
            if cursor != str(last) + "." + marker(last):
                raise HTTPException(422, "Invalid cursor")
            args["last"] = last
            sql += " AND id>:last"
        rows = (
            (await self.session.execute(text(sql + " ORDER BY id LIMIT :n"), args)).mappings().all()
        )
        next_cursor = None
        if len(rows) > limit:
            last = rows[limit - 1]["id"]
            next_cursor = str(last) + "." + marker(last)
        return {
            "items": [dict(row, id=str(row["id"])) for row in rows[:limit]],
            "nextCursor": next_cursor,
        }


VISIBLE = """EXISTS (SELECT 1 FROM catalog.tool_grants g WHERE g.tenant_id=:tenant AND g.workspace_id=:workspace
             AND g.tool_id=tools.id AND g.principal_kind='role' AND g.principal_key=:role
             AND g.allowed_operation='invoke')"""


def etag(parent: Document) -> str:
    return f'"{parent["id"]}:{parent["grant_revision"]}"'
