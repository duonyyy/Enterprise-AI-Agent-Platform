-- KN-08A-ENTRY rev1.1 / 08-B. Forward-only; no new domain table, role or status.
BEGIN;
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '60s';
SET LOCAL TIME ZONE 'UTC';

DO $$ BEGIN
    IF EXISTS (
        SELECT 1 FROM knowledge.ingestion_jobs
        WHERE status IN ('queued','running')
        GROUP BY tenant_id, workspace_id, document_version_id HAVING count(*) > 1
    ) THEN
        RAISE EXCEPTION 'Ambiguous legacy active ingestion jobs' USING ERRCODE = '23505';
    END IF;
END $$;

ALTER TABLE knowledge.bases ADD COLUMN revision bigint NOT NULL DEFAULT 1 CHECK (revision > 0);
ALTER TABLE knowledge.documents
    ADD COLUMN revision bigint NOT NULL DEFAULT 1 CHECK (revision > 0),
    ADD COLUMN deletion_epoch bigint NOT NULL DEFAULT 0 CHECK (deletion_epoch >= 0),
    ADD CONSTRAINT documents_base_identity UNIQUE (tenant_id,workspace_id,id,base_id);

ALTER TABLE knowledge.document_versions
    ADD COLUMN base_id uuid,
    ADD COLUMN upload_key text CHECK (upload_key ~ '^[A-Za-z0-9_-]{16,128}$'),
    ADD COLUMN request_sha256 text CHECK (request_sha256 ~ '^[a-f0-9]{64}$'),
    ADD COLUMN uploader_id uuid REFERENCES iam.users(id),
    ADD COLUMN upload_metadata jsonb CHECK (jsonb_typeof(upload_metadata) = 'object' AND octet_length(upload_metadata::text) <= 16384),
    ADD COLUMN admission_plan jsonb CHECK (jsonb_typeof(admission_plan) = 'object' AND octet_length(admission_plan::text) <= 65536),
    ADD COLUMN profile_sha256 text CHECK (profile_sha256 ~ '^[a-f0-9]{64}$'),
    ADD COLUMN format_profile_id text CHECK (length(format_profile_id) BETWEEN 1 AND 128),
    ADD COLUMN file_size_bytes bigint CHECK (file_size_bytes BETWEEN 1 AND 26214400),
    ADD COLUMN receipt_phase text CHECK (receipt_phase IN ('reserved','accepted','unknown','failed','expired')),
    ADD COLUMN reservation_token uuid,
    ADD COLUMN reservation_until timestamptz,
    ADD COLUMN accepted_at timestamptz,
    ADD COLUMN receipt_terminal_at timestamptz,
    ADD COLUMN receipt_expires_at timestamptz,
    ADD COLUMN receipt_error_code text CHECK (receipt_error_code IN ('backend_unavailable','checksum_mismatch','mime_mismatch','invalid_encoding','empty_document','corrupt_document','unsupported_content','parser_limit','authority_denied','document_deleted','receipt_expired')),
    ADD COLUMN detected_mime text CHECK (length(detected_mime) BETWEEN 1 AND 128),
    ADD COLUMN intake_ref text CHECK (length(intake_ref) BETWEEN 1 AND 2048),
    ADD COLUMN intake_sha256 text CHECK (intake_sha256 ~ '^[a-f0-9]{64}$'),
    ADD COLUMN intake_size_bytes bigint CHECK (intake_size_bytes BETWEEN 1 AND 33554432),
    ADD COLUMN initial_ingestion_job_id uuid;

UPDATE knowledge.document_versions v SET base_id = d.base_id
FROM knowledge.documents d
WHERE d.tenant_id=v.tenant_id AND d.workspace_id=v.workspace_id AND d.id=v.document_id;
ALTER TABLE knowledge.document_versions
    ALTER COLUMN base_id SET NOT NULL,
    ADD CONSTRAINT versions_document_base_fk FOREIGN KEY (tenant_id,workspace_id,document_id,base_id)
        REFERENCES knowledge.documents(tenant_id,workspace_id,id,base_id),
    ADD CONSTRAINT upload_scoped_key UNIQUE (tenant_id,workspace_id,base_id,upload_key),
    ADD CONSTRAINT intake_identity_complete CHECK (
        (receipt_phase IS NULL AND upload_key IS NULL AND request_sha256 IS NULL AND uploader_id IS NULL
         AND upload_metadata IS NULL AND admission_plan IS NULL AND profile_sha256 IS NULL
         AND format_profile_id IS NULL AND file_size_bytes IS NULL AND reservation_token IS NULL
         AND reservation_until IS NULL)
        OR (receipt_phase IS NOT NULL AND upload_key IS NOT NULL AND request_sha256 IS NOT NULL
         AND uploader_id IS NOT NULL AND upload_metadata IS NOT NULL AND admission_plan IS NOT NULL
         AND profile_sha256 IS NOT NULL AND format_profile_id IS NOT NULL AND file_size_bytes IS NOT NULL
         AND reservation_token IS NOT NULL AND reservation_until IS NOT NULL)
    ),
    ADD CONSTRAINT receipt_phase_fields CHECK ((
        (receipt_phase IS NULL AND accepted_at IS NULL AND receipt_terminal_at IS NULL
         AND receipt_expires_at IS NULL AND receipt_error_code IS NULL AND detected_mime IS NULL
         AND intake_ref IS NULL AND intake_sha256 IS NULL AND intake_size_bytes IS NULL AND initial_ingestion_job_id IS NULL)
        OR (receipt_phase IN ('reserved','unknown') AND accepted_at IS NULL AND receipt_terminal_at IS NULL
         AND receipt_expires_at IS NULL AND detected_mime IS NULL AND intake_ref IS NULL
         AND intake_sha256 IS NULL AND intake_size_bytes IS NULL AND initial_ingestion_job_id IS NULL
         AND ((receipt_phase='reserved' AND receipt_error_code IS NULL)
              OR (receipt_phase='unknown' AND receipt_error_code IS NOT NULL AND receipt_error_code='backend_unavailable')))
        OR (receipt_phase='accepted' AND accepted_at IS NOT NULL AND receipt_terminal_at IS NOT NULL
         AND accepted_at=receipt_terminal_at AND receipt_expires_at IS NOT NULL
         AND receipt_expires_at=receipt_terminal_at+interval '30 days'
         AND receipt_error_code IS NULL AND detected_mime IS NOT NULL AND intake_ref IS NOT NULL
         AND intake_sha256 IS NOT NULL AND intake_size_bytes IS NOT NULL AND initial_ingestion_job_id IS NOT NULL)
        OR (receipt_phase IN ('failed','expired') AND accepted_at IS NULL AND receipt_terminal_at IS NOT NULL
         AND receipt_expires_at IS NOT NULL AND receipt_expires_at=receipt_terminal_at+interval '30 days'
         AND receipt_error_code IS NOT NULL AND (receipt_phase<>'expired' OR receipt_error_code='receipt_expired')
         AND detected_mime IS NULL AND intake_ref IS NULL AND intake_sha256 IS NULL
         AND intake_size_bytes IS NULL AND initial_ingestion_job_id IS NULL)
    ) IS TRUE);

ALTER TABLE knowledge.ingestion_jobs
    ADD COLUMN runtime_job_id uuid,
    ADD CONSTRAINT ingestion_runtime_identity UNIQUE (tenant_id,workspace_id,runtime_job_id),
    ADD CONSTRAINT ingestion_version_identity UNIQUE (tenant_id,workspace_id,id,document_version_id),
    ADD CONSTRAINT ingestion_runtime_fk FOREIGN KEY (tenant_id,workspace_id,runtime_job_id)
        REFERENCES runtime.jobs(tenant_id,workspace_id,id);
CREATE UNIQUE INDEX ingestion_one_active ON knowledge.ingestion_jobs(tenant_id,workspace_id,document_version_id)
    WHERE status IN ('queued','running');
ALTER TABLE knowledge.document_versions ADD CONSTRAINT receipt_initial_job_fk
    FOREIGN KEY (tenant_id,workspace_id,initial_ingestion_job_id,id)
    REFERENCES knowledge.ingestion_jobs(tenant_id,workspace_id,id,document_version_id)
    DEFERRABLE INITIALLY DEFERRED;

CREATE FUNCTION knowledge.guard_intake_receipt() RETURNS trigger LANGUAGE plpgsql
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
CREATE TRIGGER intake_receipt_guard BEFORE INSERT OR UPDATE OR DELETE ON knowledge.document_versions
    FOR EACH ROW EXECUTE FUNCTION knowledge.guard_intake_receipt();

CREATE FUNCTION knowledge.guard_intake_job() RETURNS trigger LANGUAGE plpgsql
SET search_path=pg_catalog,knowledge,pg_temp AS $$ BEGIN
    IF TG_OP='INSERT' AND NEW.runtime_job_id IS NULL THEN
        RAISE EXCEPTION 'New ingestion needs runtime queue identity' USING ERRCODE='23514';
    END IF;
    IF TG_OP='UPDATE' AND (NEW.runtime_job_id,NEW.document_version_id,NEW.tenant_id,NEW.workspace_id,NEW.id)
        IS DISTINCT FROM (OLD.runtime_job_id,OLD.document_version_id,OLD.tenant_id,OLD.workspace_id,OLD.id) THEN
        RAISE EXCEPTION 'Ingestion job identity immutable' USING ERRCODE='23514';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER intake_job_guard BEFORE INSERT OR UPDATE ON knowledge.ingestion_jobs
    FOR EACH ROW EXECUTE FUNCTION knowledge.guard_intake_job();

CREATE FUNCTION knowledge.check_accepted_intake_job() RETURNS trigger LANGUAGE plpgsql
SET search_path=pg_catalog,knowledge,runtime,pg_temp AS $$ BEGIN
    IF NEW.receipt_phase='accepted' AND NOT EXISTS (
        SELECT 1 FROM knowledge.ingestion_jobs i JOIN runtime.jobs j
          ON (j.tenant_id,j.workspace_id,j.id)=(i.tenant_id,i.workspace_id,i.runtime_job_id)
        WHERE (i.tenant_id,i.workspace_id,i.id,i.document_version_id)=
              (NEW.tenant_id,NEW.workspace_id,NEW.initial_ingestion_job_id,NEW.id)
          AND j.job_type='ingest' AND j.run_id IS NULL AND j.payload_ref IS NOT NULL
    ) THEN RAISE EXCEPTION 'Accepted intake missing queue link' USING ERRCODE='23514'; END IF;
    RETURN NULL;
END $$;
CREATE CONSTRAINT TRIGGER accepted_intake_job AFTER INSERT OR UPDATE ON knowledge.document_versions
    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION knowledge.check_accepted_intake_job();

CREATE FUNCTION knowledge.guard_document_identity() RETURNS trigger LANGUAGE plpgsql
SET search_path=pg_catalog,knowledge,pg_temp AS $$ BEGIN
    IF (NEW.tenant_id,NEW.workspace_id,NEW.id,NEW.base_id,NEW.created_at)
        IS DISTINCT FROM (OLD.tenant_id,OLD.workspace_id,OLD.id,OLD.base_id,OLD.created_at) THEN
        RAISE EXCEPTION 'Document identity immutable' USING ERRCODE='23514';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER document_identity_guard BEFORE UPDATE ON knowledge.documents
    FOR EACH ROW EXECUTE FUNCTION knowledge.guard_document_identity();
COMMIT;
