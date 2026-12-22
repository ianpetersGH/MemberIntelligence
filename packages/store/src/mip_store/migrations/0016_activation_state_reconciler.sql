-- Make scoped requirement facts and fingerprints the live activation authorization key.

CREATE OR REPLACE FUNCTION public.activation_capability_authorized(
    activation_schema name,
    requested_kind text,
    requested_instance text,
    requested_fingerprint text
) RETURNS boolean
    LANGUAGE plpgsql STABLE
    SET search_path TO 'pg_catalog'
    AS $_$
DECLARE authorized boolean;
BEGIN
    EXECUTE pg_catalog.format(
        'SELECT EXISTS (SELECT 1 FROM ('
        'SELECT transition.new_state, transition.observed_state, '
        'transition.capability_fingerprint '
        'FROM %I.activation_transition transition '
        'WHERE transition.capability_kind::pg_catalog.text = $1 '
        'AND transition.capability_instance IS NOT DISTINCT FROM $2 '
        'ORDER BY transition.event_seq DESC LIMIT 1) latest '
        'WHERE latest.new_state = ''active'' '
        'AND latest.observed_state = ''active'' '
        'AND latest.capability_fingerprint = $3 '
        'AND NOT EXISTS ('
        'SELECT 1 FROM %I.activation_required_predicate required '
        'WHERE required.capability_kind::pg_catalog.text = $1 '
        'AND required.declared_mode = latest.new_state '
        'AND NOT COALESCE(('
        'SELECT observation.inspected AND observation.satisfied '
        'AND observation.observed_at <= pg_catalog.now() '
        'FROM %I.activation_requirement_observation observation '
        'WHERE observation.capability_kind = required.capability_kind '
        'AND observation.capability_instance IS NOT DISTINCT FROM $2 '
        'AND observation.predicate_kind = required.predicate_kind '
        'ORDER BY observation.event_seq DESC LIMIT 1'
        '), FALSE) '
        '))',
        activation_schema, activation_schema, activation_schema
    ) INTO authorized USING requested_kind, requested_instance, requested_fingerprint;
    RETURN COALESCE(authorized, FALSE);
END;
$_$;

CREATE OR REPLACE FUNCTION public.activation_requirement_before_insert() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'pg_catalog'
    AS $_$
DECLARE
    authority_allowed BOOLEAN;
    applicable BOOLEAN;
    existing JSONB;
BEGIN
    EXECUTE pg_catalog.format(
        'SELECT %I.activation_authority_allowed($1)', TG_TABLE_SCHEMA
    ) INTO authority_allowed USING TG_TABLE_SCHEMA;
    IF NOT authority_allowed THEN
        RAISE EXCEPTION 'activation writes require separate least-privilege activation authority'
            USING ERRCODE = '42501';
    END IF;
    PERFORM pg_catalog.pg_advisory_xact_lock(
        pg_catalog.hashtextextended(
            NEW.capability_kind::TEXT || E'\x1f' || COALESCE(NEW.capability_instance, ''), 0
        )
    );
    EXECUTE pg_catalog.format(
        'SELECT pg_catalog.to_jsonb(observation) '
        'FROM %I.activation_requirement_observation AS observation '
        'WHERE request_fingerprint = $1',
        TG_TABLE_SCHEMA
    ) INTO existing USING NEW.request_fingerprint;
    IF existing IS NOT NULL THEN
        IF ROW(
            existing ->> 'capability_kind', existing ->> 'capability_instance',
            existing ->> 'predicate_kind', (existing ->> 'inspected')::BOOLEAN,
            (existing ->> 'satisfied')::BOOLEAN, existing ->> 'subject',
            existing ->> 'observed', (existing ->> 'observed_at')::TIMESTAMPTZ
        ) IS DISTINCT FROM ROW(
            NEW.capability_kind::TEXT, NEW.capability_instance, NEW.predicate_kind::TEXT,
            NEW.inspected, NEW.satisfied, NEW.subject, NEW.observed, NEW.observed_at
        ) THEN
            RAISE EXCEPTION 'activation request fingerprint conflicts with existing observation'
                USING ERRCODE = 'MI064';
        END IF;
        RETURN NULL;
    END IF;
    EXECUTE pg_catalog.format(
        'SELECT $2 = ''execution_receipt_recent'' OR EXISTS ('
        'SELECT 1 FROM %I.activation_required_predicate '
        'WHERE capability_kind = $1 AND predicate_kind = $2)',
        TG_TABLE_SCHEMA
    ) INTO applicable USING NEW.capability_kind, NEW.predicate_kind;
    IF NOT applicable THEN
        RAISE EXCEPTION 'predicate % does not apply to capability %',
            NEW.predicate_kind, NEW.capability_kind USING ERRCODE = 'MI063';
    END IF;
    EXECUTE 'SELECT pg_catalog.nextval($1::pg_catalog.regclass)'
        INTO NEW.event_seq
        USING pg_catalog.format('%I.activation_event_seq', TG_TABLE_SCHEMA);
    RETURN NEW;
END;
$_$;

CREATE OR REPLACE FUNCTION public.activation_transition_before_insert() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'pg_catalog'
    AS $_$
DECLARE
    authority_allowed BOOLEAN;
    existing JSONB;
    current_state TEXT;
    current_observed public.capability_state;
    missing_predicate TEXT;
    legal_transition BOOLEAN;
BEGIN
    EXECUTE pg_catalog.format(
        'SELECT %I.activation_authority_allowed($1)', TG_TABLE_SCHEMA
    ) INTO authority_allowed USING TG_TABLE_SCHEMA;
    IF NOT authority_allowed THEN
        RAISE EXCEPTION 'activation writes require separate least-privilege activation authority'
            USING ERRCODE = '42501';
    END IF;
    PERFORM pg_catalog.pg_advisory_xact_lock(
        pg_catalog.hashtextextended(
            NEW.capability_kind::TEXT || E'\x1f' || COALESCE(NEW.capability_instance, ''), 0
        )
    );
    EXECUTE pg_catalog.format(
        'SELECT pg_catalog.to_jsonb(transition) '
        'FROM %I.activation_transition AS transition '
        'WHERE request_fingerprint = $1',
        TG_TABLE_SCHEMA
    ) INTO existing USING NEW.request_fingerprint;
    IF existing IS NOT NULL THEN
        IF ROW(
            existing ->> 'capability_kind', existing ->> 'capability_instance',
            existing ->> 'prior_state', existing ->> 'new_state',
            existing ->> 'actor', existing ->> 'evidence_ref',
            existing ->> 'config_checksum', existing ->> 'capability_fingerprint',
            existing ->> 'trigger', existing ->> 'observed_state'
        ) IS DISTINCT FROM ROW(
            NEW.capability_kind::TEXT, NEW.capability_instance,
            NEW.prior_state::TEXT, NEW.new_state::TEXT, NEW.actor,
            NEW.evidence_ref, NEW.config_checksum, NEW.capability_fingerprint,
            NEW.trigger::TEXT, NEW.observed_state::TEXT
        ) THEN
            RAISE EXCEPTION 'activation request fingerprint conflicts with existing transition'
                USING ERRCODE = 'MI043';
        END IF;
        RETURN NULL;
    END IF;

    EXECUTE pg_catalog.format(
        'SELECT new_state::pg_catalog.text, observed_state '
        'FROM %I.activation_transition '
        'WHERE capability_kind = $1 AND capability_instance IS NOT DISTINCT FROM $2 '
        'ORDER BY event_seq DESC LIMIT 1',
        TG_TABLE_SCHEMA
    ) INTO current_state, current_observed USING NEW.capability_kind, NEW.capability_instance;
    current_state := COALESCE(current_state, 'disabled');
    IF current_state <> NEW.prior_state::TEXT THEN
        RAISE EXCEPTION 'expected prior activation state %, found %', NEW.prior_state, current_state
            USING ERRCODE = 'MI040';
    END IF;

    IF NEW.observed_state IS NOT NULL THEN
        IF NEW.capability_fingerprint IS NULL THEN
            RAISE EXCEPTION 'observed activation state requires a capability fingerprint'
                USING ERRCODE = 'MI066';
        END IF;
        current_observed := COALESCE(
            current_observed,
            CASE WHEN NEW.new_state = 'disabled' THEN 'disabled'::public.capability_state
                 ELSE 'pending'::public.capability_state END
        );
        legal_transition := current_observed = NEW.observed_state OR (
            (current_observed, NEW.observed_state, NEW.trigger) IN (
                ('unconfigured', 'disabled', 'config'),
                ('unconfigured', 'pending', 'config'),
                ('disabled', 'pending', 'config'),
                ('disabled', 'unconfigured', 'config'),
                ('pending', 'active', 'requirement'),
                ('pending', 'disabled', 'config'),
                ('pending', 'unconfigured', 'config'),
                ('active', 'suspended', 'requirement'),
                ('active', 'degraded', 'failure'),
                ('active', 'disabled', 'config'),
                ('suspended', 'active', 'requirement'),
                ('suspended', 'disabled', 'config'),
                ('suspended', 'unconfigured', 'config'),
                ('degraded', 'active', 'recovery'),
                ('degraded', 'suspended', 'requirement'),
                ('degraded', 'disabled', 'config')
            )
        );
        IF NOT legal_transition THEN
            RAISE EXCEPTION 'illegal capability state transition % -> % via %',
                current_observed, NEW.observed_state, NEW.trigger USING ERRCODE = 'MI067';
        END IF;
    END IF;

    IF NEW.observed_state = 'active' THEN
        EXECUTE pg_catalog.format(
            'SELECT required.predicate_kind::pg_catalog.text '
            'FROM %I.activation_required_predicate required '
            'WHERE required.capability_kind = $1 AND required.declared_mode = $3 '
            'AND NOT COALESCE(('
            'SELECT observation.inspected AND observation.satisfied '
            'AND observation.observed_at <= pg_catalog.now() '
            'FROM %I.activation_requirement_observation observation '
            'WHERE observation.capability_kind = $1 '
            'AND observation.capability_instance IS NOT DISTINCT FROM $2 '
            'AND observation.predicate_kind = required.predicate_kind '
            'ORDER BY observation.event_seq DESC LIMIT 1), FALSE) '
            'ORDER BY required.predicate_kind::pg_catalog.text LIMIT 1',
            TG_TABLE_SCHEMA, TG_TABLE_SCHEMA
        ) INTO missing_predicate USING NEW.capability_kind, NEW.capability_instance, NEW.new_state;
        IF missing_predicate IS NOT NULL THEN
            RAISE EXCEPTION 'active transition lacks satisfied latest predicate %',
                missing_predicate USING ERRCODE = 'MI041';
        END IF;
    END IF;

    EXECUTE 'SELECT pg_catalog.nextval($1::pg_catalog.regclass)'
        INTO NEW.event_seq
        USING pg_catalog.format('%I.activation_event_seq', TG_TABLE_SCHEMA);
    NEW.recorded_at := pg_catalog.now();
    RETURN NEW;
END;
$_$;

-- Keep every existing identity, provenance, assignment, policy, and freshness check.  The
-- only changed clause binds an eligible admission to the latest scoped activation authority.
CREATE OR REPLACE FUNCTION public.first_party_admission_allowed(
    source_schema name,
    document jsonb
) RETURNS boolean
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
    'AND public.activation_capability_authorized('
    '$2, r.capability_kind::TEXT, r.capability_instance, '
    '$1->>''capability_fingerprint''))',
    source_schema,source_schema,source_schema,source_schema,source_schema,
    source_schema,source_schema,source_schema
  ) INTO allowed USING document, source_schema;
  RETURN coalesce(allowed,FALSE);
END;
$_$;

REVOKE ALL ON FUNCTION public.activation_capability_authorized(name, text, text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.activation_capability_authorized(name, text, text, text)
    TO operator;
GRANT EXECUTE ON FUNCTION public.activation_capability_authorized(name, text, text, text)
    TO first_party_writer;
