-- KN-C2-DELTA rev1.0 A-D, approved 2026-12-15. No new table/schema/role/status.
-- Forward only. Legacy NULL authority is deliberately NOT upgraded or backfilled.
BEGIN;
SET LOCAL lock_timeout='5s';
SET LOCAL statement_timeout='60s';
SET LOCAL TIME ZONE 'UTC';

ALTER TABLE knowledge.document_versions
 ADD COLUMN intake_contract_version text CHECK (intake_contract_version IN ('1.0','2.0')),
 ADD COLUMN processing_profile jsonb,
 ADD COLUMN processing_profile_sha256 text CHECK (processing_profile_sha256 ~ '^[a-f0-9]{64}$'),
 ADD COLUMN parse_manifest_ref text CHECK (length(parse_manifest_ref) BETWEEN 1 AND 2048),
 ADD COLUMN parse_manifest_sha256 text CHECK (parse_manifest_sha256 ~ '^[a-f0-9]{64}$'),
 ADD COLUMN parse_manifest_size_bytes bigint CHECK (parse_manifest_size_bytes BETWEEN 1 AND 33554432),
 ADD COLUMN normalized_ref text CHECK (length(normalized_ref) BETWEEN 1 AND 2048),
 ADD COLUMN normalized_artifact_sha256 text CHECK (normalized_artifact_sha256 ~ '^[a-f0-9]{64}$'),
 ADD COLUMN normalized_size_bytes bigint CHECK (normalized_size_bytes BETWEEN 1 AND 33554432),
 ADD COLUMN normalized_text_sha256 text CHECK (normalized_text_sha256 ~ '^[a-f0-9]{64}$'),
 ADD COLUMN parse_activated_at timestamptz,
 ADD CONSTRAINT processing_profile_shape CHECK ((
   (processing_profile IS NULL AND processing_profile_sha256 IS NULL AND intake_contract_version IS DISTINCT FROM '2.0')
   OR (intake_contract_version='2.0' AND receipt_phase IS NOT NULL AND processing_profile IS NOT NULL
       AND processing_profile_sha256 IS NOT NULL AND jsonb_typeof(processing_profile)='object'
       AND octet_length(processing_profile::text)<=65536)
 ) IS TRUE),
 ADD CONSTRAINT parse_artifact_group CHECK (num_nonnulls(parse_manifest_ref,parse_manifest_sha256,
   parse_manifest_size_bytes,normalized_ref,normalized_artifact_sha256,normalized_size_bytes,
   normalized_text_sha256,parse_activated_at) IN (0,8));

ALTER TABLE runtime.jobs
 ADD COLUMN ingest_authority_ciphertext bytea,
 ADD COLUMN ingest_authority_key_id text,
 ADD COLUMN ingest_authority_issued_at timestamptz,
 ADD COLUMN ingest_authority_expires_at timestamptz,
 ADD COLUMN ingest_payload_sha256 text,
 ADD COLUMN ingest_payload_size_bytes bigint,
 ADD CONSTRAINT ingest_authority_shape CHECK ((
   num_nonnulls(ingest_authority_ciphertext,ingest_authority_key_id,ingest_authority_issued_at,
     ingest_authority_expires_at,ingest_payload_sha256,ingest_payload_size_bytes)=0
   OR (num_nonnulls(ingest_authority_ciphertext,ingest_authority_key_id,ingest_authority_issued_at,
     ingest_authority_expires_at,ingest_payload_sha256,ingest_payload_size_bytes)=6
     AND job_type='ingest' AND run_id IS NULL AND payload_ref IS NOT NULL
     AND octet_length(ingest_authority_ciphertext) BETWEEN 28 AND 16384
     AND length(ingest_authority_key_id) BETWEEN 1 AND 128
     AND ingest_payload_sha256 ~ '^[a-f0-9]{64}$' AND ingest_payload_size_bytes BETWEEN 1 AND 33554432
     AND ingest_authority_issued_at < ingest_authority_expires_at
     AND ingest_authority_expires_at <= ingest_authority_issued_at+interval '900 seconds')
 ) IS TRUE);

ALTER TABLE knowledge.ingestion_jobs
 ADD COLUMN processing_error_ref text CHECK (length(processing_error_ref) BETWEEN 1 AND 2048),
 ADD COLUMN processing_error_sha256 text CHECK (processing_error_sha256 ~ '^[a-f0-9]{64}$'),
 ADD COLUMN processing_error_size_bytes bigint CHECK (processing_error_size_bytes BETWEEN 1 AND 33554432),
 ADD CONSTRAINT processing_error_group CHECK (
   num_nonnulls(processing_error_ref,processing_error_sha256,processing_error_size_bytes) IN (0,3));

CREATE FUNCTION knowledge.require_parse_fence(t uuid,w uuid,v uuid) RETURNS void LANGUAGE plpgsql
SET search_path=pg_catalog,knowledge,runtime,pg_temp AS $$
DECLARE valid boolean;
BEGIN
 -- Caller acquires IAM/base/document/version/ingestion locks before the queue.
 PERFORM j.id FROM runtime.jobs j JOIN knowledge.ingestion_jobs i
   ON (i.tenant_id,i.workspace_id,i.runtime_job_id)=(j.tenant_id,j.workspace_id,j.id)
 WHERE (i.tenant_id,i.workspace_id,i.document_version_id)=(t,w,v)
   AND i.id=(SELECT initial_ingestion_job_id FROM knowledge.document_versions
     WHERE (tenant_id,workspace_id,id)=(t,w,v)) FOR UPDATE OF j;
 SELECT EXISTS(SELECT 1 FROM runtime.jobs j JOIN knowledge.ingestion_jobs i
   ON (i.tenant_id,i.workspace_id,i.runtime_job_id)=(j.tenant_id,j.workspace_id,j.id)
   JOIN knowledge.document_versions d ON (d.tenant_id,d.workspace_id,d.id)=(i.tenant_id,i.workspace_id,i.document_version_id)
 WHERE (d.tenant_id,d.workspace_id,d.id)=(t,w,v) AND d.initial_ingestion_job_id=i.id
   AND d.intake_contract_version='2.0' AND j.job_type='ingest' AND j.run_id IS NULL
   AND j.ingest_authority_ciphertext IS NOT NULL AND j.status='leased'
   AND j.ingest_authority_expires_at>clock_timestamp()
   AND j.leased_until>clock_timestamp()
   AND j.id::text=current_setting('app.ingest_job',true)
   AND j.leased_by=current_setting('app.ingest_worker',true)
   AND j.lease_token::text=current_setting('app.ingest_token',true)
   AND j.attempt::text=current_setting('app.ingest_attempt',true)) INTO valid;
 IF NOT valid THEN RAISE EXCEPTION 'Current parse lease required' USING ERRCODE='23514'; END IF;
END $$;

CREATE FUNCTION knowledge.guard_processing_version() RETURNS trigger LANGUAGE plpgsql
SET search_path=pg_catalog,knowledge,runtime,pg_temp AS $$
DECLARE prefix text; j uuid;
BEGIN
 IF TG_OP='UPDATE' THEN
   IF OLD.intake_contract_version='2.0' AND
     (NEW.tenant_id,NEW.workspace_id,NEW.id,NEW.document_id,NEW.object_key,NEW.checksum_sha256)
     IS DISTINCT FROM (OLD.tenant_id,OLD.workspace_id,OLD.id,OLD.document_id,OLD.object_key,OLD.checksum_sha256) THEN
     RAISE EXCEPTION 'V2 source identity immutable' USING ERRCODE='23514';
   END IF;
   IF (NEW.intake_contract_version,NEW.processing_profile,NEW.processing_profile_sha256)
      IS DISTINCT FROM (OLD.intake_contract_version,OLD.processing_profile,OLD.processing_profile_sha256) THEN
     RAISE EXCEPTION 'Processing profile immutable from reservation' USING ERRCODE='23514';
   END IF;
   IF OLD.parse_manifest_ref IS NOT NULL AND
      (NEW.parse_manifest_ref,NEW.parse_manifest_sha256,NEW.parse_manifest_size_bytes,
       NEW.normalized_ref,NEW.normalized_artifact_sha256,NEW.normalized_size_bytes,
       NEW.normalized_text_sha256,NEW.parse_activated_at)
      IS DISTINCT FROM (OLD.parse_manifest_ref,OLD.parse_manifest_sha256,OLD.parse_manifest_size_bytes,
       OLD.normalized_ref,OLD.normalized_artifact_sha256,OLD.normalized_size_bytes,
       OLD.normalized_text_sha256,OLD.parse_activated_at) THEN
     RAISE EXCEPTION 'Activated parse immutable' USING ERRCODE='23514';
   END IF;
 END IF;
 IF NEW.parse_manifest_ref IS NOT NULL AND (TG_OP='INSERT' OR OLD.parse_manifest_ref IS NULL) THEN
   IF TG_OP='INSERT' OR NEW.intake_contract_version IS DISTINCT FROM '2.0'
      OR NEW.status <> 'ingesting' OR NEW.processing_profile IS NULL
      OR NEW.receipt_phase IS DISTINCT FROM 'accepted'
      OR EXISTS(SELECT 1 FROM knowledge.documents WHERE (tenant_id,workspace_id,id)=
          (NEW.tenant_id,NEW.workspace_id,NEW.document_id) AND deleted_at IS NOT NULL) THEN
     RAISE EXCEPTION 'Parse activation not allowed' USING ERRCODE='23514';
   END IF;
   PERFORM knowledge.require_parse_fence(NEW.tenant_id,NEW.workspace_id,NEW.id);
   SELECT runtime_job_id INTO j FROM knowledge.ingestion_jobs WHERE
     (tenant_id,workspace_id,id)=(NEW.tenant_id,NEW.workspace_id,NEW.initial_ingestion_job_id);
   prefix='tenants/'||NEW.tenant_id||'/workspaces/'||NEW.workspace_id||'/knowledge/'||NEW.base_id||'/'||NEW.document_id||'/'||NEW.id
     ||'/processing/'||NEW.processing_profile_sha256||'/jobs/'||j||'/attempts/'||current_setting('app.ingest_token',true)||'/';
   IF NEW.normalized_ref IS DISTINCT FROM prefix||NEW.normalized_artifact_sha256||'.json'
      OR NEW.parse_manifest_ref IS DISTINCT FROM prefix||NEW.parse_manifest_sha256||'.json' THEN
     RAISE EXCEPTION 'Attempt artifact reference mismatch' USING ERRCODE='23514';
   END IF;
 END IF;
 RETURN NEW;
END $$;
CREATE TRIGGER processing_version_guard BEFORE INSERT OR UPDATE ON knowledge.document_versions
 FOR EACH ROW EXECUTE FUNCTION knowledge.guard_processing_version();

CREATE FUNCTION runtime.guard_ingest_envelope() RETURNS trigger LANGUAGE plpgsql
SET search_path=pg_catalog,runtime,pg_temp AS $$
BEGIN
 IF TG_OP='DELETE' THEN
   IF OLD.ingest_authority_ciphertext IS NOT NULL THEN
     RAISE EXCEPTION 'Ingest authority retained' USING ERRCODE='23514';
   END IF;
   RETURN OLD;
 END IF;
 IF TG_OP='UPDATE' AND
   (NEW.ingest_authority_ciphertext,NEW.ingest_authority_key_id,NEW.ingest_authority_issued_at,
    NEW.ingest_authority_expires_at,NEW.ingest_payload_sha256,NEW.ingest_payload_size_bytes)
   IS DISTINCT FROM
   (OLD.ingest_authority_ciphertext,OLD.ingest_authority_key_id,OLD.ingest_authority_issued_at,
    OLD.ingest_authority_expires_at,OLD.ingest_payload_sha256,OLD.ingest_payload_size_bytes) THEN
   RAISE EXCEPTION 'Ingest authority insert only' USING ERRCODE='23514';
 END IF;
 IF TG_OP='UPDATE' AND OLD.ingest_authority_ciphertext IS NOT NULL AND
   (NEW.tenant_id,NEW.workspace_id,NEW.id,NEW.run_id,NEW.job_type,NEW.payload_ref,NEW.created_at,NEW.max_attempts)
   IS DISTINCT FROM
   (OLD.tenant_id,OLD.workspace_id,OLD.id,OLD.run_id,OLD.job_type,OLD.payload_ref,OLD.created_at,OLD.max_attempts) THEN
   RAISE EXCEPTION 'Ingest queue identity immutable' USING ERRCODE='23514';
 END IF;
 RETURN NEW;
END $$;
CREATE TRIGGER ingest_envelope_guard BEFORE UPDATE OR DELETE ON runtime.jobs
 FOR EACH ROW EXECUTE FUNCTION runtime.guard_ingest_envelope();

CREATE FUNCTION knowledge.check_processing_association() RETURNS trigger LANGUAGE plpgsql
SET search_path=pg_catalog,knowledge,runtime,pg_temp AS $$
DECLARE t uuid; w uuid; j_id uuid;
BEGIN
 t=NEW.tenant_id; w=NEW.workspace_id;
 IF TG_TABLE_SCHEMA='runtime' THEN j_id=NEW.id;
 ELSIF TG_TABLE_NAME='ingestion_jobs' THEN j_id=NEW.runtime_job_id;
 ELSE SELECT runtime_job_id INTO j_id FROM knowledge.ingestion_jobs
   WHERE (tenant_id,workspace_id,id)=(t,w,NEW.initial_ingestion_job_id); END IF;
 IF EXISTS(SELECT 1 FROM runtime.jobs WHERE (tenant_id,workspace_id,id)=(t,w,j_id)
     AND ingest_authority_ciphertext IS NOT NULL) AND NOT EXISTS(
   SELECT 1 FROM runtime.jobs j JOIN knowledge.ingestion_jobs i
     ON (i.tenant_id,i.workspace_id,i.runtime_job_id)=(j.tenant_id,j.workspace_id,j.id)
   JOIN knowledge.document_versions v ON (v.tenant_id,v.workspace_id,v.id)=(i.tenant_id,i.workspace_id,i.document_version_id)
   WHERE (j.tenant_id,j.workspace_id,j.id)=(t,w,j_id) AND v.initial_ingestion_job_id=i.id
     AND v.intake_contract_version='2.0' AND v.receipt_phase='accepted'
     AND v.processing_profile IS NOT NULL AND v.processing_profile_sha256 IS NOT NULL
     AND j.payload_ref='tenants/'||t||'/workspaces/'||w||'/knowledge/'||v.base_id||'/'||v.document_id||'/'||v.id||'/job/'||j.ingest_payload_sha256||'.json'
 ) THEN RAISE EXCEPTION 'Invalid processing association' USING ERRCODE='23514'; END IF;
 IF TG_TABLE_NAME='document_versions' THEN
   IF NEW.intake_contract_version='2.0' AND NEW.receipt_phase='accepted'
     AND NOT EXISTS(SELECT 1 FROM runtime.jobs WHERE (tenant_id,workspace_id,id)=(t,w,j_id)
       AND ingest_authority_ciphertext IS NOT NULL) THEN
     RAISE EXCEPTION 'V2 requires insert-time grant' USING ERRCODE='23514';
   END IF;
 END IF;
 RETURN NULL;
END $$;
CREATE CONSTRAINT TRIGGER processing_job_association AFTER INSERT OR UPDATE ON runtime.jobs
 DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION knowledge.check_processing_association();
CREATE CONSTRAINT TRIGGER processing_ingestion_association AFTER INSERT OR UPDATE ON knowledge.ingestion_jobs
 DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION knowledge.check_processing_association();
CREATE CONSTRAINT TRIGGER processing_version_association AFTER INSERT OR UPDATE ON knowledge.document_versions
 DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION knowledge.check_processing_association();

CREATE FUNCTION knowledge.guard_processing_chunk() RETURNS trigger LANGUAGE plpgsql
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
 IF v.intake_contract_version='2.0' THEN
   IF TG_OP <> 'INSERT' OR v.parse_manifest_ref IS NOT NULL THEN
     RAISE EXCEPTION 'Processing chunks immutable' USING ERRCODE='23514';
   END IF;
   PERFORM knowledge.require_parse_fence(v.tenant_id,v.workspace_id,v.id);
 END IF;
 IF TG_OP='DELETE' THEN RETURN OLD; END IF;
 RETURN NEW;
END $$;
CREATE TRIGGER processing_chunk_guard BEFORE INSERT OR UPDATE OR DELETE ON knowledge.chunks
 FOR EACH ROW EXECUTE FUNCTION knowledge.guard_processing_chunk();

CREATE FUNCTION knowledge.check_processing_chunk_activation() RETURNS trigger LANGUAGE plpgsql
SET search_path=pg_catalog,knowledge,pg_temp AS $$ BEGIN
 IF EXISTS(SELECT 1 FROM knowledge.document_versions WHERE
   (tenant_id,workspace_id,id)=(NEW.tenant_id,NEW.workspace_id,NEW.document_version_id)
   AND intake_contract_version='2.0' AND parse_manifest_ref IS NULL) THEN
   RAISE EXCEPTION 'Chunks require atomic parse activation' USING ERRCODE='23514';
 END IF;
 RETURN NULL;
END $$;
CREATE CONSTRAINT TRIGGER processing_chunk_activation AFTER INSERT OR UPDATE ON knowledge.chunks
 DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION knowledge.check_processing_chunk_activation();

CREATE FUNCTION knowledge.guard_processing_error() RETURNS trigger LANGUAGE plpgsql
SET search_path=pg_catalog,knowledge,pg_temp AS $$ BEGIN
 IF OLD.status IN ('failed','succeeded') AND
   (NEW.status,NEW.error_code,NEW.finished_at,NEW.processing_error_ref,NEW.processing_error_sha256,NEW.processing_error_size_bytes)
   IS DISTINCT FROM (OLD.status,OLD.error_code,OLD.finished_at,OLD.processing_error_ref,OLD.processing_error_sha256,OLD.processing_error_size_bytes) THEN
   RAISE EXCEPTION 'Terminal processing outcome immutable' USING ERRCODE='23514';
 END IF;
 RETURN NEW;
END $$;
CREATE TRIGGER processing_error_guard BEFORE UPDATE ON knowledge.ingestion_jobs
 FOR EACH ROW EXECUTE FUNCTION knowledge.guard_processing_error();
COMMIT;
