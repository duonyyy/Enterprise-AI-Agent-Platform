-- Step 07-B: fenced graph checkpoints, writes, head CAS and quota guards.
-- Forward delta after 0011. Exactly 2 new domain tables in runtime schema (target 63 domain tables).
BEGIN;
SET LOCAL TIME ZONE 'UTC';

-- 1. Add checkpoint head and quota tracking columns to runtime.runs
ALTER TABLE runtime.runs
    ADD COLUMN active_checkpoint_id text,
    ADD COLUMN checkpoint_revision bigint NOT NULL DEFAULT 0,
    ADD COLUMN checkpoint_storage_bytes bigint NOT NULL DEFAULT 0,
    ADD CONSTRAINT run_checkpoint_head_shape CHECK (
        (active_checkpoint_id IS NULL AND checkpoint_revision = 0)
        OR
        (active_checkpoint_id IS NOT NULL AND length(active_checkpoint_id) BETWEEN 1 AND 128 AND checkpoint_revision > 0)
    ),
    ADD CONSTRAINT run_checkpoint_revision_nonnegative CHECK (
        checkpoint_revision >= 0
    ),
    ADD CONSTRAINT run_checkpoint_quota_bounds CHECK (
        checkpoint_storage_bytes >= 0 AND checkpoint_storage_bytes <= 16777216
    );

-- 2. Create runtime.graph_checkpoints table
CREATE TABLE runtime.graph_checkpoints (
    tenant_id uuid NOT NULL,
    workspace_id uuid NOT NULL,
    run_id uuid NOT NULL,
    namespace text NOT NULL DEFAULT '',
    checkpoint_id text NOT NULL,
    parent_checkpoint_id text,
    graph_version text NOT NULL DEFAULT 'single_turn_v1',
    serializer_version text NOT NULL DEFAULT 'lg-jsonplus-4.3.1-aesgcm-v1',
    revision bigint NOT NULL,
    lease_token uuid NOT NULL,
    job_id uuid NOT NULL,
    claim_attempt integer NOT NULL,
    payload_ciphertext bytea NOT NULL,
    key_id text NOT NULL,
    payload_sha256 char(64) NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    CONSTRAINT pk_graph_checkpoints PRIMARY KEY (tenant_id, workspace_id, run_id, checkpoint_id),
    CONSTRAINT uq_graph_checkpoints_revision UNIQUE (tenant_id, workspace_id, run_id, revision),
    CONSTRAINT chk_graph_checkpoints_namespace CHECK (namespace = ''),
    CONSTRAINT chk_graph_checkpoints_checkpoint_id CHECK (length(checkpoint_id) BETWEEN 1 AND 128),
    CONSTRAINT chk_graph_checkpoints_parent CHECK (parent_checkpoint_id IS NULL OR length(parent_checkpoint_id) BETWEEN 1 AND 128),
    CONSTRAINT chk_graph_checkpoints_graph_version CHECK (graph_version = 'single_turn_v1'),
    CONSTRAINT chk_graph_checkpoints_serializer_version CHECK (length(serializer_version) BETWEEN 1 AND 64),
    CONSTRAINT chk_graph_checkpoints_revision CHECK (revision > 0),
    CONSTRAINT chk_graph_checkpoints_claim_attempt CHECK (claim_attempt > 0),
    CONSTRAINT chk_graph_checkpoints_payload_size CHECK (octet_length(payload_ciphertext) <= 4194304),
    CONSTRAINT chk_graph_checkpoints_key_id CHECK (length(key_id) BETWEEN 1 AND 128),
    CONSTRAINT chk_graph_checkpoints_sha256 CHECK (payload_sha256 ~ '^[0-9a-f]{64}$'),
    CONSTRAINT fk_graph_checkpoints_run FOREIGN KEY (tenant_id, workspace_id, run_id)
        REFERENCES runtime.runs (tenant_id, workspace_id, id),
    CONSTRAINT fk_graph_checkpoints_job FOREIGN KEY (tenant_id, workspace_id, job_id)
        REFERENCES runtime.jobs (tenant_id, workspace_id, id),
    CONSTRAINT fk_graph_checkpoints_parent FOREIGN KEY (tenant_id, workspace_id, run_id, parent_checkpoint_id)
        REFERENCES runtime.graph_checkpoints (tenant_id, workspace_id, run_id, checkpoint_id)
        DEFERRABLE INITIALLY DEFERRED
);

-- 3. Composite FK from runtime.runs to runtime.graph_checkpoints
ALTER TABLE runtime.runs
    ADD CONSTRAINT fk_runs_active_checkpoint
    FOREIGN KEY (tenant_id, workspace_id, id, active_checkpoint_id)
    REFERENCES runtime.graph_checkpoints (tenant_id, workspace_id, run_id, checkpoint_id)
    DEFERRABLE INITIALLY DEFERRED;

-- 4. Create runtime.graph_checkpoint_writes table
CREATE TABLE runtime.graph_checkpoint_writes (
    tenant_id uuid NOT NULL,
    workspace_id uuid NOT NULL,
    run_id uuid NOT NULL,
    checkpoint_id text NOT NULL,
    task_id text NOT NULL,
    task_path text NOT NULL DEFAULT '',
    idx integer NOT NULL,
    channel text NOT NULL,
    value_ciphertext bytea NOT NULL,
    key_id text NOT NULL,
    value_sha256 char(64) NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    CONSTRAINT pk_graph_checkpoint_writes PRIMARY KEY (tenant_id, workspace_id, run_id, checkpoint_id, task_id, idx),
    CONSTRAINT chk_graph_checkpoint_writes_checkpoint_id CHECK (length(checkpoint_id) BETWEEN 1 AND 128),
    CONSTRAINT chk_graph_checkpoint_writes_task_id CHECK (length(task_id) BETWEEN 1 AND 128),
    CONSTRAINT chk_graph_checkpoint_writes_task_path CHECK (length(task_path) <= 512),
    CONSTRAINT chk_graph_checkpoint_writes_channel CHECK (length(channel) BETWEEN 1 AND 128),
    CONSTRAINT chk_graph_checkpoint_writes_value_size CHECK (octet_length(value_ciphertext) <= 1048576),
    CONSTRAINT chk_graph_checkpoint_writes_key_id CHECK (length(key_id) BETWEEN 1 AND 128),
    CONSTRAINT chk_graph_checkpoint_writes_sha256 CHECK (value_sha256 ~ '^[0-9a-f]{64}$'),
    CONSTRAINT fk_graph_checkpoint_writes_checkpoint FOREIGN KEY (tenant_id, workspace_id, run_id, checkpoint_id)
        REFERENCES runtime.graph_checkpoints (tenant_id, workspace_id, run_id, checkpoint_id)
);

-- 5. Enable and force RLS on new tables
ALTER TABLE runtime.graph_checkpoints ENABLE ROW LEVEL SECURITY;
ALTER TABLE runtime.graph_checkpoints FORCE ROW LEVEL SECURITY;

CREATE POLICY tenant_isolation ON runtime.graph_checkpoints
    FOR ALL
    USING (
        tenant_id = NULLIF(current_setting('app.tenant_id', true), '')::uuid
        AND workspace_id = NULLIF(current_setting('app.workspace_id', true), '')::uuid
    )
    WITH CHECK (
        tenant_id = NULLIF(current_setting('app.tenant_id', true), '')::uuid
        AND workspace_id = NULLIF(current_setting('app.workspace_id', true), '')::uuid
    );

ALTER TABLE runtime.graph_checkpoint_writes ENABLE ROW LEVEL SECURITY;
ALTER TABLE runtime.graph_checkpoint_writes FORCE ROW LEVEL SECURITY;

CREATE POLICY tenant_isolation ON runtime.graph_checkpoint_writes
    FOR ALL
    USING (
        tenant_id = NULLIF(current_setting('app.tenant_id', true), '')::uuid
        AND workspace_id = NULLIF(current_setting('app.workspace_id', true), '')::uuid
    )
    WITH CHECK (
        tenant_id = NULLIF(current_setting('app.tenant_id', true), '')::uuid
        AND workspace_id = NULLIF(current_setting('app.workspace_id', true), '')::uuid
    );

-- 6. Immutability triggers for checkpoints and writes
CREATE OR REPLACE FUNCTION runtime.guard_graph_checkpoint_immutability()
RETURNS trigger LANGUAGE plpgsql
SET search_path = pg_catalog, runtime, pg_temp
SET TimeZone = 'UTC'
AS $$
BEGIN
    IF TG_OP = 'UPDATE' THEN
        RAISE EXCEPTION 'Checkpoints are immutable and cannot be updated' USING ERRCODE = '23514';
    END IF;
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'Checkpoints cannot be deleted in this release' USING ERRCODE = '23514';
    END IF;
    RETURN NULL;
END;
$$;

CREATE TRIGGER trg_guard_graph_checkpoint_immutability
    BEFORE UPDATE OR DELETE ON runtime.graph_checkpoints
    FOR EACH ROW
    EXECUTE FUNCTION runtime.guard_graph_checkpoint_immutability();

CREATE OR REPLACE FUNCTION runtime.guard_graph_checkpoint_writes_immutability()
RETURNS trigger LANGUAGE plpgsql
SET search_path = pg_catalog, runtime, pg_temp
SET TimeZone = 'UTC'
AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'Checkpoint writes cannot be deleted in this release' USING ERRCODE = '23514';
    END IF;
    IF TG_OP = 'UPDATE' THEN
        IF ROW(NEW.tenant_id, NEW.workspace_id, NEW.run_id, NEW.checkpoint_id, NEW.task_id, NEW.idx)
           IS DISTINCT FROM
           ROW(OLD.tenant_id, OLD.workspace_id, OLD.run_id, OLD.checkpoint_id, OLD.task_id, OLD.idx) THEN
            RAISE EXCEPTION 'Checkpoint write identity is immutable' USING ERRCODE = '23514';
        END IF;
        IF NEW.channel IS DISTINCT FROM OLD.channel OR
           NEW.task_path IS DISTINCT FROM OLD.task_path THEN
            RAISE EXCEPTION 'Checkpoint write channel and task path are immutable'
                USING ERRCODE = '23514';
        END IF;
        IF OLD.idx >= 0 THEN
            IF NEW.value_sha256 IS DISTINCT FROM OLD.value_sha256 OR
               NEW.channel IS DISTINCT FROM OLD.channel OR
               NEW.task_path IS DISTINCT FROM OLD.task_path THEN
                RAISE EXCEPTION 'Checkpoint write conflict: ordinary write cannot be modified with different value'
                    USING ERRCODE = '23514';
            END IF;
        END IF;
        RETURN NEW;
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER trg_guard_graph_checkpoint_writes_immutability
    BEFORE UPDATE OR DELETE ON runtime.graph_checkpoint_writes
    FOR EACH ROW
    EXECUTE FUNCTION runtime.guard_graph_checkpoint_writes_immutability();

-- 7. Update guard_run_admission_receipt to enforce checkpoint head monotonic and terminal immutability
CREATE OR REPLACE FUNCTION runtime.guard_run_admission_receipt()
RETURNS trigger LANGUAGE plpgsql
SET search_path = pg_catalog, runtime, pg_temp
SET TimeZone = 'UTC'
AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        IF OLD.request_sha256 IS NOT NULL THEN
            RAISE EXCEPTION 'Admission key tombstone must be retained' USING ERRCODE = '23514';
        END IF;
        RETURN OLD;
    END IF;
    IF TG_OP = 'UPDATE' AND OLD.request_sha256 IS NOT NULL THEN
        IF ROW(NEW.tenant_id, NEW.workspace_id, NEW.id, NEW.agent_version_id,
               NEW.conversation_id, NEW.initiated_by, NEW.external_request_key,
               NEW.request_sha256, NEW.input_ref, NEW.input_sha256, NEW.input_size_bytes,
               NEW.created_at, NEW.queue_expires_at)
           IS DISTINCT FROM
           ROW(OLD.tenant_id, OLD.workspace_id, OLD.id, OLD.agent_version_id,
               OLD.conversation_id, OLD.initiated_by, OLD.external_request_key,
               OLD.request_sha256, OLD.input_ref, OLD.input_sha256, OLD.input_size_bytes,
               OLD.created_at, OLD.queue_expires_at) THEN
            RAISE EXCEPTION 'Admission receipt identity is immutable' USING ERRCODE = '23514';
        END IF;

        -- Authority immutability once set
        IF OLD.execution_authority_ciphertext IS NOT NULL THEN
            IF ROW(NEW.execution_authority_ciphertext, NEW.execution_authority_key_id, NEW.authority_expires_at)
               IS DISTINCT FROM
               ROW(OLD.execution_authority_ciphertext, OLD.execution_authority_key_id, OLD.authority_expires_at) THEN
                RAISE EXCEPTION 'Execution authority grant is immutable once assigned' USING ERRCODE = '23514';
            END IF;
        ELSIF NEW.execution_authority_ciphertext IS NOT NULL AND OLD.status != 'queued' THEN
            RAISE EXCEPTION 'Execution authority grant cannot be added to non-queued run' USING ERRCODE = '23514';
        END IF;

        -- started_at and execution_deadline_at immutability once set
        IF OLD.started_at IS NOT NULL AND NEW.started_at IS DISTINCT FROM OLD.started_at THEN
            RAISE EXCEPTION 'Run started_at timestamp is immutable once set' USING ERRCODE = '23514';
        END IF;
        IF OLD.execution_deadline_at IS NOT NULL AND NEW.execution_deadline_at IS DISTINCT FROM OLD.execution_deadline_at THEN
            RAISE EXCEPTION 'Run execution_deadline_at is immutable once set' USING ERRCODE = '23514';
        END IF;

        -- Checkpoint revision and storage monotonicity
        IF OLD.checkpoint_revision > 0 AND NEW.checkpoint_revision < OLD.checkpoint_revision THEN
            RAISE EXCEPTION 'Checkpoint revision must be monotonically non-decreasing' USING ERRCODE = '23514';
        END IF;
        IF OLD.checkpoint_storage_bytes > 0 AND NEW.checkpoint_storage_bytes < OLD.checkpoint_storage_bytes THEN
            RAISE EXCEPTION 'Checkpoint storage quota usage must be monotonically non-decreasing' USING ERRCODE = '23514';
        END IF;

        -- Terminal anchor immutability
        IF OLD.status IN ('succeeded', 'failed', 'cancelled', 'timed_out') AND
           (NEW.status IS DISTINCT FROM OLD.status
            OR NEW.finished_at IS DISTINCT FROM OLD.finished_at
            OR NEW.error_code IS DISTINCT FROM OLD.error_code
            OR NEW.active_checkpoint_id IS DISTINCT FROM OLD.active_checkpoint_id
            OR NEW.checkpoint_revision IS DISTINCT FROM OLD.checkpoint_revision
            OR NEW.checkpoint_storage_bytes IS DISTINCT FROM OLD.checkpoint_storage_bytes) THEN
            RAISE EXCEPTION 'Terminal admission receipt anchor is immutable' USING ERRCODE = '23514';
        END IF;
    END IF;

    IF NEW.request_sha256 IS NOT NULL THEN
        IF NEW.queue_expires_at IS NOT NULL AND NEW.queue_expires_at < NEW.created_at THEN
            RAISE EXCEPTION 'Queue deadline cannot precede creation time' USING ERRCODE = '23514';
        END IF;
        IF TG_OP = 'INSERT' AND NEW.queue_expires_at IS NULL THEN
            RAISE EXCEPTION 'Canonical admission receipt requires queue deadline' USING ERRCODE = '23514';
        END IF;
        IF NEW.execution_deadline_at IS NOT NULL AND NEW.started_at IS NOT NULL AND NEW.execution_deadline_at < NEW.started_at THEN
            RAISE EXCEPTION 'Execution deadline cannot precede start time' USING ERRCODE = '23514';
        END IF;
        IF NEW.status NOT IN ('failed', 'timed_out', 'cancelled') AND NEW.error_code IS NOT NULL THEN
            RAISE EXCEPTION 'Non-terminal run must not set error_code' USING ERRCODE = '23514';
        END IF;
        IF NEW.status IN ('succeeded', 'failed', 'cancelled', 'timed_out') THEN
            IF NEW.finished_at IS NULL THEN
                RAISE EXCEPTION 'Terminal receipt requires finished_at' USING ERRCODE = '23514';
            END IF;
            NEW.receipt_expires_at := NEW.finished_at + interval '30 days';
        ELSE
            NEW.receipt_expires_at := NULL;
        END IF;
    END IF;
    RETURN NEW;
END;
$$;

-- 8. Grants and permission bounds for platform_app
GRANT SELECT, INSERT ON runtime.graph_checkpoints TO platform_app;
GRANT SELECT, INSERT, UPDATE ON runtime.graph_checkpoint_writes TO platform_app;
REVOKE UPDATE, DELETE ON runtime.graph_checkpoints FROM platform_app;
REVOKE DELETE ON runtime.graph_checkpoint_writes FROM platform_app;
REVOKE ALL ON FUNCTION runtime.guard_graph_checkpoint_immutability() FROM PUBLIC;
REVOKE ALL ON FUNCTION runtime.guard_graph_checkpoint_writes_immutability() FROM PUBLIC;
REVOKE ALL ON FUNCTION runtime.guard_run_admission_receipt() FROM PUBLIC;

COMMIT;
