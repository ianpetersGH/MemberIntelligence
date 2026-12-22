-- Issue #598 S2: immutable sourced-note history and atomic import receipts.
-- `sourced_staff_note` is not consumed as an enum literal in this migration transaction.
ALTER TYPE public.claim_category ADD VALUE 'sourced_staff_note';

INSERT INTO public.undated_slot_class(slot_or_category, proposition_class)
VALUES ('sourced_staff_note', 'recent_event');

CREATE TABLE public.attributed_note (
    note_id text PRIMARY KEY CHECK (note_id ~ '^note-[0-9a-f]{64}$'),
    household_id text NOT NULL REFERENCES public.household(household_id),
    person_id text REFERENCES public.person(person_id),
    effective_profile_id text REFERENCES public.person_profile(profile_id),
    subject_kind text NOT NULL CHECK (subject_kind IN ('person', 'household')),
    effective_owner_version integer NOT NULL CHECK (effective_owner_version >= 1),
    tenant_id text NOT NULL CHECK (public.source_text_nonblank(tenant_id)),
    namespace text NOT NULL CHECK (public.source_text_nonblank(namespace)),
    source_record_id text NOT NULL CHECK (public.source_text_nonblank(source_record_id)),
    source_revision text NOT NULL CHECK (public.source_text_nonblank(source_revision)),
    revision integer NOT NULL CHECK (revision >= 1),
    predecessor_note_id text REFERENCES public.attributed_note(note_id),
    qualifies_note_id text REFERENCES public.attributed_note(note_id),
    primary_evidence_id text NOT NULL REFERENCES public.research_evidence_record(record_id),
    underlying_event_key text NOT NULL CHECK (public.source_text_nonblank(underlying_event_key)),
    recorded_at timestamptz NOT NULL,
    document jsonb NOT NULL CHECK (jsonb_typeof(document) = 'object'),
    UNIQUE (tenant_id, namespace, source_record_id, source_revision),
    CHECK (note_id <> COALESCE(predecessor_note_id, '')),
    CHECK (note_id <> COALESCE(qualifies_note_id, '')),
    CHECK ((subject_kind = 'person') = (person_id IS NOT NULL)),
    CHECK ((subject_kind = 'person') = (effective_profile_id IS NOT NULL))
);

CREATE INDEX attributed_note_owner_history_idx
    ON public.attributed_note (household_id, subject_kind, person_id, recorded_at, note_id);
CREATE INDEX attributed_note_predecessor_idx
    ON public.attributed_note (predecessor_note_id) WHERE predecessor_note_id IS NOT NULL;
CREATE UNIQUE INDEX attributed_note_one_root_per_source_record_idx
    ON public.attributed_note (tenant_id, namespace, source_record_id)
    WHERE predecessor_note_id IS NULL;

CREATE TABLE public.attributed_note_evidence (
    note_id text NOT NULL REFERENCES public.attributed_note(note_id),
    evidence_id text NOT NULL REFERENCES public.research_evidence_record(record_id),
    is_primary boolean NOT NULL DEFAULT false,
    PRIMARY KEY (note_id, evidence_id)
);
CREATE UNIQUE INDEX attributed_note_one_primary_evidence_idx
    ON public.attributed_note_evidence (note_id) WHERE is_primary;

CREATE TABLE public.note_lineage_resolution (
    resolution_id text PRIMARY KEY CHECK (resolution_id ~ '^note-resolution-[0-9a-f]{64}$'),
    household_id text NOT NULL REFERENCES public.household(household_id),
    person_id text REFERENCES public.person(person_id),
    subject_kind text NOT NULL CHECK (subject_kind IN ('person', 'household')),
    conflict_root_note_id text NOT NULL REFERENCES public.attributed_note(note_id),
    selected_successor_note_id text NOT NULL REFERENCES public.attributed_note(note_id),
    resolution_evidence_id text NOT NULL REFERENCES public.research_evidence_record(record_id),
    recorded_at timestamptz NOT NULL,
    document jsonb NOT NULL CHECK (jsonb_typeof(document) = 'object'),
    CHECK ((subject_kind = 'person') = (person_id IS NOT NULL)),
    CHECK (conflict_root_note_id <> selected_successor_note_id)
);

CREATE TABLE public.note_lineage_resolution_parent (
    resolution_id text NOT NULL REFERENCES public.note_lineage_resolution(resolution_id),
    parent_resolution_id text NOT NULL REFERENCES public.note_lineage_resolution(resolution_id),
    PRIMARY KEY (resolution_id, parent_resolution_id),
    CHECK (resolution_id <> parent_resolution_id)
);

CREATE TABLE public.note_import_receipt (
    receipt_id text PRIMARY KEY CHECK (receipt_id ~ '^note-receipt-[0-9a-f]{64}$'),
    replay_id text NOT NULL CHECK (public.source_text_nonblank(replay_id)),
    source_id text NOT NULL CHECK (public.source_text_nonblank(source_id)),
    source_record_id text NOT NULL CHECK (public.source_text_nonblank(source_record_id)),
    source_revision text NOT NULL CHECK (public.source_text_nonblank(source_revision)),
    row_ordinal integer NOT NULL CHECK (row_ordinal >= 0),
    outcome text NOT NULL CHECK (outcome IN ('accepted', 'duplicate', 'rejected')),
    note_id text REFERENCES public.attributed_note(note_id),
    recorded_at timestamptz NOT NULL,
    document jsonb NOT NULL CHECK (jsonb_typeof(document) = 'object'),
    UNIQUE (replay_id, row_ordinal),
    CHECK ((outcome = 'rejected') = (note_id IS NULL))
);

CREATE TABLE public.note_import_checkpoint (
    source_id text NOT NULL CHECK (public.source_text_nonblank(source_id)),
    namespace text NOT NULL CHECK (public.source_text_nonblank(namespace)),
    generation integer NOT NULL CHECK (generation >= 1),
    replay_id text NOT NULL CHECK (public.source_text_nonblank(replay_id)),
    artifact_checksum text NOT NULL CHECK (artifact_checksum ~ '^[0-9a-f]{64}$'),
    through_row_ordinal integer NOT NULL CHECK (through_row_ordinal >= 0),
    advanced_at timestamptz NOT NULL,
    document jsonb NOT NULL CHECK (jsonb_typeof(document) = 'object'),
    PRIMARY KEY (source_id, namespace, generation)
);

CREATE FUNCTION public.note_query_component_decode_v1(component text) RETURNS text
LANGUAGE plpgsql IMMUTABLE STRICT SET search_path TO 'public', 'pg_catalog' AS $function$
DECLARE
    decoded bytea := ''::bytea;
    position integer := 1;
    character text;
BEGIN
    WHILE position <= char_length(component) LOOP
        character := substr(component, position, 1);
        IF character = '%' AND substr(component, position + 1, 2) ~ '^[0-9A-Fa-f]{2}$' THEN
            decoded := decoded || decode(substr(component, position + 1, 2), 'hex');
            position := position + 3;
        ELSE
            decoded := decoded || convert_to(CASE WHEN character = '+' THEN ' ' ELSE character END, 'UTF8');
            position := position + 1;
        END IF;
    END LOOP;
    RETURN convert_from(decoded, 'UTF8');
EXCEPTION WHEN character_not_in_repertoire THEN
    RETURN component;
END
$function$;

CREATE FUNCTION public.sourced_staff_note_evidence_validate_v1() RETURNS trigger
LANGUAGE plpgsql SET search_path TO 'public', 'pg_catalog' AS $function$
BEGIN
    IF NEW.document->>'category' = 'sourced_staff_note'
       AND (
           NEW.scoring_eligibility IS DISTINCT FROM 'non_scoring'
           OR NEW.document->>'candidate_slot' IS NOT NULL
           OR COALESCE(jsonb_typeof(NEW.document->'detail'), 'null') <> 'null'
           OR NEW.document->>'attachment_reason'
                IS DISTINCT FROM 'sourced_staff_note_context'
       )
    THEN
        RAISE EXCEPTION 'sourced staff-note evidence is slotless non-scoring context'
            USING ERRCODE='MI018';
    END IF;
    RETURN NEW;
END
$function$;

CREATE TRIGGER sourced_staff_note_evidence_validate_trg
    BEFORE INSERT OR UPDATE ON public.research_evidence_record
    FOR EACH ROW EXECUTE FUNCTION public.sourced_staff_note_evidence_validate_v1();

CREATE FUNCTION public.note_source_identity_v1(source_ref text) RETURNS text
LANGUAGE plpgsql IMMUTABLE STRICT SET search_path TO 'public', 'pg_catalog' AS $function$
DECLARE
    candidate text := btrim(source_ref);
    without_fragment text;
    match text[];
    scheme text;
    authority text;
    path text;
    raw_query text;
    canonical_query text;
BEGIN
    without_fragment := split_part(candidate, '#', 1);
    match := regexp_match(
        without_fragment,
        '^(https?)://([^/?#]+)([^?#]*)(?:[?](.*))?$',
        'i'
    );
    IF match IS NULL THEN
        RETURN without_fragment;
    END IF;
    scheme := lower(match[1]);
    authority := lower(match[2]);
    IF (scheme = 'http' AND authority ~ ':80$')
       OR (scheme = 'https' AND authority ~ ':443$') THEN
        authority := regexp_replace(authority, ':(80|443)$', '');
    END IF;
    path := match[3];
    raw_query := match[4];
    WITH query_parts AS (
        SELECT public.note_query_component_decode_v1(split_part(pair, '=', 1)) AS name,
               public.note_query_component_decode_v1(
                   CASE WHEN strpos(pair, '=') = 0
                        THEN '' ELSE substr(pair, strpos(pair, '=') + 1) END
               ) AS value
          FROM regexp_split_to_table(COALESCE(raw_query, ''), '&') pair
         WHERE pair <> ''
    )
    SELECT string_agg(
               octet_length(name)::text || ':' || name || ';'
               || octet_length(value)::text || ':' || value || ';',
               '' ORDER BY name, value
           ) INTO canonical_query
      FROM query_parts
     WHERE lower(name) NOT LIKE 'utm\_%' ESCAPE '\'
       AND lower(name) NOT IN ('fbclid','gclid','mc_cid','mc_eid','msclkid');
    RETURN scheme || '://' || authority || path
        || CASE WHEN canonical_query IS NULL THEN '' ELSE '?' || canonical_query END;
END
$function$;

CREATE FUNCTION public.attributed_note_validate_v1() RETURNS trigger
LANGUAGE plpgsql SET search_path TO 'public', 'pg_catalog' AS $function$
DECLARE
    evidence_row public.research_evidence_record%ROWTYPE;
    predecessor public.attributed_note%ROWTYPE;
    profile_row public.person_profile%ROWTYPE;
    verification jsonb;
    verification_row public.research_evidence_record%ROWTYPE;
BEGIN
    IF NEW.document->>'note_id' IS DISTINCT FROM NEW.note_id
       OR (NEW.document->>'revision')::integer IS DISTINCT FROM NEW.revision
       OR NEW.document#>>'{subject,household_id}' IS DISTINCT FROM NEW.household_id
       OR NEW.document#>>'{subject,person_id}' IS DISTINCT FROM NEW.person_id
       OR NEW.document#>>'{subject,effective_profile_id}' IS DISTINCT FROM NEW.effective_profile_id
       OR NEW.document#>>'{subject,kind}' IS DISTINCT FROM NEW.subject_kind
       OR (NEW.document#>>'{subject,effective_owner_version}')::integer
            IS DISTINCT FROM NEW.effective_owner_version
       OR NEW.document#>>'{source,tenant_id}' IS DISTINCT FROM NEW.tenant_id
       OR NEW.document#>>'{source,namespace}' IS DISTINCT FROM NEW.namespace
       OR NEW.document#>>'{source,source_record_id}' IS DISTINCT FROM NEW.source_record_id
       OR NEW.document#>>'{source,source_revision}' IS DISTINCT FROM NEW.source_revision
       OR NEW.document->>'predecessor_note_id' IS DISTINCT FROM NEW.predecessor_note_id
       OR NEW.document->>'qualifies_note_id' IS DISTINCT FROM NEW.qualifies_note_id
       OR NEW.document->>'primary_evidence_id' IS DISTINCT FROM NEW.primary_evidence_id
       OR NEW.document->>'underlying_event_key' IS DISTINCT FROM NEW.underlying_event_key
       OR (NEW.document->>'recorded_at')::timestamptz IS DISTINCT FROM NEW.recorded_at
    THEN
        RAISE EXCEPTION 'attributed note columns disagree with immutable document'
            USING ERRCODE='MI018';
    END IF;

    SELECT * INTO evidence_row FROM public.research_evidence_record
     WHERE record_id = NEW.primary_evidence_id;
    IF evidence_row.household_id IS DISTINCT FROM NEW.household_id
       OR evidence_row.person_id IS DISTINCT FROM NEW.person_id
       OR evidence_row.underlying_event_key IS DISTINCT FROM NEW.underlying_event_key
       OR evidence_row.document->>'source_url' IS DISTINCT FROM NEW.document#>>'{source,raw_statement_ref}'
       OR evidence_row.recorded_at IS DISTINCT FROM NEW.recorded_at
       OR (evidence_row.document->>'category') IS DISTINCT FROM 'sourced_staff_note'
       OR evidence_row.scoring_eligibility IS DISTINCT FROM 'non_scoring'
       OR evidence_row.document->>'candidate_slot' IS NOT NULL
       OR evidence_row.document->>'attachment_reason'
            IS DISTINCT FROM 'sourced_staff_note_context'
    THEN
        RAISE EXCEPTION 'attributed note primary evidence disagrees on owner, source, time, event, or category'
            USING ERRCODE='MI018';
    END IF;
    IF NEW.document->>'support_state' = 'verified'
       AND jsonb_array_length(COALESCE(NEW.document->'verification_evidence', '[]'::jsonb)) = 0
    THEN
        RAISE EXCEPTION 'verified note support requires independent source evidence'
            USING ERRCODE='MI018';
    ELSIF NEW.document->>'support_state' <> 'verified'
          AND jsonb_array_length(
              COALESCE(NEW.document->'verification_evidence', '[]'::jsonb)
          ) <> 0
    THEN
        RAISE EXCEPTION 'only verified note support may name verification evidence'
            USING ERRCODE='MI018';
    END IF;
    IF NEW.document#>>'{asserted_time,precision}' = 'day' THEN
        IF evidence_row.document->>'date_status' IS DISTINCT FROM 'dated'
           OR evidence_row.document->>'source_date' IS DISTINCT FROM NEW.document#>>'{asserted_time,value}'
        THEN
            RAISE EXCEPTION 'day-precision note time must equal evidence source date'
                USING ERRCODE='MI018';
        END IF;
    ELSIF evidence_row.document->>'date_status' IS DISTINCT FROM 'undated'
          OR evidence_row.document->>'source_date' IS NOT NULL THEN
        RAISE EXCEPTION 'inexact note time must not manufacture an evidence date'
            USING ERRCODE='MI018';
    END IF;

    IF NEW.subject_kind = 'person' THEN
        SELECT * INTO profile_row FROM public.person_profile
         WHERE profile_id = NEW.effective_profile_id;
        IF profile_row.household_id IS DISTINCT FROM NEW.household_id
           OR profile_row.person_id IS DISTINCT FROM NEW.person_id THEN
            RAISE EXCEPTION 'attributed note profile does not own its person and household'
                USING ERRCODE='MI018';
        END IF;
    END IF;

    IF NEW.predecessor_note_id IS NULL THEN
        IF NEW.revision <> 1 THEN
            RAISE EXCEPTION 'root note revision must be one' USING ERRCODE='MI018';
        END IF;
    ELSE
        SELECT * INTO predecessor FROM public.attributed_note
         WHERE note_id = NEW.predecessor_note_id;
        IF predecessor.household_id IS DISTINCT FROM NEW.household_id
           OR predecessor.subject_kind IS DISTINCT FROM NEW.subject_kind
           OR predecessor.person_id IS DISTINCT FROM NEW.person_id
           OR predecessor.tenant_id IS DISTINCT FROM NEW.tenant_id
           OR predecessor.namespace IS DISTINCT FROM NEW.namespace
           OR predecessor.source_record_id IS DISTINCT FROM NEW.source_record_id
           OR predecessor.revision >= NEW.revision
           OR predecessor.recorded_at > NEW.recorded_at
           OR evidence_row.record_kind IS DISTINCT FROM 'correction'
           OR evidence_row.supersedes_record_id IS DISTINCT FROM predecessor.primary_evidence_id
        THEN
            RAISE EXCEPTION 'note revision crosses owner/source identity or moves backward'
                USING ERRCODE='MI018';
        END IF;
    END IF;
    FOR verification IN SELECT value FROM jsonb_array_elements(
        COALESCE(NEW.document->'verification_evidence', '[]'::jsonb)
    ) LOOP
        SELECT * INTO verification_row FROM public.research_evidence_record
         WHERE record_id = verification->>'evidence_id';
        IF verification_row.record_id IS NULL
           OR verification_row.household_id IS DISTINCT FROM NEW.household_id
           OR verification_row.person_id IS DISTINCT FROM NEW.person_id
           OR verification_row.document->>'source_url' IS DISTINCT FROM verification->>'source_ref'
           OR public.note_source_identity_v1(verification_row.document->>'source_url')
                IS NOT DISTINCT FROM public.note_source_identity_v1(
                    evidence_row.document->>'source_url'
                )
           OR verification_row.run_id IS NOT DISTINCT FROM evidence_row.run_id
           OR verification_row.record_kind IS DISTINCT FROM 'assertion'
           OR verification_row.document->>'state' IS DISTINCT FROM 'CONFIRMED'
           OR verification_row.temporal_status IS NOT DISTINCT FROM 'contradicted'
           OR verification_row.underlying_event_key IS DISTINCT FROM NEW.underlying_event_key
           OR verification_row.recorded_at > NEW.recorded_at
        THEN
            RAISE EXCEPTION 'note verification lacks independent confirmed source evidence'
                USING ERRCODE='MI018';
        END IF;
    END LOOP;
    IF NEW.qualifies_note_id IS NOT NULL THEN
        SELECT * INTO predecessor FROM public.attributed_note
         WHERE note_id=NEW.qualifies_note_id;
        IF predecessor.note_id IS NULL
           OR predecessor.document->'subject' IS DISTINCT FROM NEW.document->'subject'
           OR predecessor.recorded_at > NEW.recorded_at
           OR evidence_row.record_kind IS DISTINCT FROM 'qualifier'
           OR evidence_row.qualifies_record_id IS DISTINCT FROM predecessor.primary_evidence_id
        THEN
            RAISE EXCEPTION 'qualifying note lacks an owned prior target and qualifier evidence'
                USING ERRCODE='MI018';
        END IF;
    END IF;
    RETURN NEW;
END
$function$;

CREATE FUNCTION public.attributed_note_evidence_validate_v1() RETURNS trigger
LANGUAGE plpgsql SET search_path TO 'public', 'pg_catalog' AS $function$
DECLARE
    note_row public.attributed_note%ROWTYPE;
    evidence_row public.research_evidence_record%ROWTYPE;
    rejected_id text;
BEGIN
    SELECT * INTO note_row FROM public.attributed_note WHERE note_id = NEW.note_id;
    SELECT * INTO evidence_row FROM public.research_evidence_record WHERE record_id = NEW.evidence_id;
    IF evidence_row.household_id IS DISTINCT FROM note_row.household_id
       OR evidence_row.person_id IS DISTINCT FROM note_row.person_id THEN
        RAISE EXCEPTION 'note evidence cannot cross owner' USING ERRCODE='MI018';
    END IF;
    IF NEW.is_primary IS DISTINCT FROM (NEW.evidence_id = note_row.primary_evidence_id) THEN
        RAISE EXCEPTION 'note primary evidence marker disagrees with note' USING ERRCODE='MI018';
    END IF;
    RETURN NEW;
END
$function$;

CREATE FUNCTION public.attributed_note_evidence_complete_v1() RETURNS trigger
LANGUAGE plpgsql SET search_path TO 'public', 'pg_catalog' AS $function$
DECLARE
    target_id text := COALESCE(NEW.note_id, OLD.note_id);
    documented text[];
    persisted text[];
    primary_count integer;
BEGIN
    SELECT COALESCE(array_agg(value ORDER BY value), ARRAY[]::text[])
      INTO documented
      FROM public.attributed_note note,
           jsonb_array_elements_text(COALESCE(note.document->'evidence_ids', '[]'::jsonb)) value
     WHERE note.note_id=target_id;
    SELECT COALESCE(array_agg(evidence_id ORDER BY evidence_id), ARRAY[]::text[]),
           count(*) FILTER (WHERE is_primary)
      INTO persisted, primary_count
      FROM public.attributed_note_evidence
     WHERE note_id=target_id;
    IF documented IS DISTINCT FROM persisted OR primary_count <> 1 THEN
        RAISE EXCEPTION 'note evidence rows disagree with immutable document'
            USING ERRCODE='MI018';
    END IF;
    RETURN NULL;
END
$function$;

CREATE FUNCTION public.note_resolution_validate_v1() RETURNS trigger
LANGUAGE plpgsql SET search_path TO 'public', 'pg_catalog' AS $function$
DECLARE
    root_row public.attributed_note%ROWTYPE;
    selected_row public.attributed_note%ROWTYPE;
    evidence_row public.research_evidence_record%ROWTYPE;
    rejected_id text;
BEGIN
    SELECT * INTO root_row FROM public.attributed_note WHERE note_id=NEW.conflict_root_note_id;
    SELECT * INTO selected_row FROM public.attributed_note WHERE note_id=NEW.selected_successor_note_id;
    SELECT * INTO evidence_row FROM public.research_evidence_record WHERE record_id=NEW.resolution_evidence_id;
    IF NEW.document->>'resolution_id' IS DISTINCT FROM NEW.resolution_id
       OR NEW.document#>>'{subject,household_id}' IS DISTINCT FROM NEW.household_id
       OR NEW.document#>>'{subject,person_id}' IS DISTINCT FROM NEW.person_id
       OR NEW.document#>>'{subject,kind}' IS DISTINCT FROM NEW.subject_kind
       OR NEW.document->>'conflict_root_note_id' IS DISTINCT FROM NEW.conflict_root_note_id
       OR NEW.document->>'selected_successor_note_id' IS DISTINCT FROM NEW.selected_successor_note_id
       OR NEW.document->>'resolution_evidence_id' IS DISTINCT FROM NEW.resolution_evidence_id
       OR (NEW.document->>'recorded_at')::timestamptz IS DISTINCT FROM NEW.recorded_at
       OR selected_row.predecessor_note_id IS DISTINCT FROM NEW.conflict_root_note_id
       OR selected_row.document->'subject' IS DISTINCT FROM NEW.document->'subject'
       OR root_row.document->'subject' IS DISTINCT FROM NEW.document->'subject'
       OR root_row.household_id IS DISTINCT FROM NEW.household_id
       OR root_row.person_id IS DISTINCT FROM NEW.person_id
       OR evidence_row.household_id IS DISTINCT FROM NEW.household_id
       OR evidence_row.person_id IS DISTINCT FROM NEW.person_id
       OR evidence_row.record_kind IS DISTINCT FROM 'correction'
       OR evidence_row.document->>'state' IS DISTINCT FROM 'CONFIRMED'
       OR evidence_row.temporal_status IS NOT DISTINCT FROM 'contradicted'
       OR evidence_row.supersedes_record_id IS DISTINCT FROM root_row.primary_evidence_id
       OR evidence_row.recorded_at IS DISTINCT FROM NEW.recorded_at
    THEN
        RAISE EXCEPTION 'note lineage resolution lacks exact owner/root/correction evidence'
            USING ERRCODE='MI018';
    END IF;
    FOR rejected_id IN SELECT value FROM jsonb_array_elements_text(
        COALESCE(NEW.document->'rejected_successor_note_ids', '[]'::jsonb)
    ) LOOP
        IF NOT EXISTS (
            SELECT 1 FROM public.attributed_note rejected
             WHERE rejected.note_id = rejected_id
               AND rejected.predecessor_note_id = NEW.conflict_root_note_id
               AND rejected.document->'subject' = NEW.document->'subject'
               AND rejected.recorded_at <= NEW.recorded_at
        ) THEN
            RAISE EXCEPTION 'note lineage resolution rejects an invalid successor'
                USING ERRCODE='MI018';
        END IF;
    END LOOP;
    RETURN NEW;
END
$function$;

CREATE FUNCTION public.note_resolution_parent_validate_v1() RETURNS trigger
LANGUAGE plpgsql SET search_path TO 'public', 'pg_catalog' AS $function$
DECLARE
    child public.note_lineage_resolution%ROWTYPE;
    parent public.note_lineage_resolution%ROWTYPE;
BEGIN
    SELECT * INTO child FROM public.note_lineage_resolution
     WHERE resolution_id=NEW.resolution_id;
    SELECT * INTO parent FROM public.note_lineage_resolution
     WHERE resolution_id=NEW.parent_resolution_id;
    IF child.resolution_id IS NULL OR parent.resolution_id IS NULL
       OR parent.conflict_root_note_id IS DISTINCT FROM child.conflict_root_note_id
       OR parent.recorded_at > child.recorded_at
       OR NOT COALESCE(
            child.document->'supersedes_resolution_ids' ? NEW.parent_resolution_id,
            false
       )
    THEN
        RAISE EXCEPTION 'resolution parent crosses roots, time, or immutable document'
            USING ERRCODE='MI018';
    END IF;
    RETURN NEW;
END
$function$;

CREATE FUNCTION public.note_resolution_parent_complete_v1() RETURNS trigger
LANGUAGE plpgsql SET search_path TO 'public', 'pg_catalog' AS $function$
DECLARE
    target_id text := COALESCE(NEW.resolution_id, OLD.resolution_id);
    documented text[];
    persisted text[];
BEGIN
    SELECT COALESCE(array_agg(value ORDER BY value), ARRAY[]::text[])
      INTO documented
      FROM public.note_lineage_resolution resolution,
           jsonb_array_elements_text(
               COALESCE(resolution.document->'supersedes_resolution_ids', '[]'::jsonb)
           ) AS value
     WHERE resolution.resolution_id=target_id;
    SELECT COALESCE(array_agg(parent_resolution_id ORDER BY parent_resolution_id), ARRAY[]::text[])
      INTO persisted
      FROM public.note_lineage_resolution_parent
     WHERE resolution_id=target_id;
    IF documented IS DISTINCT FROM persisted THEN
        RAISE EXCEPTION 'resolution parent rows disagree with immutable document'
            USING ERRCODE='MI018';
    END IF;
    RETURN NULL;
END
$function$;

CREATE FUNCTION public.note_import_receipt_validate_v1() RETURNS trigger
LANGUAGE plpgsql SET search_path TO 'public', 'pg_catalog' AS $function$
DECLARE
    note_row public.attributed_note%ROWTYPE;
BEGIN
    IF NEW.document->>'receipt_id' IS DISTINCT FROM NEW.receipt_id
       OR NEW.document->>'replay_id' IS DISTINCT FROM NEW.replay_id
       OR NEW.document->>'source_id' IS DISTINCT FROM NEW.source_id
       OR NEW.document->>'source_record_id' IS DISTINCT FROM NEW.source_record_id
       OR NEW.document->>'source_revision' IS DISTINCT FROM NEW.source_revision
       OR (NEW.document->>'row_ordinal')::integer IS DISTINCT FROM NEW.row_ordinal
       OR NEW.document->>'outcome' IS DISTINCT FROM NEW.outcome
       OR NEW.document->>'note_id' IS DISTINCT FROM NEW.note_id
       OR (NEW.document->>'recorded_at')::timestamptz IS DISTINCT FROM NEW.recorded_at
       OR ((NEW.outcome = 'rejected') IS DISTINCT FROM (NEW.document->>'error_code' IS NOT NULL))
       OR ((NEW.outcome = 'rejected') IS DISTINCT FROM (NEW.document->>'error_detail' IS NOT NULL))
       OR (CASE NEW.document->>'error_code'
            WHEN 'missing_note' THEN NEW.document->>'error_detail'
                IS DISTINCT FROM 'row has no nonblank note field'
            WHEN 'invalid_owner' THEN NEW.document->>'error_detail'
                IS DISTINCT FROM 'row does not identify one valid household/person profile owner'
            WHEN 'invalid_source_time' THEN NEW.document->>'error_detail'
                IS DISTINCT FROM 'row source time does not match its declared precision'
            WHEN 'invalid_note_shape' THEN NEW.document->>'error_detail'
                IS DISTINCT FROM 'row note metadata or immutable lineage is invalid'
            WHEN 'immutable_source_revision' THEN NEW.document->>'error_detail'
                IS DISTINCT FROM 'source revision conflicts with immutable note history'
            WHEN 'source_row_quarantined' THEN NEW.document->>'error_detail'
                IS DISTINCT FROM 'source chassis quarantined row before note materialization'
            ELSE NEW.outcome = 'rejected'
          END)
    THEN
        RAISE EXCEPTION 'note import receipt columns disagree with immutable document'
            USING ERRCODE='MI018';
    END IF;
    IF NEW.note_id IS NOT NULL THEN
        SELECT * INTO note_row FROM public.attributed_note WHERE note_id=NEW.note_id;
        IF note_row.source_record_id IS DISTINCT FROM NEW.source_record_id
           OR note_row.source_revision IS DISTINCT FROM NEW.source_revision THEN
            RAISE EXCEPTION 'note import receipt disagrees with immutable note source'
                USING ERRCODE='MI018';
        END IF;
    END IF;
    RETURN NEW;
END
$function$;

CREATE FUNCTION public.note_import_checkpoint_validate_v1() RETURNS trigger
LANGUAGE plpgsql SET search_path TO 'public', 'pg_catalog' AS $function$
DECLARE
    prior public.note_import_checkpoint%ROWTYPE;
    receipt_count integer;
BEGIN
    IF NEW.document->>'source_id' IS DISTINCT FROM NEW.source_id
       OR NEW.document->>'namespace' IS DISTINCT FROM NEW.namespace
       OR (NEW.document->>'generation')::integer IS DISTINCT FROM NEW.generation
       OR NEW.document->>'replay_id' IS DISTINCT FROM NEW.replay_id
       OR NEW.document->>'artifact_checksum' IS DISTINCT FROM NEW.artifact_checksum
       OR (NEW.document->>'through_row_ordinal')::integer
            IS DISTINCT FROM NEW.through_row_ordinal
       OR (NEW.document->>'advanced_at')::timestamptz IS DISTINCT FROM NEW.advanced_at
    THEN
        RAISE EXCEPTION 'note import checkpoint columns disagree with immutable document'
            USING ERRCODE='MI018';
    END IF;
    SELECT * INTO prior FROM public.note_import_checkpoint
     WHERE source_id=NEW.source_id AND namespace=NEW.namespace
     ORDER BY generation DESC LIMIT 1;
    IF (prior.generation IS NULL AND NEW.generation <> 1)
       OR (prior.generation IS NOT NULL AND NEW.generation <> prior.generation + 1)
       OR (prior.generation IS NOT NULL AND prior.advanced_at > NEW.advanced_at)
       OR (prior.replay_id = NEW.replay_id
           AND prior.artifact_checksum IS DISTINCT FROM NEW.artifact_checksum)
       OR (prior.replay_id = NEW.replay_id
           AND prior.artifact_checksum = NEW.artifact_checksum
           AND NEW.through_row_ordinal <= prior.through_row_ordinal)
    THEN
        RAISE EXCEPTION 'note import checkpoint generation or time is not contiguous'
            USING ERRCODE='MI018';
    END IF;
    SELECT count(*) INTO receipt_count
      FROM public.note_import_receipt receipt
      LEFT JOIN public.attributed_note note ON note.note_id=receipt.note_id
     WHERE receipt.replay_id=NEW.replay_id
       AND receipt.source_id=NEW.source_id
       AND receipt.row_ordinal BETWEEN 0 AND NEW.through_row_ordinal
       AND (receipt.note_id IS NULL OR note.namespace=NEW.namespace);
    IF receipt_count <> NEW.through_row_ordinal + 1 THEN
        RAISE EXCEPTION 'note import checkpoint lacks one durable receipt per source row'
            USING ERRCODE='MI018';
    END IF;
    RETURN NEW;
END
$function$;

CREATE FUNCTION public.note_history_immutable_v1() RETURNS trigger
LANGUAGE plpgsql SET search_path TO 'public', 'pg_catalog' AS $function$
BEGIN
    RAISE EXCEPTION '% rows are immutable', TG_TABLE_NAME USING ERRCODE='MI018';
END
$function$;

CREATE TRIGGER attributed_note_validate_trg BEFORE INSERT ON public.attributed_note
    FOR EACH ROW EXECUTE FUNCTION public.attributed_note_validate_v1();
CREATE TRIGGER attributed_note_immutable_trg BEFORE UPDATE OR DELETE ON public.attributed_note
    FOR EACH ROW EXECUTE FUNCTION public.note_history_immutable_v1();
CREATE TRIGGER attributed_note_evidence_validate_trg BEFORE INSERT ON public.attributed_note_evidence
    FOR EACH ROW EXECUTE FUNCTION public.attributed_note_evidence_validate_v1();
CREATE TRIGGER attributed_note_evidence_immutable_trg BEFORE UPDATE OR DELETE ON public.attributed_note_evidence
    FOR EACH ROW EXECUTE FUNCTION public.note_history_immutable_v1();
CREATE CONSTRAINT TRIGGER attributed_note_evidence_complete_from_note_trg
    AFTER INSERT ON public.attributed_note DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW EXECUTE FUNCTION public.attributed_note_evidence_complete_v1();
CREATE CONSTRAINT TRIGGER attributed_note_evidence_complete_from_link_trg
    AFTER INSERT ON public.attributed_note_evidence DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW EXECUTE FUNCTION public.attributed_note_evidence_complete_v1();
CREATE TRIGGER note_lineage_resolution_validate_trg BEFORE INSERT ON public.note_lineage_resolution
    FOR EACH ROW EXECUTE FUNCTION public.note_resolution_validate_v1();
CREATE TRIGGER note_lineage_resolution_immutable_trg BEFORE UPDATE OR DELETE ON public.note_lineage_resolution
    FOR EACH ROW EXECUTE FUNCTION public.note_history_immutable_v1();
CREATE TRIGGER note_lineage_resolution_parent_immutable_trg BEFORE UPDATE OR DELETE ON public.note_lineage_resolution_parent
    FOR EACH ROW EXECUTE FUNCTION public.note_history_immutable_v1();
CREATE TRIGGER note_lineage_resolution_parent_validate_trg BEFORE INSERT ON public.note_lineage_resolution_parent
    FOR EACH ROW EXECUTE FUNCTION public.note_resolution_parent_validate_v1();
CREATE CONSTRAINT TRIGGER note_lineage_resolution_parent_complete_from_resolution_trg
    AFTER INSERT ON public.note_lineage_resolution DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW EXECUTE FUNCTION public.note_resolution_parent_complete_v1();
CREATE CONSTRAINT TRIGGER note_lineage_resolution_parent_complete_from_parent_trg
    AFTER INSERT ON public.note_lineage_resolution_parent DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW EXECUTE FUNCTION public.note_resolution_parent_complete_v1();
CREATE TRIGGER note_import_receipt_validate_trg BEFORE INSERT ON public.note_import_receipt
    FOR EACH ROW EXECUTE FUNCTION public.note_import_receipt_validate_v1();
CREATE TRIGGER note_import_receipt_immutable_trg BEFORE UPDATE OR DELETE ON public.note_import_receipt
    FOR EACH ROW EXECUTE FUNCTION public.note_history_immutable_v1();
CREATE TRIGGER note_import_checkpoint_validate_trg BEFORE INSERT ON public.note_import_checkpoint
    FOR EACH ROW EXECUTE FUNCTION public.note_import_checkpoint_validate_v1();
CREATE TRIGGER note_import_checkpoint_immutable_trg BEFORE UPDATE OR DELETE ON public.note_import_checkpoint
    FOR EACH ROW EXECUTE FUNCTION public.note_history_immutable_v1();

GRANT SELECT, INSERT ON public.attributed_note, public.attributed_note_evidence,
    public.note_lineage_resolution, public.note_lineage_resolution_parent,
    public.note_import_receipt, public.note_import_checkpoint TO operator;
GRANT SELECT ON public.attributed_note, public.attributed_note_evidence,
    public.note_lineage_resolution, public.note_lineage_resolution_parent TO render_ro;
