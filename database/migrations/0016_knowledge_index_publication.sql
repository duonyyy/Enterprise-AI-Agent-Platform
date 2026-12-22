-- KN-D-DELTA rev1.0 D1-D3. Forward-only; no new tables, roles or statuses.
BEGIN;

ALTER TABLE knowledge.document_versions
 ADD COLUMN index_plan jsonb,
 ADD COLUMN index_plan_sha256 text CHECK (index_plan_sha256 ~ '^[a-f0-9]{64}$'),
 ADD COLUMN index_proof jsonb,
 ADD COLUMN index_verified_sha256 text CHECK (index_verified_sha256 ~ '^[a-f0-9]{64}$'),
 ADD COLUMN index_verified_at timestamptz,
 ADD COLUMN index_artifact_ref text CHECK (length(index_artifact_ref) BETWEEN 1 AND 2048),
 ADD COLUMN index_artifact_sha256 text CHECK (index_artifact_sha256 ~ '^[a-f0-9]{64}$'),
 ADD COLUMN index_artifact_size_bytes bigint CHECK (index_artifact_size_bytes BETWEEN 1 AND 33554432),
 ADD CONSTRAINT index_plan_group CHECK (num_nonnulls(index_plan,index_plan_sha256) IN (0,2)),
 ADD CONSTRAINT index_proof_group CHECK
  (num_nonnulls(index_proof,index_verified_sha256,index_verified_at,index_artifact_ref,
               index_artifact_sha256,index_artifact_size_bytes) IN (0,6));

ALTER TABLE knowledge.vector_refs
 ADD COLUMN embedding_revision text,
 ADD COLUMN content_sha256 text CHECK (content_sha256 ~ '^[a-f0-9]{64}$'),
 ADD COLUMN vector_sha256 text CHECK (vector_sha256 ~ '^[a-f0-9]{64}$');

CREATE UNIQUE INDEX one_published_document_version
 ON knowledge.document_versions(tenant_id,workspace_id,document_id) WHERE status='published';

CREATE FUNCTION knowledge.guard_index_version() RETURNS trigger LANGUAGE plpgsql
SET search_path=pg_catalog,knowledge,runtime,pg_temp AS $$
DECLARE expected_count bigint; matched_count bigint;
BEGIN
 IF TG_OP='INSERT' THEN
   IF NEW.intake_contract_version='2.0' AND (NEW.index_plan IS NOT NULL OR NEW.index_proof IS NOT NULL OR NEW.status IN ('ready','published','superseded')) THEN
     RAISE EXCEPTION 'Index state requires fenced activation' USING ERRCODE='23514';
   END IF;
   RETURN NEW;
 END IF;
 IF OLD.intake_contract_version IS DISTINCT FROM '2.0' THEN RETURN NEW; END IF;
 IF OLD.status IN ('ready','published','superseded') AND NEW.status<>OLD.status AND NOT
   ((OLD.status='ready' AND NEW.status='published') OR (OLD.status='published' AND NEW.status='superseded')) THEN
   RAISE EXCEPTION 'Terminal index transition forbidden' USING ERRCODE='23514';
 END IF;
 IF OLD.index_plan IS NOT NULL AND
   (NEW.index_plan,NEW.index_plan_sha256) IS DISTINCT FROM (OLD.index_plan,OLD.index_plan_sha256) THEN
   RAISE EXCEPTION 'Index plan immutable' USING ERRCODE='23514';
 END IF;
 IF OLD.index_proof IS NOT NULL AND
   (NEW.index_proof,NEW.index_verified_sha256,NEW.index_verified_at,NEW.index_artifact_ref,
    NEW.index_artifact_sha256,NEW.index_artifact_size_bytes) IS DISTINCT FROM
   (OLD.index_proof,OLD.index_verified_sha256,OLD.index_verified_at,OLD.index_artifact_ref,
    OLD.index_artifact_sha256,OLD.index_artifact_size_bytes) THEN
   RAISE EXCEPTION 'Index proof immutable' USING ERRCODE='23514';
 END IF;
 IF OLD.index_plan IS NULL AND NEW.index_plan IS NOT NULL THEN
   IF NEW.parse_manifest_ref IS NULL OR OLD.status<>'ingesting' OR
      NEW.index_plan->>'manifest_sha256' IS DISTINCT FROM OLD.parse_manifest_sha256 OR
      NEW.index_plan->>'model' IS DISTINCT FROM 'intfloat/multilingual-e5-small' OR
      NEW.index_plan->>'revision' IS DISTINCT FROM '614241f622f53c4eeff9890bdc4f31cfecc418b3' OR
      NEW.index_plan->>'dimensions' IS DISTINCT FROM '384' OR
      NEW.index_plan->>'distance' IS DISTINCT FROM 'Cosine' THEN
     RAISE EXCEPTION 'Index plan invalid' USING ERRCODE='23514';
   END IF;
   PERFORM knowledge.require_parse_fence(NEW.tenant_id,NEW.workspace_id,NEW.id);
 END IF;
 IF OLD.index_proof IS NULL AND NEW.index_proof IS NOT NULL THEN
   PERFORM knowledge.require_parse_fence(NEW.tenant_id,NEW.workspace_id,NEW.id);
   IF OLD.status<>'ingesting' OR NEW.status<>'ready' OR
      NEW.index_proof->>'plan_sha256' IS DISTINCT FROM NEW.index_plan_sha256 OR
      jsonb_typeof(NEW.index_proof->'points') IS DISTINCT FROM 'array' THEN
     RAISE EXCEPTION 'Index proof invalid' USING ERRCODE='23514';
   END IF;
   SELECT count(*) INTO expected_count FROM knowledge.chunks
    WHERE (tenant_id,workspace_id,document_version_id)=(NEW.tenant_id,NEW.workspace_id,NEW.id);
   SELECT count(*) INTO matched_count FROM knowledge.chunks c
    JOIN knowledge.vector_refs v ON (v.tenant_id,v.workspace_id,v.chunk_id)=(c.tenant_id,c.workspace_id,c.id)
    JOIN jsonb_array_elements(NEW.index_proof->'points') p ON p->>'chunk_id'=c.id::text
      AND p->>'point_id'=v.point_id::text AND p->>'content_sha256'=v.content_sha256
      AND p->>'vector_sha256'=v.vector_sha256
    WHERE (c.tenant_id,c.workspace_id,c.document_version_id)=(NEW.tenant_id,NEW.workspace_id,NEW.id)
      AND v.state='indexed' AND v.collection_name=NEW.index_plan->>'collection'
      AND v.embedding_model=NEW.index_plan->>'model'
      AND v.embedding_revision=NEW.index_plan->>'revision';
   IF expected_count=0 OR matched_count<>expected_count OR
      (SELECT count(*) FROM knowledge.vector_refs vr JOIN knowledge.chunks cc
       ON (cc.tenant_id,cc.workspace_id,cc.id)=(vr.tenant_id,vr.workspace_id,vr.chunk_id)
       WHERE (cc.tenant_id,cc.workspace_id,cc.document_version_id)=(NEW.tenant_id,NEW.workspace_id,NEW.id))<>expected_count OR
      jsonb_array_length(NEW.index_proof->'points')<>expected_count OR
      (SELECT count(DISTINCT p->>'chunk_id') FROM jsonb_array_elements(NEW.index_proof->'points') p)<>expected_count THEN
     RAISE EXCEPTION 'Index set incomplete' USING ERRCODE='23514';
   END IF;
 END IF;
 IF NEW.status IN ('ready','published','superseded') AND NEW.index_proof IS NULL THEN
   RAISE EXCEPTION 'Verified index required' USING ERRCODE='23514';
 END IF;
 IF NEW.status='published' AND OLD.status NOT IN ('ready','published') THEN
   RAISE EXCEPTION 'Only ready version may publish' USING ERRCODE='23514';
 END IF;
 RETURN NEW;
END $$;
CREATE TRIGGER guard_index_version BEFORE INSERT OR UPDATE ON knowledge.document_versions
 FOR EACH ROW EXECUTE FUNCTION knowledge.guard_index_version();

CREATE FUNCTION knowledge.guard_index_ref() RETURNS trigger LANGUAGE plpgsql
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
CREATE TRIGGER guard_index_ref BEFORE INSERT OR UPDATE OR DELETE ON knowledge.vector_refs
 FOR EACH ROW EXECUTE FUNCTION knowledge.guard_index_ref();
COMMIT;
