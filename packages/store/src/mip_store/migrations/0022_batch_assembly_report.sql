-- #622 S3: immutable, complete accounting for every training-batch assembly input.

CREATE FUNCTION batch_assembly_report_document_valid(document jsonb) RETURNS boolean
LANGUAGE plpgsql IMMUTABLE STRICT
SET search_path TO '$user','public' AS $$
DECLARE reason text;
BEGIN
  IF jsonb_typeof(document)<>'object'
     OR NOT document ?& ARRAY['report_id','spec_ref','batch_ref','refusal_ref','qualification',
                              'inputs','admitted','admitted_count','excluded',
                              'counts_by_reason','assembled_at','content_checksum']
     OR document-ARRAY['report_id','spec_ref','batch_ref','refusal_ref','qualification',
                       'inputs','admitted','admitted_count','excluded','counts_by_reason',
                       'assembled_at','content_checksum']<>'{}'::jsonb
     OR jsonb_typeof(document->'report_id')<>'string'
     OR jsonb_typeof(document->'spec_ref')<>'string'
     OR jsonb_typeof(document->'qualification')<>'string'
     OR jsonb_typeof(document->'assembled_at')<>'string'
     OR jsonb_typeof(document->'content_checksum')<>'string'
     OR document->>'report_id' !~ '^batch-assembly-report-[0-9a-f]{64}$'
     OR document->>'spec_ref' !~ '^[0-9a-f]{64}$'
     OR document->>'content_checksum' !~ '^[0-9a-f]{64}$'
     OR document->>'qualification' NOT IN ('experimental','qualified')
     OR document->>'assembled_at' !~
        '^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?(Z|[+-]\d{2}:\d{2})$'
     OR jsonb_typeof(document->'inputs')<>'array'
     OR jsonb_typeof(document->'admitted')<>'array'
     OR jsonb_typeof(document->'excluded')<>'array'
     OR jsonb_typeof(document->'counts_by_reason')<>'object'
     OR jsonb_typeof(document->'admitted_count')<>'number'
     OR document->>'admitted_count' !~ '^(0|[1-9][0-9]*)$'
     OR NOT (
       (jsonb_typeof(document->'batch_ref')='string'
        AND document->>'batch_ref' ~ '^[0-9a-f]{64}$'
        AND document->'refusal_ref'='null'::jsonb)
       OR (jsonb_typeof(document->'refusal_ref')='string'
           AND document->>'refusal_ref' ~ '^[0-9a-f]{64}$'
           AND document->'batch_ref'='null'::jsonb))
     OR (document->>'admitted_count')::integer IS DISTINCT FROM
        jsonb_array_length(document->'admitted')
     OR jsonb_array_length(document->'inputs')<>
        jsonb_array_length(document->'admitted')+jsonb_array_length(document->'excluded')
     OR EXISTS (
          SELECT 1 FROM jsonb_array_elements(document->'inputs') row
           WHERE jsonb_typeof(row)<>'object'
              OR NOT row ?& ARRAY['input_ref','transition_ref']
              OR row-ARRAY['input_ref','transition_ref']<>'{}'::jsonb
              OR jsonb_typeof(row->'input_ref')<>'string'
              OR row->>'input_ref' !~ '^[0-9a-f]{64}$'
              OR jsonb_typeof(row->'transition_ref')<>'string'
              OR btrim(row->>'transition_ref')='')
     OR EXISTS (
          SELECT 1 FROM jsonb_array_elements(document->'admitted') row
           WHERE jsonb_typeof(row)<>'object'
              OR NOT row ?& ARRAY['input_ref','transition_ref','appearance_ref',
                                   'rate_decision_ref','evidence_scope','origin_class',
                                   'attribution_eligible']
              OR row-ARRAY['input_ref','transition_ref','appearance_ref','rate_decision_ref',
                           'evidence_scope','origin_class','attribution_eligible']<>'{}'::jsonb
              OR jsonb_typeof(row->'input_ref')<>'string'
              OR row->>'input_ref' !~ '^[0-9a-f]{64}$'
              OR jsonb_typeof(row->'transition_ref')<>'string'
              OR btrim(row->>'transition_ref')=''
              OR jsonb_typeof(row->'appearance_ref')<>'string'
              OR btrim(row->>'appearance_ref')=''
              OR jsonb_typeof(row->'rate_decision_ref')<>'string'
              OR btrim(row->>'rate_decision_ref')=''
              OR jsonb_typeof(row->'evidence_scope')<>'string'
              OR row->>'evidence_scope' NOT IN ('fixture','shadow','production')
              OR jsonb_typeof(row->'origin_class')<>'string'
              OR row->>'origin_class' NOT IN ('synthetic','recorded_fixture','live')
              OR jsonb_typeof(row->'attribution_eligible')<>'boolean')
     OR EXISTS (
          SELECT 1 FROM jsonb_array_elements(document->'excluded') row
           WHERE jsonb_typeof(row)<>'object'
              OR NOT row ?& ARRAY['input_ref','transition_ref','reason','detail']
              OR row-ARRAY['input_ref','transition_ref','reason','detail']<>'{}'::jsonb
              OR jsonb_typeof(row->'input_ref')<>'string'
              OR row->>'input_ref' !~ '^[0-9a-f]{64}$'
              OR jsonb_typeof(row->'transition_ref')<>'string'
              OR btrim(row->>'transition_ref')=''
              OR jsonb_typeof(row->'reason')<>'string'
              OR COALESCE(row->>'reason' NOT IN ('no_appearance',
                   'appearance_lineage_incomplete','label_outside_window',
                   'label_class_not_admitted','duplicate_household','label_time_missing',
                   'subject_unresolvable'),true)
              OR jsonb_typeof(row->'detail')<>'string'
              OR btrim(row->>'detail')='')
     OR (SELECT count(DISTINCT row->>'input_ref')
           FROM jsonb_array_elements(document->'inputs') row)<>
        jsonb_array_length(document->'inputs')
     OR (SELECT count(DISTINCT row->>'input_ref')
           FROM jsonb_array_elements((document->'admitted')||(document->'excluded')) row)<>
        jsonb_array_length(document->'inputs')
     OR (SELECT count(DISTINCT row->>'transition_ref')
           FROM jsonb_array_elements(document->'admitted') row)<>
        jsonb_array_length(document->'admitted')
     OR (SELECT count(DISTINCT row->>'appearance_ref')
           FROM jsonb_array_elements(document->'admitted') row)<>
        jsonb_array_length(document->'admitted')
     OR (SELECT count(DISTINCT row->>'rate_decision_ref')
           FROM jsonb_array_elements(document->'admitted') row)<>
        jsonb_array_length(document->'admitted')
     OR EXISTS (
          SELECT 1
            FROM jsonb_array_elements((document->'admitted')||(document->'excluded')) row
           WHERE NOT EXISTS (
             SELECT 1 FROM jsonb_array_elements(document->'inputs') input
              WHERE input->>'input_ref'=row->>'input_ref'
                AND input->>'transition_ref'=row->>'transition_ref'))
     OR (SELECT count(*) FROM jsonb_object_keys(document->'counts_by_reason'))<>7
     OR EXISTS (
          SELECT 1 FROM jsonb_each(document->'counts_by_reason') item
           WHERE jsonb_typeof(item.value)<>'number'
              OR item.value#>>'{}' !~ '^(0|[1-9][0-9]*)$')
  THEN RETURN false;
  END IF;

  FOREACH reason IN ARRAY ARRAY['no_appearance','appearance_lineage_incomplete',
    'label_outside_window','label_class_not_admitted','duplicate_household',
    'label_time_missing','subject_unresolvable']
  LOOP
    IF NOT document->'counts_by_reason' ? reason
       OR (document->'counts_by_reason'->>reason)::integer IS DISTINCT FROM
          (SELECT count(*) FROM jsonb_array_elements(document->'excluded') row
            WHERE row->>'reason'=reason)
    THEN RETURN false;
    END IF;
  END LOOP;
  RETURN true;
EXCEPTION WHEN others THEN
  RETURN false;
END $$;

CREATE TABLE batch_assembly_report (
  report_id text PRIMARY KEY,
  spec_ref text NOT NULL REFERENCES outcome_batch_spec(content_checksum),
  batch_ref text UNIQUE REFERENCES training_batch(content_checksum),
  refusal_ref text UNIQUE REFERENCES training_refusal(content_checksum),
  qualification text NOT NULL CHECK (qualification IN ('experimental','qualified')),
  admitted_count integer NOT NULL CHECK (admitted_count>=0),
  excluded_count integer NOT NULL CHECK (excluded_count>=0),
  content_checksum text UNIQUE NOT NULL CHECK (content_checksum ~ '^[0-9a-f]{64}$'),
  report_json jsonb NOT NULL,
  CHECK ((batch_ref IS NULL)<>(refusal_ref IS NULL)),
  CHECK (report_id='batch-assembly-report-'||content_checksum),
  CHECK (report_json->>'report_id' IS NOT DISTINCT FROM report_id),
  CHECK (report_json->>'spec_ref' IS NOT DISTINCT FROM spec_ref),
  CHECK (report_json->>'batch_ref' IS NOT DISTINCT FROM batch_ref),
  CHECK (report_json->>'refusal_ref' IS NOT DISTINCT FROM refusal_ref),
  CHECK (report_json->>'qualification' IS NOT DISTINCT FROM qualification),
  CHECK ((report_json->>'admitted_count')::integer IS NOT DISTINCT FROM admitted_count),
  CHECK (jsonb_array_length(report_json->'excluded') IS NOT DISTINCT FROM excluded_count),
  CHECK (report_json->>'content_checksum' IS NOT DISTINCT FROM content_checksum),
  CHECK (batch_assembly_report_document_valid(report_json)),
  CHECK (content_checksum=learning_checksum(report_json-'report_id'-'content_checksum'))
);

CREATE FUNCTION batch_assembly_report_lineage_guard() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO pg_catalog,public AS $$
DECLARE
  spec_doc jsonb; terminal_doc jsonb; admitted jsonb; example jsonb;
  transition_doc jsonb; appearance_doc jsonb; decision_doc jsonb;
  expected_qualification text; admitted_households text[] := ARRAY[]::text[];
  ordinal integer := 0;
BEGIN
  SELECT spec_json INTO STRICT spec_doc FROM outcome_batch_spec
   WHERE content_checksum=NEW.spec_ref;
  IF NEW.batch_ref IS NOT NULL THEN
    SELECT batch_json INTO STRICT terminal_doc FROM training_batch
     WHERE content_checksum=NEW.batch_ref AND spec_ref=NEW.spec_ref;
    IF terminal_doc->>'assembled_at' IS DISTINCT FROM NEW.report_json->>'assembled_at'
       OR jsonb_array_length(terminal_doc->'examples')<>NEW.admitted_count
       OR (SELECT count(DISTINCT element->>'household_ref')
             FROM jsonb_array_elements(terminal_doc->'examples') element)<>
          NEW.admitted_count THEN
      RAISE EXCEPTION 'assembly report does not match its persisted training batch'
        USING ERRCODE='MI022';
    END IF;
  ELSE
    SELECT refusal_json INTO STRICT terminal_doc FROM training_refusal
     WHERE content_checksum=NEW.refusal_ref AND spec_ref=NEW.spec_ref;
    IF terminal_doc->>'refused_at' IS DISTINCT FROM NEW.report_json->>'assembled_at'
       OR (terminal_doc->>'sample_size')::integer<>NEW.admitted_count THEN
      RAISE EXCEPTION 'assembly report does not match its persisted training refusal'
        USING ERRCODE='MI022';
    END IF;
  END IF;

  expected_qualification := CASE
    WHEN spec_doc->>'evidence_scope'='production' AND spec_doc->>'origin_class'='live'
    THEN 'qualified' ELSE 'experimental' END;
  IF NEW.qualification<>expected_qualification THEN
    RAISE EXCEPTION 'assembly qualification disagrees with its persisted specification'
      USING ERRCODE='MI022';
  END IF;

  FOR admitted IN SELECT value FROM jsonb_array_elements(NEW.report_json->'admitted')
  LOOP
    IF NEW.batch_ref IS NOT NULL THEN
      example := terminal_doc->'examples'->ordinal;
      IF example IS NULL
         OR example->>'transition_ref' IS DISTINCT FROM admitted->>'transition_ref'
         OR example->>'appearance_ref' IS DISTINCT FROM admitted->>'appearance_ref' THEN
        RAISE EXCEPTION 'assembly admitted rows differ from persisted batch examples'
          USING ERRCODE='MI022';
      END IF;
    END IF;
    IF NEW.qualification='qualified' THEN
      IF admitted->>'evidence_scope'<>'production'
         OR admitted->>'origin_class'<>'live'
         OR COALESCE((admitted->>'attribution_eligible')::boolean,false) IS NOT TRUE THEN
        RAISE EXCEPTION 'qualified assembly row is not attributable production/live lineage'
          USING ERRCODE='MI022';
      END IF;
      SELECT transition_json INTO STRICT transition_doc FROM phase85_behavior_transition
       WHERE transition_id=admitted->>'transition_ref';
      SELECT appearance_json INTO STRICT appearance_doc FROM phase85_outcome_appearance
       WHERE appearance_id=admitted->>'appearance_ref';
      SELECT decision_json INTO STRICT decision_doc FROM phase85_rate_decision
       WHERE decision_id=admitted->>'rate_decision_ref';

      IF transition_doc->>'attribution_state'<>'attributed'
         OR NOT (spec_doc->'label_classes' ? (transition_doc->>'behavior_class'))
         OR (transition_doc->>'source_event_at')::timestamptz<
              (spec_doc->>'window_start')::timestamptz
         OR (transition_doc->>'source_event_at')::timestamptz>=
              (spec_doc->>'window_end')::timestamptz
         OR transition_doc->>'appearance_id' IS DISTINCT FROM appearance_doc->>'appearance_id'
         OR appearance_doc->>'rate_decision_id' IS DISTINCT FROM decision_doc->>'decision_id'
         OR appearance_doc->>'household_id' IS DISTINCT FROM
              transition_doc->>'product_household_id'
         OR transition_doc->>'lead_event_id' IS DISTINCT FROM appearance_doc->>'lead_event_id'
         OR transition_doc->>'lead_event_id' IS DISTINCT FROM decision_doc->>'lead_event_id'
         OR transition_doc->>'lead_revision_id' IS DISTINCT FROM
              appearance_doc->>'lead_revision_id'
         OR transition_doc->>'lead_revision_id' IS DISTINCT FROM
              decision_doc->>'lead_revision_id'
         OR transition_doc->>'source_id' IS DISTINCT FROM decision_doc->>'source_id'
         OR transition_doc->>'subject_node_id' IS DISTINCT FROM decision_doc->>'subject_node_id'
         OR transition_doc->>'assignment_id' IS DISTINCT FROM decision_doc->>'assignment_id'
         OR transition_doc->>'product_household_id' IS DISTINCT FROM
              decision_doc->>'product_household_id'
         OR transition_doc->>'product_person_id' IS DISTINCT FROM
              decision_doc->>'product_person_id'
         OR transition_doc->>'evidence_scope'<>'production'
         OR appearance_doc->>'evidence_scope'<>'production'
         OR decision_doc->>'evidence_scope'<>'production'
         OR transition_doc->>'origin_class'<>'live'
         OR appearance_doc->>'origin_class'<>'live'
         OR decision_doc->>'origin_class'<>'live'
         OR COALESCE((appearance_doc->>'attribution_eligible')::boolean,false) IS NOT TRUE
         OR decision_doc->>'state'<>'surfaced'
         OR (decision_doc->>'decided_at')::timestamptz>
              (appearance_doc->>'appeared_at')::timestamptz
         OR (appearance_doc->>'appeared_at')::timestamptz>
              (transition_doc->>'source_event_at')::timestamptz
      THEN RAISE EXCEPTION 'qualified assembly report has invalid persisted outcome lineage'
        USING ERRCODE='MI022';
      END IF;
      IF transition_doc->>'product_household_id'=ANY(admitted_households) THEN
        RAISE EXCEPTION 'qualified assembly report admits a household more than once'
          USING ERRCODE='MI022';
      END IF;
      admitted_households:=array_append(
        admitted_households,transition_doc->>'product_household_id');
      IF NEW.batch_ref IS NOT NULL AND (
           example->>'household_ref' IS DISTINCT FROM
             transition_doc->>'product_household_id'
           OR example->>'label' IS DISTINCT FROM transition_doc->>'behavior_class'
           OR (example->>'label_time')::timestamptz IS DISTINCT FROM
             (transition_doc->>'source_event_at')::timestamptz) THEN
        RAISE EXCEPTION 'qualified assembly batch example rewrites its outcome transition'
          USING ERRCODE='MI022';
      END IF;
    END IF;
    ordinal := ordinal+1;
  END LOOP;
  RETURN NEW;
EXCEPTION WHEN no_data_found THEN
  RAISE EXCEPTION 'batch assembly report requires complete persisted lineage'
    USING ERRCODE='MI022';
END $$;

CREATE TRIGGER batch_assembly_report_lineage BEFORE INSERT ON batch_assembly_report
FOR EACH ROW EXECUTE FUNCTION batch_assembly_report_lineage_guard();
CREATE TRIGGER batch_assembly_report_immutable BEFORE UPDATE OR DELETE ON batch_assembly_report
FOR EACH ROW EXECUTE FUNCTION learning_history_immutable();

CREATE FUNCTION batch_qualified_scoring_candidate_valid(candidate_doc jsonb) RETURNS boolean
LANGUAGE plpgsql STABLE STRICT
SET search_path TO '$user','public' AS $$
DECLARE native_doc jsonb;
BEGIN
  IF candidate_doc->>'subject_kind'<>'scoring_model'
     OR candidate_doc->>'qualification'<>'qualified' THEN
    RETURN true;
  END IF;
  SELECT candidate_json INTO native_doc FROM learning_candidate_version
   WHERE content_checksum=candidate_doc->>'payload_ref';
  IF NOT FOUND THEN RETURN false; END IF;
  RETURN EXISTS (
    SELECT 1 FROM batch_assembly_report report
     WHERE report.batch_ref=native_doc->>'training_batch_ref'
       AND report.qualification='qualified');
END $$;

CREATE FUNCTION batch_qualified_adoption_guard() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO pg_catalog,public AS $$
DECLARE candidate_doc jsonb;
BEGIN
  IF TG_TABLE_NAME='adoption_candidate' THEN
    candidate_doc:=to_jsonb(NEW)->'document';
  ELSIF TG_TABLE_NAME='adoption_preregistration' THEN
    SELECT document INTO STRICT candidate_doc FROM adoption_candidate
     WHERE content_checksum=to_jsonb(NEW)->>'candidate_ref';
  ELSIF TG_TABLE_NAME='adoption_event'
        AND to_jsonb(NEW)#>>'{document,kind}'='promotion' THEN
    SELECT candidate.document INTO STRICT candidate_doc
      FROM adoption_decision decision
      JOIN adoption_candidate candidate ON candidate.content_checksum=decision.candidate_ref
     WHERE decision.content_checksum=to_jsonb(NEW)->>'decision_ref';
  ELSIF TG_TABLE_NAME='model_promotion_event'
        AND to_jsonb(NEW)#>>'{event_json,caller_context}'='service.adoption.promote' THEN
    SELECT candidate.document INTO STRICT candidate_doc
      FROM adoption_decision decision
      JOIN adoption_candidate candidate ON candidate.content_checksum=decision.candidate_ref
     WHERE decision.content_checksum=substring(
       to_jsonb(NEW)#>>'{event_json,confirmation}' FROM 10);
  ELSE
    RETURN NEW;
  END IF;
  IF NOT batch_qualified_scoring_candidate_valid(candidate_doc) THEN
    RAISE EXCEPTION 'qualified scoring adoption requires its exact qualified batch report'
      USING ERRCODE='MI022';
  END IF;
  RETURN NEW;
EXCEPTION WHEN no_data_found THEN
  RAISE EXCEPTION 'qualified scoring adoption requires complete persisted lineage'
    USING ERRCODE='MI022';
END $$;

CREATE TRIGGER adoption_candidate_batch_qualification BEFORE INSERT ON adoption_candidate
FOR EACH ROW EXECUTE FUNCTION batch_qualified_adoption_guard();
CREATE TRIGGER adoption_preregistration_batch_qualification
AFTER INSERT ON adoption_preregistration
FOR EACH ROW EXECUTE FUNCTION batch_qualified_adoption_guard();
CREATE TRIGGER adoption_event_batch_qualification BEFORE INSERT ON adoption_event
FOR EACH ROW EXECUTE FUNCTION batch_qualified_adoption_guard();
CREATE TRIGGER model_promotion_event_batch_qualification BEFORE INSERT ON model_promotion_event
FOR EACH ROW EXECUTE FUNCTION batch_qualified_adoption_guard();

REVOKE ALL ON FUNCTION batch_assembly_report_document_valid(jsonb) FROM PUBLIC;
REVOKE ALL ON FUNCTION batch_assembly_report_lineage_guard() FROM PUBLIC;
REVOKE ALL ON FUNCTION batch_qualified_scoring_candidate_valid(jsonb) FROM PUBLIC;
REVOKE ALL ON FUNCTION batch_qualified_adoption_guard() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION batch_assembly_report_document_valid(jsonb) TO learning_operator;
GRANT EXECUTE ON FUNCTION batch_qualified_scoring_candidate_valid(jsonb) TO learning_operator;
GRANT SELECT ON batch_assembly_report TO operator;
GRANT SELECT,INSERT ON batch_assembly_report TO learning_operator;
