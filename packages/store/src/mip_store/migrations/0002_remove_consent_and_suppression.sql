-- ADR-0027 / issue #360 Wave 5: remove consent and person/household suppression.
--
-- This migration is intentionally destructive at the accepted removal boundary.  The six
-- enum preflights refuse to reinterpret a retired value.  Operators who encounter one must
-- recreate the disposable database from the migration series, as authorized by ADR-0027.

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM public.canonical_first_party_event WHERE event_kind::text = 'crm_consent')
       OR EXISTS (SELECT 1 FROM public.canonical_mapping_binding WHERE event_kind::text = 'crm_consent') THEN
        RAISE EXCEPTION '0002 cannot remove canonical_event_kind.crm_consent while rows still use it; recreate this disposable database from migrations';
    END IF;
    IF EXISTS (SELECT 1 FROM public.detector_decision WHERE state::text = 'suppressed') THEN
        RAISE EXCEPTION '0002 cannot remove detector_decision_state.suppressed while rows still use it; recreate this disposable database from migrations';
    END IF;
    IF EXISTS (SELECT 1 FROM public.operational_alert_evaluation WHERE alert_id::text = 'suppression_stale') THEN
        RAISE EXCEPTION '0002 cannot remove operational_alert_id.suppression_stale while rows still use it; recreate this disposable database from migrations';
    END IF;
    IF EXISTS (SELECT 1 FROM public.operational_stage_success WHERE stage::text = 'suppression_refresh') THEN
        RAISE EXCEPTION '0002 cannot remove operational_stage.suppression_refresh while rows still use it; recreate this disposable database from migrations';
    END IF;
    IF EXISTS (SELECT 1 FROM public.person WHERE status::text = 'suppressed') THEN
        RAISE EXCEPTION '0002 cannot remove person_status.suppressed while rows still use it; recreate this disposable database from migrations';
    END IF;
    IF EXISTS (SELECT 1 FROM public.phase85_rate_decision WHERE state::text = 'suppressed') THEN
        RAISE EXCEPTION '0002 cannot remove phase85_rate_state.suppressed while rows still use it; recreate this disposable database from migrations';
    END IF;
END
$$;

-- Reconstruct each enum because PostgreSQL 16 cannot drop an enum value in place.  Every
-- dependent column is converted explicitly; the only enum-valued default and the only
-- constraint with a typed retired enum dependency are dropped and recreated by name.

ALTER TYPE public.canonical_event_kind RENAME TO canonical_event_kind_retired;
CREATE TYPE public.canonical_event_kind AS ENUM (
    'crm_lead',
    'crm_pipeline',
    'crm_roster',
    'pos_customer',
    'pos_transaction',
    'pos_line_item',
    'pos_reversal',
    'stay',
    'booking_party',
    'scan_observation',
    'family_relationship',
    'supersession'
);
ALTER TABLE public.canonical_first_party_event
    ALTER COLUMN event_kind TYPE public.canonical_event_kind
    USING event_kind::text::public.canonical_event_kind;
ALTER TABLE public.canonical_mapping_binding
    ALTER COLUMN event_kind TYPE public.canonical_event_kind
    USING event_kind::text::public.canonical_event_kind;
DROP TYPE public.canonical_event_kind_retired RESTRICT;

ALTER TYPE public.detector_decision_state RENAME TO detector_decision_state_retired;
CREATE TYPE public.detector_decision_state AS ENUM (
    'eligible',
    'held',
    'withdrawn',
    'inert'
);
ALTER TABLE public.detector_decision
    ALTER COLUMN state TYPE public.detector_decision_state
    USING state::text::public.detector_decision_state;
DROP TYPE public.detector_decision_state_retired RESTRICT;

ALTER TYPE public.operational_alert_id RENAME TO operational_alert_id_retired;
CREATE TYPE public.operational_alert_id AS ENUM (
    'stale_roster',
    'missing_batch',
    'schema_drift',
    'quarantine_spike',
    'unknown_state_rate',
    'completeness_regression',
    'backlog',
    'smtp_acceptance_failure',
    'silent_fastlane'
);
ALTER TABLE public.operational_alert_evaluation
    ALTER COLUMN alert_id TYPE public.operational_alert_id
    USING alert_id::text::public.operational_alert_id;
DROP TYPE public.operational_alert_id_retired RESTRICT;

ALTER TYPE public.operational_stage RENAME TO operational_stage_retired;
CREATE TYPE public.operational_stage AS ENUM (
    'capture',
    'profile',
    'mapping_approval',
    'replay',
    'canonicalize',
    'detect'
);
ALTER TABLE public.operational_stage_success
    ALTER COLUMN stage TYPE public.operational_stage
    USING stage::text::public.operational_stage;
DROP TYPE public.operational_stage_retired RESTRICT;

ALTER TABLE public.person ALTER COLUMN status DROP DEFAULT;
ALTER TYPE public.person_status RENAME TO person_status_retired;
CREATE TYPE public.person_status AS ENUM (
    'active',
    'lapsed'
);
ALTER TABLE public.person
    ALTER COLUMN status TYPE public.person_status
    USING status::text::public.person_status;
ALTER TABLE public.person
    ALTER COLUMN status SET DEFAULT 'active'::public.person_status;
DROP TYPE public.person_status_retired RESTRICT;

ALTER TABLE public.phase85_rate_decision
    DROP CONSTRAINT phase85_rate_decision_check1;
ALTER TYPE public.phase85_rate_state RENAME TO phase85_rate_state_retired;
CREATE TYPE public.phase85_rate_state AS ENUM (
    'surfaced',
    'held',
    'failed'
);
ALTER TABLE public.phase85_rate_decision
    ALTER COLUMN state TYPE public.phase85_rate_state
    USING state::text::public.phase85_rate_state;
ALTER TABLE public.phase85_rate_decision
    ADD CONSTRAINT phase85_rate_decision_check1 CHECK (
        (NOT production_effect)
        OR (
            evidence_scope = 'production'::public.evidence_scope
            AND origin_class = 'live'::public.first_party_origin_class
            AND state = 'surfaced'::public.phase85_rate_state
        )
    );
DROP TYPE public.phase85_rate_state_retired RESTRICT;

-- Remove the retired tables with their table-owned constraints, triggers, and ACLs.  RESTRICT
-- proves that no unenumerated external dependency is discarded.
DROP TABLE public.first_party_suppression_decision RESTRICT;
DROP TABLE public.consent RESTRICT;
DROP TABLE public.suppression RESTRICT;
DROP TYPE public.suppression_basis RESTRICT;

-- Existing canonical receipts may still contain the now-retired JSON count even though no
-- semantic row is retained.  Remove that member before dropping the matching structural
-- checks and column so the post-Wave-4 strict receipt model can read an upgraded receipt.
ALTER TABLE public.canonical_apply
    DROP CONSTRAINT canonical_apply_check17,
    DROP CONSTRAINT canonical_apply_suppression_count_check;
UPDATE public.canonical_apply
   SET receipt_json = receipt_json - 'suppression_count'
 WHERE receipt_json ? 'suppression_count';
ALTER TABLE public.canonical_apply DROP COLUMN suppression_count;

-- Admission remains closed around source identity, provenance, product assignment,
-- configuration freshness, and activation.  Consent, person suppression, age eligibility,
-- and life status are no longer admission concepts.
CREATE OR REPLACE FUNCTION public.first_party_admission_allowed(source_schema name, document jsonb) RETURNS boolean
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog'
    AS $_$
DECLARE allowed BOOLEAN;
BEGIN
  IF document->>'evidence_scope'<>'production' OR document->>'origin_class'<>'live' THEN
    RETURN FALSE;
  END IF;
  IF document->>'state'='withdrawn' THEN
    EXECUTE format(
      'SELECT EXISTS (SELECT 1 FROM %I.detector_decision d '
      'JOIN %I.candidate_admission_history old ON old.effect_id=$1->>''withdraws_effect_id'' '
      'WHERE d.decision_id=$1->>''decision_id'' AND d.state=''withdrawn'' '
      'AND d.subject_node_id=$1->>''subject_node_id'' '
      'AND d.prior_decision_id=old.decision_id '
      'AND old.subject_node_id=d.subject_node_id AND old.state=''eligible'' '
      'AND d.applied_config_checksum=$1->>''applied_config_checksum'' '
      'AND $1->>''withdrawn_at'' IS NOT NULL '
      'AND $1->''candidate_event''->>''evidence_ref''=$1->>''effect_id'')',
      source_schema,source_schema
    ) INTO allowed USING document;
    RETURN coalesce(allowed,FALSE);
  END IF;
  IF document->>'state'<>'eligible' THEN RETURN FALSE; END IF;
  EXECUTE format(
    'SELECT EXISTS (SELECT 1 FROM %I.detector_decision d '
    'JOIN %I.first_party_subject_node s ON s.subject_node_id=d.subject_node_id '
    'JOIN %I.first_party_source_registration r ON (r.source_id,r.evidence_scope)=(s.source_id,s.evidence_scope) '
    'JOIN %I.detector_policy p ON p.version=d.policy_version '
    'JOIN LATERAL (SELECT assignment.* FROM %I.first_party_subject_assignment assignment '
    ' WHERE assignment.subject_node_id=s.subject_node_id '
    ' ORDER BY assignment.assigned_at DESC,assignment.assignment_id DESC LIMIT 1) a ON '
    ' a.product_household_id=$1->>''provisional_household_id'' '
    ' AND a.product_person_id=$1->''candidate_event''->>''person'' '
    ' AND a.assignment_method=''source_local_provisional'' '
    'WHERE d.decision_id=$1->>''decision_id'' AND d.subject_node_id=$1->>''subject_node_id'' '
    'AND d.state=''eligible'' AND d.evidence_scope=''production'' AND d.origin_class=''live'' '
    'AND d.applied_config_checksum=$1->>''applied_config_checksum'' '
    'AND p.applied_config_checksum=d.applied_config_checksum '
    'AND $1->''candidate_event''->>''kind''=d.detector::TEXT '
    'AND ($1->''candidate_event''->>''strength'')::DOUBLE PRECISION=d.strength '
    'AND $1->''candidate_event''->>''evidence_ref''=$1->>''effect_id'' '
    'AND $1->''candidate_event''->>''household''=$1->>''provisional_household_id'' '
    'AND NOT EXISTS (SELECT 1 FROM %I.detector_decision_dependency dep '
    ' JOIN %I.canonical_event_revision used ON used.revision_id=dep.revision_id '
    ' JOIN %I.canonical_event_revision newerrev ON newerrev.event_id=used.event_id '
    ' WHERE dep.decision_id=d.decision_id '
    ' AND (newerrev.effective_at,coalesce(newerrev.observed_at,newerrev.effective_at),newerrev.applied_at,newerrev.revision_id) '
    '   >(used.effective_at,coalesce(used.observed_at,used.effective_at),used.applied_at,used.revision_id)) '
    'AND (SELECT t.new_state::TEXT FROM %I.activation_transition t '
    ' WHERE t.capability_kind::TEXT=r.capability_kind '
    ' AND t.capability_instance IS NOT DISTINCT FROM r.capability_instance '
    ' ORDER BY t.event_seq DESC LIMIT 1)=''active'' '
    'AND (SELECT t.config_checksum FROM %I.activation_transition t '
    ' WHERE t.capability_kind::TEXT=r.capability_kind '
    ' AND t.capability_instance IS NOT DISTINCT FROM r.capability_instance '
    ' ORDER BY t.event_seq DESC LIMIT 1)=d.applied_config_checksum '
    'AND NOT EXISTS (SELECT 1 FROM %I.activation_required_gate required '
    ' WHERE required.capability_kind::TEXT=r.capability_kind '
    ' AND NOT coalesce((SELECT g.satisfied FROM %I.activation_gate_evidence g '
    ' WHERE g.capability_kind=required.capability_kind '
    ' AND g.capability_instance IS NOT DISTINCT FROM r.capability_instance '
    ' AND g.gate_kind=required.gate_kind ORDER BY g.event_seq DESC LIMIT 1),FALSE)))',
    source_schema,source_schema,source_schema,source_schema,source_schema,
    source_schema,source_schema,source_schema,source_schema,source_schema,
    source_schema,source_schema
  ) INTO allowed USING document;
  RETURN coalesce(allowed,FALSE);
END;
$_$;

-- Replace the old fourteen-argument completion API with the post-Wave-4 signature.
DROP FUNCTION public.first_party_complete_apply(
    name,jsonb,text,jsonb,jsonb,jsonb,jsonb,jsonb,jsonb,jsonb,jsonb,jsonb,jsonb,jsonb
) RESTRICT;

CREATE FUNCTION public.first_party_complete_apply(
    source_schema name,
    receipt jsonb,
    claim_token text,
    subjects jsonb,
    events jsonb,
    revisions jsonb,
    links jsonb,
    quarantines jsonb,
    assignments jsonb,
    facts jsonb,
    slots jsonb,
    decisions jsonb,
    admissions jsonb
) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog'
    AS $_$
DECLARE row JSONB; DECLARE changed BIGINT; DECLARE stored JSONB; DECLARE valid BOOLEAN;
DECLARE child_manifest JSONB; DECLARE child_checksum TEXT;
BEGIN
    IF NOT public.first_party_semantic_writer_allowed(source_schema) THEN
        RAISE EXCEPTION 'canonical completion requires isolated first_party_writer authority'
            USING ERRCODE='42501';
    END IF;
    IF jsonb_typeof(subjects)<>'array' OR jsonb_typeof(events)<>'array'
       OR jsonb_typeof(revisions)<>'array' OR jsonb_typeof(links)<>'array'
       OR jsonb_typeof(quarantines)<>'array' OR jsonb_typeof(assignments)<>'array'
       OR jsonb_typeof(facts)<>'array' OR jsonb_typeof(slots)<>'array'
       OR jsonb_typeof(decisions)<>'array' OR jsonb_typeof(admissions)<>'array'
    THEN RAISE EXCEPTION 'canonical completion children must be arrays'; END IF;
    IF (receipt->>'subject_count')::BIGINT<>jsonb_array_length(subjects)
       OR (receipt->>'event_count')::BIGINT<>jsonb_array_length(events)
       OR (receipt->>'revision_count')::BIGINT<>jsonb_array_length(revisions)
       OR (receipt->>'observation_link_count')::BIGINT<>jsonb_array_length(links)
       OR (receipt->>'quarantine_count')::BIGINT<>jsonb_array_length(quarantines)
       OR (receipt->>'assignment_count')::BIGINT<>jsonb_array_length(assignments)
       OR (receipt->>'fact_count')::BIGINT<>jsonb_array_length(facts)
       OR (receipt->>'slot_count')::BIGINT<>jsonb_array_length(slots)
       OR (receipt->>'decision_count')::BIGINT<>jsonb_array_length(decisions)
       OR (receipt->>'admission_count')::BIGINT<>jsonb_array_length(admissions)
    THEN RAISE EXCEPTION 'canonical completion child counts do not match receipt'; END IF;
    IF (SELECT count(DISTINCT value->>'subject_node_id') FROM jsonb_array_elements(subjects))<>jsonb_array_length(subjects)
       OR (SELECT count(DISTINCT value->>'event_id') FROM jsonb_array_elements(events))<>jsonb_array_length(events)
       OR (SELECT count(DISTINCT value->>'revision_id') FROM jsonb_array_elements(revisions))<>jsonb_array_length(revisions)
       OR (SELECT count(DISTINCT (value->>'revision_id',value->>'observation_id')) FROM jsonb_array_elements(links))<>jsonb_array_length(links)
       OR (SELECT count(DISTINCT value->>'observation_id') FROM jsonb_array_elements(quarantines))<>jsonb_array_length(quarantines)
       OR (SELECT count(DISTINCT value->>'assignment_id') FROM jsonb_array_elements(assignments))<>jsonb_array_length(assignments)
       OR (SELECT count(DISTINCT value->>'scoped_fact_id') FROM jsonb_array_elements(facts))<>jsonb_array_length(facts)
       OR (SELECT count(DISTINCT (value->>'subject_node_id',value->>'slot_name',value->>'evidence_scope')) FROM jsonb_array_elements(slots))<>jsonb_array_length(slots)
       OR (SELECT count(DISTINCT value->>'decision_id') FROM jsonb_array_elements(decisions))<>jsonb_array_length(decisions)
       OR (SELECT count(DISTINCT value->>'effect_id') FROM jsonb_array_elements(admissions))<>jsonb_array_length(admissions)
    THEN RAISE EXCEPTION 'canonical completion child identities must be unique'; END IF;
    SELECT jsonb_build_object(
      'subjects',(SELECT coalesce(jsonb_agg(value->>'subject_node_id' ORDER BY value->>'subject_node_id'),'[]') FROM jsonb_array_elements(subjects)),
      'events',(SELECT coalesce(jsonb_agg(value->>'event_id' ORDER BY value->>'event_id'),'[]') FROM jsonb_array_elements(events)),
      'revisions',(SELECT coalesce(jsonb_agg(value->>'revision_id' ORDER BY value->>'revision_id'),'[]') FROM jsonb_array_elements(revisions)),
      'links',(SELECT coalesce(jsonb_agg((value->>'revision_id')||':'||(value->>'observation_id') ORDER BY (value->>'revision_id')||':'||(value->>'observation_id')),'[]') FROM jsonb_array_elements(links)),
      'quarantines',(SELECT coalesce(jsonb_agg(value->>'observation_id' ORDER BY value->>'observation_id'),'[]') FROM jsonb_array_elements(quarantines)),
      'assignments',(SELECT coalesce(jsonb_agg(value->>'assignment_id' ORDER BY value->>'assignment_id'),'[]') FROM jsonb_array_elements(assignments)),
      'facts',(SELECT coalesce(jsonb_agg(value->>'scoped_fact_id' ORDER BY value->>'scoped_fact_id'),'[]') FROM jsonb_array_elements(facts)),
      'slots',(SELECT coalesce(jsonb_agg((value->>'subject_node_id')||':'||(value->>'slot_name') ORDER BY (value->>'subject_node_id')||':'||(value->>'slot_name')),'[]') FROM jsonb_array_elements(slots)),
      'decisions',(SELECT coalesce(jsonb_agg(value->>'decision_id' ORDER BY value->>'decision_id'),'[]') FROM jsonb_array_elements(decisions)),
      'admissions',(SELECT coalesce(jsonb_agg(value->>'effect_id' ORDER BY value->>'effect_id'),'[]') FROM jsonb_array_elements(admissions))
    ) INTO child_manifest;
    child_checksum:=encode(sha256(convert_to(public.source_canonical_json(child_manifest),'UTF8')),'hex');
    IF receipt->>'child_manifest_checksum' IS DISTINCT FROM child_checksum
       OR receipt->>'content_checksum' IS DISTINCT FROM child_checksum
    THEN RAISE EXCEPTION 'canonical completion child manifest checksum mismatch'; END IF;
    -- Serialize every potentially spend-affecting child by immutable source-local
    -- subject before any canonical or projection row becomes durable.
    FOR row IN
      SELECT jsonb_build_object('subject_node_id',subject_node_id)
      FROM (
        SELECT value->>'subject_node_id' AS subject_node_id FROM jsonb_array_elements(subjects)
        UNION SELECT value->>'subject_node_id' FROM jsonb_array_elements(decisions)
        UNION SELECT value->>'subject_node_id' FROM jsonb_array_elements(admissions)
      ) affected WHERE subject_node_id IS NOT NULL ORDER BY subject_node_id
    LOOP
      PERFORM pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended(
        'mip:first-party-subject:'||(row->>'subject_node_id'),0));
    END LOOP;
    FOR row IN SELECT value FROM jsonb_array_elements(subjects) LOOP
      EXECUTE format('INSERT INTO %I.first_party_subject_node '
       '(subject_node_id,source_id,evidence_scope,origin_class,source_subject_key,provisional_person_id,'
       'provisional_household_id,created_at,subject_json) VALUES '
       '($1->>''subject_node_id'',$1->>''source_id'',($1->>''evidence_scope'')::%I.evidence_scope,'
       '($1->>''origin_class'')::%I.first_party_origin_class,$1->>''source_subject_key'','
       '$1->>''provisional_person_id'',$1->>''provisional_household_id'',($1->>''created_at'')::TIMESTAMPTZ,$1) '
       'ON CONFLICT (subject_node_id) DO NOTHING',source_schema,source_schema,source_schema) USING row;
      EXECUTE format('SELECT subject_json FROM %I.first_party_subject_node WHERE subject_node_id=$1',source_schema)
        INTO stored USING row->>'subject_node_id';
      IF stored IS DISTINCT FROM row THEN RAISE EXCEPTION 'first-party subject ID collision'; END IF;
    END LOOP;
    FOR row IN SELECT value FROM jsonb_array_elements(events) LOOP
      EXECUTE format('INSERT INTO %I.canonical_first_party_event '
       '(event_id,source_id,evidence_scope,origin_class,event_kind,logical_source_event_key,created_at,event_json) '
       'VALUES ($1->>''event_id'',$1->>''source_id'',($1->>''evidence_scope'')::%I.evidence_scope,'
       '($1->>''origin_class'')::%I.first_party_origin_class,($1->>''event_kind'')::%I.canonical_event_kind,'
       '$1->>''logical_source_event_key'',($1->>''created_at'')::TIMESTAMPTZ,$1) ON CONFLICT (event_id) DO NOTHING',
       source_schema,source_schema,source_schema,source_schema) USING row;
      EXECUTE format('SELECT event_json FROM %I.canonical_first_party_event WHERE event_id=$1',source_schema)
        INTO stored USING row->>'event_id';
      IF stored IS DISTINCT FROM row THEN RAISE EXCEPTION 'canonical event ID collision'; END IF;
    END LOOP;
    FOR row IN SELECT value FROM jsonb_array_elements(revisions) LOOP
      EXECUTE format('SELECT EXISTS (SELECT 1 FROM %I.source_mapping_proposal p '
        'JOIN %I.source_mapping_approval a ON a.mapping_id=p.mapping_id '
        'JOIN %I.canonical_mapping_binding b ON b.binding_id=$1->''provenance''->>''binding_id'' '
        'JOIN %I.canonical_binding_approval ba ON ba.binding_id=b.binding_id '
        'WHERE p.mapping_id=$1->''provenance''->>''mapping_id'' '
        'AND p.version=$1->''provenance''->>''mapping_version'' '
        'AND a.approved_at=($1->''provenance''->>''mapping_approved_at'')::TIMESTAMPTZ '
        'AND b.version=$1->''provenance''->>''binding_version'' '
        'AND ba.approved_at=($1->''provenance''->>''binding_approved_at'')::TIMESTAMPTZ)',
        source_schema,source_schema,source_schema,source_schema) INTO valid USING row;
      IF NOT coalesce(valid,FALSE) THEN RAISE EXCEPTION 'revision approval provenance mismatch'; END IF;
      EXECUTE format('INSERT INTO %I.canonical_event_revision '
       '(revision_id,event_id,source_id,evidence_scope,origin_class,replay_id,observation_id,artifact_checksum,'
       'row_ordinal,source_record_id,mapping_id,mapping_version,approved_mapping_checksum,binding_id,binding_version,binding_checksum,'
       'canonical_schema_version,history_complete,mapping_approved_at,binding_approved_at,effective_at,observed_at,applied_at,provenance_content_checksum,content_checksum,canonical_body,provenance_json,revision_json) '
       'VALUES ($1->>''revision_id'',$1->>''event_id'',$1->''provenance''->>''source_id'','
       '($1->''provenance''->>''evidence_scope'')::%I.evidence_scope,($1->''provenance''->>''origin_class'')::%I.first_party_origin_class,'
       '$1->''provenance''->>''replay_id'',$1->''provenance''->>''observation_id'',$1->''provenance''->>''artifact_checksum'','
       '($1->''provenance''->>''row_ordinal'')::BIGINT,$1->''provenance''->>''source_record_id'',$1->''provenance''->>''mapping_id'',$1->''provenance''->>''mapping_version'','
       '$1->''provenance''->>''approved_mapping_checksum'',$1->''provenance''->>''binding_id'',$1->''provenance''->>''binding_version'',$1->''provenance''->>''binding_checksum'','
       '$1->''provenance''->>''canonical_schema_version'',($1->''provenance''->>''history_complete'')::BOOLEAN,'
       '($1->''provenance''->>''mapping_approved_at'')::TIMESTAMPTZ,($1->''provenance''->>''binding_approved_at'')::TIMESTAMPTZ,($1->>''effective_at'')::TIMESTAMPTZ,'
       '($1->>''observed_at'')::TIMESTAMPTZ,($1->>''applied_at'')::TIMESTAMPTZ,$1->''provenance''->>''content_checksum'',$1->>''content_checksum'',$1->''body'',$1->''provenance'',$1) '
       'ON CONFLICT (revision_id) DO NOTHING',source_schema,source_schema,source_schema) USING row;
      EXECUTE format('SELECT revision_json FROM %I.canonical_event_revision WHERE revision_id=$1',source_schema)
        INTO stored USING row->>'revision_id';
      IF stored IS DISTINCT FROM row THEN RAISE EXCEPTION 'canonical revision ID collision'; END IF;
    END LOOP;
    FOR row IN SELECT value FROM jsonb_array_elements(links) LOOP
      EXECUTE format('INSERT INTO %I.canonical_revision_observation(revision_id,observation_id,replay_id,linked_at,link_json) '
       'VALUES ($1->>''revision_id'',$1->>''observation_id'',$1->>''replay_id'',($1->>''linked_at'')::TIMESTAMPTZ,$1) '
       'ON CONFLICT DO NOTHING',source_schema) USING row;
      EXECUTE format('SELECT link_json FROM %I.canonical_revision_observation WHERE revision_id=$1 AND observation_id=$2',source_schema)
        INTO stored USING row->>'revision_id',row->>'observation_id';
      IF stored IS DISTINCT FROM row THEN RAISE EXCEPTION 'revision observation ID collision'; END IF;
    END LOOP;
    FOR row IN SELECT value FROM jsonb_array_elements(quarantines) LOOP
      EXECUTE format('INSERT INTO %I.canonical_apply_quarantine(apply_id,observation_id,reason,recorded_at,quarantine_json) '
       'VALUES ($1->>''apply_id'',$1->>''observation_id'',$1->>''reason'',($1->>''recorded_at'')::TIMESTAMPTZ,$1) '
       'ON CONFLICT DO NOTHING',source_schema) USING row;
      EXECUTE format('SELECT quarantine_json FROM %I.canonical_apply_quarantine WHERE apply_id=$1 AND observation_id=$2',source_schema)
        INTO stored USING row->>'apply_id',row->>'observation_id';
      IF stored IS DISTINCT FROM row THEN RAISE EXCEPTION 'canonical quarantine ID collision'; END IF;
    END LOOP;
    FOR row IN SELECT value FROM jsonb_array_elements(assignments) LOOP
      EXECUTE format('INSERT INTO %I.first_party_subject_assignment '
       '(assignment_id,subject_node_id,assignment_method,product_person_id,product_household_id,'
       'evidence_scope,evidence_ref,assigned_at,assignment_json) VALUES '
       '($1->>''assignment_id'',$1->>''subject_node_id'',$1->>''assignment_method'','
       '$1->>''product_person_id'',$1->>''product_household_id'',($1->>''evidence_scope'')::%I.evidence_scope,'
       '$1->>''evidence_ref'',($1->>''assigned_at'')::TIMESTAMPTZ,$1) ON CONFLICT (assignment_id) DO NOTHING',
       source_schema,source_schema) USING row;
      EXECUTE format('SELECT assignment_json FROM %I.first_party_subject_assignment WHERE assignment_id=$1',source_schema)
        INTO stored USING row->>'assignment_id';
      IF stored IS DISTINCT FROM row THEN RAISE EXCEPTION 'first-party assignment ID collision'; END IF;
    END LOOP;
    FOR row IN SELECT value FROM jsonb_array_elements(facts) LOOP
      EXECUTE format('INSERT INTO %I.first_party_fact_projection '
       '(scoped_fact_id,revision_id,source_id,evidence_scope,origin_class,subject_node_id,fact_name,fact_value,fact_json,valid_from) '
       'VALUES ($1->>''scoped_fact_id'',$1->>''revision_id'',$1->>''source_id'',($1->>''evidence_scope'')::%I.evidence_scope,'
       '($1->>''origin_class'')::%I.first_party_origin_class,$1->>''subject_node_id'',$1->>''fact_name'',$1->''fact_value'',$1,'
       '($1->>''valid_from'')::TIMESTAMPTZ) ON CONFLICT (scoped_fact_id) DO NOTHING',source_schema,source_schema,source_schema)
       USING row;
      EXECUTE format('SELECT fact_json FROM %I.first_party_fact_projection WHERE scoped_fact_id=$1',source_schema)
        INTO stored USING row->>'scoped_fact_id';
      IF stored IS DISTINCT FROM row THEN RAISE EXCEPTION 'first-party fact ID collision'; END IF;
    END LOOP;
    FOR row IN SELECT value FROM jsonb_array_elements(slots) LOOP
      EXECUTE format('SELECT EXISTS (SELECT 1 FROM %I.canonical_event_revision support '
        'WHERE support.revision_id=$1->>''supporting_revision_id'' '
        'AND support.evidence_scope::TEXT=$1->>''evidence_scope'' '
        'AND coalesce(support.canonical_body->>''superseded_event_kind'','
        'support.canonical_body->>''event_kind'')=$1->>''slot_name'' '
        'AND coalesce(support.canonical_body->>''subject_node_id'',support.canonical_body->>''purchaser_subject_node_id'','
        ' support.canonical_body->>''beneficiary_subject_node_id'',support.canonical_body->>''booker_subject_node_id'')=$1->>''subject_node_id'' '
        'AND NOT EXISTS (SELECT 1 FROM %I.canonical_event_revision newer '
        ' WHERE newer.evidence_scope=support.evidence_scope '
        ' AND coalesce(newer.canonical_body->>''superseded_event_kind'','
        ' newer.canonical_body->>''event_kind'')'
        ' =coalesce(support.canonical_body->>''superseded_event_kind'','
        ' support.canonical_body->>''event_kind'') '
        ' AND coalesce(newer.canonical_body->>''subject_node_id'',newer.canonical_body->>''purchaser_subject_node_id'','
        ' newer.canonical_body->>''beneficiary_subject_node_id'',newer.canonical_body->>''booker_subject_node_id'')=$1->>''subject_node_id'' '
        ' AND (newer.effective_at,coalesce(newer.observed_at,newer.effective_at),newer.applied_at,newer.revision_id) '
        '   >(support.effective_at,coalesce(support.observed_at,support.effective_at),support.applied_at,support.revision_id)))',
        source_schema,source_schema) INTO valid USING row;
      IF NOT coalesce(valid,FALSE) THEN RAISE EXCEPTION 'slot projection is not current'; END IF;
      EXECUTE format('INSERT INTO %I.first_party_slot_projection '
       '(subject_node_id,slot_name,evidence_scope,state,supporting_revision_id,computed_at,slot_json) VALUES '
       '($1->>''subject_node_id'',$1->>''slot_name'',($1->>''evidence_scope'')::%I.evidence_scope,$1->>''state'','
       '$1->>''supporting_revision_id'',($1->>''computed_at'')::TIMESTAMPTZ,$1) ON CONFLICT '
       '(subject_node_id,slot_name,evidence_scope) DO UPDATE SET state=EXCLUDED.state,'
       'supporting_revision_id=EXCLUDED.supporting_revision_id,computed_at=EXCLUDED.computed_at,slot_json=EXCLUDED.slot_json',source_schema,source_schema)
       USING row;
    END LOOP;
    FOR row IN SELECT value FROM jsonb_array_elements(decisions) LOOP
      EXECUTE format('INSERT INTO %I.detector_decision '
       '(decision_id,detector,state,subject_node_id,evidence_scope,origin_class,policy_version,policy_checksum,applied_config_checksum,'
       'reason_input_checksum,cutoff,strength,prior_decision_id,invalidating_revision_id,decided_at,decision_json) VALUES '
       '($1->>''decision_id'',($1->>''detector'')::%I.detector_kind,($1->>''state'')::%I.detector_decision_state,'
       '$1->>''subject_node_id'',($1->>''evidence_scope'')::%I.evidence_scope,($1->>''origin_class'')::%I.first_party_origin_class,'
       '$1->>''policy_version'',$1->>''policy_checksum'',$1->>''applied_config_checksum'',$1->>''reason_input_checksum'',($1->>''cutoff'')::TIMESTAMPTZ,'
       '($1->>''strength'')::DOUBLE PRECISION,$1->>''prior_decision_id'',$1->>''invalidating_revision_id'','
       '($1->>''decided_at'')::TIMESTAMPTZ,$1) ON CONFLICT (decision_id) DO NOTHING',
       source_schema,source_schema,source_schema,source_schema,source_schema) USING row;
      EXECUTE format('SELECT decision_json FROM %I.detector_decision WHERE decision_id=$1',source_schema)
        INTO stored USING row->>'decision_id';
      IF stored IS DISTINCT FROM row THEN RAISE EXCEPTION 'detector decision ID collision'; END IF;
      EXECUTE format('INSERT INTO %I.detector_decision_dependency(decision_id,revision_id) '
       'SELECT $1->>''decision_id'',value#>>''{}'' FROM jsonb_array_elements($1->''reason_inputs''->''revision_ids'') '
       'ON CONFLICT DO NOTHING',source_schema) USING row;
    END LOOP;
    FOR row IN SELECT value FROM jsonb_array_elements(admissions) LOOP
      IF NOT public.first_party_admission_allowed(source_schema,row) THEN
        RAISE EXCEPTION 'candidate admission lacks live production evidence, eligible decision, or active source';
      END IF;
      EXECUTE format('INSERT INTO %I.candidate_admission_history '
       '(effect_id,decision_id,subject_node_id,provisional_household_id,evidence_scope,origin_class,applied_config_checksum,state,'
       'withdraws_effect_id,admitted_at,withdrawn_at,admission_json) VALUES ($1->>''effect_id'',$1->>''decision_id'','
       '$1->>''subject_node_id'',$1->>''provisional_household_id'',($1->>''evidence_scope'')::%I.evidence_scope,'
       '($1->>''origin_class'')::%I.first_party_origin_class,$1->>''applied_config_checksum'',$1->>''state'',$1->>''withdraws_effect_id'',($1->>''admitted_at'')::TIMESTAMPTZ,'
       '($1->>''withdrawn_at'')::TIMESTAMPTZ,$1)',source_schema,source_schema,source_schema) USING row;
      EXECUTE format('SELECT admission_json FROM %I.candidate_admission_history WHERE effect_id=$1',source_schema)
        INTO stored USING row->>'effect_id';
      IF stored IS DISTINCT FROM row THEN RAISE EXCEPTION 'candidate admission ID collision'; END IF;
      IF row->>'state'='eligible' THEN
        EXECUTE format('INSERT INTO %I.household(household_id,label) VALUES '
          '($1->''candidate_event''->>''household'',''Source-local provisional ''||($1->>''subject_node_id'')) '
          'ON CONFLICT (household_id) DO NOTHING',source_schema) USING row;
        EXECUTE format('INSERT INTO %I.person(person_id,household_id,full_name,kind) VALUES '
          '($1->''candidate_event''->>''person'',$1->''candidate_event''->>''household'','
          '''Source-local provisional ''||($1->>''subject_node_id''),''prospect'') '
          'ON CONFLICT (person_id) DO NOTHING',source_schema) USING row;
        EXECUTE format('INSERT INTO %I.candidate_queue '
          '(household_id,person_id,entry,entry_strength,surfaced_by,fired_at,cooldown_until,evidence_ref) VALUES '
          '($1->''candidate_event''->>''household'',$1->''candidate_event''->>''person'','
          '($1->''candidate_event''->>''kind'')::%I.entry_kind,($1->''candidate_event''->>''strength'')::DOUBLE PRECISION,'
          '$1->''candidate_event''->>''surfaced_by'',($1->''candidate_event''->>''fired_at'')::TIMESTAMPTZ,'
          '($1->''candidate_event''->>''cooldown_until'')::TIMESTAMPTZ,$1->>''effect_id'') '
          'ON CONFLICT (evidence_ref) WHERE evidence_ref IS NOT NULL DO NOTHING',source_schema,source_schema) USING row;
      ELSE
        EXECUTE format('UPDATE %I.candidate_queue SET status=''withdrawn'' '
          'WHERE evidence_ref=$1->>''withdraws_effect_id'' AND status=''queued''',source_schema)
          USING row;
      END IF;
    END LOOP;
    PERFORM set_config('mip.first_party_completion_guard',claim_token,TRUE);
    EXECUTE format('UPDATE %I.canonical_apply SET state=''complete'',event_count=($1->>''event_count'')::BIGINT,'
      'revision_count=($1->>''revision_count'')::BIGINT,quarantine_count=($1->>''quarantine_count'')::BIGINT,'
      'subject_count=($1->>''subject_count'')::BIGINT,observation_link_count=($1->>''observation_link_count'')::BIGINT,'
      'assignment_count=($1->>''assignment_count'')::BIGINT,fact_count=($1->>''fact_count'')::BIGINT,'
      'slot_count=($1->>''slot_count'')::BIGINT,decision_count=($1->>''decision_count'')::BIGINT,'
      'admission_count=($1->>''admission_count'')::BIGINT,child_manifest_checksum=$1->>''child_manifest_checksum'','
      'content_checksum=$1->>''content_checksum'',completed_at=($1->>''completed_at'')::TIMESTAMPTZ,'
      'receipt_json=$1,claim_token_hash=NULL WHERE apply_id=$1->>''apply_id'' '
      'AND claim_token_hash=encode(sha256(convert_to($2,''UTF8'')),''hex'') AND state=''running''',source_schema)
      USING receipt,claim_token;
    GET DIAGNOSTICS changed=ROW_COUNT;
    IF changed<>1 THEN RAISE EXCEPTION 'unknown canonical apply claim'; END IF;
    RETURN receipt;
END;
$_$;

REVOKE ALL ON FUNCTION public.first_party_complete_apply(
    name,jsonb,text,jsonb,jsonb,jsonb,jsonb,jsonb,jsonb,jsonb,jsonb,jsonb,jsonb
) FROM PUBLIC;
GRANT ALL ON FUNCTION public.first_party_complete_apply(
    name,jsonb,text,jsonb,jsonb,jsonb,jsonb,jsonb,jsonb,jsonb,jsonb,jsonb,jsonb
) TO first_party_writer;

-- Keep the least-privilege definer allowlist exact after the table and signature removal.
CREATE OR REPLACE FUNCTION public.first_party_mutation_authority_allowed() RETURNS boolean
    LANGUAGE sql STABLE
    SET search_path TO 'pg_catalog'
    AS $$
  WITH RECURSIVE reachable(oid) AS (
    SELECT oid FROM pg_catalog.pg_roles WHERE rolname=session_user
    UNION SELECT member.roleid FROM pg_catalog.pg_auth_members member
      JOIN reachable ON reachable.oid=member.member
  ), allowed_relations(name) AS (
    SELECT unnest(ARRAY[
      'activation_required_gate','activation_gate_evidence','activation_transition',
      'source_mapping_proposal','source_mapping_approval','source_replay','source_observation',
      'first_party_source_registration','canonical_mapping_binding','canonical_binding_approval',
      'canonical_apply','first_party_subject_node','first_party_subject_assignment',
      'canonical_first_party_event','canonical_event_revision','canonical_revision_observation',
      'canonical_apply_quarantine','first_party_fact_projection','first_party_slot_projection',
      'detector_policy','detector_decision','detector_decision_dependency',
      'candidate_admission_history','current_candidate_admission',
      'identity_link_record','identity_link_token','identity_link_batch','identity_link_proposal',
      'identity_link_hold','identity_link_resolution','identity_link_record_outcome'
    ]::text[])
  ), allowed_definers(name,args) AS (VALUES
    ('first_party_register_source','source_schema name, document jsonb'),
    ('first_party_propose_binding','source_schema name, document jsonb'),
    ('first_party_claim_apply','source_schema name, document jsonb, claim_token text'),
    ('first_party_persist_configured_policy','source_schema name, document jsonb, reviewed_config jsonb, reviewed_config_canonical text'),
    ('first_party_complete_apply','source_schema name, receipt jsonb, claim_token text, subjects jsonb, events jsonb, revisions jsonb, links jsonb, quarantines jsonb, assignments jsonb, facts jsonb, slots jsonb, decisions jsonb, admissions jsonb'),
    ('identity_link_put_records','source_schema name, documents jsonb'),
    ('identity_link_claim_batch','source_schema name, document jsonb, requested_token text'),
    ('identity_link_commit_page','source_schema name, requested_batch text, requested_token text, page jsonb'),
    ('identity_link_resolve_hold','source_schema name, document jsonb')
  )
  SELECT pg_catalog.pg_has_role(session_user,'first_party_writer','MEMBER')
    AND NOT pg_catalog.pg_has_role(session_user,'operator','MEMBER')
    AND NOT pg_catalog.pg_has_role(session_user,'activation_operator','MEMBER')
    AND NOT pg_catalog.pg_has_role(session_user,'mapping_approver','MEMBER')
    AND NOT EXISTS (SELECT 1 FROM pg_catalog.pg_roles r WHERE r.oid IN (SELECT oid FROM reachable)
      AND (r.rolsuper OR r.rolcreatedb OR r.rolcreaterole OR r.rolreplication OR r.rolbypassrls))
    AND database.datdba NOT IN (SELECT oid FROM reachable)
    AND NOT pg_catalog.has_database_privilege(session_user,database.oid,'CREATE')
    AND NOT EXISTS (SELECT 1 FROM reachable WHERE oid NOT IN (
      role.oid,(SELECT oid FROM pg_catalog.pg_roles WHERE rolname='first_party_writer')))
    AND NOT EXISTS (SELECT 1 FROM pg_catalog.pg_auth_members member
      WHERE member.member=(SELECT oid FROM pg_catalog.pg_roles WHERE rolname='first_party_writer')
        AND member.roleid<>(SELECT oid FROM pg_catalog.pg_roles WHERE rolname='first_party_writer'))
    AND NOT EXISTS (SELECT 1 FROM pg_catalog.pg_namespace n
      WHERE pg_catalog.left(n.nspname,3)<>'pg_' AND n.nspname<>'information_schema'
        AND (n.nspowner IN (SELECT oid FROM reachable)
          OR pg_catalog.has_schema_privilege(session_user,n.oid,'CREATE')))
    AND NOT EXISTS (SELECT 1 FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n
      ON n.oid=c.relnamespace WHERE c.relowner IN (SELECT oid FROM reachable)
      AND pg_catalog.left(n.nspname,3)<>'pg_' AND n.nspname<>'information_schema')
    AND NOT EXISTS (SELECT 1 FROM pg_catalog.pg_proc p JOIN pg_catalog.pg_namespace n
      ON n.oid=p.pronamespace WHERE p.proowner IN (SELECT oid FROM reachable)
      AND pg_catalog.left(n.nspname,3)<>'pg_' AND n.nspname<>'information_schema')
    AND NOT EXISTS (SELECT 1 FROM pg_catalog.pg_type t JOIN pg_catalog.pg_namespace n
      ON n.oid=t.typnamespace WHERE t.typowner IN (SELECT oid FROM reachable)
      AND pg_catalog.left(n.nspname,3)<>'pg_' AND n.nspname<>'information_schema')
    AND NOT EXISTS (SELECT 1 FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n
      ON n.oid=c.relnamespace WHERE c.relkind IN ('r','p','v','m','f')
      AND pg_catalog.left(n.nspname,3)<>'pg_' AND n.nspname<>'information_schema'
      AND (pg_catalog.has_table_privilege(session_user,c.oid,
           'INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
        OR (pg_catalog.has_table_privilege(session_user,c.oid,'SELECT')
          AND NOT (n.nspname='public' AND c.relname IN (SELECT name FROM allowed_relations)))))
    AND NOT EXISTS (SELECT 1 FROM pg_catalog.pg_attribute a
      CROSS JOIN LATERAL pg_catalog.aclexplode(a.attacl) acl
      WHERE a.attnum>0 AND NOT a.attisdropped
        AND (acl.grantee=0 OR acl.grantee IN (SELECT oid FROM reachable))
        AND (acl.privilege_type IN ('INSERT','UPDATE') OR acl.is_grantable))
    AND NOT EXISTS (SELECT 1 FROM pg_catalog.pg_class s JOIN pg_catalog.pg_namespace n
      ON n.oid=s.relnamespace WHERE s.relkind='S'
      AND pg_catalog.left(n.nspname,3)<>'pg_' AND n.nspname<>'information_schema'
      AND pg_catalog.has_sequence_privilege(session_user,s.oid,'USAGE,SELECT,UPDATE'))
    AND NOT EXISTS (SELECT 1 FROM pg_catalog.pg_proc p JOIN pg_catalog.pg_namespace n
      ON n.oid=p.pronamespace WHERE p.prosecdef
      AND pg_catalog.left(n.nspname,3)<>'pg_' AND n.nspname<>'information_schema'
      AND pg_catalog.has_function_privilege(session_user,p.oid,'EXECUTE')
      AND NOT (n.nspname='public' AND EXISTS (SELECT 1 FROM allowed_definers a
        WHERE a.name=p.proname AND a.args=pg_catalog.pg_get_function_identity_arguments(p.oid))))
    AND NOT EXISTS (SELECT 1 FROM pg_catalog.pg_class o
      CROSS JOIN LATERAL pg_catalog.aclexplode(o.relacl) acl
      WHERE (acl.grantee=0 OR acl.grantee IN (SELECT oid FROM reachable)) AND acl.is_grantable)
    AND NOT EXISTS (SELECT 1 FROM pg_catalog.pg_proc o
      CROSS JOIN LATERAL pg_catalog.aclexplode(o.proacl) acl
      WHERE (acl.grantee=0 OR acl.grantee IN (SELECT oid FROM reachable)) AND acl.is_grantable)
    AND NOT EXISTS (SELECT 1 FROM pg_catalog.pg_namespace o
      CROSS JOIN LATERAL pg_catalog.aclexplode(o.nspacl) acl
      WHERE (acl.grantee=0 OR acl.grantee IN (SELECT oid FROM reachable)) AND acl.is_grantable)
    AND NOT EXISTS (SELECT 1 FROM pg_catalog.pg_database o
      CROSS JOIN LATERAL pg_catalog.aclexplode(o.datacl) acl
      WHERE o.datname=pg_catalog.current_database()
        AND (acl.grantee=0 OR acl.grantee IN (SELECT oid FROM reachable)) AND acl.is_grantable)
  FROM pg_catalog.pg_roles role JOIN pg_catalog.pg_database database
    ON database.datname=pg_catalog.current_database() WHERE role.rolname=session_user;
$$;
