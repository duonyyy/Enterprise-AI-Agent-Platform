-- KN-F-LIFECYCLE-001 F4/F7. Dedicated non-bypass maintenance DB capability.
BEGIN;
SET LOCAL lock_timeout='5s';
DO $$ BEGIN
 IF NOT EXISTS(SELECT 1 FROM pg_roles WHERE rolname='platform_knowledge_purge') THEN
   CREATE ROLE platform_knowledge_purge NOLOGIN NOSUPERUSER NOBYPASSRLS;
 END IF;
END $$;
GRANT USAGE ON SCHEMA knowledge,runtime,governance,iam TO platform_knowledge_purge;
GRANT SELECT ON knowledge.bases,knowledge.documents,knowledge.document_versions,knowledge.chunks,knowledge.vector_refs,
 knowledge.ingestion_jobs,runtime.jobs,governance.retention_policies,iam.tenants,iam.workspaces
 TO platform_knowledge_purge;
GRANT UPDATE ON knowledge.documents,knowledge.document_versions,runtime.jobs TO platform_knowledge_purge;
-- PostgreSQL row locks require UPDATE on at least one column. Identity-only
-- privileges enable the shared lock order without granting policy/IAM writes.
GRANT UPDATE(id) ON knowledge.bases,governance.retention_policies,iam.tenants,iam.workspaces
 TO platform_knowledge_purge;
GRANT INSERT ON runtime.jobs,governance.audit_events TO platform_knowledge_purge;
GRANT DELETE ON knowledge.chunks,knowledge.vector_refs TO platform_knowledge_purge;
GRANT EXECUTE ON FUNCTION governance.lock_knowledge_retention(uuid,uuid) TO platform_knowledge_purge;

ALTER TABLE runtime.jobs
 ADD COLUMN knowledge_claim_id uuid,
 ADD COLUMN knowledge_progress integer NOT NULL DEFAULT 0 CHECK(knowledge_progress>=0),
 DROP CONSTRAINT knowledge_rebuild_shape;
ALTER TABLE runtime.jobs ADD CONSTRAINT knowledge_maintenance_shape CHECK ((
 (knowledge_operation_kind IS NULL AND knowledge_claim_id IS NULL AND num_nonnulls(
   knowledge_document_id,knowledge_version_id,knowledge_expected_epoch,knowledge_expected_revision,
   knowledge_content_sha256,knowledge_requester_id,knowledge_request_key,knowledge_request_sha256,
   knowledge_key_id,knowledge_authority,knowledge_expires_at,knowledge_completed_at,knowledge_error_code)=0)
 OR (knowledge_operation_kind='rebuild' AND knowledge_claim_id IS NULL AND job_type='reconcile' AND run_id IS NULL
   AND num_nonnulls(knowledge_document_id,knowledge_version_id,knowledge_expected_epoch,knowledge_expected_revision,
     knowledge_content_sha256,knowledge_requester_id,knowledge_request_key,knowledge_request_sha256,
     knowledge_key_id,knowledge_authority,knowledge_expires_at)=11
   AND knowledge_expected_epoch>=0 AND knowledge_expected_revision>0
   AND knowledge_content_sha256 ~ '^[a-f0-9]{64}$' AND knowledge_request_sha256 ~ '^[a-f0-9]{64}$'
   AND knowledge_request_key ~ '^[A-Za-z0-9_-]{16,128}$'
   AND octet_length(knowledge_authority) BETWEEN 28 AND 4096
   AND knowledge_expires_at<=created_at+interval '900 seconds'
   AND ((status IN ('done','dead'))=(knowledge_completed_at IS NOT NULL)))
 OR (knowledge_operation_kind='purge' AND job_type='reconcile' AND run_id IS NULL
   AND knowledge_document_id IS NOT NULL AND knowledge_claim_id IS NOT NULL
   AND knowledge_expected_epoch>=0 AND knowledge_expected_revision>0
   AND payload_ref IS NOT NULL AND knowledge_content_sha256 ~ '^[a-f0-9]{64}$'
   AND num_nonnulls(knowledge_version_id,knowledge_requester_id,knowledge_request_key,
     knowledge_request_sha256,knowledge_key_id,knowledge_authority,knowledge_expires_at)=0
   AND ((status IN ('done','dead'))=(knowledge_completed_at IS NOT NULL)))
) IS TRUE);
CREATE UNIQUE INDEX knowledge_purge_active_claim ON runtime.jobs(tenant_id,workspace_id,knowledge_claim_id)
 WHERE knowledge_operation_kind='purge' AND status IN ('queued','leased');

CREATE FUNCTION knowledge.purge_fence(t uuid,w uuid,d uuid) RETURNS boolean
LANGUAGE plpgsql SECURITY INVOKER SET search_path=pg_catalog,pg_temp AS $$
BEGIN
 IF CURRENT_USER<>'platform_knowledge_purge' THEN RETURN false; END IF;
 RETURN EXISTS (
  SELECT 1 FROM knowledge.documents doc JOIN runtime.jobs j
   ON (j.tenant_id,j.workspace_id,j.knowledge_document_id,j.knowledge_claim_id)
       =(doc.tenant_id,doc.workspace_id,doc.id,doc.purge_claim_id)
  WHERE (doc.tenant_id,doc.workspace_id,doc.id)=(t,w,d)
   AND doc.deleted_at IS NOT NULL AND doc.purged_at IS NULL
   AND j.knowledge_operation_kind='purge' AND j.status='leased'
   AND j.id::text=current_setting('app.purge_job',true)
   AND j.lease_token::text=current_setting('app.purge_token',true)
   AND j.attempt::text=current_setting('app.purge_attempt',true)
   AND j.leased_until>clock_timestamp()
 );
END $$;
REVOKE ALL ON FUNCTION knowledge.purge_fence(uuid,uuid,uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION knowledge.purge_fence(uuid,uuid,uuid) TO platform_app,platform_knowledge_purge;
CREATE OR REPLACE FUNCTION knowledge.guard_processing_chunk() RETURNS trigger LANGUAGE plpgsql
SET search_path=pg_catalog,knowledge,pg_temp AS $$
DECLARE v knowledge.document_versions;
BEGIN
 IF TG_OP='INSERT' THEN
   SELECT * INTO v FROM knowledge.document_versions WHERE
     (tenant_id,workspace_id,id)=(NEW.tenant_id,NEW.workspace_id,NEW.document_version_id) FOR UPDATE;
 ELSE
   SELECT * INTO v FROM knowledge.document_versions WHERE
     (tenant_id,workspace_id,id)=(OLD.tenant_id,OLD.workspace_id,OLD.document_version_id) FOR UPDATE;
 END IF;
 IF TG_OP='UPDATE' AND NEW.document_version_id IS DISTINCT FROM OLD.document_version_id
   AND EXISTS(SELECT 1 FROM knowledge.document_versions WHERE
       (tenant_id,workspace_id,id)=(NEW.tenant_id,NEW.workspace_id,NEW.document_version_id)
       AND intake_contract_version='2.0') THEN
   RAISE EXCEPTION 'Processing chunks immutable' USING ERRCODE='23514';
 END IF;
 IF TG_OP='DELETE' AND knowledge.purge_fence(v.tenant_id,v.workspace_id,v.document_id) THEN RETURN OLD; END IF;
 IF v.intake_contract_version='2.0' THEN
   IF TG_OP <> 'INSERT' OR v.parse_manifest_ref IS NOT NULL THEN
     RAISE EXCEPTION 'Processing chunks immutable' USING ERRCODE='23514';
   END IF;
   PERFORM knowledge.require_parse_fence(v.tenant_id,v.workspace_id,v.id);
 END IF;
 IF TG_OP='DELETE' THEN RETURN OLD; END IF;
 RETURN NEW;
END $$;

CREATE OR REPLACE FUNCTION knowledge.guard_index_ref() RETURNS trigger LANGUAGE plpgsql
SET search_path=pg_catalog,knowledge,runtime,pg_temp AS $$
DECLARE t uuid; w uuid; c uuid; version_row knowledge.document_versions%ROWTYPE;
BEGIN
 IF TG_OP='DELETE' THEN t:=OLD.tenant_id; w:=OLD.workspace_id; c:=OLD.chunk_id;
 ELSE t:=NEW.tenant_id; w:=NEW.workspace_id; c:=NEW.chunk_id; END IF;
 IF TG_OP='UPDATE' AND (NEW.tenant_id,NEW.workspace_id,NEW.chunk_id)
    IS DISTINCT FROM (OLD.tenant_id,OLD.workspace_id,OLD.chunk_id) THEN
   RAISE EXCEPTION 'Vector identity immutable' USING ERRCODE='23514';
 END IF;
 SELECT d.* INTO version_row FROM knowledge.document_versions d JOIN knowledge.chunks ch
  ON (ch.tenant_id,ch.workspace_id,ch.document_version_id)=(d.tenant_id,d.workspace_id,d.id)
  WHERE (ch.tenant_id,ch.workspace_id,ch.id)=(t,w,c);
 IF TG_OP='DELETE' AND knowledge.purge_fence(t,w,version_row.document_id) THEN RETURN OLD; END IF;
 IF version_row.intake_contract_version='2.0' THEN
   IF version_row.status<>'ingesting' OR version_row.index_plan IS NULL THEN
     RAISE EXCEPTION 'Vector mutation forbidden' USING ERRCODE='23514';
   END IF;
   PERFORM knowledge.require_parse_fence(t,w,version_row.id);
   IF TG_OP<>'DELETE' AND (NEW.embedding_model IS DISTINCT FROM version_row.index_plan->>'model' OR
      NEW.embedding_revision IS DISTINCT FROM version_row.index_plan->>'revision' OR
      NEW.collection_name IS DISTINCT FROM version_row.index_plan->>'collection' OR
      NEW.content_sha256 IS NULL OR NEW.vector_sha256 IS NULL) THEN
     RAISE EXCEPTION 'Vector plan mismatch' USING ERRCODE='23514';
   END IF;
 END IF;
 IF TG_OP='DELETE' THEN RETURN OLD; END IF;
 RETURN NEW;
END $$;

CREATE OR REPLACE FUNCTION knowledge.guard_intake_receipt() RETURNS trigger LANGUAGE plpgsql
SET search_path=pg_catalog,knowledge,pg_temp AS $$ BEGIN
    IF TG_OP='DELETE' THEN
        IF OLD.upload_key IS NOT NULL THEN RAISE EXCEPTION 'Upload key tombstone retained' USING ERRCODE='23514'; END IF;
        RETURN OLD;
    END IF;
    IF TG_OP='INSERT' THEN
        IF NEW.receipt_phase IS DISTINCT FROM 'reserved' THEN
            RAISE EXCEPTION 'New intake must reserve first' USING ERRCODE='23514';
        END IF;
        RETURN NEW;
    END IF;
    IF NEW.upload_metadata='{}'::jsonb AND OLD.upload_metadata IS DISTINCT FROM NEW.upload_metadata
       AND knowledge.purge_fence(OLD.tenant_id,OLD.workspace_id,OLD.document_id) THEN
       NEW.upload_metadata=OLD.upload_metadata;
       -- Validate every other immutable field through the existing guard.
       IF (to_jsonb(NEW)-'upload_metadata') IS DISTINCT FROM (to_jsonb(OLD)-'upload_metadata') THEN
           RAISE EXCEPTION 'Purge redaction fields invalid' USING ERRCODE='23514';
       END IF;
       NEW.upload_metadata='{}'::jsonb;
       RETURN NEW;
    END IF;
    IF (NEW.base_id,NEW.upload_key,NEW.request_sha256,NEW.uploader_id,NEW.upload_metadata,
        NEW.admission_plan,NEW.profile_sha256,NEW.format_profile_id,NEW.file_size_bytes)
       IS DISTINCT FROM
       (OLD.base_id,OLD.upload_key,OLD.request_sha256,OLD.uploader_id,OLD.upload_metadata,
        OLD.admission_plan,OLD.profile_sha256,OLD.format_profile_id,OLD.file_size_bytes) THEN
        RAISE EXCEPTION 'Intake identity immutable' USING ERRCODE='23514';
    END IF;
    IF OLD.receipt_phase IS NULL OR OLD.receipt_phase IN ('accepted','failed','expired') THEN
        IF (NEW.receipt_phase,NEW.reservation_token,NEW.reservation_until,NEW.accepted_at,
            NEW.receipt_terminal_at,NEW.receipt_expires_at,NEW.receipt_error_code,NEW.detected_mime,
            NEW.intake_ref,NEW.intake_sha256,NEW.intake_size_bytes,NEW.initial_ingestion_job_id)
           IS DISTINCT FROM
           (OLD.receipt_phase,OLD.reservation_token,OLD.reservation_until,OLD.accepted_at,
            OLD.receipt_terminal_at,OLD.receipt_expires_at,OLD.receipt_error_code,OLD.detected_mime,
            OLD.intake_ref,OLD.intake_sha256,OLD.intake_size_bytes,OLD.initial_ingestion_job_id) THEN
            RAISE EXCEPTION 'Terminal or legacy receipt immutable' USING ERRCODE='23514';
        END IF;
    ELSE
        IF NEW.reservation_token IS DISTINCT FROM OLD.reservation_token THEN
            IF clock_timestamp() < OLD.reservation_until OR NEW.receipt_phase IS DISTINCT FROM OLD.receipt_phase
               OR NEW.reservation_until <= clock_timestamp() THEN
                RAISE EXCEPTION 'Unsafe reservation takeover' USING ERRCODE='23514';
            END IF;
        ELSE
            IF NEW.reservation_until IS DISTINCT FROM OLD.reservation_until OR clock_timestamp() >= OLD.reservation_until THEN
                RAISE EXCEPTION 'Expired reservation fence' USING ERRCODE='23514';
            END IF;
            IF OLD.receipt_phase='unknown' AND NEW.receipt_phase='reserved' THEN
                RAISE EXCEPTION 'Unknown admission needs reconciliation' USING ERRCODE='23514';
            END IF;
        END IF;
    END IF;
    RETURN NEW;
END $$;
CREATE FUNCTION knowledge.guard_purge_claim() RETURNS trigger LANGUAGE plpgsql
SET search_path=pg_catalog,pg_temp AS $$
BEGIN
 IF OLD.purge_claim_id IS NOT NULL AND
   (NEW.purge_claim_id,NEW.purge_generation,NEW.purge_plan_ref,NEW.purge_plan_sha256,NEW.purge_plan_size_bytes,
    NEW.deleted_at,NEW.deletion_epoch) IS DISTINCT FROM
   (OLD.purge_claim_id,OLD.purge_generation,OLD.purge_plan_ref,OLD.purge_plan_sha256,OLD.purge_plan_size_bytes,
    OLD.deleted_at,OLD.deletion_epoch) THEN
    RAISE EXCEPTION 'Purge claim retained' USING ERRCODE='23514';
 END IF;
 IF (NEW.purge_claim_id IS DISTINCT FROM OLD.purge_claim_id OR NEW.purged_at IS DISTINCT FROM OLD.purged_at)
    AND CURRENT_USER<>'platform_knowledge_purge' THEN
    RAISE EXCEPTION 'Dedicated purge capability required' USING ERRCODE='42501';
 END IF;
 IF OLD.purge_claim_id IS NULL AND NEW.purge_claim_id IS NOT NULL THEN
   PERFORM governance.lock_knowledge_retention(NEW.tenant_id,NEW.workspace_id);
   IF NEW.deleted_at IS NULL OR clock_timestamp()<NEW.deleted_at+interval '720 hours'
      OR NOT EXISTS(SELECT 1 FROM governance.retention_policies p
        WHERE (p.tenant_id,p.workspace_id)=(NEW.tenant_id,NEW.workspace_id)
          AND p.data_class='knowledge_content' AND NOT p.legal_hold)
      OR EXISTS(SELECT 1 FROM knowledge.document_versions v
        WHERE (v.tenant_id,v.workspace_id,v.document_id)=(NEW.tenant_id,NEW.workspace_id,NEW.id)
          AND (NOT v.knowledge_write_tracked OR v.knowledge_write_unconfirmed
            OR v.knowledge_write_token IS NOT NULL OR v.receipt_phase IN ('reserved','unknown')))
      OR EXISTS(SELECT 1 FROM runtime.jobs j LEFT JOIN knowledge.ingestion_jobs i
        ON (i.tenant_id,i.workspace_id,i.runtime_job_id)=(j.tenant_id,j.workspace_id,j.id)
        LEFT JOIN knowledge.document_versions v
        ON (v.tenant_id,v.workspace_id,v.id)=(i.tenant_id,i.workspace_id,i.document_version_id)
        WHERE (j.tenant_id,j.workspace_id)=(NEW.tenant_id,NEW.workspace_id)
          AND (j.knowledge_document_id=NEW.id OR v.document_id=NEW.id)
          AND (j.knowledge_write_token IS NOT NULL OR j.knowledge_write_unconfirmed
            OR j.status IN ('queued','leased')))
   THEN RAISE EXCEPTION 'Purge claim eligibility failed' USING ERRCODE='23514'; END IF;
 END IF;
 IF NEW.purged_at IS DISTINCT FROM OLD.purged_at AND
    (OLD.purged_at IS NOT NULL OR NEW.purged_at IS NULL OR
     NOT knowledge.purge_fence(OLD.tenant_id,OLD.workspace_id,OLD.id)) THEN
   RAISE EXCEPTION 'Purge completion fence required' USING ERRCODE='23514';
 END IF;
 RETURN NEW;
END $$;
CREATE TRIGGER knowledge_purge_claim BEFORE UPDATE ON knowledge.documents
 FOR EACH ROW EXECUTE FUNCTION knowledge.guard_purge_claim();

CREATE FUNCTION runtime.guard_purge_job() RETURNS trigger LANGUAGE plpgsql
SET search_path=pg_catalog,pg_temp AS $$
BEGIN
 IF TG_OP='INSERT' THEN
   IF NEW.knowledge_operation_kind='purge' AND CURRENT_USER<>'platform_knowledge_purge' THEN
     RAISE EXCEPTION 'Dedicated purge capability required' USING ERRCODE='42501';
   END IF;
 ELSE
   IF NEW.knowledge_progress<OLD.knowledge_progress OR
      (OLD.status IN ('done','dead') AND NEW.knowledge_progress<>OLD.knowledge_progress) THEN
     RAISE EXCEPTION 'Purge progress immutable' USING ERRCODE='23514';
   END IF;
   IF OLD.knowledge_claim_id IS DISTINCT FROM NEW.knowledge_claim_id THEN
     RAISE EXCEPTION 'Purge claim job identity immutable' USING ERRCODE='23514';
   END IF;
   IF OLD.knowledge_operation_kind='purge' AND CURRENT_USER<>'platform_knowledge_purge' THEN
     RAISE EXCEPTION 'Dedicated purge capability required' USING ERRCODE='42501';
   END IF;
 END IF;
 RETURN NEW;
END $$;
CREATE TRIGGER knowledge_purge_job BEFORE INSERT OR UPDATE ON runtime.jobs
 FOR EACH ROW EXECUTE FUNCTION runtime.guard_purge_job();
COMMIT;
