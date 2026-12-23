-- KN-F-LIFECYCLE-001 rev1.0 F6. Immutable receipt plus one active retry successor.
BEGIN;
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '60s';

ALTER TABLE knowledge.ingestion_jobs
 ADD COLUMN predecessor_job_id uuid,
 ADD COLUMN retry_actor_id uuid REFERENCES iam.users(id),
 ADD COLUMN retry_key text CHECK (retry_key ~ '^[A-Za-z0-9_-]{16,128}$'),
 ADD COLUMN retry_request_sha256 text CHECK (retry_request_sha256 ~ '^[a-f0-9]{64}$'),
 ADD COLUMN retry_expected_revision bigint CHECK (retry_expected_revision > 0),
 ADD CONSTRAINT knowledge_retry_intent CHECK (
     num_nonnulls(predecessor_job_id,retry_actor_id,retry_key,retry_request_sha256,retry_expected_revision) IN (0,5)
     AND predecessor_job_id IS DISTINCT FROM id
 ),
 ADD CONSTRAINT knowledge_retry_predecessor FOREIGN KEY (tenant_id,workspace_id,predecessor_job_id,document_version_id)
   REFERENCES knowledge.ingestion_jobs(tenant_id,workspace_id,id,document_version_id);
CREATE UNIQUE INDEX knowledge_one_manual_successor ON knowledge.ingestion_jobs(tenant_id,workspace_id,document_version_id)
 WHERE predecessor_job_id IS NOT NULL;
CREATE UNIQUE INDEX knowledge_retry_key ON knowledge.ingestion_jobs(tenant_id,workspace_id,document_version_id,retry_key)
 WHERE retry_key IS NOT NULL;

ALTER TABLE knowledge.document_versions
 ADD COLUMN active_ingestion_job_id uuid,
 ADD CONSTRAINT knowledge_active_ingestion_fk FOREIGN KEY (tenant_id,workspace_id,active_ingestion_job_id,id)
   REFERENCES knowledge.ingestion_jobs(tenant_id,workspace_id,id,document_version_id)
   DEFERRABLE INITIALLY DEFERRED;
UPDATE knowledge.document_versions SET active_ingestion_job_id=initial_ingestion_job_id
 WHERE initial_ingestion_job_id IS NOT NULL;

CREATE OR REPLACE FUNCTION knowledge.require_parse_fence(t uuid,w uuid,v uuid) RETURNS void LANGUAGE plpgsql
SET search_path=pg_catalog,knowledge,runtime,pg_temp AS $$
DECLARE valid boolean;
BEGIN
 -- Caller acquires IAM/base/document/version/ingestion locks before the queue.
 PERFORM j.id FROM runtime.jobs j JOIN knowledge.ingestion_jobs i
   ON (i.tenant_id,i.workspace_id,i.runtime_job_id)=(j.tenant_id,j.workspace_id,j.id)
 WHERE (i.tenant_id,i.workspace_id,i.document_version_id)=(t,w,v)
   AND i.id=(SELECT COALESCE(active_ingestion_job_id,initial_ingestion_job_id) FROM knowledge.document_versions
     WHERE (tenant_id,workspace_id,id)=(t,w,v)) FOR UPDATE OF j;
 SELECT EXISTS(SELECT 1 FROM runtime.jobs j JOIN knowledge.ingestion_jobs i
   ON (i.tenant_id,i.workspace_id,i.runtime_job_id)=(j.tenant_id,j.workspace_id,j.id)
   JOIN knowledge.document_versions d ON (d.tenant_id,d.workspace_id,d.id)=(i.tenant_id,i.workspace_id,i.document_version_id)
 WHERE (d.tenant_id,d.workspace_id,d.id)=(t,w,v) AND COALESCE(d.active_ingestion_job_id,d.initial_ingestion_job_id)=i.id
   AND EXISTS (SELECT 1 FROM knowledge.documents doc
     WHERE (doc.tenant_id,doc.workspace_id,doc.id)=(d.tenant_id,d.workspace_id,d.document_id)
       AND doc.deleted_at IS NULL)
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

CREATE OR REPLACE FUNCTION knowledge.guard_processing_version() RETURNS trigger LANGUAGE plpgsql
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
   IF NEW.active_ingestion_job_id IS DISTINCT FROM OLD.active_ingestion_job_id
     AND NOT (OLD.active_ingestion_job_id IS NULL AND NEW.active_ingestion_job_id=NEW.initial_ingestion_job_id)
     AND NOT EXISTS (
       SELECT 1 FROM knowledge.ingestion_jobs i JOIN runtime.jobs j
         ON (j.tenant_id,j.workspace_id,j.id)=(i.tenant_id,i.workspace_id,i.runtime_job_id)
       WHERE (i.tenant_id,i.workspace_id,i.document_version_id,i.id)=
         (NEW.tenant_id,NEW.workspace_id,NEW.id,NEW.active_ingestion_job_id)
         AND i.predecessor_job_id=COALESCE(OLD.active_ingestion_job_id,OLD.initial_ingestion_job_id)
         AND i.status='queued' AND j.status='queued'
         AND OLD.status='failed' AND NEW.status='draft'
     ) THEN
     RAISE EXCEPTION 'Invalid ingest successor activation' USING ERRCODE='23514';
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
     (tenant_id,workspace_id,id)=(NEW.tenant_id,NEW.workspace_id,COALESCE(NEW.active_ingestion_job_id,NEW.initial_ingestion_job_id));
   prefix='tenants/'||NEW.tenant_id||'/workspaces/'||NEW.workspace_id||'/knowledge/'||NEW.base_id||'/'||NEW.document_id||'/'||NEW.id
     ||'/processing/'||NEW.processing_profile_sha256||'/jobs/'||j||'/attempts/'||current_setting('app.ingest_token',true)||'/';
   IF NEW.normalized_ref IS DISTINCT FROM prefix||NEW.normalized_artifact_sha256||'.json'
      OR NEW.parse_manifest_ref IS DISTINCT FROM prefix||NEW.parse_manifest_sha256||'.json' THEN
     RAISE EXCEPTION 'Attempt artifact reference mismatch' USING ERRCODE='23514';
   END IF;
 END IF;
 RETURN NEW;
END $$;

CREATE OR REPLACE FUNCTION knowledge.check_processing_association() RETURNS trigger LANGUAGE plpgsql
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
   WHERE (j.tenant_id,j.workspace_id,j.id)=(t,w,j_id) AND (v.initial_ingestion_job_id=i.id OR (v.active_ingestion_job_id=i.id AND i.predecessor_job_id=v.initial_ingestion_job_id))
     AND v.intake_contract_version='2.0' AND v.receipt_phase='accepted'
     AND v.processing_profile IS NOT NULL AND v.processing_profile_sha256 IS NOT NULL
     AND j.payload_ref='tenants/'||t||'/workspaces/'||w||'/knowledge/'||v.base_id||'/'||v.document_id||'/'||v.id||'/job/'||j.ingest_payload_sha256||'.json'
 ) THEN RAISE EXCEPTION 'Invalid processing association' USING ERRCODE='23514'; END IF;
 IF TG_TABLE_NAME='document_versions' THEN
   IF NEW.active_ingestion_job_id IS NOT NULL AND NEW.active_ingestion_job_id IS DISTINCT FROM NEW.initial_ingestion_job_id
     AND NOT EXISTS (
       SELECT 1 FROM knowledge.ingestion_jobs i JOIN runtime.jobs j
         ON (j.tenant_id,j.workspace_id,j.id)=(i.tenant_id,i.workspace_id,i.runtime_job_id)
       WHERE (i.tenant_id,i.workspace_id,i.document_version_id,i.id)=
         (t,w,NEW.id,NEW.active_ingestion_job_id)
         AND i.predecessor_job_id=NEW.initial_ingestion_job_id AND j.ingest_authority_ciphertext IS NOT NULL
     ) THEN RAISE EXCEPTION 'Successor requires insert-time grant' USING ERRCODE='23514'; END IF;
   IF NEW.intake_contract_version='2.0' AND NEW.receipt_phase='accepted'
     AND NOT EXISTS(SELECT 1 FROM runtime.jobs WHERE (tenant_id,workspace_id,id)=(t,w,j_id)
       AND ingest_authority_ciphertext IS NOT NULL) THEN
     RAISE EXCEPTION 'V2 requires insert-time grant' USING ERRCODE='23514';
   END IF;
 END IF;
 RETURN NULL;
END $$;

CREATE OR REPLACE FUNCTION knowledge.guard_intake_job() RETURNS trigger LANGUAGE plpgsql
SET search_path=pg_catalog,knowledge,pg_temp AS $$ BEGIN
    IF TG_OP='INSERT' AND NEW.runtime_job_id IS NULL THEN
        RAISE EXCEPTION 'New ingestion needs runtime queue identity' USING ERRCODE='23514';
    END IF;
    IF TG_OP='UPDATE' AND (NEW.runtime_job_id,NEW.document_version_id,NEW.tenant_id,NEW.workspace_id,NEW.id)
        IS DISTINCT FROM (OLD.runtime_job_id,OLD.document_version_id,OLD.tenant_id,OLD.workspace_id,OLD.id) THEN
        RAISE EXCEPTION 'Ingestion job identity immutable' USING ERRCODE='23514';
    END IF;
    IF TG_OP='UPDATE' AND
      (NEW.predecessor_job_id,NEW.retry_actor_id,NEW.retry_key,NEW.retry_request_sha256,NEW.retry_expected_revision)
      IS DISTINCT FROM
      (OLD.predecessor_job_id,OLD.retry_actor_id,OLD.retry_key,OLD.retry_request_sha256,OLD.retry_expected_revision)
    THEN RAISE EXCEPTION 'Retry intent immutable' USING ERRCODE='23514'; END IF;
    RETURN NEW;
END $$;
COMMIT;
