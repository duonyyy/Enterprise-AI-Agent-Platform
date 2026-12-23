-- KN-F-LIFECYCLE-001 F5/F7: durable scoped maintenance lease and immutable intent.
BEGIN;
SET LOCAL lock_timeout = '5s';
ALTER TABLE runtime.jobs
    ADD COLUMN knowledge_operation_kind text,
    ADD COLUMN knowledge_document_id uuid,
    ADD COLUMN knowledge_version_id uuid,
    ADD COLUMN knowledge_expected_epoch bigint,
    ADD COLUMN knowledge_expected_revision bigint,
    ADD COLUMN knowledge_content_sha256 text,
    ADD COLUMN knowledge_requester_id uuid REFERENCES iam.users(id),
    ADD COLUMN knowledge_request_key text,
    ADD COLUMN knowledge_request_sha256 text,
    ADD COLUMN knowledge_key_id text,
    ADD COLUMN knowledge_authority bytea,
    ADD COLUMN knowledge_expires_at timestamptz,
    ADD COLUMN knowledge_completed_at timestamptz,
    ADD COLUMN knowledge_error_code text,
    ADD COLUMN knowledge_write_token uuid,
    ADD COLUMN knowledge_write_epoch bigint,
    ADD COLUMN knowledge_write_ref text,
    ADD COLUMN knowledge_write_sha256 text,
    ADD COLUMN knowledge_write_size_bytes bigint,
    ADD CONSTRAINT knowledge_write_permit_shape CHECK ((
        num_nonnulls(knowledge_write_token,knowledge_write_epoch,knowledge_write_ref,
                     knowledge_write_sha256,knowledge_write_size_bytes)=0
        OR (job_type IN ('ingest','reconcile') AND run_id IS NULL AND
            num_nonnulls(knowledge_write_token,knowledge_write_epoch,knowledge_write_ref,
                         knowledge_write_sha256,knowledge_write_size_bytes)=5
            AND knowledge_write_epoch >= 0 AND length(knowledge_write_ref) BETWEEN 1 AND 2048
            AND knowledge_write_sha256 ~ '^[a-f0-9]{64}$' AND knowledge_write_size_bytes > 0)
    ) IS TRUE),
    ADD CONSTRAINT knowledge_rebuild_shape CHECK ((
        (knowledge_operation_kind IS NULL AND num_nonnulls(
            knowledge_document_id, knowledge_version_id, knowledge_expected_epoch,
            knowledge_expected_revision, knowledge_content_sha256, knowledge_requester_id,
            knowledge_request_key, knowledge_request_sha256, knowledge_key_id,
            knowledge_authority, knowledge_expires_at, knowledge_completed_at, knowledge_error_code
        ) = 0)
        OR (knowledge_operation_kind = 'rebuild' AND job_type = 'reconcile' AND run_id IS NULL
            AND num_nonnulls(knowledge_document_id, knowledge_version_id, knowledge_expected_epoch,
                knowledge_expected_revision, knowledge_content_sha256, knowledge_requester_id,
                knowledge_request_key, knowledge_request_sha256, knowledge_key_id,
                knowledge_authority, knowledge_expires_at) = 11
            AND knowledge_expected_epoch >= 0 AND knowledge_expected_revision > 0
            AND knowledge_content_sha256 ~ '^[a-f0-9]{64}$'
            AND knowledge_request_sha256 ~ '^[a-f0-9]{64}$'
            AND knowledge_request_key ~ '^[A-Za-z0-9_-]{16,128}$'
            AND length(knowledge_key_id) BETWEEN 1 AND 128
            AND octet_length(knowledge_authority) BETWEEN 28 AND 4096
            AND knowledge_expires_at <= created_at + interval '900 seconds'
            AND ((status IN ('done','dead')) = (knowledge_completed_at IS NOT NULL)))
    ) IS TRUE),
    ADD CONSTRAINT knowledge_maintenance_document_fk
      FOREIGN KEY (tenant_id,workspace_id,knowledge_document_id)
      REFERENCES knowledge.documents (tenant_id,workspace_id,id),
    ADD CONSTRAINT knowledge_maintenance_version_fk
      FOREIGN KEY (tenant_id,workspace_id,knowledge_version_id)
      REFERENCES knowledge.document_versions (tenant_id,workspace_id,id);

CREATE UNIQUE INDEX knowledge_maintenance_active
    ON runtime.jobs(tenant_id,workspace_id,knowledge_document_id)
    WHERE knowledge_operation_kind IS NOT NULL AND status IN ('queued','leased');
CREATE UNIQUE INDEX knowledge_rebuild_intent
    ON runtime.jobs(tenant_id,workspace_id,knowledge_version_id,knowledge_request_key)
    WHERE knowledge_operation_kind='rebuild';

CREATE FUNCTION runtime.guard_knowledge_maintenance_intent() RETURNS trigger
LANGUAGE plpgsql SET search_path=pg_catalog,pg_temp AS $$
BEGIN
    IF OLD.knowledge_operation_kind IS NULL AND (TG_OP='DELETE' OR NEW.knowledge_operation_kind IS NULL) THEN
        IF TG_OP='DELETE' THEN RETURN OLD; END IF;
        RETURN NEW;
    END IF;
    IF TG_OP='DELETE' THEN RAISE EXCEPTION 'Maintenance receipt retained' USING ERRCODE='23514'; END IF;
    IF (OLD.id,OLD.tenant_id,OLD.workspace_id,OLD.job_type,OLD.run_id,OLD.payload_ref,OLD.created_at,
        OLD.max_attempts,OLD.knowledge_operation_kind,OLD.knowledge_document_id,OLD.knowledge_version_id,
        OLD.knowledge_expected_epoch,OLD.knowledge_expected_revision,OLD.knowledge_content_sha256,
        OLD.knowledge_requester_id,OLD.knowledge_request_key,OLD.knowledge_request_sha256,
        OLD.knowledge_key_id,OLD.knowledge_authority,OLD.knowledge_expires_at)
       IS DISTINCT FROM
       (NEW.id,NEW.tenant_id,NEW.workspace_id,NEW.job_type,NEW.run_id,NEW.payload_ref,NEW.created_at,
        NEW.max_attempts,NEW.knowledge_operation_kind,NEW.knowledge_document_id,NEW.knowledge_version_id,
        NEW.knowledge_expected_epoch,NEW.knowledge_expected_revision,NEW.knowledge_content_sha256,
        NEW.knowledge_requester_id,NEW.knowledge_request_key,NEW.knowledge_request_sha256,
        NEW.knowledge_key_id,NEW.knowledge_authority,NEW.knowledge_expires_at)
       OR (OLD.status IN ('done','dead') AND
           (NEW.status,NEW.knowledge_completed_at,NEW.knowledge_error_code,NEW.attempt)
           IS DISTINCT FROM (OLD.status,OLD.knowledge_completed_at,OLD.knowledge_error_code,OLD.attempt)) THEN
        RAISE EXCEPTION 'Maintenance intent or receipt immutable' USING ERRCODE='23514';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER knowledge_maintenance_intent BEFORE UPDATE OR DELETE ON runtime.jobs
    FOR EACH ROW EXECUTE FUNCTION runtime.guard_knowledge_maintenance_intent();
COMMIT;
