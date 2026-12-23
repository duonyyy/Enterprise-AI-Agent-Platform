-- KN-F-LIFECYCLE-001 rev1.0 F1/F2. Additive document lifecycle state.
BEGIN;
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '60s';

ALTER TABLE knowledge.documents
    ADD COLUMN publication_suspended boolean NOT NULL DEFAULT false,
    ADD COLUMN purge_claim_id uuid,
    ADD COLUMN purge_generation bigint NOT NULL DEFAULT 0,
    ADD COLUMN purge_plan_ref text,
    ADD COLUMN purge_plan_sha256 text,
    ADD COLUMN purge_plan_size_bytes bigint,
    ADD COLUMN purged_at timestamptz,
    ADD CONSTRAINT knowledge_purge_state CHECK ((
        (purge_claim_id IS NULL AND purge_generation = 0 AND purged_at IS NULL
         AND num_nonnulls(purge_plan_ref, purge_plan_sha256, purge_plan_size_bytes) = 0)
        OR (purge_claim_id IS NOT NULL AND deleted_at IS NOT NULL AND purge_generation > 0
            AND num_nonnulls(purge_plan_ref, purge_plan_sha256, purge_plan_size_bytes) = 3
            AND length(purge_plan_ref) BETWEEN 1 AND 2048
            AND purge_plan_sha256 ~ '^[a-f0-9]{64}$'
            AND purge_plan_size_bytes BETWEEN 1 AND 33554432
            AND (purged_at IS NULL OR purged_at >= deleted_at + interval '720 hours'))
    ) IS TRUE);

CREATE UNIQUE INDEX knowledge_purge_claim_identity
 ON knowledge.documents (tenant_id, workspace_id, purge_claim_id) WHERE purge_claim_id IS NOT NULL;
CREATE INDEX knowledge_cleanup_candidates
 ON knowledge.documents (tenant_id, workspace_id, deleted_at, id)
 WHERE deleted_at IS NOT NULL AND purged_at IS NULL;

COMMIT;
