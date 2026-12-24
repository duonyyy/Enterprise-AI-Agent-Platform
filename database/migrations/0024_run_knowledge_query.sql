BEGIN;
-- DEC-09A: deterministic query identity is allowed only for a real run/job.
-- Preserve the exact standalone user-query branch introduced by 0017.
ALTER TABLE ops.model_reservations
    DROP CONSTRAINT model_reservations_origin,
    ADD CONSTRAINT model_reservations_origin CHECK (
        (query_base_id IS NULL AND (run_id IS NOT NULL OR job_id IS NOT NULL))
        OR (query_base_id IS NOT NULL AND caller_kind = 'user' AND reserved_cost_usd = 0
            AND (
                (run_id IS NULL AND job_id IS NULL
                    AND operation_key ~ '^knowledge-query:[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$')
                OR (run_id IS NOT NULL AND job_id IS NOT NULL
                    AND operation_key ~ '^knowledge-query:[0-9a-f]{8}-[0-9a-f]{4}-5[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$')
            )
        )
    );
-- Product abstention is a durable failure notice before generation, never a fake receipt.
ALTER TABLE runtime.runs
    DROP CONSTRAINT run_error_code_check,
    ADD CONSTRAINT run_error_code_check CHECK (
        error_code IS NULL OR error_code IN (
            'execution_capability_unsupported', 'invalid_execution_input',
            'execution_authority_denied', 'model_policy_denied', 'context_budget_exceeded',
            'token_budget_exceeded', 'model_outcome_unknown', 'model_response_invalid',
            'model_output_truncated', 'model_tool_call_unsupported', 'execution_backend_unavailable',
            'checkpoint_incompatible', 'checkpoint_corrupt', 'checkpoint_limit_exceeded',
            'attempts_exhausted', 'execution_deadline_exceeded', 'knowledge_evidence_unavailable'
        )
    );
COMMIT;
