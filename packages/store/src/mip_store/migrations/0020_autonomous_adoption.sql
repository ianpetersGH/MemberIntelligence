-- #622 S7: immutable autonomous-adoption lifecycle and compare-and-set ledger.

CREATE FUNCTION adoption_timestamptz(value text) RETURNS timestamptz
LANGUAGE plpgsql IMMUTABLE STRICT
SET search_path TO '$user','public' SET TimeZone TO 'UTC' SET DateStyle TO 'ISO, YMD' AS $$
BEGIN
  IF value !~ '^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?(Z|[+-]\d{2}:\d{2})$' THEN
    RAISE EXCEPTION 'adoption timestamps require canonical ISO-8601 with an explicit offset'
      USING ERRCODE='22007';
  END IF;
  RETURN value::timestamptz;
END $$;

CREATE TABLE adoption_candidate (
  candidate_id text PRIMARY KEY,
  content_checksum text UNIQUE NOT NULL CHECK (content_checksum ~ '^[0-9a-f]{64}$'),
  document jsonb NOT NULL CHECK (jsonb_typeof(document)='object'),
  CHECK (jsonb_strip_nulls(document) ?& ARRAY['candidate_id','content_checksum','subject_kind','subject_key','release_class','qualification','payload_ref','created_at']),
  CHECK (document->>'candidate_id'=candidate_id),
  CHECK (document->>'content_checksum'=content_checksum),
  CHECK (document->>'subject_kind' IN ('scoring_model','feature_set','engine_version','research_route','retrieval_route','review_policy')),
  CHECK (source_text_nonblank(document->>'subject_key')),
  CHECK (document->>'release_class' IN ('functional_measurement','learned_predictive','research_review_route')),
  CHECK (document->>'qualification' IN ('experimental','qualified')),
  CHECK (document->>'payload_ref' ~ '^[0-9a-f]{64}$'),
  CHECK (adoption_timestamptz(document->>'created_at') IS NOT NULL),
  CHECK (content_checksum=learning_checksum(document-'candidate_id'-'content_checksum'))
);

CREATE TABLE adoption_preregistration (
  preregistration_id text PRIMARY KEY,
  content_checksum text UNIQUE NOT NULL CHECK (content_checksum ~ '^[0-9a-f]{64}$'),
  document jsonb NOT NULL CHECK (jsonb_typeof(document)='object'),
  CHECK (jsonb_strip_nulls(document) ?& ARRAY['preregistration_id','content_checksum','candidate_ref','release_class','incumbent_ref','cohort_ref','frozen_at']),
  candidate_ref text GENERATED ALWAYS AS (document->>'candidate_ref') STORED NOT NULL REFERENCES adoption_candidate(content_checksum),
  frozen_at timestamptz GENERATED ALWAYS AS (adoption_timestamptz(document->>'frozen_at')) STORED NOT NULL,
  CHECK (document->>'preregistration_id'=preregistration_id),
  CHECK (document->>'content_checksum'=content_checksum),
  CHECK (document->>'candidate_ref'=candidate_ref),
  CHECK (adoption_timestamptz(document->>'frozen_at')=frozen_at),
  CHECK (content_checksum=learning_checksum(document-'preregistration_id'-'content_checksum'))
);

CREATE TABLE integrity_floor_result (
  result_id text PRIMARY KEY,
  content_checksum text UNIQUE NOT NULL CHECK (content_checksum ~ '^[0-9a-f]{64}$'),
  document jsonb NOT NULL CHECK (jsonb_typeof(document)='object'),
  CHECK (jsonb_strip_nulls(document) ?& ARRAY['result_id','content_checksum','candidate_ref','subject_kind','ran_at']),
  candidate_ref text GENERATED ALWAYS AS (document->>'candidate_ref') STORED NOT NULL REFERENCES adoption_candidate(content_checksum),
  ran_at timestamptz GENERATED ALWAYS AS (adoption_timestamptz(document->>'ran_at')) STORED NOT NULL,
  CHECK (document->>'result_id'=result_id),
  CHECK (document->>'content_checksum'=content_checksum),
  CHECK (document->>'candidate_ref'=candidate_ref),
  CHECK (adoption_timestamptz(document->>'ran_at')=ran_at),
  CHECK (content_checksum=learning_checksum(document-'result_id'-'content_checksum'))
);

CREATE TABLE adoption_evaluation (
  evaluation_id text PRIMARY KEY,
  content_checksum text UNIQUE NOT NULL CHECK (content_checksum ~ '^[0-9a-f]{64}$'),
  document jsonb NOT NULL CHECK (jsonb_typeof(document)='object'),
  CHECK (jsonb_strip_nulls(document) ?& ARRAY['evaluation_id','content_checksum','preregistration_ref','candidate_ref','release_class','integrity_result_ref','computed_at']),
  preregistration_ref text GENERATED ALWAYS AS (document->>'preregistration_ref') STORED NOT NULL REFERENCES adoption_preregistration(content_checksum),
  candidate_ref text GENERATED ALWAYS AS (document->>'candidate_ref') STORED NOT NULL REFERENCES adoption_candidate(content_checksum),
  integrity_result_ref text GENERATED ALWAYS AS (document->>'integrity_result_ref') STORED NOT NULL REFERENCES integrity_floor_result(content_checksum),
  computed_at timestamptz GENERATED ALWAYS AS (adoption_timestamptz(document->>'computed_at')) STORED NOT NULL,
  CHECK (document->>'evaluation_id'=evaluation_id),
  CHECK (document->>'content_checksum'=content_checksum),
  CHECK (document->>'preregistration_ref'=preregistration_ref),
  CHECK (document->>'candidate_ref'=candidate_ref),
  CHECK (document->>'integrity_result_ref'=integrity_result_ref),
  CHECK (adoption_timestamptz(document->>'computed_at')=computed_at),
  CHECK (content_checksum=learning_checksum(document-'evaluation_id'-'content_checksum'))
);

CREATE TABLE acceptance_evidence (
  acceptance_evidence_id text PRIMARY KEY,
  content_checksum text UNIQUE NOT NULL CHECK (content_checksum ~ '^[0-9a-f]{64}$'),
  document jsonb NOT NULL CHECK (jsonb_typeof(document)='object'),
  CHECK (jsonb_strip_nulls(document) ?& ARRAY['acceptance_evidence_id','content_checksum','preregistration_ref','evaluation_ref','integrity_result_ref','candidate']),
  preregistration_ref text GENERATED ALWAYS AS (document->>'preregistration_ref') STORED NOT NULL REFERENCES adoption_preregistration(content_checksum),
  evaluation_ref text GENERATED ALWAYS AS (document->>'evaluation_ref') STORED UNIQUE NOT NULL REFERENCES adoption_evaluation(content_checksum),
  integrity_result_ref text GENERATED ALWAYS AS (document->>'integrity_result_ref') STORED NOT NULL REFERENCES integrity_floor_result(content_checksum),
  candidate_ref text GENERATED ALWAYS AS (document#>>'{candidate,content_checksum}') STORED NOT NULL REFERENCES adoption_candidate(content_checksum),
  CHECK (document->>'acceptance_evidence_id'=acceptance_evidence_id),
  CHECK (document->>'content_checksum'=content_checksum),
  CHECK (document->>'preregistration_ref'=preregistration_ref),
  CHECK (document->>'evaluation_ref'=evaluation_ref),
  CHECK (document->>'integrity_result_ref'=integrity_result_ref),
  CHECK (document#>>'{candidate,content_checksum}'=candidate_ref),
  CHECK (content_checksum=learning_checksum(document-'acceptance_evidence_id'-'content_checksum'))
);

CREATE TABLE adoption_decision (
  decision_id text PRIMARY KEY,
  content_checksum text UNIQUE NOT NULL CHECK (content_checksum ~ '^[0-9a-f]{64}$'),
  document jsonb NOT NULL CHECK (jsonb_typeof(document)='object'),
  CHECK (jsonb_strip_nulls(document) ?& ARRAY['decision_id','content_checksum','evaluation_ref','preregistration_ref','candidate_ref','release_class','outcome','decided_at']),
  evaluation_ref text GENERATED ALWAYS AS (document->>'evaluation_ref') STORED NOT NULL REFERENCES adoption_evaluation(content_checksum),
  preregistration_ref text GENERATED ALWAYS AS (document->>'preregistration_ref') STORED NOT NULL REFERENCES adoption_preregistration(content_checksum),
  candidate_ref text GENERATED ALWAYS AS (document->>'candidate_ref') STORED NOT NULL REFERENCES adoption_candidate(content_checksum),
  outcome text GENERATED ALWAYS AS (document->>'outcome') STORED NOT NULL CHECK (outcome IN ('promote','keep_incumbent','insufficient_evidence','rejected_integrity')),
  reevaluate_earliest_at timestamptz GENERATED ALWAYS AS (adoption_timestamptz(document#>>'{reevaluate_when,earliest_at}')) STORED,
  CHECK (document->>'decision_id'=decision_id),
  CHECK (document->>'content_checksum'=content_checksum),
  CHECK (document->>'evaluation_ref'=evaluation_ref),
  CHECK (document->>'preregistration_ref'=preregistration_ref),
  CHECK (document->>'candidate_ref'=candidate_ref),
  CHECK (document->>'outcome'=outcome),
  CHECK ((outcome='insufficient_evidence')=(reevaluate_earliest_at IS NOT NULL)),
  CHECK (content_checksum=learning_checksum(document-'decision_id'-'content_checksum')),
  UNIQUE (evaluation_ref)
);

CREATE TABLE canary_window (
  window_id text PRIMARY KEY,
  content_checksum text UNIQUE NOT NULL CHECK (content_checksum ~ '^[0-9a-f]{64}$'),
  document jsonb NOT NULL CHECK (jsonb_typeof(document)='object'),
  CHECK (jsonb_strip_nulls(document) ?& ARRAY['window_id','content_checksum','decision_ref','candidate_ref','subject_key','share','max_units','opens_at','closes_at','unit_refs','shadow_cohort_ref']),
  decision_ref text GENERATED ALWAYS AS (document->>'decision_ref') STORED UNIQUE NOT NULL REFERENCES adoption_decision(content_checksum),
  candidate_ref text GENERATED ALWAYS AS (document->>'candidate_ref') STORED NOT NULL REFERENCES adoption_candidate(content_checksum),
  subject_key text GENERATED ALWAYS AS (document->>'subject_key') STORED NOT NULL,
  opens_at timestamptz GENERATED ALWAYS AS (adoption_timestamptz(document->>'opens_at')) STORED NOT NULL,
  closes_at timestamptz GENERATED ALWAYS AS (adoption_timestamptz(document->>'closes_at')) STORED NOT NULL CHECK (closes_at>opens_at),
  CHECK (document->>'window_id'=window_id),
  CHECK (document->>'content_checksum'=content_checksum),
  CHECK (document->>'decision_ref'=decision_ref),
  CHECK (document->>'candidate_ref'=candidate_ref),
  CHECK (document->>'subject_key'=subject_key),
  CHECK ((document->>'share')::numeric>0 AND (document->>'share')::numeric<=0.20),
  CHECK ((document->>'max_units')::integer BETWEEN 1 AND 25),
  CHECK (jsonb_typeof(document->'unit_refs')='array'
         AND jsonb_array_length(document->'unit_refs') BETWEEN 1 AND (document->>'max_units')::integer),
  CHECK (document->>'shadow_cohort_ref'=learning_checksum(document->'unit_refs')),
  CHECK (content_checksum=learning_checksum(document-'window_id'-'content_checksum'))
);

CREATE TABLE canary_execution_receipt (
  execution_id text PRIMARY KEY,
  content_checksum text UNIQUE NOT NULL CHECK (content_checksum ~ '^[0-9a-f]{64}$'),
  document jsonb NOT NULL CHECK (jsonb_typeof(document)='object'),
  CHECK (jsonb_strip_nulls(document) ?& ARRAY['execution_id','content_checksum','window_ref','decision_ref','candidate_ref','unit_refs','output_refs','executed_at']),
  window_ref text GENERATED ALWAYS AS (document->>'window_ref') STORED UNIQUE NOT NULL REFERENCES canary_window(content_checksum),
  decision_ref text GENERATED ALWAYS AS (document->>'decision_ref') STORED NOT NULL REFERENCES adoption_decision(content_checksum),
  candidate_ref text GENERATED ALWAYS AS (document->>'candidate_ref') STORED NOT NULL REFERENCES adoption_candidate(content_checksum),
  executed_at timestamptz GENERATED ALWAYS AS (adoption_timestamptz(document->>'executed_at')) STORED NOT NULL,
  CHECK (document->>'execution_id'=execution_id),
  CHECK (document->>'content_checksum'=content_checksum),
  CHECK (jsonb_typeof(document->'unit_refs')='array'
         AND jsonb_typeof(document->'output_refs')='array'
         AND jsonb_array_length(document->'unit_refs')>0
         AND jsonb_array_length(document->'output_refs')=jsonb_array_length(document->'unit_refs')),
  CHECK (content_checksum=learning_checksum(document-'execution_id'-'content_checksum'))
);

CREATE TABLE canary_assessment (
  assessment_id text PRIMARY KEY,
  content_checksum text UNIQUE NOT NULL CHECK (content_checksum ~ '^[0-9a-f]{64}$'),
  document jsonb NOT NULL CHECK (jsonb_typeof(document)='object'),
  CHECK (jsonb_strip_nulls(document) ?& ARRAY['assessment_id','content_checksum','window_ref','candidate_ref','integrity_result_ref','signal_values','observed_at']),
  window_ref text GENERATED ALWAYS AS (document->>'window_ref') STORED UNIQUE NOT NULL REFERENCES canary_window(content_checksum),
  candidate_ref text GENERATED ALWAYS AS (document->>'candidate_ref') STORED NOT NULL REFERENCES adoption_candidate(content_checksum),
  integrity_result_ref text GENERATED ALWAYS AS (document->>'integrity_result_ref') STORED NOT NULL REFERENCES integrity_floor_result(content_checksum),
  observed_at timestamptz GENERATED ALWAYS AS (adoption_timestamptz(document->>'observed_at')) STORED NOT NULL,
  CHECK (document->>'assessment_id'=assessment_id),
  CHECK (document->>'content_checksum'=content_checksum),
  CHECK (document->>'window_ref'=window_ref),
  CHECK (document->>'candidate_ref'=candidate_ref),
  CHECK (document->>'integrity_result_ref'=integrity_result_ref),
  CHECK (content_checksum=learning_checksum(document-'assessment_id'-'content_checksum'))
);

CREATE TABLE adoption_event (
  event_id text PRIMARY KEY,
  subject_kind text NOT NULL,
  subject_key text NOT NULL,
  sequence integer NOT NULL CHECK (sequence>=1),
  decision_ref text NOT NULL REFERENCES adoption_decision(content_checksum),
  prior_version_checksum text NOT NULL CHECK (prior_version_checksum ~ '^[0-9a-f]{64}$'),
  new_version_checksum text NOT NULL CHECK (new_version_checksum ~ '^[0-9a-f]{64}$'),
  content_checksum text UNIQUE NOT NULL CHECK (content_checksum ~ '^[0-9a-f]{64}$'),
  document jsonb NOT NULL CHECK (jsonb_typeof(document)='object'),
  CHECK (jsonb_strip_nulls(document) ?& ARRAY['event_id','content_checksum','subject_kind','subject_key','sequence','kind','decision_ref','prior_version_checksum','new_version_checksum','new_payload_ref','caller_context']),
  UNIQUE (subject_kind,subject_key,sequence),
  CHECK (document->>'event_id'=event_id),
  CHECK (document->>'subject_kind'=subject_kind),
  CHECK (document->>'subject_key'=subject_key),
  CHECK ((document->>'sequence')::integer=sequence),
  CHECK (document->>'decision_ref'=decision_ref),
  CHECK (document->>'prior_version_checksum'=prior_version_checksum),
  CHECK (document->>'new_version_checksum'=new_version_checksum),
  CHECK (document->>'content_checksum'=content_checksum),
  CHECK (content_checksum=learning_checksum(document-'event_id'-'content_checksum'))
);

CREATE FUNCTION adoption_lineage_guard() RETURNS trigger
LANGUAGE plpgsql SET search_path TO '$user','public' AS $$
DECLARE candidate adoption_candidate%ROWTYPE; prereg adoption_preregistration%ROWTYPE;
        integrity integrity_floor_result%ROWTYPE;
        evaluation adoption_evaluation%ROWTYPE; evidence acceptance_evidence%ROWTYPE;
        decision adoption_decision%ROWTYPE; canary canary_window%ROWTYPE;
BEGIN
  IF TG_TABLE_NAME='adoption_preregistration' THEN
    SELECT * INTO candidate FROM adoption_candidate WHERE content_checksum=NEW.candidate_ref;
    IF candidate.document->>'qualification' IS DISTINCT FROM 'qualified'
       OR candidate.document->>'release_class' IS DISTINCT FROM NEW.document->>'release_class'
       OR (candidate.document->>'created_at')::timestamptz>NEW.frozen_at THEN
      RAISE EXCEPTION 'pre-registration does not match one qualified candidate' USING ERRCODE='MI020';
    END IF;
  ELSIF TG_TABLE_NAME='integrity_floor_result' THEN
    SELECT * INTO candidate FROM adoption_candidate WHERE content_checksum=NEW.candidate_ref;
    IF candidate.document->>'subject_kind' IS DISTINCT FROM NEW.document->>'subject_kind' THEN
      RAISE EXCEPTION 'integrity result subject does not match its candidate' USING ERRCODE='MI020';
    END IF;
  ELSIF TG_TABLE_NAME='adoption_evaluation' THEN
    SELECT * INTO prereg FROM adoption_preregistration WHERE content_checksum=NEW.preregistration_ref;
    SELECT * INTO integrity FROM integrity_floor_result WHERE content_checksum=NEW.integrity_result_ref;
    IF prereg.candidate_ref IS DISTINCT FROM NEW.candidate_ref
       OR integrity.candidate_ref IS DISTINCT FROM NEW.candidate_ref
       OR prereg.document->>'release_class' IS DISTINCT FROM NEW.document->>'release_class' THEN
      RAISE EXCEPTION 'evaluation lineage does not identify one candidate' USING ERRCODE='MI020';
    END IF;
    IF NOT prereg.frozen_at<integrity.ran_at OR integrity.ran_at>NEW.computed_at THEN
      RAISE EXCEPTION 'evaluation chronology does not follow pre-registration' USING ERRCODE='MI020';
    END IF;
  ELSIF TG_TABLE_NAME='acceptance_evidence' THEN
    SELECT * INTO evaluation FROM adoption_evaluation WHERE content_checksum=NEW.evaluation_ref;
    SELECT * INTO candidate FROM adoption_candidate WHERE content_checksum=NEW.candidate_ref;
    IF evaluation.preregistration_ref IS DISTINCT FROM NEW.preregistration_ref
       OR evaluation.integrity_result_ref IS DISTINCT FROM NEW.integrity_result_ref
       OR evaluation.candidate_ref IS DISTINCT FROM NEW.candidate_ref
       OR NEW.document->'candidate' IS DISTINCT FROM candidate.document THEN
      RAISE EXCEPTION 'acceptance evidence lineage does not match its evaluation' USING ERRCODE='MI020';
    END IF;
  ELSIF TG_TABLE_NAME='adoption_decision' THEN
    SELECT * INTO evaluation FROM adoption_evaluation WHERE content_checksum=NEW.evaluation_ref;
    SELECT * INTO evidence FROM acceptance_evidence WHERE evaluation_ref=NEW.evaluation_ref;
    IF NOT FOUND OR evaluation.preregistration_ref IS DISTINCT FROM NEW.preregistration_ref
       OR evaluation.candidate_ref IS DISTINCT FROM NEW.candidate_ref
       OR evidence.preregistration_ref IS DISTINCT FROM NEW.preregistration_ref
       OR evidence.candidate_ref IS DISTINCT FROM NEW.candidate_ref
       OR evidence.integrity_result_ref IS DISTINCT FROM evaluation.integrity_result_ref
       OR NEW.document->>'release_class' IS DISTINCT FROM evaluation.document->>'release_class' THEN
      RAISE EXCEPTION 'decision requires the complete persisted evidence chain' USING ERRCODE='MI020';
    END IF;
  ELSIF TG_TABLE_NAME='canary_window' THEN
    SELECT * INTO decision FROM adoption_decision WHERE content_checksum=NEW.decision_ref;
    SELECT * INTO candidate FROM adoption_candidate WHERE content_checksum=NEW.candidate_ref;
    IF decision.outcome IS DISTINCT FROM 'promote'
       OR decision.candidate_ref IS DISTINCT FROM NEW.candidate_ref
       OR candidate.document->>'subject_key' IS DISTINCT FROM NEW.subject_key THEN
      RAISE EXCEPTION 'canary requires its candidate promotion decision' USING ERRCODE='MI020';
    END IF;
  ELSIF TG_TABLE_NAME='canary_execution_receipt' THEN
    SELECT * INTO canary FROM canary_window WHERE content_checksum=NEW.window_ref;
    IF canary.decision_ref IS DISTINCT FROM NEW.decision_ref
       OR canary.candidate_ref IS DISTINCT FROM NEW.candidate_ref
       OR canary.document->'unit_refs' IS DISTINCT FROM NEW.document->'unit_refs'
       OR NEW.executed_at<canary.opens_at THEN
      RAISE EXCEPTION 'canary execution does not match its immutable window' USING ERRCODE='MI020';
    END IF;
  ELSIF TG_TABLE_NAME='canary_assessment' THEN
    SELECT * INTO canary FROM canary_window WHERE content_checksum=NEW.window_ref;
    SELECT * INTO integrity FROM integrity_floor_result WHERE content_checksum=NEW.integrity_result_ref;
    IF ((NEW.document->>'trigger' IS NULL
         OR NEW.document->>'trigger' NOT IN ('integrity_violation','superseded'))
        AND NOT EXISTS (SELECT 1 FROM canary_execution_receipt execution
                         WHERE execution.window_ref=NEW.window_ref))
       OR canary.candidate_ref IS DISTINCT FROM NEW.candidate_ref
       OR integrity.candidate_ref IS DISTINCT FROM NEW.candidate_ref
       OR (NEW.document->>'trigger'='integrity_violation'
           AND jsonb_array_length(integrity.document->'failures')=0)
       OR NEW.observed_at<canary.closes_at THEN
      RAISE EXCEPTION 'canary assessment lineage does not match its closed window' USING ERRCODE='MI020';
    END IF;
  END IF;
  RETURN NEW;
END $$;

CREATE TRIGGER adoption_evaluation_lineage AFTER INSERT ON adoption_evaluation
FOR EACH ROW EXECUTE FUNCTION adoption_lineage_guard();
CREATE TRIGGER adoption_preregistration_lineage AFTER INSERT ON adoption_preregistration
FOR EACH ROW EXECUTE FUNCTION adoption_lineage_guard();
CREATE TRIGGER integrity_floor_result_lineage AFTER INSERT ON integrity_floor_result
FOR EACH ROW EXECUTE FUNCTION adoption_lineage_guard();
CREATE TRIGGER acceptance_evidence_lineage AFTER INSERT ON acceptance_evidence
FOR EACH ROW EXECUTE FUNCTION adoption_lineage_guard();
CREATE TRIGGER adoption_decision_lineage AFTER INSERT ON adoption_decision
FOR EACH ROW EXECUTE FUNCTION adoption_lineage_guard();
CREATE TRIGGER canary_window_lineage AFTER INSERT ON canary_window
FOR EACH ROW EXECUTE FUNCTION adoption_lineage_guard();
CREATE TRIGGER canary_execution_receipt_lineage AFTER INSERT ON canary_execution_receipt
FOR EACH ROW EXECUTE FUNCTION adoption_lineage_guard();
CREATE TRIGGER canary_assessment_lineage AFTER INSERT ON canary_assessment
FOR EACH ROW EXECUTE FUNCTION adoption_lineage_guard();

CREATE OR REPLACE FUNCTION learning_append_adoption(event_doc jsonb, expected_current text)
RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path TO pg_catalog,public AS $$
DECLARE latest adoption_event%ROWTYPE; replay adoption_event%ROWTYPE;
        next_sequence integer; live text; decision adoption_decision%ROWTYPE;
BEGIN
  IF NOT learning_write_allowed() THEN
    RAISE EXCEPTION 'adoption append requires learning write authority' USING ERRCODE='42501';
  END IF;
  IF event_doc->>'kind' NOT IN ('promotion','rollback','disable') THEN
    RAISE EXCEPTION 'adoption event kind is not supported';
  END IF;
  IF event_doc->>'caller_context' IS DISTINCT FROM
     (CASE event_doc->>'kind'
       WHEN 'promotion' THEN 'service.adoption.promote'
       WHEN 'rollback' THEN 'service.adoption.rollback'
       ELSE 'service.adoption.disable' END) THEN
    RAISE EXCEPTION 'adoption event kind and caller context disagree';
  END IF;
  PERFORM pg_advisory_xact_lock(hashtextextended(
    jsonb_build_array(event_doc->>'subject_kind',event_doc->>'subject_key')::text,0));
  SELECT * INTO replay FROM adoption_event existing
   WHERE existing.event_id=event_doc->>'event_id';
  IF FOUND THEN
    IF replay.document=event_doc THEN RETURN replay.document; END IF;
    RAISE EXCEPTION 'adoption event identity collision';
  END IF;
  SELECT * INTO latest FROM adoption_event ledger
   WHERE ledger.subject_kind=event_doc->>'subject_kind'
     AND ledger.subject_key=event_doc->>'subject_key'
   ORDER BY sequence DESC LIMIT 1 FOR UPDATE;
  live := CASE WHEN FOUND THEN latest.new_version_checksum ELSE expected_current END;
  next_sequence := CASE WHEN FOUND THEN latest.sequence+1 ELSE 1 END;
  IF live<>expected_current THEN
    RAISE EXCEPTION 'the adopted version is %, not %',live,expected_current;
  END IF;
  IF event_doc->>'prior_version_checksum'<>live THEN
    RAISE EXCEPTION 'an adoption event must name the live prior version';
  END IF;
  IF (event_doc->>'sequence')::integer<>next_sequence THEN
    RAISE EXCEPTION 'adoption event sequence numbers are dense and ordered';
  END IF;
  SELECT * INTO decision FROM adoption_decision WHERE content_checksum=event_doc->>'decision_ref';
  IF NOT FOUND THEN RAISE EXCEPTION 'adoption event requires a persisted decision'; END IF;
  IF event_doc->>'kind'='promotion' THEN
    IF decision.outcome<>'promote' THEN
      RAISE EXCEPTION 'promotion requires a promote decision';
    END IF;
    IF NOT EXISTS (
      SELECT 1 FROM adoption_candidate c
       WHERE c.content_checksum=decision.candidate_ref
         AND c.document->>'subject_kind'=event_doc->>'subject_kind'
         AND c.document->>'subject_key'=event_doc->>'subject_key'
         AND c.document->>'payload_ref'=event_doc->>'new_payload_ref'
         AND c.document->>'payload_ref'=event_doc->>'new_version_checksum'
    ) THEN RAISE EXCEPTION 'promotion event does not match its candidate'; END IF;
  ELSIF event_doc->>'kind'='rollback' THEN
    IF NOT EXISTS (
      SELECT 1 FROM adoption_event old
       WHERE old.event_id=event_doc->>'reverts_event_id'
         AND old.subject_kind=event_doc->>'subject_kind'
         AND old.subject_key=event_doc->>'subject_key'
    ) THEN RAISE EXCEPTION 'rollback names no event on this subject ledger'; END IF;
    IF latest.event_id IS NULL OR latest.event_id<>event_doc->>'reverts_event_id'
       OR latest.decision_ref<>decision.content_checksum
       OR latest.prior_version_checksum<>event_doc->>'new_version_checksum'
       OR latest.prior_version_checksum<>event_doc->>'new_payload_ref' THEN
      RAISE EXCEPTION 'rollback must restore the exact prior payload of the live affected event';
    END IF;
  ELSE
    RAISE EXCEPTION 'disable events require a subject-owned implementation';
  END IF;
  INSERT INTO adoption_event(event_id,subject_kind,subject_key,sequence,decision_ref,
    prior_version_checksum,new_version_checksum,content_checksum,document)
  VALUES(event_doc->>'event_id',event_doc->>'subject_kind',event_doc->>'subject_key',
    (event_doc->>'sequence')::integer,event_doc->>'decision_ref',
    event_doc->>'prior_version_checksum',event_doc->>'new_version_checksum',
    event_doc->>'content_checksum',event_doc);
  RETURN event_doc;
END $$;

ALTER TABLE model_promotion_event DROP CONSTRAINT model_promotion_event_check9;
ALTER TABLE model_promotion_event DROP CONSTRAINT model_promotion_event_check10;
ALTER TABLE model_promotion_event ADD CONSTRAINT model_promotion_event_check9 CHECK (
  kind<>'promotion' OR (
    source_text_nonblank(event_json->>'candidate_ref') AND
    source_text_nonblank(event_json->>'backtest_before_ref') AND
    source_text_nonblank(event_json->>'backtest_after_ref') AND
    COALESCE(event_json->>'caller_context' IN
      ('cli.model.promote','service.adoption.promote'),false))
);
ALTER TABLE model_promotion_event ADD CONSTRAINT model_promotion_event_check10 CHECK (
  kind<>'rollback' OR (
    source_text_nonblank(event_json->>'reverts_event_id') AND
    COALESCE(event_json->>'caller_context' IN
      ('cli.model.rollback','service.adoption.rollback'),false))
);

CREATE OR REPLACE FUNCTION learning_append_promotion(document jsonb, expected_current text)
RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path TO pg_catalog,public AS $$
DECLARE latest RECORD; live text; next_sequence integer; decision adoption_decision%ROWTYPE;
BEGIN
  IF NOT learning_write_allowed() THEN
    RAISE EXCEPTION 'model promotion requires learning write authority' USING ERRCODE='42501';
  END IF;
  IF NOT COALESCE(
    (document->>'kind'='promotion' AND document->>'caller_context' IN
      ('cli.model.promote','service.adoption.promote')) OR
    (document->>'kind'='rollback' AND document->>'caller_context' IN
      ('cli.model.rollback','service.adoption.rollback')),
    false
  ) THEN
    RAISE EXCEPTION 'model promotion kind requires an allowed caller context';
  END IF;
  SELECT * INTO latest FROM model_promotion_event ORDER BY sequence DESC LIMIT 1 FOR UPDATE;
  IF FOUND THEN live:=latest.new_version_checksum; next_sequence:=latest.sequence+1;
  ELSE live:=expected_current; next_sequence:=1; END IF;
  IF live<>expected_current THEN RAISE EXCEPTION 'the production model version is %, not %',live,expected_current; END IF;
  IF document->>'prior_version_checksum'<>live THEN RAISE EXCEPTION 'a promotion event''s rollback target must be the live version'; END IF;
  IF (document->>'sequence')::integer<>next_sequence THEN RAISE EXCEPTION 'promotion sequence numbers are dense and ordered'; END IF;
  IF document->>'kind'='promotion' AND NOT EXISTS (
    SELECT 1 FROM learning_candidate_version WHERE content_checksum=document->>'candidate_ref'
  ) THEN RAISE EXCEPTION 'promotion requires a persisted candidate'; END IF;
  IF document->>'kind'='rollback' AND NOT EXISTS (
    SELECT 1 FROM model_promotion_event WHERE event_id=document->>'reverts_event_id'
  ) THEN RAISE EXCEPTION 'a rollback names a recorded promotion event'; END IF;
  IF document->>'caller_context' LIKE 'service.adoption.%' THEN
    IF document->>'confirmation' !~ '^decision:[0-9a-f]{64}$' THEN
      RAISE EXCEPTION 'automatic promotion requires a decision reference';
    END IF;
    SELECT * INTO decision FROM adoption_decision
     WHERE content_checksum=substring($1->>'confirmation' FROM 10);
    IF NOT FOUND OR decision.outcome<>'promote' THEN
      RAISE EXCEPTION 'automatic promotion requires a persisted promote decision';
    END IF;
    IF document->>'kind'='promotion' AND NOT EXISTS (
      SELECT 1 FROM adoption_candidate c
      JOIN learning_candidate_version native
        ON native.content_checksum=$1->>'candidate_ref'
       WHERE c.content_checksum=decision.candidate_ref
         AND c.document->>'subject_kind'='scoring_model'
         AND c.document->>'payload_ref'=$1->>'candidate_ref'
         AND native.payload_checksum=$1->>'new_version_checksum'
         AND native.candidate_json->'payload' IS NOT DISTINCT FROM $1->'new_payload'
    ) THEN RAISE EXCEPTION 'automatic promotion candidate does not match its decision'; END IF;
    IF document->>'kind'='rollback' AND (
      latest.event_id IS DISTINCT FROM document->>'reverts_event_id'
      OR latest.event_json->>'confirmation' IS DISTINCT FROM document->>'confirmation'
      OR latest.new_version_checksum IS DISTINCT FROM document->>'prior_version_checksum'
      OR latest.prior_version_checksum IS DISTINCT FROM document->>'new_version_checksum'
    ) THEN
      RAISE EXCEPTION 'automatic rollback must revert the exact live affected decision';
    END IF;
  END IF;
  INSERT INTO model_promotion_event(event_id,sequence,kind,actor,prior_version_checksum,
    new_version_checksum,content_checksum,event_json)
  VALUES(document->>'event_id',(document->>'sequence')::integer,
    (document->>'kind')::model_promotion_kind,document->>'actor',
    document->>'prior_version_checksum',document->>'new_version_checksum',
    document->>'content_checksum',document);
  RETURN document;
END $$;

DO $$ DECLARE table_name text; BEGIN
  FOREACH table_name IN ARRAY ARRAY['adoption_candidate','adoption_preregistration',
    'integrity_floor_result','adoption_evaluation','acceptance_evidence','adoption_decision',
    'canary_window','canary_execution_receipt','canary_assessment','adoption_event']
  LOOP EXECUTE format('CREATE TRIGGER %I_immutable BEFORE UPDATE OR DELETE ON %I FOR EACH ROW EXECUTE FUNCTION learning_history_immutable()',table_name,table_name); END LOOP;
END $$;

REVOKE ALL ON FUNCTION learning_append_adoption(jsonb,text) FROM PUBLIC;
GRANT ALL ON FUNCTION learning_append_adoption(jsonb,text) TO operator,learning_operator;
REVOKE INSERT ON adoption_event,model_promotion_event FROM operator,learning_operator;
GRANT SELECT ON adoption_candidate,adoption_preregistration,integrity_floor_result,
  adoption_evaluation,acceptance_evidence,adoption_decision,canary_window,canary_execution_receipt,canary_assessment,adoption_event TO operator;
GRANT SELECT,INSERT ON adoption_candidate,adoption_preregistration,integrity_floor_result,
  adoption_evaluation,acceptance_evidence,adoption_decision,canary_window,canary_execution_receipt,canary_assessment TO learning_operator;
