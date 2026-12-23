-- KN-F-LIFECYCLE-001 rev1.0 F3. Explicit workspace Knowledge hold.
BEGIN;
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '60s';

ALTER TABLE governance.retention_policies
    ADD COLUMN revision bigint NOT NULL DEFAULT 1 CHECK (revision > 0),
    ADD CONSTRAINT knowledge_content_retention_days CHECK (
        data_class <> 'knowledge_content' OR retention_days = 30
    );

CREATE FUNCTION governance.lock_knowledge_retention(t uuid,w uuid) RETURNS void
LANGUAGE sql VOLATILE SECURITY INVOKER
SET search_path=pg_catalog,pg_temp AS $$
    SELECT pg_advisory_xact_lock(hashtextextended('knowledge_content:' || t::text || ':' || w::text,0));
$$;

REVOKE ALL ON FUNCTION governance.lock_knowledge_retention(uuid,uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION governance.lock_knowledge_retention(uuid,uuid) TO platform_app;

CREATE FUNCTION governance.guard_knowledge_content_hold() RETURNS trigger
LANGUAGE plpgsql SECURITY INVOKER
SET search_path=pg_catalog,pg_temp AS $$
BEGIN
    IF TG_OP='DELETE' THEN
        IF OLD.data_class='knowledge_content' THEN
            RAISE EXCEPTION 'Knowledge hold policy identity is retained' USING ERRCODE='23514';
        END IF;
        RETURN OLD;
    END IF;
    IF TG_OP='UPDATE' AND (OLD.data_class='knowledge_content' OR NEW.data_class='knowledge_content')
       AND (OLD.tenant_id,OLD.workspace_id,OLD.data_class,OLD.id,OLD.retention_days,OLD.created_at)
       IS DISTINCT FROM (NEW.tenant_id,NEW.workspace_id,NEW.data_class,NEW.id,NEW.retention_days,NEW.created_at) THEN
        RAISE EXCEPTION 'Knowledge hold scope is immutable' USING ERRCODE='23514';
    END IF;
    IF NEW.data_class<>'knowledge_content' THEN RETURN NEW; END IF;
    -- API takes this coordination lock before the row. A direct row writer
    -- must fail without waiting if it has acquired locks in the reverse order.
    IF NOT pg_try_advisory_xact_lock(hashtextextended(
        'knowledge_content:' || NEW.tenant_id::text || ':' || NEW.workspace_id::text,0
    )) THEN
        RAISE EXCEPTION 'Knowledge hold coordination busy' USING ERRCODE='55P03';
    END IF;
    IF CURRENT_USER='platform_app' AND (
        NEW.tenant_id::text IS DISTINCT FROM NULLIF(current_setting('app.tenant_id',true),'')
        OR NEW.workspace_id::text IS DISTINCT FROM NULLIF(current_setting('app.workspace_id',true),'')
        OR NOT EXISTS (
            SELECT 1 FROM iam.memberships
             WHERE (tenant_id,workspace_id)=(NEW.tenant_id,NEW.workspace_id)
               AND user_id::text=NULLIF(current_setting('app.user_id',true),'')
               AND role='owner' AND status='active'
        )
    ) THEN
        RAISE EXCEPTION 'Current workspace Owner required' USING ERRCODE='42501';
    END IF;
    IF NEW.legal_hold AND EXISTS (
        SELECT 1 FROM knowledge.documents
         WHERE (tenant_id,workspace_id)=(NEW.tenant_id,NEW.workspace_id)
           AND purge_claim_id IS NOT NULL AND purged_at IS NULL
    ) THEN
        RAISE EXCEPTION 'Knowledge purge claim open' USING ERRCODE='23514';
    END IF;
    IF (TG_OP='INSERT' AND NEW.revision<>1) OR
       (TG_OP='UPDATE' AND NEW.revision<>OLD.revision+
           CASE WHEN NEW.legal_hold IS DISTINCT FROM OLD.legal_hold THEN 1 ELSE 0 END) THEN
        RAISE EXCEPTION 'Invalid Knowledge hold revision' USING ERRCODE='23514';
    END IF;
    RETURN NEW;
END $$;

CREATE TRIGGER guard_knowledge_content_hold
    BEFORE INSERT OR UPDATE OR DELETE ON governance.retention_policies
    FOR EACH ROW EXECUTE FUNCTION governance.guard_knowledge_content_hold();

COMMIT;
