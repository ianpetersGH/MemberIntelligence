-- Persist scoped activation requirements without manufacturing source permission.

CREATE TYPE public.capability_state AS ENUM
    ('unconfigured', 'disabled', 'pending', 'active', 'suspended', 'degraded');

CREATE TYPE public.activation_trigger AS ENUM
    ('operator', 'config', 'requirement', 'failure', 'recovery');

CREATE TYPE public.requirement_predicate_kind AS ENUM
    ('source_configured', 'credential_present', 'source_contract_recorded',
     'identity_map_available', 'schema_version_supported', 'recipient_allowed',
     'source_use_terms_recorded', 'execution_receipt_recent');

CREATE TYPE public.commercial_basis AS ENUM
    ('subscription', 'per_call', 'included', 'none_required', 'unknown');

CREATE FUNCTION public.activation_text_array_nonblank(value text[]) RETURNS boolean
    LANGUAGE sql IMMUTABLE
    SET search_path TO 'pg_catalog'
    AS $$
    SELECT value IS NOT NULL AND NOT EXISTS (
        SELECT 1
        FROM pg_catalog.unnest(value) AS item
        WHERE NOT public.source_text_nonblank(item)
    );
$$;

-- Extend the least-privilege identity to the two new histories and their read-only matrix.
CREATE OR REPLACE FUNCTION public.activation_authority_allowed(
    activation_schema name DEFAULT 'public'::name
) RETURNS boolean
    LANGUAGE sql STABLE
    SET search_path TO 'pg_catalog'
    AS $$
    WITH RECURSIVE identity_roles(oid) AS (
        SELECT oid FROM pg_catalog.pg_roles
         WHERE rolname IN (current_user, session_user)
    ),
    reachable_roles(oid) AS (
        SELECT oid FROM identity_roles
        UNION
        SELECT membership.roleid
          FROM pg_catalog.pg_auth_members AS membership
          JOIN reachable_roles AS reachable ON reachable.oid = membership.member
    )
    SELECT pg_catalog.pg_has_role(current_user, 'activation_operator', 'MEMBER')
       AND NOT pg_catalog.pg_has_role(current_user, 'operator', 'MEMBER')
       AND pg_catalog.pg_has_role(session_user, 'activation_operator', 'MEMBER')
       AND NOT pg_catalog.pg_has_role(session_user, 'operator', 'MEMBER')
       AND NOT role.rolsuper
       AND NOT role.rolcreatedb
       AND NOT role.rolcreaterole
       AND NOT role.rolreplication
       AND NOT role.rolbypassrls
       AND NOT session_role.rolsuper
       AND NOT session_role.rolcreatedb
       AND NOT session_role.rolcreaterole
       AND NOT session_role.rolreplication
       AND NOT session_role.rolbypassrls
       AND database.datdba NOT IN (role.oid, session_role.oid)
       AND NOT pg_catalog.has_database_privilege(current_user, database.oid, 'CREATE')
       AND NOT pg_catalog.has_database_privilege(session_user, database.oid, 'CREATE')
       AND NOT EXISTS (
            SELECT 1 FROM reachable_roles AS reachable
             WHERE reachable.oid NOT IN (
                role.oid,
                session_role.oid,
                (SELECT oid FROM pg_catalog.pg_roles WHERE rolname = 'activation_operator')
             )
       )
       AND NOT EXISTS (
            SELECT 1
              FROM pg_catalog.pg_namespace AS namespace
             WHERE pg_catalog.left(namespace.nspname, 3) <> 'pg_'
               AND namespace.nspname <> 'information_schema'
               AND (
                    pg_catalog.has_schema_privilege(current_user, namespace.oid, 'CREATE')
                    OR pg_catalog.has_schema_privilege(session_user, namespace.oid, 'CREATE')
               )
       )
       AND NOT EXISTS (
            SELECT 1
              FROM pg_catalog.pg_class AS relation
              JOIN pg_catalog.pg_namespace AS namespace
                ON namespace.oid = relation.relnamespace
             WHERE relation.relkind IN ('r', 'p', 'v', 'm', 'f')
               AND pg_catalog.left(namespace.nspname, 3) <> 'pg_'
               AND namespace.nspname <> 'information_schema'
               AND NOT (
                    namespace.nspname = activation_schema
                    AND relation.relname IN (
                        'activation_required_gate',
                        'activation_required_predicate',
                        'activation_gate_evidence',
                        'activation_transition',
                        'activation_requirement_observation',
                        'activation_source_use_terms'
                    )
               )
               AND (
                    pg_catalog.has_table_privilege(current_user, relation.oid, 'SELECT')
                    OR pg_catalog.has_table_privilege(current_user, relation.oid, 'INSERT')
                    OR pg_catalog.has_table_privilege(current_user, relation.oid, 'UPDATE')
                    OR pg_catalog.has_table_privilege(current_user, relation.oid, 'DELETE')
                    OR pg_catalog.has_table_privilege(current_user, relation.oid, 'TRUNCATE')
                    OR pg_catalog.has_table_privilege(session_user, relation.oid, 'SELECT')
                    OR pg_catalog.has_table_privilege(session_user, relation.oid, 'INSERT')
                    OR pg_catalog.has_table_privilege(session_user, relation.oid, 'UPDATE')
                    OR pg_catalog.has_table_privilege(session_user, relation.oid, 'DELETE')
                    OR pg_catalog.has_table_privilege(session_user, relation.oid, 'TRUNCATE')
               )
       )
       AND NOT EXISTS (
            SELECT 1
              FROM pg_catalog.pg_class AS relation
              JOIN pg_catalog.pg_namespace AS namespace
                ON namespace.oid = relation.relnamespace
             WHERE relation.relkind IN ('r', 'p')
               AND namespace.nspname = activation_schema
               AND relation.relname IN (
                    'activation_required_gate',
                    'activation_required_predicate',
                    'activation_gate_evidence',
                    'activation_transition',
                    'activation_requirement_observation',
                    'activation_source_use_terms'
               )
               AND (
                    (
                        relation.relname IN (
                            'activation_required_gate', 'activation_required_predicate'
                        )
                        AND (
                            pg_catalog.has_table_privilege(current_user, relation.oid, 'INSERT')
                            OR pg_catalog.has_table_privilege(
                                session_user, relation.oid, 'INSERT'
                            )
                        )
                    )
                    OR pg_catalog.has_table_privilege(current_user, relation.oid, 'UPDATE')
                    OR pg_catalog.has_table_privilege(current_user, relation.oid, 'DELETE')
                    OR pg_catalog.has_table_privilege(current_user, relation.oid, 'TRUNCATE')
                    OR pg_catalog.has_table_privilege(session_user, relation.oid, 'UPDATE')
                    OR pg_catalog.has_table_privilege(session_user, relation.oid, 'DELETE')
                    OR pg_catalog.has_table_privilege(session_user, relation.oid, 'TRUNCATE')
               )
       )
       AND NOT EXISTS (
            SELECT 1
              FROM pg_catalog.pg_class AS sequence
              JOIN pg_catalog.pg_namespace AS namespace
                ON namespace.oid = sequence.relnamespace
             WHERE sequence.relkind = 'S'
               AND pg_catalog.left(namespace.nspname, 3) <> 'pg_'
               AND NOT (
                    namespace.nspname = activation_schema
                    AND sequence.relname = 'activation_event_seq'
               )
               AND (
                    pg_catalog.has_sequence_privilege(current_user, sequence.oid, 'USAGE')
                    OR pg_catalog.has_sequence_privilege(current_user, sequence.oid, 'SELECT')
                    OR pg_catalog.has_sequence_privilege(current_user, sequence.oid, 'UPDATE')
                    OR pg_catalog.has_sequence_privilege(session_user, sequence.oid, 'USAGE')
                    OR pg_catalog.has_sequence_privilege(session_user, sequence.oid, 'SELECT')
                    OR pg_catalog.has_sequence_privilege(session_user, sequence.oid, 'UPDATE')
               )
       )
       AND NOT EXISTS (
            SELECT 1
              FROM pg_catalog.pg_class AS sequence
              JOIN pg_catalog.pg_namespace AS namespace
                ON namespace.oid = sequence.relnamespace
             WHERE sequence.relkind = 'S'
               AND namespace.nspname = activation_schema
               AND sequence.relname = 'activation_event_seq'
               AND (
                    pg_catalog.has_sequence_privilege(current_user, sequence.oid, 'UPDATE')
                    OR pg_catalog.has_sequence_privilege(session_user, sequence.oid, 'UPDATE')
               )
       )
      FROM pg_catalog.pg_roles AS role
      JOIN pg_catalog.pg_roles AS session_role ON session_role.rolname = session_user
      JOIN pg_catalog.pg_database AS database ON database.datname = pg_catalog.current_database()
     WHERE role.rolname = current_user;
$$;

ALTER TABLE public.activation_transition
    ADD COLUMN capability_fingerprint character(64),
    ADD COLUMN trigger public.activation_trigger NOT NULL DEFAULT 'operator',
    ADD COLUMN observed_state public.capability_state,
    ADD CONSTRAINT activation_transition_capability_fingerprint_check CHECK (
        capability_fingerprint IS NULL
        OR capability_fingerprint ~ '^[0-9a-f]{64}$'
    );

CREATE TABLE public.activation_required_predicate (
    capability_kind public.capability_kind NOT NULL,
    declared_mode public.activation_state NOT NULL,
    predicate_kind public.requirement_predicate_kind NOT NULL,
    PRIMARY KEY (capability_kind, declared_mode, predicate_kind)
);

CREATE TABLE public.activation_requirement_observation (
    observation_id text PRIMARY KEY,
    event_seq bigint NOT NULL UNIQUE,
    capability_kind public.capability_kind NOT NULL,
    capability_instance text,
    predicate_kind public.requirement_predicate_kind NOT NULL,
    inspected boolean NOT NULL,
    satisfied boolean,
    subject text NOT NULL,
    observed text NOT NULL,
    observed_at timestamp with time zone NOT NULL,
    request_fingerprint character(64) NOT NULL UNIQUE,
    CONSTRAINT activation_requirement_observation_id_check CHECK (
        public.source_text_nonblank(observation_id)
    ),
    CONSTRAINT activation_requirement_observation_shape_check CHECK (
        (inspected AND satisfied IS NOT NULL)
        OR (NOT inspected AND satisfied IS NULL)
    ),
    CONSTRAINT activation_requirement_subject_check CHECK (public.source_text_nonblank(subject)),
    CONSTRAINT activation_requirement_observed_check CHECK (public.source_text_nonblank(observed)),
    CONSTRAINT activation_requirement_fingerprint_check CHECK (
        request_fingerprint ~ '^[0-9a-f]{64}$'
    ),
    CONSTRAINT activation_requirement_capability_cardinality CHECK (
        (
            capability_kind IN ('paid_vendor', 'watch_feed', 'incident_feed')
            AND public.source_text_nonblank(capability_instance)
            AND lower(capability_instance) <> 'unconfigured'
        ) OR (
            capability_kind NOT IN ('paid_vendor', 'watch_feed', 'incident_feed')
            AND capability_instance IS NULL
        )
    )
);

CREATE TABLE public.activation_source_use_terms (
    terms_id text PRIMARY KEY,
    event_seq bigint NOT NULL UNIQUE,
    capability_kind public.capability_kind NOT NULL,
    capability_instance text,
    terms_ref text NOT NULL,
    permitted_uses text[] NOT NULL,
    prohibited_uses text[] NOT NULL,
    commercial_basis public.commercial_basis NOT NULL,
    credential_reference text,
    recorded_by text NOT NULL,
    recorded_at timestamp with time zone NOT NULL,
    request_fingerprint character(64) NOT NULL UNIQUE,
    CONSTRAINT activation_source_use_terms_id_check CHECK (public.source_text_nonblank(terms_id)),
    CONSTRAINT activation_source_use_terms_ref_check CHECK (public.source_text_nonblank(terms_ref)),
    CONSTRAINT activation_source_use_terms_permitted_check CHECK (
        public.activation_text_array_nonblank(permitted_uses)
    ),
    CONSTRAINT activation_source_use_terms_prohibited_check CHECK (
        public.activation_text_array_nonblank(prohibited_uses)
    ),
    CONSTRAINT activation_source_use_terms_credential_check CHECK (
        credential_reference IS NULL OR public.source_text_nonblank(credential_reference)
    ),
    CONSTRAINT activation_source_use_terms_recorded_by_check CHECK (
        public.source_text_nonblank(recorded_by)
    ),
    CONSTRAINT activation_source_use_terms_fingerprint_check CHECK (
        request_fingerprint ~ '^[0-9a-f]{64}$'
    ),
    CONSTRAINT activation_source_use_terms_capability_cardinality CHECK (
        (
            capability_kind IN ('paid_vendor', 'watch_feed', 'incident_feed')
            AND public.source_text_nonblank(capability_instance)
            AND lower(capability_instance) <> 'unconfigured'
        ) OR (
            capability_kind NOT IN ('paid_vendor', 'watch_feed', 'incident_feed')
            AND capability_instance IS NULL
        )
    )
);

-- first_party_writer retains the same read-only visibility it has over legacy activation
-- history. Extend its exact allowlist without changing any mutation or definer authority.
DO $$
DECLARE
    original_definition TEXT;
    updated_definition TEXT;
BEGIN
    SELECT pg_catalog.pg_get_functiondef(
        'public.first_party_mutation_authority_allowed()'::pg_catalog.regprocedure
    ) INTO original_definition;
    updated_definition := pg_catalog.replace(
        original_definition,
        '''activation_required_gate'',''activation_gate_evidence'',''activation_transition''',
        '''activation_required_gate'',''activation_required_predicate'',''activation_gate_evidence'',''activation_transition'',''activation_requirement_observation'',''activation_source_use_terms'''
    );
    IF updated_definition = original_definition THEN
        RAISE EXCEPTION 'first-party activation read allowlist predecessor was not found';
    END IF;
    EXECUTE updated_definition;
END;
$$;

CREATE INDEX activation_requirement_observation_history_idx
    ON public.activation_requirement_observation
    (capability_kind, capability_instance, predicate_kind, event_seq);

CREATE INDEX activation_source_use_terms_history_idx
    ON public.activation_source_use_terms
    (capability_kind, capability_instance, event_seq);

INSERT INTO public.activation_required_predicate
    (capability_kind, declared_mode, predicate_kind)
VALUES
    ('patron_crm', 'capture_only', 'source_configured'),
    ('patron_crm', 'fixture', 'source_configured'),
    ('patron_crm', 'shadow', 'source_configured'),
    ('patron_crm', 'active', 'source_configured'),
    ('patron_crm', 'active', 'source_contract_recorded'),
    ('patron_crm', 'active', 'identity_map_available'),
    ('patron_crm', 'active', 'credential_present'),
    ('patron_crm', 'active', 'schema_version_supported'),
    ('retail_ticketing', 'capture_only', 'source_configured'),
    ('retail_ticketing', 'fixture', 'source_configured'),
    ('retail_ticketing', 'shadow', 'source_configured'),
    ('retail_ticketing', 'active', 'source_configured'),
    ('retail_ticketing', 'active', 'source_contract_recorded'),
    ('retail_ticketing', 'active', 'identity_map_available'),
    ('retail_ticketing', 'active', 'credential_present'),
    ('retail_ticketing', 'active', 'schema_version_supported'),
    ('pms', 'capture_only', 'source_configured'),
    ('pms', 'fixture', 'source_configured'),
    ('pms', 'shadow', 'source_configured'),
    ('pms', 'active', 'source_configured'),
    ('pms', 'active', 'source_contract_recorded'),
    ('pms', 'active', 'identity_map_available'),
    ('pms', 'active', 'credential_present'),
    ('pms', 'active', 'schema_version_supported'),
    ('paid_vendor', 'capture_only', 'source_configured'),
    ('paid_vendor', 'fixture', 'source_configured'),
    ('paid_vendor', 'shadow', 'source_configured'),
    ('paid_vendor', 'active', 'source_configured'),
    ('paid_vendor', 'active', 'source_use_terms_recorded'),
    ('paid_vendor', 'active', 'credential_present'),
    ('access_rfid', 'capture_only', 'source_configured'),
    ('access_rfid', 'fixture', 'source_configured'),
    ('access_rfid', 'shadow', 'source_configured'),
    ('access_rfid', 'active', 'source_configured'),
    ('access_rfid', 'active', 'source_contract_recorded'),
    ('access_rfid', 'active', 'identity_map_available'),
    ('access_rfid', 'active', 'source_use_terms_recorded'),
    ('access_rfid', 'active', 'schema_version_supported'),
    ('watch_feed', 'capture_only', 'source_configured'),
    ('watch_feed', 'fixture', 'source_configured'),
    ('watch_feed', 'shadow', 'source_configured'),
    ('watch_feed', 'active', 'source_configured'),
    ('watch_feed', 'active', 'source_use_terms_recorded'),
    ('watch_feed', 'active', 'credential_present'),
    ('incident_feed', 'capture_only', 'source_configured'),
    ('incident_feed', 'fixture', 'source_configured'),
    ('incident_feed', 'shadow', 'source_configured'),
    ('incident_feed', 'active', 'source_configured'),
    ('incident_feed', 'active', 'source_use_terms_recorded'),
    ('incident_feed', 'active', 'credential_present'),
    ('new_flow_delivery', 'capture_only', 'source_configured'),
    ('new_flow_delivery', 'fixture', 'source_configured'),
    ('new_flow_delivery', 'shadow', 'source_configured'),
    ('new_flow_delivery', 'active', 'recipient_allowed'),
    ('new_flow_delivery', 'active', 'credential_present');

DELETE FROM public.activation_required_gate
WHERE (capability_kind = 'access_rfid' AND gate_kind = 'privacy_basis')
   OR (capability_kind = 'paid_vendor' AND gate_kind = 'commercial_classification');

CREATE OR REPLACE FUNCTION public.graph_copresence_gates_open() RETURNS boolean
    LANGUAGE sql STABLE
    SET search_path TO 'pg_catalog'
    AS $$
    SELECT COALESCE((
        SELECT transition.new_state = 'active'
        FROM public.activation_transition AS transition
        WHERE transition.capability_kind = 'access_rfid'
          AND transition.capability_instance IS NULL
        ORDER BY transition.event_seq DESC LIMIT 1
    ), FALSE)
    AND NOT EXISTS (
        SELECT 1
        FROM public.activation_required_gate AS required
        WHERE required.capability_kind = 'access_rfid'
          AND NOT COALESCE((
              SELECT evidence.satisfied
              FROM public.activation_gate_evidence AS evidence
              WHERE evidence.capability_kind = 'access_rfid'
                AND evidence.capability_instance IS NULL
                AND evidence.gate_kind = required.gate_kind
              ORDER BY evidence.event_seq DESC LIMIT 1
          ), FALSE)
    );
$$;

-- Only latest affirmative legacy facts with an exact predicate counterpart migrate.
-- Source-use terms, permitted use, commercial classification and privacy facts are never inferred.
WITH latest_gate AS (
    SELECT DISTINCT ON (capability_kind, capability_instance, gate_kind) *
    FROM public.activation_gate_evidence
    ORDER BY capability_kind, capability_instance, gate_kind, event_seq DESC
), migrated AS (
    INSERT INTO public.activation_requirement_observation
        (observation_id, event_seq, capability_kind, capability_instance, predicate_kind,
         inspected, satisfied, subject, observed, observed_at, request_fingerprint)
    SELECT
        'activation-requirement-migrated-' || gate.evidence_id,
        nextval('public.activation_event_seq'),
        gate.capability_kind,
        gate.capability_instance,
        CASE gate.gate_kind
            WHEN 'source_contract' THEN 'source_contract_recorded'
            WHEN 'identity_map' THEN 'identity_map_available'
        END::public.requirement_predicate_kind,
        TRUE,
        TRUE,
        'migrated:' || gate.gate_kind::text,
        'migrated from activation_gate_evidence ' || gate.evidence_id,
        gate.recorded_at,
        pg_catalog.encode(pg_catalog.sha256(pg_catalog.convert_to(
            'activation-requirement-migrated:' || gate.evidence_id, 'UTF8'
        )), 'hex')
    FROM latest_gate AS gate
    WHERE gate.satisfied
      AND gate.gate_kind IN ('source_contract', 'identity_map')
      AND EXISTS (
          SELECT 1
          FROM public.activation_required_predicate AS required
          WHERE required.capability_kind = gate.capability_kind
            AND required.predicate_kind = CASE gate.gate_kind
                WHEN 'source_contract' THEN 'source_contract_recorded'
                WHEN 'identity_map' THEN 'identity_map_available'
            END::public.requirement_predicate_kind
      )
    ORDER BY gate.capability_kind, gate.capability_instance, gate.gate_kind
    RETURNING observation_id
)
INSERT INTO public.audit (actor, action, object_kind, object_id)
SELECT 'migration:0014', 'append_requirement_observation',
       'activation_requirement_observation', observation_id
FROM migrated;

CREATE OR REPLACE FUNCTION public.activation_audit_insert() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog'
    AS $_$
DECLARE
    row_json JSONB := pg_catalog.to_jsonb(NEW);
    actor_name TEXT := COALESCE(
        row_json ->> 'actor',
        row_json ->> 'recorded_by',
        NULLIF(pg_catalog.current_setting('mip.actor', TRUE), ''),
        current_user::TEXT
    );
BEGIN
    EXECUTE pg_catalog.format(
        'INSERT INTO %I.audit (actor, action, object_kind, object_id) '
        'VALUES ($1, $2, $3, $4)',
        TG_TABLE_SCHEMA
    ) USING
        actor_name,
        CASE TG_TABLE_NAME
            WHEN 'activation_gate_evidence' THEN 'append_activation_gate_evidence'
            WHEN 'activation_transition' THEN 'append_activation_transition'
            WHEN 'activation_requirement_observation' THEN 'append_requirement_observation'
            ELSE 'append_source_use_terms'
        END,
        TG_TABLE_NAME,
        CASE TG_TABLE_NAME
            WHEN 'activation_gate_evidence' THEN row_json ->> 'evidence_id'
            WHEN 'activation_transition' THEN row_json ->> 'transition_id'
            WHEN 'activation_requirement_observation' THEN row_json ->> 'observation_id'
            ELSE row_json ->> 'terms_id'
        END;
    RETURN NULL;
END;
$_$;

CREATE FUNCTION public.activation_requirement_before_insert() RETURNS trigger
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
        'SELECT EXISTS ('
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

CREATE FUNCTION public.activation_terms_before_insert() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'pg_catalog'
    AS $_$
DECLARE
    authority_allowed BOOLEAN;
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
        'SELECT pg_catalog.to_jsonb(terms) '
        'FROM %I.activation_source_use_terms AS terms '
        'WHERE request_fingerprint = $1',
        TG_TABLE_SCHEMA
    ) INTO existing USING NEW.request_fingerprint;
    IF existing IS NOT NULL THEN
        IF ROW(
            existing ->> 'capability_kind', existing ->> 'capability_instance',
            existing ->> 'terms_ref', existing -> 'permitted_uses',
            existing -> 'prohibited_uses', existing ->> 'commercial_basis',
            existing ->> 'credential_reference', existing ->> 'recorded_by',
            (existing ->> 'recorded_at')::TIMESTAMPTZ
        ) IS DISTINCT FROM ROW(
            NEW.capability_kind::TEXT, NEW.capability_instance, NEW.terms_ref,
            pg_catalog.to_jsonb(NEW.permitted_uses), pg_catalog.to_jsonb(NEW.prohibited_uses),
            NEW.commercial_basis::TEXT, NEW.credential_reference, NEW.recorded_by, NEW.recorded_at
        ) THEN
            RAISE EXCEPTION 'activation request fingerprint conflicts with existing terms'
                USING ERRCODE = 'MI065';
        END IF;
        RETURN NULL;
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
    missing_gate TEXT;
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
        'SELECT new_state::pg_catalog.text FROM %I.activation_transition '
        'WHERE capability_kind = $1 '
        'AND capability_instance IS NOT DISTINCT FROM $2 '
        'ORDER BY event_seq DESC LIMIT 1',
        TG_TABLE_SCHEMA
    ) INTO current_state USING NEW.capability_kind, NEW.capability_instance;
    current_state := COALESCE(current_state, 'disabled');
    IF current_state <> NEW.prior_state::TEXT THEN
        RAISE EXCEPTION 'expected prior activation state %, found %', NEW.prior_state, current_state
            USING ERRCODE = 'MI040';
    END IF;

    IF NEW.new_state = 'active' THEN
        EXECUTE pg_catalog.format(
            'SELECT required.gate_kind::pg_catalog.text '
            'FROM %I.activation_required_gate AS required '
            'WHERE required.capability_kind = $1 '
            'AND NOT COALESCE(('
            'SELECT evidence.satisfied '
            'FROM %I.activation_gate_evidence AS evidence '
            'WHERE evidence.capability_kind = $1 '
            'AND evidence.capability_instance IS NOT DISTINCT FROM $2 '
            'AND evidence.gate_kind = required.gate_kind '
            'ORDER BY evidence.event_seq DESC LIMIT 1'
            '), FALSE) '
            'ORDER BY required.gate_kind::pg_catalog.text LIMIT 1',
            TG_TABLE_SCHEMA,
            TG_TABLE_SCHEMA
        ) INTO missing_gate USING NEW.capability_kind, NEW.capability_instance;
        IF missing_gate IS NOT NULL THEN
            RAISE EXCEPTION 'active transition lacks affirmative latest evidence for gate %',
                missing_gate USING ERRCODE = 'MI041';
        END IF;
    END IF;

    EXECUTE 'SELECT pg_catalog.nextval($1::pg_catalog.regclass)'
        INTO NEW.event_seq
        USING pg_catalog.format('%I.activation_event_seq', TG_TABLE_SCHEMA);
    NEW.recorded_at := pg_catalog.now();
    RETURN NEW;
END;
$_$;

CREATE TRIGGER activation_requirement_before_insert_trg
    BEFORE INSERT ON public.activation_requirement_observation
    FOR EACH ROW EXECUTE FUNCTION public.activation_requirement_before_insert();
CREATE TRIGGER activation_requirement_audit_trg
    AFTER INSERT ON public.activation_requirement_observation
    FOR EACH ROW EXECUTE FUNCTION public.activation_audit_insert();
CREATE TRIGGER activation_requirement_immutable_trg
    BEFORE UPDATE OR DELETE ON public.activation_requirement_observation
    FOR EACH ROW EXECUTE FUNCTION public.activation_history_immutable();

CREATE TRIGGER activation_terms_before_insert_trg
    BEFORE INSERT ON public.activation_source_use_terms
    FOR EACH ROW EXECUTE FUNCTION public.activation_terms_before_insert();
CREATE TRIGGER activation_terms_audit_trg
    AFTER INSERT ON public.activation_source_use_terms
    FOR EACH ROW EXECUTE FUNCTION public.activation_audit_insert();
CREATE TRIGGER activation_terms_immutable_trg
    BEFORE UPDATE OR DELETE ON public.activation_source_use_terms
    FOR EACH ROW EXECUTE FUNCTION public.activation_history_immutable();

REVOKE ALL ON FUNCTION public.activation_requirement_before_insert() FROM PUBLIC;
REVOKE ALL ON FUNCTION public.activation_terms_before_insert() FROM PUBLIC;

GRANT SELECT ON TABLE public.activation_required_predicate TO operator;
GRANT SELECT ON TABLE public.activation_required_predicate TO activation_operator;
GRANT SELECT ON TABLE public.activation_required_predicate TO first_party_writer;

GRANT SELECT ON TABLE public.activation_requirement_observation TO operator;
GRANT SELECT, INSERT ON TABLE public.activation_requirement_observation TO activation_operator;
GRANT SELECT ON TABLE public.activation_requirement_observation TO first_party_writer;

GRANT SELECT ON TABLE public.activation_source_use_terms TO operator;
GRANT SELECT, INSERT ON TABLE public.activation_source_use_terms TO activation_operator;
GRANT SELECT ON TABLE public.activation_source_use_terms TO first_party_writer;
