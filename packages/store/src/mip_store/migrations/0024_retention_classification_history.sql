-- #621 S7: append-only retention classifications, tombstones, and honest unavailable receipts.

CREATE FUNCTION public.retention_document_ref(prefix text, document jsonb) RETURNS text
LANGUAGE sql IMMUTABLE STRICT SET search_path TO 'pg_catalog' AS $function$
    SELECT prefix || '-' || encode(sha256(convert_to(document::text, 'UTF8')), 'hex')
$function$;

CREATE FUNCTION public.retention_named_ref(prefix text, identity text) RETURNS text
LANGUAGE sql IMMUTABLE STRICT SET search_path TO 'pg_catalog' AS $function$
    SELECT prefix || '-' || encode(sha256(convert_to(identity, 'UTF8')), 'hex')
$function$;

CREATE TABLE public.retention_decision (
    decision_ref text PRIMARY KEY CHECK (decision_ref ~ '^retention-decision-[0-9a-f]{64}$'),
    subject_kind text NOT NULL CHECK (subject_kind IN ('raw_hit','vault_artifact','first_party_record')),
    subject_id text NOT NULL CHECK (public.source_text_nonblank(subject_id)),
    artifact_class text NOT NULL CHECK (artifact_class IN ('accepted_evidence','useful_history','duplicate','temporary_work','disposable')),
    disposal_reason text CHECK (disposal_reason IN ('exact_duplicate_of','superseded_temporary_work','demonstrably_disposable','source_deletion_requirement','owner_deletion_request')),
    live_reference_count bigint NOT NULL CHECK (live_reference_count >= 0),
    decided_at timestamptz NOT NULL,
    decided_by text NOT NULL CHECK (public.source_text_nonblank(decided_by)),
    operation_key text CHECK (operation_key IS NULL OR public.source_text_nonblank(operation_key)),
    document jsonb NOT NULL CHECK (jsonb_typeof(document)='object'),
    UNIQUE (subject_kind,subject_id,decided_at),
    UNIQUE (operation_key,subject_kind,subject_id),
    CHECK (document ?& ARRAY['subject_kind','subject_id','artifact_class','disposal_reason','live_reference_count','disposal_basis_ref','source_requirement_ref','decided_at','decided_by'] AND document - ARRAY['subject_kind','subject_id','artifact_class','disposal_reason','live_reference_count','disposal_basis_ref','source_requirement_ref','decided_at','decided_by']='{}'::jsonb),
    CHECK (jsonb_typeof(document->'subject_kind')='string' AND document->>'subject_kind' IS NOT DISTINCT FROM subject_kind),
    CHECK (jsonb_typeof(document->'subject_id')='string' AND document->>'subject_id' IS NOT DISTINCT FROM subject_id),
    CHECK (jsonb_typeof(document->'artifact_class')='string' AND document->>'artifact_class' IS NOT DISTINCT FROM artifact_class),
    CHECK (jsonb_typeof(document->'disposal_reason') IN ('string','null')),
    CHECK (jsonb_typeof(document->'disposal_basis_ref') IN ('string','null')),
    CHECK (jsonb_typeof(document->'source_requirement_ref') IN ('string','null')),
    CHECK (document->>'disposal_reason' IS NOT DISTINCT FROM disposal_reason),
    CHECK (jsonb_typeof(document->'live_reference_count')='number' AND (document->>'live_reference_count')::numeric=trunc((document->>'live_reference_count')::numeric) AND (document->>'live_reference_count')::bigint IS NOT DISTINCT FROM live_reference_count),
    CHECK (jsonb_typeof(document->'decided_at')='string' AND (document->>'decided_at')::timestamptz IS NOT DISTINCT FROM decided_at),
    CHECK (jsonb_typeof(document->'decided_by')='string' AND document->>'decided_by' IS NOT DISTINCT FROM decided_by),
    CHECK (decision_ref IS NOT DISTINCT FROM public.retention_document_ref('retention-decision',document)),
    CHECK (
        (disposal_reason IS NULL AND artifact_class IN ('accepted_evidence','useful_history')
         AND document->>'disposal_basis_ref' IS NULL AND document->>'source_requirement_ref' IS NULL)
        OR (disposal_reason IS NOT NULL AND live_reference_count=0 AND (
            (disposal_reason IN ('source_deletion_requirement','owner_deletion_request')
             AND public.source_text_nonblank(document->>'source_requirement_ref') AND document->>'disposal_basis_ref' IS NULL)
            OR (disposal_reason NOT IN ('source_deletion_requirement','owner_deletion_request')
             AND public.source_text_nonblank(document->>'disposal_basis_ref') AND document->>'source_requirement_ref' IS NULL)
        ))
    ),
    CHECK (disposal_reason IS DISTINCT FROM 'exact_duplicate_of' OR document->>'disposal_basis_ref' IS DISTINCT FROM subject_id),
    CHECK (
        disposal_reason IS NULL
        OR (artifact_class='duplicate' AND disposal_reason IN ('exact_duplicate_of','source_deletion_requirement','owner_deletion_request'))
        OR (artifact_class='temporary_work' AND disposal_reason IN ('superseded_temporary_work','source_deletion_requirement','owner_deletion_request'))
        OR (artifact_class='disposable' AND disposal_reason IN ('demonstrably_disposable','source_deletion_requirement','owner_deletion_request'))
        OR (artifact_class IN ('accepted_evidence','useful_history') AND disposal_reason IN ('source_deletion_requirement','owner_deletion_request'))
    )
);
CREATE INDEX retention_decision_latest_idx ON public.retention_decision(subject_kind,subject_id,decided_at DESC,decision_ref DESC);

CREATE TABLE public.retention_evidence_unavailable (
    unavailable_ref text PRIMARY KEY CHECK (unavailable_ref ~ '^retention-unavailable-[0-9a-f]{64}$'),
    subject_kind text NOT NULL CHECK (subject_kind IN ('raw_hit','vault_artifact','first_party_record')),
    subject_id text,
    reason text NOT NULL CHECK (reason IN ('tombstoned','expired_under_retired_timer','never_captured')),
    unavailable_count bigint NOT NULL CHECK (unavailable_count > 0),
    removal_run_ref text,
    tombstone_ref text,
    document jsonb NOT NULL CHECK (jsonb_typeof(document)='object'),
    CHECK (document ?& ARRAY['subject_kind','subject_id','reason','tombstone_ref','unavailable_count','removal_run_ref'] AND document - ARRAY['subject_kind','subject_id','reason','tombstone_ref','unavailable_count','removal_run_ref']='{}'::jsonb),
    CHECK (jsonb_typeof(document->'subject_kind')='string' AND document->>'subject_kind' IS NOT DISTINCT FROM subject_kind),
    CHECK (jsonb_typeof(document->'subject_id') IN ('string','null')),
    CHECK (jsonb_typeof(document->'tombstone_ref') IN ('string','null')),
    CHECK (jsonb_typeof(document->'removal_run_ref') IN ('string','null')),
    CHECK (document->>'subject_id' IS NOT DISTINCT FROM subject_id),
    CHECK (jsonb_typeof(document->'reason')='string' AND document->>'reason' IS NOT DISTINCT FROM reason),
    CHECK (jsonb_typeof(document->'unavailable_count')='number' AND (document->>'unavailable_count')::numeric=trunc((document->>'unavailable_count')::numeric) AND (document->>'unavailable_count')::bigint IS NOT DISTINCT FROM unavailable_count),
    CHECK (document->>'removal_run_ref' IS NOT DISTINCT FROM removal_run_ref),
    CHECK (document->>'tombstone_ref' IS NOT DISTINCT FROM tombstone_ref),
    CHECK (
        (reason='expired_under_retired_timer' AND subject_id IS NULL AND tombstone_ref IS NULL
         AND public.source_text_nonblank(removal_run_ref)
         AND unavailable_ref IS NOT DISTINCT FROM public.retention_named_ref('retention-unavailable',removal_run_ref))
        OR (reason='tombstoned' AND public.source_text_nonblank(subject_id) AND unavailable_count=1
         AND removal_run_ref IS NULL AND public.source_text_nonblank(tombstone_ref)
         AND unavailable_ref IS NOT DISTINCT FROM public.retention_named_ref('retention-unavailable',tombstone_ref))
        OR (reason='never_captured' AND public.source_text_nonblank(subject_id) AND unavailable_count=1
         AND tombstone_ref IS NULL AND removal_run_ref IS NULL
         AND unavailable_ref IS NOT DISTINCT FROM public.retention_document_ref('retention-unavailable',document))
    )
);

CREATE TABLE public.retention_tombstone (
    tombstone_ref text PRIMARY KEY CHECK (public.source_text_nonblank(tombstone_ref)),
    subject_kind text NOT NULL CHECK (subject_kind IN ('raw_hit','vault_artifact','first_party_record')),
    subject_id text NOT NULL CHECK (public.source_text_nonblank(subject_id)),
    tombstoned_at timestamptz NOT NULL,
    decision_ref text REFERENCES public.retention_decision(decision_ref),
    unavailable_ref text REFERENCES public.retention_evidence_unavailable(unavailable_ref),
    recoverable_from text,
    document jsonb,
    UNIQUE (subject_kind,subject_id),
    CHECK ((decision_ref IS NULL) <> (unavailable_ref IS NULL)),
    CHECK ((decision_ref IS NULL)=(document IS NULL)),
    CHECK (document IS NULL OR (
        document ?& ARRAY['subject_kind','subject_id','tombstoned_at','decision','recoverable_from']
        AND document - ARRAY['subject_kind','subject_id','tombstoned_at','decision','recoverable_from']='{}'::jsonb
        AND jsonb_typeof(document->'subject_kind')='string' AND document->>'subject_kind' IS NOT DISTINCT FROM subject_kind
        AND jsonb_typeof(document->'subject_id')='string' AND document->>'subject_id' IS NOT DISTINCT FROM subject_id
        AND jsonb_typeof(document->'tombstoned_at')='string' AND (document->>'tombstoned_at')::timestamptz IS NOT DISTINCT FROM tombstoned_at
        AND jsonb_typeof(document->'decision')='object'
        AND jsonb_typeof(document->'recoverable_from') IN ('string','null')
        AND document->>'recoverable_from' IS NOT DISTINCT FROM recoverable_from
        AND tombstone_ref IS NOT DISTINCT FROM public.retention_document_ref('retention-tombstone',document)
    ))
);

CREATE TABLE public.retention_backfill_operation (
    operation_key text PRIMARY KEY CHECK (public.source_text_nonblank(operation_key)),
    completed_at timestamptz NOT NULL,
    report_json jsonb NOT NULL CHECK (jsonb_typeof(report_json)='object'),
    CHECK (report_json ?& ARRAY['operation_key','completed_at','raw_hits_seen','vault_references_seen','captured_artifacts_seen','decisions_written','decisions_already_present','unavailable_written'] AND report_json - ARRAY['operation_key','completed_at','raw_hits_seen','vault_references_seen','captured_artifacts_seen','decisions_written','decisions_already_present','unavailable_written']='{}'::jsonb),
    CHECK (jsonb_typeof(report_json->'operation_key')='string' AND report_json->>'operation_key' IS NOT DISTINCT FROM operation_key),
    CHECK (jsonb_typeof(report_json->'completed_at')='string' AND (report_json->>'completed_at')::timestamptz IS NOT DISTINCT FROM completed_at),
    CHECK (jsonb_typeof(report_json->'raw_hits_seen')='number' AND (report_json->>'raw_hits_seen')::numeric=trunc((report_json->>'raw_hits_seen')::numeric) AND (report_json->>'raw_hits_seen')::bigint >= 0),
    CHECK (jsonb_typeof(report_json->'vault_references_seen')='number' AND (report_json->>'vault_references_seen')::numeric=trunc((report_json->>'vault_references_seen')::numeric) AND (report_json->>'vault_references_seen')::bigint >= 0),
    CHECK (jsonb_typeof(report_json->'captured_artifacts_seen')='number' AND (report_json->>'captured_artifacts_seen')::numeric=trunc((report_json->>'captured_artifacts_seen')::numeric) AND (report_json->>'captured_artifacts_seen')::bigint >= 0),
    CHECK (jsonb_typeof(report_json->'decisions_written')='number' AND (report_json->>'decisions_written')::numeric=trunc((report_json->>'decisions_written')::numeric) AND (report_json->>'decisions_written')::bigint >= 0),
    CHECK (jsonb_typeof(report_json->'decisions_already_present')='number' AND (report_json->>'decisions_already_present')::numeric=trunc((report_json->>'decisions_already_present')::numeric) AND (report_json->>'decisions_already_present')::bigint >= 0),
    CHECK (jsonb_typeof(report_json->'unavailable_written')='number' AND (report_json->>'unavailable_written')::numeric=trunc((report_json->>'unavailable_written')::numeric) AND (report_json->>'unavailable_written')::bigint >= 0),
    CHECK ((report_json->>'decisions_written')::bigint + (report_json->>'decisions_already_present')::bigint
        = (report_json->>'raw_hits_seen')::bigint + (report_json->>'vault_references_seen')::bigint
        + (report_json->>'captured_artifacts_seen')::bigint)
);

CREATE FUNCTION public.retention_live_reference_count(kind text, identifier text) RETURNS bigint
LANGUAGE plpgsql STABLE SET search_path TO 'public','pg_catalog' AS $function$
DECLARE found public.captured_artifact%ROWTYPE;
BEGIN
    IF kind='raw_hit' THEN
        RETURN (SELECT count(*) FROM public.match WHERE hit_id=identifier)
             + (SELECT count(*) FROM public.fastlane_processing f JOIN public.raw_hit h USING (dedupe_hash) WHERE h.hit_id=identifier);
    ELSIF kind='first_party_record' AND identifier LIKE 'territorial_deed:%' THEN
        RETURN (SELECT count(*) FROM public.territorial_deed
                 WHERE deed_id=substring(identifier FROM 18) AND fact_ref IS NOT NULL);
    ELSIF kind='vault_artifact' AND identifier LIKE 'captured_artifact:%' THEN
        SELECT * INTO found FROM public.captured_artifact WHERE receipt_id=substring(identifier FROM 19);
        IF NOT FOUND THEN RETURN 0; END IF;
        RETURN (SELECT count(*) FROM public.source_replay WHERE source_id=found.source_id AND evidence_scope=found.evidence_scope AND artifact_checksum=found.artifact_checksum)
             + (SELECT count(*) FROM public.source_checkpoint WHERE source_id=found.source_id AND evidence_scope=found.evidence_scope AND artifact_checksum=found.artifact_checksum)
             + (SELECT count(*) FROM public.source_profile WHERE artifact_checksum=found.artifact_checksum)
             + (SELECT count(*) FROM public.source_observation_occurrence WHERE source_id=found.source_id AND evidence_scope=found.evidence_scope AND artifact_checksum=found.artifact_checksum)
             + (SELECT count(*) FROM public.source_quarantine WHERE source_id=found.source_id AND evidence_scope=found.evidence_scope AND artifact_checksum=found.artifact_checksum)
             + (SELECT count(*) FROM public.note_import_checkpoint WHERE source_id=found.source_id AND artifact_checksum=found.artifact_checksum)
             + (SELECT count(*) FROM public.attributed_note WHERE document#>>'{source,raw_statement_ref}'=found.vault_path)
             + (SELECT count(*) FROM public.research_evidence_record WHERE document->>'source_url'=found.vault_path)
             + (SELECT count(*) FROM public.territorial_deed WHERE vault_deleted_at IS NULL AND vault_path=found.vault_path);
    END IF;
    RETURN 0;
END
$function$;

CREATE FUNCTION public.retention_decision_authorized() RETURNS trigger
LANGUAGE plpgsql SET search_path TO 'public','pg_catalog' AS $function$
DECLARE duplicate_basis text;
BEGIN
    PERFORM pg_advisory_xact_lock(hashtextextended('retention:' || NEW.subject_kind || ':' || NEW.subject_id,0));
    IF NEW.subject_kind='raw_hit' THEN
        IF NOT EXISTS (SELECT 1 FROM public.raw_hit WHERE hit_id=NEW.subject_id) THEN
            RAISE EXCEPTION 'retention decision subject does not exist' USING ERRCODE='MI024';
        END IF;
        IF NEW.disposal_reason='exact_duplicate_of' THEN
            SELECT survivor.hit_id INTO duplicate_basis FROM public.raw_hit duplicate
              JOIN public.raw_hit survivor ON survivor.hit_id < duplicate.hit_id
               AND survivor.dedupe_hash=duplicate.dedupe_hash
               AND survivor.feed_id=duplicate.feed_id AND survivor.url=duplicate.url
               AND survivor.title=duplicate.title AND survivor.body_snippet=duplicate.body_snippet
               AND survivor.published_at IS NOT DISTINCT FROM duplicate.published_at
               AND survivor.incident_location IS NOT DISTINCT FROM duplicate.incident_location
               AND survivor.dnt_class=duplicate.dnt_class
               AND survivor.upstream_event_id IS NOT DISTINCT FROM duplicate.upstream_event_id
               AND survivor.upstream_revision_id IS NOT DISTINCT FROM duplicate.upstream_revision_id
               AND survivor.operation=duplicate.operation
             WHERE duplicate.hit_id=NEW.subject_id ORDER BY survivor.hit_id LIMIT 1;
            IF duplicate_basis IS DISTINCT FROM NEW.document->>'disposal_basis_ref' THEN
                RAISE EXCEPTION 'exact duplicate basis is not an identical surviving raw hit' USING ERRCODE='MI024';
            END IF;
        END IF;
    ELSIF NEW.subject_kind='first_party_record' AND NEW.subject_id LIKE 'territorial_deed:%' THEN
        IF NOT EXISTS (SELECT 1 FROM public.territorial_deed WHERE deed_id=substring(NEW.subject_id FROM 18)) THEN
            RAISE EXCEPTION 'retention decision subject does not exist' USING ERRCODE='MI024';
        END IF;
    ELSIF NEW.subject_kind='vault_artifact' AND NEW.subject_id LIKE 'captured_artifact:%' THEN
        IF NOT EXISTS (SELECT 1 FROM public.captured_artifact WHERE receipt_id=substring(NEW.subject_id FROM 19)) THEN
            RAISE EXCEPTION 'retention decision subject does not exist' USING ERRCODE='MI024';
        END IF;
    ELSE
        RAISE EXCEPTION 'retention decision subject does not exist' USING ERRCODE='MI024';
    END IF;
    IF public.retention_live_reference_count(NEW.subject_kind,NEW.subject_id) IS DISTINCT FROM NEW.live_reference_count THEN
        RAISE EXCEPTION 'retention decision live-reference count is stale' USING ERRCODE='MI024';
    END IF;
    RETURN NEW;
END
$function$;
CREATE TRIGGER retention_decision_authorized_insert BEFORE INSERT ON public.retention_decision FOR EACH ROW EXECUTE FUNCTION public.retention_decision_authorized();

CREATE FUNCTION public.retention_lock_captured_reference() RETURNS trigger
LANGUAGE plpgsql SET search_path TO 'public','pg_catalog' AS $function$
DECLARE artifact record;
        row_document jsonb := to_jsonb(NEW);
        referenced_path text;
BEGIN
    IF TG_TABLE_NAME='attributed_note' THEN
        referenced_path := row_document#>>'{document,source,raw_statement_ref}';
    ELSIF TG_TABLE_NAME='research_evidence_record' THEN
        referenced_path := row_document#>>'{document,source_url}';
    END IF;
    IF referenced_path IS NOT NULL THEN
        PERFORM pg_advisory_xact_lock(hashtextextended(referenced_path,0));
        IF EXISTS (SELECT 1 FROM public.vault_retention_tombstone WHERE vault_path=referenced_path) THEN
            RAISE EXCEPTION 'cannot add a reference to a retention-tombstoned vault path' USING ERRCODE='MI024';
        END IF;
    END IF;
    FOR artifact IN
        SELECT receipt_id FROM public.captured_artifact
         WHERE (TG_TABLE_NAME IN ('source_replay','source_checkpoint','source_observation_occurrence','source_quarantine')
                AND source_id=row_document->>'source_id' AND evidence_scope::text=row_document->>'evidence_scope'
                AND artifact_checksum=row_document->>'artifact_checksum')
            OR (TG_TABLE_NAME='source_profile' AND artifact_checksum=row_document->>'artifact_checksum')
            OR (TG_TABLE_NAME='note_import_checkpoint' AND source_id=row_document->>'source_id'
                AND artifact_checksum=row_document->>'artifact_checksum')
            OR (TG_TABLE_NAME='attributed_note' AND vault_path=row_document#>>'{document,source,raw_statement_ref}')
            OR (TG_TABLE_NAME='research_evidence_record' AND vault_path=row_document#>>'{document,source_url}')
         ORDER BY receipt_id
    LOOP
        PERFORM pg_advisory_xact_lock(hashtextextended('retention:vault_artifact:captured_artifact:' || artifact.receipt_id,0));
        IF EXISTS (SELECT 1 FROM public.retention_tombstone
                    WHERE subject_kind='vault_artifact' AND subject_id='captured_artifact:' || artifact.receipt_id) THEN
            RAISE EXCEPTION 'cannot add a reference to a tombstoned captured artifact' USING ERRCODE='MI024';
        END IF;
    END LOOP;
    RETURN NEW;
END
$function$;
CREATE TRIGGER source_replay_retention_reference BEFORE INSERT OR UPDATE ON public.source_replay FOR EACH ROW EXECUTE FUNCTION public.retention_lock_captured_reference();
CREATE TRIGGER source_checkpoint_retention_reference BEFORE INSERT OR UPDATE ON public.source_checkpoint FOR EACH ROW EXECUTE FUNCTION public.retention_lock_captured_reference();
CREATE TRIGGER source_profile_retention_reference BEFORE INSERT OR UPDATE ON public.source_profile FOR EACH ROW EXECUTE FUNCTION public.retention_lock_captured_reference();
CREATE TRIGGER source_occurrence_retention_reference BEFORE INSERT OR UPDATE ON public.source_observation_occurrence FOR EACH ROW EXECUTE FUNCTION public.retention_lock_captured_reference();
CREATE TRIGGER source_quarantine_retention_reference BEFORE INSERT OR UPDATE ON public.source_quarantine FOR EACH ROW EXECUTE FUNCTION public.retention_lock_captured_reference();
CREATE TRIGGER note_checkpoint_retention_reference BEFORE INSERT OR UPDATE ON public.note_import_checkpoint FOR EACH ROW EXECUTE FUNCTION public.retention_lock_captured_reference();
CREATE TRIGGER attributed_note_retention_reference BEFORE INSERT OR UPDATE ON public.attributed_note FOR EACH ROW EXECUTE FUNCTION public.retention_lock_captured_reference();
CREATE TRIGGER research_evidence_retention_reference BEFORE INSERT OR UPDATE ON public.research_evidence_record FOR EACH ROW EXECUTE FUNCTION public.retention_lock_captured_reference();

CREATE FUNCTION public.retention_history_immutable() RETURNS trigger
LANGUAGE plpgsql SET search_path TO 'public','pg_catalog' AS $function$
BEGIN
    RAISE EXCEPTION 'retention classification history is append-only' USING ERRCODE='MI024';
END
$function$;
CREATE TRIGGER retention_decision_immutable BEFORE UPDATE OR DELETE ON public.retention_decision FOR EACH ROW EXECUTE FUNCTION public.retention_history_immutable();
CREATE TRIGGER retention_tombstone_immutable BEFORE UPDATE OR DELETE ON public.retention_tombstone FOR EACH ROW EXECUTE FUNCTION public.retention_history_immutable();
CREATE TRIGGER retention_unavailable_immutable BEFORE UPDATE OR DELETE ON public.retention_evidence_unavailable FOR EACH ROW EXECUTE FUNCTION public.retention_history_immutable();
CREATE TRIGGER retention_backfill_operation_immutable BEFORE UPDATE OR DELETE ON public.retention_backfill_operation FOR EACH ROW EXECUTE FUNCTION public.retention_history_immutable();

CREATE FUNCTION public.retention_unavailable_authorized() RETURNS trigger
LANGUAGE plpgsql SET search_path TO 'public','pg_catalog' AS $function$
DECLARE historical_action text;
        historical_count bigint;
BEGIN
    IF NEW.reason='expired_under_retired_timer' AND NEW.removal_run_ref ~ '^audit:[0-9]+$' THEN
        SELECT action INTO historical_action FROM public.audit
         WHERE audit_id=substring(NEW.removal_run_ref FROM 7)::bigint;
        IF historical_action ~ '^retention:raw=[0-9]+,dnt=[0-9]+$' THEN
            historical_count := ((regexp_match(historical_action,'^retention:raw=([0-9]+),dnt=([0-9]+)$'))[1])::bigint
                              + ((regexp_match(historical_action,'^retention:raw=([0-9]+),dnt=([0-9]+)$'))[2])::bigint;
        END IF;
        IF historical_count IS DISTINCT FROM NEW.unavailable_count THEN
            RAISE EXCEPTION 'retired-timer unavailable evidence does not match its audit' USING ERRCODE='MI024';
        END IF;
    ELSIF NEW.reason='tombstoned' THEN
        IF NOT EXISTS (SELECT 1 FROM public.retention_tombstone
                        WHERE tombstone_ref=NEW.tombstone_ref AND subject_kind=NEW.subject_kind
                          AND subject_id=NEW.subject_id)
           AND NOT (NEW.subject_kind='vault_artifact'
                    AND NEW.subject_id LIKE 'territorial_deed:%'
                    AND EXISTS (SELECT 1 FROM public.territorial_deed
                         WHERE deed_id=substring(NEW.subject_id FROM 18)
                           AND vault_deleted_at IS NOT NULL AND vault_path=NEW.tombstone_ref)) THEN
            RAISE EXCEPTION 'tombstoned unavailable evidence has no completed disposal' USING ERRCODE='MI024';
        END IF;
    ELSE
        RAISE EXCEPTION 'unavailable evidence requires persisted historical proof' USING ERRCODE='MI024';
    END IF;
    RETURN NEW;
END
$function$;
CREATE TRIGGER retention_unavailable_authorized_insert BEFORE INSERT ON public.retention_evidence_unavailable FOR EACH ROW EXECUTE FUNCTION public.retention_unavailable_authorized();

CREATE FUNCTION public.retention_tombstone_authorized() RETURNS trigger
LANGUAGE plpgsql SET search_path TO 'public','pg_catalog' AS $function$
DECLARE selected public.retention_decision%ROWTYPE;
        actual_removed boolean := false;
BEGIN
    IF NEW.decision_ref IS NULL THEN
        IF NOT EXISTS (
            SELECT 1 FROM public.retention_evidence_unavailable unavailable
             JOIN public.territorial_deed deed
               ON unavailable.subject_kind='vault_artifact'
              AND unavailable.subject_id='territorial_deed:' || deed.deed_id
              AND unavailable.tombstone_ref=deed.vault_path
            WHERE unavailable.unavailable_ref=NEW.unavailable_ref
              AND unavailable.tombstone_ref=NEW.tombstone_ref
              AND unavailable.subject_kind=NEW.subject_kind
              AND unavailable.subject_id=NEW.subject_id
              AND deed.vault_deleted_at IS NOT NULL
              AND deed.vault_deleted_at=NEW.tombstoned_at
        ) THEN
            RAISE EXCEPTION 'historical retention tombstone does not match persisted deed evidence' USING ERRCODE='MI024';
        END IF;
        RETURN NEW;
    END IF;
    PERFORM pg_advisory_xact_lock(hashtextextended('retention:' || NEW.subject_kind || ':' || NEW.subject_id,0));
    SELECT * INTO selected FROM public.retention_decision WHERE decision_ref=NEW.decision_ref;
    IF selected.subject_kind IS DISTINCT FROM NEW.subject_kind
       OR selected.subject_id IS DISTINCT FROM NEW.subject_id OR selected.disposal_reason IS NULL
       OR NEW.document->'decision' IS DISTINCT FROM selected.document
       OR NEW.tombstoned_at < selected.decided_at
       OR NEW.document->>'recoverable_from' IS DISTINCT FROM NEW.recoverable_from
       OR EXISTS (SELECT 1 FROM public.retention_decision later
            WHERE later.subject_kind=NEW.subject_kind AND later.subject_id=NEW.subject_id
              AND (later.decided_at,later.decision_ref)>(selected.decided_at,selected.decision_ref))
    THEN
        RAISE EXCEPTION 'retention tombstone lacks the latest disposal authorization' USING ERRCODE='MI024';
    END IF;
    IF public.retention_live_reference_count(NEW.subject_kind,NEW.subject_id) <> 0 THEN
        RAISE EXCEPTION 'retention tombstone subject still has live references' USING ERRCODE='MI024';
    END IF;
    IF NEW.subject_kind='raw_hit' THEN
        actual_removed := NOT EXISTS (SELECT 1 FROM public.raw_hit WHERE hit_id=NEW.subject_id);
    ELSIF NEW.subject_kind='first_party_record' AND NEW.subject_id LIKE 'territorial_deed:%' THEN
        actual_removed := EXISTS (SELECT 1 FROM public.territorial_deed
            WHERE deed_id=substring(NEW.subject_id FROM 18) AND vault_deleted_at IS NOT NULL
              AND vault_path LIKE 'deleted://retention/territorial_deed/%');
    ELSIF NEW.subject_kind='vault_artifact' AND NEW.subject_id LIKE 'captured_artifact:%' THEN
        actual_removed := EXISTS (SELECT 1 FROM public.captured_artifact artifact
            JOIN public.vault_retention_tombstone removed ON removed.vault_path=artifact.vault_path
           WHERE artifact.receipt_id=substring(NEW.subject_id FROM 19));
    END IF;
    IF NOT actual_removed THEN
        RAISE EXCEPTION 'retention tombstone has no matching completed disposal' USING ERRCODE='MI024';
    END IF;
    RETURN NEW;
END
$function$;
CREATE TRIGGER retention_tombstone_authorized_insert BEFORE INSERT ON public.retention_tombstone FOR EACH ROW EXECUTE FUNCTION public.retention_tombstone_authorized();

WITH historical AS (
    SELECT audit_id,
           ((regexp_match(action,'^retention:raw=([0-9]+),dnt=([0-9]+)$'))[1])::bigint
             + ((regexp_match(action,'^retention:raw=([0-9]+),dnt=([0-9]+)$'))[2])::bigint AS removed
      FROM public.audit WHERE action ~ '^retention:raw=[0-9]+,dnt=[0-9]+$'
), rows AS (
    SELECT audit_id,removed,public.retention_named_ref('retention-unavailable','audit:' || audit_id::text) AS ref
      FROM historical WHERE removed > 0
)
INSERT INTO public.retention_evidence_unavailable
    (unavailable_ref,subject_kind,subject_id,reason,unavailable_count,removal_run_ref,tombstone_ref,document)
SELECT ref,'raw_hit',NULL,'expired_under_retired_timer',removed,'audit:' || audit_id::text,NULL,
       jsonb_build_object('subject_kind','raw_hit','subject_id',NULL,'reason','expired_under_retired_timer','tombstone_ref',NULL,'unavailable_count',removed,'removal_run_ref','audit:' || audit_id::text)
  FROM rows ON CONFLICT (unavailable_ref) DO NOTHING;

WITH deleted AS (
    SELECT deed_id,vault_path,vault_deleted_at,public.retention_named_ref('retention-unavailable',vault_path) AS ref
      FROM public.territorial_deed
     WHERE vault_deleted_at IS NOT NULL AND vault_path LIKE 'deleted://retention/territorial_deed/%'
)
INSERT INTO public.retention_evidence_unavailable
    (unavailable_ref,subject_kind,subject_id,reason,unavailable_count,removal_run_ref,tombstone_ref,document)
SELECT ref,'vault_artifact','territorial_deed:' || deed_id,'tombstoned',1,NULL,vault_path,
       jsonb_build_object('subject_kind','vault_artifact','subject_id','territorial_deed:' || deed_id,'reason','tombstoned','tombstone_ref',vault_path,'unavailable_count',1,'removal_run_ref',NULL)
  FROM deleted ON CONFLICT (unavailable_ref) DO NOTHING;

WITH deleted AS (
    SELECT deed_id,vault_path,vault_deleted_at,public.retention_named_ref('retention-unavailable',vault_path) AS ref
      FROM public.territorial_deed
     WHERE vault_deleted_at IS NOT NULL AND vault_path LIKE 'deleted://retention/territorial_deed/%'
)
INSERT INTO public.retention_tombstone(tombstone_ref,subject_kind,subject_id,tombstoned_at,unavailable_ref)
SELECT deleted.vault_path,'vault_artifact','territorial_deed:' || deleted.deed_id,deleted.vault_deleted_at,deleted.ref
  FROM deleted ON CONFLICT (tombstone_ref) DO NOTHING;

GRANT SELECT,INSERT ON TABLE public.retention_decision TO operator;
GRANT SELECT,INSERT ON TABLE public.retention_evidence_unavailable TO operator;
GRANT SELECT,INSERT ON TABLE public.retention_tombstone TO operator;
GRANT SELECT,INSERT ON TABLE public.retention_backfill_operation TO operator;
