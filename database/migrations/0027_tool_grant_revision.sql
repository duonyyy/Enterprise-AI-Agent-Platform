-- 10-A: management revision is separate from the invocation grant UUID.
BEGIN;
SET LOCAL lock_timeout = '5s';

ALTER TABLE catalog.tools ADD COLUMN grant_revision bigint NOT NULL DEFAULT 0
    CHECK (grant_revision >= 0);

-- The original tenant policy permits a missing workspace for tenant-wide readers.
-- The registry requires both dimensions even on a reused connection.
DO $$
DECLARE relation_name text;
BEGIN
    FOREACH relation_name IN ARRAY ARRAY['tools','tool_versions','tool_grants','agent_tool_bindings']
    LOOP
        EXECUTE format(
            'CREATE POLICY tool_workspace_required ON catalog.%I AS RESTRICTIVE FOR ALL
             TO platform_app USING (workspace_id = nullif(current_setting(''app.workspace_id'',true),'''')::uuid)
             WITH CHECK (workspace_id = nullif(current_setting(''app.workspace_id'',true),'''')::uuid)',
            relation_name);
    END LOOP;
END $$;

CREATE FUNCTION catalog.guard_tool_identity() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
BEGIN
    IF (NEW.tenant_id,NEW.workspace_id,NEW.id,NEW.tool_key,NEW.kind)
       IS DISTINCT FROM (OLD.tenant_id,OLD.workspace_id,OLD.id,OLD.tool_key,OLD.kind)
       OR NEW.grant_revision < OLD.grant_revision THEN
        RAISE EXCEPTION 'Immutable tool identity or stale revision' USING ERRCODE='23514';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER guard_tool_identity BEFORE UPDATE ON catalog.tools
FOR EACH ROW EXECUTE FUNCTION catalog.guard_tool_identity();

-- A grant is revoked by deleting its original id. Changing its role in place is forbidden.
CREATE TRIGGER immutable_grant BEFORE UPDATE ON catalog.tool_grants
FOR EACH ROW EXECUTE FUNCTION governance.reject_immutable_mutation();

COMMIT;
