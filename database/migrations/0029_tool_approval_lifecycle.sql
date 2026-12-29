-- 10-B: bind approval requests, decisions and the existing run job.
BEGIN;
SET LOCAL lock_timeout = '5s';

ALTER TABLE runtime.runs
    ADD COLUMN tool_profile_revision text,
    ADD COLUMN active_budget_seconds integer,
    ADD COLUMN approval_wait_started_at timestamptz,
    ADD COLUMN approval_wait_ended_at timestamptz,
    ADD CONSTRAINT run_tool_wait_shape CHECK ((
        CASE WHEN tool_profile_revision IS NULL THEN
            active_budget_seconds IS NULL
            AND approval_wait_started_at IS NULL
            AND approval_wait_ended_at IS NULL
        ELSE
            tool_profile_revision = 'tool_action_v1'
            AND active_budget_seconds BETWEEN 1 AND 900
            AND started_at IS NOT NULL
            AND execution_deadline_at = started_at + make_interval(secs => active_budget_seconds + 3600)
            AND (approval_wait_started_at IS NULL OR (
                approval_wait_started_at >= started_at
                AND approval_wait_started_at < started_at + make_interval(secs => active_budget_seconds)
            ))
            AND (approval_wait_ended_at IS NULL OR (
                approval_wait_started_at IS NOT NULL
                AND approval_wait_ended_at >= approval_wait_started_at
                AND approval_wait_ended_at <= LEAST(
                    approval_wait_started_at + interval '3600 seconds', execution_deadline_at
                )
            ))
        END
    ) IS TRUE);

ALTER TABLE runtime.approval_requests
    ADD COLUMN tool_version_id uuid,
    ADD COLUMN request_hash char(64),
    ADD COLUMN intent_ref text,
    ADD COLUMN intent_sha256 char(64),
    ADD COLUMN checkpoint_head_id text,
    ADD COLUMN checkpoint_revision bigint,
    ADD COLUMN policy_revision text,
    ADD CONSTRAINT approval_tool_version_scope FOREIGN KEY (tenant_id, workspace_id, tool_version_id)
        REFERENCES catalog.tool_versions (tenant_id, workspace_id, id),
    ADD CONSTRAINT approval_tool_intent_shape CHECK ((
        CASE WHEN tool_version_id IS NULL THEN
            request_hash IS NULL AND intent_ref IS NULL AND intent_sha256 IS NULL
            AND checkpoint_head_id IS NULL AND checkpoint_revision IS NULL
            AND policy_revision IS NULL
        ELSE
            request_hash ~ '^[a-f0-9]{64}$'
            AND length(intent_ref) BETWEEN 1 AND 2048
            AND intent_sha256 ~ '^[a-f0-9]{64}$'
            AND length(checkpoint_head_id) BETWEEN 1 AND 128
            AND checkpoint_revision > 0
            AND length(policy_revision) BETWEEN 1 AND 128
            AND approver_role IN ('operator', 'owner')
            AND expires_at > created_at AND expires_at <= created_at + interval '3600 seconds'
            AND (
                (status IN ('approved', 'rejected') AND decided_by IS NOT NULL AND decided_at < expires_at)
                OR (status NOT IN ('approved', 'rejected') AND decided_by IS NULL AND decided_at IS NULL)
            )
        END
    ) IS TRUE);

CREATE UNIQUE INDEX ux_tool_approval_one_wait
    ON runtime.approval_requests (tenant_id, workspace_id, run_id) WHERE tool_version_id IS NOT NULL;

ALTER TABLE runtime.approval_decisions
    ADD COLUMN expected_revision integer,
    ADD COLUMN decision_request_hash char(64),
    ADD CONSTRAINT approval_tool_decision_shape CHECK ((
        (expected_revision IS NULL AND decision_request_hash IS NULL)
        OR (expected_revision > 0 AND decision_request_hash ~ '^[a-f0-9]{64}$'
            AND decision_note_ref IS NULL)
    ) IS TRUE);

ALTER TABLE runtime.jobs
    ADD COLUMN resume_decision_id uuid,
    ADD COLUMN approval_attempt_base integer,
    ADD CONSTRAINT job_approval_handoff_scope FOREIGN KEY (tenant_id, workspace_id, resume_decision_id)
        REFERENCES runtime.approval_decisions (tenant_id, workspace_id, id),
    ADD CONSTRAINT job_approval_handoff_shape CHECK (
        (resume_decision_id IS NULL OR approval_attempt_base IS NOT NULL) AND
        (approval_attempt_base IS NULL OR (
            job_type = 'run' AND run_id IS NOT NULL
            AND approval_attempt_base BETWEEN 1 AND LEAST(max_attempts, 3)
            AND attempt >= approval_attempt_base
            AND attempt <= LEAST(max_attempts, 3) + CASE WHEN resume_decision_id IS NULL THEN 0 ELSE 1 END
        ))
    );

CREATE UNIQUE INDEX ux_run_job_resume_decision
    ON runtime.jobs (tenant_id, workspace_id, resume_decision_id) WHERE resume_decision_id IS NOT NULL;

CREATE INDEX ix_approval_requests_tool_version
    ON runtime.approval_requests (tenant_id, workspace_id, tool_version_id) WHERE tool_version_id IS NOT NULL;

CREATE FUNCTION runtime.guard_tool_approval_run_fields() RETURNS trigger
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog, pg_temp AS $$
BEGIN
    IF (OLD.started_at IS NOT NULL AND (NEW.tool_profile_revision, NEW.active_budget_seconds)
            IS DISTINCT FROM (OLD.tool_profile_revision, OLD.active_budget_seconds))
        OR (OLD.approval_wait_started_at IS NOT NULL
            AND NEW.approval_wait_started_at IS DISTINCT FROM OLD.approval_wait_started_at)
        OR (OLD.approval_wait_ended_at IS NOT NULL
            AND NEW.approval_wait_ended_at IS DISTINCT FROM OLD.approval_wait_ended_at) THEN
        RAISE EXCEPTION 'Pinned tool approval run fields are immutable' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER guard_tool_approval_run_fields BEFORE UPDATE ON runtime.runs
    FOR EACH ROW EXECUTE FUNCTION runtime.guard_tool_approval_run_fields();

CREATE FUNCTION runtime.guard_tool_approval_request() RETURNS trigger
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog, pg_temp AS $$
BEGIN
    IF TG_OP = 'INSERT' THEN
        IF NEW.tool_version_id IS NOT NULL AND (NEW.status <> 'pending' OR NEW.revision <> 1) THEN
            RAISE EXCEPTION 'Tool approval must begin pending at revision 1' USING ERRCODE = '23514';
        END IF;
        RETURN NEW;
    END IF;

    IF TG_OP = 'DELETE' THEN
        IF OLD.tool_version_id IS NOT NULL THEN
            RAISE EXCEPTION 'Tool approvals are retained' USING ERRCODE = '23514';
        END IF;
        RETURN OLD;
    END IF;

    IF OLD.tool_version_id IS NULL AND NEW.tool_version_id IS NULL THEN
        RETURN NEW;
    END IF;
    IF OLD.tool_version_id IS NULL
        OR (NEW.tenant_id, NEW.workspace_id, NEW.id, NEW.run_id, NEW.step_key, NEW.action_hash,
            NEW.approver_role, NEW.expires_at, NEW.created_at, NEW.tool_version_id, NEW.request_hash,
            NEW.intent_ref, NEW.intent_sha256, NEW.checkpoint_head_id, NEW.checkpoint_revision,
            NEW.policy_revision)
            IS DISTINCT FROM
           (OLD.tenant_id, OLD.workspace_id, OLD.id, OLD.run_id, OLD.step_key, OLD.action_hash,
            OLD.approver_role, OLD.expires_at, OLD.created_at, OLD.tool_version_id, OLD.request_hash,
            OLD.intent_ref, OLD.intent_sha256, OLD.checkpoint_head_id, OLD.checkpoint_revision,
            OLD.policy_revision)
        OR OLD.status <> 'pending' OR NEW.status = 'pending' OR NEW.revision <> OLD.revision + 1 THEN
        RAISE EXCEPTION 'Conflicting tool approval transition' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER guard_tool_approval_request BEFORE INSERT OR UPDATE OR DELETE ON runtime.approval_requests
    FOR EACH ROW EXECUTE FUNCTION runtime.guard_tool_approval_request();

CREATE FUNCTION runtime.guard_job_approval_handoff() RETURNS trigger
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog, pg_temp AS $$
BEGIN
    IF (OLD.approval_attempt_base IS NOT NULL AND (
            NEW.approval_attempt_base IS DISTINCT FROM OLD.approval_attempt_base
            OR NEW.attempt < OLD.attempt
        )) OR (OLD.approval_attempt_base IS NULL AND NEW.approval_attempt_base IS NOT NULL AND NOT (
            OLD.status = 'leased' AND NEW.status = 'queued'
            AND OLD.attempt = NEW.attempt AND NEW.approval_attempt_base = OLD.attempt
        )) OR (OLD.resume_decision_id IS NOT NULL
            AND NEW.resume_decision_id IS DISTINCT FROM OLD.resume_decision_id) THEN
        RAISE EXCEPTION 'Conflicting tool approval job transition' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER guard_job_approval_handoff BEFORE UPDATE ON runtime.jobs
    FOR EACH ROW EXECUTE FUNCTION runtime.guard_job_approval_handoff();

CREATE POLICY approval_request_workspace_scope ON runtime.approval_requests
    AS RESTRICTIVE FOR ALL TO platform_app
    USING (workspace_id = NULLIF(current_setting('app.workspace_id', true), '')::uuid)
    WITH CHECK (workspace_id = NULLIF(current_setting('app.workspace_id', true), '')::uuid);
CREATE POLICY approval_decision_workspace_scope ON runtime.approval_decisions
    AS RESTRICTIVE FOR ALL TO platform_app
    USING (workspace_id = NULLIF(current_setting('app.workspace_id', true), '')::uuid)
    WITH CHECK (workspace_id = NULLIF(current_setting('app.workspace_id', true), '')::uuid);

COMMIT;
