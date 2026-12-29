-- 10-A-T03: only the revision-checked writer may issue or revoke an invoke grant.
BEGIN;
SET LOCAL lock_timeout = '5s';

-- FOR SHARE requires UPDATE on at least one column. 0027 rejects every
-- actual UPDATE to a grant. Tool identity and revision are not app-writable.
REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON catalog.tool_grants, catalog.tools
    FROM PUBLIC, platform_app;
GRANT UPDATE (created_at) ON catalog.tool_grants TO platform_app;
GRANT INSERT (tenant_id, workspace_id, id, tool_key, display_name, kind),
      UPDATE (display_name) ON catalog.tools TO platform_app;

-- Fixed SQL and explicit scope even when the migration owner bypasses RLS.
-- The server sets all three transaction-local values after authentication.
-- p_revoke_id is exclusively a DELETE selector. INSERT always uses the DB default.
CREATE FUNCTION catalog.mutate_tool_grant(
    p_tool uuid, p_revision bigint, p_role text, p_revoke_id uuid
) RETURNS TABLE (grant_id uuid, revision bigint)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    tenant uuid := nullif(current_setting('app.tenant_id', true), '')::uuid;
    workspace uuid := nullif(current_setting('app.workspace_id', true), '')::uuid;
    actor uuid := nullif(current_setting('app.user_id', true), '')::uuid;
BEGIN
    IF (p_role IS NULL) = (p_revoke_id IS NULL)
       OR p_role NOT IN ('owner', 'admin', 'developer', 'operator') THEN
        RAISE EXCEPTION 'Invalid grant request' USING ERRCODE = '22023';
    END IF;

    PERFORM 1 FROM iam.memberships m
        JOIN iam.workspaces w ON (w.tenant_id, w.id) = (m.tenant_id, m.workspace_id)
        JOIN iam.tenants t ON t.id = m.tenant_id
        WHERE m.tenant_id = tenant AND m.workspace_id = workspace AND m.user_id = actor
          AND m.status = 'active' AND m.role IN ('owner', 'admin')
          AND w.status = 'active' AND t.status = 'active'
        FOR SHARE OF m, w, t;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'Grant management denied' USING ERRCODE = '42501';
    END IF;

    PERFORM 1 FROM catalog.tools
        WHERE tenant_id = tenant AND workspace_id = workspace
          AND id = p_tool AND grant_revision = p_revision FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'Invalid tool or stale revision' USING ERRCODE = 'P0002';
    END IF;

    IF p_revoke_id IS NOT NULL THEN
        DELETE FROM catalog.tool_grants
            WHERE tenant_id = tenant AND workspace_id = workspace AND tool_id = p_tool
              AND id = p_revoke_id AND principal_kind = 'role' AND allowed_operation = 'invoke'
              AND principal_key IN ('owner', 'admin', 'developer', 'operator')
            RETURNING id INTO grant_id;
        IF NOT FOUND THEN
            RETURN;
        END IF;
    ELSE
        INSERT INTO catalog.tool_grants
            (tenant_id, workspace_id, tool_id, principal_kind, principal_key, allowed_operation)
            VALUES (tenant, workspace, p_tool, 'role', p_role, 'invoke')
            ON CONFLICT (tenant_id, workspace_id, tool_id, principal_kind, principal_key, allowed_operation)
            DO NOTHING RETURNING id INTO grant_id;
        IF NOT FOUND THEN
            SELECT id INTO STRICT grant_id FROM catalog.tool_grants
                WHERE tenant_id = tenant AND workspace_id = workspace AND tool_id = p_tool
                  AND principal_kind = 'role' AND principal_key = p_role AND allowed_operation = 'invoke'
                FOR SHARE;
            revision := p_revision;
            RETURN NEXT;
            RETURN;
        END IF;
    END IF;

    UPDATE catalog.tools SET grant_revision = grant_revision + 1
        WHERE tenant_id = tenant AND workspace_id = workspace
          AND id = p_tool AND grant_revision = p_revision
        RETURNING grant_revision INTO STRICT revision;
    INSERT INTO governance.audit_events
        (tenant_id, workspace_id, actor_subject, action, resource_type, resource_id, outcome)
        VALUES (tenant, workspace, actor::text,
                CASE WHEN p_revoke_id IS NULL THEN 'tool.grant' ELSE 'tool.revoke' END,
                'tool', grant_id::text, 'succeeded');
    RETURN NEXT;
END $$;

REVOKE ALL ON FUNCTION catalog.mutate_tool_grant(uuid, bigint, text, uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION catalog.mutate_tool_grant(uuid, bigint, text, uuid) TO platform_app;
COMMIT;
