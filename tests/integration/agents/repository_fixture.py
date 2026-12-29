"""Owned PostgreSQL setup for Agent Repository and retrieval tests."""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import psycopg
import pytest
from control_api.core.settings import settings
from control_api.modules.identity.repositories.session_repository import InMemoryRevocationStore
from control_api.modules.identity.services.session_service import session_manager
from run_migrations import run_migrations

ROOT = Path(__file__).resolve().parents[3]
MIGRATIONS_DIR = ROOT / "database/migrations"


def _make_sa_url(conn_url: str) -> str:
    conn_dict = psycopg.conninfo.conninfo_to_dict(conn_url)
    return (
        f"postgresql+asyncpg://{conn_dict['user']}:{conn_dict.get('password', '')}"
        f"@{conn_dict['host']}:{conn_dict['port']}/{conn_dict['dbname']}"
    )


def _seed_tenants_and_workspaces(owner_url: str) -> dict[str, Any]:
    issuer = settings.jwt_issuer
    tenant_1, ws_1a = uuid4(), uuid4()
    tenant_2, ws_2a = uuid4(), uuid4()
    owner_1a, dev_1a, viewer_1a = uuid4(), uuid4(), uuid4()
    owner_2a = uuid4()
    suffix_1 = str(tenant_1)[:8]
    suffix_2 = str(tenant_2)[:8]

    with psycopg.connect(owner_url) as conn:
        # Tenant 1 users
        for uid, sub, email in (
            (owner_1a, f"owner-1a-{suffix_1}", f"owner-1a-{suffix_1}@example.com"),
            (dev_1a, f"dev-1a-{suffix_1}", f"dev-1a-{suffix_1}@example.com"),
            (viewer_1a, f"viewer-1a-{suffix_1}", f"viewer-1a-{suffix_1}@example.com"),
        ):
            conn.execute(
                "INSERT INTO iam.users (id, issuer, subject, display_name, email_normalized) "
                "VALUES (%s, %s, %s, %s, %s)",
                (uid, issuer, sub, sub, email),
            )

        conn.execute(
            "INSERT INTO iam.tenants (id, slug, name, status) VALUES (%s, %s, %s, 'active')",
            (tenant_1, f"tenant-1-{suffix_1}", "Tenant 1"),
        )
        conn.execute(
            "INSERT INTO iam.workspaces (tenant_id, id, slug, name, status) VALUES (%s, %s, %s, %s, 'active')",
            (tenant_1, ws_1a, f"ws-1a-{suffix_1}", "Workspace 1A"),
        )

        for tid, wid, uid, role, m_status in (
            (tenant_1, ws_1a, owner_1a, "owner", "active"),
            (tenant_1, ws_1a, dev_1a, "developer", "active"),
            (tenant_1, ws_1a, viewer_1a, "viewer", "active"),
        ):
            conn.execute(
                "INSERT INTO iam.memberships (tenant_id, workspace_id, user_id, role, status) "
                "VALUES (%s, %s, %s, %s, %s)",
                (tid, wid, uid, role, m_status),
            )

        # Tenant 2 for cross-tenant RLS testing
        conn.execute(
            "INSERT INTO iam.users (id, issuer, subject, display_name, email_normalized) "
            "VALUES (%s, %s, %s, %s, %s)",
            (owner_2a, issuer, f"owner-2a-{suffix_2}", f"owner-2a-{suffix_2}", f"owner-2a-{suffix_2}@example.com"),
        )
        conn.execute(
            "INSERT INTO iam.tenants (id, slug, name, status) VALUES (%s, %s, %s, 'active')",
            (tenant_2, f"tenant-2-{suffix_2}", "Tenant 2"),
        )
        conn.execute(
            "INSERT INTO iam.workspaces (tenant_id, id, slug, name, status) VALUES (%s, %s, %s, %s, 'active')",
            (tenant_2, ws_2a, f"ws-2a-{suffix_2}", "Workspace 2A"),
        )
        conn.execute(
            "INSERT INTO iam.memberships (tenant_id, workspace_id, user_id, role, status) "
            "VALUES (%s, %s, %s, %s, %s)",
            (tenant_2, ws_2a, owner_2a, "owner", "active"),
        )

    return {
        "issuer": issuer,
        "tenant_1": tenant_1,
        "ws_1a": ws_1a,
        "owner_1a": owner_1a,
        "dev_1a": dev_1a,
        "viewer_1a": viewer_1a,
        "tenant_2": tenant_2,
        "ws_2a": ws_2a,
        "owner_2a": owner_2a,
        "dev_1a_sub": f"dev-1a-{suffix_1}",
        "owner_1a_sub": f"owner-1a-{suffix_1}",
        "viewer_1a_sub": f"viewer-1a-{suffix_1}",
        "owner_2a_sub": f"owner-2a-{suffix_2}",
    }


def _seed_dependencies(
    owner_url: str, tenant_id: UUID, workspace_id: UUID
) -> dict[str, Any]:
    model_id = uuid4()
    tool_id = uuid4()
    tool_version_id = uuid4()
    skill_id = uuid4()
    skill_version_id = uuid4()
    kb_id = uuid4()

    with psycopg.connect(owner_url) as conn:
        # 1. Model config
        conn.execute(
            "INSERT INTO catalog.model_configs (tenant_id, workspace_id, id, name, provider, provider_model_id, status) "
            "VALUES (%s, %s, %s, 'gpt-4o-primary', 'openai', 'gpt-4o', 'active')",
            (tenant_id, workspace_id, model_id),
        )

        # 2. Tool & Version & Grants (developer and owner)
        conn.execute(
            "INSERT INTO catalog.tools (tenant_id, workspace_id, id, tool_key, display_name, kind) "
            "VALUES (%s, %s, %s, 'enterprise_search', 'Enterprise Search', 'builtin')",
            (tenant_id, workspace_id, tool_id),
        )
        conn.execute(
            "INSERT INTO catalog.tool_versions (tenant_id, workspace_id, id, tool_id, version, input_schema, output_schema, risk, sha256) "
            "VALUES (%s, %s, %s, %s, 1, '{}', '{}', 'read', %s)",
            (tenant_id, workspace_id, tool_version_id, tool_id, "b" * 64),
        )
        conn.execute(
            "INSERT INTO catalog.tool_grants (tenant_id, workspace_id, tool_id, principal_kind, principal_key, allowed_operation) "
            "VALUES (%s, %s, %s, 'role', 'developer', 'invoke')",
            (tenant_id, workspace_id, tool_id),
        )
        conn.execute(
            "INSERT INTO catalog.tool_grants (tenant_id, workspace_id, tool_id, principal_kind, principal_key, allowed_operation) "
            "VALUES (%s, %s, %s, 'role', 'owner', 'invoke')",
            (tenant_id, workspace_id, tool_id),
        )

        # 3. Skill & Version
        conn.execute(
            "INSERT INTO catalog.skills (tenant_id, workspace_id, id, slug, display_name, status) "
            "VALUES (%s, %s, %s, 'research-skill', 'Research Skill', 'active')",
            (tenant_id, workspace_id, skill_id),
        )
        conn.execute(
            "INSERT INTO catalog.skill_versions (tenant_id, workspace_id, id, skill_id, version, manifest, skill_md, bundle_ref, bundle_sha256) "
            "VALUES (%s, %s, %s, %s, 1, '{}', '# Skill', 's3://skills/v1', %s)",
            (tenant_id, workspace_id, skill_version_id, skill_id, "c" * 64),
        )

        # 4. Knowledge Base & Grants
        conn.execute(
            "INSERT INTO knowledge.bases (tenant_id, workspace_id, id, slug, name, visibility) "
            "VALUES (%s, %s, %s, 'corp-kb', 'Corporate Knowledge', 'restricted')",
            (tenant_id, workspace_id, kb_id),
        )
        conn.execute(
            "INSERT INTO knowledge.base_grants (tenant_id, workspace_id, base_id, principal_kind, principal_key, permission) "
            "VALUES (%s, %s, %s, 'role', 'developer', 'read')",
            (tenant_id, workspace_id, kb_id),
        )
        conn.execute(
            "INSERT INTO knowledge.base_grants (tenant_id, workspace_id, base_id, principal_kind, principal_key, permission) "
            "VALUES (%s, %s, %s, 'role', 'owner', 'read')",
            (tenant_id, workspace_id, kb_id),
        )

    return {
        "model_id": model_id,
        "tool_id": tool_id,
        "tool_version_id": tool_version_id,
        "skill_id": skill_id,
        "skill_version_id": skill_version_id,
        "kb_id": kb_id,
    }





def _create_token(user_id: UUID, issuer: str, subject: str) -> str:
    _, token = session_manager.create_session(user_id=str(user_id), issuer=issuer, subject=subject)
    return token


@pytest.fixture
def repo_test_env(
    isolated_database: dict[str, Any], request: pytest.FixtureRequest, tmp_path: Path
):
    owner_url = isolated_database["owner_url"]
    app_url = isolated_database["app_url"]

    # Verify platform_app non-superuser and non-bypassrls
    with psycopg.connect(app_url) as app_conn:
        row = app_conn.execute(
            "SELECT rolname, rolsuper, rolbypassrls FROM pg_roles WHERE rolname = current_user"
        ).fetchone()
        assert row == ("platform_app", False, False)

    migrations = MIGRATIONS_DIR
    if hasattr(request, "param"):
        migrations = tmp_path / "legacy_migrations"
        migrations.mkdir()
        for path in MIGRATIONS_DIR.glob("*.sql"):
            if int(path.name[:4]) <= request.param:
                shutil.copyfile(path, migrations / path.name)
    run_migrations(owner_url, migrations)
    seeded = _seed_tenants_and_workspaces(owner_url)
    deps = _seed_dependencies(
        owner_url,
        seeded["tenant_1"],
        seeded["ws_1a"],
    )

    sa_url = _make_sa_url(app_url)
    previous_denylist = session_manager.denylist
    session_manager.denylist = InMemoryRevocationStore()

    tokens = {
        "dev_1a": _create_token(seeded["dev_1a"], seeded["issuer"], seeded["dev_1a_sub"]),
        "owner_1a": _create_token(seeded["owner_1a"], seeded["issuer"], seeded["owner_1a_sub"]),
        "viewer_1a": _create_token(seeded["viewer_1a"], seeded["issuer"], seeded["viewer_1a_sub"]),
        "owner_2a": _create_token(seeded["owner_2a"], seeded["issuer"], seeded["owner_2a_sub"]),
    }

    try:
        yield {
            "owner_url": owner_url,
            "app_url": app_url,
            "sa_url": sa_url,
            "seeded": seeded,
            "deps": deps,
            "tokens": tokens,
        }
    finally:
        session_manager.denylist = previous_denylist


# ===========================================================================
# Group A: Logic & Authorization Fixes (AG-FIX-01, AG-FIX-02, AG-FIX-04)
# ===========================================================================
