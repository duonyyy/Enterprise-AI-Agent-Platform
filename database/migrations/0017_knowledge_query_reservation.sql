BEGIN;
-- Standalone Knowledge reads use the server query UUID as operation key.
-- Existing run/job associations remain mandatory for every other caller.
ALTER TABLE ops.model_reservations
    ADD COLUMN query_base_id uuid,
    ADD CONSTRAINT fk_model_query_base FOREIGN KEY (tenant_id, workspace_id, query_base_id)
        REFERENCES knowledge.bases (tenant_id, workspace_id, id),
    DROP CONSTRAINT model_reservations_check,
    ADD CONSTRAINT model_reservations_origin CHECK (
        (query_base_id IS NULL AND (run_id IS NOT NULL OR job_id IS NOT NULL))
        OR (query_base_id IS NOT NULL AND run_id IS NULL AND job_id IS NULL
            AND caller_kind = 'user' AND reserved_cost_usd = 0
            AND operation_key ~ '^knowledge-query:[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$')
    );
CREATE INDEX model_query_base_idx ON ops.model_reservations
    (tenant_id, workspace_id, query_base_id) WHERE query_base_id IS NOT NULL;
COMMIT;
