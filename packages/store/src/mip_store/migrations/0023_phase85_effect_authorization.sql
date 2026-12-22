-- Bind Phase 8.5 live effects to the current capability activation record.

CREATE OR REPLACE FUNCTION public.phase85_capability_effect_authorized(
    activation_schema name,
    requested_kind text,
    requested_instance text,
    requested_effect text,
    requested_fingerprint text
) RETURNS boolean
    LANGUAGE plpgsql STABLE SECURITY DEFINER
    SET search_path TO 'pg_catalog'
    AS $_$
DECLARE effect_declared boolean;
DECLARE installed boolean;
DECLARE expected_owner oid;
DECLARE schema_oid oid;
DECLARE schema_owner oid;
BEGIN
    SELECT oid INTO expected_owner FROM pg_catalog.pg_roles WHERE rolname=current_user;
    SELECT oid,nspowner INTO schema_oid,schema_owner FROM pg_catalog.pg_namespace
      WHERE nspname=activation_schema;
    IF schema_oid IS NULL OR NOT (
        schema_owner=expected_owner OR (
            schema_owner=(SELECT oid FROM pg_catalog.pg_roles WHERE rolname='pg_database_owner')
            AND expected_owner=(SELECT datdba FROM pg_catalog.pg_database
                                 WHERE datname=pg_catalog.current_database())
        )
    ) OR (
        SELECT count(*) FROM pg_catalog.pg_class
         WHERE relnamespace=schema_oid AND relname IN (
            'source_chassis_installation','activation_transition',
            'activation_required_predicate','activation_requirement_observation'
         ) AND relowner=expected_owner
    ) <> 4 THEN
        RAISE EXCEPTION 'unmanaged or incorrectly owned activation schema';
    END IF;
    EXECUTE pg_catalog.format(
        'SELECT EXISTS (SELECT 1 FROM %I.source_chassis_installation '
        'WHERE schema_name=$1 AND marker=''MIP_MANAGED_SCHEMA:phase82:v1'')', activation_schema
    ) INTO installed USING activation_schema;
    IF NOT installed THEN RAISE EXCEPTION 'unmanaged activation schema'; END IF;
    effect_declared := CASE requested_kind
        WHEN 'patron_crm' THEN requested_effect IN ('queue','slot_resolution','score','render')
        WHEN 'retail_ticketing' THEN requested_effect IN ('queue','slot_resolution','score','render')
        WHEN 'pms' THEN requested_effect IN ('queue','slot_resolution','score','render')
        WHEN 'paid_vendor' THEN requested_effect IN ('slot_resolution','score','render')
        WHEN 'access_rfid' THEN requested_effect IN ('slot_resolution','score','render')
        WHEN 'watch_feed' THEN requested_effect IN ('queue','slot_resolution','score','render')
        WHEN 'incident_feed' THEN requested_effect = 'render'
        WHEN 'new_flow_delivery' THEN requested_effect = 'delivery'
        ELSE FALSE
    END;
    RETURN effect_declared IS TRUE
       AND requested_fingerprint IS NOT NULL
       AND public.activation_capability_authorized(
           activation_schema, requested_kind, requested_instance, requested_fingerprint
       );
END;
$_$;

REVOKE ALL ON FUNCTION public.phase85_capability_effect_authorized(name,text,text,text,text)
    FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.phase85_capability_effect_authorized(name,text,text,text,text)
    TO phase85_writer;

CREATE OR REPLACE FUNCTION public.phase85_complete_sync(source_schema name, sync_source_id text, sync_scope text, sync_origin text, sync_mapping_version text, sync_cutoff timestamp with time zone, decisions jsonb, transitions jsonb, quarantines jsonb, folio_entries jsonb, pretour_requests jsonb) RETURNS void
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog'
    AS $_$
DECLARE
    document JSONB;
    valid BOOLEAN;
    source_capability_kind TEXT;
    source_capability_instance TEXT;
    missing_predicate TEXT;
    installed BOOLEAN;
    expected_owner OID;
    schema_oid OID;
    schema_owner OID;
BEGIN
    IF NOT pg_catalog.pg_has_role(session_user,'phase85_writer','MEMBER') THEN
        RAISE EXCEPTION 'Phase 8.5 completion requires isolated writer authority'
            USING ERRCODE='42501';
    END IF;
    IF pg_catalog.jsonb_typeof(decisions)<>'array'
       OR pg_catalog.jsonb_typeof(transitions)<>'array'
       OR pg_catalog.jsonb_typeof(quarantines)<>'array'
       OR pg_catalog.jsonb_typeof(folio_entries)<>'array'
       OR pg_catalog.jsonb_typeof(pretour_requests)<>'array' THEN
        RAISE EXCEPTION 'Phase 8.5 completion children must be arrays';
    END IF;
    SELECT oid INTO expected_owner FROM pg_catalog.pg_roles WHERE rolname=current_user;
    SELECT oid,nspowner INTO schema_oid,schema_owner FROM pg_catalog.pg_namespace
      WHERE nspname=source_schema;
    IF schema_oid IS NULL OR NOT (
        schema_owner=expected_owner OR (
            schema_owner=(SELECT oid FROM pg_catalog.pg_roles WHERE rolname='pg_database_owner')
            AND expected_owner=(SELECT datdba FROM pg_catalog.pg_database
                                 WHERE datname=pg_catalog.current_database())
        )
    ) OR (
        SELECT count(*) FROM pg_catalog.pg_class
         WHERE relnamespace=schema_oid AND relname IN (
            'source_chassis_installation','canonical_event_revision',
            'first_party_source_registration','phase85_rate_decision',
            'phase85_behavior_transition','phase85_outcome_quarantine',
            'phase85_folio_entry','phase85_pretour_request'
         ) AND relowner=expected_owner
    ) <> 8 THEN
        RAISE EXCEPTION 'unmanaged or incorrectly owned Phase 8.5 schema';
    END IF;
    EXECUTE pg_catalog.format(
        'SELECT EXISTS (SELECT 1 FROM %I.source_chassis_installation '
        'WHERE schema_name=$1 AND marker=''MIP_MANAGED_SCHEMA:phase82:v1'')', source_schema
    ) INTO installed USING source_schema;
    IF NOT installed THEN RAISE EXCEPTION 'unmanaged Phase 8.5 schema'; END IF;
    EXECUTE pg_catalog.format(
      'WITH ranked AS (SELECT revision_id,canonical_body->>''event_kind'' AS kind,'
      'row_number() OVER (PARTITION BY event_id ORDER BY effective_at DESC,'
      'coalesce(observed_at,effective_at) DESC,applied_at DESC,revision_id DESC) AS rank '
      'FROM %I.canonical_event_revision WHERE source_id=$1 AND evidence_scope::text=$2 '
      'AND origin_class::text=$3 AND effective_at<=$4 AND coalesce(observed_at,effective_at)<=$4 '
      'AND applied_at<=$4 AND mapping_approved_at<=$4 AND binding_approved_at<=$4),'
      'expected AS (SELECT revision_id FROM ranked WHERE rank=1 AND kind=''crm_lead''),'
      'supplied AS (SELECT value->>''lead_revision_id'' AS revision_id '
      'FROM pg_catalog.jsonb_array_elements($5)) '
      'SELECT NOT EXISTS ((SELECT revision_id FROM expected EXCEPT SELECT revision_id FROM supplied) '
      'UNION ALL (SELECT revision_id FROM supplied EXCEPT SELECT revision_id FROM expected))',
      source_schema)
      INTO valid USING sync_source_id,sync_scope,sync_origin,sync_cutoff,decisions;
    IF valid IS NOT TRUE THEN RAISE EXCEPTION 'Rate completion omitted or added canonical leads'; END IF;
    EXECUTE pg_catalog.format(
      'WITH ranked AS (SELECT revision_id,canonical_body->>''event_kind'' AS kind,'
      'row_number() OVER (PARTITION BY event_id ORDER BY effective_at DESC,'
      'coalesce(observed_at,effective_at) DESC,applied_at DESC,revision_id DESC) AS rank '
      'FROM %I.canonical_event_revision WHERE source_id=$1 AND evidence_scope::text=$2 '
      'AND origin_class::text=$3 AND effective_at<=$4 AND coalesce(observed_at,effective_at)<=$4 '
      'AND applied_at<=$4 AND mapping_approved_at<=$4 AND binding_approved_at<=$4),'
      'expected AS (SELECT revision_id FROM ranked WHERE rank=1 AND kind=''crm_pipeline''),'
      'supplied AS (SELECT value->>''canonical_revision_id'' AS revision_id '
      'FROM pg_catalog.jsonb_array_elements($5 || $6)) '
      'SELECT NOT EXISTS ((SELECT revision_id FROM expected EXCEPT SELECT revision_id FROM supplied) '
      'UNION ALL (SELECT revision_id FROM supplied EXCEPT SELECT revision_id FROM expected))',
      source_schema)
      INTO valid USING sync_source_id,sync_scope,sync_origin,sync_cutoff,transitions,quarantines;
    IF valid IS NOT TRUE THEN RAISE EXCEPTION 'outcome completion omitted or added pipeline states'; END IF;
    FOR document IN SELECT value FROM pg_catalog.jsonb_array_elements(decisions) LOOP
        IF document->>'policy_version'<>sync_mapping_version THEN
            RAISE EXCEPTION 'Phase 8.5 Rate policy version does not match the sync mapping'
                USING ERRCODE='MI085';
        END IF;
        IF (document->>'production_effect')::BOOLEAN THEN
            EXECUTE pg_catalog.format(
              'SELECT registration.capability_kind::pg_catalog.text, '
              'registration.capability_instance FROM %I.first_party_source_registration '
              'registration WHERE registration.source_id=$1 '
              'AND registration.evidence_scope::pg_catalog.text=$2 '
              'AND registration.origin_class::pg_catalog.text=$3', source_schema)
              INTO source_capability_kind, source_capability_instance
              USING document->>'source_id', document->>'evidence_scope',
                    document->>'origin_class';
            IF source_capability_kind IS NULL THEN
                RAISE EXCEPTION 'Phase 8.5 production Rate effect lacks exact source registration';
            END IF;
            PERFORM pg_catalog.pg_advisory_xact_lock(
                pg_catalog.hashtextextended(
                    source_capability_kind || E'\x1f' ||
                    COALESCE(source_capability_instance, ''), 0
                )
            );
            IF NOT public.phase85_capability_effect_authorized(
                source_schema, source_capability_kind, source_capability_instance,
                'score', document->>'capability_fingerprint'
            ) THEN
                EXECUTE pg_catalog.format(
                  'SELECT required.predicate_kind::pg_catalog.text '
                  'FROM %I.activation_required_predicate required '
                  'WHERE required.capability_kind::pg_catalog.text=$1 '
                  'AND required.declared_mode=''active'' '
                  'AND NOT COALESCE((SELECT observation.inspected AND observation.satisfied '
                  'AND observation.observed_at<=pg_catalog.now() '
                  'FROM %I.activation_requirement_observation observation '
                  'WHERE observation.capability_kind=required.capability_kind '
                  'AND observation.capability_instance IS NOT DISTINCT FROM $2 '
                  'AND observation.predicate_kind=required.predicate_kind '
                  'ORDER BY observation.event_seq DESC LIMIT 1),FALSE) '
                  'ORDER BY required.predicate_kind::pg_catalog.text LIMIT 1',
                  source_schema, source_schema)
                  INTO missing_predicate
                  USING source_capability_kind, source_capability_instance;
                IF missing_predicate IS NOT NULL THEN
                    RAISE EXCEPTION 'Phase 8.5 capability %:% lacks satisfied predicate %',
                        source_capability_kind, source_capability_instance, missing_predicate
                        USING ERRCODE='MI086';
                END IF;
                RAISE EXCEPTION 'Phase 8.5 capability %:% lacks current score authority',
                    source_capability_kind, source_capability_instance USING ERRCODE='MI086';
            END IF;
        END IF;
        EXECUTE pg_catalog.format(
          'SELECT source_id=$2 AND evidence_scope::text=$3 AND origin_class::text=$4 '
          'AND canonical_body->>''event_kind''=''crm_lead'' FROM %I.canonical_event_revision '
          'WHERE revision_id=$1',source_schema)
          INTO valid USING document->>'lead_revision_id',document->>'source_id',
                           document->>'evidence_scope',document->>'origin_class';
        IF valid IS NOT TRUE THEN RAISE EXCEPTION 'invalid Rate canonical provenance'; END IF;
        EXECUTE pg_catalog.format(
          'INSERT INTO %I.phase85_rate_decision '
          '(decision_id,source_id,evidence_scope,origin_class,lead_event_id,lead_revision_id,'
          'policy_version,safety_checksum,state,production_effect,decided_at,content_checksum,'
          'decision_json) VALUES ($1->>''decision_id'',$1->>''source_id'','
          '($1->>''evidence_scope'')::%I.evidence_scope,'
          '($1->>''origin_class'')::%I.first_party_origin_class,$1->>''lead_event_id'','
          '$1->>''lead_revision_id'',$1->>''policy_version'',$1->>''safety_checksum'','
          '($1->>''state'')::%I.phase85_rate_state,($1->>''production_effect'')::boolean,'
          '($1->>''decided_at'')::timestamptz,$1->>''content_checksum'',$1) '
          'ON CONFLICT (decision_id) DO NOTHING',
          source_schema,source_schema,source_schema,source_schema) USING document;
    END LOOP;
    FOR document IN SELECT value FROM pg_catalog.jsonb_array_elements(transitions) LOOP
        EXECUTE pg_catalog.format(
          'SELECT source_id=$2 AND evidence_scope::text=$3 AND origin_class::text=$4 '
          'AND canonical_body->>''event_kind''=''crm_pipeline'' '
          'FROM %I.canonical_event_revision WHERE revision_id=$1',source_schema)
          INTO valid USING document->>'canonical_revision_id',document->>'source_id',
                           document->>'evidence_scope',document->>'origin_class';
        IF valid IS NOT TRUE THEN RAISE EXCEPTION 'invalid transition canonical provenance'; END IF;
        EXECUTE pg_catalog.format(
          'INSERT INTO %I.phase85_behavior_transition '
          '(transition_id,source_id,evidence_scope,origin_class,product_household_id,'
          'canonical_event_id,canonical_revision_id,mapping_version,behavior_class,'
          'source_event_at,canonical_revision_effective_at,canonical_revision_observed_at,'
          'canonical_revision_applied_at,attribution_state,appearance_id,content_checksum,'
          'transition_json) VALUES ($1->>''transition_id'',$1->>''source_id'','
          '($1->>''evidence_scope'')::%I.evidence_scope,'
          '($1->>''origin_class'')::%I.first_party_origin_class,'
          '$1->>''product_household_id'',$1->>''canonical_event_id'','
          '$1->>''canonical_revision_id'',$1->>''mapping_version'','
          '($1->>''behavior_class'')::%I.phase85_behavior_class,'
          '($1->>''source_event_at'')::timestamptz,'
          '($1->>''canonical_revision_effective_at'')::timestamptz,'
          '($1->>''canonical_revision_observed_at'')::timestamptz,'
          '($1->>''canonical_revision_applied_at'')::timestamptz,'
          '($1->>''attribution_state'')::%I.phase85_attribution_state,'
          '$1->>''appearance_id'',$1->>''content_checksum'',$1) '
          'ON CONFLICT (transition_id) DO NOTHING',
          source_schema,source_schema,source_schema,source_schema,source_schema) USING document;
    END LOOP;
    FOR document IN SELECT value FROM pg_catalog.jsonb_array_elements(quarantines) LOOP
        EXECUTE pg_catalog.format(
          'INSERT INTO %I.phase85_outcome_quarantine '
          '(quarantine_id,source_id,evidence_scope,origin_class,canonical_event_id,'
          'canonical_revision_id,mapping_version,reason,recorded_at,content_checksum,'
          'quarantine_json) VALUES ($1->>''quarantine_id'',$1->>''source_id'','
          '($1->>''evidence_scope'')::%I.evidence_scope,'
          '($1->>''origin_class'')::%I.first_party_origin_class,$1->>''canonical_event_id'','
          '$1->>''canonical_revision_id'',$1->>''mapping_version'',$1->>''reason'','
          '($1->>''recorded_at'')::timestamptz,$1->>''content_checksum'',$1) '
          'ON CONFLICT (quarantine_id) DO NOTHING',source_schema,source_schema,source_schema)
          USING document;
    END LOOP;
    FOR document IN SELECT value FROM pg_catalog.jsonb_array_elements(folio_entries) LOOP
        EXECUTE pg_catalog.format(
          'INSERT INTO %I.phase85_folio_entry '
          '(entry_id,household_id,source_id,evidence_scope,origin_class,mapping_version,'
          'transition_id,source_event_at,recorded_at,content_checksum,entry_json) '
          'VALUES ($1->>''entry_id'',$1->>''household_id'',$1->>''source_id'','
          '($1->>''evidence_scope'')::%I.evidence_scope,'
          '($1->>''origin_class'')::%I.first_party_origin_class,$1->>''mapping_version'','
          '$1->>''transition_id'',($1->>''source_event_at'')::timestamptz,'
          '($1->>''recorded_at'')::timestamptz,$1->>''content_checksum'',$1) '
          'ON CONFLICT (entry_id) DO NOTHING',source_schema,source_schema,source_schema)
          USING document;
    END LOOP;
    FOR document IN SELECT value FROM pg_catalog.jsonb_array_elements(pretour_requests) LOOP
        IF (document->>'delivery_allowed')::BOOLEAN THEN
            PERFORM pg_catalog.pg_advisory_xact_lock(
                pg_catalog.hashtextextended('new_flow_delivery' || E'\x1f', 0)
            );
        END IF;
        IF (document->>'delivery_allowed')::BOOLEAN
           AND NOT public.phase85_capability_effect_authorized(
               source_schema, 'new_flow_delivery', NULL, 'delivery',
               document->>'delivery_capability_fingerprint'
           ) THEN
            EXECUTE pg_catalog.format(
              'SELECT required.predicate_kind::pg_catalog.text '
              'FROM %I.activation_required_predicate required '
              'WHERE required.capability_kind::pg_catalog.text=''new_flow_delivery'' '
              'AND required.declared_mode=''active'' '
              'AND NOT COALESCE((SELECT observation.inspected AND observation.satisfied '
              'AND observation.observed_at<=pg_catalog.now() '
              'FROM %I.activation_requirement_observation observation '
              'WHERE observation.capability_kind=required.capability_kind '
              'AND observation.capability_instance IS NULL '
              'AND observation.predicate_kind=required.predicate_kind '
              'ORDER BY observation.event_seq DESC LIMIT 1),FALSE) '
              'ORDER BY required.predicate_kind::pg_catalog.text LIMIT 1',
              source_schema, source_schema)
              INTO missing_predicate;
            IF missing_predicate IS NOT NULL THEN
                RAISE EXCEPTION 'Phase 8.5 capability new_flow_delivery lacks satisfied predicate %',
                    missing_predicate USING ERRCODE='MI086';
            END IF;
            RAISE EXCEPTION 'Phase 8.5 capability new_flow_delivery lacks current delivery authority'
                USING ERRCODE='MI086';
        END IF;
        EXECUTE pg_catalog.format(
          'INSERT INTO %I.phase85_pretour_request '
          '(request_id,household_id,source_id,evidence_scope,origin_class,'
          'triggering_transition_id,triggering_canonical_revision_id,render_id,safety_checksum,'
          'gate_checksum,state,delivery_allowed,requested_at,content_checksum,request_json) '
          'VALUES ($1->>''request_id'',$1->>''household_id'',$1->>''source_id'','
          '($1->>''evidence_scope'')::%I.evidence_scope,'
          '($1->>''origin_class'')::%I.first_party_origin_class,'
          '$1->>''triggering_transition_id'',$1->>''triggering_canonical_revision_id'','
          '$1->>''render_id'',$1->>''safety_checksum'',$1->>''gate_checksum'','
          '($1->>''state'')::%I.phase85_pretour_state,'
          '($1->>''delivery_allowed'')::boolean,($1->>''requested_at'')::timestamptz,'
          '$1->>''content_checksum'',$1) ON CONFLICT (request_id) DO NOTHING',
          source_schema,source_schema,source_schema,source_schema) USING document;
    END LOOP;
END;
$_$;
