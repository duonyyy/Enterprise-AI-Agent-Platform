-- KN-F-LIFECYCLE-001 F7. A remote mutation may outlive its lease.
BEGIN;
SET LOCAL lock_timeout='5s';

ALTER TABLE knowledge.document_versions
    ADD COLUMN knowledge_write_tracked boolean NOT NULL DEFAULT false,
    ADD COLUMN knowledge_write_unconfirmed boolean NOT NULL DEFAULT false,
    ADD COLUMN knowledge_write_token uuid,
    ADD COLUMN knowledge_write_epoch bigint,
    ADD COLUMN knowledge_write_ref text,
    ADD COLUMN knowledge_write_sha256 text,
    ADD COLUMN knowledge_write_size_bytes bigint,
    ADD CONSTRAINT intake_write_permit_shape CHECK ((
        num_nonnulls(knowledge_write_token,knowledge_write_epoch,knowledge_write_ref,
                     knowledge_write_sha256,knowledge_write_size_bytes)=0
        OR (knowledge_write_tracked AND
            num_nonnulls(knowledge_write_token,knowledge_write_epoch,knowledge_write_ref,
                         knowledge_write_sha256,knowledge_write_size_bytes)=5
            AND knowledge_write_epoch>=0 AND length(knowledge_write_ref) BETWEEN 1 AND 2048
            AND knowledge_write_sha256 ~ '^[a-f0-9]{64}$' AND knowledge_write_size_bytes>0)
    ) IS TRUE);

ALTER TABLE runtime.jobs
    ADD COLUMN knowledge_write_unconfirmed boolean NOT NULL DEFAULT false,
    ADD COLUMN knowledge_protocol_lease_token uuid;

CREATE FUNCTION runtime.guard_knowledge_write_protocol() RETURNS trigger
LANGUAGE plpgsql SET search_path=pg_catalog,pg_temp AS $$
BEGIN
    IF OLD.knowledge_write_unconfirmed AND NOT NEW.knowledge_write_unconfirmed THEN
        RAISE EXCEPTION 'Unconfirmed Knowledge writes retained' USING ERRCODE='23514';
    END IF;
    IF NEW.job_type='ingest' AND NEW.status='leased' AND NEW.lease_token IS DISTINCT FROM OLD.lease_token
       AND NEW.knowledge_protocol_lease_token IS DISTINCT FROM NEW.lease_token
       AND EXISTS (
           SELECT 1 FROM knowledge.ingestion_jobs i JOIN knowledge.document_versions v
             ON (v.tenant_id,v.workspace_id,v.id)=(i.tenant_id,i.workspace_id,i.document_version_id)
           WHERE (i.tenant_id,i.workspace_id,i.runtime_job_id)=(NEW.tenant_id,NEW.workspace_id,NEW.id)
             AND v.knowledge_write_tracked
       ) THEN
        RAISE EXCEPTION 'Tracked Knowledge requires a current writer protocol' USING ERRCODE='23514';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER knowledge_write_protocol BEFORE UPDATE ON runtime.jobs
    FOR EACH ROW EXECUTE FUNCTION runtime.guard_knowledge_write_protocol();

CREATE FUNCTION knowledge.guard_tracked_upload() RETURNS trigger
LANGUAGE plpgsql SET search_path=pg_catalog,pg_temp AS $$
BEGIN
    IF OLD.knowledge_write_tracked IS DISTINCT FROM NEW.knowledge_write_tracked
       OR (OLD.knowledge_write_unconfirmed AND NOT NEW.knowledge_write_unconfirmed) THEN
        RAISE EXCEPTION 'Immutable upload tracking history' USING ERRCODE='23514';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER knowledge_tracked_upload BEFORE UPDATE ON knowledge.document_versions
    FOR EACH ROW EXECUTE FUNCTION knowledge.guard_tracked_upload();
COMMIT;
