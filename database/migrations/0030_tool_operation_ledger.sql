-- ADR-027: fenced Tool operations, scoped receipt metadata and reconciliation bounds.
BEGIN;
SET LOCAL lock_timeout = '5s';

ALTER TABLE runtime.tool_operations
    ADD COLUMN step_key text,
    ADD COLUMN actor_id uuid REFERENCES iam.users(id),
    ADD COLUMN grant_id_snapshot uuid,
    ADD COLUMN action_hash char(64),
    ADD COLUMN approval_request_id uuid,
    ADD COLUMN dispatch_token uuid,
    ADD COLUMN owner_job_id uuid,
    ADD COLUMN owner_attempt integer,
    ADD COLUMN result_sha256 char(64),
    ADD COLUMN result_size_bytes integer,
    ADD COLUMN reconciliation_ref text,
    ADD COLUMN reconciliation_revision bigint,
    ADD COLUMN reconciliation_attempts integer,
    ADD CONSTRAINT tool_operation_owner_scope_fk
        FOREIGN KEY (tenant_id, workspace_id, owner_job_id)
        REFERENCES runtime.jobs (tenant_id, workspace_id, id),
    ADD CONSTRAINT tool_operation_approval_scope_fk
        FOREIGN KEY (tenant_id, workspace_id, approval_request_id)
        REFERENCES runtime.approval_requests (tenant_id, workspace_id, id),
    ADD CONSTRAINT tool_operation_profile_shape CHECK (
        CASE WHEN step_key IS NULL THEN
            num_nonnulls(actor_id, grant_id_snapshot, action_hash, approval_request_id,
                dispatch_token, owner_job_id, owner_attempt, result_sha256,
                result_size_bytes, reconciliation_ref, reconciliation_revision,
                reconciliation_attempts) = 0
        ELSE
            length(step_key) BETWEEN 1 AND 128
            AND operation_key ~ '^[a-f0-9]{64}$'
            AND actor_id IS NOT NULL
            AND grant_id_snapshot IS NOT NULL
            AND action_hash IS NOT NULL AND action_hash ~ '^[a-f0-9]{64}$'
            AND owner_job_id IS NOT NULL
            AND owner_attempt IS NOT NULL AND owner_attempt > 0
            AND reconciliation_revision IS NOT NULL
            AND reconciliation_attempts IS NOT NULL
            AND reconciliation_attempts BETWEEN 0 AND 3
            AND reconciliation_revision >= reconciliation_attempts
            AND (dispatch_token IS NOT NULL OR reconciliation_attempts = 0)
            AND (reconciliation_ref IS NULL OR (
                length(reconciliation_ref) BETWEEN 1 AND 1024
                AND reconciliation_attempts > 0
                AND status IN ('succeeded', 'failed')
            ))
            AND CASE status
                WHEN 'reserved' THEN dispatch_token IS NULL
                WHEN 'failed' THEN TRUE
                ELSE dispatch_token IS NOT NULL
            END
            AND CASE WHEN status = 'succeeded' THEN
                result_ref IS NOT NULL AND length(result_ref) BETWEEN 1 AND 1024
                AND result_sha256 IS NOT NULL AND result_sha256 ~ '^[a-f0-9]{64}$'
                AND result_size_bytes IS NOT NULL AND result_size_bytes BETWEEN 1 AND 32768
            ELSE num_nonnulls(result_ref, result_sha256, result_size_bytes) = 0
            END
        END
    );

-- Preserve the permissive tenant policy and require workspace context in addition.
CREATE POLICY tool_operation_requires_workspace ON runtime.tool_operations
    AS RESTRICTIVE FOR ALL
    USING (workspace_id = NULLIF(current_setting('app.workspace_id', true), '')::uuid)
    WITH CHECK (workspace_id = NULLIF(current_setting('app.workspace_id', true), '')::uuid);

CREATE INDEX ix_tool_operations_unresolved
    ON runtime.tool_operations (tenant_id, workspace_id, created_at, id)
    WHERE step_key IS NOT NULL AND status IN ('executing', 'unknown');

COMMIT;
