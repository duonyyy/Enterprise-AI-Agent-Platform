-- 07-C: forward-only foundations for fenced model receipts and run results.
BEGIN;
SET LOCAL TIME ZONE 'UTC';

ALTER TABLE runtime.run_steps
    ADD COLUMN model_request_id uuid,
    ADD COLUMN model_request_sha256 char(64),
    ADD COLUMN model_reservation_id uuid,
    ADD COLUMN model_attempt_id uuid,
    ADD CONSTRAINT chk_step_model_identity CHECK (
        num_nonnulls(model_request_id, model_request_sha256) IN (0, 2)
        AND (model_request_sha256 IS NULL OR model_request_sha256 ~ '^[0-9a-f]{64}$')
        AND num_nonnulls(model_reservation_id, model_attempt_id) IN (0, 2)
        AND (model_reservation_id IS NULL OR model_request_id IS NOT NULL)
    ),
    ADD CONSTRAINT fk_step_model_attempt FOREIGN KEY
        (tenant_id, workspace_id, model_reservation_id, model_attempt_id)
        REFERENCES ops.model_attempts (tenant_id, workspace_id, reservation_id, id);

CREATE FUNCTION runtime.guard_step_model_identity()
RETURNS trigger LANGUAGE plpgsql
SET search_path = pg_catalog, runtime, ops, pg_temp
AS $body$
BEGIN
    IF TG_OP = 'UPDATE' AND OLD.model_request_id IS NOT NULL AND
       ROW(NEW.tenant_id, NEW.workspace_id, NEW.run_id, NEW.step_key, NEW.attempt,
           NEW.model_request_id, NEW.model_request_sha256,
           NEW.model_reservation_id, NEW.model_attempt_id)
       IS DISTINCT FROM
       ROW(OLD.tenant_id, OLD.workspace_id, OLD.run_id, OLD.step_key, OLD.attempt,
           OLD.model_request_id, OLD.model_request_sha256,
           OLD.model_reservation_id, OLD.model_attempt_id) THEN
        RAISE EXCEPTION 'Model step identity is immutable' USING ERRCODE = '23514';
    END IF;
    IF NEW.model_reservation_id IS NOT NULL AND NOT EXISTS (
        SELECT 1 FROM ops.model_reservations r
        JOIN ops.model_attempts a ON
            (a.tenant_id, a.workspace_id, a.reservation_id) = (r.tenant_id, r.workspace_id, r.id)
        WHERE r.tenant_id = NEW.tenant_id AND r.workspace_id = NEW.workspace_id
          AND r.id = NEW.model_reservation_id AND r.run_id = NEW.run_id
          AND r.operation_key = NEW.model_request_id::text
          AND r.request_hash = NEW.model_request_sha256 AND a.id = NEW.model_attempt_id
    ) THEN
        RAISE EXCEPTION 'Model step does not match its reservation' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END;
$body$;
CREATE TRIGGER trg_guard_step_model_identity BEFORE INSERT OR UPDATE ON runtime.run_steps
    FOR EACH ROW EXECUTE FUNCTION runtime.guard_step_model_identity();
REVOKE ALL ON FUNCTION runtime.guard_step_model_identity() FROM PUBLIC;

ALTER TABLE ops.model_attempts
    ADD COLUMN response_ref text,
    ADD COLUMN response_sha256 char(64),
    ADD COLUMN response_size_bytes integer,
    ADD COLUMN response_schema_version text,
    ADD COLUMN response_key_id text,
    ADD CONSTRAINT chk_model_response_receipt CHECK (
        num_nonnulls(response_ref, response_sha256, response_size_bytes,
                     response_schema_version, response_key_id) IN (0, 5)
        AND (response_ref IS NULL OR (
            length(response_ref) BETWEEN 1 AND 2048
            AND response_sha256 ~ '^[0-9a-f]{64}$'
            AND response_size_bytes BETWEEN 1 AND 1048576
            AND response_schema_version = '1.0'
            AND length(response_key_id) BETWEEN 1 AND 128
            AND dispatched_at IS NOT NULL
        ))
    );

CREATE FUNCTION ops.guard_model_response_receipt()
RETURNS trigger LANGUAGE plpgsql
SET search_path = pg_catalog, ops, pg_temp
AS $body$
BEGIN
    IF OLD.response_ref IS NOT NULL AND
       ROW(NEW.tenant_id, NEW.workspace_id, NEW.id, NEW.reservation_id, NEW.dispatch_token,
           NEW.response_ref, NEW.response_sha256, NEW.response_size_bytes,
           NEW.response_schema_version, NEW.response_key_id)
       IS DISTINCT FROM
       ROW(OLD.tenant_id, OLD.workspace_id, OLD.id, OLD.reservation_id, OLD.dispatch_token,
           OLD.response_ref, OLD.response_sha256, OLD.response_size_bytes,
           OLD.response_schema_version, OLD.response_key_id) THEN
        RAISE EXCEPTION 'Model response receipt is immutable' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END;
$body$;
CREATE TRIGGER trg_guard_model_response_receipt
    BEFORE UPDATE ON ops.model_attempts
    FOR EACH ROW EXECUTE FUNCTION ops.guard_model_response_receipt();
REVOKE ALL ON FUNCTION ops.guard_model_response_receipt() FROM PUBLIC;

ALTER TABLE runtime.runs
    ADD COLUMN output_ref text,
    ADD COLUMN output_sha256 char(64),
    ADD COLUMN output_size_bytes integer,
    ADD COLUMN output_message_id uuid,
    ADD CONSTRAINT chk_run_output_shape CHECK (
        num_nonnulls(output_ref, output_sha256, output_size_bytes) IN (0, 3)
        AND (output_ref IS NULL OR (
            length(output_ref) BETWEEN 1 AND 2048
            AND output_sha256 ~ '^[0-9a-f]{64}$'
            AND output_size_bytes BETWEEN 1 AND 4194304
            AND status = 'succeeded'
        ))
        AND (output_message_id IS NULL OR output_ref IS NOT NULL)
    );

ALTER TABLE runtime.messages
    ADD COLUMN run_id uuid,
    ADD CONSTRAINT fk_message_run FOREIGN KEY (tenant_id, workspace_id, run_id)
        REFERENCES runtime.runs (tenant_id, workspace_id, id);
CREATE UNIQUE INDEX uq_message_run_assistant
    ON runtime.messages (tenant_id, workspace_id, run_id, role)
    WHERE role = 'assistant' AND run_id IS NOT NULL;

ALTER TABLE runtime.runs
    ADD CONSTRAINT fk_run_output_message FOREIGN KEY (tenant_id, workspace_id, output_message_id)
        REFERENCES runtime.messages (tenant_id, workspace_id, id);

CREATE FUNCTION runtime.guard_run_output_immutable()
RETURNS trigger LANGUAGE plpgsql
SET search_path = pg_catalog, runtime, pg_temp
AS $body$
BEGIN
    IF OLD.status IN ('succeeded', 'failed', 'cancelled', 'timed_out') AND
       ROW(NEW.output_ref, NEW.output_sha256, NEW.output_size_bytes, NEW.output_message_id)
       IS DISTINCT FROM
       ROW(OLD.output_ref, OLD.output_sha256, OLD.output_size_bytes, OLD.output_message_id) THEN
        RAISE EXCEPTION 'Terminal run output is immutable' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END;
$body$;
CREATE TRIGGER trg_guard_run_output_immutable BEFORE UPDATE ON runtime.runs
    FOR EACH ROW EXECUTE FUNCTION runtime.guard_run_output_immutable();
REVOKE ALL ON FUNCTION runtime.guard_run_output_immutable() FROM PUBLIC;
COMMIT;
