-- CP-04K maintainer-approved additive publication annotation delta.
BEGIN;
SET LOCAL lock_timeout='5s';
ALTER TABLE knowledge.document_versions ADD COLUMN compaction_annotations jsonb
 CHECK(compaction_annotations IS NULL OR (
   jsonb_typeof(compaction_annotations)='object'
   AND octet_length(compaction_annotations::text)<=262144));

CREATE FUNCTION knowledge.guard_compaction_annotations() RETURNS trigger
LANGUAGE plpgsql SET search_path=pg_catalog,pg_temp AS $$
BEGIN
 IF TG_OP='INSERT' THEN
   IF NEW.compaction_annotations IS NOT NULL THEN
     RAISE EXCEPTION 'Annotations require publication' USING ERRCODE='23514';
   END IF;
   RETURN NEW;
 END IF;
 IF NEW.compaction_annotations IS NOT DISTINCT FROM OLD.compaction_annotations THEN
   RETURN NEW;
 END IF;
 IF NEW.compaction_annotations IS NULL AND
    knowledge.purge_fence(OLD.tenant_id,OLD.workspace_id,OLD.document_id) THEN
   RETURN NEW;
 END IF;
 IF OLD.published_at IS NOT NULL OR OLD.compaction_annotations IS NOT NULL
    OR OLD.status<>'ready' OR NEW.status<>'published' OR NEW.published_at IS NULL THEN
   RAISE EXCEPTION 'Published annotations immutable' USING ERRCODE='23514';
 END IF;
 IF (NEW.compaction_annotations->>'tenant_id') IS DISTINCT FROM NEW.tenant_id::text
    OR (NEW.compaction_annotations->>'workspace_id') IS DISTINCT FROM NEW.workspace_id::text
    OR (NEW.compaction_annotations->>'document_version_id') IS DISTINCT FROM NEW.id::text
    OR (NEW.compaction_annotations->>'issuing_user_id') IS DISTINCT FROM
       current_setting('app.user_id',true) THEN
   RAISE EXCEPTION 'Annotation scope mismatch' USING ERRCODE='23514';
 END IF;
 RETURN NEW;
END $$;
CREATE TRIGGER guard_compaction_annotations BEFORE INSERT OR UPDATE
 ON knowledge.document_versions FOR EACH ROW EXECUTE FUNCTION knowledge.guard_compaction_annotations();
COMMIT;
