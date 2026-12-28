-- Drain older workers before upgrading. New workers bind the lease in each transaction.
BEGIN;
SET LOCAL lock_timeout = '5s';
SET LOCAL row_security = off;
LOCK TABLE runtime.checkpoint_refs IN SHARE ROW EXCLUSIVE MODE;
-- A retention scan outside a worker uses the durable head as its protected-data signal.
-- Refuse the upgrade if a legacy mapping would become invisible to that scan.
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM runtime.checkpoint_refs c JOIN runtime.runs r
        ON (r.tenant_id,r.workspace_id,r.id) = (c.tenant_id,c.workspace_id,c.run_id)
        WHERE r.active_checkpoint_id IS NULL) THEN
        RAISE EXCEPTION 'Unresolved legacy checkpoint references require review';
    END IF;
END;
$$;

-- Keep the existing tenant/workspace policies. Restrictive policies are ANDed with them.
CREATE FUNCTION runtime.checkpoint_claim_matches(t uuid, w uuid, r uuid)
RETURNS boolean LANGUAGE sql STABLE SECURITY INVOKER SET search_path=pg_catalog,pg_temp AS $$
    SELECT t::text = current_setting('app.tenant_id', true)
       AND w::text = current_setting('app.workspace_id', true)
       AND r::text = current_setting('app.checkpoint_run_id', true)
       AND EXISTS (
           SELECT 1 FROM runtime.jobs j
           WHERE (j.tenant_id,j.workspace_id,j.run_id) = (t,w,r)
             AND j.job_type='run' AND j.status='leased'
             AND j.id::text = current_setting('app.checkpoint_job_id', true)
             AND j.attempt::text = current_setting('app.checkpoint_attempt', true)
             AND j.leased_by = current_setting('app.checkpoint_worker', true)
             AND j.leased_until > statement_timestamp()
             AND encode(sha256(convert_to(j.lease_token::text,'UTF8')), 'hex')
                 = current_setting('app.checkpoint_claim', true)
       )
$$;

CREATE POLICY checkpoint_run_scope ON runtime.graph_checkpoints
    AS RESTRICTIVE FOR ALL TO platform_app
    USING (runtime.checkpoint_claim_matches(tenant_id,workspace_id,run_id))
    WITH CHECK (runtime.checkpoint_claim_matches(tenant_id,workspace_id,run_id));
CREATE POLICY checkpoint_write_run_scope ON runtime.graph_checkpoint_writes
    AS RESTRICTIVE FOR ALL TO platform_app
    USING (runtime.checkpoint_claim_matches(tenant_id,workspace_id,run_id))
    WITH CHECK (runtime.checkpoint_claim_matches(tenant_id,workspace_id,run_id));
CREATE POLICY checkpoint_ref_run_scope ON runtime.checkpoint_refs
    AS RESTRICTIVE FOR ALL TO platform_app
    USING (runtime.checkpoint_claim_matches(tenant_id,workspace_id,run_id))
    WITH CHECK (runtime.checkpoint_claim_matches(tenant_id,workspace_id,run_id));

COMMIT;
