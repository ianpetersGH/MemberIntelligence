--
-- PostgreSQL database dump
--

-- Roles must exist before pg_dump's object-level ACL statements run. This block is
-- repeatable, refuses to capture an unsafe or unmarked pre-existing role, and creates
-- no membership edges. Grants appear only after every referenced object exists.
DO $baseline_roles$
DECLARE
    managed RECORD;
    existing RECORD;
    existing_comment TEXT;
BEGIN
    FOR managed IN
        SELECT * FROM (VALUES
            ('activation_operator', TRUE,
             'MIP_MANAGED_ROLE:baseline:activation-operator:v1'),
            ('backtest_operator', TRUE,
             'MIP_MANAGED_ROLE:baseline:backtest-operator:v1'),
            ('first_party_writer', TRUE,
             'MIP_MANAGED_ROLE:baseline:first-party-writer:v1'),
            ('graph_operator', TRUE,
             'MIP_MANAGED_ROLE:baseline:graph-operator:v1'),
            ('learning_operator', TRUE,
             'MIP_MANAGED_ROLE:baseline:learning-operator:v1'),
            ('mapping_approver', TRUE,
             'MIP_MANAGED_ROLE:baseline:mapping-approver:v1'),
            ('operational_writer', TRUE,
             'MIP_MANAGED_ROLE:baseline:operational-writer:v1'),
            ('operator', TRUE,
             'MIP_MANAGED_ROLE:baseline:operator:v1'),
            ('phase85_writer', FALSE,
             'MIP_MANAGED_ROLE:baseline:phase85-writer:v1'),
            ('phase88_smtp_writer', TRUE,
             'MIP_MANAGED_ROLE:baseline:phase88-smtp-writer:v1'),
            ('phase88_timing_writer', TRUE,
             'MIP_MANAGED_ROLE:baseline:phase88-timing-writer:v1'),
            ('phase88_watch_writer', TRUE,
             'MIP_MANAGED_ROLE:baseline:phase88-watch-writer:v1'),
            ('render_ro', TRUE,
             'MIP_MANAGED_ROLE:baseline:render-ro:v1'),
            ('research_relationship_writer', TRUE,
             'MIP_MANAGED_ROLE:baseline:research-relationship-writer:v1')
        ) AS roles(role_name, role_inherit, role_comment)
    LOOP
        SELECT rolcanlogin, rolsuper, rolcreatedb, rolcreaterole, rolreplication,
               rolbypassrls, rolinherit
          INTO existing
          FROM pg_catalog.pg_roles
         WHERE rolname = managed.role_name;

        IF NOT FOUND THEN
            EXECUTE pg_catalog.format(
                'CREATE ROLE %I NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE '
                'NOREPLICATION NOBYPASSRLS %s',
                managed.role_name,
                CASE WHEN managed.role_inherit THEN 'INHERIT' ELSE 'NOINHERIT' END
            );
            EXECUTE pg_catalog.format(
                'COMMENT ON ROLE %I IS %L', managed.role_name, managed.role_comment
            );
            CONTINUE;
        END IF;

        IF existing.rolcanlogin OR existing.rolsuper OR existing.rolcreatedb
           OR existing.rolcreaterole OR existing.rolreplication OR existing.rolbypassrls
           OR existing.rolinherit IS DISTINCT FROM managed.role_inherit
           OR EXISTS (
               SELECT 1
                 FROM pg_catalog.pg_auth_members membership
                WHERE membership.member = (
                    SELECT oid FROM pg_catalog.pg_roles
                     WHERE rolname = managed.role_name
                )
           ) THEN
            RAISE EXCEPTION 'unsafe pre-existing managed role: %', managed.role_name;
        END IF;

        SELECT pg_catalog.shobj_description(oid, 'pg_authid')
          INTO existing_comment
          FROM pg_catalog.pg_roles
         WHERE rolname = managed.role_name;
        IF existing_comment IS DISTINCT FROM managed.role_comment THEN
            RAISE EXCEPTION 'unmarked pre-existing managed role: %', managed.role_name;
        END IF;
    END LOOP;
END
$baseline_roles$;

-- Dumped from database version 16.14 (Debian 16.14-1.pgdg13+1)
-- Dumped by pg_dump version 16.14 (Debian 16.14-1.pgdg13+1)

SET statement_timeout = 0;
SET lock_timeout = 0;
SET idle_in_transaction_session_timeout = 0;
SET client_encoding = 'UTF8';
SET standard_conforming_strings = on;
SELECT pg_catalog.set_config('search_path', '', false);
SET check_function_bodies = false;
SET xmloption = content;
SET client_min_messages = warning;
SET row_security = off;

--
-- Name: activation_gate_kind; Type: TYPE; Schema: public; Owner: -
--

CREATE TYPE public.activation_gate_kind AS ENUM (
    'source_contract',
    'identity_map',
    'permitted_use',
    'commercial_classification',
    'data_granularity_retention',
    'privacy_basis',
    'feed_approval',
    'mailbox_ownership'
);


--
-- Name: activation_state; Type: TYPE; Schema: public; Owner: -
--

CREATE TYPE public.activation_state AS ENUM (
    'disabled',
    'capture_only',
    'fixture',
    'shadow',
    'active'
);


--
-- Name: anchor_kind; Type: TYPE; Schema: public; Owner: -
--

CREATE TYPE public.anchor_kind AS ENUM (
    'employer',
    'office_geo',
    'residence_geo',
    'affiliation',
    'name_variant'
);


--
-- Name: backtest_label_class; Type: TYPE; Schema: public; Owner: -
--

CREATE TYPE public.backtest_label_class AS ENUM (
    'post_private_joiner',
    'pitched_and_declined',
    'general_pool'
);


--
-- Name: backtest_label_exclusion_reason; Type: TYPE; Schema: public; Owner: -
--

CREATE TYPE public.backtest_label_exclusion_reason AS ENUM (
    'unknown_label',
    'label_time_missing',
    'label_source_incomplete',
    'label_after_window',
    'subject_unresolvable'
);


--
-- Name: backtest_run_state; Type: TYPE; Schema: public; Owner: -
--

CREATE TYPE public.backtest_run_state AS ENUM (
    'running',
    'complete',
    'failed'
);


--
-- Name: backtest_variant; Type: TYPE; Schema: public; Owner: -
--

CREATE TYPE public.backtest_variant AS ENUM (
    'research_free',
    'research_inclusive'
);


--
-- Name: call_site; Type: TYPE; Schema: public; Owner: -
--

CREATE TYPE public.call_site AS ENUM (
    'R1',
    'R2',
    'R3',
    'R4'
);


--
-- Name: canonical_apply_state; Type: TYPE; Schema: public; Owner: -
--

CREATE TYPE public.canonical_apply_state AS ENUM (
    'running',
    'complete',
    'failed'
);


--
-- Name: canonical_event_kind; Type: TYPE; Schema: public; Owner: -
--

CREATE TYPE public.canonical_event_kind AS ENUM (
    'crm_lead',
    'crm_pipeline',
    'crm_roster',
    'crm_consent',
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


--
-- Name: capability_kind; Type: TYPE; Schema: public; Owner: -
--

CREATE TYPE public.capability_kind AS ENUM (
    'patron_crm',
    'retail_ticketing',
    'pms',
    'paid_vendor',
    'access_rfid',
    'watch_feed',
    'incident_feed',
    'new_flow_delivery'
);


--
-- Name: capture_format; Type: TYPE; Schema: public; Owner: -
--

CREATE TYPE public.capture_format AS ENUM (
    'csv',
    'json',
    'ndjson',
    'encrypted_file_drop'
);


--
-- Name: claim_category; Type: TYPE; Schema: public; Owner: -
--

CREATE TYPE public.claim_category AS ENUM (
    'career',
    'capacity',
    'regional',
    'affiliation',
    'life_stage',
    'family',
    'public_profile',
    'education'
);


--
-- Name: claim_confidence; Type: TYPE; Schema: public; Owner: -
--

CREATE TYPE public.claim_confidence AS ENUM (
    'high',
    'medium',
    'low'
);


--
-- Name: date_status; Type: TYPE; Schema: public; Owner: -
--

CREATE TYPE public.date_status AS ENUM (
    'dated',
    'undated'
);


--
-- Name: detector_decision_state; Type: TYPE; Schema: public; Owner: -
--

CREATE TYPE public.detector_decision_state AS ENUM (
    'eligible',
    'suppressed',
    'held',
    'withdrawn',
    'inert'
);


--
-- Name: detector_kind; Type: TYPE; Schema: public; Owner: -
--

CREATE TYPE public.detector_kind AS ENUM (
    'inbound_lead',
    'tied_passholder',
    'premium_ticket',
    'season_pass',
    'lodging',
    'lapsed_reactivated',
    'succession'
);


--
-- Name: disposition; Type: TYPE; Schema: public; Owner: -
--

CREATE TYPE public.disposition AS ENUM (
    'actioned',
    'dismissed',
    'corrected'
);


--
-- Name: entry_kind; Type: TYPE; Schema: public; Owner: -
--

CREATE TYPE public.entry_kind AS ENUM (
    'inbound_lead',
    'copresence_tie',
    'tied_passholder',
    'premium_ticket',
    'season_pass',
    'territorial',
    'lodging',
    'lapsed_reactivated',
    'manual_seed',
    'succession'
);


--
-- Name: event_kind; Type: TYPE; Schema: public; Owner: -
--

CREATE TYPE public.event_kind AS ENUM (
    'milestone',
    'quiet_prospect',
    'awareness',
    'incident'
);


--
-- Name: evidence_scope; Type: TYPE; Schema: public; Owner: -
--

CREATE TYPE public.evidence_scope AS ENUM (
    'fixture',
    'shadow',
    'production'
);


--
-- Name: fact_half; Type: TYPE; Schema: public; Owner: -
--

CREATE TYPE public.fact_half AS ENUM (
    'inside',
    'outside'
);


--
-- Name: first_party_origin_class; Type: TYPE; Schema: public; Owner: -
--

CREATE TYPE public.first_party_origin_class AS ENUM (
    'synthetic',
    'recorded_fixture',
    'live'
);


--
-- Name: first_party_source_class; Type: TYPE; Schema: public; Owner: -
--

CREATE TYPE public.first_party_source_class AS ENUM (
    'crm',
    'pos',
    'pms',
    'scan'
);


--
-- Name: footprint_verdict; Type: TYPE; Schema: public; Owner: -
--

CREATE TYPE public.footprint_verdict AS ENUM (
    'substantial',
    'thin',
    'none_found',
    'ambiguous'
);


--
-- Name: graph_endpoint_kind; Type: TYPE; Schema: public; Owner: -
--

CREATE TYPE public.graph_endpoint_kind AS ENUM (
    'household',
    'person'
);


--
-- Name: graph_expiry_reason; Type: TYPE; Schema: public; Owner: -
--

CREATE TYPE public.graph_expiry_reason AS ENUM (
    'superseded_by_rebuild',
    'evidence_withdrawn',
    'ttl_elapsed',
    'anchor_moved',
    'employment_superseded',
    'source_record_revoked'
);


--
-- Name: graph_signal_kind; Type: TYPE; Schema: public; Owner: -
--

CREATE TYPE public.graph_signal_kind AS ENUM (
    'neighbor_proximity',
    'shared_employer',
    'household_party',
    'rfid_copresence'
);


--
-- Name: identity_link_batch_state; Type: TYPE; Schema: public; Owner: -
--

CREATE TYPE public.identity_link_batch_state AS ENUM (
    'running',
    'complete',
    'failed'
);


--
-- Name: identity_link_evidence_class; Type: TYPE; Schema: public; Owner: -
--

CREATE TYPE public.identity_link_evidence_class AS ENUM (
    'stable_shared_key',
    'exact_contact',
    'name_change_household',
    'household_reshuffle',
    'seasonal_remint',
    'duplicate_guest',
    'shared_family_contact',
    'same_name_catchment',
    'insufficient'
);


--
-- Name: identity_link_outcome_state; Type: TYPE; Schema: public; Owner: -
--

CREATE TYPE public.identity_link_outcome_state AS ENUM (
    'linked',
    'held',
    'unlinkable'
);


--
-- Name: identity_source_kind; Type: TYPE; Schema: public; Owner: -
--

CREATE TYPE public.identity_source_kind AS ENUM (
    'manual_seed',
    'territorial_deed',
    'parcel',
    'crm',
    'retail'
);


--
-- Name: identity_status; Type: TYPE; Schema: public; Owner: -
--

CREATE TYPE public.identity_status AS ENUM (
    'CONFIRMED',
    'AMBIGUOUS',
    'NOT_FOUND'
);


--
-- Name: learning_candidate_kind; Type: TYPE; Schema: public; Owner: -
--

CREATE TYPE public.learning_candidate_kind AS ENUM (
    'heuristic_weights',
    'archetype',
    'scorecard_blend'
);


--
-- Name: match_state; Type: TYPE; Schema: public; Owner: -
--

CREATE TYPE public.match_state AS ENUM (
    'possible',
    'confirmed',
    'rejected'
);


--
-- Name: merge_decision_method; Type: TYPE; Schema: public; Owner: -
--

CREATE TYPE public.merge_decision_method AS ENUM (
    'exact_source_id',
    'name_municipality',
    'operator'
);


--
-- Name: model_promotion_kind; Type: TYPE; Schema: public; Owner: -
--

CREATE TYPE public.model_promotion_kind AS ENUM (
    'promotion',
    'rollback'
);


--
-- Name: operational_alert_id; Type: TYPE; Schema: public; Owner: -
--

CREATE TYPE public.operational_alert_id AS ENUM (
    'stale_roster',
    'missing_batch',
    'schema_drift',
    'quarantine_spike',
    'unknown_state_rate',
    'completeness_regression',
    'backlog',
    'smtp_acceptance_failure',
    'silent_fastlane',
    'suppression_stale'
);


--
-- Name: operational_alert_severity; Type: TYPE; Schema: public; Owner: -
--

CREATE TYPE public.operational_alert_severity AS ENUM (
    'blocking',
    'degraded',
    'info'
);


--
-- Name: operational_alert_state; Type: TYPE; Schema: public; Owner: -
--

CREATE TYPE public.operational_alert_state AS ENUM (
    'firing',
    'clear',
    'unconfigured'
);


--
-- Name: operational_stage; Type: TYPE; Schema: public; Owner: -
--

CREATE TYPE public.operational_stage AS ENUM (
    'capture',
    'profile',
    'mapping_approval',
    'replay',
    'canonicalize',
    'detect',
    'suppression_refresh'
);


--
-- Name: operational_unit; Type: TYPE; Schema: public; Owner: -
--

CREATE TYPE public.operational_unit AS ENUM (
    'capture',
    'detect',
    'nightly',
    'weekly',
    'fastlane'
);


--
-- Name: outcome_kind; Type: TYPE; Schema: public; Owner: -
--

CREATE TYPE public.outcome_kind AS ENUM (
    'contacted',
    'toured',
    'converted',
    'declined'
);


--
-- Name: person_kind; Type: TYPE; Schema: public; Owner: -
--

CREATE TYPE public.person_kind AS ENUM (
    'member',
    'household_member',
    'prospect',
    'candidate'
);


--
-- Name: person_status; Type: TYPE; Schema: public; Owner: -
--

CREATE TYPE public.person_status AS ENUM (
    'active',
    'lapsed',
    'suppressed'
);


--
-- Name: phase85_attribution_state; Type: TYPE; Schema: public; Owner: -
--

CREATE TYPE public.phase85_attribution_state AS ENUM (
    'attributed',
    'unattributed'
);


--
-- Name: phase85_behavior_class; Type: TYPE; Schema: public; Owner: -
--

CREATE TYPE public.phase85_behavior_class AS ENUM (
    'new_lead',
    'contacted',
    'tour_scheduled',
    'tour_completed',
    'converted',
    'declined',
    'reopened'
);


--
-- Name: phase85_pretour_state; Type: TYPE; Schema: public; Owner: -
--

CREATE TYPE public.phase85_pretour_state AS ENUM (
    'requested',
    'internal_only',
    'held',
    'rendered'
);


--
-- Name: phase85_rate_state; Type: TYPE; Schema: public; Owner: -
--

CREATE TYPE public.phase85_rate_state AS ENUM (
    'surfaced',
    'suppressed',
    'held',
    'failed'
);


--
-- Name: quadrant; Type: TYPE; Schema: public; Owner: -
--

CREATE TYPE public.quadrant AS ENUM (
    'promising_thin',
    'strong',
    'unknown',
    'looked_not_there'
);


--
-- Name: render_kind; Type: TYPE; Schema: public; Owner: -
--

CREATE TYPE public.render_kind AS ENUM (
    'dossier',
    'pretour_dossier',
    'digest',
    'flag',
    'milestone',
    'awareness',
    'alert'
);


--
-- Name: render_status; Type: TYPE; Schema: public; Owner: -
--

CREATE TYPE public.render_status AS ENUM (
    'draft',
    'review_pending',
    'review_passed',
    'delivered',
    'actioned',
    'dismissed'
);


--
-- Name: research_claim_state; Type: TYPE; Schema: public; Owner: -
--

CREATE TYPE public.research_claim_state AS ENUM (
    'CONFIRMED',
    'CONTRADICTED'
);


--
-- Name: resolved_by; Type: TYPE; Schema: public; Owner: -
--

CREATE TYPE public.resolved_by AS ENUM (
    'deterministic',
    'research'
);


--
-- Name: review_state; Type: TYPE; Schema: public; Owner: -
--

CREATE TYPE public.review_state AS ENUM (
    'pending',
    'passed',
    'rejected'
);


--
-- Name: run_kind; Type: TYPE; Schema: public; Owner: -
--

CREATE TYPE public.run_kind AS ENUM (
    'single',
    'panel_member',
    'panel_synthesis'
);


--
-- Name: run_outcome; Type: TYPE; Schema: public; Owner: -
--

CREATE TYPE public.run_outcome AS ENUM (
    'completed',
    'truncated',
    'refused',
    'exhausted',
    'error'
);


--
-- Name: sensitivity; Type: TYPE; Schema: public; Owner: -
--

CREATE TYPE public.sensitivity AS ENUM (
    'none',
    'health',
    'distress',
    'death',
    'dnt'
);


--
-- Name: signal_family; Type: TYPE; Schema: public; Owner: -
--

CREATE TYPE public.signal_family AS ENUM (
    'capacity',
    'engagement',
    'affinity',
    'intent',
    'life_stage'
);


--
-- Name: slot_state; Type: TYPE; Schema: public; Owner: -
--

CREATE TYPE public.slot_state AS ENUM (
    'CONFIRMED',
    'ABSENT',
    'UNKNOWN',
    'CONTRADICTED'
);


--
-- Name: source_kind; Type: TYPE; Schema: public; Owner: -
--

CREATE TYPE public.source_kind AS ENUM (
    'club_export',
    'enrichment',
    'person_research',
    'llm_research',
    'watch',
    'handoff',
    'operator_seed'
);


--
-- Name: source_quarantine_reason; Type: TYPE; Schema: public; Owner: -
--

CREATE TYPE public.source_quarantine_reason AS ENUM (
    'schema_drift',
    'unknown_mapping_version',
    'invalid_time',
    'missing_identity_key',
    'ambiguous_identity',
    'reversal_inconsistency',
    'prohibited_field'
);


--
-- Name: source_replay_state; Type: TYPE; Schema: public; Owner: -
--

CREATE TYPE public.source_replay_state AS ENUM (
    'running',
    'complete',
    'failed'
);


--
-- Name: stage_status; Type: TYPE; Schema: public; Owner: -
--

CREATE TYPE public.stage_status AS ENUM (
    'advanced',
    'cut',
    'deferred',
    'held_budget',
    'error'
);


--
-- Name: suppression_basis; Type: TYPE; Schema: public; Owner: -
--

CREATE TYPE public.suppression_basis AS ENUM (
    'optout',
    'dnc',
    'legal',
    'staff',
    'minor',
    'deceased',
    'member'
);


--
-- Name: task_kind; Type: TYPE; Schema: public; Owner: -
--

CREATE TYPE public.task_kind AS ENUM (
    'light_score',
    'research_r1',
    'research_r2',
    'research_r2_panel',
    'research_r3',
    'research_r4',
    'research_review',
    'dossier_prose',
    'render_review'
);


--
-- Name: tie_kind; Type: TYPE; Schema: public; Owner: -
--

CREATE TYPE public.tie_kind AS ENUM (
    'copresence',
    'neighbor',
    'employer',
    'party'
);


--
-- Name: tier; Type: TYPE; Schema: public; Owner: -
--

CREATE TYPE public.tier AS ENUM (
    'A',
    'B',
    'C',
    'watch'
);


--
-- Name: ttl_class; Type: TYPE; Schema: public; Owner: -
--

CREATE TYPE public.ttl_class AS ENUM (
    'wealth',
    'identity',
    'social',
    'employment',
    'property',
    'behavior',
    'research_standing',
    'research_in_motion'
);


--
-- Name: activation_audit_insert(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.activation_audit_insert() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog'
    AS $_$
DECLARE
    row_json JSONB := pg_catalog.to_jsonb(NEW);
BEGIN
    EXECUTE pg_catalog.format(
        'INSERT INTO %I.audit (actor, action, object_kind, object_id) '
        'VALUES ($1, $2, $3, $4)',
        TG_TABLE_SCHEMA
    ) USING
        NEW.actor,
        CASE TG_TABLE_NAME
            WHEN 'activation_gate_evidence' THEN 'append_activation_gate_evidence'
            ELSE 'append_activation_transition'
        END,
        TG_TABLE_NAME,
        CASE TG_TABLE_NAME
            WHEN 'activation_gate_evidence' THEN row_json ->> 'evidence_id'
            ELSE row_json ->> 'transition_id'
        END;
    RETURN NULL;
END;
$_$;


--
-- Name: activation_authority_allowed(name); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.activation_authority_allowed(activation_schema name DEFAULT 'public'::name) RETURNS boolean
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
                (SELECT oid FROM pg_catalog.pg_roles
                  WHERE rolname = 'activation_operator')
             )
       )
       AND NOT EXISTS (
            SELECT 1
              FROM pg_catalog.pg_namespace AS namespace
             WHERE pg_catalog.left(namespace.nspname, 3) <> 'pg_'
               AND namespace.nspname <> 'information_schema'
               AND (
                    pg_catalog.has_schema_privilege(
                        current_user, namespace.oid, 'CREATE'
                    )
                    OR pg_catalog.has_schema_privilege(
                        session_user, namespace.oid, 'CREATE'
                    )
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
                        'activation_gate_evidence',
                        'activation_transition'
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
                    'activation_gate_evidence',
                    'activation_transition'
               )
               AND (
                    (
                        relation.relname = 'activation_required_gate'
                        AND (
                            pg_catalog.has_table_privilege(
                                current_user, relation.oid, 'INSERT'
                            )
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
      JOIN pg_catalog.pg_database AS database
        ON database.datname = pg_catalog.current_database()
     WHERE role.rolname = current_user;
$$;


--
-- Name: activation_gate_before_insert(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.activation_gate_before_insert() RETURNS trigger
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
            NEW.capability_kind::TEXT || E'\x1f'
                || COALESCE(NEW.capability_instance, ''),
            0
        )
    );
    EXECUTE pg_catalog.format(
        'SELECT pg_catalog.to_jsonb(evidence) '
        'FROM %I.activation_gate_evidence AS evidence '
        'WHERE request_fingerprint = $1',
        TG_TABLE_SCHEMA
    ) INTO existing USING NEW.request_fingerprint;
    IF existing IS NOT NULL THEN
        IF ROW(existing ->> 'capability_kind', existing ->> 'capability_instance',
               existing ->> 'gate_kind', (existing ->> 'satisfied')::BOOLEAN,
               existing ->> 'decision_ref', existing ->> 'evidence_ref',
               existing ->> 'actor')
           IS DISTINCT FROM
           ROW(NEW.capability_kind::TEXT, NEW.capability_instance, NEW.gate_kind::TEXT,
               NEW.satisfied, NEW.decision_ref, NEW.evidence_ref, NEW.actor)
        THEN
            RAISE EXCEPTION 'activation request fingerprint conflicts with existing evidence'
                USING ERRCODE = 'MI043';
        END IF;
        RETURN NULL;
    END IF;
    EXECUTE pg_catalog.format(
        'SELECT EXISTS ('
        'SELECT 1 FROM %I.activation_required_gate '
        'WHERE capability_kind = $1 AND gate_kind = $2)',
        TG_TABLE_SCHEMA
    ) INTO applicable USING NEW.capability_kind, NEW.gate_kind;
    IF NOT applicable THEN
        RAISE EXCEPTION 'gate % does not apply to capability %',
            NEW.gate_kind, NEW.capability_kind USING ERRCODE = 'MI041';
    END IF;
    EXECUTE 'SELECT pg_catalog.nextval($1::pg_catalog.regclass)'
       INTO NEW.event_seq
       USING pg_catalog.format('%I.activation_event_seq', TG_TABLE_SCHEMA);
    NEW.recorded_at := pg_catalog.now();
    RETURN NEW;
END;
$_$;


--
-- Name: activation_history_immutable(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.activation_history_immutable() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'pg_catalog'
    AS $$
BEGIN
    RAISE EXCEPTION '% history is append-only', TG_TABLE_NAME USING ERRCODE = 'MI042';
END;
$$;


--
-- Name: activation_lock(public.capability_kind, text); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.activation_lock(capability public.capability_kind, instance text) RETURNS void
    LANGUAGE sql
    SET search_path TO 'pg_catalog'
    AS $$
    SELECT pg_catalog.pg_advisory_xact_lock(
        pg_catalog.hashtextextended(
            capability::TEXT || E'\x1f' || COALESCE(instance, ''), 0
        )
    );
$$;


--
-- Name: activation_runtime_authority_allowed(name); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.activation_runtime_authority_allowed(activation_schema name DEFAULT 'public'::name) RETURNS boolean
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
    SELECT pg_catalog.pg_has_role(current_user, 'operator', 'MEMBER')
       AND pg_catalog.pg_has_role(session_user, 'operator', 'MEMBER')
       AND NOT pg_catalog.pg_has_role(current_user, 'activation_operator', 'MEMBER')
       AND NOT pg_catalog.pg_has_role(session_user, 'activation_operator', 'MEMBER')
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
                (SELECT oid FROM pg_catalog.pg_roles WHERE rolname = 'operator')
             )
       )
       AND NOT EXISTS (
            SELECT 1
              FROM pg_catalog.pg_namespace AS namespace
             WHERE pg_catalog.left(namespace.nspname, 3) <> 'pg_'
               AND namespace.nspname <> 'information_schema'
               AND (
                    pg_catalog.has_schema_privilege(current_user, namespace.oid, 'CREATE')
                    OR pg_catalog.has_schema_privilege(
                        session_user, namespace.oid, 'CREATE'
                    )
               )
       )
       AND NOT EXISTS (
            SELECT 1
              FROM pg_catalog.pg_class AS relation
              JOIN pg_catalog.pg_namespace AS namespace
                ON namespace.oid = relation.relnamespace
             WHERE namespace.nspname = activation_schema
               AND relation.relname IN (
                    'activation_required_gate',
                    'activation_gate_evidence',
                    'activation_transition'
               )
               AND (
                    pg_catalog.has_table_privilege(current_user, relation.oid, 'INSERT')
                    OR pg_catalog.has_table_privilege(current_user, relation.oid, 'UPDATE')
                    OR pg_catalog.has_table_privilege(current_user, relation.oid, 'DELETE')
                    OR pg_catalog.has_table_privilege(current_user, relation.oid, 'TRUNCATE')
                    OR pg_catalog.has_table_privilege(session_user, relation.oid, 'INSERT')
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
             WHERE namespace.nspname = activation_schema
               AND sequence.relname = 'activation_event_seq'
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
              FROM pg_catalog.pg_class AS relation
              JOIN pg_catalog.pg_namespace AS namespace
                ON namespace.oid = relation.relnamespace
             WHERE relation.relowner IN (role.oid, session_role.oid)
               AND pg_catalog.left(namespace.nspname, 3) <> 'pg_'
               AND namespace.nspname <> 'information_schema'
       )
      FROM pg_catalog.pg_roles AS role
      JOIN pg_catalog.pg_roles AS session_role ON session_role.rolname = session_user
      JOIN pg_catalog.pg_database AS database
        ON database.datname = pg_catalog.current_database()
     WHERE role.rolname = current_user;
$$;


--
-- Name: activation_session_lock(public.capability_kind, text); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.activation_session_lock(capability public.capability_kind, instance text) RETURNS void
    LANGUAGE sql
    SET search_path TO 'pg_catalog'
    AS $$
    SELECT pg_catalog.pg_advisory_lock(
        pg_catalog.hashtextextended(
            capability::TEXT || E'\x1f' || COALESCE(instance, ''), 0
        )
    );
$$;


--
-- Name: activation_session_unlock(public.capability_kind, text); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.activation_session_unlock(capability public.capability_kind, instance text) RETURNS boolean
    LANGUAGE sql
    SET search_path TO 'pg_catalog'
    AS $$
    SELECT pg_catalog.pg_advisory_unlock(
        pg_catalog.hashtextextended(
            capability::TEXT || E'\x1f' || COALESCE(instance, ''), 0
        )
    );
$$;


--
-- Name: activation_transition_before_insert(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.activation_transition_before_insert() RETURNS trigger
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
            NEW.capability_kind::TEXT || E'\x1f'
                || COALESCE(NEW.capability_instance, ''),
            0
        )
    );
    EXECUTE pg_catalog.format(
        'SELECT pg_catalog.to_jsonb(transition) '
        'FROM %I.activation_transition AS transition '
        'WHERE request_fingerprint = $1',
        TG_TABLE_SCHEMA
    ) INTO existing USING NEW.request_fingerprint;
    IF existing IS NOT NULL THEN
        IF ROW(existing ->> 'capability_kind', existing ->> 'capability_instance',
               existing ->> 'prior_state', existing ->> 'new_state',
               existing ->> 'actor', existing ->> 'evidence_ref',
               existing ->> 'config_checksum')
           IS DISTINCT FROM
           ROW(NEW.capability_kind::TEXT, NEW.capability_instance,
               NEW.prior_state::TEXT, NEW.new_state::TEXT, NEW.actor,
               NEW.evidence_ref, NEW.config_checksum)
        THEN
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


--
-- Name: appearance_immutable(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.appearance_immutable() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    RAISE EXCEPTION 'digest appearances are append-only (FR5)' USING ERRCODE = 'MI006';
END;
$$;


--
-- Name: audit_delivery_receipt_write(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.audit_delivery_receipt_write() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    INSERT INTO audit (actor, action, object_kind, object_id)
    VALUES (current_setting('mip.actor', TRUE), TG_OP, 'delivery_receipt', NEW.delivery_key);
    RETURN NEW;
END;
$$;


--
-- Name: audit_entity_route_evidence_write(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.audit_entity_route_evidence_write() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    INSERT INTO audit (actor, action, object_kind, object_id)
    VALUES (current_setting('mip.actor', TRUE), TG_OP, 'entity_route_evidence', NEW.origin_ref);
    RETURN NEW;
END;
$$;


--
-- Name: audit_fastlane_health_write(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.audit_fastlane_health_write() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    INSERT INTO audit (actor, action, object_kind, object_id)
    VALUES (current_setting('mip.actor', TRUE), TG_OP, 'fastlane_health', 'fastlane');
    RETURN NEW;
END;
$$;


--
-- Name: audit_fastlane_processing_write(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.audit_fastlane_processing_write() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    INSERT INTO audit (actor, action, object_kind, object_id)
    VALUES (current_setting('mip.actor', TRUE), TG_OP, 'fastlane_processing', NEW.dedupe_hash);
    RETURN NEW;
END;
$$;


--
-- Name: audit_identity_hold_transition(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.audit_identity_hold_transition() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    INSERT INTO audit (actor, action, object_kind, object_id)
    VALUES (
        mip_actor(),
        'identity_hold:open_to_closed',
        'identity_hold_transition',
        NEW.hold_id || ':open->closed'
    );
    RETURN NULL;
END;
$$;


--
-- Name: audit_identity_repair_write(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.audit_identity_repair_write() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
DECLARE
    row_json JSONB := to_jsonb(NEW);
    object_id TEXT;
BEGIN
    object_id := CASE TG_TABLE_NAME
        WHEN 'source_record_assignment' THEN (row_json ->> 'source_kind') || ':' || (row_json ->> 'upstream_id')
        WHEN 'fact_source_record' THEN row_json ->> 'fact_id'
        WHEN 'identity_fact_assignment' THEN row_json ->> 'fact_id'
        WHEN 'identity_slot_assignment' THEN (row_json ->> 'household_id') || ':' || (row_json ->> 'slot_name')
        WHEN 'research_identity_subject' THEN row_json ->> 'person_id'
        ELSE '(unknown)'
    END;
    INSERT INTO audit (actor, action, object_kind, object_id)
    VALUES (mip_actor(), lower(TG_OP), TG_TABLE_NAME, object_id);
    RETURN NULL;
END;
$$;


--
-- Name: audit_identity_spine_write(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.audit_identity_spine_write() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
DECLARE
    row_json JSONB := to_jsonb(NEW);
    object_id TEXT;
BEGIN
    object_id := CASE TG_TABLE_NAME
        WHEN 'source_record' THEN (row_json ->> 'source_kind') || ':' || (row_json ->> 'upstream_id')
        WHEN 'identity_hold' THEN row_json ->> 'hold_id'
        WHEN 'merge_decision' THEN row_json ->> 'merge_decision_id'
        ELSE '(unknown)'
    END;
    INSERT INTO audit (actor, action, object_kind, object_id)
    VALUES (mip_actor(), lower(TG_OP), TG_TABLE_NAME, object_id);
    RETURN NULL;
END;
$$;


--
-- Name: audit_identity_tombstone_transition(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.audit_identity_tombstone_transition() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    INSERT INTO audit (actor, action, object_kind, object_id)
    VALUES (
        mip_actor(),
        'identity_tombstone:null_to_canonical',
        'identity_tombstone_transition',
        NEW.person_id || ':NULL->' || NEW.identity_tombstone_for
    );
    RETURN NULL;
END;
$$;


--
-- Name: audit_render_gate_proof_write(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.audit_render_gate_proof_write() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    INSERT INTO audit (actor, action, object_kind, object_id)
    VALUES (current_setting('mip.actor', TRUE), TG_OP, 'render_gate_proof', NEW.render_id);
    RETURN NEW;
END;
$$;


--
-- Name: audit_territorial_deed_write(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.audit_territorial_deed_write() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    INSERT INTO audit (actor, action, object_kind, object_id)
    VALUES (mip_actor(), lower(TG_OP), TG_TABLE_NAME, NEW.deed_id);
    RETURN NULL;
END;
$$;


--
-- Name: audit_write(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.audit_write() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'pg_catalog'
    AS $_$
DECLARE row_json JSONB:=to_jsonb(NEW); DECLARE object_id TEXT;
BEGIN
  object_id:=CASE TG_TABLE_NAME
    WHEN 'fact' THEN row_json->>'fact_id'
    WHEN 'person' THEN row_json->>'person_id'
    WHEN 'household' THEN row_json->>'household_id'
    WHEN 'render' THEN row_json->>'render_id'
    WHEN 'research_run' THEN row_json->>'run_id'
    WHEN 'slot' THEN (row_json->>'household_id')||':'||(row_json->>'slot_name')
    ELSE '(unknown)' END;
  EXECUTE pg_catalog.format(
    'INSERT INTO %I.audit(actor,action,object_kind,object_id) '
    'VALUES (%I.mip_actor(),$1,$2,$3)',TG_TABLE_SCHEMA,TG_TABLE_SCHEMA
  ) USING pg_catalog.lower(TG_OP),TG_TABLE_NAME,object_id;
  RETURN NULL;
END;
$_$;


--
-- Name: backtest_checksum(jsonb); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.backtest_checksum(document jsonb) RETURNS text
    LANGUAGE sql IMMUTABLE
    SET search_path TO '$user', 'public'
    AS $$
    SELECT pg_catalog.encode(pg_catalog.sha256(pg_catalog.convert_to(
        source_canonical_json(document),'UTF8')),'hex');
$$;


--
-- Name: backtest_claim_run(jsonb, text); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.backtest_claim_run(document jsonb, requested_token text) RETURNS jsonb
    LANGUAGE plpgsql
    SET search_path TO '$user', 'public'
    AS $_$
DECLARE existing RECORD; fingerprint TEXT; next_receipt JSONB;
BEGIN
  IF NOT backtest_write_allowed() THEN
    RAISE EXCEPTION 'backtest run claim requires backtest write authority' USING ERRCODE='42501';
  END IF;
  IF requested_token !~ '^[0-9a-f]{64}$' OR document->>'claim_token'<>requested_token THEN
    RAISE EXCEPTION 'invalid backtest claim token';
  END IF;
  fingerprint := backtest_checksum(document->'key');
  IF document->>'run_id' <> 'backtest-run-'||fingerprint THEN
    RAISE EXCEPTION 'backtest run identity mismatch';
  END IF;
  SELECT * INTO existing FROM backtest_run WHERE run_fingerprint=fingerprint FOR UPDATE;
  IF FOUND THEN
    IF existing.state='complete' THEN RETURN existing.receipt_json; END IF;
    IF existing.state='running' AND existing.lease_expires_at > pg_catalog.clock_timestamp()
       AND existing.claim_token <> requested_token THEN
      RETURN existing.receipt_json;
    END IF;
    next_receipt := existing.receipt_json;
    next_receipt := pg_catalog.jsonb_set(next_receipt,'{attempt}',
      pg_catalog.to_jsonb((existing.receipt_json->>'attempt')::integer+1));
    next_receipt := pg_catalog.jsonb_set(next_receipt,'{state}','"running"'::jsonb);
    next_receipt := pg_catalog.jsonb_set(next_receipt,'{claim_token}',
      pg_catalog.to_jsonb(requested_token));
    next_receipt := pg_catalog.jsonb_set(next_receipt,'{lease_expires_at}',
      document->'lease_expires_at');
    next_receipt := pg_catalog.jsonb_set(next_receipt,'{completed_at}','null'::jsonb);
    next_receipt := pg_catalog.jsonb_set(next_receipt,'{failure_reason}','""'::jsonb);
    UPDATE backtest_run SET state='running', claim_token=requested_token,
      lease_expires_at=(document->>'lease_expires_at')::timestamptz, receipt_json=next_receipt
     WHERE run_id=existing.run_id;
    RETURN next_receipt;
  END IF;
  INSERT INTO backtest_run(run_id,run_fingerprint,cohort_checksum,snapshot_checksum,
    engine_version,state,claim_token,lease_expires_at,receipt_json)
  VALUES(document->>'run_id',fingerprint,document#>>'{key,cohort_checksum}',
    document#>>'{key,snapshot_checksum}',document#>>'{key,engine_version}','running',
    requested_token,(document->>'lease_expires_at')::timestamptz,document);
  RETURN document;
END $_$;


--
-- Name: backtest_complete_run(text, text, jsonb, integer, integer, integer); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.backtest_complete_run(requested_run text, requested_token text, results jsonb, household_count integer, label_count integer, exclusion_count integer) RETURNS jsonb
    LANGUAGE plpgsql
    SET search_path TO '$user', 'public'
    AS $$
DECLARE run RECORD; result JSONB; stored INTEGER; next_receipt JSONB; requested TEXT[];
BEGIN
  IF NOT backtest_write_allowed() THEN
    RAISE EXCEPTION 'backtest completion requires backtest write authority' USING ERRCODE='42501';
  END IF;
  SELECT * INTO run FROM backtest_run WHERE run_id=requested_run FOR UPDATE;
  IF NOT FOUND OR run.state<>'running' OR run.claim_token<>requested_token
     OR run.lease_expires_at <= pg_catalog.clock_timestamp() THEN
    RAISE EXCEPTION 'backtest completion has no live matching claim';
  END IF;
  SELECT pg_catalog.array_agg(value #>> '{}' ORDER BY value #>> '{}') INTO requested
    FROM pg_catalog.jsonb_array_elements(run.receipt_json#>'{key,variants}');
  FOR result IN SELECT value FROM pg_catalog.jsonb_array_elements(results) LOOP
    IF result->>'run_id' <> requested_run THEN
      RAISE EXCEPTION 'backtest variant result belongs to another run';
    END IF;
    -- Re-entry after a crash resumes the lease; ON CONFLICT DO NOTHING is what keeps the
    -- result rows from being written twice.
    INSERT INTO backtest_variant_result(run_id,variant,content_checksum,result_json)
    VALUES(requested_run,(result->>'variant')::backtest_variant,
      result->>'content_checksum',result)
    ON CONFLICT (run_id,variant) DO NOTHING;
  END LOOP;
  SELECT count(*) INTO stored FROM backtest_variant_result WHERE run_id=requested_run;
  IF stored <> pg_catalog.array_length(requested,1) THEN
    RAISE EXCEPTION 'a completed backtest persists exactly its requested variants';
  END IF;
  next_receipt := run.receipt_json;
  next_receipt := pg_catalog.jsonb_set(next_receipt,'{state}','"complete"'::jsonb);
  next_receipt := pg_catalog.jsonb_set(next_receipt,'{claim_token}','null'::jsonb);
  next_receipt := pg_catalog.jsonb_set(next_receipt,'{lease_expires_at}','null'::jsonb);
  next_receipt := pg_catalog.jsonb_set(next_receipt,'{completed_at}',
    pg_catalog.to_jsonb(pg_catalog.clock_timestamp()));
  next_receipt := pg_catalog.jsonb_set(next_receipt,'{household_count}',
    pg_catalog.to_jsonb(household_count));
  next_receipt := pg_catalog.jsonb_set(next_receipt,'{label_count}',
    pg_catalog.to_jsonb(label_count));
  next_receipt := pg_catalog.jsonb_set(next_receipt,'{exclusion_count}',
    pg_catalog.to_jsonb(exclusion_count));
  next_receipt := pg_catalog.jsonb_set(next_receipt,'{variant_count}',
    pg_catalog.to_jsonb(stored));
  UPDATE backtest_run SET state='complete', claim_token=NULL, lease_expires_at=NULL,
    receipt_json=next_receipt WHERE run_id=requested_run;
  RETURN next_receipt;
END $$;


--
-- Name: backtest_fail_run(text, text, text); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.backtest_fail_run(requested_run text, requested_token text, reason text) RETURNS jsonb
    LANGUAGE plpgsql
    SET search_path TO '$user', 'public'
    AS $$
DECLARE run RECORD; next_receipt JSONB;
BEGIN
  IF NOT backtest_write_allowed() THEN
    RAISE EXCEPTION 'backtest failure requires backtest write authority' USING ERRCODE='42501';
  END IF;
  SELECT * INTO run FROM backtest_run WHERE run_id=requested_run FOR UPDATE;
  IF NOT FOUND OR run.state<>'running' OR run.claim_token<>requested_token THEN
    RAISE EXCEPTION 'backtest failure has no live matching claim';
  END IF;
  next_receipt := run.receipt_json;
  next_receipt := pg_catalog.jsonb_set(next_receipt,'{state}','"failed"'::jsonb);
  next_receipt := pg_catalog.jsonb_set(next_receipt,'{claim_token}','null'::jsonb);
  next_receipt := pg_catalog.jsonb_set(next_receipt,'{lease_expires_at}','null'::jsonb);
  next_receipt := pg_catalog.jsonb_set(next_receipt,'{failure_reason}',
    pg_catalog.to_jsonb(coalesce(pg_catalog.nullif(reason,''),'unspecified')));
  UPDATE backtest_run SET state='failed', claim_token=NULL, lease_expires_at=NULL,
    receipt_json=next_receipt WHERE run_id=requested_run;
  RETURN next_receipt;
END $$;


--
-- Name: backtest_history_immutable(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.backtest_history_immutable() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'pg_catalog'
    AS $$
BEGIN RAISE EXCEPTION 'Phase 8.4 backtest history is append-only' USING ERRCODE='MI051'; END;
$$;


--
-- Name: backtest_run_delete_refused(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.backtest_run_delete_refused() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'pg_catalog'
    AS $$
BEGIN RAISE EXCEPTION 'Phase 8.4 backtest run receipts are never deleted' USING ERRCODE='MI051';
END;
$$;


--
-- Name: backtest_write_allowed(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.backtest_write_allowed() RETURNS boolean
    LANGUAGE sql STABLE
    SET search_path TO 'pg_catalog'
    AS $$
    SELECT pg_catalog.pg_has_role(session_user,'backtest_operator','MEMBER')
        OR EXISTS (
            SELECT 1 FROM pg_catalog.pg_database db
              JOIN pg_catalog.pg_roles owner ON owner.oid=db.datdba
             WHERE db.datname=pg_catalog.current_database()
               AND pg_catalog.pg_has_role(session_user,owner.oid,'MEMBER'));
$$;


--
-- Name: candidate_queue_enforce_cooldown(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.candidate_queue_enforce_cooldown() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO '$user', 'public'
    AS $$
DECLARE prior RECORD;
BEGIN
  -- A string prefix is not first-party provenance: a direct SQL caller could otherwise
  -- manufacture the cooldown exception with an arbitrary evidence_ref.  Canonical
  -- admission application writes the immutable history row before its queue row, so use
  -- that bound record (and its household/person payload) as the only derived source.
  NEW.first_party_trigger := COALESCE(NEW.first_party_trigger,FALSE)
      OR EXISTS (
          SELECT 1
            FROM candidate_admission_history admission
           WHERE admission.effect_id=NEW.evidence_ref
             AND admission.state='eligible'
             AND admission.provisional_household_id=NEW.household_id
             AND admission.admission_json->'candidate_event'->>'person'
                   IS NOT DISTINCT FROM NEW.person_id
      );
  IF NEW.cooldown_until IS NULL THEN RETURN NEW; END IF;
  SELECT entry, entry_strength, person_id
    INTO prior
    FROM candidate_queue
   WHERE household_id=NEW.household_id AND cooldown_until>NEW.fired_at
   ORDER BY fired_at DESC,queue_seq DESC LIMIT 1;
  IF FOUND
     AND NEW.first_party_trigger
     AND NEW.person_id IS NOT NULL
     AND NEW.person_id IS DISTINCT FROM prior.person_id
  THEN
    RETURN NEW;
  END IF;
  IF FOUND AND (prior.entry=NEW.entry OR NEW.entry_strength<=prior.entry_strength) THEN
    RETURN NULL;
  END IF;
  RETURN NEW;
END;
$$;


--
-- Name: candidate_queue_profile_owner(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.candidate_queue_profile_owner() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO '$user', 'public'
    AS $$
BEGIN
    IF NEW.triggering_profile_id IS NULL THEN
        RETURN NEW;
    END IF;
    IF NEW.person_id IS NULL OR NOT EXISTS (
        SELECT 1
          FROM person_profile profile
         WHERE profile.profile_id=NEW.triggering_profile_id
           AND profile.household_id=NEW.household_id
           AND profile.person_id=NEW.person_id
    ) THEN
        RAISE EXCEPTION 'entry trigger profile must own its person and household'
            USING ERRCODE='MI283';
    END IF;
    RETURN NEW;
END;
$$;


--
-- Name: canonical_binding_approval_guard(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.canonical_binding_approval_guard() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO '$user', 'public'
    AS $$
BEGIN
    IF (current_setting('mip.first_party_mapping_guard',TRUE) IS NULL
        AND NOT mapping_approval_authority_allowed())
       OR (current_setting('mip.first_party_mapping_guard',TRUE) IS NOT NULL
           AND NOT first_party_mapping_session_allowed()) THEN
        RAISE EXCEPTION 'canonical binding approval requires isolated mapping_approver authority';
    END IF;
    RETURN NEW;
END;
$$;


--
-- Name: evaluation_correction_link_ownership(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.evaluation_correction_link_ownership() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
          FROM research_claim claim
          JOIN research_run research ON research.run_id = claim.run_id
         WHERE claim.claim_id = NEW.claim_id
           AND research.evaluation_run_id = NEW.run_id
    ) THEN
        RAISE EXCEPTION 'correction claim does not belong to evaluation run'
            USING ERRCODE = 'MI031';
    END IF;
    RETURN NEW;
END;
$$;


--
-- Name: evaluation_feedback_append_only(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.evaluation_feedback_append_only() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    RAISE EXCEPTION 'evaluation feedback is append-only' USING ERRCODE = 'MI022';
END;
$$;


--
-- Name: evaluation_feedback_shape(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.evaluation_feedback_shape() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
DECLARE prior evaluation_feedback%ROWTYPE;
BEGIN
    IF NEW.scope = 'comparison' THEN
        IF NEW.comparison_id IS NULL OR NEW.run_id IS NOT NULL
           OR NEW.claim_id IS NOT NULL OR NEW.stage IS NOT NULL THEN
            RAISE EXCEPTION 'comparison feedback requires only a comparison target' USING ERRCODE = 'MI028';
        END IF;
        IF NOT EXISTS (SELECT 1 FROM evaluation_comparison WHERE comparison_id = NEW.comparison_id) THEN
            RAISE EXCEPTION 'feedback comparison target does not exist' USING ERRCODE = 'MI028';
        END IF;
    ELSIF NEW.scope IN ('run','section') THEN
        IF NEW.run_id IS NULL OR NEW.comparison_id IS NOT NULL
           OR NEW.claim_id IS NOT NULL OR NEW.stage IS NOT NULL THEN
            RAISE EXCEPTION '% feedback requires only a run target', NEW.scope USING ERRCODE = 'MI028';
        END IF;
    ELSIF NEW.scope = 'claim' THEN
        IF NEW.run_id IS NULL OR NEW.claim_id IS NULL OR NEW.comparison_id IS NOT NULL
           OR NEW.stage IS NOT NULL THEN
            RAISE EXCEPTION 'claim feedback requires exactly a run and claim target' USING ERRCODE = 'MI028';
        END IF;
        IF NOT EXISTS (
            SELECT 1 FROM research_claim claim
            JOIN research_run research ON research.run_id = claim.run_id
            WHERE claim.claim_id = NEW.claim_id AND research.evaluation_run_id = NEW.run_id
        ) THEN
            RAISE EXCEPTION 'feedback claim target does not belong to the named evaluation run'
                USING ERRCODE = 'MI028';
        END IF;
    ELSIF NEW.scope = 'stage' THEN
        IF NEW.run_id IS NULL OR NEW.stage IS NULL OR NEW.comparison_id IS NOT NULL
           OR NEW.claim_id IS NOT NULL THEN
            RAISE EXCEPTION 'stage feedback requires exactly a run and stage target' USING ERRCODE = 'MI028';
        END IF;
        IF NOT EXISTS (
            SELECT 1 FROM evaluation_stage_event
            WHERE run_id = NEW.run_id AND stage = NEW.stage
        ) THEN
            RAISE EXCEPTION 'feedback stage target does not belong to the named evaluation run'
                USING ERRCODE = 'MI028';
        END IF;
    ELSE
        RAISE EXCEPTION 'unknown feedback scope %', NEW.scope USING ERRCODE = 'MI028';
    END IF;
    IF NEW.supersedes IS NOT NULL THEN
        SELECT * INTO prior FROM evaluation_feedback WHERE feedback_id = NEW.supersedes;
        IF NOT FOUND OR prior.scope <> NEW.scope OR prior.rubric_version <> NEW.rubric_version
           OR prior.run_id IS DISTINCT FROM NEW.run_id
           OR prior.comparison_id IS DISTINCT FROM NEW.comparison_id
           OR prior.claim_id IS DISTINCT FROM NEW.claim_id
           OR prior.stage IS DISTINCT FROM NEW.stage THEN
            RAISE EXCEPTION 'feedback supersession must retain target, scope, and rubric'
                USING ERRCODE = 'MI029';
        END IF;
    END IF;
    RETURN NEW;
END;
$$;


--
-- Name: evaluation_immutable_row(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.evaluation_immutable_row() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    RAISE EXCEPTION '% rows are immutable', TG_TABLE_NAME USING ERRCODE = 'MI030';
END;
$$;


--
-- Name: evaluation_job_candidate_seed_guard(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.evaluation_job_candidate_seed_guard() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'pg_catalog'
    AS $_$
DECLARE seed_effect TEXT; DECLARE found_seed BOOLEAN;
BEGIN
  EXECUTE pg_catalog.format(
    'SELECT seed.candidate_effect_id,TRUE FROM %I.evaluation_run run '
    'JOIN %I.evaluation_seed_revision seed ON seed.revision_id=run.seed_revision_id '
    'WHERE run.run_id=$1',TG_TABLE_SCHEMA,TG_TABLE_SCHEMA
  ) INTO seed_effect,found_seed USING NEW.run_id;
  IF found_seed IS NOT TRUE OR seed_effect IS DISTINCT FROM NEW.candidate_effect_id THEN
    RAISE EXCEPTION
      'evaluation job candidate effect must match its immutable seed binding';
  END IF;
  RETURN NEW;
END;
$_$;


--
-- Name: evaluation_job_legal_transition(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.evaluation_job_legal_transition() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    IF NEW.state = OLD.state THEN RETURN NEW; END IF;
    IF (OLD.state = 'queued' AND NEW.state IN ('leased','cancelled'))
       OR (OLD.state = 'leased' AND NEW.state IN ('running','queued','attention_required','cancelled'))
       OR (OLD.state = 'running' AND NEW.state IN (
           'queued','completed','completed_degraded','parked','held_budget','cancelled',
           'attention_required','failed')) THEN
        RETURN NEW;
    END IF;
    RAISE EXCEPTION 'illegal evaluation job transition % -> %', OLD.state, NEW.state
        USING ERRCODE = 'MI025';
END;
$$;


--
-- Name: evaluation_provider_call_transition(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.evaluation_provider_call_transition() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'provider attempts are immutable audit records' USING ERRCODE = 'MI030';
    END IF;
    IF OLD.outcome <> 'intended' OR NEW.outcome = 'intended'
       OR NEW.call_id <> OLD.call_id OR NEW.run_id <> OLD.run_id
       OR NEW.stage <> OLD.stage OR NEW.attempt <> OLD.attempt
       OR NEW.provider_attempt_ordinal <> OLD.provider_attempt_ordinal
       OR NEW.task <> OLD.task OR NEW.requested_route <> OLD.requested_route
       OR NEW.started_at IS DISTINCT FROM OLD.started_at THEN
        RAISE EXCEPTION 'provider attempts allow only intended to terminal observation'
            USING ERRCODE = 'MI030';
    END IF;
    RETURN NEW;
END;
$$;


--
-- Name: evaluation_quality_metric_membership(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.evaluation_quality_metric_membership() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
DECLARE persisted_ids JSONB;
BEGIN
    SELECT COALESCE(jsonb_agg(run_id ORDER BY run_id), '[]'::jsonb)
      INTO persisted_ids
      FROM evaluation_quality_cohort_membership
     WHERE cohort_id = NEW.cohort_id;
    IF persisted_ids <> (
        SELECT COALESCE(jsonb_agg(value ORDER BY value), '[]'::jsonb)
        FROM jsonb_array_elements_text(NEW.cohort_run_ids) AS value
    ) OR NEW.denominator <> jsonb_array_length(persisted_ids) THEN
        RAISE EXCEPTION 'quality metric denominator must equal its persisted cohort membership'
            USING ERRCODE = 'MI031';
    END IF;
    RETURN NEW;
END;
$$;


--
-- Name: evaluation_run_legal_transition(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.evaluation_run_legal_transition() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    IF NEW.seed_revision_id <> OLD.seed_revision_id OR NEW.mode <> OLD.mode
       OR NEW.snapshot <> OLD.snapshot OR NEW.preflight_fingerprint <> OLD.preflight_fingerprint
       OR NEW.experiment_id IS DISTINCT FROM OLD.experiment_id
       OR NEW.retry_of IS DISTINCT FROM OLD.retry_of
       OR NEW.derived_from IS DISTINCT FROM OLD.derived_from
       OR NEW.derivation IS DISTINCT FROM OLD.derivation THEN
        RAISE EXCEPTION 'evaluation execution identity and lineage are immutable' USING ERRCODE = 'MI023';
    END IF;
    IF NEW.state = OLD.state THEN RETURN NEW; END IF;
    IF (OLD.state = 'created' AND NEW.state IN ('queued','failed'))
       OR (OLD.state = 'queued' AND NEW.state IN ('leased','cancelled'))
       OR (OLD.state = 'leased' AND NEW.state IN ('running','queued','cancelled','attention_required'))
       OR (OLD.state = 'running' AND NEW.state IN (
           'queued','completed','completed_degraded','parked','held_budget','ambiguous',
           'not_found','rejected','cancelled','attention_required','failed'))
       OR (OLD.state IN (
           'completed','completed_degraded','parked','held_budget','ambiguous','not_found',
           'rejected','cancelled','attention_required','failed') AND NEW.state = 'archived') THEN
        RETURN NEW;
    END IF;
    RAISE EXCEPTION 'illegal evaluation run transition % -> %', OLD.state, NEW.state
        USING ERRCODE = 'MI024';
END;
$$;


--
-- Name: evaluation_run_requires_terminal_job_event(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.evaluation_run_requires_terminal_job_event() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    IF NEW.state IN (
        'completed','completed_degraded','parked','held_budget','ambiguous','not_found',
        'rejected','cancelled','attention_required','failed'
    ) AND NOT EXISTS (
        SELECT 1 FROM evaluation_job_event event
        WHERE event.run_id = NEW.run_id
          AND event.state IN (
              'completed','completed_degraded','parked','held_budget','cancelled',
              'attention_required','failed'
          )
    ) THEN
        RAISE EXCEPTION 'terminal evaluation run requires a terminal job event'
            USING ERRCODE = 'MI026';
    END IF;
    RETURN NEW;
END;
$$;


--
-- Name: evaluation_same_subject(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.evaluation_same_subject() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
DECLARE seed_subject TEXT;
DECLARE experiment_subject TEXT;
BEGIN
    IF NEW.experiment_id IS NULL THEN RETURN NEW; END IF;
    SELECT subject_id INTO seed_subject FROM evaluation_seed_revision
        WHERE revision_id = NEW.seed_revision_id;
    SELECT subject_id INTO experiment_subject FROM evaluation_experiment
        WHERE experiment_id = NEW.experiment_id;
    IF seed_subject IS DISTINCT FROM experiment_subject THEN
        RAISE EXCEPTION 'evaluation run seed and experiment must belong to the same subject'
            USING ERRCODE = 'MI027';
    END IF;
    RETURN NEW;
END;
$$;


--
-- Name: evaluation_seed_candidate_admission_guard(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.evaluation_seed_candidate_admission_guard() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'pg_catalog'
    AS $_$
DECLARE allowed BOOLEAN;
BEGIN
  IF NEW.candidate_effect_id IS NULL THEN
    RETURN NEW;
  END IF;
  -- The guarded function acquires the same subject-scoped transaction lock used
  -- by canonical suppression/apply.  The seed insert therefore linearizes with
  -- revocation even when a caller bypasses the repository.
  EXECUTE pg_catalog.format(
    'SELECT %I.first_party_lock_and_validate_admission($1,$2)',TG_TABLE_SCHEMA
  ) INTO allowed USING TG_TABLE_SCHEMA::NAME,NEW.candidate_effect_id;
  IF allowed IS NOT TRUE THEN
    RAISE EXCEPTION 'candidate-bound seed requires a currently spendable admission';
  END IF;
  RETURN NEW;
END;
$_$;


--
-- Name: evaluation_seed_immutable(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.evaluation_seed_immutable() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    RAISE EXCEPTION 'evaluation seed revisions are immutable' USING ERRCODE = 'MI021';
END;
$$;


--
-- Name: evaluation_seed_revision_chain(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.evaluation_seed_revision_chain() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    IF NEW.version = 1 AND NEW.supersedes_seed_revision_id IS NOT NULL THEN
        RAISE EXCEPTION 'first seed revision cannot supersede another revision' USING ERRCODE = 'MI026';
    END IF;
    IF NEW.version > 1 AND NOT EXISTS (
        SELECT 1 FROM evaluation_seed_revision prior
        WHERE prior.revision_id = NEW.supersedes_seed_revision_id
          AND prior.subject_id = NEW.subject_id
          AND prior.version = NEW.version - 1
    ) THEN
        RAISE EXCEPTION 'seed revision must supersede prior revision for same subject' USING ERRCODE = 'MI026';
    END IF;
    RETURN NEW;
END;
$$;


--
-- Name: fact_no_overwrite(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.fact_no_overwrite() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    IF OLD.valid_to IS NOT NULL AND NEW.valid_to IS DISTINCT FROM OLD.valid_to THEN
        RAISE EXCEPTION 'fact % is already superseded; facts accrete, they never overwrite',
            OLD.fact_id USING ERRCODE = 'MI005';
    END IF;
    IF ROW (NEW.person_id, NEW.household_id, NEW.half, NEW.category, NEW.sensitivity,
            NEW.body, NEW.source_kind, NEW.source_url, NEW.source_ref, NEW.confidence,
            NEW.source_date, NEW.date_status, NEW.valid_from, NEW.research_run_id,
            NEW.created_by)
       IS DISTINCT FROM
       ROW (OLD.person_id, OLD.household_id, OLD.half, OLD.category, OLD.sensitivity,
            OLD.body, OLD.source_kind, OLD.source_url, OLD.source_ref, OLD.confidence,
            OLD.source_date, OLD.date_status, OLD.valid_from, OLD.research_run_id,
            OLD.created_by)
    THEN
        RAISE EXCEPTION
            'fact % may not be overwritten; append a superseding row instead (Tech §2)',
            OLD.fact_id USING ERRCODE = 'MI005';
    END IF;
    RETURN NEW;
END;
$$;


--
-- Name: fact_normalize_dates(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.fact_normalize_dates() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    IF NEW.source_date IS NOT NULL THEN
        -- UTC explicitly: the source's date is a calendar fact, not a session-local one.
        NEW.valid_from := NEW.source_date::timestamp AT TIME ZONE 'UTC';
    END IF;
    IF NEW.date_status = 'undated' THEN
        NEW.confidence := LEAST(NEW.confidence, 0.50);
    END IF;
    RETURN NEW;
END;
$$;


--
-- Name: fact_reject_dnt(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.fact_reject_dnt() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    IF NEW.sensitivity = 'dnt' THEN
        RAISE EXCEPTION
            'sensitivity=''dnt'' facts are never inserted; the classifier routes them to '
            'raw_hit only'
            USING ERRCODE = 'MI001';
    END IF;
    RETURN NEW;
END;
$$;


--
-- Name: family_relationship_research_guard(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.family_relationship_research_guard() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO '$user', 'public'
    AS $$
BEGIN
    IF NEW.relationship_origin='research' AND NOT research_relationship_write_allowed() THEN
        RAISE EXCEPTION
            'ADR-0020 OP7: a research-derived relationship row requires '
            'research_relationship_writer authority'
            USING ERRCODE='MI062';
    END IF;
    RETURN NEW;
END $$;


--
-- Name: first_party_admission_allowed(name, jsonb); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.first_party_admission_allowed(source_schema name, document jsonb) RETURNS boolean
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
    'AND NOT EXISTS (SELECT 1 FROM %I.first_party_suppression_decision x '
    ' JOIN %I.canonical_event_revision xr ON xr.revision_id=x.revision_id '
    ' WHERE x.subject_node_id=s.subject_node_id AND x.suppressed '
    ' AND NOT EXISTS (SELECT 1 FROM %I.first_party_suppression_decision newer '
    ' JOIN %I.canonical_event_revision nr ON nr.revision_id=newer.revision_id '
    ' WHERE newer.subject_node_id=x.subject_node_id AND newer.basis=x.basis '
    ' AND (nr.effective_at,coalesce(nr.observed_at,nr.effective_at),nr.applied_at,nr.revision_id) '
    '   >(xr.effective_at,coalesce(xr.observed_at,xr.effective_at),xr.applied_at,xr.revision_id))) '
    'AND NOT EXISTS (SELECT 1 FROM %I.first_party_slot_projection slot '
    ' JOIN %I.canonical_event_revision cr ON cr.revision_id=slot.supporting_revision_id '
    ' WHERE slot.subject_node_id=s.subject_node_id AND ('
    ' (slot.slot_name=''crm_roster'' AND (cr.canonical_body->>''age_eligibility''=''unknown'' '
    '   OR cr.canonical_body->>''life_status''=''unknown'')) '
    ' OR (slot.slot_name=''crm_consent'' AND (cr.canonical_body->>''profiling_permission'' IN (''unknown'',''prohibited'') '
    '   OR cr.canonical_body->>''contact_permission'' IN (''unknown'',''prohibited''))) '
    ' OR (slot.slot_name=''pos_customer'' AND cr.canonical_body->>''age_eligibility'' IN (''unknown'',''minor'')))) '
    'AND NOT EXISTS (SELECT 1 FROM %I.detector_decision_dependency dep '
    ' JOIN %I.canonical_event_revision used ON used.revision_id=dep.revision_id '
    ' JOIN %I.canonical_event_revision newerrev ON newerrev.event_id=used.event_id '
    ' WHERE dep.decision_id=d.decision_id '
    ' AND (newerrev.effective_at,coalesce(newerrev.observed_at,newerrev.effective_at),newerrev.applied_at,newerrev.revision_id) '
    '   >(used.effective_at,coalesce(used.observed_at,used.effective_at),used.applied_at,used.revision_id)) '
    'AND NOT EXISTS (SELECT 1 FROM %I.suppression legacy WHERE legacy.person_key IN '
    ' (s.provisional_person_id,s.source_subject_key) OR legacy.person_key IN '
    ' (SELECT person_id::TEXT FROM %I.person WHERE household_id::TEXT=a.product_household_id)) '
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
    source_schema,source_schema,source_schema,source_schema,source_schema,
    source_schema,source_schema,source_schema,source_schema,source_schema
  ) INTO allowed USING document;
  RETURN coalesce(allowed,FALSE);
END;
$_$;


--
-- Name: first_party_append_decisions(name, jsonb); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.first_party_append_decisions(source_schema name, decisions jsonb) RETURNS bigint
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog'
    AS $_$
DECLARE row JSONB; DECLARE inserted BIGINT := 0; DECLARE changed BIGINT; DECLARE stored JSONB;
BEGIN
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
    GET DIAGNOSTICS changed=ROW_COUNT; inserted:=inserted+changed;
    EXECUTE format('SELECT decision_json FROM %I.detector_decision WHERE decision_id=$1',source_schema)
      INTO stored USING row->>'decision_id';
    IF stored IS DISTINCT FROM row THEN RAISE EXCEPTION 'detector decision ID collision'; END IF;
    EXECUTE format('INSERT INTO %I.detector_decision_dependency(decision_id,revision_id) '
      'SELECT $1->>''decision_id'',value#>>''{}'' FROM jsonb_array_elements($1->''reason_inputs''->''revision_ids'') '
      'ON CONFLICT DO NOTHING',source_schema) USING row;
  END LOOP;
  RETURN inserted;
END;
$_$;


--
-- Name: first_party_apply_admissions(name, jsonb); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.first_party_apply_admissions(source_schema name, admissions jsonb) RETURNS bigint
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog'
    AS $_$
DECLARE row JSONB; DECLARE inserted BIGINT := 0; DECLARE changed BIGINT; DECLARE stored JSONB;
BEGIN
  FOR row IN SELECT value FROM jsonb_array_elements(admissions) LOOP
    PERFORM pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended(
      'mip:first-party-subject:'||(row->>'subject_node_id'),0));
    IF NOT public.first_party_admission_allowed(source_schema,row) THEN
      RAISE EXCEPTION 'candidate admission lacks live production evidence, eligible decision, or active source';
    END IF;
    EXECUTE format('INSERT INTO %I.candidate_admission_history '
      '(effect_id,decision_id,subject_node_id,provisional_household_id,evidence_scope,origin_class,applied_config_checksum,state,'
      'withdraws_effect_id,admitted_at,withdrawn_at,admission_json) VALUES ($1->>''effect_id'',$1->>''decision_id'','
      '$1->>''subject_node_id'',$1->>''provisional_household_id'',($1->>''evidence_scope'')::%I.evidence_scope,'
      '($1->>''origin_class'')::%I.first_party_origin_class,$1->>''applied_config_checksum'',$1->>''state'',$1->>''withdraws_effect_id'',($1->>''admitted_at'')::TIMESTAMPTZ,'
      '($1->>''withdrawn_at'')::TIMESTAMPTZ,$1) ON CONFLICT (effect_id) DO NOTHING',source_schema,source_schema,source_schema) USING row;
    GET DIAGNOSTICS changed=ROW_COUNT; inserted:=inserted+changed;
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
  RETURN inserted;
END;
$_$;


--
-- Name: first_party_apply_transition_guard(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.first_party_apply_transition_guard() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'pg_catalog'
    AS $$
BEGIN
    IF current_setting('mip.first_party_recovery_guard',TRUE) IS NOT NULL
       AND OLD.state='running' AND NEW.state='running' THEN RETURN NEW; END IF;
    IF current_setting('mip.first_party_completion_guard',TRUE) IS NULL
       OR OLD.state<>'running' OR NEW.state<>'complete' THEN
        RAISE EXCEPTION 'invalid or unguarded canonical apply transition';
    END IF;
    RETURN NEW;
END;
$$;


--
-- Name: first_party_approve_binding(name, jsonb); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.first_party_approve_binding(source_schema name, document jsonb) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog'
    AS $_$
DECLARE stored JSONB;
BEGIN
    IF source_schema<>'public' OR NOT public.first_party_mapping_session_allowed() THEN
        RAISE EXCEPTION 'canonical binding approval requires isolated mapping_approver authority';
    END IF;
    PERFORM pg_catalog.set_config('mip.first_party_mapping_guard',document->>'expected_binding_checksum',TRUE);
    EXECUTE format('INSERT INTO %I.canonical_binding_approval '
      '(approval_id,binding_id,expected_binding_checksum,actor,decision_ref,approved_at) VALUES '
      '($1->>''approval_id'',$1->>''binding_id'',$1->>''expected_binding_checksum'','
      '$1->>''actor'',$1->>''decision_ref'',($1->>''approved_at'')::TIMESTAMPTZ) '
      'ON CONFLICT (binding_id) DO NOTHING',source_schema) USING document;
    EXECUTE format('SELECT jsonb_build_object(''approval_id'',approval_id,''binding_id'',binding_id,'
      '''expected_binding_checksum'',expected_binding_checksum,''actor'',actor,''decision_ref'',decision_ref,'
      '''approved_at'',approved_at) FROM %I.canonical_binding_approval WHERE binding_id=$1',source_schema)
      INTO stored USING document->>'binding_id';
    IF stored->>'expected_binding_checksum' IS DISTINCT FROM document->>'expected_binding_checksum' THEN
      RAISE EXCEPTION 'canonical binding approval is immutable';
    END IF;
    RETURN stored;
END;
$_$;


--
-- Name: first_party_claim_apply(name, jsonb, text); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.first_party_claim_apply(source_schema name, document jsonb, claim_token text) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog'
    AS $_$
DECLARE stored JSONB; DECLARE fingerprint TEXT; DECLARE changed BIGINT;
DECLARE current_state TEXT; DECLARE current_lease TIMESTAMPTZ; DECLARE current_attempt BIGINT;
BEGIN
    IF NOT public.first_party_semantic_writer_allowed(source_schema) THEN
        RAISE EXCEPTION 'canonical apply requires isolated first_party_writer authority'
            USING ERRCODE='42501';
    END IF;
    IF claim_token !~ '^[0-9a-f]{64}$' THEN RAISE EXCEPTION 'invalid canonical apply claim token'; END IF;
    fingerprint := encode(sha256(convert_to(public.source_canonical_json(document->'key'),'UTF8')),'hex');
    EXECUTE format(
      'INSERT INTO %I.canonical_apply '
      '(apply_id,apply_fingerprint,replay_id,binding_id,binding_checksum,canonical_schema_version,'
      'effective_cutoff,origin_class,state,claim_token_hash,attempt,lease_expires_at,event_count,'
      'revision_count,quarantine_count,content_checksum,started_at,completed_at,receipt_json) VALUES '
      '($1->>''apply_id'',$2,$1->''key''->>''replay_id'',$1->''key''->>''binding_id'','
      '$1->''key''->>''binding_checksum'',$1->''key''->>''canonical_schema_version'','
      '($1->''key''->>''effective_cutoff'')::TIMESTAMPTZ,($1->''key''->>''origin_class'')::%I.first_party_origin_class,'
      '''running'',encode(sha256(convert_to($3,''UTF8'')),''hex''),($1->>''attempt'')::BIGINT,'
      '($1->>''lease_expires_at'')::TIMESTAMPTZ,0,0,0,NULL,($1->>''started_at'')::TIMESTAMPTZ,NULL,$1) '
      'ON CONFLICT DO NOTHING',source_schema,source_schema)
      USING document,fingerprint,claim_token;
    GET DIAGNOSTICS changed=ROW_COUNT;
    IF changed=0 THEN
      EXECUTE format('SELECT receipt_json,state::TEXT,lease_expires_at,attempt FROM %I.canonical_apply '
                     'WHERE apply_fingerprint=$1 FOR UPDATE',source_schema)
        INTO stored,current_state,current_lease,current_attempt USING fingerprint;
      IF stored IS NULL THEN RAISE EXCEPTION 'canonical apply ID collision'; END IF;
      IF current_state='running' AND current_lease<=clock_timestamp() THEN
        document := jsonb_set(document,'{attempt}',to_jsonb(current_attempt+1));
        PERFORM set_config('mip.first_party_recovery_guard',claim_token,TRUE);
        EXECUTE format('UPDATE %I.canonical_apply SET attempt=$1,started_at=($2->>''started_at'')::TIMESTAMPTZ,'
          'lease_expires_at=($2->>''lease_expires_at'')::TIMESTAMPTZ,'
          'claim_token_hash=encode(sha256(convert_to($3,''UTF8'')),''hex''),receipt_json=$2 '
          'WHERE apply_fingerprint=$4 AND state=''running'' AND lease_expires_at<=clock_timestamp()',source_schema)
          USING current_attempt+1,document,claim_token,fingerprint;
        GET DIAGNOSTICS changed=ROW_COUNT;
        IF changed=1 THEN RETURN document; END IF;
      END IF;
      RETURN stored;
    END IF;
    RETURN document;
END;
$_$;


--
-- Name: first_party_complete_apply(name, jsonb, text, jsonb, jsonb, jsonb, jsonb, jsonb, jsonb, jsonb, jsonb, jsonb, jsonb, jsonb); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.first_party_complete_apply(source_schema name, receipt jsonb, claim_token text, subjects jsonb, events jsonb, revisions jsonb, links jsonb, quarantines jsonb, assignments jsonb, facts jsonb, slots jsonb, suppressions jsonb, decisions jsonb, admissions jsonb) RETURNS jsonb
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
       OR jsonb_typeof(suppressions)<>'array' OR jsonb_typeof(decisions)<>'array'
       OR jsonb_typeof(admissions)<>'array' THEN RAISE EXCEPTION 'canonical completion children must be arrays'; END IF;
    IF (receipt->>'subject_count')::BIGINT<>jsonb_array_length(subjects)
       OR (receipt->>'event_count')::BIGINT<>jsonb_array_length(events)
       OR (receipt->>'revision_count')::BIGINT<>jsonb_array_length(revisions)
       OR (receipt->>'observation_link_count')::BIGINT<>jsonb_array_length(links)
       OR (receipt->>'quarantine_count')::BIGINT<>jsonb_array_length(quarantines)
       OR (receipt->>'assignment_count')::BIGINT<>jsonb_array_length(assignments)
       OR (receipt->>'fact_count')::BIGINT<>jsonb_array_length(facts)
       OR (receipt->>'slot_count')::BIGINT<>jsonb_array_length(slots)
       OR (receipt->>'suppression_count')::BIGINT<>jsonb_array_length(suppressions)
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
       OR (SELECT count(DISTINCT value->>'suppression_decision_id') FROM jsonb_array_elements(suppressions))<>jsonb_array_length(suppressions)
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
      'suppressions',(SELECT coalesce(jsonb_agg(value->>'suppression_decision_id' ORDER BY value->>'suppression_decision_id'),'[]') FROM jsonb_array_elements(suppressions)),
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
        UNION SELECT value->>'subject_node_id' FROM jsonb_array_elements(suppressions)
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
    FOR row IN SELECT value FROM jsonb_array_elements(suppressions) LOOP
      EXECUTE format('INSERT INTO %I.first_party_suppression_decision '
       '(suppression_decision_id,subject_node_id,revision_id,basis,suppressed,decided_at,decision_json) VALUES '
       '($1->>''suppression_decision_id'',$1->>''subject_node_id'',$1->>''revision_id'',$1->>''basis'','
       '($1->>''suppressed'')::BOOLEAN,($1->>''decided_at'')::TIMESTAMPTZ,$1) '
       'ON CONFLICT (suppression_decision_id) DO NOTHING',source_schema) USING row;
      EXECUTE format('SELECT decision_json FROM %I.first_party_suppression_decision WHERE suppression_decision_id=$1',source_schema)
        INTO stored USING row->>'suppression_decision_id';
      IF stored IS DISTINCT FROM row THEN RAISE EXCEPTION 'suppression decision ID collision'; END IF;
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
      'slot_count=($1->>''slot_count'')::BIGINT,suppression_count=($1->>''suppression_count'')::BIGINT,'
      'decision_count=($1->>''decision_count'')::BIGINT,admission_count=($1->>''admission_count'')::BIGINT,'
      'child_manifest_checksum=$1->>''child_manifest_checksum'','
      'content_checksum=$1->>''content_checksum'',completed_at=($1->>''completed_at'')::TIMESTAMPTZ,'
      'receipt_json=$1,claim_token_hash=NULL WHERE apply_id=$1->>''apply_id'' '
      'AND claim_token_hash=encode(sha256(convert_to($2,''UTF8'')),''hex'') AND state=''running''',source_schema)
      USING receipt,claim_token;
    GET DIAGNOSTICS changed=ROW_COUNT;
    IF changed<>1 THEN RAISE EXCEPTION 'unknown canonical apply claim'; END IF;
    RETURN receipt;
END;
$_$;


--
-- Name: first_party_history_immutable(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.first_party_history_immutable() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog'
    AS $$
BEGIN
    RAISE EXCEPTION 'Phase 8.3 semantic history is append-only';
END;
$$;


--
-- Name: first_party_lock_and_validate_admission(name, text); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.first_party_lock_and_validate_admission(source_schema name, effect text) RETURNS boolean
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog'
    AS $_$
DECLARE subject_id TEXT; DECLARE document JSONB; DECLARE allowed BOOLEAN;
DECLARE expected_owner OID; DECLARE schema_oid OID; DECLARE schema_owner OID;
BEGIN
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
       WHERE relnamespace=schema_oid
         AND relname IN ('candidate_admission_history','candidate_queue')
         AND relkind='r' AND relowner=expected_owner
    )<>2 THEN RETURN FALSE; END IF;
  EXECUTE format(
    'SELECT subject_node_id FROM %I.candidate_admission_history WHERE effect_id=$1',
    source_schema
  ) INTO subject_id USING effect;
  IF subject_id IS NULL THEN RETURN FALSE; END IF;
  -- This is the common linearization point for admission, withdrawal/suppression,
  -- evaluation enqueue, and evaluation lease authorization.
  PERFORM pg_catalog.pg_advisory_xact_lock(
    pg_catalog.hashtextextended('mip:first-party-subject:'||subject_id,0)
  );
  EXECUTE format(
    'SELECT eligible.admission_json FROM %I.candidate_admission_history eligible '
    'JOIN %I.candidate_queue q ON q.evidence_ref=eligible.effect_id '
    'WHERE eligible.effect_id=$1 AND eligible.state=''eligible'' AND q.status=''queued'' '
    'AND NOT EXISTS (SELECT 1 FROM %I.candidate_admission_history withdrawn '
    ' WHERE withdrawn.state=''withdrawn'' AND withdrawn.withdraws_effect_id=eligible.effect_id) '
    'FOR UPDATE OF eligible,q',
    source_schema,source_schema,source_schema
  ) INTO document USING effect;
  IF document IS NULL THEN RETURN FALSE; END IF;
  allowed:=public.first_party_admission_allowed(source_schema,document);
  RETURN coalesce(allowed,FALSE);
END;
$_$;


--
-- Name: first_party_mapping_session_allowed(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.first_party_mapping_session_allowed() RETURNS boolean
    LANGUAGE sql STABLE
    SET search_path TO 'pg_catalog'
    AS $$
    SELECT pg_catalog.pg_has_role(session_user,'mapping_approver','MEMBER')
       AND NOT pg_catalog.pg_has_role(session_user,'operator','MEMBER')
       AND NOT pg_catalog.pg_has_role(session_user,'activation_operator','MEMBER')
       AND NOT role.rolsuper AND NOT role.rolcreatedb AND NOT role.rolcreaterole
       AND NOT role.rolreplication AND NOT role.rolbypassrls
       AND database.datdba<>role.oid
       AND NOT pg_catalog.has_database_privilege(session_user,database.oid,'CREATE')
       AND NOT EXISTS (
            SELECT 1 FROM pg_catalog.pg_namespace n
             WHERE pg_catalog.left(n.nspname,3)<>'pg_' AND n.nspname<>'information_schema'
               AND pg_catalog.has_schema_privilege(session_user,n.oid,'CREATE')
       )
      FROM pg_catalog.pg_roles role
      JOIN pg_catalog.pg_database database ON database.datname=pg_catalog.current_database()
     WHERE role.rolname=session_user;
$$;


--
-- Name: first_party_mutation_authority_allowed(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.first_party_mutation_authority_allowed() RETURNS boolean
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
      'first_party_suppression_decision','detector_policy','detector_decision',
      'detector_decision_dependency','candidate_admission_history','current_candidate_admission',
      'identity_link_record','identity_link_token','identity_link_batch','identity_link_proposal',
      'identity_link_hold','identity_link_resolution','identity_link_record_outcome'
    ]::text[])
  ), allowed_definers(name,args) AS (VALUES
    ('first_party_register_source','source_schema name, document jsonb'),
    ('first_party_propose_binding','source_schema name, document jsonb'),
    ('first_party_claim_apply','source_schema name, document jsonb, claim_token text'),
    ('first_party_persist_configured_policy','source_schema name, document jsonb, reviewed_config jsonb, reviewed_config_canonical text'),
    ('first_party_complete_apply','source_schema name, receipt jsonb, claim_token text, subjects jsonb, events jsonb, revisions jsonb, links jsonb, quarantines jsonb, assignments jsonb, facts jsonb, slots jsonb, suppressions jsonb, decisions jsonb, admissions jsonb'),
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


--
-- Name: first_party_persist_configured_policy(name, jsonb, jsonb, text); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.first_party_persist_configured_policy(source_schema name, document jsonb, reviewed_config jsonb, reviewed_config_canonical text) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog'
    AS $_$
DECLARE stored JSONB; DECLARE config_checksum TEXT;
BEGIN
    IF NOT public.first_party_semantic_writer_allowed(source_schema) THEN
        RAISE EXCEPTION 'detector policy mutation requires isolated first_party_writer authority'
            USING ERRCODE='42501';
    END IF;
    IF reviewed_config_canonical IS NULL
       OR reviewed_config_canonical::JSONB IS DISTINCT FROM reviewed_config THEN
        RAISE EXCEPTION 'reviewed canonical configuration does not match its JSON document';
    END IF;
    -- Activation config identity predates the source-chassis JSONB canonicalizer and
    -- intentionally preserves Python's finite numeric spelling (for example 100.0).
    -- Hash the exact reviewed canonical text while still comparing policy fields
    -- against its independently parsed JSONB representation.
    config_checksum:=pg_catalog.encode(pg_catalog.sha256(pg_catalog.convert_to(
        reviewed_config_canonical,'UTF8')),'hex');
    IF document->>'applied_config_checksum' IS DISTINCT FROM config_checksum
       OR document->>'version' IS DISTINCT FROM reviewed_config#>>'{first_party,policy_version}'
       OR document->'rules' IS DISTINCT FROM reviewed_config#>'{first_party,rules}'
       OR document->'stronger_entry_order' IS DISTINCT FROM
          reviewed_config#>'{first_party,stronger_entry_order}'
       OR (document->>'created_at')::TIMESTAMPTZ IS DISTINCT FROM
          (reviewed_config#>>'{first_party,policy_created_at}')::TIMESTAMPTZ
    THEN
        RAISE EXCEPTION 'detector policy does not match the reviewed full configuration';
    END IF;
    EXECUTE format('INSERT INTO %I.detector_policy(version,policy_checksum,applied_config_checksum,policy_json,created_at) '
      'VALUES ($1->>''version'',$1->>''policy_checksum'',$1->>''applied_config_checksum'',$1,($1->>''created_at'')::TIMESTAMPTZ) '
      'ON CONFLICT (version) DO NOTHING',source_schema) USING document;
    EXECUTE format('SELECT policy_json FROM %I.detector_policy WHERE version=$1',source_schema)
      INTO stored USING document->>'version';
    IF stored IS DISTINCT FROM document THEN RAISE EXCEPTION 'detector policy is immutable'; END IF;
    RETURN stored;
END;
$_$;


--
-- Name: first_party_persist_policy(name, jsonb); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.first_party_persist_policy(source_schema name, document jsonb) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog'
    AS $_$
DECLARE stored JSONB;
BEGIN
    IF session_user<>(SELECT rolname FROM pg_catalog.pg_roles role
        JOIN pg_catalog.pg_database database ON database.datdba=role.oid
        WHERE database.datname=pg_catalog.current_database()) THEN
        RAISE EXCEPTION 'unguarded detector policy persistence is migration-authority only'
            USING ERRCODE='42501';
    END IF;
    EXECUTE format('INSERT INTO %I.detector_policy(version,policy_checksum,applied_config_checksum,policy_json,created_at) '
      'VALUES ($1->>''version'',$1->>''policy_checksum'',$1->>''applied_config_checksum'',$1,($1->>''created_at'')::TIMESTAMPTZ) '
      'ON CONFLICT (version) DO NOTHING',source_schema) USING document;
    EXECUTE format('SELECT policy_json FROM %I.detector_policy WHERE version=$1',source_schema)
      INTO stored USING document->>'version';
    IF stored IS DISTINCT FROM document THEN RAISE EXCEPTION 'detector policy is immutable'; END IF;
    RETURN stored;
END;
$_$;


--
-- Name: first_party_propose_binding(name, jsonb); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.first_party_propose_binding(source_schema name, document jsonb) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog'
    AS $_$
DECLARE stored JSONB;
BEGIN
    IF NOT public.first_party_semantic_writer_allowed(source_schema) THEN
        RAISE EXCEPTION 'canonical source mutation requires isolated first_party_writer authority'
            USING ERRCODE='42501';
    END IF;
    EXECUTE format(
      'INSERT INTO %I.canonical_mapping_binding '
      '(binding_id,source_id,evidence_scope,version,binding_checksum,mapping_id,approved_mapping_checksum,'
      'event_kind,canonical_schema_version,binding_json,proposed_at) VALUES '
      '($1->>''binding_id'',$1->>''source_id'',($1->>''evidence_scope'')::%I.evidence_scope,$1->>''version'','
      '$1->>''binding_checksum'',$1->>''mapping_id'',$1->>''approved_mapping_checksum'','
      '($1->>''event_kind'')::%I.canonical_event_kind,$1->>''canonical_schema_version'',$1,'
      '($1->>''proposed_at'')::TIMESTAMPTZ) ON CONFLICT (binding_id) DO NOTHING',
      source_schema,source_schema,source_schema) USING document;
    EXECUTE format('SELECT binding_json FROM %I.canonical_mapping_binding WHERE binding_id=$1',source_schema)
      INTO stored USING document->>'binding_id';
    IF stored IS DISTINCT FROM document THEN RAISE EXCEPTION 'canonical binding is immutable'; END IF;
    RETURN stored;
END;
$_$;


--
-- Name: first_party_register_source(name, jsonb); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.first_party_register_source(source_schema name, document jsonb) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog'
    AS $_$
DECLARE stored JSONB;
BEGIN
    IF NOT public.first_party_semantic_writer_allowed(source_schema) THEN
        RAISE EXCEPTION 'canonical source mutation requires isolated first_party_writer authority'
            USING ERRCODE='42501';
    END IF;
    EXECUTE format(
        'INSERT INTO %I.first_party_source_registration '
        '(source_id,evidence_scope,origin_class,source_class,capability_kind,capability_instance,'
        'registered_at,registration_json) VALUES ($1->>''source_id'',($1->>''evidence_scope'')::%I.evidence_scope,'
        '($1->>''origin_class'')::%I.first_party_origin_class,($1->>''source_class'')::%I.first_party_source_class,'
        '$1->''capability''->>''kind'',$1->''capability''->>''instance'',($1->>''registered_at'')::TIMESTAMPTZ,$1) '
        'ON CONFLICT (source_id,evidence_scope) DO NOTHING', source_schema,source_schema,source_schema,source_schema
    ) USING document;
    EXECUTE format('SELECT registration_json FROM %I.first_party_source_registration WHERE source_id=$1 AND evidence_scope=($2)::%I.evidence_scope',source_schema,source_schema)
      INTO stored USING document->>'source_id',document->>'evidence_scope';
    IF stored IS DISTINCT FROM document THEN RAISE EXCEPTION 'source registration is immutable'; END IF;
    RETURN stored;
END;
$_$;


--
-- Name: first_party_scope_origin_valid(public.evidence_scope, public.first_party_origin_class); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.first_party_scope_origin_valid(scope public.evidence_scope, origin public.first_party_origin_class) RETURNS boolean
    LANGUAGE sql IMMUTABLE
    SET search_path TO 'pg_catalog'
    AS $$
    SELECT (origin IN ('synthetic','recorded_fixture') AND scope='fixture')
        OR (origin='live' AND scope IN ('shadow','production'));
$$;


--
-- Name: first_party_semantic_checksum(jsonb, text); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.first_party_semantic_checksum(document jsonb, excluded_key text) RETURNS text
    LANGUAGE sql IMMUTABLE
    SET search_path TO '$user', 'public'
    AS $$
    SELECT pg_catalog.encode(pg_catalog.sha256(pg_catalog.convert_to(
        source_canonical_json(document-excluded_key),'UTF8'
    )),'hex');
$$;


--
-- Name: first_party_semantic_writer_allowed(name); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.first_party_semantic_writer_allowed(source_schema name) RETURNS boolean
    LANGUAGE plpgsql STABLE
    SET search_path TO 'pg_catalog'
    AS $$
DECLARE runtime_allowed BOOLEAN := FALSE;
BEGIN
    -- A fresh or upgrade-equivalence replay can install this migration into an
    -- alternate schema before the public copy exists.  Resolve the production
    -- posture function dynamically so function creation itself remains
    -- schema-neutral; the identifier is constant rather than caller-controlled.
    IF source_schema='public'
       AND pg_catalog.to_regprocedure(
            'public.first_party_mutation_authority_allowed()'
       ) IS NOT NULL THEN
        EXECUTE 'SELECT public.first_party_mutation_authority_allowed()'
           INTO runtime_allowed;
    END IF;

    RETURN runtime_allowed OR (
        session_user=(SELECT rolname FROM pg_catalog.pg_roles role
            JOIN pg_catalog.pg_database database ON database.datdba=role.oid
            WHERE database.datname=pg_catalog.current_database())
        AND EXISTS (
            SELECT 1 FROM pg_catalog.pg_namespace namespace
             WHERE namespace.nspname=source_schema
               AND (namespace.nspowner=(SELECT datdba FROM pg_catalog.pg_database
                     WHERE datname=pg_catalog.current_database())
                    OR namespace.nspowner=(SELECT oid FROM pg_catalog.pg_roles
                                           WHERE rolname='pg_database_owner'))
        )
    );
END;
$$;


--
-- Name: graph_address_like(text); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.graph_address_like(value text) RETURNS boolean
    LANGUAGE sql IMMUTABLE
    SET search_path TO 'pg_catalog'
    AS $$
    SELECT value ~* '\y[0-9]+[[:space:]]+[[:alnum:]_]'
        OR value ~* '\y(street|st|road|rd|avenue|ave|lane|ln|drive|dr|boulevard|blvd|court|ct|circle|cir|terrace|ter|place|pl|way|highway|hwy|route|rte|trail|trl|parkway|pkwy)\y'
        OR value ~ '\y[0-9]{5}(-[0-9]{4})?\y'
        OR value ~ '-?[0-9]{1,3}\.[0-9]{3,}';
$$;


--
-- Name: graph_checksum(jsonb); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.graph_checksum(document jsonb) RETURNS text
    LANGUAGE sql IMMUTABLE
    SET search_path TO '$user', 'public'
    AS $$
    SELECT pg_catalog.encode(pg_catalog.sha256(pg_catalog.convert_to(
        source_canonical_json(document),'UTF8')),'hex');
$$;


--
-- Name: graph_commit_rebuild(jsonb, jsonb, public.graph_expiry_reason, jsonb); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.graph_commit_rebuild(receipt jsonb, edges jsonb, expiry public.graph_expiry_reason, projection jsonb) RETURNS jsonb
    LANGUAGE plpgsql
    SET search_path TO '$user', 'public'
    AS $$
DECLARE version TEXT := receipt->>'rebuild_version';
DECLARE retired_at TIMESTAMPTZ := pg_catalog.now();
BEGIN
  IF NOT graph_write_allowed() THEN
    RAISE EXCEPTION 'Phase 8.6 graph writes require graph_operator authority'
      USING ERRCODE='MI056';
  END IF;

  INSERT INTO graph_rebuild_receipt(rebuild_version,engine_version,as_of,edge_count,
      expired_count,copresence_included,copresence_gated,content_checksum,receipt_json)
  VALUES(version,receipt->>'engine_version',(receipt->>'as_of')::timestamptz,
      (receipt->>'edge_count')::int,(receipt->>'expired_count')::int,
      (receipt->>'copresence_included')::boolean,
      (receipt->>'copresence_gated')::boolean,receipt->>'content_checksum',receipt);

  INSERT INTO graph_edge_history(edge_id,signal_kind,scope,edge_json,expired_at,
      expiry_reason,expired_by_rebuild)
  SELECT current_edge.edge_id,current_edge.signal_kind,current_edge.scope,
      current_edge.edge_json,retired_at,expiry,version
    FROM graph_core_edge current_edge
   WHERE NOT EXISTS (
      SELECT 1 FROM jsonb_array_elements(edges) incoming
       WHERE incoming->>'edge_id'=current_edge.edge_id)
   ORDER BY current_edge.edge_id;

  DELETE FROM graph_core_edge;

  INSERT INTO graph_core_edge(edge_id,signal_kind,endpoint_a_kind,endpoint_a_household,
      endpoint_a_person,endpoint_a_is_member,endpoint_b_kind,endpoint_b_household,
      endpoint_b_person,endpoint_b_is_member,evidence_json,strength,as_of,expires_at,
      source_records,rebuild_version,scope,edge_json)
  SELECT incoming->>'edge_id',
      (incoming->>'signal_kind')::graph_signal_kind,
      (incoming->'endpoint_a'->>'endpoint_kind')::graph_endpoint_kind,
      incoming->'endpoint_a'->>'household_id',
      incoming->'endpoint_a'->>'person_id',
      (incoming->'endpoint_a'->>'is_member')::boolean,
      (incoming->'endpoint_b'->>'endpoint_kind')::graph_endpoint_kind,
      incoming->'endpoint_b'->>'household_id',
      incoming->'endpoint_b'->>'person_id',
      (incoming->'endpoint_b'->>'is_member')::boolean,
      incoming->'evidence',
      (incoming->>'strength')::double precision,
      (incoming->>'as_of')::timestamptz,
      (incoming->>'expires_at')::timestamptz,
      incoming->'source_records',
      incoming->>'rebuild_version',
      (incoming->>'scope')::evidence_scope,
      incoming
    FROM jsonb_array_elements(edges) incoming
   ORDER BY incoming->>'edge_id';

  DELETE FROM graph_edge;
  INSERT INTO graph_edge(household_id,member_id,kind,normalized_weight,evidence,built_at,
      evidence_phrase,edge_id)
  SELECT row->>'household_id',row->>'member_id',(row->>'kind')::tie_kind,
      (row->>'normalized_weight')::double precision,row->'evidence',
      (row->>'built_at')::timestamptz,row->>'evidence_phrase',row->>'edge_id'
    FROM jsonb_array_elements(projection) row
   ORDER BY row->>'household_id',row->>'member_id',row->>'kind';

  RETURN receipt;
END $$;


--
-- Name: graph_copresence_gates_open(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.graph_copresence_gates_open() RETURNS boolean
    LANGUAGE sql STABLE
    SET search_path TO '$user', 'public'
    AS $$
    SELECT COALESCE((
        SELECT new_state='active' FROM activation_transition
         WHERE capability_kind='access_rfid' AND capability_instance IS NULL
         ORDER BY event_seq DESC LIMIT 1), FALSE)
      AND NOT EXISTS (
        SELECT 1 FROM unnest(ARRAY[
            'source_contract','identity_map','data_granularity_retention','privacy_basis'
          ]::activation_gate_kind[]) AS required(gate)
         WHERE NOT COALESCE((
            SELECT satisfied FROM activation_gate_evidence
             WHERE capability_kind='access_rfid' AND capability_instance IS NULL
               AND gate_kind=required.gate
             ORDER BY event_seq DESC LIMIT 1), FALSE));
$$;


--
-- Name: graph_copresence_guard(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.graph_copresence_guard() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO '$user', 'public'
    AS $$
BEGIN
  IF NEW.signal_kind='rfid_copresence' AND NEW.scope <> 'fixture'
     AND NOT graph_copresence_gates_open() THEN
    RAISE EXCEPTION
      'Phase 8.6: a production rfid_copresence edge requires the access_rfid capability '
      'active with every gate affirmative (F5.1)'
      USING ERRCODE='MI055';
  END IF;
  RETURN NEW;
END $$;


--
-- Name: graph_evidence_valid(public.graph_signal_kind, jsonb); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.graph_evidence_valid(kind public.graph_signal_kind, evidence jsonb) RETURNS boolean
    LANGUAGE sql IMMUTABLE
    SET search_path TO '$user', 'public'
    AS $_$
    SELECT CASE kind
      WHEN 'neighbor_proximity' THEN
        evidence ? 'band' AND evidence ? 'distance_meters' AND evidence ? 'anchor_refs'
        AND (evidence->>'band') IN ('same_street','within_half_mile','within_two_miles')
        AND (evidence->>'distance_meters')::numeric >= 0
        AND (evidence->>'distance_meters')::numeric % 100 = 0
        AND jsonb_array_length(evidence->'anchor_refs') = 2
        AND NOT EXISTS (
          SELECT 1 FROM jsonb_array_elements_text(evidence->'anchor_refs') ref
           WHERE graph_address_like(ref))
      WHEN 'shared_employer' THEN
        (evidence->>'normalized_employer_hash') ~ '^[0-9a-f]{64}$'
        AND source_text_nonblank(evidence->>'normalization_rule')
        AND jsonb_array_length(evidence->'fact_refs') >= 2
      WHEN 'household_party' THEN
        jsonb_array_length(evidence->'booking_keys') >= 1
        AND jsonb_array_length(evidence->'canonical_event_refs') >= 2
        AND (evidence->>'party_links')::int >= 1
      WHEN 'rfid_copresence' THEN
        (evidence->>'co_scans')::int >= 1
        AND (evidence->>'distinct_days')::int >= 1
        AND jsonb_array_length(evidence->'seasons') >= 1
        AND (evidence->>'lift')::numeric > 1.0
        AND jsonb_array_length(evidence->'scan_refs') >= 1
    END AND (evidence->>'signal_kind') = kind::text;
$_$;


--
-- Name: graph_history_immutable(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.graph_history_immutable() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'pg_catalog'
    AS $$
BEGIN RAISE EXCEPTION 'Phase 8.6 graph history is append-only' USING ERRCODE='MI054'; END;
$$;


--
-- Name: graph_write_allowed(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.graph_write_allowed() RETURNS boolean
    LANGUAGE sql STABLE
    SET search_path TO 'pg_catalog'
    AS $$
    SELECT pg_catalog.pg_has_role(session_user,'graph_operator','MEMBER')
        OR EXISTS (
            SELECT 1 FROM pg_catalog.pg_database db
              JOIN pg_catalog.pg_roles owner ON owner.oid=db.datdba
             WHERE db.datname=pg_catalog.current_database()
               AND pg_catalog.pg_has_role(session_user,owner.oid,'MEMBER'));
$$;


--
-- Name: guard_identity_hold_transition(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.guard_identity_hold_transition() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    IF OLD.status <> 'open' OR NEW.status <> 'closed' THEN
        RAISE EXCEPTION 'identity hold % permits only one open-to-closed transition', OLD.hold_id;
    END IF;
    IF NEW.closed_at IS NULL OR length(btrim(COALESCE(NEW.closed_by, ''))) = 0
       OR length(btrim(COALESCE(NEW.resolution_reason, ''))) = 0 THEN
        RAISE EXCEPTION 'identity hold % closure needs timestamp, operator, and reason', OLD.hold_id;
    END IF;
    IF NEW.hold_id IS DISTINCT FROM OLD.hold_id
       OR NEW.existing_person_id IS DISTINCT FROM OLD.existing_person_id
       OR NEW.incoming_person_id IS DISTINCT FROM OLD.incoming_person_id
       OR NEW.conflicting_fields IS DISTINCT FROM OLD.conflicting_fields
       OR NEW.created_at IS DISTINCT FROM OLD.created_at THEN
        RAISE EXCEPTION 'identity hold % observation is immutable during closure', OLD.hold_id;
    END IF;
    RETURN NEW;
END;
$$;


--
-- Name: guard_identity_tombstone_transition(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.guard_identity_tombstone_transition() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
DECLARE canonical_tombstone TEXT;
BEGIN
    IF OLD.identity_tombstone_for IS NOT DISTINCT FROM NEW.identity_tombstone_for THEN
        RETURN NEW;
    END IF;
    IF OLD.identity_tombstone_for IS NOT NULL THEN
        RAISE EXCEPTION 'identity tombstone for % is immutable', OLD.person_id;
    END IF;
    IF NEW.identity_tombstone_for IS NULL OR NEW.identity_tombstone_for = NEW.person_id THEN
        RAISE EXCEPTION 'identity tombstone must move % from NULL to a distinct canonical person',
            NEW.person_id;
    END IF;
    -- This must conflict with the other side's row UPDATE.  KEY SHARE permits a
    -- concurrent NO KEY UPDATE, which would let inverse raw SQL updates pass together.
    SELECT identity_tombstone_for INTO canonical_tombstone
      FROM person WHERE person_id = NEW.identity_tombstone_for FOR UPDATE;
    IF NOT FOUND OR canonical_tombstone IS NOT NULL THEN
        RAISE EXCEPTION 'identity tombstone target % must be an active canonical person',
            NEW.identity_tombstone_for;
    END IF;
    RETURN NEW;
END;
$$;


--
-- Name: household_projection_append(text, jsonb, text, timestamp with time zone); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.household_projection_append(p_household_id text, p_projection jsonb, p_checksum text, p_computed_at timestamp with time zone) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO '$user', 'public'
    AS $$
DECLARE
    p_version INTEGER;
    actual_people TEXT[];
    projected_people TEXT[];
    expected_checksum TEXT;
    projected_slot JSONB;
    fact_person TEXT;
    fact_household TEXT;
    fact_body JSONB;
    result JSONB;
BEGIN
    IF jsonb_typeof(p_projection) <> 'object' THEN
        RAISE EXCEPTION 'projection receipt must carry an object' USING ERRCODE='MI283';
    END IF;
    IF p_projection->>'household_id' IS DISTINCT FROM p_household_id THEN
        RAISE EXCEPTION 'projection household does not match receipt household' USING ERRCODE='MI283';
    END IF;
    expected_checksum := pg_catalog.encode(pg_catalog.sha256(pg_catalog.convert_to(
        source_canonical_json(p_projection), 'UTF8'
    )), 'hex');
    IF p_checksum IS DISTINCT FROM expected_checksum THEN
        RAISE EXCEPTION 'projection checksum does not match its canonical document'
            USING ERRCODE='MI283';
    END IF;
    IF jsonb_typeof(p_projection->'profiles') <> 'array'
       OR jsonb_array_length(p_projection->'profiles') < 1
       OR jsonb_typeof(p_projection->'projected_slots') <> 'array'
    THEN
        RAISE EXCEPTION 'projection requires profile and projected-slot arrays' USING ERRCODE='MI283';
    END IF;
    PERFORM pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtext(p_household_id));
    SELECT array_agg(person_id ORDER BY person_id) INTO actual_people
      FROM person_profile WHERE household_id=p_household_id;
    IF (SELECT count(*) FROM jsonb_array_elements(p_projection->'profiles'))
       <> (SELECT count(DISTINCT item->>'person_id')
             FROM jsonb_array_elements(p_projection->'profiles') item)
    THEN
        RAISE EXCEPTION 'projection contains duplicate profile contributions' USING ERRCODE='MI283';
    END IF;
    SELECT array_agg(person_id ORDER BY person_id) INTO projected_people
      FROM (
          SELECT item->>'person_id' AS person_id
            FROM jsonb_array_elements(p_projection->'profiles') item
      ) rows;
    IF actual_people IS DISTINCT FROM projected_people THEN
        RAISE EXCEPTION 'projection must account for exactly the household profiles' USING ERRCODE='MI283';
    END IF;
    FOR projected_slot IN
        SELECT item FROM jsonb_array_elements(p_projection->'projected_slots') item
    LOOP
        IF jsonb_typeof(projected_slot) <> 'object'
           OR jsonb_typeof(projected_slot->'slot_name') <> 'string'
           OR jsonb_typeof(projected_slot->'state') <> 'string'
           OR jsonb_typeof(projected_slot->'contributing_person_id') <> 'string'
           OR ((projected_slot ? 'research_contributed')
               AND jsonb_typeof(projected_slot->'research_contributed') <> 'boolean')
        THEN
            RAISE EXCEPTION 'projection slot violates structured invariants' USING ERRCODE='MI283';
        END IF;
        IF NOT EXISTS (
            SELECT 1 FROM person_profile profile
             WHERE profile.household_id=p_household_id
               AND profile.person_id=projected_slot->>'contributing_person_id'
        ) THEN
            RAISE EXCEPTION 'projection slot contributor must be a household profile'
                USING ERRCODE='MI283';
        END IF;
        IF projected_slot->>'contributing_fact_ref' IS NULL THEN
            CONTINUE;
        END IF;
        SELECT person_id, household_id, body
          INTO fact_person, fact_household, fact_body
          FROM fact WHERE fact_id=projected_slot->>'contributing_fact_ref';
        IF NOT FOUND OR fact_household IS DISTINCT FROM p_household_id THEN
            RAISE EXCEPTION 'projection slot fact must belong to the same household'
                USING ERRCODE='MI283';
        END IF;
        IF fact_person IS NOT DISTINCT FROM projected_slot->>'contributing_person_id' THEN
            CONTINUE;
        END IF;
        IF fact_person IS NULL
           AND jsonb_typeof(fact_body->'joint_instrument_person_ids')='array'
           AND (fact_body->'joint_instrument_person_ids') ? (projected_slot->>'contributing_person_id')
        THEN
            CONTINUE;
        END IF;
        RAISE EXCEPTION 'one profile evidence cannot contribute another profile projection slot'
            USING ERRCODE='MI283';
    END LOOP;
    SELECT COALESCE(max(projection_version),0)+1 INTO p_version
      FROM household_projection_receipt WHERE household_id=p_household_id;
    INSERT INTO household_projection_receipt(
        household_id,projection_version,computed_at,checksum,projection_json
    ) VALUES (p_household_id,p_version,p_computed_at,p_checksum,p_projection);
    INSERT INTO household_projection_slot(
        household_id,projection_version,slot_name,state,contributing_person_id,
        contributing_fact_ref,research_contributed
    )
    SELECT p_household_id,p_version,item->>'slot_name',(item->>'state')::slot_state,
           item->>'contributing_person_id',item->>'contributing_fact_ref',
           COALESCE((item->>'research_contributed')::BOOLEAN,FALSE)
      FROM jsonb_array_elements(p_projection->'projected_slots') item;
    SELECT jsonb_build_object(
        'household_id',p_household_id,'projection_version',p_version,
        'computed_at',p_computed_at,'checksum',p_checksum,'projection',p_projection
    ) INTO result;
    RETURN result;
END;
$$;


--
-- Name: household_projection_append_only(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.household_projection_append_only() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO '$user', 'public'
    AS $$
BEGIN
    -- The receipt is immutable in normal operation, while its parent household remains
    -- an ordinary aggregate that may be deleted through its declared FK cascade.  A
    -- cascade runs after the parent is no longer visible, which a direct receipt/slot
    -- delete cannot emulate without deleting that parent.
    IF NOT EXISTS (
        SELECT 1 FROM household WHERE household_id=OLD.household_id
    ) THEN
        RETURN OLD;
    END IF;
    RAISE EXCEPTION 'household projections are append-only receipts' USING ERRCODE='MI283';
END;
$$;


--
-- Name: identity_link_claim_batch(name, jsonb, text); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.identity_link_claim_batch(source_schema name, document jsonb, requested_token text) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog'
    AS $_$
DECLARE existing RECORD; fingerprint TEXT; snapshot TEXT; computed TEXT; next_receipt JSONB;
BEGIN
  IF NOT public.first_party_semantic_writer_allowed(source_schema) THEN
    RAISE EXCEPTION 'identity-link claim requires first-party authority' USING ERRCODE='42501';
  END IF;
  IF requested_token!~'^[0-9a-f]{64}$' OR document->>'claim_token'<>requested_token THEN
    RAISE EXCEPTION 'invalid identity-link claim token';
  END IF;
  fingerprint:=pg_catalog.encode(pg_catalog.sha256(pg_catalog.convert_to(
    public.source_canonical_json(document->'key'),'UTF8')),'hex');
  snapshot:=document#>>'{key,input_snapshot_checksum}';
  SELECT pg_catalog.encode(pg_catalog.sha256(pg_catalog.convert_to(public.source_canonical_json(
           coalesce(pg_catalog.jsonb_agg(content_checksum ORDER BY content_checksum),'[]'::jsonb)
         ),'UTF8')),'hex') INTO computed
    FROM public.identity_link_record
   WHERE source_id IN (document#>>'{key,left_source_id}',document#>>'{key,right_source_id}')
     AND evidence_scope=(document#>>'{key,evidence_scope}')::public.evidence_scope
     AND origin_class=(document#>>'{key,origin_class}')::public.first_party_origin_class
     AND effective_at<=(document#>>'{key,cutoff}')::timestamptz
     AND (record_json->>'observed_at')::timestamptz
         <=(document#>>'{key,cutoff}')::timestamptz;
  IF snapshot<>computed THEN RAISE EXCEPTION 'identity-link input snapshot changed'; END IF;

  SELECT * INTO existing FROM public.identity_link_batch
   WHERE batch_fingerprint=fingerprint FOR UPDATE;
  IF FOUND THEN
    IF existing.state='complete' OR existing.lease_expires_at>pg_catalog.clock_timestamp() THEN
      RETURN existing.receipt_json;
    END IF;
    -- Reclaim only lease ownership. The committed cursor, counts, bounds, start time, and peaks
    -- belong to the durable receipt and must never be replaced by the caller's fresh receipt.
    next_receipt:=existing.receipt_json;
    next_receipt:=pg_catalog.jsonb_set(next_receipt,'{claim_token}',
      pg_catalog.to_jsonb(requested_token));
    next_receipt:=pg_catalog.jsonb_set(next_receipt,'{attempt}',
      pg_catalog.to_jsonb((existing.receipt_json->>'attempt')::integer+1));
    next_receipt:=pg_catalog.jsonb_set(next_receipt,'{lease_expires_at}',
      document->'lease_expires_at');
    UPDATE public.identity_link_batch SET claim_token=requested_token,
      lease_expires_at=(document->>'lease_expires_at')::timestamptz,
      receipt_json=next_receipt WHERE batch_id=existing.batch_id;
    RETURN next_receipt;
  END IF;

  INSERT INTO public.identity_link_batch(batch_id,batch_fingerprint,state,claim_token,
    lease_expires_at,cursor,receipt_json) VALUES(document->>'batch_id',fingerprint,'running',
    requested_token,(document->>'lease_expires_at')::timestamptz,document->>'cursor',document);
  RETURN document;
END $_$;


--
-- Name: identity_link_commit_page(name, text, text, jsonb); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.identity_link_commit_page(source_schema name, requested_batch text, requested_token text, page jsonb) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog'
    AS $$
DECLARE batch RECORD; proposal JSONB; hold JSONB; outcome JSONB;
DECLARE added INTEGER:=0; linked INTEGER:=0; held INTEGER:=0; unlinkable INTEGER:=0;
DECLARE next_receipt JSONB; terminal BOOLEAN;
BEGIN
  IF NOT public.first_party_semantic_writer_allowed(source_schema) THEN
    RAISE EXCEPTION 'identity-link commit requires first-party authority' USING ERRCODE='42501';
  END IF;
  SELECT * INTO batch FROM public.identity_link_batch WHERE batch_id=requested_batch FOR UPDATE;
  IF NOT FOUND OR batch.state<>'running' OR batch.claim_token<>requested_token
     OR batch.lease_expires_at<=pg_catalog.clock_timestamp() THEN
    RAISE EXCEPTION 'identity-link page has no live matching claim';
  END IF;
  IF pg_catalog.jsonb_array_length(page->'outcomes')>(batch.receipt_json->>'page_size')::integer
     OR pg_catalog.jsonb_array_length(page->'proposals')>
       (batch.receipt_json->>'page_size')::integer
       *(batch.receipt_json->>'candidate_limit')::integer THEN
    RAISE EXCEPTION 'identity-link page exceeds its frozen bounds';
  END IF;
  FOR proposal IN SELECT value FROM pg_catalog.jsonb_array_elements(page->'proposals') LOOP
    IF proposal->>'content_checksum'<>pg_catalog.encode(pg_catalog.sha256(pg_catalog.convert_to(
       public.source_canonical_json(proposal-'proposal_id'-'content_checksum'),'UTF8')),'hex')
       OR proposal->>'proposal_id'<>'identity-link-proposal-'||(proposal->>'content_checksum') THEN
      RAISE EXCEPTION 'identity-link proposal checksum mismatch';
    END IF;
    IF proposal->>'state'='linked' AND NOT EXISTS (
      SELECT 1 FROM public.identity_link_token l JOIN public.identity_link_token r
        ON r.kind=l.kind AND r.token_hash=l.token_hash AND r.authority_ref=l.authority_ref
       WHERE l.record_id=proposal->>'left_record_id' AND r.record_id=proposal->>'right_record_id'
         AND l.kind='stable_shared_key' AND l.authoritative AND r.authoritative
         AND proposal#>>'{evidence,evidence_class}'='stable_shared_key'
         AND proposal->>'authority'='stable_shared_key'
         AND (SELECT count(*) FROM public.identity_link_token token
              JOIN public.identity_link_record record USING(record_id)
              WHERE token.kind=l.kind AND token.token_hash=l.token_hash
                AND token.authority_ref=l.authority_ref
                AND record.source_id=batch.receipt_json#>>'{key,left_source_id}'
                AND record.evidence_scope=(batch.receipt_json#>>'{key,evidence_scope}')
                    ::public.evidence_scope
                AND record.origin_class=(batch.receipt_json#>>'{key,origin_class}')
                    ::public.first_party_origin_class
                AND record.effective_at<=(batch.receipt_json#>>'{key,cutoff}')::timestamptz
                AND (record.record_json->>'observed_at')::timestamptz
                    <=(batch.receipt_json#>>'{key,cutoff}')::timestamptz)=1
         AND (SELECT count(*) FROM public.identity_link_token token
              JOIN public.identity_link_record record USING(record_id)
              WHERE token.kind=r.kind AND token.token_hash=r.token_hash
                AND token.authority_ref=r.authority_ref
                AND record.source_id=batch.receipt_json#>>'{key,right_source_id}'
                AND record.evidence_scope=(batch.receipt_json#>>'{key,evidence_scope}')
                    ::public.evidence_scope
                AND record.origin_class=(batch.receipt_json#>>'{key,origin_class}')
                    ::public.first_party_origin_class
                AND record.effective_at<=(batch.receipt_json#>>'{key,cutoff}')::timestamptz
                AND (record.record_json->>'observed_at')::timestamptz
                    <=(batch.receipt_json#>>'{key,cutoff}')::timestamptz)=1
    ) THEN RAISE EXCEPTION 'automatic identity link lacks unique stable-key authority'; END IF;
    INSERT INTO public.identity_link_proposal(proposal_id,batch_id,left_record_id,right_record_id,
      evidence_class,state,authority,content_checksum,proposal_json)
    VALUES(proposal->>'proposal_id',requested_batch,proposal->>'left_record_id',
      proposal->>'right_record_id',
      (proposal#>>'{evidence,evidence_class}')::public.identity_link_evidence_class,
      (proposal->>'state')::public.identity_link_outcome_state,proposal->>'authority',
      proposal->>'content_checksum',proposal) ON CONFLICT DO NOTHING;
  END LOOP;
  FOR hold IN SELECT value FROM pg_catalog.jsonb_array_elements(page->'holds') LOOP
    INSERT INTO public.identity_link_hold(hold_id,proposal_id,evidence_class,class_rank,
      created_at,hold_json)
    VALUES(hold->>'hold_id',hold->>'proposal_id',
      (hold->>'evidence_class')::public.identity_link_evidence_class,
      (hold->>'class_rank')::integer,(hold->>'created_at')::timestamptz,hold)
    ON CONFLICT DO NOTHING;
  END LOOP;
  FOR outcome IN SELECT value FROM pg_catalog.jsonb_array_elements(page->'outcomes') LOOP
    INSERT INTO public.identity_link_record_outcome(batch_id,left_record_id,state,outcome_json)
    VALUES(requested_batch,outcome->>'left_record_id',
      (outcome->>'state')::public.identity_link_outcome_state,outcome) ON CONFLICT DO NOTHING;
    IF FOUND THEN
      added:=added+1;
      IF outcome->>'state'='linked' THEN linked:=linked+1;
      ELSIF outcome->>'state'='held' THEN held:=held+1; ELSE unlinkable:=unlinkable+1; END IF;
    END IF;
  END LOOP;
  terminal:=(page->>'terminal')::boolean;
  next_receipt:=batch.receipt_json;
  next_receipt:=pg_catalog.jsonb_set(next_receipt,'{cursor}',
    coalesce(page->'next_cursor','null'::jsonb));
  next_receipt:=pg_catalog.jsonb_set(next_receipt,'{processed_count}',
    pg_catalog.to_jsonb((next_receipt->>'processed_count')::integer+added));
  next_receipt:=pg_catalog.jsonb_set(next_receipt,'{linked_count}',
    pg_catalog.to_jsonb((next_receipt->>'linked_count')::integer+linked));
  next_receipt:=pg_catalog.jsonb_set(next_receipt,'{held_count}',
    pg_catalog.to_jsonb((next_receipt->>'held_count')::integer+held));
  next_receipt:=pg_catalog.jsonb_set(next_receipt,'{unlinkable_count}',
    pg_catalog.to_jsonb((next_receipt->>'unlinkable_count')::integer+unlinkable));
  next_receipt:=pg_catalog.jsonb_set(next_receipt,'{peak_page_records}',pg_catalog.to_jsonb(
    greatest((next_receipt->>'peak_page_records')::integer,
      pg_catalog.jsonb_array_length(page->'outcomes'))));
  next_receipt:=pg_catalog.jsonb_set(next_receipt,'{peak_candidates_per_record}',
    pg_catalog.to_jsonb(greatest((next_receipt->>'peak_candidates_per_record')::integer,
      (page->>'peak_candidates_per_record')::integer)));
  IF terminal THEN
    next_receipt:=pg_catalog.jsonb_set(next_receipt,'{state}','"complete"'::jsonb);
    next_receipt:=pg_catalog.jsonb_set(next_receipt,'{claim_token}','null'::jsonb);
    next_receipt:=pg_catalog.jsonb_set(next_receipt,'{lease_expires_at}','null'::jsonb);
    next_receipt:=pg_catalog.jsonb_set(next_receipt,'{completed_at}',
      pg_catalog.to_jsonb(pg_catalog.clock_timestamp()));
  END IF;
  UPDATE public.identity_link_batch
     SET state=(CASE WHEN terminal THEN 'complete' ELSE 'running' END)
         ::public.identity_link_batch_state,
         claim_token=CASE WHEN terminal THEN NULL ELSE requested_token END,
         lease_expires_at=CASE WHEN terminal THEN NULL ELSE lease_expires_at END,
         cursor=page->>'next_cursor',receipt_json=next_receipt
   WHERE batch_id=requested_batch;
  RETURN next_receipt;
END $$;


--
-- Name: identity_link_history_immutable(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.identity_link_history_immutable() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'pg_catalog'
    AS $$
BEGIN RAISE EXCEPTION 'Phase 8.15 identity-link history is append-only'; END;
$$;


--
-- Name: identity_link_put_records(name, jsonb); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.identity_link_put_records(source_schema name, documents jsonb) RETURNS integer
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog'
    AS $$
DECLARE document JSONB; inserted INTEGER:=0; existing_checksum TEXT;
BEGIN
  IF NOT public.first_party_semantic_writer_allowed(source_schema) THEN
    RAISE EXCEPTION 'identity-link record mutation requires first-party authority' USING ERRCODE='42501';
  END IF;
  IF pg_catalog.jsonb_typeof(documents)<>'array' OR pg_catalog.jsonb_array_length(documents)>10000 THEN
    RAISE EXCEPTION 'identity-link record batch must be an array of at most 10000';
  END IF;
  FOR document IN SELECT value FROM pg_catalog.jsonb_array_elements(documents) LOOP
    IF document->>'content_checksum'<>public.first_party_semantic_checksum(document-'record_id','content_checksum')
       OR document->>'record_id'<>'identity-link-record-'||(document->>'content_checksum') THEN
      RAISE EXCEPTION 'identity-link record checksum or identity mismatch';
    END IF;
    SELECT content_checksum INTO existing_checksum FROM public.identity_link_record
      WHERE record_id=document->>'record_id';
    IF FOUND THEN
      IF existing_checksum<>document->>'content_checksum' THEN RAISE EXCEPTION 'identity-link record collision'; END IF;
      CONTINUE;
    END IF;
    INSERT INTO public.identity_link_record
      (record_id,source_id,evidence_scope,origin_class,subject_node_id,canonical_revision_id,
       effective_at,content_checksum,record_json)
    VALUES (document->>'record_id',document->>'source_id',
      (document->>'evidence_scope')::public.evidence_scope,
      (document->>'origin_class')::public.first_party_origin_class,
      document->>'subject_node_id',document->>'canonical_revision_id',
      (document->>'effective_at')::timestamptz,document->>'content_checksum',document);
    INSERT INTO public.identity_link_token(record_id,kind,token_hash,authoritative,authority_ref)
      SELECT document->>'record_id',token->>'kind',token->>'token_hash',
             (token->>'authoritative')::boolean,token->>'authority_ref'
        FROM pg_catalog.jsonb_array_elements(document->'tokens') token;
    inserted:=inserted+1;
  END LOOP;
  RETURN inserted;
END $$;


--
-- Name: identity_link_resolve_hold(name, jsonb); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.identity_link_resolve_hold(source_schema name, document jsonb) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog'
    AS $$
DECLARE existing JSONB; expected_decision_id TEXT;
BEGIN
  IF NOT public.first_party_semantic_writer_allowed(source_schema) THEN
    RAISE EXCEPTION 'identity-link resolution requires isolated first-party authority'
      USING ERRCODE='42501';
  END IF;
  expected_decision_id:='identity-link-decision-'||pg_catalog.encode(pg_catalog.sha256(
    pg_catalog.convert_to(public.source_canonical_json(document-'decision_id'),'UTF8')),'hex');
  IF document->>'authority'<>'operator'
     OR document->>'decision' NOT IN ('same_person','different_people')
     OR NOT coalesce(public.source_text_nonblank(document->>'decided_by'),false)
     OR NOT coalesce(public.source_text_nonblank(document->>'reason'),false)
     OR document->>'decision_id'<>expected_decision_id
     OR NOT EXISTS (
       SELECT 1 FROM public.identity_link_hold WHERE hold_id=document->>'hold_id') THEN
    RAISE EXCEPTION 'invalid individual identity-link resolution';
  END IF;
  SELECT resolution_json INTO existing FROM public.identity_link_resolution
    WHERE hold_id=document->>'hold_id';
  IF FOUND THEN
    IF existing<>document THEN
      RAISE EXCEPTION 'identity-link hold already has a different decision';
    END IF;
    RETURN existing;
  END IF;
  INSERT INTO public.identity_link_resolution(decision_id,hold_id,decision,authority,decided_by,
    decided_at,resolution_json) VALUES(document->>'decision_id',document->>'hold_id',
    document->>'decision',document->>'authority',document->>'decided_by',
    (document->>'decided_at')::timestamptz,document);
  RETURN document;
END $$;


--
-- Name: identity_provenance_no_mutation(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.identity_provenance_no_mutation() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    RAISE EXCEPTION '% rows are immutable provenance records', TG_TABLE_NAME USING ERRCODE = 'MI032';
END;
$$;


--
-- Name: identity_repair_disposition_is_web_only(text); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.identity_repair_disposition_is_web_only(p_disposition_ref text) RETURNS boolean
    LANGUAGE sql IMMUTABLE
    SET search_path TO '$user', 'public'
    AS $$
    SELECT p_disposition_ref IS NULL OR pg_catalog.lower(pg_catalog.btrim(p_disposition_ref))
           ~ '^(https?://|www\.|web:|websearch:|search:|research:|serp:)';
$$;


--
-- Name: identity_repair_profile_move(text, text, text, text, text, text, text, text, text, timestamp with time zone, text, timestamp with time zone, timestamp with time zone); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.identity_repair_profile_move(p_repair_kind text, p_superseded_profile_id text, p_successor_profile_id text, p_destination_household_id text, p_person_id text, p_display_name text, p_operator text, p_reason text, p_disposition_ref text, p_repaired_at timestamp with time zone, p_research_posture text, p_last_research_attempt_at timestamp with time zone, p_next_refresh_due_at timestamp with time zone) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO '$user', 'public'
    AS $$
DECLARE
    successor JSONB;
    superseded RECORD;
    existing_successor TEXT;
    instantiated BOOLEAN := FALSE;
BEGIN
    IF p_repair_kind IS NULL OR p_repair_kind NOT IN ('merge', 'split') THEN
        RAISE EXCEPTION 'identity repair move requires a merge or split repair kind'
            USING ERRCODE='MI283';
    END IF;
    IF p_operator IS NULL OR btrim(p_operator) = ''
       OR p_reason IS NULL OR btrim(p_reason) = ''
       OR p_disposition_ref IS NULL OR btrim(p_disposition_ref) = ''
    THEN
        RAISE EXCEPTION 'identity repair move requires a named operator, a reason and a disposition reference'
            USING ERRCODE='MI283';
    END IF;
    -- ADR-0024 §4 / ADR-0023 §2: web research never creates, moves or supersedes a profile.
    IF identity_repair_disposition_is_web_only(p_disposition_ref) THEN
        RAISE EXCEPTION 'identity repair cannot rest on web research alone' USING ERRCODE='MI283';
    END IF;
    IF p_repaired_at IS NULL THEN
        RAISE EXCEPTION 'identity repair move requires a repair timestamp' USING ERRCODE='MI283';
    END IF;
    IF p_successor_profile_id IS NULL OR p_destination_household_id IS NULL
       OR p_person_id IS NULL
    THEN
        RAISE EXCEPTION 'identity repair move requires a successor profile, household and person'
            USING ERRCODE='MI283';
    END IF;
    -- The same key `person_profile_instantiate()` and `household_projection_append()` take,
    -- held for the whole adjudication so the destination's profile set cannot change between
    -- the lookup below and the instantiation.  Advisory locks are re-entrant within a
    -- transaction, so taking it here costs the nested calls nothing.
    PERFORM pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtext(p_destination_household_id));

    -- A successor is never rebound.  If the destination person already holds a profile it
    -- *is* the successor — `person_profile_person_once` makes that the only shape a merge
    -- into an already-profiled member can take, and `0071`'s review is where that was
    -- settled — and the caller must have named it, so a mismatch is a caller bug rather
    -- than something to paper over by instantiating a second profile.
    SELECT profile_id INTO existing_successor
      FROM person_profile
     WHERE household_id = p_destination_household_id AND person_id = p_person_id;
    IF FOUND THEN
        IF existing_successor IS DISTINCT FROM p_successor_profile_id THEN
            RAISE EXCEPTION 'identity repair successor must be the profile the destination person already holds'
                USING ERRCODE='MI283';
        END IF;
        SELECT to_jsonb(profile) INTO successor
          FROM person_profile profile WHERE profile_id = p_successor_profile_id;
    ELSE
        successor := person_profile_instantiate(
            p_successor_profile_id, p_destination_household_id, p_person_id, p_display_name,
            'operator', p_disposition_ref, p_operator, p_repaired_at, FALSE
        );
        instantiated := TRUE;
    END IF;

    -- Cadence is written only for a profile this call created.  A replay must not clobber
    -- research performed between the first attempt and the retry, and an already-live
    -- surviving profile keeps its own clock: ADR-0024 §2's "merge successor inherits the
    -- surviving profile's research clock" is a no-op when the successor *is* that profile.
    IF instantiated AND p_research_posture IS NOT NULL THEN
        PERFORM person_profile_record_posture(
            p_successor_profile_id, p_research_posture, p_last_research_attempt_at,
            p_next_refresh_due_at
        );
        SELECT to_jsonb(profile) INTO successor
          FROM person_profile profile WHERE profile_id = p_successor_profile_id;
    END IF;

    IF p_superseded_profile_id IS NOT NULL THEN
        IF p_repair_kind <> 'merge' THEN
            -- See the header: a split leaves its source person live in the source household
            -- and `person_profile_person_once` forbids replacing their profile, so a split
            -- that superseded anything would freeze a person who did not move.
            RAISE EXCEPTION 'only a merge supersedes a person profile' USING ERRCODE='MI283';
        END IF;
        SELECT * INTO superseded FROM person_profile WHERE profile_id = p_superseded_profile_id;
        IF NOT FOUND THEN
            RAISE EXCEPTION 'unknown superseded person profile' USING ERRCODE='MI283';
        END IF;
        IF superseded.profile_id = p_successor_profile_id THEN
            RAISE EXCEPTION 'a person profile cannot supersede itself' USING ERRCODE='MI283';
        END IF;
        SELECT lineage.successor_profile_id INTO existing_successor
          FROM person_profile_supersession lineage
         WHERE lineage.superseded_profile_id = p_superseded_profile_id;
        IF FOUND THEN
            -- Replay is idempotence, not compensation (ADR-0024 §4).  The retry's operator,
            -- reason and timestamp are *not* compared: a retry after a lost connection
            -- legitimately carries a later `now()`, and `person_profile_supersede()`'s
            -- byte-exact replay branch would refuse it.  What must not differ is the claim
            -- itself — which profile succeeded which.
            IF existing_successor IS DISTINCT FROM p_successor_profile_id THEN
                RAISE EXCEPTION 'a person profile can be superseded only once'
                    USING ERRCODE='MI283';
            END IF;
        ELSE
            PERFORM person_profile_supersede(
                p_superseded_profile_id, p_successor_profile_id, p_repair_kind, p_operator,
                p_reason, p_disposition_ref, p_repaired_at
            );
        END IF;
    END IF;

    RETURN jsonb_build_object(
        'successor', successor,
        'instantiated', instantiated,
        'superseded_profile_id', p_superseded_profile_id
    );
END;
$$;


--
-- Name: identity_slot_assignment_fact_owner(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.identity_slot_assignment_fact_owner() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO '$user', 'public'
    AS $$
DECLARE fact_person TEXT; fact_household TEXT; fact_body JSONB;
BEGIN
    IF NEW.fact_ref IS NULL THEN RETURN NEW; END IF;
    SELECT COALESCE(assignment.person_id, f.person_id),
           COALESCE(assignment.household_id, f.household_id),
           f.body
      INTO fact_person, fact_household, fact_body
      FROM fact AS f
      LEFT JOIN LATERAL (
          SELECT person_id, household_id
            FROM identity_fact_assignment AS source_assignment
           WHERE source_assignment.fact_id = f.fact_id
           ORDER BY source_assignment.assignment_seq DESC LIMIT 1
      ) AS assignment ON TRUE
     WHERE f.fact_id = NEW.fact_ref;
    IF NOT FOUND OR fact_household IS DISTINCT FROM NEW.household_id THEN
        RAISE EXCEPTION 'slot fact must belong to the same household' USING ERRCODE='MI283';
    END IF;
    IF fact_person IS NOT DISTINCT FROM NEW.person_id THEN RETURN NEW; END IF;
    -- Pre-gate household: no profile, therefore no profile boundary.  See note 2 above.
    IF NOT EXISTS (
        SELECT 1 FROM person_profile profile WHERE profile.household_id=NEW.household_id
    ) THEN
        RETURN NEW;
    END IF;
    IF fact_person IS NULL
       AND jsonb_typeof(fact_body->'joint_instrument_person_ids')='array'
       AND (fact_body->'joint_instrument_person_ids') ? NEW.person_id
    THEN
        RETURN NEW;
    END IF;
    RAISE EXCEPTION 'one profile evidence cannot resolve another profile slot' USING ERRCODE='MI283';
END;
$$;


--
-- Name: learning_append_promotion(jsonb, text); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.learning_append_promotion(document jsonb, expected_current text) RETURNS jsonb
    LANGUAGE plpgsql
    SET search_path TO '$user', 'public'
    AS $$
DECLARE latest RECORD; live TEXT; next_sequence INTEGER;
BEGIN
  IF NOT learning_write_allowed() THEN
    RAISE EXCEPTION 'model promotion requires learning write authority' USING ERRCODE='42501';
  END IF;
  SELECT * INTO latest FROM model_promotion_event ORDER BY sequence DESC LIMIT 1 FOR UPDATE;
  IF FOUND THEN
    live := latest.new_version_checksum;
    next_sequence := latest.sequence + 1;
  ELSE
    live := expected_current;
    next_sequence := 1;
    -- With no history the caller's expectation is the only statement of the live version;
    -- the application resolves the shipped heuristic checksum and passes it here.
  END IF;
  IF live <> expected_current THEN
    RAISE EXCEPTION 'the production model version is %, not %', live, expected_current;
  END IF;
  IF document->>'prior_version_checksum' <> live THEN
    RAISE EXCEPTION 'a promotion event''s rollback target must be the live version';
  END IF;
  IF (document->>'sequence')::integer <> next_sequence THEN
    RAISE EXCEPTION 'promotion sequence numbers are dense and ordered';
  END IF;
  IF document->>'kind'='promotion'
     AND NOT EXISTS (SELECT 1 FROM learning_candidate_version
                      WHERE content_checksum=document->>'candidate_ref') THEN
    RAISE EXCEPTION 'promotion requires a persisted candidate';
  END IF;
  IF document->>'kind'='rollback'
     AND NOT EXISTS (SELECT 1 FROM model_promotion_event
                      WHERE event_id=document->>'reverts_event_id') THEN
    RAISE EXCEPTION 'a rollback names a recorded promotion event';
  END IF;
  INSERT INTO model_promotion_event(event_id,sequence,kind,actor,prior_version_checksum,
    new_version_checksum,content_checksum,event_json)
  VALUES(document->>'event_id',(document->>'sequence')::integer,
    (document->>'kind')::model_promotion_kind,document->>'actor',
    document->>'prior_version_checksum',document->>'new_version_checksum',
    document->>'content_checksum',document);
  RETURN document;
END $$;


--
-- Name: learning_checksum(jsonb); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.learning_checksum(document jsonb) RETURNS text
    LANGUAGE sql IMMUTABLE
    SET search_path TO '$user', 'public'
    AS $$
    SELECT pg_catalog.encode(pg_catalog.sha256(pg_catalog.convert_to(
        source_canonical_json(document),'UTF8')),'hex');
$$;


--
-- Name: learning_claim_training_run(jsonb); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.learning_claim_training_run(document jsonb) RETURNS jsonb
    LANGUAGE plpgsql
    SET search_path TO '$user', 'public'
    AS $$
DECLARE held RECORD; next_attempt INTEGER; next_lease JSONB;
BEGIN
  IF NOT learning_write_allowed() THEN
    RAISE EXCEPTION 'training claim requires learning write authority' USING ERRCODE='42501';
  END IF;
  SELECT * INTO held FROM training_lease WHERE spec_ref=document->>'spec_ref' FOR UPDATE;
  IF FOUND THEN
    IF held.expires_at > pg_catalog.clock_timestamp()
       AND held.claim_token <> document->>'claim_token' THEN
      RETURN NULL;
    END IF;
    next_attempt := held.attempt + 1;
    next_lease := pg_catalog.jsonb_set(document,'{attempt}',pg_catalog.to_jsonb(next_attempt));
    UPDATE training_lease SET claim_token=next_lease->>'claim_token', owner=next_lease->>'owner',
      claimed_at=(next_lease->>'claimed_at')::timestamptz,
      expires_at=(next_lease->>'expires_at')::timestamptz, attempt=next_attempt
     WHERE spec_ref=document->>'spec_ref';
    RETURN next_lease;
  END IF;
  next_lease := pg_catalog.jsonb_set(document,'{attempt}','1'::jsonb);
  INSERT INTO training_lease(spec_ref,claim_token,owner,claimed_at,expires_at,attempt)
  VALUES(next_lease->>'spec_ref',next_lease->>'claim_token',next_lease->>'owner',
    (next_lease->>'claimed_at')::timestamptz,(next_lease->>'expires_at')::timestamptz,1);
  RETURN next_lease;
END $$;


--
-- Name: learning_failed_guard_count(jsonb); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.learning_failed_guard_count(guards jsonb) RETURNS integer
    LANGUAGE sql IMMUTABLE
    SET search_path TO 'pg_catalog'
    AS $$
    SELECT pg_catalog.count(*)::integer
      FROM pg_catalog.jsonb_array_elements(guards) guard
     WHERE (guard.value->>'satisfied')::boolean IS FALSE;
$$;


--
-- Name: learning_history_immutable(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.learning_history_immutable() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'pg_catalog'
    AS $$
BEGIN RAISE EXCEPTION 'Phase 8.7 learning history is append-only' USING ERRCODE='MI053'; END;
$$;


--
-- Name: learning_release_training_lease(text, text); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.learning_release_training_lease(requested_spec text, requested_token text) RETURNS void
    LANGUAGE plpgsql
    SET search_path TO '$user', 'public'
    AS $$
DECLARE held RECORD;
BEGIN
  IF NOT learning_write_allowed() THEN
    RAISE EXCEPTION 'training release requires learning write authority' USING ERRCODE='42501';
  END IF;
  SELECT * INTO held FROM training_lease WHERE spec_ref=requested_spec FOR UPDATE;
  IF NOT FOUND OR held.claim_token <> requested_token THEN
    RAISE EXCEPTION 'training completion has no live matching claim';
  END IF;
  DELETE FROM training_lease WHERE spec_ref=requested_spec;
END $$;


--
-- Name: learning_write_allowed(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.learning_write_allowed() RETURNS boolean
    LANGUAGE sql STABLE
    SET search_path TO 'pg_catalog'
    AS $$
    SELECT pg_catalog.pg_has_role(session_user,'learning_operator','MEMBER')
        OR EXISTS (
            SELECT 1 FROM pg_catalog.pg_database db
              JOIN pg_catalog.pg_roles owner ON owner.oid=db.datdba
             WHERE db.datname=pg_catalog.current_database()
               AND pg_catalog.pg_has_role(session_user,owner.oid,'MEMBER'));
$$;


--
-- Name: mapping_approval_authority_allowed(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.mapping_approval_authority_allowed() RETURNS boolean
    LANGUAGE sql STABLE
    SET search_path TO 'pg_catalog'
    AS $$
    WITH RECURSIVE identities(oid) AS (
        SELECT oid FROM pg_catalog.pg_roles WHERE rolname IN (current_user,session_user)
    ), reachable(oid) AS (
        SELECT oid FROM identities UNION
        SELECT membership.roleid FROM pg_catalog.pg_auth_members membership
          JOIN reachable ON reachable.oid=membership.member
    )
    SELECT pg_catalog.pg_has_role(current_user,'mapping_approver','MEMBER')
       AND pg_catalog.pg_has_role(session_user,'mapping_approver','MEMBER')
       AND NOT pg_catalog.pg_has_role(current_user,'operator','MEMBER')
       AND NOT pg_catalog.pg_has_role(session_user,'operator','MEMBER')
       AND NOT pg_catalog.pg_has_role(current_user,'activation_operator','MEMBER')
       AND NOT pg_catalog.pg_has_role(session_user,'activation_operator','MEMBER')
       AND NOT role.rolsuper AND NOT role.rolcreatedb AND NOT role.rolcreaterole
       AND NOT role.rolreplication AND NOT role.rolbypassrls
       AND NOT session_role.rolsuper AND NOT session_role.rolcreatedb
       AND NOT session_role.rolcreaterole AND NOT session_role.rolreplication
       AND NOT session_role.rolbypassrls
       AND database.datdba NOT IN (role.oid,session_role.oid)
       AND NOT pg_catalog.has_database_privilege(current_user,database.oid,'CREATE')
       AND NOT pg_catalog.has_database_privilege(session_user,database.oid,'CREATE')
       AND NOT EXISTS (
            SELECT 1 FROM reachable WHERE oid NOT IN (
                role.oid,session_role.oid,
                (SELECT oid FROM pg_catalog.pg_roles WHERE rolname='mapping_approver')
            )
       )
       AND NOT EXISTS (
            SELECT 1 FROM pg_catalog.pg_namespace n
             WHERE pg_catalog.left(n.nspname,3)<>'pg_' AND n.nspname<>'information_schema'
               AND (pg_catalog.has_schema_privilege(current_user,n.oid,'CREATE')
                    OR pg_catalog.has_schema_privilege(session_user,n.oid,'CREATE'))
       )
       AND NOT EXISTS (
            SELECT 1 FROM pg_catalog.pg_class c
              JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
             WHERE c.relowner IN (role.oid,session_role.oid)
               AND pg_catalog.left(n.nspname,3)<>'pg_' AND n.nspname<>'information_schema'
       )
       AND NOT EXISTS (
            SELECT 1 FROM pg_catalog.pg_class c
              JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
              CROSS JOIN (VALUES ('SELECT'),('INSERT'),('UPDATE'),('DELETE'),
                                 ('TRUNCATE'),('REFERENCES'),('TRIGGER')) privilege(name)
             WHERE c.relkind IN ('r','p','v','m','f')
               AND pg_catalog.left(n.nspname,3)<>'pg_' AND n.nspname<>'information_schema'
               AND (pg_catalog.has_table_privilege(current_user,c.oid,privilege.name)
                    OR pg_catalog.has_table_privilege(session_user,c.oid,privilege.name))
               AND NOT (n.nspname='public' AND c.relname='source_mapping_proposal'
                        AND privilege.name='SELECT')
               AND NOT (n.nspname='public' AND c.relname='source_mapping_approval'
                        AND privilege.name IN ('SELECT','INSERT'))
       )
       AND NOT EXISTS (
            SELECT 1 FROM pg_catalog.pg_class c
              JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
              CROSS JOIN (VALUES ('USAGE'),('SELECT'),('UPDATE')) privilege(name)
             WHERE c.relkind='S'
               AND pg_catalog.left(n.nspname,3)<>'pg_' AND n.nspname<>'information_schema'
               AND (pg_catalog.has_sequence_privilege(current_user,c.oid,privilege.name)
                    OR pg_catalog.has_sequence_privilege(session_user,c.oid,privilege.name))
       )
       AND NOT EXISTS (
            SELECT 1 FROM pg_catalog.pg_proc p
              JOIN pg_catalog.pg_namespace n ON n.oid=p.pronamespace
              CROSS JOIN LATERAL pg_catalog.aclexplode(coalesce(
                  p.proacl, pg_catalog.acldefault('f'::"char",p.proowner)
              )) acl
             WHERE acl.grantee IN (SELECT oid FROM reachable)
               AND pg_catalog.left(n.nspname,3)<>'pg_' AND n.nspname<>'information_schema'
               AND NOT (n.nspname='public'
                    AND p.proname IN ('mapping_approval_authority_allowed','first_party_approve_binding')
                    AND acl.privilege_type='EXECUTE')
       )
       AND NOT EXISTS (
            SELECT 1 FROM pg_catalog.pg_namespace n
              CROSS JOIN LATERAL pg_catalog.aclexplode(coalesce(
                  n.nspacl,pg_catalog.acldefault('n'::"char",n.nspowner)
              )) acl
             WHERE acl.grantee IN (SELECT oid FROM reachable)
               AND pg_catalog.left(n.nspname,3)<>'pg_' AND n.nspname<>'information_schema'
               AND NOT (n.nspname='public' AND acl.privilege_type='USAGE')
       )
       AND NOT EXISTS (
            SELECT 1 FROM pg_catalog.pg_proc p
              JOIN pg_catalog.pg_namespace n ON n.oid=p.pronamespace
             WHERE p.prosecdef
               AND pg_catalog.left(n.nspname,3)<>'pg_' AND n.nspname<>'information_schema'
               AND (pg_catalog.has_function_privilege(current_user,p.oid,'EXECUTE')
                    OR pg_catalog.has_function_privilege(session_user,p.oid,'EXECUTE'))
               AND NOT (n.nspname='public'
                    AND p.proname IN ('mapping_approval_authority_allowed','first_party_approve_binding'))
       )
      FROM pg_catalog.pg_roles role
      JOIN pg_catalog.pg_roles session_role ON session_role.rolname=session_user
      JOIN pg_catalog.pg_database database ON database.datname=pg_catalog.current_database()
     WHERE role.rolname=current_user;
$$;


--
-- Name: mip_actor(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.mip_actor() RETURNS text
    LANGUAGE sql STABLE
    AS $$
    SELECT COALESCE(NULLIF(current_setting('mip.actor', TRUE), ''), current_user::text);
$$;


--
-- Name: operational_append_alerts(jsonb); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.operational_append_alerts(payloads jsonb) RETURNS jsonb
    LANGUAGE plpgsql
    SET search_path TO '$user', 'public'
    AS $$
DECLARE item JSONB;
BEGIN
  IF jsonb_typeof(payloads) <> 'array' THEN
    RAISE EXCEPTION 'operational alert append requires an array' USING ERRCODE='MI059';
  END IF;
  FOR item IN SELECT value FROM jsonb_array_elements(payloads) LOOP
    INSERT INTO operational_alert_evaluation(evaluation_id,source_id,evidence_scope,alert_id,
        severity,state,evaluated_at,runbook_anchor,predicate_inputs,document)
    VALUES(item->>'evaluation_id',item->>'source_id',
        (item->>'evidence_scope')::evidence_scope,
        (item->>'alert_id')::operational_alert_id,
        (item->>'severity')::operational_alert_severity,
        (item->>'state')::operational_alert_state,
        (item->>'evaluated_at')::timestamptz,item->>'runbook_anchor',
        item->'predicate_inputs',item)
    ON CONFLICT (evaluation_id) DO NOTHING;
    IF NOT EXISTS (SELECT 1 FROM operational_alert_evaluation row
                    WHERE row.evaluation_id=item->>'evaluation_id'
                      AND row.document=item) THEN
      RAISE EXCEPTION 'operational alert identity is immutable' USING ERRCODE='MI060';
    END IF;
  END LOOP;
  RETURN payloads;
END $$;


--
-- Name: operational_append_drill(jsonb); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.operational_append_drill(payload jsonb) RETURNS jsonb
    LANGUAGE plpgsql
    SET search_path TO '$user', 'public'
    AS $$
BEGIN
  INSERT INTO operational_drill_receipt(receipt_id,drill_kind,evidence_scope,evidence_ref,
      operator_name,started_at,completed_at,outcome,document)
  VALUES(payload->>'receipt_id',payload->>'drill_kind',
      (payload->>'evidence_scope')::evidence_scope,payload->>'evidence_ref',
      payload->>'operator',(payload->>'started_at')::timestamptz,
      (payload->>'completed_at')::timestamptz,payload->>'outcome',payload)
  ON CONFLICT (receipt_id) DO NOTHING;
  IF NOT EXISTS (SELECT 1 FROM operational_drill_receipt row
                  WHERE row.receipt_id=payload->>'receipt_id' AND row.document=payload) THEN
    RAISE EXCEPTION 'operational drill identity is immutable' USING ERRCODE='MI061';
  END IF;
  RETURN payload;
END $$;


--
-- Name: operational_append_heartbeat(jsonb); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.operational_append_heartbeat(payload jsonb) RETURNS jsonb
    LANGUAGE plpgsql
    SET search_path TO '$user', 'public'
    AS $$
BEGIN
  INSERT INTO operational_supervision_heartbeat(heartbeat_id,unit,source_id,evidence_ref,
      observed_at,document)
  VALUES(payload->>'heartbeat_id',(payload->>'unit')::operational_unit,
      payload->>'source_id',payload->>'evidence_ref',
      (payload->>'observed_at')::timestamptz,payload)
  ON CONFLICT (heartbeat_id) DO NOTHING;
  IF NOT EXISTS (SELECT 1 FROM operational_supervision_heartbeat row
                  WHERE row.heartbeat_id=payload->>'heartbeat_id' AND row.document=payload) THEN
    RAISE EXCEPTION 'operational heartbeat identity is immutable' USING ERRCODE='MI058';
  END IF;
  RETURN payload;
END $$;


--
-- Name: operational_append_stage(jsonb); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.operational_append_stage(payload jsonb) RETURNS jsonb
    LANGUAGE plpgsql
    SET search_path TO '$user', 'public'
    AS $$
BEGIN
  INSERT INTO operational_stage_success(success_id,source_id,evidence_scope,stage,
      evidence_ref,succeeded_at,document)
  VALUES(payload->>'success_id',payload->>'source_id',
      (payload->>'evidence_scope')::evidence_scope,
      (payload->>'stage')::operational_stage,payload->>'evidence_ref',
      (payload->>'succeeded_at')::timestamptz,payload)
  ON CONFLICT (success_id) DO NOTHING;
  IF NOT EXISTS (SELECT 1 FROM operational_stage_success row
                  WHERE row.success_id=payload->>'success_id' AND row.document=payload) THEN
    RAISE EXCEPTION 'operational stage success identity is immutable' USING ERRCODE='MI057';
  END IF;
  RETURN payload;
END $$;


--
-- Name: operational_history_immutable(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.operational_history_immutable() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'pg_catalog'
    AS $$
BEGIN
  RAISE EXCEPTION 'Phase 8.9 operational history is append-only' USING ERRCODE='MI056';
END $$;


--
-- Name: person_profile_adopt_preprofile_slots(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.person_profile_adopt_preprofile_slots() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO '$user', 'public'
    AS $$
BEGIN
    IF NEW.is_origin_profile
       AND NOT EXISTS (
           SELECT 1 FROM person_profile profile
            WHERE profile.household_id=NEW.household_id
       )
       -- Append-only repair history addressed to somebody else.  Adopt nothing: the
       -- overlay cannot be re-addressed (0034) and the base rows it describes must not be
       -- moved out from under it.  This profile receives its own UNKNOWN inventory instead.
       AND NOT EXISTS (
           SELECT 1 FROM identity_slot_assignment assignment
            WHERE assignment.household_id=NEW.household_id
              AND assignment.person_id IS DISTINCT FROM NEW.person_id
       )
    THEN
        UPDATE slot
           SET person_id=NEW.person_id
         WHERE household_id=NEW.household_id
           AND person_id IS DISTINCT FROM NEW.person_id;
    END IF;
    RETURN NEW;
END;
$$;


--
-- Name: person_profile_immutable(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.person_profile_immutable() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO '$user', 'public'
    AS $$
BEGIN
    IF ROW(
        NEW.profile_id, NEW.household_id, NEW.person_id, NEW.display_name,
        NEW.instantiation_basis, NEW.instantiation_source_ref, NEW.instantiated_by_human,
        NEW.instantiated_at, NEW.is_origin_profile
    ) IS DISTINCT FROM ROW(
        OLD.profile_id, OLD.household_id, OLD.person_id, OLD.display_name,
        OLD.instantiation_basis, OLD.instantiation_source_ref, OLD.instantiated_by_human,
        OLD.instantiated_at, OLD.is_origin_profile
    ) THEN
        RAISE EXCEPTION 'person profile provenance is immutable' USING ERRCODE='MI283';
    END IF;
    IF current_setting('mip.profile_posture_writer', true) IS DISTINCT FROM '1' THEN
        RAISE EXCEPTION 'profile posture changes require person_profile_record_posture' USING ERRCODE='MI283';
    END IF;
    RETURN NEW;
END;
$$;


--
-- Name: person_profile_instantiate(text, text, text, text, text, text, text, timestamp with time zone, boolean); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.person_profile_instantiate(p_profile_id text, p_household_id text, p_person_id text, p_display_name text, p_basis text, p_source_ref text, p_human text, p_instantiated_at timestamp with time zone, p_is_origin_profile boolean DEFAULT false) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO '$user', 'public'
    AS $$
DECLARE existing JSONB;
DECLARE profile_count INTEGER;
BEGIN
    IF p_basis NOT IN ('first_party_declaration','first_party_co_party','operator') THEN
        RAISE EXCEPTION 'legacy_single_subject is migration-only and cannot instantiate at runtime'
            USING ERRCODE='MI283';
    END IF;
    IF p_basis='operator' AND (p_human IS NULL OR btrim(p_human)='' OR p_source_ref IS NULL OR btrim(p_source_ref)='') THEN
        RAISE EXCEPTION 'operator profile requires named human and disposition reference' USING ERRCODE='MI283';
    END IF;
    IF p_basis<>'operator' AND (p_human IS NOT NULL OR p_source_ref IS NULL OR btrim(p_source_ref)='') THEN
        RAISE EXCEPTION 'first-party profile requires source reference and no human operator' USING ERRCODE='MI283';
    END IF;
    PERFORM pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtext(p_household_id));
    IF NOT EXISTS (SELECT 1 FROM person WHERE person_id=p_person_id AND household_id=p_household_id) THEN
        RAISE EXCEPTION 'profile person must belong to its household' USING ERRCODE='MI283';
    END IF;
    SELECT to_jsonb(profile) INTO existing FROM person_profile profile WHERE profile_id=p_profile_id;
    IF existing IS NOT NULL THEN
        -- A retry from the pure gate normally carries FALSE because it cannot know whether
        -- storage made this profile the first/origin profile.  That single store-owned
        -- promotion is harmless; every provenance-bearing field remains immutable.
        IF existing->>'household_id'=p_household_id
           AND existing->>'person_id'=p_person_id
           AND existing->>'display_name'=p_display_name
           AND existing->>'instantiation_basis'=p_basis
           AND existing->>'instantiation_source_ref' IS NOT DISTINCT FROM p_source_ref
           AND existing->>'instantiated_by_human' IS NOT DISTINCT FROM p_human
           AND (existing->>'instantiated_at')::TIMESTAMPTZ IS NOT DISTINCT FROM p_instantiated_at
           AND (COALESCE((existing->>'is_origin_profile')::BOOLEAN,FALSE) OR NOT p_is_origin_profile)
        THEN
            RETURN existing;
        END IF;
        RAISE EXCEPTION 'profile id cannot be rebound' USING ERRCODE='MI283';
    END IF;
    SELECT count(*) INTO profile_count FROM person_profile WHERE household_id=p_household_id;
    -- The pure gate deliberately does not inspect storage, so it returns the neutral
    -- ``is_origin_profile=FALSE`` for every runtime decision.  At the persistence
    -- boundary the first admitted profile is deterministically the household origin.
    -- This preserves exactly one origin without pretending the gate knew about other
    -- profiles or fabricating any provenance.
    IF profile_count=0 THEN
        p_is_origin_profile := TRUE;
    END IF;
    IF profile_count>0 AND p_is_origin_profile THEN
        RAISE EXCEPTION 'a household already has an origin profile' USING ERRCODE='MI283';
    END IF;
    INSERT INTO person_profile(
        profile_id,household_id,person_id,display_name,instantiation_basis,
        instantiation_source_ref,instantiated_by_human,instantiated_at,is_origin_profile
    ) VALUES (
        p_profile_id,p_household_id,p_person_id,p_display_name,p_basis,
        p_source_ref,p_human,p_instantiated_at,p_is_origin_profile
    );
    SELECT to_jsonb(profile) INTO existing FROM person_profile profile WHERE profile_id=p_profile_id;
    RETURN existing;
END;
$$;


--
-- Name: person_profile_no_delete(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.person_profile_no_delete() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO '$user', 'public'
    AS $$
BEGIN
    -- The profile itself is append-only, but its household is not a historical profile
    -- mutation.  An FK cascade runs after the parent row is no longer visible, whereas a
    -- direct profile delete necessarily still has its parent.  Preserve that declared
    -- parent-delete path while refusing the ordinary direct delete.
    IF NOT EXISTS (
        SELECT 1 FROM household WHERE household_id=OLD.household_id
    ) THEN
        RETURN OLD;
    END IF;
    RAISE EXCEPTION 'person profiles are append-only and cannot be deleted' USING ERRCODE='MI283';
END;
$$;


--
-- Name: person_profile_record_posture(text, text, timestamp with time zone, timestamp with time zone); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.person_profile_record_posture(p_profile_id text, p_posture text, p_attempted_at timestamp with time zone, p_next_refresh_due_at timestamp with time zone) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO '$user', 'public'
    AS $$
DECLARE updated JSONB;
BEGIN
    IF p_posture NOT IN ('not_yet_researched','confirmed','ambiguous','thin') THEN
        RAISE EXCEPTION 'unknown profile research posture' USING ERRCODE='MI283';
    END IF;
    IF p_next_refresh_due_at IS NOT NULL AND p_attempted_at IS NOT NULL
       AND p_next_refresh_due_at < p_attempted_at
    THEN
        RAISE EXCEPTION 'profile refresh due time cannot precede attempt' USING ERRCODE='MI283';
    END IF;
    PERFORM set_config('mip.profile_posture_writer','1',true);
    UPDATE person_profile
       SET research_posture=p_posture,
           last_research_attempt_at=COALESCE(p_attempted_at,last_research_attempt_at),
           -- A confirmed profile has no standing refresh due date.  In particular, a
           -- successful retry after a prior thin/AMBIGUOUS result must clear the old
           -- cadence rather than leave it eligible for another automatic attempt.
           next_refresh_due_at=p_next_refresh_due_at
     WHERE profile_id=p_profile_id;
    IF NOT FOUND THEN RAISE EXCEPTION 'unknown person profile' USING ERRCODE='MI283'; END IF;
    SELECT to_jsonb(profile) INTO updated FROM person_profile profile WHERE profile_id=p_profile_id;
    RETURN updated;
END;
$$;


--
-- Name: person_profile_seed_slots(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.person_profile_seed_slots() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO '$user', 'public'
    AS $$
BEGIN
    INSERT INTO slot(
        household_id, person_id, slot_name, family, applicable, value_weight, cost
    )
    SELECT NEW.household_id, NEW.person_id, template.slot_name, template.family,
           template.applicable, template.value_weight, template.cost
      FROM (
          SELECT DISTINCT ON (slot_name)
                 slot_name, family, applicable, value_weight, cost
            FROM slot
           WHERE household_id=NEW.household_id
           ORDER BY slot_name, person_id
      ) AS template
    ON CONFLICT (household_id, person_id, slot_name) DO NOTHING;
    IF NOT FOUND THEN
        -- A household made through the old identity API still carries a template.  If it
        -- does not, the caller attempted to create a profile without the canonical
        -- inventory rather than receiving an implicitly empty profile.
        IF NOT EXISTS (SELECT 1 FROM slot WHERE household_id=NEW.household_id) THEN
            RAISE EXCEPTION 'a profile household requires its canonical slot inventory' USING ERRCODE='MI283';
        END IF;
    END IF;
    RETURN NEW;
END;
$$;


--
-- Name: person_profile_supersede(text, text, text, text, text, text, timestamp with time zone); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.person_profile_supersede(p_superseded_profile_id text, p_successor_profile_id text, p_repair_kind text, p_operator text, p_reason text, p_disposition_ref text, p_repaired_at timestamp with time zone) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO '$user', 'public'
    AS $$
DECLARE existing JSONB;
BEGIN
    IF p_repair_kind IS NULL OR p_repair_kind NOT IN ('merge', 'split') THEN
        RAISE EXCEPTION 'profile supersession requires a merge or split repair kind'
            USING ERRCODE='MI283';
    END IF;
    IF p_operator IS NULL OR btrim(p_operator) = ''
       OR p_reason IS NULL OR btrim(p_reason) = ''
       OR p_disposition_ref IS NULL OR btrim(p_disposition_ref) = ''
    THEN
        RAISE EXCEPTION 'profile supersession requires a named operator, a reason and a disposition reference'
            USING ERRCODE='MI283';
    END IF;
    IF p_repaired_at IS NULL THEN
        RAISE EXCEPTION 'profile supersession requires a repair timestamp' USING ERRCODE='MI283';
    END IF;
    IF p_superseded_profile_id IS NULL OR p_successor_profile_id IS NULL THEN
        RAISE EXCEPTION 'profile supersession requires both profile ids' USING ERRCODE='MI283';
    END IF;
    IF p_superseded_profile_id = p_successor_profile_id THEN
        RAISE EXCEPTION 'a person profile cannot supersede itself' USING ERRCODE='MI283';
    END IF;
    -- One lock over the whole table, taken before anything is read.
    --
    -- The cycle check below walks rows this transaction did not write, so it is only sound
    -- if no other writer can be midway through adding an edge it cannot see.  Per-pair locks
    -- do not give that: with `A->B` and `C->D` stored, one transaction writing `B->C` and
    -- another writing `D->A` share no key, neither walk sees the other's uncommitted edge,
    -- and both commit into a cycle that can never be deleted.  Locking the table itself is
    -- the instrument that is correct without a re-derived argument about which nodes to
    -- lock, and identity repair is a low-volume attended operation, so serializing lineage
    -- writes costs nothing real.  The pairwise locks are kept underneath it for row
    -- contention against `person_profile` writers taking the same keys.
    PERFORM pg_catalog.pg_advisory_xact_lock(
        pg_catalog.hashtext('person_profile_supersession:lineage'));
    PERFORM pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtext(
        least(p_superseded_profile_id, p_successor_profile_id)));
    PERFORM pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtext(
        greatest(p_superseded_profile_id, p_successor_profile_id)));
    IF NOT EXISTS (
        SELECT 1 FROM person_profile WHERE profile_id = p_superseded_profile_id
    ) THEN
        RAISE EXCEPTION 'unknown superseded person profile' USING ERRCODE='MI283';
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM person_profile WHERE profile_id = p_successor_profile_id
    ) THEN
        RAISE EXCEPTION 'unknown successor person profile' USING ERRCODE='MI283';
    END IF;
    SELECT to_jsonb(lineage) INTO existing
      FROM person_profile_supersession lineage
     WHERE lineage.superseded_profile_id = p_superseded_profile_id;
    IF existing IS NOT NULL THEN
        -- ADR-0024 §4: "Replay is idempotence, not compensation."  An identical retry after
        -- a lost connection returns the row it already wrote, exactly as
        -- `person_profile_instantiate()` returns the existing profile on an exact match.
        -- Anything else is a second, different claim about the same profile.
        IF existing->>'successor_profile_id' = p_successor_profile_id
           AND existing->>'repair_kind' = p_repair_kind
           AND existing->>'operator' = p_operator
           AND existing->>'reason' = p_reason
           AND existing->>'disposition_ref' = p_disposition_ref
           AND (existing->>'repaired_at')::TIMESTAMPTZ IS NOT DISTINCT FROM p_repaired_at
        THEN
            RETURN existing;
        END IF;
        RAISE EXCEPTION 'a person profile can be superseded only once' USING ERRCODE='MI283';
    END IF;
    -- A cycle is expressible under the primary key alone and, once written, is permanent:
    -- the append-only trigger refuses DELETE even to the migration owner.  Refuse it where
    -- it is written rather than discover it where it is read.  Out-degree is at most one, so
    -- this forward walk is linear; `UNION` deduplicates, so it terminates even over a cycle
    -- some other path put there.
    IF EXISTS (
        WITH RECURSIVE forward(profile_id) AS (
            SELECT p_successor_profile_id
            UNION
            SELECT lineage.successor_profile_id
              FROM person_profile_supersession lineage
              JOIN forward ON forward.profile_id = lineage.superseded_profile_id
        )
        SELECT 1 FROM forward WHERE forward.profile_id = p_superseded_profile_id
    ) THEN
        RAISE EXCEPTION 'person profile lineage cannot form a cycle' USING ERRCODE='MI283';
    END IF;
    INSERT INTO person_profile_supersession(
        superseded_profile_id, successor_profile_id, repair_kind, operator, reason,
        disposition_ref, repaired_at
    ) VALUES (
        p_superseded_profile_id, p_successor_profile_id, p_repair_kind, p_operator, p_reason,
        p_disposition_ref, p_repaired_at
    );
    SELECT to_jsonb(lineage) INTO existing
      FROM person_profile_supersession lineage
     WHERE lineage.superseded_profile_id = p_superseded_profile_id;
    RETURN existing;
END;
$$;


--
-- Name: person_profile_supersession_append_only(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.person_profile_supersession_append_only() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO '$user', 'public'
    AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        IF NOT EXISTS (
            SELECT 1 FROM person_profile WHERE profile_id = OLD.superseded_profile_id
        ) OR NOT EXISTS (
            SELECT 1 FROM person_profile WHERE profile_id = OLD.successor_profile_id
        ) THEN
            RETURN OLD;
        END IF;
    END IF;
    RAISE EXCEPTION 'person profile lineage is append-only; % is prohibited', TG_OP
        USING ERRCODE='MI283';
END;
$$;


--
-- Name: phase817_digest(text); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.phase817_digest(value text) RETURNS text
    LANGUAGE sql IMMUTABLE
    SET search_path TO 'pg_catalog'
    AS $$
    SELECT pg_catalog.encode(pg_catalog.sha256(pg_catalog.convert_to(value,'UTF8')),'hex');
$$;


--
-- Name: phase817_project_revision(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.phase817_project_revision() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO '$user', 'public'
    AS $$
DECLARE body JSONB := NEW.canonical_body;
DECLARE fact_id TEXT;
DECLARE fact_document JSONB;
DECLARE hold_reason TEXT;
DECLARE evidence JSONB;
DECLARE hold_id TEXT;
DECLARE hold_document JSONB;
DECLARE parent_id TEXT;
BEGIN
    IF body->>'event_kind'='family_relationship' THEN
        fact_id := 'family-relationship-'||phase817_digest(NEW.revision_id);
        fact_document := pg_catalog.jsonb_build_object(
            'relationship_fact_id',fact_id,'revision_id',NEW.revision_id,
            'source_id',NEW.source_id,'evidence_scope',NEW.evidence_scope::TEXT,
            'origin_class',NEW.origin_class::TEXT,'subject_node_id',body->>'subject_node_id',
            'related_subject_node_id',body->>'related_subject_node_id',
            'relationship_class',body->>'relationship_class',
            'related_age_eligibility',body->>'related_age_eligibility',
            'declared_basis',body->>'declared_basis','effective_at',NEW.effective_at
        );
        -- `relationship_origin` is not named here on purpose: the column's DEFAULT is
        -- 'first_party', so the guarded canonical path writes first-party rows through
        -- exactly the column list it used before ADR-0020 widened the table.
        INSERT INTO family_relationship_fact(
            relationship_fact_id,event_id,revision_id,source_id,evidence_scope,origin_class,
            subject_node_id,related_subject_node_id,relationship_class,
            related_age_eligibility,declared_basis,effective_at,fact_json
        ) VALUES (
            fact_id,NEW.event_id,NEW.revision_id,NEW.source_id,NEW.evidence_scope,NEW.origin_class,
            body->>'subject_node_id',body->>'related_subject_node_id',body->>'relationship_class',
            body->>'related_age_eligibility',body->>'declared_basis',NEW.effective_at,fact_document
        ) ON CONFLICT (relationship_fact_id) DO NOTHING;

        IF body->>'related_age_eligibility'='unknown' THEN
            hold_reason := 'unknown_age';
            evidence := pg_catalog.jsonb_build_array(NEW.revision_id);
        ELSIF EXISTS (
            SELECT 1 FROM first_party_subject_node left_node
              JOIN first_party_subject_node right_node
                ON right_node.subject_node_id=body->>'related_subject_node_id'
             WHERE left_node.subject_node_id=body->>'subject_node_id'
               AND left_node.source_id<>right_node.source_id
        ) THEN
            hold_reason := 'cross_source_link_required';
            evidence := pg_catalog.jsonb_build_array(
                NEW.revision_id,'identity-link:household_composition',
                'identity-link:booking_party_overlap'
            );
        ELSIF EXISTS (
            SELECT 1 FROM family_relationship_fact prior
             WHERE prior.relationship_origin='first_party'
               AND prior.event_id<>NEW.event_id
               AND prior.subject_node_id=body->>'subject_node_id'
               AND prior.related_subject_node_id=body->>'related_subject_node_id'
               AND (prior.relationship_class<>body->>'relationship_class'
                    OR prior.related_age_eligibility<>body->>'related_age_eligibility')
        ) THEN
            hold_reason := 'conflicting_declaration';
            evidence := pg_catalog.jsonb_build_array(NEW.revision_id);
        END IF;
        IF hold_reason IS NOT NULL THEN
            hold_id := 'family-hold-'||phase817_digest(
                fact_id||'|'||hold_reason||'|'||evidence::TEXT
            );
            hold_document := pg_catalog.jsonb_build_object(
                'hold_id',hold_id,'relationship_fact_id',fact_id,'reason',hold_reason,
                'subject_node_id',body->>'subject_node_id',
                'related_subject_node_id',body->>'related_subject_node_id',
                'evidence_refs',evidence,'created_at',NEW.applied_at
            );
            INSERT INTO family_relationship_hold VALUES (
                hold_id,fact_id,hold_reason,body->>'subject_node_id',
                body->>'related_subject_node_id',evidence,NEW.applied_at,hold_document
            ) ON CONFLICT (hold_id) DO NOTHING;
        END IF;
        PERFORM phase817_refresh_family_projection(body->>'subject_node_id');
    ELSIF body->>'event_kind'='crm_roster' THEN
        FOR parent_id IN
            SELECT DISTINCT subject_node_id FROM family_relationship_fact
             WHERE related_subject_node_id=body->>'subject_node_id'
               AND relationship_origin='first_party'
        LOOP
            PERFORM phase817_refresh_family_projection(parent_id);
        END LOOP;
    ELSIF body->>'event_kind'='pos_line_item' AND body->>'beneficiary_subject_node_id' IS NOT NULL THEN
        FOR parent_id IN
            SELECT DISTINCT subject_node_id FROM family_relationship_fact
             WHERE related_subject_node_id=body->>'beneficiary_subject_node_id'
               AND relationship_origin='first_party'
        LOOP
            PERFORM phase817_refresh_family_projection(parent_id);
        END LOOP;
    END IF;
    RETURN NEW;
END;
$$;


--
-- Name: phase817_refresh_family_projection(text); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.phase817_refresh_family_projection(parent_id text) RETURNS void
    LANGUAGE plpgsql
    SET search_path TO '$user', 'public'
    AS $$
DECLARE support RECORD;
DECLARE related_ids TEXT[];
DECLARE child_count INTEGER := 0;
DECLARE adult_count INTEGER := 0;
DECLARE age_bands TEXT[] := ARRAY[]::TEXT[];
DECLARE activity_count INTEGER := 0;
DECLARE refreshed_at TIMESTAMPTZ := pg_catalog.clock_timestamp();
DECLARE value JSONB;
DECLARE fact_id TEXT;
DECLARE fact_document JSONB;
DECLARE slot_document JSONB;
BEGIN
    WITH current_relationship AS (
        SELECT DISTINCT ON (event_id) * FROM family_relationship_fact
         WHERE subject_node_id=parent_id AND relationship_origin='first_party'
         ORDER BY event_id,effective_at DESC,revision_id DESC
    )
    SELECT count(DISTINCT related_subject_node_id)::INTEGER,
           count(DISTINCT related_subject_node_id)
             FILTER (WHERE related_age_eligibility='adult')::INTEGER,
           pg_catalog.array_agg(DISTINCT related_subject_node_id ORDER BY related_subject_node_id)
      INTO child_count,adult_count,related_ids
      FROM current_relationship;
    IF child_count=0 THEN RETURN; END IF;
    SELECT revision_id,effective_at,source_id,evidence_scope,origin_class
      INTO support FROM family_relationship_fact
     WHERE subject_node_id=parent_id AND relationship_origin='first_party'
     ORDER BY effective_at DESC,revision_id DESC LIMIT 1;
    IF support IS NULL THEN RETURN; END IF;

    WITH current_roster_event AS (
        SELECT DISTINCT ON (event_id) canonical_body,effective_at,revision_id
          FROM canonical_event_revision
         WHERE canonical_body->>'event_kind'='crm_roster'
           AND canonical_body->>'subject_node_id'=ANY(related_ids)
         ORDER BY event_id,effective_at DESC,coalesce(observed_at,effective_at) DESC,
                  applied_at DESC,revision_id DESC
    ), current_roster_subject AS (
        SELECT DISTINCT ON (canonical_body->>'subject_node_id') canonical_body
          FROM current_roster_event
         ORDER BY canonical_body->>'subject_node_id',effective_at DESC,revision_id DESC
    )
    SELECT coalesce(pg_catalog.array_agg(DISTINCT canonical_body->>'age_band'
               ORDER BY canonical_body->>'age_band')
               FILTER (WHERE source_text_nonblank(canonical_body->>'age_band')),ARRAY[]::TEXT[])
      INTO age_bands FROM current_roster_subject;

    WITH current_line AS (
        SELECT DISTINCT ON (event_id) canonical_body
          FROM canonical_event_revision
         WHERE canonical_body->>'event_kind'='pos_line_item'
           AND canonical_body->>'beneficiary_subject_node_id'=ANY(related_ids)
         ORDER BY event_id,effective_at DESC,coalesce(observed_at,effective_at) DESC,
                  applied_at DESC,revision_id DESC
    )
    SELECT count(*)::INTEGER INTO activity_count FROM current_line
     WHERE canonical_body->>'product_class' IN
       ('family_ticket','youth_program','lesson','camp');

    value := pg_catalog.jsonb_build_object(
        'children_count',child_count,
        'children_age_bands',pg_catalog.to_jsonb(age_bands),
        'adult_child_count',adult_count,
        'family_activity_event_count',activity_count
    );
    fact_id := 'family-composition-fact-'||phase817_digest(
        parent_id||'|'||support.revision_id||'|'||value::TEXT
    );
    fact_document := pg_catalog.jsonb_build_object(
        'scoped_fact_id',fact_id,'revision_id',support.revision_id,'source_id',support.source_id,
        'evidence_scope',support.evidence_scope::TEXT,'origin_class',support.origin_class::TEXT,
        'subject_node_id',parent_id,'fact_name','family_composition','fact_value',value,
        'valid_from',support.effective_at
    );
    INSERT INTO first_party_fact_projection(
        scoped_fact_id,revision_id,source_id,evidence_scope,origin_class,subject_node_id,
        fact_name,fact_value,fact_json,valid_from
    ) VALUES (
        fact_id,support.revision_id,support.source_id,support.evidence_scope,
        support.origin_class,parent_id,'family_composition',value,fact_document,
        support.effective_at
    ) ON CONFLICT (scoped_fact_id) DO NOTHING;

    slot_document := pg_catalog.jsonb_build_object(
        'subject_node_id',parent_id,'slot_name','children_present',
        'evidence_scope',support.evidence_scope::TEXT,'state','CONFIRMED',
        'slot_value',pg_catalog.jsonb_build_object('count',child_count),
        'supporting_revision_id',support.revision_id,'computed_at',refreshed_at
    );
    INSERT INTO first_party_slot_projection VALUES (
        parent_id,'children_present',support.evidence_scope,'CONFIRMED',support.revision_id,
        refreshed_at,slot_document
    ) ON CONFLICT (subject_node_id,slot_name,evidence_scope) DO UPDATE SET
        state=EXCLUDED.state,supporting_revision_id=EXCLUDED.supporting_revision_id,
        computed_at=EXCLUDED.computed_at,slot_json=EXCLUDED.slot_json;

    slot_document := pg_catalog.jsonb_build_object(
        'subject_node_id',parent_id,'slot_name','children_age_bands',
        'evidence_scope',support.evidence_scope::TEXT,
        'state',CASE WHEN cardinality(age_bands)>0 THEN 'CONFIRMED' ELSE 'UNKNOWN' END,
        'slot_value',CASE WHEN cardinality(age_bands)>0
             THEN pg_catalog.jsonb_build_object('bands',pg_catalog.to_jsonb(age_bands)) ELSE NULL END,
        'supporting_revision_id',CASE WHEN cardinality(age_bands)>0 THEN support.revision_id ELSE NULL END,
        'computed_at',refreshed_at
    );
    INSERT INTO first_party_slot_projection VALUES (
        parent_id,'children_age_bands',support.evidence_scope,
        CASE WHEN cardinality(age_bands)>0 THEN 'CONFIRMED' ELSE 'UNKNOWN' END,
        CASE WHEN cardinality(age_bands)>0 THEN support.revision_id ELSE NULL END,
        refreshed_at,slot_document
    ) ON CONFLICT (subject_node_id,slot_name,evidence_scope) DO UPDATE SET
        state=EXCLUDED.state,supporting_revision_id=EXCLUDED.supporting_revision_id,
        computed_at=EXCLUDED.computed_at,slot_json=EXCLUDED.slot_json;

    FOREACH slot_document IN ARRAY ARRAY[
        pg_catalog.jsonb_build_object(
            'subject_node_id',parent_id,'slot_name','family_activity_level',
            'evidence_scope',support.evidence_scope::TEXT,
            'state',CASE WHEN activity_count>0 THEN 'CONFIRMED' ELSE 'UNKNOWN' END,
            'slot_value',CASE WHEN activity_count>0
                THEN pg_catalog.jsonb_build_object('event_count',activity_count) ELSE NULL END,
            'supporting_revision_id',CASE WHEN activity_count>0 THEN support.revision_id ELSE NULL END,
            'computed_at',refreshed_at),
        pg_catalog.jsonb_build_object(
            'subject_node_id',parent_id,'slot_name','multi_generation_tie',
            'evidence_scope',support.evidence_scope::TEXT,
            'state',CASE WHEN adult_count>0 THEN 'CONFIRMED' ELSE 'UNKNOWN' END,
            'slot_value',CASE WHEN adult_count>0
                THEN pg_catalog.jsonb_build_object('adult_child_count',adult_count) ELSE NULL END,
            'supporting_revision_id',CASE WHEN adult_count>0 THEN support.revision_id ELSE NULL END,
            'computed_at',refreshed_at)
    ] LOOP
        INSERT INTO first_party_slot_projection(
            subject_node_id,slot_name,evidence_scope,state,supporting_revision_id,computed_at,slot_json
        ) VALUES (
            parent_id,slot_document->>'slot_name',support.evidence_scope,
            slot_document->>'state',slot_document->>'supporting_revision_id',
            (slot_document->>'computed_at')::TIMESTAMPTZ,slot_document
        ) ON CONFLICT (subject_node_id,slot_name,evidence_scope) DO UPDATE SET
            state=EXCLUDED.state,supporting_revision_id=EXCLUDED.supporting_revision_id,
            computed_at=EXCLUDED.computed_at,slot_json=EXCLUDED.slot_json;
    END LOOP;
END;
$$;


--
-- Name: phase817_seed_unknown_family_slots(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.phase817_seed_unknown_family_slots() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO '$user', 'public'
    AS $$
DECLARE family_slot_name TEXT;
DECLARE document JSONB;
BEGIN
    FOREACH family_slot_name IN ARRAY ARRAY[
        'children_present','children_age_bands','family_activity_level','multi_generation_tie'
    ] LOOP
        document := pg_catalog.jsonb_build_object(
            'subject_node_id',NEW.subject_node_id,
            'slot_name',family_slot_name,
            'evidence_scope',NEW.evidence_scope::TEXT,
            'state','UNKNOWN',
            'slot_value',NULL,
            'supporting_revision_id',NULL,
            'computed_at',NEW.created_at
        );
        INSERT INTO first_party_slot_projection(
            subject_node_id,slot_name,evidence_scope,state,supporting_revision_id,computed_at,slot_json
        ) VALUES (
            NEW.subject_node_id,family_slot_name,NEW.evidence_scope,'UNKNOWN',NULL,NEW.created_at,document
        ) ON CONFLICT (subject_node_id,slot_name,evidence_scope) DO NOTHING;
    END LOOP;
    RETURN NEW;
END;
$$;


--
-- Name: phase85_complete_sync(name, text, text, text, text, timestamp with time zone, jsonb, jsonb, jsonb, jsonb, jsonb); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.phase85_complete_sync(source_schema name, sync_source_id text, sync_scope text, sync_origin text, sync_mapping_version text, sync_cutoff timestamp with time zone, decisions jsonb, transitions jsonb, quarantines jsonb, folio_entries jsonb, pretour_requests jsonb) RETURNS void
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog'
    AS $_$
DECLARE document JSONB; valid BOOLEAN;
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
        IF document->>'policy_version'<>sync_mapping_version
           OR (document->>'production_effect')::BOOLEAN THEN
            RAISE EXCEPTION 'Phase 8.5 live effects remain disabled pending Phase 9 activation';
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
            RAISE EXCEPTION 'Phase 8.5 pre-tour delivery remains disabled pending Phase 9';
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


--
-- Name: phase85_delivery_guard(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.phase85_delivery_guard() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO '$user', 'public'
    AS $$
DECLARE blocked BOOLEAN;
BEGIN
    SELECT EXISTS (
        SELECT 1 FROM phase85_current_pretour_request request
         WHERE request.render_id=NEW.render_id
           AND (request.state IN ('internal_only','held') OR NOT request.delivery_allowed)
    ) INTO blocked;
    IF blocked THEN RAISE EXCEPTION 'Phase 8.5 pre-tour request is not deliverable'; END IF;
    RETURN NEW;
END;
$$;


--
-- Name: phase85_history_immutable(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.phase85_history_immutable() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog'
    AS $$
BEGIN
    RAISE EXCEPTION 'Phase 8.5 semantic history is append-only';
END;
$$;


--
-- Name: phase85_persist_mapping(name, jsonb); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.phase85_persist_mapping(source_schema name, document jsonb) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog'
    AS $_$
DECLARE stored JSONB; expected_checksum TEXT;
BEGIN
    IF NOT pg_catalog.pg_has_role(session_user,'phase85_writer','MEMBER') THEN
        RAISE EXCEPTION 'Phase 8.5 mapping requires isolated writer authority'
            USING ERRCODE='42501';
    END IF;
    EXECUTE pg_catalog.format(
      'SELECT %I.first_party_semantic_checksum($1,''mapping_checksum'')',source_schema)
      INTO expected_checksum USING document;
    IF document->>'mapping_checksum' <> expected_checksum THEN
        RAISE EXCEPTION 'invalid Phase 8.5 mapping checksum';
    END IF;
    EXECUTE pg_catalog.format(
      'INSERT INTO %I.phase85_behavior_mapping(version,mapping_checksum,created_at,mapping_json) '
      'VALUES ($1->>''version'',$1->>''mapping_checksum'',($1->>''created_at'')::timestamptz,$1) '
      'ON CONFLICT (version) DO NOTHING',source_schema) USING document;
    EXECUTE pg_catalog.format(
      'SELECT mapping_json FROM %I.phase85_behavior_mapping WHERE version=$1',source_schema)
      INTO stored USING document->>'version';
    IF stored IS DISTINCT FROM document THEN RAISE EXCEPTION 'immutable mapping collision'; END IF;
    RETURN stored;
END;
$_$;


--
-- Name: phase85_record_appearance(name, jsonb); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.phase85_record_appearance(source_schema name, document jsonb) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog'
    AS $_$
DECLARE stored JSONB; eligible BOOLEAN; delivered BOOLEAN; expected_checksum TEXT;
BEGIN
    IF NOT pg_catalog.pg_has_role(session_user,'phase85_writer','MEMBER') THEN
        RAISE EXCEPTION 'Phase 8.5 appearance requires isolated writer authority'
            USING ERRCODE='42501';
    END IF;
    EXECUTE pg_catalog.format(
      'SELECT %I.first_party_semantic_checksum($1,''content_checksum'')',source_schema)
      INTO expected_checksum USING document;
    IF document->>'content_checksum' <> expected_checksum THEN
        RAISE EXCEPTION 'invalid Phase 8.5 appearance checksum';
    END IF;
    EXECUTE pg_catalog.format(
      'SELECT EXISTS (SELECT 1 FROM %I.delivery_receipt receipt JOIN %I.render render '
      'ON render.render_id=receipt.render_id WHERE receipt.delivery_key=$1 '
      'AND receipt.render_id=$2 AND receipt.state=''delivered'' AND render.status=''delivered'')',
      source_schema,source_schema)
      INTO delivered USING document->>'delivery_key',document->>'render_id';
    IF delivered IS NOT TRUE THEN RAISE EXCEPTION 'appearance requires exact delivered receipt'; END IF;
    EXECUTE pg_catalog.format(
      'SELECT EXISTS (SELECT 1 FROM %I.phase85_rate_decision decision '
      'WHERE decision.decision_id=$1 AND decision.lead_event_id=$2 '
      'AND decision.lead_revision_id=$3 AND decision.evidence_scope=''production'' '
      'AND decision.origin_class=''live'' AND decision.state=''surfaced'' '
      'AND decision.production_effect)',source_schema)
      INTO eligible USING document->>'rate_decision_id',document->>'lead_event_id',
                          document->>'lead_revision_id';
    IF (document->>'attribution_eligible')::BOOLEAN IS DISTINCT FROM eligible THEN
        RAISE EXCEPTION 'appearance attribution class is not server-derived';
    END IF;
    EXECUTE pg_catalog.format(
      'INSERT INTO %I.phase85_outcome_appearance '
      '(appearance_id,household_id,render_id,render_checksum,section,row_ordinal,row_checksum,'
      'delivery_key,lead_event_id,lead_revision_id,attribution_eligible,appeared_at,'
      'content_checksum,appearance_json) VALUES ($1->>''appearance_id'',$1->>''household_id'','
      '$1->>''render_id'',$1->>''render_checksum'',$1->>''section'','
      '($1->>''row_ordinal'')::integer,$1->>''row_checksum'',$1->>''delivery_key'','
      '$1->>''lead_event_id'',$1->>''lead_revision_id'','
      '($1->>''attribution_eligible'')::boolean,($1->>''appeared_at'')::timestamptz,'
      '$1->>''content_checksum'',$1) ON CONFLICT (appearance_id) DO NOTHING',source_schema)
      USING document;
    EXECUTE pg_catalog.format(
      'SELECT appearance_json FROM %I.phase85_outcome_appearance WHERE appearance_id=$1',
      source_schema) INTO stored USING document->>'appearance_id';
    IF stored IS DISTINCT FROM document THEN RAISE EXCEPTION 'immutable appearance collision'; END IF;
    RETURN stored;
END;
$_$;


--
-- Name: phase88_append_only(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.phase88_append_only() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'pg_catalog'
    AS $$
BEGIN
    RAISE EXCEPTION '% is append-only', TG_TABLE_NAME USING ERRCODE = 'MI047';
END;
$$;


--
-- Name: phase88_audit_insert(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.phase88_audit_insert() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog'
    AS $_$
DECLARE
    row_json JSONB := pg_catalog.to_jsonb(NEW);
    object_id TEXT;
    actor_name TEXT := COALESCE(NULLIF(pg_catalog.current_setting('mip.actor', TRUE), ''), current_user::TEXT);
BEGIN
    object_id := COALESCE(
        row_json ->> 'certification_id', row_json ->> 'observation_id',
        row_json ->> 'sample_id', row_json ->> 'report_id',
        row_json ->> 'drill_id', row_json ->> 'result_id',
        (row_json ->> 'feed_id') || ':' || (row_json ->> 'upstream_event_id') || ':'
            || (row_json ->> 'upstream_revision_id'), '(unknown)'
    );
    EXECUTE pg_catalog.format(
        'INSERT INTO %I.audit (actor, action, object_kind, object_id) VALUES ($1,$2,$3,$4)',
        TG_TABLE_SCHEMA
    ) USING actor_name, 'insert', TG_TABLE_NAME, object_id;
    IF TG_TABLE_NAME = 'smtp_drill_result' THEN
        EXECUTE pg_catalog.format(
            'INSERT INTO %I.audit (actor, action, object_kind, object_id) VALUES ($1,$2,$3,$4)',
            TG_TABLE_SCHEMA
        ) USING session_user::TEXT, 'authenticated_session_insert', TG_TABLE_NAME, object_id;
    END IF;
    RETURN NULL;
END;
$_$;


--
-- Name: phase88_nonblank(text); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.phase88_nonblank(value text) RETURNS boolean
    LANGUAGE sql IMMUTABLE STRICT
    SET search_path TO 'pg_catalog'
    AS $$
    SELECT pg_catalog.length(pg_catalog.btrim(
        value,
        U&'\0009\000A\000B\000C\000D\0020\0085\00A0\1680\2000\2001\2002\2003\2004\2005\2006\2007\2008\2009\200A\2028\2029\202F\205F\3000'
    )) > 0
$$;


--
-- Name: phase88_validate_arrays(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.phase88_validate_arrays() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'pg_catalog'
    AS $_$
DECLARE
    values_json JSONB;
    revision_available_at TIMESTAMPTZ;
    attempt_time TIMESTAMPTZ;
    attempt_operator TEXT;
    attempt_claim_sha256 TEXT;
    attempt_lease_expires_at TIMESTAMPTZ;
    active_send_claim TEXT;
    active_send_drill TEXT;
    invalid_text BOOLEAN;
BEGIN
    IF TG_TABLE_NAME = 'feed_certification' THEN
        FOREACH values_json IN ARRAY ARRAY[NEW.event_identity_fields, NEW.revision_identity_fields]
        LOOP
            IF EXISTS (
                SELECT 1 FROM pg_catalog.jsonb_array_elements(values_json) AS item(value)
                 WHERE pg_catalog.jsonb_typeof(value) <> 'string'
            ) THEN
                RAISE EXCEPTION 'certification identity fields must contain only strings'
                    USING ERRCODE = 'MI047';
            END IF;
            EXECUTE pg_catalog.format(
                'SELECT EXISTS (SELECT 1 FROM pg_catalog.jsonb_array_elements_text($1) '
                'AS item(value) GROUP BY value HAVING pg_catalog.count(*) > 1 '
                'OR NOT %I.phase88_nonblank(value))', TG_TABLE_SCHEMA
            ) INTO invalid_text USING values_json;
            IF invalid_text THEN
                RAISE EXCEPTION 'certification identity fields must be unique and non-empty'
                    USING ERRCODE = 'MI047';
            END IF;
        END LOOP;
        FOREACH values_json IN ARRAY ARRAY[NEW.geography_fields, NEW.entity_fields]
        LOOP
            IF EXISTS (
                SELECT 1 FROM pg_catalog.jsonb_array_elements(values_json) AS item(value)
                 WHERE pg_catalog.jsonb_typeof(value) <> 'string'
            ) THEN
                RAISE EXCEPTION 'certification geography/entity fields must contain only strings'
                    USING ERRCODE = 'MI047';
            END IF;
            EXECUTE pg_catalog.format(
                'SELECT EXISTS (SELECT 1 FROM pg_catalog.jsonb_array_elements_text($1) '
                'AS item(value) GROUP BY value HAVING pg_catalog.count(*) > 1 '
                'OR NOT %I.phase88_nonblank(value))', TG_TABLE_SCHEMA
            ) INTO invalid_text USING values_json;
            IF invalid_text THEN
                RAISE EXCEPTION 'certification geography/entity fields must be unique and non-empty'
                    USING ERRCODE = 'MI047';
            END IF;
        END LOOP;
        IF NEW.content_checksum <> pg_catalog.encode(pg_catalog.sha256(pg_catalog.convert_to(
            pg_catalog.jsonb_build_array(
                NEW.certification_id, NEW.feed_id, NEW.capability_kind, NEW.scope, NEW.revision,
                NEW.capture_provenance_ref, NEW.capture_sha256, NEW.automated_access,
                NEW.permitted_use_ref, NEW.transport, NEW.cadence_seconds, NEW.latency_semantics,
                NEW.event_identity_fields, NEW.revision_identity_fields,
                NEW.correction_semantics, NEW.deletion_semantics, NEW.geography_fields,
                NEW.entity_fields, NEW.retention_days, NEW.outage_semantics, NEW.reviewed_by,
                NEW.review_evidence_ref, pg_catalog.to_char(NEW.reviewed_at AT TIME ZONE 'UTC',
                    'YYYY-MM-DD"T"HH24:MI:SS.US"+00:00"')
            )::TEXT, 'UTF8')), 'hex') THEN
            RAISE EXCEPTION 'certification checksum does not match immutable content'
                USING ERRCODE = 'MI047';
        END IF;
    ELSIF TG_TABLE_NAME = 'recorded_feed_revision' THEN
        IF NEW.incident_location IS NOT NULL THEN
            IF pg_catalog.jsonb_typeof(NEW.incident_location) <> 'object' THEN
                RAISE EXCEPTION 'incident location must be a JSON object'
                    USING ERRCODE = 'MI047';
            END IF;
            IF NOT NEW.incident_location ?& ARRAY['latitude', 'longitude', 'label']
                OR (SELECT pg_catalog.count(*) FROM
                    pg_catalog.jsonb_object_keys(NEW.incident_location)) <> 3 THEN
                RAISE EXCEPTION 'incident location must have exact latitude/longitude/label shape'
                    USING ERRCODE = 'MI047';
            END IF;
            IF pg_catalog.jsonb_typeof(NEW.incident_location -> 'latitude') <> 'number'
                OR pg_catalog.jsonb_typeof(NEW.incident_location -> 'longitude') <> 'number'
                OR pg_catalog.jsonb_typeof(NEW.incident_location -> 'label') <> 'string' THEN
                RAISE EXCEPTION 'incident location fields have invalid JSON types'
                    USING ERRCODE = 'MI047';
            END IF;
            IF (NEW.incident_location ->> 'latitude')::NUMERIC NOT BETWEEN -90 AND 90
                OR (NEW.incident_location ->> 'longitude')::NUMERIC NOT BETWEEN -180 AND 180 THEN
                RAISE EXCEPTION 'incident location coordinates are out of range'
                    USING ERRCODE = 'MI047';
            END IF;
        END IF;
        IF NEW.content_sha256 <> pg_catalog.encode(pg_catalog.sha256(pg_catalog.convert_to(
            pg_catalog.jsonb_build_array(
                NEW.feed_id, NEW.upstream_event_id, NEW.upstream_revision_id, NEW.operation,
                NEW.supersedes_revision_id,
                pg_catalog.to_char(NEW.published_at AT TIME ZONE 'UTC',
                    'YYYY-MM-DD"T"HH24:MI:SS.US"+00:00"'),
                pg_catalog.to_char(NEW.available_at AT TIME ZONE 'UTC',
                    'YYYY-MM-DD"T"HH24:MI:SS.US"+00:00"'),
                NEW.source_url, NEW.title, NEW.body_snippet,
                CASE WHEN NEW.incident_location IS NULL THEN NULL ELSE pg_catalog.jsonb_build_array(
                    NEW.incident_location -> 'latitude', NEW.incident_location -> 'longitude',
                    COALESCE(NEW.incident_location -> 'label', '""'::JSONB)
                ) END,
                NEW.dnt_class
            )::TEXT, 'UTF8')), 'hex') THEN
            RAISE EXCEPTION 'recorded revision checksum does not match immutable source content'
                USING ERRCODE = 'MI047';
        END IF;
    ELSIF TG_TABLE_NAME = 'recorded_feed_observation' THEN
        EXECUTE pg_catalog.format(
            'SELECT available_at FROM %I.recorded_feed_revision '
            'WHERE feed_id=$1 AND upstream_event_id=$2 AND upstream_revision_id=$3',
            TG_TABLE_SCHEMA
        ) INTO revision_available_at
        USING NEW.feed_id, NEW.upstream_event_id, NEW.upstream_revision_id;
        IF NEW.captured_at < revision_available_at THEN
            RAISE EXCEPTION 'recorded observation capture cannot precede source availability'
                USING ERRCODE = 'MI047';
        END IF;
    ELSIF TG_TABLE_NAME = 'feed_quality_report' THEN
        IF EXISTS (
            SELECT 1 FROM pg_catalog.jsonb_array_elements(NEW.false_positive_item_ids) AS item(value)
             WHERE pg_catalog.jsonb_typeof(value) <> 'string'
        ) THEN
            RAISE EXCEPTION 'false-positive ids must contain only strings' USING ERRCODE = 'MI047';
        END IF;
        EXECUTE pg_catalog.format(
            'SELECT EXISTS (SELECT 1 FROM pg_catalog.jsonb_array_elements_text($1) '
            'AS item(value) GROUP BY value HAVING pg_catalog.count(*) > 1 '
            'OR NOT %I.phase88_nonblank(value))', TG_TABLE_SCHEMA
        ) INTO invalid_text USING NEW.false_positive_item_ids;
        IF invalid_text THEN
            RAISE EXCEPTION 'false-positive ids must be unique and non-empty'
                USING ERRCODE = 'MI047';
        END IF;
    ELSIF TG_TABLE_NAME = 'smtp_drill_result' THEN
        EXECUTE pg_catalog.format(
            'SELECT attempted_at, operator, send_claim_sha256, send_lease_expires_at '
            'FROM %I.smtp_drill_attempt WHERE drill_id=$1 FOR UPDATE',
            TG_TABLE_SCHEMA
        ) INTO attempt_time, attempt_operator, attempt_claim_sha256, attempt_lease_expires_at
        USING NEW.drill_id;
        IF NEW.completed_at < attempt_time THEN
            RAISE EXCEPTION 'SMTP drill result cannot precede its attempt' USING ERRCODE = 'MI047';
        END IF;
        IF NEW.completed_by <> attempt_operator THEN
            RAISE EXCEPTION 'SMTP drill result actor must own its attempt' USING ERRCODE = 'MI047';
        END IF;
        IF NEW.completion_kind = 'sender' THEN
            active_send_claim := pg_catalog.current_setting('mip.smtp_send_claim', TRUE);
            active_send_drill := pg_catalog.current_setting('mip.smtp_send_drill', TRUE);
            IF active_send_claim IS NULL OR active_send_claim = ''
                OR active_send_drill IS DISTINCT FROM NEW.drill_id
                OR pg_catalog.encode(pg_catalog.sha256(
                    pg_catalog.convert_to(active_send_claim, 'UTF8')
                ), 'hex') <> attempt_claim_sha256 THEN
                RAISE EXCEPTION 'SMTP sender result requires its active plaintext send claim'
                    USING ERRCODE = 'MI047';
            END IF;
        END IF;
        IF NEW.completion_kind = 'reconciliation' AND NOT NEW.attended_takeover
            AND pg_catalog.statement_timestamp() < attempt_lease_expires_at THEN
            RAISE EXCEPTION 'SMTP drill send lease is still live; reconciliation refused'
                USING ERRCODE = 'MI047';
        END IF;
    END IF;
    RETURN NEW;
END;
$_$;


--
-- Name: reject_identity_repair_mutation(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.reject_identity_repair_mutation() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    RAISE EXCEPTION '% is append-only; % is prohibited', TG_TABLE_NAME, TG_OP;
END;
$$;


--
-- Name: render_transition_legal(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.render_transition_legal() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
DECLARE
    legal render_status[];
BEGIN
    IF NEW.status = OLD.status THEN
        RETURN NEW;
    END IF;
    legal := CASE OLD.status
        WHEN 'draft' THEN
            CASE WHEN OLD.kind = 'alert'
                 THEN ARRAY['review_pending', 'review_passed']::render_status[]
                 ELSE ARRAY['review_pending']::render_status[]
            END
        WHEN 'review_pending' THEN ARRAY['review_passed', 'draft']::render_status[]
        WHEN 'review_passed' THEN ARRAY['delivered']::render_status[]
        WHEN 'delivered' THEN ARRAY['actioned', 'dismissed']::render_status[]
        ELSE ARRAY[]::render_status[]
    END;
    IF NOT (NEW.status = ANY (legal)) THEN
        RAISE EXCEPTION '% -> % is not a legal render transition (Tech §6)',
            OLD.status, NEW.status USING ERRCODE = 'MI004';
    END IF;
    RETURN NEW;
END;
$$;


--
-- Name: research_relationship_write_allowed(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.research_relationship_write_allowed() RETURNS boolean
    LANGUAGE sql STABLE
    SET search_path TO 'pg_catalog'
    AS $$
    SELECT pg_catalog.pg_has_role(session_user,'research_relationship_writer','MEMBER')
        OR EXISTS (
            SELECT 1 FROM pg_catalog.pg_database db
              JOIN pg_catalog.pg_roles owner ON owner.oid=db.datdba
             WHERE db.datname=pg_catalog.current_database()
               AND pg_catalog.pg_has_role(session_user,owner.oid,'MEMBER'));
$$;


--
-- Name: research_run_profile_owner(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.research_run_profile_owner() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO '$user', 'public'
    AS $$
BEGIN
    IF NEW.profile_id IS NULL THEN
        RETURN NEW;
    END IF;
    IF NOT EXISTS (
        SELECT 1
          FROM person_profile profile
         WHERE profile.profile_id=NEW.profile_id
           AND profile.household_id=NEW.household_id
           AND profile.person_id=NEW.person_id
    ) THEN
        RAISE EXCEPTION 'research run profile must own its person and household'
            USING ERRCODE='MI283';
    END IF;
    RETURN NEW;
END;
$$;


--
-- Name: slot_born_unknown(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.slot_born_unknown() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    IF NEW.state <> 'UNKNOWN' THEN
        RAISE EXCEPTION
            'slot %.% must be created UNKNOWN; resolution is the resolver''s job (F2.6)',
            NEW.household_id, NEW.slot_name USING ERRCODE = 'MI003';
    END IF;
    IF NEW.resolved_by IS NOT NULL OR NEW.research_contributed THEN
        RAISE EXCEPTION
            'slot %.% is created unresolved; resolved_by/research_contributed are set on resolve',
            NEW.household_id, NEW.slot_name USING ERRCODE = 'MI003';
    END IF;
    RETURN NEW;
END;
$$;


--
-- Name: slot_monotone(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.slot_monotone() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    IF OLD.state <> 'UNKNOWN' AND NEW.state <> OLD.state
       AND current_setting('mip.allow_slot_correction', TRUE) IS DISTINCT FROM 'on' THEN
        RAISE EXCEPTION
            'slot %.% is already resolved %; transitions are monotone (UNKNOWN -> resolved)',
            OLD.household_id, OLD.slot_name, OLD.state USING ERRCODE = 'MI003';
    END IF;
    IF OLD.research_contributed AND NOT NEW.research_contributed THEN
        RAISE EXCEPTION
            'slot %.%: research_contributed is sticky TRUE, in any order (Tech §2)',
            OLD.household_id, OLD.slot_name USING ERRCODE = 'MI003';
    END IF;
    IF NOT NEW.applicable AND NEW.state <> 'UNKNOWN' THEN
        RAISE EXCEPTION 'slot %.% is not applicable to this household',
            OLD.household_id, OLD.slot_name USING ERRCODE = 'MI007';
    END IF;
    IF NEW.resolved_by = 'research' THEN
        NEW.research_contributed := TRUE;
    END IF;
    RETURN NEW;
END;
$$;


--
-- Name: slot_profile_fact_owner(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.slot_profile_fact_owner() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO '$user', 'public'
    AS $$
DECLARE fact_person TEXT; fact_household TEXT; fact_body JSONB;
BEGIN
    IF NEW.fact_ref IS NULL THEN RETURN NEW; END IF;
    SELECT person_id, household_id, body INTO fact_person, fact_household, fact_body
      FROM fact WHERE fact_id=NEW.fact_ref;
    IF NOT FOUND OR fact_household IS DISTINCT FROM NEW.household_id THEN
        RAISE EXCEPTION 'slot fact must belong to the same household' USING ERRCODE='MI283';
    END IF;
    IF fact_person IS NOT DISTINCT FROM NEW.person_id THEN RETURN NEW; END IF;
    -- Evaluation sandboxes and the old one-person pre-gate setup path have no
    -- PersonProfile yet. Their one legacy household research surface legitimately wrote
    -- personless facts; the repository has already selected and preserved this slot's
    -- exact person owner. Do not manufacture a profile simply to preserve that
    -- byte-compatible path. A multi-person household does *not* receive this escape
    -- hatch, and once any profile exists the structural cross-profile rail below is
    -- absolute.
    IF fact_person IS NULL
       AND NOT EXISTS (
           SELECT 1 FROM person_profile profile WHERE profile.household_id=NEW.household_id
       )
       AND (SELECT count(*) FROM person WHERE household_id=NEW.household_id)=1
    THEN
        RETURN NEW;
    END IF;
    IF fact_person IS NULL
       AND jsonb_typeof(fact_body->'joint_instrument_person_ids')='array'
       AND (fact_body->'joint_instrument_person_ids') ? NEW.person_id
    THEN
        RETURN NEW;
    END IF;
    RAISE EXCEPTION 'one profile evidence cannot resolve another profile slot' USING ERRCODE='MI283';
END;
$$;


--
-- Name: slot_superseded_profile_frozen(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.slot_superseded_profile_frozen() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO '$user', 'public'
    AS $$
BEGIN
    IF NEW.person_id IS NULL THEN RETURN NEW; END IF;
    IF EXISTS (
        SELECT 1
          FROM person_profile profile
          JOIN person_profile_supersession lineage
            ON lineage.superseded_profile_id = profile.profile_id
         WHERE profile.household_id = NEW.household_id
           AND profile.person_id = NEW.person_id
    ) THEN
        RAISE EXCEPTION 'a superseded person profile admits no new slot resolution'
            USING ERRCODE='MI283';
    END IF;
    RETURN NEW;
END;
$$;


--
-- Name: source_canonical_json(jsonb); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.source_canonical_json(document jsonb) RETURNS text
    LANGUAGE plpgsql IMMUTABLE
    SET search_path TO '$user', 'public'
    AS $$
DECLARE rendered TEXT;
DECLARE numeric_value NUMERIC;
BEGIN
    CASE pg_catalog.jsonb_typeof(document)
    WHEN 'object' THEN
        SELECT '{' || coalesce(pg_catalog.string_agg(
            pg_catalog.to_jsonb(entry.key)::TEXT || ':' || source_canonical_json(entry.value),
            ',' ORDER BY entry.key COLLATE "C"
        ), '') || '}' INTO rendered
          FROM pg_catalog.jsonb_each(document) entry;
    WHEN 'array' THEN
        SELECT '[' || coalesce(pg_catalog.string_agg(
            source_canonical_json(entry.value), ',' ORDER BY entry.ordinality
        ), '') || ']' INTO rendered
          FROM pg_catalog.jsonb_array_elements(document) WITH ORDINALITY entry(value, ordinality);
    WHEN 'number' THEN
        numeric_value := (document #>> '{}')::NUMERIC;
        IF numeric_value = 0 THEN
            rendered := '0';
        ELSE
            rendered := numeric_value::TEXT;
            IF pg_catalog.strpos(rendered,'.') > 0 THEN
                rendered := pg_catalog.rtrim(pg_catalog.rtrim(rendered,'0'),'.');
            END IF;
        END IF;
    ELSE
        rendered := document::TEXT;
    END CASE;
    RETURN rendered;
END;
$$;


--
-- Name: source_chassis_history_immutable(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.source_chassis_history_immutable() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog'
    AS $$
BEGIN
    RAISE EXCEPTION 'source chassis history is append-only' USING ERRCODE = 'MI044';
END;
$$;


--
-- Name: source_checkpoint_document_valid(jsonb); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.source_checkpoint_document_valid(document jsonb) RETURNS boolean
    LANGUAGE sql IMMUTABLE
    SET search_path TO '$user', 'public'
    AS $$
    SELECT source_json_exact_keys(document,ARRAY[
        'replay_id','source_id','evidence_scope','generation','watermark','effective_cutoff',
        'overlap_start','artifact_checksum','schema_fingerprint','advanced_at'
    ])
    AND source_json_nonblank_string(document->'replay_id')
    AND source_json_nonblank_string(document->'source_id')
    AND pg_catalog.jsonb_typeof(document->'evidence_scope')='string'
    AND document->>'evidence_scope' IN ('fixture','shadow','production')
    AND source_json_nonblank_string(document->'watermark')
    AND source_json_lower_hex(document->'artifact_checksum',64)
    AND source_json_lower_hex(document->'schema_fingerprint',64)
    AND pg_catalog.jsonb_typeof(document->'generation')='number'
    AND (document->>'generation')::NUMERIC=pg_catalog.trunc((document->>'generation')::NUMERIC)
    AND source_json_timestamp_valid(document->'effective_cutoff',FALSE)
    AND source_json_timestamp_valid(document->'overlap_start',FALSE)
    AND source_json_timestamp_valid(document->'advanced_at',FALSE);
$$;


--
-- Name: source_checkpoint_guard(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.source_checkpoint_guard() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog'
    AS $_$
DECLARE valid_replay BOOLEAN;
DECLARE checkpoint_exists BOOLEAN;
BEGIN
    IF TG_OP='INSERT' AND NEW.generation<>1 THEN
        EXECUTE pg_catalog.format(
            'SELECT EXISTS (SELECT 1 FROM %I.%I WHERE source_id=$1 AND evidence_scope=$2)',
            TG_TABLE_SCHEMA,TG_TABLE_NAME
        ) INTO checkpoint_exists USING NEW.source_id,NEW.evidence_scope;
        IF NOT checkpoint_exists THEN
            RAISE EXCEPTION 'initial source checkpoint generation must be exactly 1'
                USING ERRCODE='MI044';
        END IF;
    END IF;
    IF TG_OP = 'UPDATE' AND (
        ROW(NEW.source_id, NEW.evidence_scope) IS DISTINCT FROM
        ROW(OLD.source_id, OLD.evidence_scope)
        OR NEW.generation <> OLD.generation + 1
    ) THEN
        RAISE EXCEPTION 'source checkpoint generation compare-and-set failed'
            USING ERRCODE = 'MI044';
    END IF;
    EXECUTE pg_catalog.format(
        'SELECT EXISTS ('
        'SELECT 1 FROM %I.source_replay r '
        'JOIN %I.source_mapping_proposal p ON p.mapping_id = r.mapping_id '
        'JOIN %I.source_mapping_approval a ON a.mapping_id = p.mapping_id '
        'WHERE r.replay_id = $1 AND r.source_id = $2 AND r.evidence_scope = $3 '
        'AND r.artifact_checksum = $4 AND r.effective_cutoff = $5 '
        'AND r.schema_fingerprint = $6 AND r.state = ''complete'' '
        'AND r.schema_fingerprint = p.schema_fingerprint)'
        , TG_TABLE_SCHEMA, TG_TABLE_SCHEMA, TG_TABLE_SCHEMA
    ) INTO valid_replay USING NEW.replay_id, NEW.source_id, NEW.evidence_scope,
        NEW.artifact_checksum, NEW.effective_cutoff, NEW.schema_fingerprint;
    IF NOT valid_replay THEN
        RAISE EXCEPTION 'checkpoint requires a completed approved schema-matched replay'
            USING ERRCODE = 'MI044';
    END IF;
    RETURN NEW;
END;
$_$;


--
-- Name: source_complete_replay(name, text, jsonb, jsonb, jsonb, jsonb); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.source_complete_replay(source_schema name, claim_token text, complete_json jsonb, observations_json jsonb, quarantines_json jsonb, checkpoint_json jsonb DEFAULT NULL::jsonb) RETURNS void
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog'
    AS $_$
DECLARE installed BOOLEAN;
DECLARE expected_owner OID;
DECLARE schema_oid OID;
DECLARE schema_owner OID;
DECLARE canonicalized BIGINT;
DECLARE observation_rows BIGINT;
DECLARE quarantine_rows BIGINT;
DECLARE ordinals_unique BOOLEAN;
DECLARE collisions_valid BOOLEAN;
DECLARE changed BIGINT;
DECLARE current_replay RECORD;
DECLARE checkpoint_generation BIGINT;
DECLARE documents_valid BOOLEAN;
BEGIN
    IF claim_token !~ '^[0-9a-f]{64}$' THEN RAISE EXCEPTION 'invalid replay claim token'; END IF;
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
            'source_chassis_installation','source_replay','source_observation',
            'source_observation_occurrence','source_quarantine','source_checkpoint',
            'source_mapping_proposal','source_mapping_approval'
         ) AND relowner=expected_owner
    ) <> 8 THEN
        RAISE EXCEPTION 'unmanaged or incorrectly owned source chassis schema';
    END IF;
    EXECUTE pg_catalog.format(
        'SELECT EXISTS (SELECT 1 FROM %I.source_chassis_installation '
        'WHERE schema_name=$1 AND marker=''MIP_MANAGED_SCHEMA:phase82:v1'')', source_schema
    ) INTO installed USING source_schema;
    IF NOT installed THEN RAISE EXCEPTION 'unmanaged source chassis schema'; END IF;
    IF pg_catalog.jsonb_typeof(observations_json)<>'array'
       OR pg_catalog.jsonb_typeof(quarantines_json)<>'array'
       OR pg_catalog.jsonb_typeof(complete_json)<>'object' THEN
        RAISE EXCEPTION 'source replay completion documents have invalid shape';
    END IF;
    EXECUTE pg_catalog.format(
        'SELECT %I.source_replay_document_valid($1) '
        'AND NOT EXISTS (SELECT 1 FROM pg_catalog.jsonb_array_elements($2) item '
        ' WHERE NOT %I.source_observation_document_valid(item)) '
        'AND NOT EXISTS (SELECT 1 FROM pg_catalog.jsonb_array_elements($3) item '
        ' WHERE NOT %I.source_quarantine_document_valid(item)) '
        'AND ($4 IS NULL OR %I.source_checkpoint_document_valid($4))',
        source_schema,source_schema,source_schema,source_schema
    ) INTO documents_valid USING complete_json,observations_json,quarantines_json,checkpoint_json;
    IF NOT documents_valid THEN
        RAISE EXCEPTION 'source replay completion documents have invalid shape';
    END IF;
    EXECUTE pg_catalog.format(
        'SELECT * FROM %I.source_replay WHERE replay_id=$1 FOR UPDATE', source_schema
    ) INTO current_replay USING complete_json->>'replay_id';
    IF current_replay IS NULL OR current_replay.state<>'running'
       OR current_replay.claim_token_hash<>pg_catalog.encode(pg_catalog.sha256(
            pg_catalog.convert_to(claim_token,'UTF8')),'hex')
       OR current_replay.lease_expires_at<pg_catalog.clock_timestamp()
       OR ROW(current_replay.replay_id,current_replay.source_id,current_replay.mapping_id,
              current_replay.artifact_checksum,current_replay.parser_version,
              current_replay.mapping_version,current_replay.effective_cutoff,
              current_replay.evidence_scope::TEXT,current_replay.schema_fingerprint,
              current_replay.started_at,current_replay.lease_expires_at,current_replay.attempt)
          IS DISTINCT FROM
          ROW(complete_json->>'replay_id',complete_json->>'source_id',
              complete_json->>'mapping_id',complete_json->'key'->>'artifact_checksum',
              complete_json->'key'->>'parser_version',
              complete_json->'key'->>'mapping_version',
              (complete_json->'key'->>'effective_cutoff')::TIMESTAMPTZ,
              complete_json->'key'->>'evidence_scope',complete_json->>'schema_fingerprint',
              (complete_json->>'started_at')::TIMESTAMPTZ,
              (complete_json->>'lease_expires_at')::TIMESTAMPTZ,
              (complete_json->>'attempt')::BIGINT)
    THEN
        RAISE EXCEPTION 'completion document does not match the current locked replay claim';
    END IF;
    IF checkpoint_json IS NOT NULL THEN
        checkpoint_generation := (checkpoint_json->>'generation')::BIGINT;
        IF checkpoint_generation<1 OR
           ROW(checkpoint_json->>'replay_id',checkpoint_json->>'source_id',
               checkpoint_json->>'evidence_scope',checkpoint_json->>'artifact_checksum',
               (checkpoint_json->>'effective_cutoff')::TIMESTAMPTZ,
               checkpoint_json->>'schema_fingerprint')
           IS DISTINCT FROM
           ROW(current_replay.replay_id,current_replay.source_id,
               current_replay.evidence_scope::TEXT,current_replay.artifact_checksum,
               current_replay.effective_cutoff,current_replay.schema_fingerprint)
        THEN
            RAISE EXCEPTION 'checkpoint does not match the current locked replay claim';
        END IF;
    END IF;
    IF complete_json->>'state' NOT IN ('complete','failed') THEN
        RAISE EXCEPTION 'source replay completion state must be terminal';
    END IF;
    IF complete_json->>'state'='failed' AND (
        pg_catalog.jsonb_array_length(observations_json)<>0
        OR pg_catalog.jsonb_array_length(quarantines_json)<>0
        OR checkpoint_json IS NOT NULL
        OR complete_json->>'completed_at' IS NOT NULL
    ) THEN
        RAISE EXCEPTION 'failed source replay cannot commit children or checkpoint';
    END IF;
    IF complete_json->>'state'='complete' AND complete_json->>'completed_at' IS NULL THEN
        RAISE EXCEPTION 'completed source replay requires a completion time';
    END IF;
    observation_rows := pg_catalog.jsonb_array_length(observations_json);
    quarantine_rows := pg_catalog.jsonb_array_length(quarantines_json);
    SELECT count(*)=count(DISTINCT ordinal) INTO ordinals_unique FROM (
        SELECT (value->>'row_ordinal')::BIGINT AS ordinal
          FROM pg_catalog.jsonb_array_elements(observations_json)
        UNION ALL
        SELECT (value->>'row_ordinal')::BIGINT
          FROM pg_catalog.jsonb_array_elements(quarantines_json)
    ) ordinals;
    IF NOT ordinals_unique THEN
        RAISE EXCEPTION 'source replay row ordinal occurs more than once';
    END IF;
    PERFORM pg_catalog.set_config('mip.source_completion_guard', claim_token, TRUE);
    EXECUTE pg_catalog.format(
        'INSERT INTO %I.source_observation '
        '(observation_id,replay_id,source_id,source_record_id,artifact_checksum,row_ordinal,'
        'mapping_version,evidence_scope,canonical_fields,observed_at) '
        'SELECT x.observation_id,x.replay_id,x.source_id,x.source_record_id,x.artifact_checksum,'
        'x.row_ordinal,x.mapping_version,x.evidence_scope::%I.evidence_scope,x.canonical_fields,'
        'x.observed_at FROM pg_catalog.jsonb_to_recordset($1) AS x('
        'observation_id TEXT,replay_id TEXT,source_id TEXT,source_record_id TEXT,'
        'artifact_checksum TEXT,row_ordinal BIGINT,mapping_version TEXT,evidence_scope TEXT,'
        'canonical_fields JSONB,observed_at TIMESTAMPTZ) ON CONFLICT (observation_id) DO NOTHING',
        source_schema, source_schema
    ) USING observations_json;
    GET DIAGNOSTICS canonicalized = ROW_COUNT;
    EXECUTE pg_catalog.format(
        'SELECT NOT EXISTS ('
        'SELECT 1 FROM pg_catalog.jsonb_to_recordset($1) AS x('
        'observation_id TEXT,replay_id TEXT,source_id TEXT,source_record_id TEXT,'
        'artifact_checksum TEXT,row_ordinal BIGINT,mapping_version TEXT,evidence_scope TEXT,'
        'canonical_fields JSONB,observed_at TIMESTAMPTZ) '
        'JOIN %I.source_observation o USING (observation_id) WHERE '
        'ROW(o.source_id,o.source_record_id,o.mapping_version,o.evidence_scope::TEXT,'
        'o.canonical_fields,o.observed_at) IS DISTINCT FROM '
        'ROW(x.source_id,x.source_record_id,x.mapping_version,x.evidence_scope,'
        'x.canonical_fields,x.observed_at))', source_schema
    ) INTO collisions_valid USING observations_json;
    IF NOT collisions_valid THEN
        RAISE EXCEPTION 'source observation identity collision has different content';
    END IF;
    EXECUTE pg_catalog.format(
        'INSERT INTO %I.source_observation_occurrence '
        '(replay_id,row_ordinal,observation_id,source_id,artifact_checksum,mapping_version,evidence_scope) '
        'SELECT x.replay_id,x.row_ordinal,x.observation_id,x.source_id,x.artifact_checksum,'
        'x.mapping_version,x.evidence_scope::%I.evidence_scope '
        'FROM pg_catalog.jsonb_to_recordset($1) AS x('
        'observation_id TEXT,replay_id TEXT,source_id TEXT,source_record_id TEXT,'
        'artifact_checksum TEXT,row_ordinal BIGINT,mapping_version TEXT,evidence_scope TEXT,'
        'canonical_fields JSONB,observed_at TIMESTAMPTZ)', source_schema, source_schema
    ) USING observations_json;
    EXECUTE pg_catalog.format(
        'INSERT INTO %I.source_quarantine '
        '(replay_id,source_id,artifact_checksum,mapping_version,evidence_scope,row_ordinal,'
        'reason,source_record_token) SELECT x.replay_id,x.source_id,x.artifact_checksum,'
        'x.mapping_version,x.evidence_scope::%I.evidence_scope,x.row_ordinal,'
        'x.reason::%I.source_quarantine_reason,x.source_record_token '
        'FROM pg_catalog.jsonb_to_recordset($1) AS x(replay_id TEXT,source_id TEXT,'
        'artifact_checksum TEXT,mapping_version TEXT,evidence_scope TEXT,row_ordinal BIGINT,'
        'reason TEXT,source_record_token TEXT)',
        source_schema, source_schema, source_schema
    ) USING quarantines_json;
    complete_json := pg_catalog.jsonb_set(complete_json,'{received_count}',
        pg_catalog.to_jsonb(observation_rows+quarantine_rows));
    complete_json := pg_catalog.jsonb_set(complete_json,'{parsed_count}',
        pg_catalog.to_jsonb(observation_rows+quarantine_rows));
    complete_json := pg_catalog.jsonb_set(complete_json,'{quarantined_count}',
        pg_catalog.to_jsonb(quarantine_rows));
    complete_json := pg_catalog.jsonb_set(complete_json,'{canonicalized_count}',
        pg_catalog.to_jsonb(canonicalized));
    complete_json := pg_catalog.jsonb_set(complete_json,'{deduplicated_count}',
        pg_catalog.to_jsonb(observation_rows-canonicalized));
    EXECUTE pg_catalog.format(
        'UPDATE %I.source_replay SET state=($1->>''state'')::%I.source_replay_state, '
        'received_count=($1->>''received_count'')::BIGINT, '
        'parsed_count=($1->>''parsed_count'')::BIGINT, '
        'quarantined_count=($1->>''quarantined_count'')::BIGINT, '
        'canonicalized_count=($1->>''canonicalized_count'')::BIGINT, '
        'deduplicated_count=($1->>''deduplicated_count'')::BIGINT, '
        'schema_fingerprint=$1->>''schema_fingerprint'', '
        'completed_at=($1->>''completed_at'')::TIMESTAMPTZ, replay_json=$1 '
        'WHERE replay_id=($1->>''replay_id'') '
        'AND claim_token_hash=pg_catalog.encode(pg_catalog.sha256('
        'pg_catalog.convert_to($2,''UTF8'')),''hex'') '
        'AND lease_expires_at >= pg_catalog.clock_timestamp()',
        source_schema, source_schema
    ) USING complete_json, claim_token;
    GET DIAGNOSTICS changed = ROW_COUNT;
    IF changed<>1 THEN RAISE EXCEPTION 'unknown or expired source replay claim'; END IF;
    IF checkpoint_json IS NOT NULL THEN
        IF checkpoint_generation=1 THEN
            EXECUTE pg_catalog.format(
                'INSERT INTO %I.source_checkpoint '
                '(replay_id,source_id,evidence_scope,generation,watermark,effective_cutoff,'
                'overlap_start,artifact_checksum,schema_fingerprint,advanced_at) '
                'VALUES ($1->>''replay_id'',$1->>''source_id'',($1->>''evidence_scope'')::%I.evidence_scope,'
                '1,$1->>''watermark'',($1->>''effective_cutoff'')::TIMESTAMPTZ,'
                '($1->>''overlap_start'')::TIMESTAMPTZ,$1->>''artifact_checksum'','
                '$1->>''schema_fingerprint'',($1->>''advanced_at'')::TIMESTAMPTZ) '
                'ON CONFLICT (source_id,evidence_scope) DO NOTHING',
                source_schema, source_schema
            ) USING checkpoint_json;
        ELSE
            EXECUTE pg_catalog.format(
                'UPDATE %I.source_checkpoint SET replay_id=$1->>''replay_id'','
                'generation=($1->>''generation'')::BIGINT,watermark=$1->>''watermark'','
                'effective_cutoff=($1->>''effective_cutoff'')::TIMESTAMPTZ,'
                'overlap_start=($1->>''overlap_start'')::TIMESTAMPTZ,'
                'artifact_checksum=$1->>''artifact_checksum'','
                'schema_fingerprint=$1->>''schema_fingerprint'','
                'advanced_at=($1->>''advanced_at'')::TIMESTAMPTZ '
                'WHERE source_id=$1->>''source_id'' '
                'AND evidence_scope=($1->>''evidence_scope'')::%I.evidence_scope '
                'AND generation=($1->>''generation'')::BIGINT-1',
                source_schema, source_schema
            ) USING checkpoint_json;
        END IF;
        GET DIAGNOSTICS changed = ROW_COUNT;
        IF changed<>1 THEN RAISE EXCEPTION 'source checkpoint compare-and-set failed'; END IF;
    END IF;
END;
$_$;


--
-- Name: source_field_profile_document_valid(jsonb); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.source_field_profile_document_valid(document jsonb) RETURNS boolean
    LANGUAGE sql IMMUTABLE
    SET search_path TO '$user', 'public'
    AS $$
    SELECT source_json_exact_keys(document,ARRAY[
        'path','types','null_count','fill_count','fill_rate','cardinality_band',
        'duplicate_rate','duplicate_rate_lower_bound','duplicate_rate_upper_bound',
        'candidate_key_unique','time_min','time_max','redacted_samples'
    ])
    AND source_json_nonblank_string(document->'path')
    AND source_json_string_array(document->'types')
    AND pg_catalog.jsonb_typeof(document->'null_count')='number'
    AND pg_catalog.jsonb_typeof(document->'fill_count')='number'
    AND pg_catalog.jsonb_typeof(document->'fill_rate')='number'
    AND pg_catalog.jsonb_typeof(document->'cardinality_band')='string'
    AND document->>'cardinality_band' IN ('zero','one','few','many','high')
    AND pg_catalog.jsonb_typeof(document->'duplicate_rate') IN ('number','null')
    AND pg_catalog.jsonb_typeof(document->'duplicate_rate_lower_bound')='number'
    AND pg_catalog.jsonb_typeof(document->'duplicate_rate_upper_bound')='number'
    AND pg_catalog.jsonb_typeof(document->'candidate_key_unique')='boolean'
    AND source_json_timestamp_valid(document->'time_min',TRUE)
    AND source_json_timestamp_valid(document->'time_max',TRUE)
    AND source_json_string_array(document->'redacted_samples')
    AND (document->>'null_count')::NUMERIC=pg_catalog.trunc((document->>'null_count')::NUMERIC)
    AND (document->>'fill_count')::NUMERIC=pg_catalog.trunc((document->>'fill_count')::NUMERIC)
    AND (document->>'null_count')::NUMERIC>=0 AND (document->>'fill_count')::NUMERIC>=0
    AND (document->>'fill_rate')::NUMERIC BETWEEN 0 AND 1
    AND (document->>'duplicate_rate_lower_bound')::NUMERIC BETWEEN 0 AND 1
    AND (document->>'duplicate_rate_upper_bound')::NUMERIC BETWEEN 0 AND 1
    AND (document->>'duplicate_rate_lower_bound')::NUMERIC
        <= (document->>'duplicate_rate_upper_bound')::NUMERIC
    AND (pg_catalog.jsonb_typeof(document->'duplicate_rate')='null' OR (
        (document->>'duplicate_rate')::NUMERIC=(document->>'duplicate_rate_lower_bound')::NUMERIC
        AND (document->>'duplicate_rate')::NUMERIC=(document->>'duplicate_rate_upper_bound')::NUMERIC
    ));
$$;


--
-- Name: source_json_exact_keys(jsonb, text[]); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.source_json_exact_keys(document jsonb, expected text[]) RETURNS boolean
    LANGUAGE sql IMMUTABLE
    SET search_path TO 'pg_catalog'
    AS $$
    SELECT pg_catalog.jsonb_typeof(document)='object'
       AND (SELECT pg_catalog.array_agg(key ORDER BY key COLLATE "C")
              FROM pg_catalog.jsonb_object_keys(document) key)
           = (SELECT pg_catalog.array_agg(key ORDER BY key COLLATE "C")
                FROM pg_catalog.unnest(expected) key);
$$;


--
-- Name: source_json_lower_hex(jsonb, integer); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.source_json_lower_hex(document jsonb, exact_length integer) RETURNS boolean
    LANGUAGE sql IMMUTABLE
    SET search_path TO 'pg_catalog'
    AS $_$
    SELECT pg_catalog.jsonb_typeof(document)='string'
       AND pg_catalog.length(document #>> '{}')=exact_length
       AND (document #>> '{}') ~ '^[0-9a-f]+$';
$_$;


--
-- Name: source_json_nonblank_string(jsonb); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.source_json_nonblank_string(document jsonb) RETURNS boolean
    LANGUAGE sql IMMUTABLE
    SET search_path TO 'pg_catalog'
    AS $$
    SELECT pg_catalog.jsonb_typeof(document)='string'
       AND pg_catalog.btrim(
           document #>> '{}',
           U&'\0009\000A\000B\000C\000D\0020\0085\00A0\1680' ||
           U&'\2000\2001\2002\2003\2004\2005\2006\2007\2008\2009\200A' ||
           U&'\2028\2029\202F\205F\3000'
       )<>'';
$$;


--
-- Name: source_json_string_array(jsonb); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.source_json_string_array(document jsonb) RETURNS boolean
    LANGUAGE sql IMMUTABLE
    SET search_path TO 'pg_catalog'
    AS $$
    SELECT pg_catalog.jsonb_typeof(document)='array' AND NOT EXISTS (
        SELECT 1 FROM pg_catalog.jsonb_array_elements(document) item
         WHERE pg_catalog.jsonb_typeof(item)<>'string'
    );
$$;


--
-- Name: source_json_string_map(jsonb, boolean); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.source_json_string_map(document jsonb, nullable_values boolean) RETURNS boolean
    LANGUAGE sql IMMUTABLE
    SET search_path TO 'pg_catalog'
    AS $$
    SELECT pg_catalog.jsonb_typeof(document)='object' AND NOT EXISTS (
        SELECT 1 FROM pg_catalog.jsonb_each(document) item
         WHERE pg_catalog.jsonb_typeof(item.value)<>'string'
           AND NOT (nullable_values AND pg_catalog.jsonb_typeof(item.value)='null')
    );
$$;


--
-- Name: source_json_timestamp_valid(jsonb, boolean); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.source_json_timestamp_valid(document jsonb, nullable_value boolean) RETURNS boolean
    LANGUAGE plpgsql IMMUTABLE
    SET search_path TO 'pg_catalog'
    AS $_$
DECLARE parsed TIMESTAMPTZ;
DECLARE rendered TEXT;
BEGIN
    IF pg_catalog.jsonb_typeof(document)='null' THEN RETURN nullable_value; END IF;
    IF pg_catalog.jsonb_typeof(document)<>'string' THEN RETURN FALSE; END IF;
    rendered := document #>> '{}';
    IF rendered ~ '\.[0-9]{7,}'
       OR rendered !~ '(Z|[+-][0-9]{2}(:[0-9]{2})?)$' THEN
        RETURN FALSE;
    END IF;
    parsed := rendered::TIMESTAMPTZ;
    RETURN parsed IS NOT NULL;
EXCEPTION WHEN OTHERS THEN
    RETURN FALSE;
END;
$_$;


--
-- Name: source_mapping_approval_audit(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.source_mapping_approval_audit() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog'
    AS $_$
BEGIN
    EXECUTE pg_catalog.format(
        'INSERT INTO %I.audit (actor, action, object_kind, object_id) '
        'VALUES ($1, $2, $3, $4)',
        TG_TABLE_SCHEMA
    ) USING NEW.actor, 'approve_source_mapping', 'source_mapping_approval', NEW.approval_id;
    RETURN NULL;
END;
$_$;


--
-- Name: source_mapping_approval_guard(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.source_mapping_approval_guard() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'pg_catalog'
    AS $$
DECLARE allowed BOOLEAN;
BEGIN
    EXECUTE pg_catalog.format('SELECT %I.mapping_approval_authority_allowed()', TG_TABLE_SCHEMA)
       INTO allowed;
    IF NOT allowed THEN
        RAISE EXCEPTION 'mapping approval requires separate least-privilege mapping authority'
            USING ERRCODE='42501';
    END IF;
    NEW.actor := session_user;
    NEW.approved_at := pg_catalog.clock_timestamp();
    RETURN NEW;
END;
$$;


--
-- Name: source_mapping_document_valid(jsonb); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.source_mapping_document_valid(document jsonb) RETURNS boolean
    LANGUAGE sql IMMUTABLE
    SET search_path TO '$user', 'public'
    AS $$
    SELECT source_json_exact_keys(document,ARRAY[
        'mapping_id','source_id','evidence_scope','version','schema_fingerprint',
        'parser_version','profile_checksum','fields','state_paths','product_paths',
        'identity_paths','time_paths','prohibited_paths','state_values','product_values',
        'proposal_checksum','proposed_at'
    ])
    AND source_json_nonblank_string(document->'mapping_id')
    AND source_json_nonblank_string(document->'source_id')
    AND pg_catalog.jsonb_typeof(document->'evidence_scope')='string'
    AND document->>'evidence_scope' IN ('fixture','shadow','production')
    AND source_json_nonblank_string(document->'version')
    AND source_json_lower_hex(document->'schema_fingerprint',64)
    AND source_json_nonblank_string(document->'parser_version')
    AND source_json_lower_hex(document->'profile_checksum',64)
    AND source_json_string_map(document->'fields',TRUE)
    AND source_json_string_array(document->'state_paths')
    AND source_json_string_array(document->'product_paths')
    AND source_json_string_array(document->'identity_paths')
    AND source_json_string_array(document->'time_paths')
    AND source_json_string_array(document->'prohibited_paths')
    AND source_json_string_map(document->'state_values',FALSE)
    AND source_json_string_map(document->'product_values',FALSE)
    AND source_json_lower_hex(document->'proposal_checksum',64)
    AND source_json_timestamp_valid(document->'proposed_at',FALSE);
$$;


--
-- Name: source_mapping_proposal_audit(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.source_mapping_proposal_audit() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog'
    AS $_$
BEGIN
    EXECUTE pg_catalog.format(
        'INSERT INTO %I.audit (actor, action, object_kind, object_id) '
        'VALUES ($1, $2, $3, $4)', TG_TABLE_SCHEMA
    ) USING session_user, 'propose_source_mapping_inert',
        'source_mapping_proposal', NEW.mapping_id;
    RETURN NULL;
END;
$_$;


--
-- Name: source_mapping_semantic_checksum(jsonb); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.source_mapping_semantic_checksum(document jsonb) RETURNS text
    LANGUAGE plpgsql IMMUTABLE
    SET search_path TO '$user', 'public'
    AS $$
DECLARE semantic JSONB;
BEGIN
    semantic := pg_catalog.jsonb_build_object(
        'source_id',document->'source_id',
        'evidence_scope',document->'evidence_scope',
        'version',document->'version',
        'schema_fingerprint',document->'schema_fingerprint',
        'parser_version',document->'parser_version',
        'profile_checksum',document->'profile_checksum',
        'fields',document->'fields',
        'state_paths',document->'state_paths',
        'product_paths',document->'product_paths',
        'identity_paths',document->'identity_paths',
        'time_paths',document->'time_paths',
        'prohibited_paths',document->'prohibited_paths',
        'state_values',document->'state_values',
        'product_values',document->'product_values'
    );
    RETURN pg_catalog.encode(pg_catalog.sha256(pg_catalog.convert_to(
        source_canonical_json(semantic),'UTF8'
    )),'hex');
END;
$$;


--
-- Name: source_observation_approved_mapping_guard(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.source_observation_approved_mapping_guard() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog'
    AS $_$
DECLARE approved BOOLEAN;
BEGIN
    EXECUTE pg_catalog.format(
        'SELECT EXISTS (SELECT 1 FROM %I.source_replay r WHERE r.replay_id=$1 '
        'AND r.claim_token_hash=pg_catalog.encode(pg_catalog.sha256(pg_catalog.convert_to($2,''UTF8'')),''hex'') '
        'AND r.lease_expires_at >= pg_catalog.clock_timestamp() AND r.state=''running'')',
        TG_TABLE_SCHEMA
    ) INTO approved USING NEW.replay_id,
        pg_catalog.current_setting('mip.source_completion_guard', TRUE);
    IF NOT approved THEN
        RAISE EXCEPTION 'source observation requires active replay claim ownership'
            USING ERRCODE='MI044';
    END IF;
    EXECUTE pg_catalog.format(
        'SELECT EXISTS ('
        'SELECT 1 FROM %I.source_replay r '
        'JOIN %I.source_mapping_proposal p ON p.mapping_id = r.mapping_id '
        'JOIN %I.source_mapping_approval a ON a.mapping_id = r.mapping_id '
        'WHERE r.replay_id = $1 AND r.state = ''running'' '
        'AND a.expected_proposal_checksum=r.approved_proposal_checksum '
        'AND p.schema_fingerprint=r.schema_fingerprint)'
        , TG_TABLE_SCHEMA, TG_TABLE_SCHEMA, TG_TABLE_SCHEMA
    ) INTO approved USING NEW.replay_id;
    IF NOT approved THEN
        RAISE EXCEPTION 'source observation requires an approved mapping'
            USING ERRCODE = 'MI044';
    END IF;
    RETURN NEW;
END;
$_$;


--
-- Name: source_observation_document_valid(jsonb); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.source_observation_document_valid(document jsonb) RETURNS boolean
    LANGUAGE sql IMMUTABLE
    SET search_path TO '$user', 'public'
    AS $$
    SELECT source_json_exact_keys(document,ARRAY[
        'observation_id','replay_id','source_id','source_record_id','artifact_checksum',
        'row_ordinal','mapping_version','evidence_scope','canonical_fields','observed_at'
    ])
    AND source_json_nonblank_string(document->'observation_id')
    AND source_json_nonblank_string(document->'replay_id')
    AND source_json_nonblank_string(document->'source_id')
    AND source_json_nonblank_string(document->'source_record_id')
    AND source_json_lower_hex(document->'artifact_checksum',64)
    AND source_json_nonblank_string(document->'mapping_version')
    AND pg_catalog.jsonb_typeof(document->'evidence_scope')='string'
    AND document->>'evidence_scope' IN ('fixture','shadow','production')
    AND pg_catalog.jsonb_typeof(document->'row_ordinal')='number'
    AND (document->>'row_ordinal')::NUMERIC=pg_catalog.trunc((document->>'row_ordinal')::NUMERIC)
    AND pg_catalog.jsonb_typeof(document->'canonical_fields')='object'
    AND source_json_timestamp_valid(document->'observed_at',TRUE);
$$;


--
-- Name: source_observation_identity(text, public.evidence_scope, text, text, jsonb, timestamp with time zone); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.source_observation_identity(source_id text, scope public.evidence_scope, source_record_id text, mapping_version text, canonical_fields jsonb, observed_at timestamp with time zone) RETURNS text
    LANGUAGE plpgsql IMMUTABLE
    SET search_path TO '$user', 'public'
    AS $$
DECLARE parts TEXT[];
DECLARE part TEXT;
DECLARE payload TEXT := '';
BEGIN
    parts := ARRAY[source_id,scope::TEXT,source_record_id,mapping_version,
        CASE WHEN observed_at IS NULL THEN '-'
             ELSE ((extract(epoch FROM observed_at) * 1000000)::BIGINT)::TEXT
        END,
        source_canonical_json(canonical_fields)];
    FOREACH part IN ARRAY parts LOOP
        payload := payload || pg_catalog.octet_length(part)::TEXT || ':' || part || ';';
    END LOOP;
    RETURN 'observation-' || pg_catalog.encode(
        pg_catalog.sha256(pg_catalog.convert_to(payload,'UTF8')),'hex'
    );
END;
$$;


--
-- Name: source_profile_document_valid(jsonb); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.source_profile_document_valid(document jsonb) RETURNS boolean
    LANGUAGE sql IMMUTABLE
    SET search_path TO '$user', 'public'
    AS $$
    SELECT source_json_exact_keys(document,ARRAY[
        'artifact_checksum','parser_version','schema_fingerprint','row_count',
        'duplicate_row_rate','duplicate_row_rate_lower_bound','duplicate_row_rate_upper_bound',
        'fields'
    ])
    AND source_json_lower_hex(document->'artifact_checksum',64)
    AND source_json_nonblank_string(document->'parser_version')
    AND source_json_lower_hex(document->'schema_fingerprint',64)
    AND pg_catalog.jsonb_typeof(document->'row_count')='number'
    AND (document->>'row_count')::NUMERIC=pg_catalog.trunc((document->>'row_count')::NUMERIC)
    AND (document->>'row_count')::NUMERIC>=0
    AND pg_catalog.jsonb_typeof(document->'duplicate_row_rate') IN ('number','null')
    AND pg_catalog.jsonb_typeof(document->'duplicate_row_rate_lower_bound')='number'
    AND pg_catalog.jsonb_typeof(document->'duplicate_row_rate_upper_bound')='number'
    AND (document->>'duplicate_row_rate_lower_bound')::NUMERIC BETWEEN 0 AND 1
    AND (document->>'duplicate_row_rate_upper_bound')::NUMERIC BETWEEN 0 AND 1
    AND (document->>'duplicate_row_rate_lower_bound')::NUMERIC
        <= (document->>'duplicate_row_rate_upper_bound')::NUMERIC
    AND (pg_catalog.jsonb_typeof(document->'duplicate_row_rate')='null' OR (
        (document->>'duplicate_row_rate')::NUMERIC
            =(document->>'duplicate_row_rate_lower_bound')::NUMERIC
        AND (document->>'duplicate_row_rate')::NUMERIC
            =(document->>'duplicate_row_rate_upper_bound')::NUMERIC
    ))
    AND pg_catalog.jsonb_typeof(document->'fields')='array'
    AND NOT EXISTS (SELECT 1 FROM pg_catalog.jsonb_array_elements(document->'fields') field
                     WHERE NOT source_field_profile_document_valid(field));
$$;


--
-- Name: source_profile_semantic_checksum(jsonb); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.source_profile_semantic_checksum(document jsonb) RETURNS text
    LANGUAGE plpgsql IMMUTABLE
    SET search_path TO '$user', 'public'
    AS $$
DECLARE structural JSONB;
BEGIN
    SELECT coalesce(pg_catalog.jsonb_agg(
        pg_catalog.jsonb_build_object('path',field->>'path','types',field->'types')
        ORDER BY field->>'path'
    ), '[]'::JSONB) INTO structural
      FROM pg_catalog.jsonb_array_elements(document->'fields') field;
    RETURN pg_catalog.encode(pg_catalog.sha256(pg_catalog.convert_to(
        source_canonical_json(structural),'UTF8'
    )),'hex');
END;
$$;


--
-- Name: source_quarantine_document_valid(jsonb); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.source_quarantine_document_valid(document jsonb) RETURNS boolean
    LANGUAGE sql IMMUTABLE
    SET search_path TO '$user', 'public'
    AS $$
    SELECT source_json_exact_keys(document,ARRAY[
        'replay_id','row_ordinal','reason','source_record_token','source_id',
        'artifact_checksum','mapping_version','evidence_scope'
    ])
    AND source_json_nonblank_string(document->'replay_id')
    AND source_json_nonblank_string(document->'reason')
    AND document->>'reason' IN (
        'schema_drift','unknown_mapping_version','invalid_time','missing_identity_key',
        'ambiguous_identity','reversal_inconsistency','prohibited_field'
    )
    AND source_json_nonblank_string(document->'source_id')
    AND source_json_lower_hex(document->'artifact_checksum',64)
    AND source_json_nonblank_string(document->'mapping_version')
    AND pg_catalog.jsonb_typeof(document->'evidence_scope')='string'
    AND document->>'evidence_scope' IN ('fixture','shadow','production')
    AND pg_catalog.jsonb_typeof(document->'row_ordinal')='number'
    AND (document->>'row_ordinal')::NUMERIC=pg_catalog.trunc((document->>'row_ordinal')::NUMERIC)
    AND (pg_catalog.jsonb_typeof(document->'source_record_token')='null'
         OR source_json_lower_hex(document->'source_record_token',16));
$$;


--
-- Name: source_quarantine_provenance_guard(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.source_quarantine_provenance_guard() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog'
    AS $_$
DECLARE valid BOOLEAN;
BEGIN
    EXECUTE pg_catalog.format(
        'SELECT EXISTS (SELECT 1 FROM %I.source_replay r WHERE r.replay_id=$1 '
        'AND r.source_id=$2 AND r.artifact_checksum=$3 AND r.evidence_scope=$4 '
        'AND r.mapping_version=$5 AND r.state=''running'' '
        'AND r.lease_expires_at >= pg_catalog.clock_timestamp() '
        'AND r.claim_token_hash=pg_catalog.encode(pg_catalog.sha256('
        'pg_catalog.convert_to($6,''UTF8'')),''hex''))', TG_TABLE_SCHEMA
    ) INTO valid USING NEW.replay_id, NEW.source_id, NEW.artifact_checksum,
        NEW.evidence_scope, NEW.mapping_version,
        pg_catalog.current_setting('mip.source_completion_guard', TRUE);
    IF NOT valid THEN
        RAISE EXCEPTION 'source quarantine provenance does not match a running replay'
            USING ERRCODE='MI044';
    END IF;
    RETURN NEW;
END;
$_$;


--
-- Name: source_recover_replay(name, text, jsonb, text); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.source_recover_replay(source_schema name, fingerprint text, recovery_json jsonb, new_claim_token text) RETURNS boolean
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog'
    AS $_$
DECLARE changed BIGINT;
DECLARE installed BOOLEAN;
DECLARE expected_owner OID;
DECLARE schema_oid OID;
DECLARE schema_owner OID;
BEGIN
    IF new_claim_token !~ '^[0-9a-f]{64}$' THEN
        RAISE EXCEPTION 'invalid replay recovery claim token';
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
            'source_chassis_installation','source_replay','source_observation',
            'source_observation_occurrence','source_quarantine','source_checkpoint',
            'source_mapping_proposal','source_mapping_approval'
         ) AND relowner=expected_owner
    ) <> 8 THEN
        RAISE EXCEPTION 'unmanaged or incorrectly owned source chassis schema';
    END IF;
    EXECUTE pg_catalog.format(
        'SELECT EXISTS (SELECT 1 FROM %I.source_chassis_installation '
        'WHERE schema_name=$1 AND marker=''MIP_MANAGED_SCHEMA:phase82:v1'')', source_schema
    ) INTO installed USING source_schema;
    IF NOT installed THEN RAISE EXCEPTION 'unmanaged source chassis schema'; END IF;
    PERFORM pg_catalog.set_config('mip.source_completion_guard', new_claim_token, TRUE);
    EXECUTE pg_catalog.format(
        'UPDATE %I.source_replay SET started_at=($1->>''started_at'')::TIMESTAMPTZ, '
        'lease_expires_at=($1->>''lease_expires_at'')::TIMESTAMPTZ, attempt=attempt+1, '
        'claim_token_hash=pg_catalog.encode(pg_catalog.sha256('
        'pg_catalog.convert_to($2,''UTF8'')),''hex''), '
        'replay_json=jsonb_set($1,''{attempt}'',to_jsonb(attempt+1)) '
        'WHERE replay_fingerprint=$3 '
        'AND state=''running'' AND lease_expires_at < pg_catalog.clock_timestamp()', source_schema
    ) USING recovery_json, new_claim_token, fingerprint;
    GET DIAGNOSTICS changed = ROW_COUNT;
    RETURN changed=1;
END;
$_$;


--
-- Name: source_replay_claim_guard(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.source_replay_claim_guard() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog'
    AS $_$
DECLARE valid BOOLEAN;
BEGIN
    EXECUTE pg_catalog.format(
        'SELECT EXISTS (SELECT 1 FROM %I.source_mapping_proposal p '
        'JOIN %I.source_profile sp ON sp.artifact_checksum=$8 AND sp.parser_version=$7 '
        'WHERE p.mapping_id=$1 AND p.source_id=$2 AND p.evidence_scope=$3 '
        'AND p.version=$4 AND p.proposal_checksum=$5 '
        'AND p.parser_version=$7 AND sp.schema_fingerprint=$6)',
        TG_TABLE_SCHEMA, TG_TABLE_SCHEMA
    ) INTO valid USING NEW.mapping_id,NEW.source_id,NEW.evidence_scope,
        NEW.mapping_version,NEW.approved_proposal_checksum,NEW.schema_fingerprint,
        NEW.parser_version,NEW.artifact_checksum;
    IF NOT valid OR NEW.state<>'running' OR NEW.received_count<>0 OR NEW.parsed_count<>0
       OR NEW.quarantined_count<>0 OR NEW.canonicalized_count<>0
       OR NEW.deduplicated_count<>0 OR NEW.completed_at IS NOT NULL
       OR NEW.lease_expires_at <= pg_catalog.clock_timestamp() THEN
        RAISE EXCEPTION 'invalid source replay claim provenance or lease' USING ERRCODE='MI044';
    END IF;
    RETURN NEW;
END;
$_$;


--
-- Name: source_replay_document_valid(jsonb); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.source_replay_document_valid(document jsonb) RETURNS boolean
    LANGUAGE sql IMMUTABLE
    SET search_path TO '$user', 'public'
    AS $$
    SELECT source_json_exact_keys(document,ARRAY[
        'replay_id','key','mapping_id','source_id','state','received_count','parsed_count',
        'quarantined_count','canonicalized_count','deduplicated_count','schema_fingerprint',
        'started_at','completed_at','lease_expires_at','attempt'
    ])
    AND source_json_exact_keys(document->'key',ARRAY[
        'source_id','mapping_id','approved_proposal_checksum','artifact_checksum',
        'parser_version','mapping_version','effective_cutoff','evidence_scope'
    ])
    AND source_json_nonblank_string(document->'replay_id')
    AND source_json_nonblank_string(document->'mapping_id')
    AND source_json_nonblank_string(document->'source_id')
    AND pg_catalog.jsonb_typeof(document->'state')='string'
    AND document->>'state' IN ('running','complete','failed')
    AND NOT EXISTS (SELECT 1 FROM pg_catalog.jsonb_each(document) item
      WHERE item.key IN ('received_count','parsed_count','quarantined_count',
                         'canonicalized_count','deduplicated_count','attempt')
        AND (pg_catalog.jsonb_typeof(item.value)<>'number'
             OR (item.value #>> '{}')::NUMERIC<>pg_catalog.trunc((item.value #>> '{}')::NUMERIC)))
    AND (pg_catalog.jsonb_typeof(document->'schema_fingerprint')='null'
         OR source_json_lower_hex(document->'schema_fingerprint',64))
    AND source_json_timestamp_valid(document->'started_at',FALSE)
    AND source_json_timestamp_valid(document->'completed_at',TRUE)
    AND source_json_timestamp_valid(document->'lease_expires_at',TRUE)
    AND source_json_timestamp_valid(document->'key'->'effective_cutoff',FALSE)
    AND source_json_nonblank_string(document->'key'->'source_id')
    AND source_json_nonblank_string(document->'key'->'mapping_id')
    AND source_json_lower_hex(document->'key'->'approved_proposal_checksum',64)
    AND source_json_lower_hex(document->'key'->'artifact_checksum',64)
    AND source_json_nonblank_string(document->'key'->'parser_version')
    AND source_json_nonblank_string(document->'key'->'mapping_version')
    AND pg_catalog.jsonb_typeof(document->'key'->'evidence_scope')='string'
    AND document->'key'->>'evidence_scope' IN ('fixture','shadow','production');
$$;


--
-- Name: source_replay_fingerprint(text, text, text, text, text, text, timestamp with time zone, public.evidence_scope); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.source_replay_fingerprint(source_id text, mapping_id text, approved_checksum text, artifact_checksum text, parser_version text, mapping_version text, effective_cutoff timestamp with time zone, scope public.evidence_scope) RETURNS text
    LANGUAGE plpgsql IMMUTABLE
    SET search_path TO '$user', 'public'
    AS $$
DECLARE parts TEXT[];
DECLARE part TEXT;
DECLARE payload TEXT := '';
BEGIN
    parts := ARRAY[source_id,mapping_id,approved_checksum,artifact_checksum,parser_version,
        mapping_version,
        ((extract(epoch FROM effective_cutoff) * 1000000)::BIGINT)::TEXT,
        scope::TEXT];
    FOREACH part IN ARRAY parts LOOP
        payload := payload || pg_catalog.octet_length(part)::TEXT || ':' || part || ';';
    END LOOP;
    RETURN pg_catalog.encode(pg_catalog.sha256(pg_catalog.convert_to(payload,'UTF8')),'hex');
END;
$$;


--
-- Name: source_replay_transition_guard(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.source_replay_transition_guard() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog'
    AS $_$
DECLARE approved BOOLEAN;
DECLARE observation_count BIGINT;
DECLARE quarantine_count BIGINT;
DECLARE occurrence_count BIGINT;
BEGIN
    IF pg_catalog.current_setting('mip.source_completion_guard', TRUE) IS NULL
       OR (
            NEW.state <> 'running'
            AND pg_catalog.encode(pg_catalog.sha256(pg_catalog.convert_to(
                    pg_catalog.current_setting('mip.source_completion_guard', TRUE),'UTF8'
                )),'hex')
                <> OLD.claim_token_hash
       )
       OR (
            NEW.state = 'running'
            AND (
                OLD.lease_expires_at >= pg_catalog.clock_timestamp()
                OR pg_catalog.encode(pg_catalog.sha256(pg_catalog.convert_to(
                        pg_catalog.current_setting('mip.source_completion_guard', TRUE),'UTF8'
                    )),'hex')
                    <> NEW.claim_token_hash
            )
       ) THEN
        RAISE EXCEPTION 'source replay transition requires guarded completion function'
            USING ERRCODE = '42501';
    END IF;
    IF OLD.state <> 'running' THEN
        RAISE EXCEPTION 'terminal source replay is immutable' USING ERRCODE = 'MI044';
    END IF;
    IF ROW(NEW.replay_id, NEW.replay_fingerprint, NEW.source_id, NEW.mapping_id,
           NEW.approved_proposal_checksum,
           NEW.artifact_checksum, NEW.parser_version, NEW.mapping_version,
           NEW.effective_cutoff, NEW.evidence_scope)
       IS DISTINCT FROM
       ROW(OLD.replay_id, OLD.replay_fingerprint, OLD.source_id, OLD.mapping_id,
           OLD.approved_proposal_checksum,
           OLD.artifact_checksum, OLD.parser_version, OLD.mapping_version,
           OLD.effective_cutoff, OLD.evidence_scope)
    THEN
        RAISE EXCEPTION 'illegal source replay transition' USING ERRCODE = 'MI044';
    END IF;
    IF NEW.state <> 'running' AND NEW.started_at IS DISTINCT FROM OLD.started_at THEN
        RAISE EXCEPTION 'illegal source replay transition' USING ERRCODE='MI044';
    END IF;
    IF NEW.state = 'complete' THEN
        IF OLD.lease_expires_at < pg_catalog.clock_timestamp() THEN
            RAISE EXCEPTION 'source replay claim lease expired' USING ERRCODE='MI044';
        END IF;
        EXECUTE pg_catalog.format(
            'SELECT EXISTS (SELECT 1 FROM %I.source_mapping_approval a '
            'JOIN %I.source_mapping_proposal p ON p.mapping_id=a.mapping_id '
            'WHERE p.mapping_id=$1 AND p.proposal_checksum=$2 '
            'AND p.schema_fingerprint=$3 AND a.expected_proposal_checksum=$2)',
            TG_TABLE_SCHEMA, TG_TABLE_SCHEMA
        ) INTO approved USING NEW.mapping_id, NEW.approved_proposal_checksum,
            NEW.schema_fingerprint;
        EXECUTE pg_catalog.format(
            'SELECT count(*) FROM %I.source_observation WHERE replay_id=$1', TG_TABLE_SCHEMA
        ) INTO observation_count USING NEW.replay_id;
        EXECUTE pg_catalog.format(
            'SELECT count(*) FROM %I.source_quarantine WHERE replay_id=$1', TG_TABLE_SCHEMA
        ) INTO quarantine_count USING NEW.replay_id;
        EXECUTE pg_catalog.format(
            'SELECT count(*) FROM %I.source_observation_occurrence WHERE replay_id=$1',
            TG_TABLE_SCHEMA
        ) INTO occurrence_count USING NEW.replay_id;
        IF (NEW.canonicalized_count > 0 AND NOT approved)
           OR NEW.received_count <> NEW.parsed_count
           OR NEW.parsed_count <> occurrence_count + quarantine_count
           OR NEW.canonicalized_count <> observation_count
           OR NEW.deduplicated_count <> occurrence_count - observation_count
           OR NEW.quarantined_count <> quarantine_count THEN
            RAISE EXCEPTION 'incoherent source replay completion' USING ERRCODE = 'MI044';
        END IF;
    END IF;
    RETURN NEW;
END;
$_$;


--
-- Name: source_text_nonblank(text); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.source_text_nonblank(value text) RETURNS boolean
    LANGUAGE sql IMMUTABLE
    SET search_path TO 'pg_catalog'
    AS $$
    SELECT value IS NOT NULL AND pg_catalog.btrim(
        value,
        U&'\0009\000A\000B\000C\000D\0020\0085\00A0\1680' ||
        U&'\2000\2001\2002\2003\2004\2005\2006\2007\2008\2009\200A' ||
        U&'\2028\2029\202F\205F\3000'
    )<>'';
$$;


--
-- Name: activation_event_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.activation_event_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


SET default_tablespace = '';

SET default_table_access_method = heap;

--
-- Name: activation_gate_evidence; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.activation_gate_evidence (
    evidence_id text NOT NULL,
    event_seq bigint NOT NULL,
    capability_kind public.capability_kind NOT NULL,
    capability_instance text,
    gate_kind public.activation_gate_kind NOT NULL,
    satisfied boolean NOT NULL,
    decision_ref text NOT NULL,
    evidence_ref text NOT NULL,
    actor text NOT NULL,
    request_fingerprint character(64) NOT NULL,
    recorded_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT activation_gate_capability_cardinality CHECK ((((capability_kind = ANY (ARRAY['paid_vendor'::public.capability_kind, 'watch_feed'::public.capability_kind, 'incident_feed'::public.capability_kind])) AND (capability_instance IS NOT NULL) AND (capability_instance !~ '(^[[:space:]])|([[:space:]]$)'::text) AND (length(capability_instance) > 0) AND (lower(capability_instance) <> 'unconfigured'::text)) OR ((capability_kind <> ALL (ARRAY['paid_vendor'::public.capability_kind, 'watch_feed'::public.capability_kind, 'incident_feed'::public.capability_kind])) AND (capability_instance IS NULL)))),
    CONSTRAINT activation_gate_evidence_actor_check CHECK (((length(actor) > 0) AND (actor !~ '(^[[:space:]])|([[:space:]]$)'::text))),
    CONSTRAINT activation_gate_evidence_decision_ref_check CHECK (((length(decision_ref) > 0) AND (decision_ref !~ '(^[[:space:]])|([[:space:]]$)'::text))),
    CONSTRAINT activation_gate_evidence_evidence_id_check CHECK (((length(evidence_id) > 0) AND (evidence_id !~ '(^[[:space:]])|([[:space:]]$)'::text))),
    CONSTRAINT activation_gate_evidence_evidence_ref_check CHECK (((length(evidence_ref) > 0) AND (evidence_ref !~ '(^[[:space:]])|([[:space:]]$)'::text))),
    CONSTRAINT activation_gate_evidence_request_fingerprint_check CHECK ((request_fingerprint ~ '^[0-9a-f]{64}$'::text))
);


--
-- Name: activation_required_gate; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.activation_required_gate (
    capability_kind public.capability_kind NOT NULL,
    gate_kind public.activation_gate_kind NOT NULL
);


--
-- Name: activation_transition; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.activation_transition (
    transition_id text NOT NULL,
    event_seq bigint NOT NULL,
    capability_kind public.capability_kind NOT NULL,
    capability_instance text,
    prior_state public.activation_state NOT NULL,
    new_state public.activation_state NOT NULL,
    actor text NOT NULL,
    evidence_ref text NOT NULL,
    config_checksum character(64) NOT NULL,
    request_fingerprint character(64) NOT NULL,
    recorded_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT activation_transition_actor_check CHECK (((length(actor) > 0) AND (actor !~ '(^[[:space:]])|([[:space:]]$)'::text))),
    CONSTRAINT activation_transition_capability_cardinality CHECK ((((capability_kind = ANY (ARRAY['paid_vendor'::public.capability_kind, 'watch_feed'::public.capability_kind, 'incident_feed'::public.capability_kind])) AND (capability_instance IS NOT NULL) AND (capability_instance !~ '(^[[:space:]])|([[:space:]]$)'::text) AND (length(capability_instance) > 0) AND (lower(capability_instance) <> 'unconfigured'::text)) OR ((capability_kind <> ALL (ARRAY['paid_vendor'::public.capability_kind, 'watch_feed'::public.capability_kind, 'incident_feed'::public.capability_kind])) AND (capability_instance IS NULL)))),
    CONSTRAINT activation_transition_config_checksum_check CHECK ((config_checksum ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT activation_transition_evidence_ref_check CHECK (((length(evidence_ref) > 0) AND (evidence_ref !~ '(^[[:space:]])|([[:space:]]$)'::text))),
    CONSTRAINT activation_transition_request_fingerprint_check CHECK ((request_fingerprint ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT activation_transition_transition_id_check CHECK (((length(transition_id) > 0) AND (transition_id !~ '(^[[:space:]])|([[:space:]]$)'::text)))
);


--
-- Name: anchor_index; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.anchor_index (
    person_id text NOT NULL,
    anchor_kind public.anchor_kind NOT NULL,
    value_normalized text NOT NULL,
    geo_lat double precision,
    geo_lon double precision,
    as_of date,
    confirmed_at date,
    household_id text
);


--
-- Name: anchor_index_stamp; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.anchor_index_stamp (
    only_row boolean DEFAULT true NOT NULL,
    built_at timestamp with time zone NOT NULL,
    folio_count integer DEFAULT 0 NOT NULL,
    anchor_count integer DEFAULT 0 NOT NULL,
    CONSTRAINT anchor_index_stamp_singleton CHECK (only_row)
);


--
-- Name: audit; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.audit (
    audit_id bigint NOT NULL,
    actor text NOT NULL,
    action text NOT NULL,
    object_kind text NOT NULL,
    object_id text NOT NULL,
    at timestamp with time zone DEFAULT now() NOT NULL
);


--
-- Name: audit_audit_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.audit_audit_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: audit_audit_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.audit_audit_id_seq OWNED BY public.audit.audit_id;


--
-- Name: backtest_candidate_model_version; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.backtest_candidate_model_version (
    candidate_version_id text NOT NULL,
    run_id text NOT NULL,
    cohort_id text NOT NULL,
    variant public.backtest_variant NOT NULL,
    content_checksum text NOT NULL,
    candidate_json jsonb NOT NULL,
    CONSTRAINT backtest_candidate_model_version_candidate_json_check CHECK ((jsonb_typeof(candidate_json) = 'object'::text)),
    CONSTRAINT backtest_candidate_model_version_candidate_json_check1 CHECK ((((candidate_json ->> 'promoted'::text))::boolean IS FALSE)),
    CONSTRAINT backtest_candidate_model_version_candidate_version_id_check CHECK (public.source_text_nonblank(candidate_version_id)),
    CONSTRAINT backtest_candidate_model_version_check CHECK (((candidate_json ->> 'candidate_version_id'::text) = candidate_version_id)),
    CONSTRAINT backtest_candidate_model_version_check1 CHECK (((candidate_json ->> 'run_id'::text) = run_id)),
    CONSTRAINT backtest_candidate_model_version_check2 CHECK (((candidate_json ->> 'cohort_id'::text) = cohort_id)),
    CONSTRAINT backtest_candidate_model_version_check3 CHECK (((candidate_json ->> 'variant'::text) = (variant)::text)),
    CONSTRAINT backtest_candidate_model_version_check4 CHECK (((candidate_json ->> 'content_checksum'::text) = content_checksum)),
    CONSTRAINT backtest_candidate_model_version_check5 CHECK ((content_checksum = public.backtest_checksum(((candidate_json - 'candidate_version_id'::text) - 'content_checksum'::text)))),
    CONSTRAINT backtest_candidate_model_version_check6 CHECK ((candidate_version_id = ('backtest-candidate-'::text || content_checksum))),
    CONSTRAINT backtest_candidate_model_version_content_checksum_check CHECK ((content_checksum ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT backtest_candidate_model_version_variant_check CHECK ((variant = 'research_free'::public.backtest_variant))
);


--
-- Name: backtest_cohort_spec; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.backtest_cohort_spec (
    cohort_id text NOT NULL,
    evidence_scope public.evidence_scope NOT NULL,
    origin_class public.first_party_origin_class NOT NULL,
    cutoff_at timestamp with time zone NOT NULL,
    label_window_start timestamp with time zone NOT NULL,
    label_window_end timestamp with time zone NOT NULL,
    content_checksum text NOT NULL,
    spec_json jsonb NOT NULL,
    CONSTRAINT backtest_cohort_spec_check CHECK (public.first_party_scope_origin_valid(evidence_scope, origin_class)),
    CONSTRAINT backtest_cohort_spec_check1 CHECK (((label_window_start >= cutoff_at) AND (label_window_end > label_window_start))),
    CONSTRAINT backtest_cohort_spec_check10 CHECK ((cohort_id = ('backtest-cohort-'::text || content_checksum))),
    CONSTRAINT backtest_cohort_spec_check2 CHECK (((spec_json ->> 'cohort_id'::text) = cohort_id)),
    CONSTRAINT backtest_cohort_spec_check3 CHECK (((spec_json ->> 'content_checksum'::text) = content_checksum)),
    CONSTRAINT backtest_cohort_spec_check4 CHECK ((((spec_json ->> 'cutoff_at'::text))::timestamp with time zone = cutoff_at)),
    CONSTRAINT backtest_cohort_spec_check5 CHECK ((((spec_json ->> 'label_window_start'::text))::timestamp with time zone = label_window_start)),
    CONSTRAINT backtest_cohort_spec_check6 CHECK ((((spec_json ->> 'label_window_end'::text))::timestamp with time zone = label_window_end)),
    CONSTRAINT backtest_cohort_spec_check7 CHECK (((spec_json ->> 'evidence_scope'::text) = (evidence_scope)::text)),
    CONSTRAINT backtest_cohort_spec_check8 CHECK (((spec_json ->> 'origin_class'::text) = (origin_class)::text)),
    CONSTRAINT backtest_cohort_spec_check9 CHECK ((content_checksum = public.backtest_checksum(((spec_json - 'cohort_id'::text) - 'content_checksum'::text)))),
    CONSTRAINT backtest_cohort_spec_cohort_id_check CHECK (public.source_text_nonblank(cohort_id)),
    CONSTRAINT backtest_cohort_spec_content_checksum_check CHECK ((content_checksum ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT backtest_cohort_spec_spec_json_check CHECK ((jsonb_typeof(spec_json) = 'object'::text))
);


--
-- Name: backtest_label_exclusion; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.backtest_label_exclusion (
    cohort_id text NOT NULL,
    subject_ref text NOT NULL,
    reason public.backtest_label_exclusion_reason NOT NULL,
    detail text DEFAULT ''::text NOT NULL,
    exclusion_json jsonb NOT NULL,
    CONSTRAINT backtest_label_exclusion_check CHECK (((exclusion_json ->> 'cohort_id'::text) = cohort_id)),
    CONSTRAINT backtest_label_exclusion_check1 CHECK (((exclusion_json ->> 'subject_ref'::text) = subject_ref)),
    CONSTRAINT backtest_label_exclusion_check2 CHECK (((exclusion_json ->> 'reason'::text) = (reason)::text)),
    CONSTRAINT backtest_label_exclusion_exclusion_json_check CHECK ((jsonb_typeof(exclusion_json) = 'object'::text)),
    CONSTRAINT backtest_label_exclusion_subject_ref_check CHECK (public.source_text_nonblank(subject_ref))
);


--
-- Name: backtest_label_record; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.backtest_label_record (
    cohort_id text NOT NULL,
    household_ref text NOT NULL,
    label_source_ref text NOT NULL,
    subject_node_id text NOT NULL,
    label_class public.backtest_label_class NOT NULL,
    label_time timestamp with time zone NOT NULL,
    completeness_ref text NOT NULL,
    record_json jsonb NOT NULL,
    CONSTRAINT backtest_label_record_check CHECK (((record_json ->> 'cohort_id'::text) = cohort_id)),
    CONSTRAINT backtest_label_record_check1 CHECK (((record_json ->> 'household_ref'::text) = household_ref)),
    CONSTRAINT backtest_label_record_check2 CHECK (((record_json ->> 'label_source_ref'::text) = label_source_ref)),
    CONSTRAINT backtest_label_record_check3 CHECK (((record_json ->> 'label_class'::text) = (label_class)::text)),
    CONSTRAINT backtest_label_record_check4 CHECK ((((record_json ->> 'label_time'::text))::timestamp with time zone = label_time)),
    CONSTRAINT backtest_label_record_completeness_ref_check CHECK (public.source_text_nonblank(completeness_ref)),
    CONSTRAINT backtest_label_record_household_ref_check CHECK (public.source_text_nonblank(household_ref)),
    CONSTRAINT backtest_label_record_label_source_ref_check CHECK ((label_source_ref ~~ 'first-party-revision-%'::text)),
    CONSTRAINT backtest_label_record_record_json_check CHECK ((jsonb_typeof(record_json) = 'object'::text)),
    CONSTRAINT backtest_label_record_subject_node_id_check CHECK (public.source_text_nonblank(subject_node_id))
);


--
-- Name: backtest_run; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.backtest_run (
    run_id text NOT NULL,
    run_fingerprint text NOT NULL,
    cohort_checksum text NOT NULL,
    snapshot_checksum text NOT NULL,
    engine_version text NOT NULL,
    state public.backtest_run_state NOT NULL,
    claim_token text,
    lease_expires_at timestamp with time zone,
    receipt_json jsonb NOT NULL,
    CONSTRAINT backtest_run_check CHECK (((receipt_json ->> 'run_id'::text) = run_id)),
    CONSTRAINT backtest_run_check1 CHECK (((receipt_json ->> 'state'::text) = (state)::text)),
    CONSTRAINT backtest_run_check2 CHECK ((run_id = ('backtest-run-'::text || run_fingerprint))),
    CONSTRAINT backtest_run_check3 CHECK ((run_fingerprint = public.backtest_checksum((receipt_json -> 'key'::text)))),
    CONSTRAINT backtest_run_check4 CHECK ((((state = 'running'::public.backtest_run_state) AND (claim_token IS NOT NULL) AND (lease_expires_at IS NOT NULL)) OR ((state <> 'running'::public.backtest_run_state) AND (claim_token IS NULL)))),
    CONSTRAINT backtest_run_claim_token_check CHECK (((claim_token IS NULL) OR (claim_token ~ '^[0-9a-f]{64}$'::text))),
    CONSTRAINT backtest_run_engine_version_check CHECK (public.source_text_nonblank(engine_version)),
    CONSTRAINT backtest_run_receipt_json_check CHECK ((jsonb_typeof(receipt_json) = 'object'::text)),
    CONSTRAINT backtest_run_run_fingerprint_check CHECK ((run_fingerprint ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT backtest_run_run_id_check CHECK (public.source_text_nonblank(run_id))
);


--
-- Name: backtest_snapshot_manifest; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.backtest_snapshot_manifest (
    content_checksum text NOT NULL,
    cohort_id text NOT NULL,
    cutoff_at timestamp with time zone NOT NULL,
    manifest_json jsonb NOT NULL,
    CONSTRAINT backtest_snapshot_manifest_check CHECK (((manifest_json ->> 'cohort_id'::text) = cohort_id)),
    CONSTRAINT backtest_snapshot_manifest_check1 CHECK (((manifest_json ->> 'content_checksum'::text) = content_checksum)),
    CONSTRAINT backtest_snapshot_manifest_check2 CHECK ((((manifest_json ->> 'cutoff_at'::text))::timestamp with time zone = cutoff_at)),
    CONSTRAINT backtest_snapshot_manifest_check3 CHECK ((content_checksum = public.backtest_checksum((manifest_json - 'content_checksum'::text)))),
    CONSTRAINT backtest_snapshot_manifest_content_checksum_check CHECK ((content_checksum ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT backtest_snapshot_manifest_manifest_json_check CHECK ((jsonb_typeof(manifest_json) = 'object'::text))
);


--
-- Name: backtest_variant_result; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.backtest_variant_result (
    run_id text NOT NULL,
    variant public.backtest_variant NOT NULL,
    content_checksum text NOT NULL,
    result_json jsonb NOT NULL,
    CONSTRAINT backtest_variant_result_check CHECK (((result_json ->> 'run_id'::text) = run_id)),
    CONSTRAINT backtest_variant_result_check1 CHECK (((result_json ->> 'variant'::text) = (variant)::text)),
    CONSTRAINT backtest_variant_result_check2 CHECK (((result_json ->> 'content_checksum'::text) = content_checksum)),
    CONSTRAINT backtest_variant_result_check3 CHECK (((result_json #>> '{metrics,variant}'::text[]) = (variant)::text)),
    CONSTRAINT backtest_variant_result_check4 CHECK ((content_checksum = public.backtest_checksum((result_json - 'content_checksum'::text)))),
    CONSTRAINT backtest_variant_result_content_checksum_check CHECK ((content_checksum ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT backtest_variant_result_result_json_check CHECK ((jsonb_typeof(result_json) = 'object'::text))
);


--
-- Name: call_log; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.call_log (
    call_seq bigint NOT NULL,
    task public.task_kind NOT NULL,
    model text NOT NULL,
    gateway text,
    search_engine text,
    tokens_in integer DEFAULT 0 NOT NULL,
    tokens_out integer DEFAULT 0 NOT NULL,
    cost numeric(12,4) DEFAULT 0 NOT NULL,
    duration_ms integer DEFAULT 0 NOT NULL,
    at timestamp with time zone DEFAULT now() NOT NULL,
    evaluation_run_id text,
    evaluation_stage text,
    evaluation_attempt integer,
    outcome text,
    searches_used integer DEFAULT 0 NOT NULL,
    error_code text,
    search_telemetry_source text,
    modeled_cost numeric(12,6) DEFAULT 0 NOT NULL,
    provider_reported_cost numeric(12,6),
    provider_input_cost numeric(12,6),
    provider_output_cost numeric(12,6),
    provider_tool_cost numeric(12,6),
    provider_generation_id text,
    cost_source text DEFAULT 'configured_pricing'::text NOT NULL,
    research_run_id text,
    render_id text,
    CONSTRAINT call_log_cost_source_check CHECK ((cost_source = ANY (ARRAY['configured_pricing'::text, 'provider_reported'::text, 'subscription_included'::text])))
);


--
-- Name: call_log_call_seq_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.call_log_call_seq_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: call_log_call_seq_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.call_log_call_seq_seq OWNED BY public.call_log.call_seq;


--
-- Name: candidate_admission_history; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.candidate_admission_history (
    effect_id text NOT NULL,
    decision_id text NOT NULL,
    subject_node_id text NOT NULL,
    provisional_household_id text NOT NULL,
    evidence_scope public.evidence_scope NOT NULL,
    origin_class public.first_party_origin_class NOT NULL,
    applied_config_checksum text NOT NULL,
    state text NOT NULL,
    withdraws_effect_id text,
    admitted_at timestamp with time zone NOT NULL,
    withdrawn_at timestamp with time zone,
    admission_json jsonb NOT NULL,
    CONSTRAINT candidate_admission_history_admission_json_check CHECK ((jsonb_typeof(admission_json) = 'object'::text)),
    CONSTRAINT candidate_admission_history_admission_json_check1 CHECK (((admission_json ->> 'evidence_scope'::text) = 'production'::text)),
    CONSTRAINT candidate_admission_history_admission_json_check2 CHECK (((admission_json ->> 'origin_class'::text) = 'live'::text)),
    CONSTRAINT candidate_admission_history_applied_config_checksum_check CHECK ((applied_config_checksum ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT candidate_admission_history_check CHECK (((evidence_scope = 'production'::public.evidence_scope) AND (origin_class = 'live'::public.first_party_origin_class))),
    CONSTRAINT candidate_admission_history_check1 CHECK (((admission_json ->> 'effect_id'::text) = effect_id)),
    CONSTRAINT candidate_admission_history_check10 CHECK ((((admission_json -> 'candidate_event'::text) ->> 'evidence_ref'::text) = effect_id)),
    CONSTRAINT candidate_admission_history_check2 CHECK (((admission_json ->> 'decision_id'::text) = decision_id)),
    CONSTRAINT candidate_admission_history_check3 CHECK (((admission_json ->> 'applied_config_checksum'::text) = applied_config_checksum)),
    CONSTRAINT candidate_admission_history_check4 CHECK ((((state = 'eligible'::text) AND (withdraws_effect_id IS NULL)) OR ((state = 'withdrawn'::text) AND (withdraws_effect_id IS NOT NULL)))),
    CONSTRAINT candidate_admission_history_check5 CHECK ((((state = 'eligible'::text) AND (withdrawn_at IS NULL)) OR ((state = 'withdrawn'::text) AND (withdrawn_at IS NOT NULL)))),
    CONSTRAINT candidate_admission_history_check6 CHECK (((admission_json ->> 'state'::text) = state)),
    CONSTRAINT candidate_admission_history_check7 CHECK (((admission_json ->> 'subject_node_id'::text) = subject_node_id)),
    CONSTRAINT candidate_admission_history_check8 CHECK (((admission_json ->> 'provisional_household_id'::text) = provisional_household_id)),
    CONSTRAINT candidate_admission_history_check9 CHECK ((((admission_json -> 'candidate_event'::text) ->> 'household'::text) = provisional_household_id)),
    CONSTRAINT candidate_admission_history_effect_id_check CHECK (public.source_text_nonblank(effect_id)),
    CONSTRAINT candidate_admission_history_state_check CHECK ((state = ANY (ARRAY['eligible'::text, 'withdrawn'::text])))
);


--
-- Name: candidate_queue; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.candidate_queue (
    queue_seq bigint NOT NULL,
    household_id text NOT NULL,
    person_id text,
    entry public.entry_kind NOT NULL,
    entry_strength double precision NOT NULL,
    surfaced_by text NOT NULL,
    fired_at timestamp with time zone NOT NULL,
    cooldown_until timestamp with time zone,
    status text DEFAULT 'queued'::text NOT NULL,
    evidence_ref text,
    first_party_trigger boolean DEFAULT false NOT NULL,
    triggering_profile_id text
);


--
-- Name: candidate_queue_queue_seq_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.candidate_queue_queue_seq_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: candidate_queue_queue_seq_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.candidate_queue_queue_seq_seq OWNED BY public.candidate_queue.queue_seq;


--
-- Name: canonical_apply; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.canonical_apply (
    apply_id text NOT NULL,
    apply_fingerprint text NOT NULL,
    replay_id text NOT NULL,
    binding_id text NOT NULL,
    binding_checksum text NOT NULL,
    canonical_schema_version text NOT NULL,
    effective_cutoff timestamp with time zone NOT NULL,
    origin_class public.first_party_origin_class NOT NULL,
    state public.canonical_apply_state NOT NULL,
    claim_token_hash text,
    attempt bigint NOT NULL,
    lease_expires_at timestamp with time zone,
    event_count bigint NOT NULL,
    revision_count bigint NOT NULL,
    quarantine_count bigint NOT NULL,
    subject_count bigint DEFAULT 0 NOT NULL,
    observation_link_count bigint DEFAULT 0 NOT NULL,
    assignment_count bigint DEFAULT 0 NOT NULL,
    fact_count bigint DEFAULT 0 NOT NULL,
    slot_count bigint DEFAULT 0 NOT NULL,
    suppression_count bigint DEFAULT 0 NOT NULL,
    decision_count bigint DEFAULT 0 NOT NULL,
    admission_count bigint DEFAULT 0 NOT NULL,
    child_manifest_checksum text,
    content_checksum text,
    started_at timestamp with time zone NOT NULL,
    completed_at timestamp with time zone,
    receipt_json jsonb NOT NULL,
    CONSTRAINT canonical_apply_admission_count_check CHECK ((admission_count >= 0)),
    CONSTRAINT canonical_apply_apply_fingerprint_check CHECK ((apply_fingerprint ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT canonical_apply_apply_id_check CHECK (public.source_text_nonblank(apply_id)),
    CONSTRAINT canonical_apply_assignment_count_check CHECK ((assignment_count >= 0)),
    CONSTRAINT canonical_apply_attempt_check CHECK ((attempt >= 1)),
    CONSTRAINT canonical_apply_check CHECK (((state = 'complete'::public.canonical_apply_state) = (completed_at IS NOT NULL))),
    CONSTRAINT canonical_apply_check1 CHECK (((receipt_json ->> 'apply_id'::text) = apply_id)),
    CONSTRAINT canonical_apply_check10 CHECK ((((receipt_json ->> 'revision_count'::text))::bigint = revision_count)),
    CONSTRAINT canonical_apply_check11 CHECK ((((receipt_json ->> 'quarantine_count'::text))::bigint = quarantine_count)),
    CONSTRAINT canonical_apply_check12 CHECK ((((receipt_json ->> 'subject_count'::text))::bigint = subject_count)),
    CONSTRAINT canonical_apply_check13 CHECK ((((receipt_json ->> 'observation_link_count'::text))::bigint = observation_link_count)),
    CONSTRAINT canonical_apply_check14 CHECK ((((receipt_json ->> 'assignment_count'::text))::bigint = assignment_count)),
    CONSTRAINT canonical_apply_check15 CHECK ((((receipt_json ->> 'fact_count'::text))::bigint = fact_count)),
    CONSTRAINT canonical_apply_check16 CHECK ((((receipt_json ->> 'slot_count'::text))::bigint = slot_count)),
    CONSTRAINT canonical_apply_check17 CHECK ((((receipt_json ->> 'suppression_count'::text))::bigint = suppression_count)),
    CONSTRAINT canonical_apply_check18 CHECK ((((receipt_json ->> 'decision_count'::text))::bigint = decision_count)),
    CONSTRAINT canonical_apply_check19 CHECK ((((receipt_json ->> 'admission_count'::text))::bigint = admission_count)),
    CONSTRAINT canonical_apply_check2 CHECK ((((receipt_json -> 'key'::text) ->> 'replay_id'::text) = replay_id)),
    CONSTRAINT canonical_apply_check20 CHECK ((NOT ((receipt_json ->> 'child_manifest_checksum'::text) IS DISTINCT FROM child_manifest_checksum))),
    CONSTRAINT canonical_apply_check21 CHECK ((NOT ((receipt_json ->> 'content_checksum'::text) IS DISTINCT FROM content_checksum))),
    CONSTRAINT canonical_apply_check3 CHECK ((((receipt_json -> 'key'::text) ->> 'binding_id'::text) = binding_id)),
    CONSTRAINT canonical_apply_check4 CHECK ((((receipt_json -> 'key'::text) ->> 'binding_checksum'::text) = binding_checksum)),
    CONSTRAINT canonical_apply_check5 CHECK ((((receipt_json -> 'key'::text) ->> 'canonical_schema_version'::text) = canonical_schema_version)),
    CONSTRAINT canonical_apply_check6 CHECK ((((receipt_json -> 'key'::text) ->> 'origin_class'::text) = (origin_class)::text)),
    CONSTRAINT canonical_apply_check7 CHECK (((((receipt_json -> 'key'::text) ->> 'effective_cutoff'::text))::timestamp with time zone = effective_cutoff)),
    CONSTRAINT canonical_apply_check8 CHECK (((receipt_json ->> 'state'::text) = (state)::text)),
    CONSTRAINT canonical_apply_check9 CHECK ((((receipt_json ->> 'event_count'::text))::bigint = event_count)),
    CONSTRAINT canonical_apply_child_manifest_checksum_check CHECK ((child_manifest_checksum ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT canonical_apply_claim_token_hash_check CHECK ((claim_token_hash ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT canonical_apply_content_checksum_check CHECK ((content_checksum ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT canonical_apply_decision_count_check CHECK ((decision_count >= 0)),
    CONSTRAINT canonical_apply_event_count_check CHECK ((event_count >= 0)),
    CONSTRAINT canonical_apply_fact_count_check CHECK ((fact_count >= 0)),
    CONSTRAINT canonical_apply_observation_link_count_check CHECK ((observation_link_count >= 0)),
    CONSTRAINT canonical_apply_quarantine_count_check CHECK ((quarantine_count >= 0)),
    CONSTRAINT canonical_apply_receipt_json_check CHECK ((jsonb_typeof(receipt_json) = 'object'::text)),
    CONSTRAINT canonical_apply_revision_count_check CHECK ((revision_count >= 0)),
    CONSTRAINT canonical_apply_slot_count_check CHECK ((slot_count >= 0)),
    CONSTRAINT canonical_apply_subject_count_check CHECK ((subject_count >= 0)),
    CONSTRAINT canonical_apply_suppression_count_check CHECK ((suppression_count >= 0))
);


--
-- Name: canonical_apply_quarantine; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.canonical_apply_quarantine (
    apply_id text NOT NULL,
    observation_id text NOT NULL,
    reason text NOT NULL,
    recorded_at timestamp with time zone NOT NULL,
    quarantine_json jsonb NOT NULL,
    CONSTRAINT canonical_apply_quarantine_reason_check CHECK ((reason = ANY (ARRAY['missing_identity_key'::text, 'unknown_mapping_version'::text, 'invalid_canonical_body'::text, 'reversal_inconsistency'::text, 'supersession_target_absent'::text])))
);


--
-- Name: canonical_binding_approval; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.canonical_binding_approval (
    approval_id text NOT NULL,
    binding_id text NOT NULL,
    expected_binding_checksum text NOT NULL,
    actor text NOT NULL,
    decision_ref text NOT NULL,
    approved_at timestamp with time zone NOT NULL,
    CONSTRAINT canonical_binding_approval_actor_check CHECK (public.source_text_nonblank(actor)),
    CONSTRAINT canonical_binding_approval_approval_id_check CHECK (public.source_text_nonblank(approval_id)),
    CONSTRAINT canonical_binding_approval_decision_ref_check CHECK (public.source_text_nonblank(decision_ref)),
    CONSTRAINT canonical_binding_approval_expected_binding_checksum_check CHECK ((expected_binding_checksum ~ '^[0-9a-f]{64}$'::text))
);


--
-- Name: canonical_event_revision; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.canonical_event_revision (
    revision_id text NOT NULL,
    event_id text NOT NULL,
    source_id text NOT NULL,
    evidence_scope public.evidence_scope NOT NULL,
    origin_class public.first_party_origin_class NOT NULL,
    replay_id text NOT NULL,
    observation_id text NOT NULL,
    artifact_checksum text NOT NULL,
    row_ordinal bigint NOT NULL,
    source_record_id text NOT NULL,
    mapping_id text NOT NULL,
    mapping_version text NOT NULL,
    approved_mapping_checksum text NOT NULL,
    binding_id text NOT NULL,
    binding_version text NOT NULL,
    binding_checksum text NOT NULL,
    canonical_schema_version text NOT NULL,
    history_complete boolean NOT NULL,
    mapping_approved_at timestamp with time zone NOT NULL,
    binding_approved_at timestamp with time zone NOT NULL,
    effective_at timestamp with time zone NOT NULL,
    observed_at timestamp with time zone,
    applied_at timestamp with time zone NOT NULL,
    provenance_content_checksum text NOT NULL,
    content_checksum text NOT NULL,
    canonical_body jsonb NOT NULL,
    provenance_json jsonb NOT NULL,
    revision_json jsonb NOT NULL,
    CONSTRAINT canonical_event_revision_artifact_checksum_check CHECK ((artifact_checksum ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT canonical_event_revision_canonical_body_check CHECK ((jsonb_typeof(canonical_body) = 'object'::text)),
    CONSTRAINT canonical_event_revision_check CHECK (public.first_party_scope_origin_valid(evidence_scope, origin_class)),
    CONSTRAINT canonical_event_revision_check1 CHECK (((provenance_json ->> 'source_id'::text) = source_id)),
    CONSTRAINT canonical_event_revision_check10 CHECK (((provenance_json ->> 'mapping_version'::text) = mapping_version)),
    CONSTRAINT canonical_event_revision_check11 CHECK (((provenance_json ->> 'approved_mapping_checksum'::text) = approved_mapping_checksum)),
    CONSTRAINT canonical_event_revision_check12 CHECK (((provenance_json ->> 'binding_id'::text) = binding_id)),
    CONSTRAINT canonical_event_revision_check13 CHECK (((provenance_json ->> 'binding_version'::text) = binding_version)),
    CONSTRAINT canonical_event_revision_check14 CHECK (((provenance_json ->> 'binding_checksum'::text) = binding_checksum)),
    CONSTRAINT canonical_event_revision_check15 CHECK (((provenance_json ->> 'canonical_schema_version'::text) = canonical_schema_version)),
    CONSTRAINT canonical_event_revision_check16 CHECK ((((provenance_json ->> 'history_complete'::text))::boolean = history_complete)),
    CONSTRAINT canonical_event_revision_check17 CHECK ((((provenance_json ->> 'mapping_approved_at'::text))::timestamp with time zone = mapping_approved_at)),
    CONSTRAINT canonical_event_revision_check18 CHECK ((((provenance_json ->> 'binding_approved_at'::text))::timestamp with time zone = binding_approved_at)),
    CONSTRAINT canonical_event_revision_check19 CHECK ((((provenance_json ->> 'effective_at'::text))::timestamp with time zone = effective_at)),
    CONSTRAINT canonical_event_revision_check2 CHECK (((provenance_json ->> 'evidence_scope'::text) = (evidence_scope)::text)),
    CONSTRAINT canonical_event_revision_check20 CHECK ((((provenance_json ->> 'applied_at'::text))::timestamp with time zone = applied_at)),
    CONSTRAINT canonical_event_revision_check21 CHECK (((provenance_json ->> 'content_checksum'::text) = provenance_content_checksum)),
    CONSTRAINT canonical_event_revision_check22 CHECK (((revision_json ->> 'revision_id'::text) = revision_id)),
    CONSTRAINT canonical_event_revision_check23 CHECK (((revision_json ->> 'event_id'::text) = event_id)),
    CONSTRAINT canonical_event_revision_check24 CHECK (((revision_json -> 'body'::text) = canonical_body)),
    CONSTRAINT canonical_event_revision_check25 CHECK (((revision_json -> 'provenance'::text) = provenance_json)),
    CONSTRAINT canonical_event_revision_check26 CHECK ((((revision_json ->> 'effective_at'::text))::timestamp with time zone = effective_at)),
    CONSTRAINT canonical_event_revision_check27 CHECK ((((revision_json ->> 'applied_at'::text))::timestamp with time zone = applied_at)),
    CONSTRAINT canonical_event_revision_check28 CHECK (((revision_json ->> 'content_checksum'::text) = content_checksum)),
    CONSTRAINT canonical_event_revision_check3 CHECK (((provenance_json ->> 'origin_class'::text) = (origin_class)::text)),
    CONSTRAINT canonical_event_revision_check4 CHECK (((provenance_json ->> 'replay_id'::text) = replay_id)),
    CONSTRAINT canonical_event_revision_check5 CHECK (((provenance_json ->> 'observation_id'::text) = observation_id)),
    CONSTRAINT canonical_event_revision_check6 CHECK (((provenance_json ->> 'artifact_checksum'::text) = artifact_checksum)),
    CONSTRAINT canonical_event_revision_check7 CHECK ((((provenance_json ->> 'row_ordinal'::text))::bigint = row_ordinal)),
    CONSTRAINT canonical_event_revision_check8 CHECK (((provenance_json ->> 'source_record_id'::text) = source_record_id)),
    CONSTRAINT canonical_event_revision_check9 CHECK (((provenance_json ->> 'mapping_id'::text) = mapping_id)),
    CONSTRAINT canonical_event_revision_content_checksum_check CHECK ((content_checksum ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT canonical_event_revision_provenance_content_checksum_check CHECK ((provenance_content_checksum ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT canonical_event_revision_provenance_json_check CHECK ((jsonb_typeof(provenance_json) = 'object'::text)),
    CONSTRAINT canonical_event_revision_revision_id_check CHECK ((revision_id ~ '^first-party-revision-[0-9a-f]{64}$'::text)),
    CONSTRAINT canonical_event_revision_revision_json_check CHECK ((jsonb_typeof(revision_json) = 'object'::text)),
    CONSTRAINT canonical_event_revision_row_ordinal_check CHECK ((row_ordinal >= 0))
);


--
-- Name: canonical_first_party_event; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.canonical_first_party_event (
    event_id text NOT NULL,
    source_id text NOT NULL,
    evidence_scope public.evidence_scope NOT NULL,
    origin_class public.first_party_origin_class NOT NULL,
    event_kind public.canonical_event_kind NOT NULL,
    logical_source_event_key text NOT NULL,
    created_at timestamp with time zone NOT NULL,
    event_json jsonb NOT NULL,
    CONSTRAINT canonical_first_party_event_check CHECK (public.first_party_scope_origin_valid(evidence_scope, origin_class)),
    CONSTRAINT canonical_first_party_event_check1 CHECK (((event_json ->> 'event_id'::text) = event_id)),
    CONSTRAINT canonical_first_party_event_check2 CHECK (((event_json ->> 'source_id'::text) = source_id)),
    CONSTRAINT canonical_first_party_event_check3 CHECK (((event_json ->> 'evidence_scope'::text) = (evidence_scope)::text)),
    CONSTRAINT canonical_first_party_event_check4 CHECK (((event_json ->> 'origin_class'::text) = (origin_class)::text)),
    CONSTRAINT canonical_first_party_event_check5 CHECK (((event_json ->> 'event_kind'::text) = (event_kind)::text)),
    CONSTRAINT canonical_first_party_event_check6 CHECK (((event_json ->> 'logical_source_event_key'::text) = logical_source_event_key)),
    CONSTRAINT canonical_first_party_event_event_id_check CHECK ((event_id ~ '^first-party-event-[0-9a-f]{64}$'::text)),
    CONSTRAINT canonical_first_party_event_event_json_check CHECK ((jsonb_typeof(event_json) = 'object'::text)),
    CONSTRAINT canonical_first_party_event_logical_source_event_key_check CHECK (public.source_text_nonblank(logical_source_event_key))
);


--
-- Name: canonical_mapping_binding; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.canonical_mapping_binding (
    binding_id text NOT NULL,
    source_id text NOT NULL,
    evidence_scope public.evidence_scope NOT NULL,
    version text NOT NULL,
    binding_checksum text NOT NULL,
    mapping_id text NOT NULL,
    approved_mapping_checksum text NOT NULL,
    event_kind public.canonical_event_kind NOT NULL,
    canonical_schema_version text NOT NULL,
    binding_json jsonb NOT NULL,
    proposed_at timestamp with time zone NOT NULL,
    CONSTRAINT canonical_mapping_binding_approved_mapping_checksum_check CHECK ((approved_mapping_checksum ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT canonical_mapping_binding_binding_checksum_check CHECK ((binding_checksum ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT canonical_mapping_binding_binding_id_check CHECK (public.source_text_nonblank(binding_id)),
    CONSTRAINT canonical_mapping_binding_binding_json_check CHECK ((jsonb_typeof(binding_json) = 'object'::text)),
    CONSTRAINT canonical_mapping_binding_canonical_schema_version_check CHECK (public.source_text_nonblank(canonical_schema_version)),
    CONSTRAINT canonical_mapping_binding_check CHECK (((binding_json ->> 'binding_id'::text) = binding_id)),
    CONSTRAINT canonical_mapping_binding_check1 CHECK (((binding_json ->> 'source_id'::text) = source_id)),
    CONSTRAINT canonical_mapping_binding_check10 CHECK ((binding_checksum = public.first_party_semantic_checksum(binding_json, 'binding_checksum'::text))),
    CONSTRAINT canonical_mapping_binding_check2 CHECK (((binding_json ->> 'evidence_scope'::text) = (evidence_scope)::text)),
    CONSTRAINT canonical_mapping_binding_check3 CHECK (((binding_json ->> 'version'::text) = version)),
    CONSTRAINT canonical_mapping_binding_check4 CHECK (((binding_json ->> 'binding_checksum'::text) = binding_checksum)),
    CONSTRAINT canonical_mapping_binding_check5 CHECK (((binding_json ->> 'mapping_id'::text) = mapping_id)),
    CONSTRAINT canonical_mapping_binding_check6 CHECK (((binding_json ->> 'approved_mapping_checksum'::text) = approved_mapping_checksum)),
    CONSTRAINT canonical_mapping_binding_check7 CHECK (((binding_json ->> 'event_kind'::text) = (event_kind)::text)),
    CONSTRAINT canonical_mapping_binding_check8 CHECK (((binding_json ->> 'canonical_schema_version'::text) = canonical_schema_version)),
    CONSTRAINT canonical_mapping_binding_check9 CHECK ((((binding_json ->> 'proposed_at'::text))::timestamp with time zone = proposed_at)),
    CONSTRAINT canonical_mapping_binding_version_check CHECK (public.source_text_nonblank(version))
);


--
-- Name: canonical_revision_observation; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.canonical_revision_observation (
    revision_id text NOT NULL,
    observation_id text NOT NULL,
    replay_id text NOT NULL,
    linked_at timestamp with time zone NOT NULL,
    link_json jsonb NOT NULL,
    CONSTRAINT canonical_revision_observation_check CHECK (((link_json ->> 'revision_id'::text) = revision_id)),
    CONSTRAINT canonical_revision_observation_check1 CHECK (((link_json ->> 'observation_id'::text) = observation_id)),
    CONSTRAINT canonical_revision_observation_check2 CHECK (((link_json ->> 'replay_id'::text) = replay_id))
);


--
-- Name: captured_artifact; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.captured_artifact (
    receipt_id text NOT NULL,
    source_id text NOT NULL,
    evidence_scope public.evidence_scope NOT NULL,
    capture_format public.capture_format NOT NULL,
    inner_format public.capture_format,
    artifact_checksum text NOT NULL,
    byte_count bigint NOT NULL,
    vault_path text NOT NULL,
    completeness text NOT NULL,
    received_at timestamp with time zone NOT NULL,
    CONSTRAINT captured_artifact_artifact_checksum_check CHECK ((artifact_checksum ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT captured_artifact_byte_count_check CHECK ((byte_count >= 0)),
    CONSTRAINT captured_artifact_check CHECK ((((capture_format = 'encrypted_file_drop'::public.capture_format) AND (inner_format = ANY (ARRAY['csv'::public.capture_format, 'json'::public.capture_format, 'ndjson'::public.capture_format]))) OR ((capture_format <> 'encrypted_file_drop'::public.capture_format) AND (inner_format IS NULL)))),
    CONSTRAINT captured_artifact_completeness_check CHECK ((completeness = ANY (ARRAY['complete'::text, 'unestablished'::text]))),
    CONSTRAINT captured_artifact_receipt_id_check CHECK (public.source_text_nonblank(receipt_id)),
    CONSTRAINT captured_artifact_source_id_check CHECK (public.source_text_nonblank(source_id)),
    CONSTRAINT captured_artifact_vault_path_check CHECK (public.source_text_nonblank(vault_path))
);


--
-- Name: consent; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.consent (
    person_id text NOT NULL,
    basis text NOT NULL,
    recorded_at timestamp with time zone DEFAULT now() NOT NULL,
    source_doc text
);


--
-- Name: current_candidate_admission; Type: VIEW; Schema: public; Owner: -
--

CREATE VIEW public.current_candidate_admission AS
 SELECT effect_id,
    decision_id,
    subject_node_id,
    provisional_household_id,
    evidence_scope,
    origin_class,
    applied_config_checksum,
    state,
    withdraws_effect_id,
    admitted_at,
    withdrawn_at,
    admission_json
   FROM public.candidate_admission_history eligible
  WHERE ((state = 'eligible'::text) AND (NOT (EXISTS ( SELECT 1
           FROM public.candidate_admission_history withdrawn
          WHERE ((withdrawn.state = 'withdrawn'::text) AND (withdrawn.withdraws_effect_id = eligible.effect_id))))));


--
-- Name: delivery_receipt; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.delivery_receipt (
    delivery_key text NOT NULL,
    render_id text NOT NULL,
    channel text NOT NULL,
    event_id text,
    state text NOT NULL,
    claim_token text,
    lease_until timestamp with time zone,
    attempt integer DEFAULT 0 NOT NULL,
    claimed_at timestamp with time zone,
    finished_at timestamp with time zone,
    delivered_at timestamp with time zone,
    transport_message_id text,
    latency_seconds double precision,
    failure text DEFAULT ''::text NOT NULL,
    retryable boolean,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    manifest jsonb DEFAULT '{}'::jsonb NOT NULL,
    artifact_paths jsonb DEFAULT '[]'::jsonb NOT NULL,
    accepted_at timestamp with time zone,
    body_ref text,
    CONSTRAINT delivery_receipt_attempt_check CHECK ((attempt >= 0)),
    CONSTRAINT delivery_receipt_claim_shape CHECK ((((state = 'claimed'::text) AND (claim_token IS NOT NULL) AND (lease_until IS NOT NULL)) OR ((state <> 'claimed'::text) AND (claim_token IS NULL) AND (lease_until IS NULL)))),
    CONSTRAINT delivery_receipt_delivered_shape CHECK ((((state = 'delivered'::text) AND (delivered_at IS NOT NULL)) OR (state <> 'delivered'::text))),
    CONSTRAINT delivery_receipt_latency_seconds_check CHECK (((latency_seconds IS NULL) OR (latency_seconds >= (0)::double precision))),
    CONSTRAINT delivery_receipt_state_check CHECK ((state = ANY (ARRAY['pending'::text, 'claimed'::text, 'delivered'::text, 'failed'::text])))
);


--
-- Name: detector_decision; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.detector_decision (
    decision_id text NOT NULL,
    detector public.detector_kind NOT NULL,
    state public.detector_decision_state NOT NULL,
    subject_node_id text NOT NULL,
    evidence_scope public.evidence_scope NOT NULL,
    origin_class public.first_party_origin_class NOT NULL,
    policy_version text NOT NULL,
    policy_checksum text NOT NULL,
    applied_config_checksum text NOT NULL,
    reason_input_checksum text NOT NULL,
    cutoff timestamp with time zone NOT NULL,
    strength double precision NOT NULL,
    prior_decision_id text,
    invalidating_revision_id text,
    decided_at timestamp with time zone NOT NULL,
    decision_json jsonb NOT NULL,
    CONSTRAINT detector_decision_applied_config_checksum_check CHECK ((applied_config_checksum ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT detector_decision_check CHECK (public.first_party_scope_origin_valid(evidence_scope, origin_class)),
    CONSTRAINT detector_decision_check1 CHECK (((decision_json ->> 'decision_id'::text) = decision_id)),
    CONSTRAINT detector_decision_check10 CHECK ((reason_input_checksum = public.first_party_semantic_checksum((decision_json -> 'reason_inputs'::text), '__no_such_key__'::text))),
    CONSTRAINT detector_decision_check2 CHECK (((decision_json ->> 'detector'::text) = (detector)::text)),
    CONSTRAINT detector_decision_check3 CHECK (((decision_json ->> 'state'::text) = (state)::text)),
    CONSTRAINT detector_decision_check4 CHECK (((decision_json ->> 'subject_node_id'::text) = subject_node_id)),
    CONSTRAINT detector_decision_check5 CHECK (((decision_json ->> 'evidence_scope'::text) = (evidence_scope)::text)),
    CONSTRAINT detector_decision_check6 CHECK (((decision_json ->> 'origin_class'::text) = (origin_class)::text)),
    CONSTRAINT detector_decision_check7 CHECK (((decision_json ->> 'policy_checksum'::text) = policy_checksum)),
    CONSTRAINT detector_decision_check8 CHECK (((decision_json ->> 'applied_config_checksum'::text) = applied_config_checksum)),
    CONSTRAINT detector_decision_check9 CHECK (((decision_json ->> 'reason_input_checksum'::text) = reason_input_checksum)),
    CONSTRAINT detector_decision_decision_id_check CHECK (public.source_text_nonblank(decision_id)),
    CONSTRAINT detector_decision_decision_json_check CHECK ((jsonb_typeof(decision_json) = 'object'::text)),
    CONSTRAINT detector_decision_reason_input_checksum_check CHECK ((reason_input_checksum ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT detector_decision_strength_check CHECK (((strength >= (0)::double precision) AND (strength <= (1)::double precision)))
);


--
-- Name: detector_decision_dependency; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.detector_decision_dependency (
    decision_id text NOT NULL,
    revision_id text NOT NULL
);


--
-- Name: detector_policy; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.detector_policy (
    version text NOT NULL,
    policy_checksum text NOT NULL,
    applied_config_checksum text NOT NULL,
    policy_json jsonb NOT NULL,
    created_at timestamp with time zone NOT NULL,
    CONSTRAINT detector_policy_applied_config_checksum_check CHECK ((applied_config_checksum ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT detector_policy_check CHECK (((policy_json ->> 'version'::text) = version)),
    CONSTRAINT detector_policy_check1 CHECK (((policy_json ->> 'policy_checksum'::text) = policy_checksum)),
    CONSTRAINT detector_policy_check2 CHECK (((policy_json ->> 'applied_config_checksum'::text) = applied_config_checksum)),
    CONSTRAINT detector_policy_check3 CHECK ((((policy_json ->> 'created_at'::text))::timestamp with time zone = created_at)),
    CONSTRAINT detector_policy_check4 CHECK ((policy_checksum = public.first_party_semantic_checksum(policy_json, 'policy_checksum'::text))),
    CONSTRAINT detector_policy_policy_checksum_check CHECK ((policy_checksum ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT detector_policy_policy_json_check CHECK ((jsonb_typeof(policy_json) = 'object'::text)),
    CONSTRAINT detector_policy_version_check CHECK (public.source_text_nonblank(version))
);


--
-- Name: dial; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.dial (
    dial text NOT NULL,
    value double precision,
    flag boolean,
    reason text NOT NULL,
    set_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT dial_has_exactly_one_value CHECK (((value IS NULL) <> (flag IS NULL)))
);


--
-- Name: enrich_cache; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.enrich_cache (
    household_id text NOT NULL,
    field_name text NOT NULL,
    source text NOT NULL,
    value jsonb,
    as_of timestamp with time zone,
    ttl_class public.ttl_class NOT NULL
);


--
-- Name: entity_route_evidence; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.entity_route_evidence (
    entity_identity text NOT NULL,
    route text NOT NULL,
    address_join_key text NOT NULL,
    disposition text NOT NULL,
    observed_at date,
    origin_kind text NOT NULL,
    origin_ref text NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT entity_route_evidence_disposition_check CHECK ((disposition = ANY (ARRAY['live'::text, 'dead_end'::text]))),
    CONSTRAINT entity_route_evidence_join_key_version CHECK ((address_join_key ~ '^mip-address-v1:[0-9a-f]{64}$'::text))
);


--
-- Name: evaluation_artifact_lineage; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.evaluation_artifact_lineage (
    run_id text NOT NULL,
    kind text NOT NULL,
    artifact_id text NOT NULL,
    parent_artifact_id text,
    checksum text,
    location text,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT evaluation_artifact_lineage_kind_check CHECK ((kind = ANY (ARRAY['dossier'::text, 'render'::text, 'evidence'::text, 'export'::text, 'replay'::text])))
);


--
-- Name: evaluation_comparison; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.evaluation_comparison (
    comparison_id text NOT NULL,
    run_ids jsonb NOT NULL,
    controlled boolean NOT NULL,
    changed_dimensions jsonb DEFAULT '[]'::jsonb NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    varied_dimension text DEFAULT 'profile'::text NOT NULL,
    CONSTRAINT evaluation_comparison_varied_dimension_check CHECK ((varied_dimension = ANY (ARRAY['profile'::text, 'seed'::text, 'run_mode'::text, 'cache'::text, 'prompts'::text, 'configuration'::text, 'scoring'::text, 'code'::text, 'schema'::text, 'pricing'::text, 'panel'::text, 'optional_stages'::text])))
);


--
-- Name: evaluation_comparison_membership; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.evaluation_comparison_membership (
    comparison_id text NOT NULL,
    run_id text NOT NULL,
    ordinal integer NOT NULL,
    CONSTRAINT evaluation_comparison_membership_ordinal_check CHECK ((ordinal >= 1))
);


--
-- Name: evaluation_correction_intent; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.evaluation_correction_intent (
    intent_id text NOT NULL,
    run_id text NOT NULL,
    claim_id text NOT NULL,
    render_id text NOT NULL,
    household_id text NOT NULL,
    target_slot text NOT NULL,
    old_value jsonb DEFAULT '{}'::jsonb NOT NULL,
    new_value jsonb DEFAULT '{}'::jsonb NOT NULL,
    correction jsonb NOT NULL,
    derived_request jsonb DEFAULT '{}'::jsonb NOT NULL,
    actor text NOT NULL,
    state text NOT NULL,
    correction_ref text,
    derived_run_id text,
    reason text,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT evaluation_correction_intent_state_check CHECK ((state = ANY (ARRAY['intended'::text, 'mutated'::text, 'queued'::text, 'linked'::text, 'completed'::text, 'abandoned'::text])))
);


--
-- Name: evaluation_correction_link; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.evaluation_correction_link (
    run_id text NOT NULL,
    claim_id text NOT NULL,
    correction_ref text NOT NULL,
    derived_run_id text,
    created_at timestamp with time zone DEFAULT now() NOT NULL
);


--
-- Name: evaluation_execution_lease; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.evaluation_execution_lease (
    only_row boolean DEFAULT true NOT NULL,
    job_id text,
    owner text,
    expires_at timestamp with time zone,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT evaluation_execution_lease_only_row_check CHECK (only_row)
);


--
-- Name: evaluation_experiment; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.evaluation_experiment (
    experiment_id text NOT NULL,
    subject_id text NOT NULL,
    title text NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    hypothesis text DEFAULT ''::text NOT NULL,
    notes text DEFAULT ''::text NOT NULL,
    comparison_controls jsonb DEFAULT '[]'::jsonb NOT NULL
);


--
-- Name: evaluation_experiment_membership; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.evaluation_experiment_membership (
    experiment_id text NOT NULL,
    run_id text NOT NULL,
    added_at timestamp with time zone DEFAULT now() NOT NULL
);


--
-- Name: evaluation_feedback; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.evaluation_feedback (
    feedback_id text NOT NULL,
    scope text NOT NULL,
    label text NOT NULL,
    rubric_version text NOT NULL,
    run_id text,
    comparison_id text,
    claim_id text,
    stage text,
    response jsonb DEFAULT '{}'::jsonb NOT NULL,
    supersedes text,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    actor text NOT NULL,
    actor_type text DEFAULT 'human'::text NOT NULL,
    CONSTRAINT evaluation_feedback_actor_type_check CHECK ((actor_type = 'human'::text)),
    CONSTRAINT evaluation_feedback_check CHECK (((run_id IS NOT NULL) OR (comparison_id IS NOT NULL))),
    CONSTRAINT evaluation_feedback_label_check CHECK ((label = ANY (ARRAY['accurate'::text, 'inaccurate'::text, 'unsupported'::text, 'wrong_identity'::text, 'stale'::text, 'sensitive'::text, 'preferred'::text, 'not_preferred'::text, 'useful_new'::text, 'correct_known'::text, 'irrelevant'::text]))),
    CONSTRAINT evaluation_feedback_scope_check CHECK ((scope = ANY (ARRAY['run'::text, 'comparison'::text, 'claim'::text, 'stage'::text, 'section'::text])))
);


--
-- Name: evaluation_golden_case_link; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.evaluation_golden_case_link (
    golden_case_id text NOT NULL,
    seed_revision_id text NOT NULL,
    source_run_id text NOT NULL,
    expected jsonb DEFAULT '{}'::jsonb NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL
);


--
-- Name: evaluation_job; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.evaluation_job (
    job_id text NOT NULL,
    run_id text NOT NULL,
    state text NOT NULL,
    sequence bigint NOT NULL,
    lease_owner text,
    lease_expires_at timestamp with time zone,
    cancel_requested_at timestamp with time zone,
    possible_cost numeric(12,4) DEFAULT 0 NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    candidate_effect_id text,
    CONSTRAINT evaluation_job_check CHECK (((state = ANY (ARRAY['leased'::text, 'running'::text])) = (lease_owner IS NOT NULL))),
    CONSTRAINT evaluation_job_possible_cost_check CHECK ((possible_cost >= (0)::numeric)),
    CONSTRAINT evaluation_job_state_check CHECK ((state = ANY (ARRAY['queued'::text, 'leased'::text, 'running'::text, 'completed'::text, 'completed_degraded'::text, 'parked'::text, 'held_budget'::text, 'cancelled'::text, 'attention_required'::text, 'failed'::text])))
);


--
-- Name: evaluation_job_event; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.evaluation_job_event (
    event_id text NOT NULL,
    job_id text NOT NULL,
    run_id text NOT NULL,
    state text NOT NULL,
    detail jsonb DEFAULT '{}'::jsonb NOT NULL,
    at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT evaluation_job_event_state_check CHECK ((state = ANY (ARRAY['queued'::text, 'leased'::text, 'running'::text, 'completed'::text, 'completed_degraded'::text, 'parked'::text, 'held_budget'::text, 'cancelled'::text, 'attention_required'::text, 'failed'::text])))
);


--
-- Name: evaluation_job_sequence; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.evaluation_job_sequence
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: evaluation_provider_call; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.evaluation_provider_call (
    call_id text NOT NULL,
    run_id text NOT NULL,
    stage text NOT NULL,
    attempt integer NOT NULL,
    task public.task_kind NOT NULL,
    outcome text NOT NULL,
    model text,
    tokens_in integer DEFAULT 0 NOT NULL,
    tokens_out integer DEFAULT 0 NOT NULL,
    searches_used integer DEFAULT 0 NOT NULL,
    duration_ms integer DEFAULT 0 NOT NULL,
    cost numeric(12,4) DEFAULT 0 NOT NULL,
    error_code text,
    research_run_id text,
    render_id text,
    started_at timestamp with time zone,
    completed_at timestamp with time zone,
    provider_attempt_ordinal integer DEFAULT 1 NOT NULL,
    requested_route jsonb DEFAULT '[]'::jsonb NOT NULL,
    provider text,
    gateway text,
    search_backend text,
    prompt_version text,
    prompt_hash text,
    output_schema_version text,
    input_price_per_mtok numeric(12,6) DEFAULT 0 NOT NULL,
    output_price_per_mtok numeric(12,6) DEFAULT 0 NOT NULL,
    search_price numeric(12,6) DEFAULT 0 NOT NULL,
    possible_cost_low numeric(12,4) DEFAULT 0 NOT NULL,
    possible_cost_high numeric(12,4) DEFAULT 0 NOT NULL,
    refusal_reason text,
    response_ref text,
    response_checksum text,
    dispatched_at timestamp with time zone,
    CONSTRAINT evaluation_provider_call_attempt_check CHECK ((attempt >= 1)),
    CONSTRAINT evaluation_provider_call_check CHECK ((possible_cost_high >= possible_cost_low)),
    CONSTRAINT evaluation_provider_call_input_price_per_mtok_check CHECK ((input_price_per_mtok >= (0)::numeric)),
    CONSTRAINT evaluation_provider_call_nonnegative CHECK (((tokens_in >= 0) AND (tokens_out >= 0) AND (searches_used >= 0) AND (duration_ms >= 0) AND (cost >= (0)::numeric))),
    CONSTRAINT evaluation_provider_call_outcome_check CHECK ((outcome = ANY (ARRAY['intended'::text, 'completed'::text, 'refused'::text, 'schema_error'::text, 'pre_dispatch_failed'::text, 'failed'::text, 'provider_outcome_unknown'::text]))),
    CONSTRAINT evaluation_provider_call_output_price_per_mtok_check CHECK ((output_price_per_mtok >= (0)::numeric)),
    CONSTRAINT evaluation_provider_call_possible_cost_low_check CHECK ((possible_cost_low >= (0)::numeric)),
    CONSTRAINT evaluation_provider_call_prompt_hash_check CHECK (((prompt_hash IS NULL) OR (prompt_hash ~ '^[a-f0-9]{64}$'::text))),
    CONSTRAINT evaluation_provider_call_provider_attempt_ordinal_check CHECK ((provider_attempt_ordinal >= 1)),
    CONSTRAINT evaluation_provider_call_response_checksum_check CHECK (((response_checksum IS NULL) OR (response_checksum ~ '^[a-f0-9]{64}$'::text))),
    CONSTRAINT evaluation_provider_call_search_price_check CHECK ((search_price >= (0)::numeric)),
    CONSTRAINT evaluation_provider_call_terminal_time CHECK ((((outcome = 'intended'::text) AND (completed_at IS NULL)) OR ((outcome <> 'intended'::text) AND (completed_at IS NOT NULL))))
);


--
-- Name: evaluation_quality_cohort; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.evaluation_quality_cohort (
    cohort_id text NOT NULL,
    name text NOT NULL,
    metric_version text NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL
);


--
-- Name: evaluation_quality_cohort_membership; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.evaluation_quality_cohort_membership (
    cohort_id text NOT NULL,
    run_id text NOT NULL
);


--
-- Name: evaluation_quality_metric; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.evaluation_quality_metric (
    metric_id text NOT NULL,
    cohort_run_ids jsonb NOT NULL,
    denominator integer NOT NULL,
    human_feedback_count integer NOT NULL,
    preferred_count integer NOT NULL,
    known_cost numeric(12,4) DEFAULT 0 NOT NULL,
    possible_cost numeric(12,4) DEFAULT 0 NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    cohort_id text,
    metric_version text DEFAULT 'phase6-v1'::text NOT NULL,
    label_counts jsonb DEFAULT '{}'::jsonb NOT NULL,
    preference_denominator integer DEFAULT 0 NOT NULL,
    comparison_excluded_count integer DEFAULT 0 NOT NULL,
    CONSTRAINT evaluation_quality_metric_comparison_excluded_count_check CHECK ((comparison_excluded_count >= 0)),
    CONSTRAINT evaluation_quality_metric_denominator_check CHECK ((denominator >= 0)),
    CONSTRAINT evaluation_quality_metric_human_feedback_count_check CHECK ((human_feedback_count >= 0)),
    CONSTRAINT evaluation_quality_metric_named_cohort CHECK (((cohort_id IS NOT NULL) OR (metric_version = 'legacy'::text))),
    CONSTRAINT evaluation_quality_metric_preference_denominator_check CHECK ((preference_denominator >= 0)),
    CONSTRAINT evaluation_quality_metric_preferred_count_check CHECK ((preferred_count >= 0))
);


--
-- Name: evaluation_rubric_version; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.evaluation_rubric_version (
    rubric_version_id text NOT NULL,
    scope text NOT NULL,
    schema_json jsonb NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT evaluation_rubric_version_scope_check CHECK ((scope = ANY (ARRAY['run'::text, 'comparison'::text, 'claim'::text, 'stage'::text, 'section'::text])))
);


--
-- Name: evaluation_run; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.evaluation_run (
    run_id text NOT NULL,
    seed_revision_id text NOT NULL,
    experiment_id text,
    mode text NOT NULL,
    state text NOT NULL,
    snapshot jsonb NOT NULL,
    sandbox_person_id text,
    sandbox_household_id text,
    retry_of text,
    derived_from text,
    derivation text,
    preflight_fingerprint text NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    archived_at timestamp with time zone,
    request_hash text,
    failure_reason text,
    CONSTRAINT evaluation_run_derivation_check CHECK ((derivation = ANY (ARRAY['retry'::text, 'correction'::text, 'rerender'::text, 'replay'::text, 'replicate'::text]))),
    CONSTRAINT evaluation_run_mode_check CHECK ((mode = ANY (ARRAY['full'::text, 'reuse'::text, 'replicate'::text, 'rerender'::text, 'replay'::text]))),
    CONSTRAINT evaluation_run_preflight_fingerprint_check CHECK ((preflight_fingerprint ~ '^[a-f0-9]{64}$'::text)),
    CONSTRAINT evaluation_run_request_hash_shape CHECK (((request_hash IS NULL) OR (request_hash ~ '^[a-f0-9]{64}$'::text))),
    CONSTRAINT evaluation_run_state_check CHECK ((state = ANY (ARRAY['created'::text, 'queued'::text, 'leased'::text, 'running'::text, 'completed'::text, 'completed_degraded'::text, 'parked'::text, 'held_budget'::text, 'ambiguous'::text, 'not_found'::text, 'rejected'::text, 'cancelled'::text, 'attention_required'::text, 'failed'::text, 'archived'::text])))
);


--
-- Name: evaluation_seed_revision; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.evaluation_seed_revision (
    revision_id text NOT NULL,
    subject_id text NOT NULL,
    version integer NOT NULL,
    identity jsonb NOT NULL,
    assertions jsonb DEFAULT '[]'::jsonb NOT NULL,
    research_seed jsonb NOT NULL,
    research_seed_json text NOT NULL,
    content_hash text NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    created_by text NOT NULL,
    supersedes_seed_revision_id text,
    candidate_effect_id text,
    CONSTRAINT evaluation_seed_revision_content_hash_check CHECK ((content_hash ~ '^[a-f0-9]{64}$'::text)),
    CONSTRAINT evaluation_seed_revision_version_check CHECK ((version >= 1))
);


--
-- Name: evaluation_stage_event; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.evaluation_stage_event (
    event_id text NOT NULL,
    run_id text NOT NULL,
    stage text NOT NULL,
    attempt integer NOT NULL,
    state text NOT NULL,
    detail jsonb DEFAULT '{}'::jsonb NOT NULL,
    cache_outcome text NOT NULL,
    started_at timestamp with time zone,
    completed_at timestamp with time zone,
    CONSTRAINT evaluation_stage_event_attempt_check CHECK ((attempt >= 1)),
    CONSTRAINT evaluation_stage_event_cache_outcome_check CHECK ((cache_outcome = ANY (ARRAY['miss'::text, 'hit'::text, 'inherited'::text, 'bypassed'::text, 'unavailable'::text]))),
    CONSTRAINT evaluation_stage_event_state_check CHECK ((state = ANY (ARRAY['pending'::text, 'running'::text, 'completed'::text, 'advanced'::text, 'deferred'::text, 'cut'::text, 'held_budget'::text, 'rejected'::text, 'skipped'::text, 'cancelled'::text, 'failed'::text, 'provider_outcome_unknown'::text]))),
    CONSTRAINT evaluation_stage_event_time_shape CHECK ((((state = 'pending'::text) AND (completed_at IS NULL)) OR ((state = 'running'::text) AND (started_at IS NOT NULL) AND (completed_at IS NULL)) OR ((state <> ALL (ARRAY['pending'::text, 'running'::text])) AND (completed_at IS NOT NULL))))
);


--
-- Name: evaluation_subject; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.evaluation_subject (
    subject_id text NOT NULL,
    display_name text NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    archived_at timestamp with time zone
);


--
-- Name: event; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.event (
    event_id text NOT NULL,
    person_id text NOT NULL,
    match_id text,
    kind public.event_kind NOT NULL,
    sensitivity public.sensitivity DEFAULT 'none'::public.sensitivity NOT NULL,
    occurred_at timestamp with time zone NOT NULL,
    summary text NOT NULL,
    evidence jsonb DEFAULT '{}'::jsonb NOT NULL
);


--
-- Name: event_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.event_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: exploration_appearance_link; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.exploration_appearance_link (
    cohort_id text NOT NULL,
    household_ref text NOT NULL,
    appearance_ref text NOT NULL,
    linked_at timestamp with time zone NOT NULL,
    CONSTRAINT exploration_appearance_link_appearance_ref_check CHECK (public.source_text_nonblank(appearance_ref)),
    CONSTRAINT exploration_appearance_link_household_ref_check CHECK (public.source_text_nonblank(household_ref))
);


--
-- Name: exploration_cohort; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.exploration_cohort (
    cohort_id text NOT NULL,
    render_ref text NOT NULL,
    period_ref text NOT NULL,
    seed text NOT NULL,
    model_version text NOT NULL,
    denominator integer NOT NULL,
    exploration_capacity integer NOT NULL,
    ordinary_capacity integer NOT NULL,
    content_checksum text NOT NULL,
    cohort_json jsonb NOT NULL,
    CONSTRAINT exploration_cohort_check CHECK (((cohort_json ->> 'cohort_id'::text) = cohort_id)),
    CONSTRAINT exploration_cohort_check1 CHECK (((cohort_json ->> 'render_ref'::text) = render_ref)),
    CONSTRAINT exploration_cohort_check10 CHECK ((content_checksum = public.learning_checksum((((cohort_json - 'cohort_id'::text) - 'content_checksum'::text) - 'sealed_at'::text)))),
    CONSTRAINT exploration_cohort_check11 CHECK ((cohort_id = ('exploration-cohort-'::text || content_checksum))),
    CONSTRAINT exploration_cohort_check2 CHECK (((cohort_json ->> 'content_checksum'::text) = content_checksum)),
    CONSTRAINT exploration_cohort_check3 CHECK (((cohort_json #>> '{plan,period_ref}'::text[]) = period_ref)),
    CONSTRAINT exploration_cohort_check4 CHECK (((cohort_json #>> '{plan,seed}'::text[]) = seed)),
    CONSTRAINT exploration_cohort_check5 CHECK (((cohort_json #>> '{plan,model_version}'::text[]) = model_version)),
    CONSTRAINT exploration_cohort_check6 CHECK ((((cohort_json #>> '{plan,denominator}'::text[]))::integer = denominator)),
    CONSTRAINT exploration_cohort_check7 CHECK ((((cohort_json #>> '{plan,exploration_capacity}'::text[]))::integer = exploration_capacity)),
    CONSTRAINT exploration_cohort_check8 CHECK ((((cohort_json #>> '{plan,ordinary_capacity}'::text[]))::integer = ordinary_capacity)),
    CONSTRAINT exploration_cohort_check9 CHECK ((denominator = jsonb_array_length((cohort_json #> '{plan,pool}'::text[])))),
    CONSTRAINT exploration_cohort_cohort_id_check CHECK (public.source_text_nonblank(cohort_id)),
    CONSTRAINT exploration_cohort_cohort_json_check CHECK ((jsonb_typeof(cohort_json) = 'object'::text)),
    CONSTRAINT exploration_cohort_content_checksum_check CHECK ((content_checksum ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT exploration_cohort_denominator_check CHECK ((denominator >= 0)),
    CONSTRAINT exploration_cohort_exploration_capacity_check CHECK ((exploration_capacity >= 0)),
    CONSTRAINT exploration_cohort_model_version_check CHECK (public.source_text_nonblank(model_version)),
    CONSTRAINT exploration_cohort_ordinary_capacity_check CHECK ((ordinary_capacity >= 0)),
    CONSTRAINT exploration_cohort_period_ref_check CHECK (public.source_text_nonblank(period_ref)),
    CONSTRAINT exploration_cohort_seed_check CHECK (public.source_text_nonblank(seed))
);


--
-- Name: fact; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.fact (
    fact_id text NOT NULL,
    person_id text,
    household_id text,
    half public.fact_half DEFAULT 'inside'::public.fact_half NOT NULL,
    category text NOT NULL,
    sensitivity public.sensitivity DEFAULT 'none'::public.sensitivity NOT NULL,
    body jsonb DEFAULT '{}'::jsonb NOT NULL,
    source_kind public.source_kind NOT NULL,
    source_url text,
    source_ref text,
    confidence numeric(3,2) DEFAULT 0.50 NOT NULL,
    source_date date,
    date_status public.date_status DEFAULT 'dated'::public.date_status NOT NULL,
    valid_from timestamp with time zone DEFAULT now() NOT NULL,
    valid_to timestamp with time zone,
    research_run_id text,
    corroborating_runs integer DEFAULT 0 NOT NULL,
    retrieved_at timestamp with time zone DEFAULT now() NOT NULL,
    created_by text NOT NULL,
    CONSTRAINT fact_attaches_to_someone CHECK (((person_id IS NOT NULL) OR (household_id IS NOT NULL))),
    CONSTRAINT fact_confidence_range CHECK (((confidence >= (0)::numeric) AND (confidence <= (1)::numeric))),
    CONSTRAINT fact_date_field_present CHECK ((NOT ((source_date IS NULL) AND (date_status = 'dated'::public.date_status)))),
    CONSTRAINT fact_llm_research_provenance CHECK (((source_kind <> 'llm_research'::public.source_kind) OR ((research_run_id IS NOT NULL) AND (source_url IS NOT NULL))))
);


--
-- Name: fact_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.fact_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: fact_source_record; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.fact_source_record (
    fact_id text NOT NULL,
    source_kind public.identity_source_kind NOT NULL,
    upstream_id text NOT NULL,
    linked_at timestamp with time zone DEFAULT now() NOT NULL
);


--
-- Name: family_relationship_fact; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.family_relationship_fact (
    relationship_fact_id text NOT NULL,
    event_id text,
    revision_id text,
    source_id text,
    evidence_scope public.evidence_scope,
    origin_class public.first_party_origin_class,
    subject_node_id text,
    related_subject_node_id text,
    relationship_class text,
    related_age_eligibility text NOT NULL,
    declared_basis text,
    effective_at timestamp with time zone NOT NULL,
    fact_json jsonb NOT NULL,
    relationship_origin text DEFAULT 'first_party'::text NOT NULL,
    research_household_id text,
    research_subject_key text,
    research_related_subject_key text,
    relationship_type text,
    confidence_tier text,
    source_url text,
    source_date date,
    valid_from timestamp with time zone,
    valid_to timestamp with time zone,
    supersedes_fact_id text,
    supersession_reason text,
    research_json jsonb,
    CONSTRAINT family_relationship_fact_check CHECK ((subject_node_id <> related_subject_node_id)),
    CONSTRAINT family_relationship_fact_check1 CHECK (((fact_json ->> 'relationship_fact_id'::text) = relationship_fact_id)),
    CONSTRAINT family_relationship_fact_check10 CHECK (((fact_json ->> 'declared_basis'::text) = declared_basis)),
    CONSTRAINT family_relationship_fact_check11 CHECK ((((fact_json ->> 'effective_at'::text))::timestamp with time zone = effective_at)),
    CONSTRAINT family_relationship_fact_check2 CHECK (((fact_json ->> 'revision_id'::text) = revision_id)),
    CONSTRAINT family_relationship_fact_check3 CHECK (((fact_json ->> 'source_id'::text) = source_id)),
    CONSTRAINT family_relationship_fact_check4 CHECK (((fact_json ->> 'evidence_scope'::text) = (evidence_scope)::text)),
    CONSTRAINT family_relationship_fact_check5 CHECK (((fact_json ->> 'origin_class'::text) = (origin_class)::text)),
    CONSTRAINT family_relationship_fact_check6 CHECK (((fact_json ->> 'subject_node_id'::text) = subject_node_id)),
    CONSTRAINT family_relationship_fact_check7 CHECK (((fact_json ->> 'related_subject_node_id'::text) = related_subject_node_id)),
    CONSTRAINT family_relationship_fact_check8 CHECK (((fact_json ->> 'relationship_class'::text) = relationship_class)),
    CONSTRAINT family_relationship_fact_check9 CHECK (((fact_json ->> 'related_age_eligibility'::text) = related_age_eligibility)),
    CONSTRAINT family_relationship_fact_confidence_tier_check CHECK ((confidence_tier = ANY (ARRAY['confirmed'::text, 'probable'::text, 'unresolved'::text]))),
    CONSTRAINT family_relationship_fact_declared_basis_check CHECK ((declared_basis = ANY (ARRAY['source_household'::text, 'source_dependent_record'::text, 'source_booking_party'::text, 'source_explicit_link'::text]))),
    CONSTRAINT family_relationship_fact_fact_json_check CHECK ((jsonb_typeof(fact_json) = 'object'::text)),
    CONSTRAINT family_relationship_fact_fact_json_check1 CHECK (((fact_json)::text !~* '"(dob|date_of_birth|birth_date|birthdate|full_birthdate)"[[:space:]]*:'::text)),
    CONSTRAINT family_relationship_fact_related_age_eligibility_check CHECK ((related_age_eligibility = ANY (ARRAY['adult'::text, 'minor'::text, 'unknown'::text]))),
    CONSTRAINT family_relationship_fact_relationship_class_check CHECK ((relationship_class = ANY (ARRAY['parent_of'::text, 'guardian_of'::text, 'dependent_of'::text]))),
    CONSTRAINT family_relationship_fact_relationship_fact_id_check CHECK ((relationship_fact_id ~ '^family-relationship-[0-9a-f]{64}$'::text)),
    CONSTRAINT family_relationship_fact_relationship_origin_check CHECK ((relationship_origin = ANY (ARRAY['first_party'::text, 'research'::text]))),
    CONSTRAINT family_relationship_fact_relationship_type_check CHECK ((relationship_type = ANY (ARRAY['SPOUSE'::text, 'PARTNER'::text, 'PARENT'::text, 'CHILD'::text, 'CHILD_IN_LAW'::text, 'SIBLING'::text, 'CO_OWNER'::text, 'CO_PARTY'::text]))),
    CONSTRAINT family_relationship_fact_research_json_check CHECK (((research_json IS NULL) OR (jsonb_typeof(research_json) = 'object'::text))),
    CONSTRAINT family_relationship_fact_supersession_reason_check CHECK ((supersession_reason = ANY (ARRAY['dissolved'::text, 'corrected'::text, 'superseded_by_first_party'::text, 'member_correction'::text]))),
    CONSTRAINT family_relationship_first_party_row_is_complete CHECK (((relationship_origin <> 'first_party'::text) OR ((event_id IS NOT NULL) AND (revision_id IS NOT NULL) AND (source_id IS NOT NULL) AND (evidence_scope IS NOT NULL) AND (origin_class IS NOT NULL) AND (subject_node_id IS NOT NULL) AND (related_subject_node_id IS NOT NULL) AND (relationship_class IS NOT NULL) AND (declared_basis IS NOT NULL) AND (research_household_id IS NULL) AND (research_subject_key IS NULL) AND (research_related_subject_key IS NULL) AND (relationship_type IS NULL) AND (confidence_tier IS NULL) AND (source_url IS NULL) AND (source_date IS NULL) AND (valid_from IS NULL) AND (valid_to IS NULL) AND (supersedes_fact_id IS NULL) AND (supersession_reason IS NULL) AND (research_json IS NULL)))),
    CONSTRAINT family_relationship_research_document_agrees CHECK (((relationship_origin <> 'research'::text) OR ((NOT ((research_json ->> 'relationship_fact_id'::text) IS DISTINCT FROM relationship_fact_id)) AND (NOT ((research_json ->> 'household_id'::text) IS DISTINCT FROM research_household_id)) AND (NOT ((research_json ->> 'subject_key'::text) IS DISTINCT FROM research_subject_key)) AND (NOT ((research_json ->> 'related_subject_key'::text) IS DISTINCT FROM research_related_subject_key)) AND (NOT ((research_json ->> 'relationship_type'::text) IS DISTINCT FROM relationship_type)) AND (NOT ((research_json ->> 'confidence'::text) IS DISTINCT FROM confidence_tier)) AND (NOT ((research_json ->> 'source_url'::text) IS DISTINCT FROM source_url)) AND (NOT ((research_json ->> 'related_age_eligibility'::text) IS DISTINCT FROM related_age_eligibility)) AND (NOT ((research_json ->> 'relationship_origin'::text) IS DISTINCT FROM relationship_origin))))),
    CONSTRAINT family_relationship_research_row_is_complete CHECK (((relationship_origin <> 'research'::text) OR ((event_id IS NULL) AND (revision_id IS NULL) AND (source_id IS NULL) AND (evidence_scope IS NULL) AND (origin_class IS NULL) AND (subject_node_id IS NULL) AND (related_subject_node_id IS NULL) AND (relationship_class IS NULL) AND (declared_basis IS NULL) AND (research_household_id IS NOT NULL) AND (research_subject_key IS NOT NULL) AND (research_related_subject_key IS NOT NULL) AND (research_subject_key <> research_related_subject_key) AND (relationship_type IS NOT NULL) AND (confidence_tier IS NOT NULL) AND (source_url IS NOT NULL) AND (source_date IS NOT NULL) AND (valid_from IS NOT NULL) AND (research_json IS NOT NULL)))),
    CONSTRAINT family_relationship_supersession_is_not_reflexive CHECK ((supersedes_fact_id IS DISTINCT FROM relationship_fact_id)),
    CONSTRAINT family_relationship_supersession_is_reasoned CHECK (((supersedes_fact_id IS NULL) = (supersession_reason IS NULL))),
    CONSTRAINT family_relationship_validity_is_ordered CHECK (((valid_to IS NULL) OR (valid_from IS NULL) OR (valid_to >= valid_from)))
);


--
-- Name: family_relationship_hold; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.family_relationship_hold (
    hold_id text NOT NULL,
    relationship_fact_id text NOT NULL,
    reason text NOT NULL,
    subject_node_id text NOT NULL,
    related_subject_node_id text NOT NULL,
    evidence_refs jsonb NOT NULL,
    created_at timestamp with time zone NOT NULL,
    hold_json jsonb NOT NULL,
    CONSTRAINT family_relationship_hold_check CHECK (((hold_json ->> 'hold_id'::text) = hold_id)),
    CONSTRAINT family_relationship_hold_check1 CHECK (((hold_json ->> 'relationship_fact_id'::text) = relationship_fact_id)),
    CONSTRAINT family_relationship_hold_check2 CHECK (((hold_json ->> 'reason'::text) = reason)),
    CONSTRAINT family_relationship_hold_check3 CHECK (((hold_json ->> 'subject_node_id'::text) = subject_node_id)),
    CONSTRAINT family_relationship_hold_check4 CHECK (((hold_json ->> 'related_subject_node_id'::text) = related_subject_node_id)),
    CONSTRAINT family_relationship_hold_check5 CHECK (((hold_json -> 'evidence_refs'::text) = evidence_refs)),
    CONSTRAINT family_relationship_hold_check6 CHECK ((((hold_json ->> 'created_at'::text))::timestamp with time zone = created_at)),
    CONSTRAINT family_relationship_hold_evidence_refs_check CHECK ((jsonb_typeof(evidence_refs) = 'array'::text)),
    CONSTRAINT family_relationship_hold_hold_id_check CHECK ((hold_id ~ '^family-hold-[0-9a-f]{64}$'::text)),
    CONSTRAINT family_relationship_hold_hold_json_check CHECK ((jsonb_typeof(hold_json) = 'object'::text)),
    CONSTRAINT family_relationship_hold_reason_check CHECK ((reason = ANY (ARRAY['unknown_age'::text, 'conflicting_declaration'::text, 'cross_source_link_required'::text, 'subject_missing'::text])))
);


--
-- Name: fastlane_health; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.fastlane_health (
    only_row boolean DEFAULT true NOT NULL,
    last_heartbeat_at timestamp with time zone,
    last_sla_breach_at timestamp with time zone,
    last_sla_breach_reason text DEFAULT ''::text NOT NULL,
    last_push_latency_seconds double precision,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT fastlane_health_last_push_latency_seconds_check CHECK (((last_push_latency_seconds IS NULL) OR (last_push_latency_seconds >= (0)::double precision))),
    CONSTRAINT fastlane_health_only_row_check CHECK (only_row)
);


--
-- Name: fastlane_processing; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.fastlane_processing (
    dedupe_hash text NOT NULL,
    state text NOT NULL,
    claim_token text,
    lease_until timestamp with time zone,
    reason text DEFAULT ''::text NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT fastlane_processing_shape CHECK ((((state = 'processing'::text) AND (claim_token IS NOT NULL) AND (lease_until IS NOT NULL)) OR ((state <> 'processing'::text) AND (claim_token IS NULL) AND (lease_until IS NULL)))),
    CONSTRAINT fastlane_processing_state_check CHECK ((state = ANY (ARRAY['pending'::text, 'processing'::text, 'delivered'::text, 'operator_bucketed'::text, 'gate_rejected'::text, 'source_defect'::text, 'unmatched'::text])))
);


--
-- Name: feed_certification; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.feed_certification (
    certification_id text NOT NULL,
    feed_id text NOT NULL,
    capability_kind text NOT NULL,
    scope text NOT NULL,
    revision integer NOT NULL,
    capture_provenance_ref text NOT NULL,
    capture_sha256 character(64) NOT NULL,
    automated_access text NOT NULL,
    permitted_use_ref text NOT NULL,
    transport text NOT NULL,
    cadence_seconds integer,
    latency_semantics text NOT NULL,
    event_identity_fields jsonb NOT NULL,
    revision_identity_fields jsonb NOT NULL,
    correction_semantics text NOT NULL,
    deletion_semantics text NOT NULL,
    geography_fields jsonb DEFAULT '[]'::jsonb NOT NULL,
    entity_fields jsonb DEFAULT '[]'::jsonb NOT NULL,
    retention_days integer,
    outage_semantics text NOT NULL,
    reviewed_by text NOT NULL,
    review_evidence_ref text NOT NULL,
    reviewed_at timestamp with time zone NOT NULL,
    content_checksum character(64) NOT NULL,
    CONSTRAINT feed_certification_automated_access_check CHECK ((automated_access = ANY (ARRAY['fixture_only'::text, 'unknown'::text, 'permitted'::text, 'prohibited'::text]))),
    CONSTRAINT feed_certification_cadence_seconds_check CHECK ((cadence_seconds > 0)),
    CONSTRAINT feed_certification_capability_kind_check CHECK ((capability_kind = ANY (ARRAY['watch_feed'::text, 'incident_feed'::text]))),
    CONSTRAINT feed_certification_capture_provenance_ref_check CHECK (public.phase88_nonblank(capture_provenance_ref)),
    CONSTRAINT feed_certification_capture_sha256_check CHECK ((capture_sha256 ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT feed_certification_certification_id_check CHECK (public.phase88_nonblank(certification_id)),
    CONSTRAINT feed_certification_check CHECK ((((scope = 'recorded_fixture'::text) AND (automated_access = 'fixture_only'::text)) OR ((scope = 'live'::text) AND (automated_access = 'permitted'::text) AND (cadence_seconds IS NOT NULL) AND (retention_days IS NOT NULL) AND (jsonb_array_length(geography_fields) > 0) AND (jsonb_array_length(entity_fields) > 0)))),
    CONSTRAINT feed_certification_content_checksum_check CHECK ((content_checksum ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT feed_certification_correction_semantics_check CHECK (public.phase88_nonblank(correction_semantics)),
    CONSTRAINT feed_certification_deletion_semantics_check CHECK (public.phase88_nonblank(deletion_semantics)),
    CONSTRAINT feed_certification_entity_fields_check CHECK ((jsonb_typeof(entity_fields) = 'array'::text)),
    CONSTRAINT feed_certification_event_identity_fields_check CHECK (((jsonb_typeof(event_identity_fields) = 'array'::text) AND (jsonb_array_length(event_identity_fields) > 0))),
    CONSTRAINT feed_certification_feed_id_check CHECK (public.phase88_nonblank(feed_id)),
    CONSTRAINT feed_certification_geography_fields_check CHECK ((jsonb_typeof(geography_fields) = 'array'::text)),
    CONSTRAINT feed_certification_latency_semantics_check CHECK (public.phase88_nonblank(latency_semantics)),
    CONSTRAINT feed_certification_outage_semantics_check CHECK (public.phase88_nonblank(outage_semantics)),
    CONSTRAINT feed_certification_permitted_use_ref_check CHECK (public.phase88_nonblank(permitted_use_ref)),
    CONSTRAINT feed_certification_retention_days_check CHECK ((retention_days > 0)),
    CONSTRAINT feed_certification_review_evidence_ref_check CHECK (public.phase88_nonblank(review_evidence_ref)),
    CONSTRAINT feed_certification_reviewed_by_check CHECK (public.phase88_nonblank(reviewed_by)),
    CONSTRAINT feed_certification_revision_check CHECK ((revision > 0)),
    CONSTRAINT feed_certification_revision_identity_fields_check CHECK (((jsonb_typeof(revision_identity_fields) = 'array'::text) AND (jsonb_array_length(revision_identity_fields) > 0))),
    CONSTRAINT feed_certification_scope_check CHECK ((scope = ANY (ARRAY['recorded_fixture'::text, 'live'::text]))),
    CONSTRAINT feed_certification_transport_check CHECK (public.phase88_nonblank(transport))
);


--
-- Name: feed_quality_report; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.feed_quality_report (
    report_id text NOT NULL,
    feed_id text NOT NULL,
    scope text NOT NULL,
    corpus_sha256 character(64) NOT NULL,
    corpus_size integer NOT NULL,
    true_positive integer NOT NULL,
    false_positive integer NOT NULL,
    abstained integer NOT NULL,
    false_positive_item_ids jsonb NOT NULL,
    recorded_at timestamp with time zone NOT NULL,
    CONSTRAINT feed_quality_report_abstained_check CHECK ((abstained >= 0)),
    CONSTRAINT feed_quality_report_check CHECK ((((true_positive + false_positive) + abstained) = corpus_size)),
    CONSTRAINT feed_quality_report_check1 CHECK ((jsonb_array_length(false_positive_item_ids) = false_positive)),
    CONSTRAINT feed_quality_report_corpus_sha256_check CHECK ((corpus_sha256 ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT feed_quality_report_corpus_size_check CHECK ((corpus_size > 0)),
    CONSTRAINT feed_quality_report_false_positive_check CHECK ((false_positive >= 0)),
    CONSTRAINT feed_quality_report_false_positive_item_ids_check CHECK ((jsonb_typeof(false_positive_item_ids) = 'array'::text)),
    CONSTRAINT feed_quality_report_feed_id_check CHECK (public.phase88_nonblank(feed_id)),
    CONSTRAINT feed_quality_report_report_id_check CHECK (public.phase88_nonblank(report_id)),
    CONSTRAINT feed_quality_report_scope_check CHECK ((scope = ANY (ARRAY['recorded_fixture'::text, 'live'::text]))),
    CONSTRAINT feed_quality_report_true_positive_check CHECK ((true_positive >= 0))
);


--
-- Name: feed_timing_sample; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.feed_timing_sample (
    sample_id text NOT NULL,
    feed_id text NOT NULL,
    upstream_event_id text NOT NULL,
    upstream_revision_id text NOT NULL,
    scope text NOT NULL,
    stage text NOT NULL,
    started_at timestamp with time zone,
    completed_at timestamp with time zone NOT NULL,
    duration_seconds double precision,
    evidence_ref text NOT NULL,
    delivery_identity text,
    CONSTRAINT feed_timing_sample_check CHECK ((((stage = 'heartbeat'::text) AND (started_at IS NULL) AND (duration_seconds IS NULL) AND (delivery_identity IS NULL)) OR ((stage <> 'heartbeat'::text) AND (started_at IS NOT NULL) AND (duration_seconds IS NOT NULL) AND (completed_at >= started_at) AND (abs((duration_seconds - (EXTRACT(epoch FROM (completed_at - started_at)))::double precision)) < (0.000001)::double precision)))),
    CONSTRAINT feed_timing_sample_check1 CHECK ((((stage = 'smtp_acceptance'::text) AND (delivery_identity IS NOT NULL) AND public.phase88_nonblank(delivery_identity)) OR ((stage <> 'smtp_acceptance'::text) AND (delivery_identity IS NULL)))),
    CONSTRAINT feed_timing_sample_delivery_identity_check CHECK (((delivery_identity IS NULL) OR public.phase88_nonblank(delivery_identity))),
    CONSTRAINT feed_timing_sample_duration_seconds_check CHECK ((duration_seconds >= (0)::double precision)),
    CONSTRAINT feed_timing_sample_evidence_ref_check CHECK (public.phase88_nonblank(evidence_ref)),
    CONSTRAINT feed_timing_sample_feed_id_check CHECK (public.phase88_nonblank(feed_id)),
    CONSTRAINT feed_timing_sample_sample_id_check CHECK (public.phase88_nonblank(sample_id)),
    CONSTRAINT feed_timing_sample_scope_check CHECK ((scope = ANY (ARRAY['recorded_fixture'::text, 'live'::text]))),
    CONSTRAINT feed_timing_sample_stage_check CHECK ((stage = ANY (ARRAY['source_lag'::text, 'matching'::text, 'smtp_acceptance'::text, 'heartbeat'::text]))),
    CONSTRAINT feed_timing_sample_upstream_event_id_check CHECK (public.phase88_nonblank(upstream_event_id)),
    CONSTRAINT feed_timing_sample_upstream_revision_id_check CHECK (public.phase88_nonblank(upstream_revision_id))
);


--
-- Name: first_party_fact_projection; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.first_party_fact_projection (
    scoped_fact_id text NOT NULL,
    revision_id text NOT NULL,
    source_id text NOT NULL,
    evidence_scope public.evidence_scope NOT NULL,
    origin_class public.first_party_origin_class NOT NULL,
    subject_node_id text,
    fact_name text NOT NULL,
    fact_value jsonb NOT NULL,
    fact_json jsonb NOT NULL,
    valid_from timestamp with time zone NOT NULL,
    valid_to timestamp with time zone,
    CONSTRAINT first_party_fact_projection_check CHECK (public.first_party_scope_origin_valid(evidence_scope, origin_class)),
    CONSTRAINT first_party_fact_projection_check1 CHECK (((fact_json ->> 'scoped_fact_id'::text) = scoped_fact_id)),
    CONSTRAINT first_party_fact_projection_check2 CHECK (((fact_json ->> 'revision_id'::text) = revision_id)),
    CONSTRAINT first_party_fact_projection_check3 CHECK (((fact_json ->> 'source_id'::text) = source_id)),
    CONSTRAINT first_party_fact_projection_check4 CHECK (((fact_json ->> 'evidence_scope'::text) = (evidence_scope)::text)),
    CONSTRAINT first_party_fact_projection_check5 CHECK (((fact_json ->> 'origin_class'::text) = (origin_class)::text)),
    CONSTRAINT first_party_fact_projection_check6 CHECK ((NOT ((fact_json ->> 'subject_node_id'::text) IS DISTINCT FROM subject_node_id))),
    CONSTRAINT first_party_fact_projection_check7 CHECK (((fact_json ->> 'fact_name'::text) = fact_name)),
    CONSTRAINT first_party_fact_projection_check8 CHECK (((fact_json -> 'fact_value'::text) = fact_value)),
    CONSTRAINT first_party_fact_projection_check9 CHECK ((((fact_json ->> 'valid_from'::text))::timestamp with time zone = valid_from)),
    CONSTRAINT first_party_fact_projection_fact_json_check CHECK ((jsonb_typeof(fact_json) = 'object'::text))
);


--
-- Name: first_party_slot_projection; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.first_party_slot_projection (
    subject_node_id text NOT NULL,
    slot_name text NOT NULL,
    evidence_scope public.evidence_scope NOT NULL,
    state text NOT NULL,
    supporting_revision_id text,
    computed_at timestamp with time zone NOT NULL,
    slot_json jsonb NOT NULL,
    CONSTRAINT first_party_slot_projection_check CHECK (((slot_json ->> 'subject_node_id'::text) = subject_node_id)),
    CONSTRAINT first_party_slot_projection_check1 CHECK (((slot_json ->> 'slot_name'::text) = slot_name)),
    CONSTRAINT first_party_slot_projection_check2 CHECK (((slot_json ->> 'evidence_scope'::text) = (evidence_scope)::text)),
    CONSTRAINT first_party_slot_projection_check3 CHECK (((slot_json ->> 'state'::text) = state)),
    CONSTRAINT first_party_slot_projection_check4 CHECK ((NOT ((slot_json ->> 'supporting_revision_id'::text) IS DISTINCT FROM supporting_revision_id))),
    CONSTRAINT first_party_slot_projection_check5 CHECK ((((slot_json ->> 'computed_at'::text))::timestamp with time zone = computed_at)),
    CONSTRAINT first_party_slot_projection_slot_json_check CHECK ((jsonb_typeof(slot_json) = 'object'::text)),
    CONSTRAINT first_party_slot_projection_state_check CHECK ((state = ANY (ARRAY['CONFIRMED'::text, 'ABSENT'::text, 'UNKNOWN'::text, 'CONTRADICTED'::text])))
);


--
-- Name: first_party_source_registration; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.first_party_source_registration (
    source_id text NOT NULL,
    evidence_scope public.evidence_scope NOT NULL,
    origin_class public.first_party_origin_class NOT NULL,
    source_class public.first_party_source_class NOT NULL,
    capability_kind text NOT NULL,
    capability_instance text,
    registered_at timestamp with time zone NOT NULL,
    registration_json jsonb NOT NULL,
    CONSTRAINT first_party_source_registration_capability_kind_check CHECK (public.source_text_nonblank(capability_kind)),
    CONSTRAINT first_party_source_registration_check CHECK (public.first_party_scope_origin_valid(evidence_scope, origin_class)),
    CONSTRAINT first_party_source_registration_check1 CHECK (((registration_json ->> 'source_id'::text) = source_id)),
    CONSTRAINT first_party_source_registration_check2 CHECK (((registration_json ->> 'evidence_scope'::text) = (evidence_scope)::text)),
    CONSTRAINT first_party_source_registration_check3 CHECK (((registration_json ->> 'origin_class'::text) = (origin_class)::text)),
    CONSTRAINT first_party_source_registration_check4 CHECK (((registration_json ->> 'source_class'::text) = (source_class)::text)),
    CONSTRAINT first_party_source_registration_check5 CHECK ((((registration_json ->> 'registered_at'::text))::timestamp with time zone = registered_at)),
    CONSTRAINT first_party_source_registration_registration_json_check CHECK ((jsonb_typeof(registration_json) = 'object'::text)),
    CONSTRAINT first_party_source_registration_source_id_check CHECK (public.source_text_nonblank(source_id))
);


--
-- Name: first_party_subject_assignment; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.first_party_subject_assignment (
    assignment_id text NOT NULL,
    subject_node_id text NOT NULL,
    assignment_method text NOT NULL,
    product_person_id text NOT NULL,
    product_household_id text NOT NULL,
    evidence_scope public.evidence_scope NOT NULL,
    evidence_ref text NOT NULL,
    assigned_at timestamp with time zone NOT NULL,
    assignment_json jsonb NOT NULL,
    CONSTRAINT first_party_subject_assignment_assignment_method_check CHECK ((assignment_method = ANY (ARRAY['source_local_provisional'::text, 'approved_exact_shared_id'::text, 'authenticated_operator'::text, 'fixture_manifest'::text]))),
    CONSTRAINT first_party_subject_assignment_check CHECK (((assignment_json ->> 'assignment_id'::text) = assignment_id)),
    CONSTRAINT first_party_subject_assignment_check1 CHECK (((assignment_json ->> 'subject_node_id'::text) = subject_node_id)),
    CONSTRAINT first_party_subject_assignment_check2 CHECK (((assignment_json ->> 'assignment_method'::text) = assignment_method)),
    CONSTRAINT first_party_subject_assignment_check3 CHECK (((assignment_json ->> 'product_person_id'::text) = product_person_id)),
    CONSTRAINT first_party_subject_assignment_check4 CHECK (((assignment_json ->> 'product_household_id'::text) = product_household_id)),
    CONSTRAINT first_party_subject_assignment_check5 CHECK (((assignment_json ->> 'evidence_scope'::text) = (evidence_scope)::text)),
    CONSTRAINT first_party_subject_assignment_check6 CHECK (((assignment_json ->> 'evidence_ref'::text) = evidence_ref)),
    CONSTRAINT first_party_subject_assignment_check7 CHECK (((assignment_method <> 'fixture_manifest'::text) OR ((assignment_json ->> 'evidence_scope'::text) = 'fixture'::text)))
);


--
-- Name: first_party_subject_node; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.first_party_subject_node (
    subject_node_id text NOT NULL,
    source_id text NOT NULL,
    evidence_scope public.evidence_scope NOT NULL,
    origin_class public.first_party_origin_class NOT NULL,
    source_subject_key text NOT NULL,
    provisional_person_id text NOT NULL,
    provisional_household_id text NOT NULL,
    created_at timestamp with time zone NOT NULL,
    subject_json jsonb NOT NULL,
    CONSTRAINT first_party_subject_node_check CHECK (public.first_party_scope_origin_valid(evidence_scope, origin_class)),
    CONSTRAINT first_party_subject_node_check1 CHECK (((subject_json ->> 'subject_node_id'::text) = subject_node_id)),
    CONSTRAINT first_party_subject_node_check2 CHECK (((subject_json ->> 'source_id'::text) = source_id)),
    CONSTRAINT first_party_subject_node_check3 CHECK (((subject_json ->> 'evidence_scope'::text) = (evidence_scope)::text)),
    CONSTRAINT first_party_subject_node_check4 CHECK (((subject_json ->> 'origin_class'::text) = (origin_class)::text)),
    CONSTRAINT first_party_subject_node_check5 CHECK (((subject_json ->> 'source_subject_key'::text) = source_subject_key)),
    CONSTRAINT first_party_subject_node_source_subject_key_check CHECK (public.source_text_nonblank(source_subject_key)),
    CONSTRAINT first_party_subject_node_subject_json_check CHECK ((jsonb_typeof(subject_json) = 'object'::text)),
    CONSTRAINT first_party_subject_node_subject_node_id_check CHECK (public.source_text_nonblank(subject_node_id))
);


--
-- Name: first_party_suppression_decision; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.first_party_suppression_decision (
    suppression_decision_id text NOT NULL,
    subject_node_id text NOT NULL,
    revision_id text NOT NULL,
    basis text NOT NULL,
    suppressed boolean NOT NULL,
    decided_at timestamp with time zone NOT NULL,
    decision_json jsonb NOT NULL,
    CONSTRAINT first_party_suppression_decision_basis_check CHECK ((basis = ANY (ARRAY['member'::text, 'staff'::text, 'minor'::text, 'deceased'::text, 'opt_out'::text]))),
    CONSTRAINT first_party_suppression_decision_check CHECK (((decision_json ->> 'suppression_decision_id'::text) = suppression_decision_id)),
    CONSTRAINT first_party_suppression_decision_check1 CHECK (((decision_json ->> 'subject_node_id'::text) = subject_node_id)),
    CONSTRAINT first_party_suppression_decision_check2 CHECK (((decision_json ->> 'revision_id'::text) = revision_id)),
    CONSTRAINT first_party_suppression_decision_check3 CHECK (((decision_json ->> 'basis'::text) = basis)),
    CONSTRAINT first_party_suppression_decision_check4 CHECK ((((decision_json ->> 'suppressed'::text))::boolean = suppressed)),
    CONSTRAINT first_party_suppression_decision_check5 CHECK ((((decision_json ->> 'decided_at'::text))::timestamp with time zone = decided_at))
);


--
-- Name: graph_core_edge; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.graph_core_edge (
    edge_id text NOT NULL,
    signal_kind public.graph_signal_kind NOT NULL,
    endpoint_a_kind public.graph_endpoint_kind NOT NULL,
    endpoint_a_household text NOT NULL,
    endpoint_a_person text,
    endpoint_a_is_member boolean NOT NULL,
    endpoint_b_kind public.graph_endpoint_kind NOT NULL,
    endpoint_b_household text NOT NULL,
    endpoint_b_person text,
    endpoint_b_is_member boolean NOT NULL,
    evidence_json jsonb NOT NULL,
    strength double precision NOT NULL,
    as_of timestamp with time zone NOT NULL,
    expires_at timestamp with time zone NOT NULL,
    source_records jsonb NOT NULL,
    rebuild_version text NOT NULL,
    scope public.evidence_scope NOT NULL,
    edge_json jsonb NOT NULL,
    CONSTRAINT graph_core_edge_check CHECK ((expires_at > as_of)),
    CONSTRAINT graph_core_edge_check1 CHECK (public.graph_evidence_valid(signal_kind, evidence_json)),
    CONSTRAINT graph_core_edge_check2 CHECK (((endpoint_a_kind = 'person'::public.graph_endpoint_kind) = (endpoint_a_person IS NOT NULL))),
    CONSTRAINT graph_core_edge_check3 CHECK (((endpoint_b_kind = 'person'::public.graph_endpoint_kind) = (endpoint_b_person IS NOT NULL))),
    CONSTRAINT graph_core_edge_check4 CHECK ((ROW((endpoint_a_kind)::text, endpoint_a_household, COALESCE(endpoint_a_person, ''::text)) < ROW((endpoint_b_kind)::text, endpoint_b_household, COALESCE(endpoint_b_person, ''::text)))),
    CONSTRAINT graph_core_edge_check5 CHECK (((signal_kind <> 'rfid_copresence'::public.graph_signal_kind) OR ((endpoint_a_kind = 'person'::public.graph_endpoint_kind) AND (endpoint_b_kind = 'person'::public.graph_endpoint_kind)))),
    CONSTRAINT graph_core_edge_check6 CHECK (((edge_json ->> 'edge_id'::text) = edge_id)),
    CONSTRAINT graph_core_edge_check7 CHECK (((edge_json ->> 'signal_kind'::text) = (signal_kind)::text)),
    CONSTRAINT graph_core_edge_check8 CHECK (((edge_json ->> 'scope'::text) = (scope)::text)),
    CONSTRAINT graph_core_edge_edge_id_check CHECK ((edge_id ~ '^graph-edge-[0-9a-f]{64}$'::text)),
    CONSTRAINT graph_core_edge_edge_json_check CHECK ((jsonb_typeof(edge_json) = 'object'::text)),
    CONSTRAINT graph_core_edge_endpoint_a_household_check CHECK (public.source_text_nonblank(endpoint_a_household)),
    CONSTRAINT graph_core_edge_endpoint_b_household_check CHECK (public.source_text_nonblank(endpoint_b_household)),
    CONSTRAINT graph_core_edge_evidence_json_check CHECK ((jsonb_typeof(evidence_json) = 'object'::text)),
    CONSTRAINT graph_core_edge_source_records_check CHECK ((jsonb_array_length(source_records) >= 1)),
    CONSTRAINT graph_core_edge_strength_check CHECK (((strength >= (0)::double precision) AND (strength <= (1)::double precision)))
);


--
-- Name: graph_edge; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.graph_edge (
    household_id text NOT NULL,
    member_id text NOT NULL,
    kind public.tie_kind NOT NULL,
    normalized_weight double precision NOT NULL,
    evidence jsonb DEFAULT '{}'::jsonb NOT NULL,
    built_at timestamp with time zone NOT NULL,
    evidence_phrase text,
    edge_id text,
    CONSTRAINT graph_edge_weight_range CHECK (((normalized_weight >= (0)::double precision) AND (normalized_weight <= (1)::double precision)))
);


--
-- Name: graph_edge_history; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.graph_edge_history (
    history_seq bigint NOT NULL,
    edge_id text NOT NULL,
    signal_kind public.graph_signal_kind NOT NULL,
    scope public.evidence_scope NOT NULL,
    edge_json jsonb NOT NULL,
    expired_at timestamp with time zone NOT NULL,
    expiry_reason public.graph_expiry_reason NOT NULL,
    expired_by_rebuild text,
    CONSTRAINT graph_edge_history_edge_id_check CHECK ((edge_id ~ '^graph-edge-[0-9a-f]{64}$'::text)),
    CONSTRAINT graph_edge_history_edge_json_check CHECK ((jsonb_typeof(edge_json) = 'object'::text))
);


--
-- Name: graph_edge_history_history_seq_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.graph_edge_history_history_seq_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: graph_edge_history_history_seq_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.graph_edge_history_history_seq_seq OWNED BY public.graph_edge_history.history_seq;


--
-- Name: graph_rebuild_receipt; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.graph_rebuild_receipt (
    rebuild_version text NOT NULL,
    engine_version text NOT NULL,
    as_of timestamp with time zone NOT NULL,
    edge_count integer NOT NULL,
    expired_count integer NOT NULL,
    copresence_included boolean NOT NULL,
    copresence_gated boolean NOT NULL,
    content_checksum text NOT NULL,
    receipt_json jsonb NOT NULL,
    recorded_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT graph_rebuild_receipt_check CHECK (((receipt_json ->> 'rebuild_version'::text) = rebuild_version)),
    CONSTRAINT graph_rebuild_receipt_check1 CHECK (((receipt_json ->> 'content_checksum'::text) = content_checksum)),
    CONSTRAINT graph_rebuild_receipt_content_checksum_check CHECK ((content_checksum ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT graph_rebuild_receipt_edge_count_check CHECK ((edge_count >= 0)),
    CONSTRAINT graph_rebuild_receipt_engine_version_check CHECK (public.source_text_nonblank(engine_version)),
    CONSTRAINT graph_rebuild_receipt_expired_count_check CHECK ((expired_count >= 0)),
    CONSTRAINT graph_rebuild_receipt_rebuild_version_check CHECK (public.source_text_nonblank(rebuild_version)),
    CONSTRAINT graph_rebuild_receipt_receipt_json_check CHECK ((jsonb_typeof(receipt_json) = 'object'::text))
);


--
-- Name: household; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.household (
    household_id text NOT NULL,
    label text NOT NULL,
    primary_residence_parcel text,
    geo_anchors jsonb DEFAULT '{}'::jsonb NOT NULL,
    municipality text,
    research_blocked_ambiguous boolean DEFAULT false NOT NULL,
    research_exhausted boolean DEFAULT false NOT NULL,
    last_research_run_id text,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL
);


--
-- Name: household_projection_receipt; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.household_projection_receipt (
    household_id text NOT NULL,
    projection_version integer NOT NULL,
    computed_at timestamp with time zone NOT NULL,
    checksum character(64) NOT NULL,
    projection_json jsonb NOT NULL,
    CONSTRAINT household_projection_receipt_checksum_check CHECK ((checksum ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT household_projection_receipt_document_agrees CHECK (((projection_json ->> 'household_id'::text) = household_id)),
    CONSTRAINT household_projection_receipt_projection_json_check CHECK ((jsonb_typeof(projection_json) = 'object'::text)),
    CONSTRAINT household_projection_receipt_projection_version_check CHECK ((projection_version >= 1))
);


--
-- Name: household_projection_slot; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.household_projection_slot (
    household_id text NOT NULL,
    projection_version integer NOT NULL,
    slot_name text NOT NULL,
    state public.slot_state NOT NULL,
    contributing_person_id text NOT NULL,
    contributing_fact_ref text,
    research_contributed boolean DEFAULT false NOT NULL
);


--
-- Name: identity_fact_assignment; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.identity_fact_assignment (
    assignment_seq bigint NOT NULL,
    fact_id text NOT NULL,
    person_id text,
    household_id text,
    operation text NOT NULL,
    reason text NOT NULL,
    operator text NOT NULL,
    assigned_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT identity_fact_assignment_check CHECK (((person_id IS NOT NULL) OR (household_id IS NOT NULL))),
    CONSTRAINT identity_fact_assignment_operation_check CHECK ((operation = ANY (ARRAY['merge'::text, 'split'::text]))),
    CONSTRAINT identity_fact_assignment_operator_check CHECK ((length(operator) > 0)),
    CONSTRAINT identity_fact_assignment_reason_check CHECK ((length(reason) > 0))
);


--
-- Name: identity_fact_assignment_assignment_seq_seq; Type: SEQUENCE; Schema: public; Owner: -
--

ALTER TABLE public.identity_fact_assignment ALTER COLUMN assignment_seq ADD GENERATED ALWAYS AS IDENTITY (
    SEQUENCE NAME public.identity_fact_assignment_assignment_seq_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);


--
-- Name: identity_hold; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.identity_hold (
    hold_id text NOT NULL,
    existing_person_id text NOT NULL,
    incoming_person_id text NOT NULL,
    conflicting_fields jsonb NOT NULL,
    created_at timestamp with time zone NOT NULL,
    status text DEFAULT 'open'::text NOT NULL,
    closed_at timestamp with time zone,
    closed_by text,
    resolution_reason text,
    CONSTRAINT identity_hold_check CHECK ((existing_person_id <> incoming_person_id)),
    CONSTRAINT identity_hold_closed_shape CHECK ((((status = 'open'::text) AND (closed_at IS NULL) AND (closed_by IS NULL) AND (resolution_reason IS NULL)) OR ((status = 'closed'::text) AND (closed_at IS NOT NULL) AND (length(closed_by) > 0) AND (length(resolution_reason) > 0)))),
    CONSTRAINT identity_hold_status_check CHECK ((status = ANY (ARRAY['open'::text, 'closed'::text])))
);


--
-- Name: identity_link_batch; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.identity_link_batch (
    batch_id text NOT NULL,
    batch_fingerprint text NOT NULL,
    state public.identity_link_batch_state NOT NULL,
    claim_token text,
    lease_expires_at timestamp with time zone,
    cursor text,
    receipt_json jsonb NOT NULL,
    CONSTRAINT identity_link_batch_batch_fingerprint_check CHECK ((batch_fingerprint ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT identity_link_batch_batch_id_check CHECK (public.source_text_nonblank(batch_id)),
    CONSTRAINT identity_link_batch_check CHECK (((receipt_json ->> 'batch_id'::text) = batch_id)),
    CONSTRAINT identity_link_batch_check1 CHECK (((receipt_json ->> 'state'::text) = (state)::text)),
    CONSTRAINT identity_link_batch_check2 CHECK ((((state = 'running'::public.identity_link_batch_state) AND (claim_token IS NOT NULL) AND (lease_expires_at IS NOT NULL)) OR ((state <> 'running'::public.identity_link_batch_state) AND (claim_token IS NULL)))),
    CONSTRAINT identity_link_batch_claim_token_check CHECK (((claim_token IS NULL) OR (claim_token ~ '^[0-9a-f]{64}$'::text))),
    CONSTRAINT identity_link_batch_receipt_json_check CHECK ((jsonb_typeof(receipt_json) = 'object'::text))
);


--
-- Name: identity_link_hold; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.identity_link_hold (
    hold_id text NOT NULL,
    proposal_id text NOT NULL,
    evidence_class public.identity_link_evidence_class NOT NULL,
    class_rank integer NOT NULL,
    created_at timestamp with time zone NOT NULL,
    hold_json jsonb NOT NULL,
    CONSTRAINT identity_link_hold_check CHECK (((hold_json ->> 'hold_id'::text) = hold_id)),
    CONSTRAINT identity_link_hold_check1 CHECK (((hold_json ->> 'proposal_id'::text) = proposal_id)),
    CONSTRAINT identity_link_hold_check2 CHECK ((((hold_json ->> 'class_rank'::text))::integer = class_rank)),
    CONSTRAINT identity_link_hold_class_rank_check CHECK (((class_rank >= 2) AND (class_rank <= 9))),
    CONSTRAINT identity_link_hold_evidence_class_check CHECK ((evidence_class <> 'stable_shared_key'::public.identity_link_evidence_class)),
    CONSTRAINT identity_link_hold_hold_id_check CHECK (public.source_text_nonblank(hold_id)),
    CONSTRAINT identity_link_hold_hold_json_check CHECK ((jsonb_typeof(hold_json) = 'object'::text))
);


--
-- Name: identity_link_proposal; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.identity_link_proposal (
    proposal_id text NOT NULL,
    batch_id text NOT NULL,
    left_record_id text NOT NULL,
    right_record_id text NOT NULL,
    evidence_class public.identity_link_evidence_class NOT NULL,
    state public.identity_link_outcome_state NOT NULL,
    authority text,
    content_checksum text NOT NULL,
    proposal_json jsonb NOT NULL,
    CONSTRAINT identity_link_proposal_authority_check CHECK (((authority IS NULL) OR (authority = 'stable_shared_key'::text))),
    CONSTRAINT identity_link_proposal_check CHECK ((left_record_id <> right_record_id)),
    CONSTRAINT identity_link_proposal_check1 CHECK ((((state = 'linked'::public.identity_link_outcome_state) AND (evidence_class = 'stable_shared_key'::public.identity_link_evidence_class) AND (authority = 'stable_shared_key'::text)) OR ((state = 'held'::public.identity_link_outcome_state) AND (authority IS NULL)))),
    CONSTRAINT identity_link_proposal_check2 CHECK (((proposal_json ->> 'proposal_id'::text) = proposal_id)),
    CONSTRAINT identity_link_proposal_check3 CHECK (((proposal_json ->> 'content_checksum'::text) = content_checksum)),
    CONSTRAINT identity_link_proposal_check4 CHECK ((content_checksum = encode(sha256(convert_to(public.source_canonical_json(((proposal_json - 'proposal_id'::text) - 'content_checksum'::text)), 'UTF8'::name)), 'hex'::text))),
    CONSTRAINT identity_link_proposal_check5 CHECK ((proposal_id = ('identity-link-proposal-'::text || content_checksum))),
    CONSTRAINT identity_link_proposal_content_checksum_check CHECK ((content_checksum ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT identity_link_proposal_proposal_id_check CHECK (public.source_text_nonblank(proposal_id)),
    CONSTRAINT identity_link_proposal_proposal_json_check CHECK ((jsonb_typeof(proposal_json) = 'object'::text)),
    CONSTRAINT identity_link_proposal_state_check CHECK ((state = ANY (ARRAY['linked'::public.identity_link_outcome_state, 'held'::public.identity_link_outcome_state])))
);


--
-- Name: identity_link_record; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.identity_link_record (
    record_id text NOT NULL,
    source_id text NOT NULL,
    evidence_scope public.evidence_scope NOT NULL,
    origin_class public.first_party_origin_class NOT NULL,
    subject_node_id text NOT NULL,
    canonical_revision_id text NOT NULL,
    effective_at timestamp with time zone NOT NULL,
    content_checksum text NOT NULL,
    record_json jsonb NOT NULL,
    CONSTRAINT identity_link_record_check CHECK (public.first_party_scope_origin_valid(evidence_scope, origin_class)),
    CONSTRAINT identity_link_record_check1 CHECK (((record_json ->> 'record_id'::text) = record_id)),
    CONSTRAINT identity_link_record_check2 CHECK (((record_json ->> 'content_checksum'::text) = content_checksum)),
    CONSTRAINT identity_link_record_check3 CHECK (((record_json ->> 'source_id'::text) = source_id)),
    CONSTRAINT identity_link_record_check4 CHECK (((record_json ->> 'subject_node_id'::text) = subject_node_id)),
    CONSTRAINT identity_link_record_check5 CHECK (((record_json ->> 'canonical_revision_id'::text) = canonical_revision_id)),
    CONSTRAINT identity_link_record_check6 CHECK ((((record_json ->> 'effective_at'::text))::timestamp with time zone = effective_at)),
    CONSTRAINT identity_link_record_check7 CHECK ((content_checksum = public.first_party_semantic_checksum((record_json - 'record_id'::text), 'content_checksum'::text))),
    CONSTRAINT identity_link_record_check8 CHECK ((record_id = ('identity-link-record-'::text || content_checksum))),
    CONSTRAINT identity_link_record_content_checksum_check CHECK ((content_checksum ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT identity_link_record_observed_at_present CHECK ((((record_json ->> 'observed_at'::text))::timestamp with time zone IS NOT NULL)),
    CONSTRAINT identity_link_record_record_id_check CHECK (public.source_text_nonblank(record_id)),
    CONSTRAINT identity_link_record_record_json_check CHECK ((jsonb_typeof(record_json) = 'object'::text))
);


--
-- Name: identity_link_record_outcome; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.identity_link_record_outcome (
    batch_id text NOT NULL,
    left_record_id text NOT NULL,
    state public.identity_link_outcome_state NOT NULL,
    outcome_json jsonb NOT NULL,
    CONSTRAINT identity_link_record_outcome_check CHECK (((outcome_json ->> 'batch_id'::text) = batch_id)),
    CONSTRAINT identity_link_record_outcome_check1 CHECK (((outcome_json ->> 'left_record_id'::text) = left_record_id)),
    CONSTRAINT identity_link_record_outcome_check2 CHECK (((outcome_json ->> 'state'::text) = (state)::text)),
    CONSTRAINT identity_link_record_outcome_outcome_json_check CHECK ((jsonb_typeof(outcome_json) = 'object'::text))
);


--
-- Name: identity_link_resolution; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.identity_link_resolution (
    decision_id text NOT NULL,
    hold_id text NOT NULL,
    decision text NOT NULL,
    authority text NOT NULL,
    decided_by text NOT NULL,
    decided_at timestamp with time zone NOT NULL,
    resolution_json jsonb NOT NULL,
    CONSTRAINT identity_link_resolution_authority_check CHECK ((authority = 'operator'::text)),
    CONSTRAINT identity_link_resolution_check CHECK (((resolution_json ->> 'decision_id'::text) = decision_id)),
    CONSTRAINT identity_link_resolution_check1 CHECK (((resolution_json ->> 'hold_id'::text) = hold_id)),
    CONSTRAINT identity_link_resolution_check2 CHECK (((resolution_json ->> 'decision'::text) = decision)),
    CONSTRAINT identity_link_resolution_check3 CHECK (((resolution_json ->> 'authority'::text) = authority)),
    CONSTRAINT identity_link_resolution_decided_by_check CHECK (public.source_text_nonblank(decided_by)),
    CONSTRAINT identity_link_resolution_decision_check CHECK ((decision = ANY (ARRAY['same_person'::text, 'different_people'::text]))),
    CONSTRAINT identity_link_resolution_decision_id_check CHECK (public.source_text_nonblank(decision_id)),
    CONSTRAINT identity_link_resolution_resolution_json_check CHECK ((jsonb_typeof(resolution_json) = 'object'::text))
);


--
-- Name: identity_link_token; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.identity_link_token (
    record_id text NOT NULL,
    kind text NOT NULL,
    token_hash text NOT NULL,
    authoritative boolean NOT NULL,
    authority_ref text,
    CONSTRAINT identity_link_token_check CHECK ((((kind = 'stable_shared_key'::text) AND authoritative AND public.source_text_nonblank(authority_ref)) OR ((kind <> 'stable_shared_key'::text) AND (NOT authoritative) AND (authority_ref IS NULL)))),
    CONSTRAINT identity_link_token_kind_check CHECK ((kind = ANY (ARRAY['stable_shared_key'::text, 'email'::text, 'phone'::text, 'name'::text, 'municipality'::text, 'household'::text, 'season'::text]))),
    CONSTRAINT identity_link_token_token_hash_check CHECK ((token_hash ~ '^[0-9a-f]{64}$'::text))
);


--
-- Name: identity_slot_assignment; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.identity_slot_assignment (
    assignment_seq bigint NOT NULL,
    household_id text NOT NULL,
    slot_name text NOT NULL,
    state public.slot_state NOT NULL,
    fact_ref text,
    resolved_by public.resolved_by,
    research_contributed boolean DEFAULT false NOT NULL,
    as_of timestamp with time zone,
    operation text NOT NULL,
    reason text NOT NULL,
    operator text NOT NULL,
    assigned_at timestamp with time zone DEFAULT now() NOT NULL,
    person_id text NOT NULL,
    CONSTRAINT identity_slot_assignment_operation_check CHECK ((operation = ANY (ARRAY['merge'::text, 'split'::text]))),
    CONSTRAINT identity_slot_assignment_operator_check CHECK ((length(operator) > 0)),
    CONSTRAINT identity_slot_assignment_reason_check CHECK ((length(reason) > 0))
);


--
-- Name: identity_slot_assignment_assignment_seq_seq; Type: SEQUENCE; Schema: public; Owner: -
--

ALTER TABLE public.identity_slot_assignment ALTER COLUMN assignment_seq ADD GENERATED ALWAYS AS IDENTITY (
    SEQUENCE NAME public.identity_slot_assignment_assignment_seq_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);


--
-- Name: learning_candidate_version; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.learning_candidate_version (
    candidate_version_id text NOT NULL,
    training_batch_ref text NOT NULL,
    kind public.learning_candidate_kind NOT NULL,
    payload_checksum text NOT NULL,
    content_checksum text NOT NULL,
    candidate_json jsonb NOT NULL,
    CONSTRAINT learning_candidate_version_candidate_json_check CHECK ((jsonb_typeof(candidate_json) = 'object'::text)),
    CONSTRAINT learning_candidate_version_candidate_json_check1 CHECK ((((candidate_json ->> 'promoted'::text))::boolean IS FALSE)),
    CONSTRAINT learning_candidate_version_candidate_json_check2 CHECK ((((candidate_json ->> 'research_separable'::text))::boolean IS TRUE)),
    CONSTRAINT learning_candidate_version_candidate_version_id_check CHECK (public.source_text_nonblank(candidate_version_id)),
    CONSTRAINT learning_candidate_version_check CHECK (((candidate_json ->> 'candidate_version_id'::text) = candidate_version_id)),
    CONSTRAINT learning_candidate_version_check1 CHECK (((candidate_json ->> 'training_batch_ref'::text) = training_batch_ref)),
    CONSTRAINT learning_candidate_version_check2 CHECK (((candidate_json ->> 'kind'::text) = (kind)::text)),
    CONSTRAINT learning_candidate_version_check3 CHECK (((candidate_json ->> 'payload_checksum'::text) = payload_checksum)),
    CONSTRAINT learning_candidate_version_check4 CHECK (((candidate_json ->> 'content_checksum'::text) = content_checksum)),
    CONSTRAINT learning_candidate_version_check5 CHECK ((payload_checksum = public.learning_checksum((candidate_json -> 'payload'::text)))),
    CONSTRAINT learning_candidate_version_check6 CHECK ((content_checksum = public.learning_checksum(((candidate_json - 'candidate_version_id'::text) - 'content_checksum'::text)))),
    CONSTRAINT learning_candidate_version_check7 CHECK ((candidate_version_id = ('learning-candidate-'::text || content_checksum))),
    CONSTRAINT learning_candidate_version_content_checksum_check CHECK ((content_checksum ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT learning_candidate_version_payload_checksum_check CHECK ((payload_checksum ~ '^[0-9a-f]{64}$'::text))
);


--
-- Name: match; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.match (
    match_id text NOT NULL,
    hit_id text NOT NULL,
    person_id text NOT NULL,
    score numeric(5,4) NOT NULL,
    anchors_hit jsonb DEFAULT '[]'::jsonb NOT NULL,
    state public.match_state DEFAULT 'possible'::public.match_state NOT NULL,
    confirmed_by text,
    confirmed_at timestamp with time zone,
    household_id text
);


--
-- Name: merge_decision; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.merge_decision (
    decision_seq bigint NOT NULL,
    merge_decision_id text NOT NULL,
    person_id text NOT NULL,
    attached_source_kind public.identity_source_kind NOT NULL,
    attached_upstream_id text NOT NULL,
    attached_observed_at timestamp with time zone NOT NULL,
    attached_payload_fingerprint text NOT NULL,
    method public.merge_decision_method NOT NULL,
    compared_fields jsonb NOT NULL,
    decided_at timestamp with time zone NOT NULL,
    decided_by text NOT NULL,
    reason text,
    CONSTRAINT merge_decision_attached_payload_fingerprint_check CHECK ((attached_payload_fingerprint ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT merge_decision_decided_by_check CHECK ((length(decided_by) > 0))
);


--
-- Name: merge_decision_decision_seq_seq; Type: SEQUENCE; Schema: public; Owner: -
--

ALTER TABLE public.merge_decision ALTER COLUMN decision_seq ADD GENERATED ALWAYS AS IDENTITY (
    SEQUENCE NAME public.merge_decision_decision_seq_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);


--
-- Name: model_promotion_event; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.model_promotion_event (
    event_id text NOT NULL,
    sequence integer NOT NULL,
    kind public.model_promotion_kind NOT NULL,
    actor text NOT NULL,
    prior_version_checksum text NOT NULL,
    new_version_checksum text NOT NULL,
    content_checksum text NOT NULL,
    event_json jsonb NOT NULL,
    CONSTRAINT model_promotion_event_actor_check CHECK (public.source_text_nonblank(actor)),
    CONSTRAINT model_promotion_event_check CHECK ((event_id = ('model-promotion-'::text || content_checksum))),
    CONSTRAINT model_promotion_event_check1 CHECK (((event_json ->> 'event_id'::text) = event_id)),
    CONSTRAINT model_promotion_event_check10 CHECK (((kind <> 'rollback'::public.model_promotion_kind) OR (public.source_text_nonblank((event_json ->> 'reverts_event_id'::text)) AND ((event_json ->> 'caller_context'::text) = 'cli.model.rollback'::text)))),
    CONSTRAINT model_promotion_event_check11 CHECK ((content_checksum = public.learning_checksum(((event_json - 'event_id'::text) - 'content_checksum'::text)))),
    CONSTRAINT model_promotion_event_check2 CHECK ((((event_json ->> 'sequence'::text))::integer = sequence)),
    CONSTRAINT model_promotion_event_check3 CHECK (((event_json ->> 'kind'::text) = (kind)::text)),
    CONSTRAINT model_promotion_event_check4 CHECK (((event_json ->> 'actor'::text) = actor)),
    CONSTRAINT model_promotion_event_check5 CHECK (((event_json ->> 'prior_version_checksum'::text) = prior_version_checksum)),
    CONSTRAINT model_promotion_event_check6 CHECK (((event_json ->> 'new_version_checksum'::text) = new_version_checksum)),
    CONSTRAINT model_promotion_event_check7 CHECK ((prior_version_checksum <> new_version_checksum)),
    CONSTRAINT model_promotion_event_check8 CHECK ((new_version_checksum = public.learning_checksum((event_json -> 'new_payload'::text)))),
    CONSTRAINT model_promotion_event_check9 CHECK (((kind <> 'promotion'::public.model_promotion_kind) OR (public.source_text_nonblank((event_json ->> 'candidate_ref'::text)) AND public.source_text_nonblank((event_json ->> 'backtest_before_ref'::text)) AND public.source_text_nonblank((event_json ->> 'backtest_after_ref'::text)) AND ((event_json ->> 'caller_context'::text) = 'cli.model.promote'::text)))),
    CONSTRAINT model_promotion_event_content_checksum_check CHECK ((content_checksum ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT model_promotion_event_event_id_check CHECK (public.source_text_nonblank(event_id)),
    CONSTRAINT model_promotion_event_event_json_check CHECK ((jsonb_typeof(event_json) = 'object'::text)),
    CONSTRAINT model_promotion_event_new_version_checksum_check CHECK ((new_version_checksum ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT model_promotion_event_prior_version_checksum_check CHECK ((prior_version_checksum ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT model_promotion_event_sequence_check CHECK ((sequence >= 1))
);


--
-- Name: operational_alert_evaluation; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.operational_alert_evaluation (
    event_seq bigint NOT NULL,
    evaluation_id text NOT NULL,
    source_id text NOT NULL,
    evidence_scope public.evidence_scope NOT NULL,
    alert_id public.operational_alert_id NOT NULL,
    severity public.operational_alert_severity NOT NULL,
    state public.operational_alert_state NOT NULL,
    evaluated_at timestamp with time zone NOT NULL,
    runbook_anchor text NOT NULL,
    predicate_inputs jsonb NOT NULL,
    document jsonb NOT NULL,
    CONSTRAINT operational_alert_evaluation_check CHECK (((document ->> 'evaluation_id'::text) = evaluation_id)),
    CONSTRAINT operational_alert_evaluation_check1 CHECK (((document ->> 'source_id'::text) = source_id)),
    CONSTRAINT operational_alert_evaluation_check2 CHECK (((document ->> 'evidence_scope'::text) = (evidence_scope)::text)),
    CONSTRAINT operational_alert_evaluation_check3 CHECK (((document ->> 'alert_id'::text) = (alert_id)::text)),
    CONSTRAINT operational_alert_evaluation_check4 CHECK (((document ->> 'severity'::text) = (severity)::text)),
    CONSTRAINT operational_alert_evaluation_check5 CHECK (((document ->> 'state'::text) = (state)::text)),
    CONSTRAINT operational_alert_evaluation_check6 CHECK (((document ->> 'runbook_anchor'::text) = runbook_anchor)),
    CONSTRAINT operational_alert_evaluation_check7 CHECK (((document -> 'predicate_inputs'::text) = predicate_inputs)),
    CONSTRAINT operational_alert_evaluation_document_check CHECK ((jsonb_typeof(document) = 'object'::text)),
    CONSTRAINT operational_alert_evaluation_evaluation_id_check CHECK (public.source_text_nonblank(evaluation_id)),
    CONSTRAINT operational_alert_evaluation_predicate_inputs_check CHECK ((jsonb_typeof(predicate_inputs) = 'object'::text)),
    CONSTRAINT operational_alert_evaluation_runbook_anchor_check CHECK ((runbook_anchor ~ '^phase-89-alert-[a-z0-9-]+$'::text)),
    CONSTRAINT operational_alert_evaluation_source_id_check CHECK (public.source_text_nonblank(source_id))
);


--
-- Name: operational_alert_evaluation_event_seq_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.operational_alert_evaluation_event_seq_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: operational_alert_evaluation_event_seq_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.operational_alert_evaluation_event_seq_seq OWNED BY public.operational_alert_evaluation.event_seq;


--
-- Name: operational_drill_receipt; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.operational_drill_receipt (
    event_seq bigint NOT NULL,
    receipt_id text NOT NULL,
    drill_kind text NOT NULL,
    evidence_scope public.evidence_scope NOT NULL,
    evidence_ref text NOT NULL,
    operator_name text NOT NULL,
    started_at timestamp with time zone NOT NULL,
    completed_at timestamp with time zone NOT NULL,
    outcome text NOT NULL,
    document jsonb NOT NULL,
    CONSTRAINT operational_drill_receipt_check CHECK ((completed_at >= started_at)),
    CONSTRAINT operational_drill_receipt_check1 CHECK (((document ->> 'receipt_id'::text) = receipt_id)),
    CONSTRAINT operational_drill_receipt_check2 CHECK (((document ->> 'drill_kind'::text) = drill_kind)),
    CONSTRAINT operational_drill_receipt_check3 CHECK (((document ->> 'evidence_scope'::text) = (evidence_scope)::text)),
    CONSTRAINT operational_drill_receipt_check4 CHECK (((document ->> 'evidence_ref'::text) = evidence_ref)),
    CONSTRAINT operational_drill_receipt_check5 CHECK (((document ->> 'operator'::text) = operator_name)),
    CONSTRAINT operational_drill_receipt_check6 CHECK (((document ->> 'outcome'::text) = outcome)),
    CONSTRAINT operational_drill_receipt_document_check CHECK ((jsonb_typeof(document) = 'object'::text)),
    CONSTRAINT operational_drill_receipt_drill_kind_check CHECK (public.source_text_nonblank(drill_kind)),
    CONSTRAINT operational_drill_receipt_evidence_ref_check CHECK (public.source_text_nonblank(evidence_ref)),
    CONSTRAINT operational_drill_receipt_operator_name_check CHECK (public.source_text_nonblank(operator_name)),
    CONSTRAINT operational_drill_receipt_outcome_check CHECK ((outcome = ANY (ARRAY['passed'::text, 'failed'::text, 'indeterminate'::text]))),
    CONSTRAINT operational_drill_receipt_receipt_id_check CHECK (public.source_text_nonblank(receipt_id))
);


--
-- Name: operational_drill_receipt_event_seq_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.operational_drill_receipt_event_seq_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: operational_drill_receipt_event_seq_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.operational_drill_receipt_event_seq_seq OWNED BY public.operational_drill_receipt.event_seq;


--
-- Name: operational_stage_success; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.operational_stage_success (
    event_seq bigint NOT NULL,
    success_id text NOT NULL,
    source_id text NOT NULL,
    evidence_scope public.evidence_scope NOT NULL,
    stage public.operational_stage NOT NULL,
    evidence_ref text NOT NULL,
    succeeded_at timestamp with time zone NOT NULL,
    document jsonb NOT NULL,
    CONSTRAINT operational_stage_success_check CHECK (((document ->> 'success_id'::text) = success_id)),
    CONSTRAINT operational_stage_success_check1 CHECK (((document ->> 'source_id'::text) = source_id)),
    CONSTRAINT operational_stage_success_check2 CHECK (((document ->> 'evidence_scope'::text) = (evidence_scope)::text)),
    CONSTRAINT operational_stage_success_check3 CHECK (((document ->> 'stage'::text) = (stage)::text)),
    CONSTRAINT operational_stage_success_check4 CHECK (((document ->> 'evidence_ref'::text) = evidence_ref)),
    CONSTRAINT operational_stage_success_document_check CHECK ((jsonb_typeof(document) = 'object'::text)),
    CONSTRAINT operational_stage_success_evidence_ref_check CHECK (public.source_text_nonblank(evidence_ref)),
    CONSTRAINT operational_stage_success_source_id_check CHECK (public.source_text_nonblank(source_id)),
    CONSTRAINT operational_stage_success_success_id_check CHECK (public.source_text_nonblank(success_id))
);


--
-- Name: operational_stage_success_event_seq_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.operational_stage_success_event_seq_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: operational_stage_success_event_seq_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.operational_stage_success_event_seq_seq OWNED BY public.operational_stage_success.event_seq;


--
-- Name: operational_supervision_heartbeat; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.operational_supervision_heartbeat (
    event_seq bigint NOT NULL,
    heartbeat_id text NOT NULL,
    unit public.operational_unit NOT NULL,
    source_id text,
    evidence_ref text NOT NULL,
    observed_at timestamp with time zone NOT NULL,
    document jsonb NOT NULL,
    CONSTRAINT operational_supervision_heartbeat_check CHECK (((document ->> 'heartbeat_id'::text) = heartbeat_id)),
    CONSTRAINT operational_supervision_heartbeat_check1 CHECK (((document ->> 'unit'::text) = (unit)::text)),
    CONSTRAINT operational_supervision_heartbeat_check2 CHECK (((document ->> 'evidence_ref'::text) = evidence_ref)),
    CONSTRAINT operational_supervision_heartbeat_document_check CHECK ((jsonb_typeof(document) = 'object'::text)),
    CONSTRAINT operational_supervision_heartbeat_evidence_ref_check CHECK (public.source_text_nonblank(evidence_ref)),
    CONSTRAINT operational_supervision_heartbeat_heartbeat_id_check CHECK (public.source_text_nonblank(heartbeat_id))
);


--
-- Name: operational_supervision_heartbeat_event_seq_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.operational_supervision_heartbeat_event_seq_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: operational_supervision_heartbeat_event_seq_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.operational_supervision_heartbeat_event_seq_seq OWNED BY public.operational_supervision_heartbeat.event_seq;


--
-- Name: outcome; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.outcome (
    household_id text NOT NULL,
    contacted boolean DEFAULT false NOT NULL,
    responded boolean DEFAULT false NOT NULL,
    toured boolean DEFAULT false NOT NULL,
    converted boolean DEFAULT false NOT NULL,
    declined_reason text,
    correction_log jsonb DEFAULT '[]'::jsonb NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL
);


--
-- Name: outcome_appearance; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.outcome_appearance (
    household_id text NOT NULL,
    render_id text NOT NULL,
    appeared_at timestamp with time zone NOT NULL
);


--
-- Name: outcome_batch_spec; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.outcome_batch_spec (
    batch_spec_id text NOT NULL,
    evidence_scope public.evidence_scope NOT NULL,
    origin_class public.first_party_origin_class NOT NULL,
    window_start timestamp with time zone NOT NULL,
    window_end timestamp with time zone NOT NULL,
    content_checksum text NOT NULL,
    spec_json jsonb NOT NULL,
    CONSTRAINT outcome_batch_spec_batch_spec_id_check CHECK (public.source_text_nonblank(batch_spec_id)),
    CONSTRAINT outcome_batch_spec_check CHECK (public.first_party_scope_origin_valid(evidence_scope, origin_class)),
    CONSTRAINT outcome_batch_spec_check1 CHECK ((window_end > window_start)),
    CONSTRAINT outcome_batch_spec_check2 CHECK (((spec_json ->> 'batch_spec_id'::text) = batch_spec_id)),
    CONSTRAINT outcome_batch_spec_check3 CHECK (((spec_json ->> 'content_checksum'::text) = content_checksum)),
    CONSTRAINT outcome_batch_spec_check4 CHECK (((spec_json ->> 'evidence_scope'::text) = (evidence_scope)::text)),
    CONSTRAINT outcome_batch_spec_check5 CHECK (((spec_json ->> 'origin_class'::text) = (origin_class)::text)),
    CONSTRAINT outcome_batch_spec_check6 CHECK ((content_checksum = public.learning_checksum(((spec_json - 'batch_spec_id'::text) - 'content_checksum'::text)))),
    CONSTRAINT outcome_batch_spec_check7 CHECK ((batch_spec_id = ('outcome-batch-spec-'::text || content_checksum))),
    CONSTRAINT outcome_batch_spec_content_checksum_check CHECK ((content_checksum ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT outcome_batch_spec_spec_json_check CHECK ((jsonb_typeof(spec_json) = 'object'::text)),
    CONSTRAINT outcome_batch_spec_spec_json_check1 CHECK ((((spec_json ->> 'require_label_completeness'::text))::boolean IS TRUE)),
    CONSTRAINT outcome_batch_spec_spec_json_check2 CHECK ((((spec_json ->> 'require_source_completeness'::text))::boolean IS TRUE))
);


--
-- Name: outcome_event; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.outcome_event (
    event_seq bigint NOT NULL,
    household_id text NOT NULL,
    kind public.outcome_kind NOT NULL,
    observed_at timestamp with time zone NOT NULL,
    crm_ref text NOT NULL
);


--
-- Name: outcome_event_event_seq_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.outcome_event_event_seq_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: outcome_event_event_seq_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.outcome_event_event_seq_seq OWNED BY public.outcome_event.event_seq;


--
-- Name: outreach_log; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.outreach_log (
    log_id text NOT NULL,
    person_id text,
    render_id text,
    disposition public.disposition NOT NULL,
    noted_at timestamp with time zone DEFAULT now() NOT NULL,
    response_note text,
    claim_ref text
);


--
-- Name: person; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.person (
    person_id text NOT NULL,
    household_id text NOT NULL,
    full_name text NOT NULL,
    name_variants jsonb DEFAULT '[]'::jsonb NOT NULL,
    kind public.person_kind NOT NULL,
    tier text,
    join_date date,
    cohort text,
    crm_ref text,
    status public.person_status DEFAULT 'active'::public.person_status NOT NULL,
    age_band text,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    spouse_name text,
    identity_tombstone_for text,
    CONSTRAINT person_identity_tombstone_not_self CHECK (((identity_tombstone_for IS NULL) OR (identity_tombstone_for <> person_id)))
);


--
-- Name: person_profile; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.person_profile (
    profile_id text NOT NULL,
    household_id text NOT NULL,
    person_id text NOT NULL,
    display_name text NOT NULL,
    instantiation_basis text NOT NULL,
    instantiation_source_ref text,
    instantiated_by_human text,
    instantiated_at timestamp with time zone NOT NULL,
    research_posture text DEFAULT 'not_yet_researched'::text NOT NULL,
    last_research_attempt_at timestamp with time zone,
    next_refresh_due_at timestamp with time zone,
    is_origin_profile boolean DEFAULT false NOT NULL,
    CONSTRAINT person_profile_display_name_check CHECK ((btrim(display_name) <> ''::text)),
    CONSTRAINT person_profile_first_party_source CHECK (((instantiation_basis = ANY (ARRAY['operator'::text, 'legacy_single_subject'::text])) OR (instantiation_source_ref IS NOT NULL))),
    CONSTRAINT person_profile_instantiated_by_human_check CHECK (((instantiated_by_human IS NULL) OR (btrim(instantiated_by_human) <> ''::text))),
    CONSTRAINT person_profile_instantiation_basis_check CHECK ((instantiation_basis = ANY (ARRAY['first_party_declaration'::text, 'first_party_co_party'::text, 'operator'::text, 'legacy_single_subject'::text]))),
    CONSTRAINT person_profile_instantiation_source_ref_check CHECK (((instantiation_source_ref IS NULL) OR (btrim(instantiation_source_ref) <> ''::text))),
    CONSTRAINT person_profile_legacy_marker CHECK (((instantiation_basis <> 'legacy_single_subject'::text) OR ((instantiation_source_ref = 'migration:0061_person_profiles'::text) AND is_origin_profile))),
    CONSTRAINT person_profile_legacy_not_human CHECK (((instantiation_basis <> 'legacy_single_subject'::text) OR (instantiated_by_human IS NULL))),
    CONSTRAINT person_profile_operator_human CHECK (((instantiation_basis = 'operator'::text) = (instantiated_by_human IS NOT NULL))),
    CONSTRAINT person_profile_operator_source CHECK (((instantiation_basis <> 'operator'::text) OR (instantiation_source_ref IS NOT NULL))),
    CONSTRAINT person_profile_refresh_ordered CHECK (((next_refresh_due_at IS NULL) OR (last_research_attempt_at IS NULL) OR (next_refresh_due_at >= last_research_attempt_at))),
    CONSTRAINT person_profile_research_posture_check CHECK ((research_posture = ANY (ARRAY['not_yet_researched'::text, 'confirmed'::text, 'ambiguous'::text, 'thin'::text])))
);


--
-- Name: person_profile_supersession; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.person_profile_supersession (
    superseded_profile_id text NOT NULL,
    successor_profile_id text NOT NULL,
    repair_kind text NOT NULL,
    operator text NOT NULL,
    reason text NOT NULL,
    disposition_ref text NOT NULL,
    repaired_at timestamp with time zone NOT NULL,
    CONSTRAINT person_profile_supersession_disposition_given CHECK ((btrim(disposition_ref) <> ''::text)),
    CONSTRAINT person_profile_supersession_kind CHECK ((repair_kind = ANY (ARRAY['merge'::text, 'split'::text]))),
    CONSTRAINT person_profile_supersession_not_self CHECK ((successor_profile_id <> superseded_profile_id)),
    CONSTRAINT person_profile_supersession_operator_named CHECK ((btrim(operator) <> ''::text)),
    CONSTRAINT person_profile_supersession_reason_given CHECK ((btrim(reason) <> ''::text))
);


--
-- Name: phase85_behavior_mapping; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.phase85_behavior_mapping (
    version text NOT NULL,
    mapping_checksum text NOT NULL,
    created_at timestamp with time zone NOT NULL,
    mapping_json jsonb NOT NULL,
    CONSTRAINT phase85_behavior_mapping_check CHECK (((mapping_json ->> 'version'::text) = version)),
    CONSTRAINT phase85_behavior_mapping_check1 CHECK (((mapping_json ->> 'mapping_checksum'::text) = mapping_checksum)),
    CONSTRAINT phase85_behavior_mapping_check2 CHECK ((((mapping_json ->> 'created_at'::text))::timestamp with time zone = created_at)),
    CONSTRAINT phase85_behavior_mapping_mapping_checksum_check CHECK ((mapping_checksum ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT phase85_behavior_mapping_mapping_json_check CHECK ((jsonb_typeof(mapping_json) = 'object'::text)),
    CONSTRAINT phase85_behavior_mapping_version_check CHECK (public.source_text_nonblank(version))
);


--
-- Name: phase85_behavior_transition; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.phase85_behavior_transition (
    transition_id text NOT NULL,
    source_id text NOT NULL,
    evidence_scope public.evidence_scope NOT NULL,
    origin_class public.first_party_origin_class NOT NULL,
    product_household_id text NOT NULL,
    canonical_event_id text NOT NULL,
    canonical_revision_id text NOT NULL,
    mapping_version text NOT NULL,
    behavior_class public.phase85_behavior_class NOT NULL,
    source_event_at timestamp with time zone NOT NULL,
    canonical_revision_effective_at timestamp with time zone NOT NULL,
    canonical_revision_observed_at timestamp with time zone NOT NULL,
    canonical_revision_applied_at timestamp with time zone NOT NULL,
    attribution_state public.phase85_attribution_state NOT NULL,
    appearance_id text,
    content_checksum text NOT NULL,
    transition_json jsonb NOT NULL,
    CONSTRAINT phase85_behavior_transition_check CHECK (public.first_party_scope_origin_valid(evidence_scope, origin_class)),
    CONSTRAINT phase85_behavior_transition_check1 CHECK (((attribution_state = 'attributed'::public.phase85_attribution_state) = (appearance_id IS NOT NULL))),
    CONSTRAINT phase85_behavior_transition_check2 CHECK (((transition_json ->> 'transition_id'::text) = transition_id)),
    CONSTRAINT phase85_behavior_transition_check3 CHECK (((transition_json ->> 'content_checksum'::text) = content_checksum)),
    CONSTRAINT phase85_behavior_transition_content_checksum_check CHECK ((content_checksum ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT phase85_behavior_transition_transition_id_check CHECK (public.source_text_nonblank(transition_id)),
    CONSTRAINT phase85_behavior_transition_transition_json_check CHECK ((jsonb_typeof(transition_json) = 'object'::text))
);


--
-- Name: phase85_current_behavior_transition; Type: VIEW; Schema: public; Owner: -
--

CREATE VIEW public.phase85_current_behavior_transition AS
 SELECT transition_id,
    source_id,
    evidence_scope,
    origin_class,
    product_household_id,
    canonical_event_id,
    canonical_revision_id,
    mapping_version,
    behavior_class,
    source_event_at,
    canonical_revision_effective_at,
    canonical_revision_observed_at,
    canonical_revision_applied_at,
    attribution_state,
    appearance_id,
    content_checksum,
    transition_json,
    current_rank
   FROM ( SELECT transition.transition_id,
            transition.source_id,
            transition.evidence_scope,
            transition.origin_class,
            transition.product_household_id,
            transition.canonical_event_id,
            transition.canonical_revision_id,
            transition.mapping_version,
            transition.behavior_class,
            transition.source_event_at,
            transition.canonical_revision_effective_at,
            transition.canonical_revision_observed_at,
            transition.canonical_revision_applied_at,
            transition.attribution_state,
            transition.appearance_id,
            transition.content_checksum,
            transition.transition_json,
            row_number() OVER (PARTITION BY transition.mapping_version, transition.canonical_event_id ORDER BY transition.canonical_revision_effective_at DESC, transition.canonical_revision_observed_at DESC, transition.canonical_revision_applied_at DESC, transition.canonical_revision_id DESC) AS current_rank
           FROM public.phase85_behavior_transition transition) ranked
  WHERE (current_rank = 1);


--
-- Name: phase85_current_folio; Type: VIEW; Schema: public; Owner: -
--

CREATE VIEW public.phase85_current_folio AS
 WITH ordered AS (
         SELECT transition.transition_id,
            transition.source_id,
            transition.evidence_scope,
            transition.origin_class,
            transition.product_household_id,
            transition.canonical_event_id,
            transition.canonical_revision_id,
            transition.mapping_version,
            transition.behavior_class,
            transition.source_event_at,
            transition.canonical_revision_effective_at,
            transition.canonical_revision_observed_at,
            transition.canonical_revision_applied_at,
            transition.attribution_state,
            transition.appearance_id,
            transition.content_checksum,
            transition.transition_json,
            transition.current_rank,
            bool_or((transition.behavior_class = 'contacted'::public.phase85_behavior_class)) OVER (PARTITION BY transition.product_household_id, transition.source_id, transition.evidence_scope, transition.origin_class, transition.mapping_version ORDER BY transition.source_event_at, transition.canonical_event_id, transition.canonical_revision_id) AS opened,
            row_number() OVER (PARTITION BY transition.product_household_id, transition.source_id, transition.evidence_scope, transition.origin_class, transition.mapping_version ORDER BY transition.source_event_at DESC, transition.canonical_event_id DESC, transition.canonical_revision_id DESC) AS reverse_rank
           FROM public.phase85_current_behavior_transition transition
        )
 SELECT transition_id,
    source_id,
    evidence_scope,
    origin_class,
    product_household_id,
    canonical_event_id,
    canonical_revision_id,
    mapping_version,
    behavior_class,
    source_event_at,
    canonical_revision_effective_at,
    canonical_revision_observed_at,
    canonical_revision_applied_at,
    attribution_state,
    appearance_id,
    content_checksum,
    transition_json,
    current_rank,
    opened,
    reverse_rank
   FROM ordered
  WHERE (opened AND (reverse_rank = 1));


--
-- Name: phase85_pretour_request; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.phase85_pretour_request (
    request_id text NOT NULL,
    household_id text NOT NULL,
    source_id text,
    evidence_scope public.evidence_scope NOT NULL,
    origin_class public.first_party_origin_class NOT NULL,
    triggering_transition_id text,
    triggering_canonical_revision_id text,
    render_id text,
    safety_checksum text NOT NULL,
    gate_checksum text NOT NULL,
    state public.phase85_pretour_state NOT NULL,
    delivery_allowed boolean NOT NULL,
    requested_at timestamp with time zone NOT NULL,
    content_checksum text NOT NULL,
    request_json jsonb NOT NULL,
    CONSTRAINT phase85_pretour_request_check CHECK (public.first_party_scope_origin_valid(evidence_scope, origin_class)),
    CONSTRAINT phase85_pretour_request_check1 CHECK (((NOT delivery_allowed) OR ((evidence_scope = 'production'::public.evidence_scope) AND (origin_class = 'live'::public.first_party_origin_class) AND (state = ANY (ARRAY['requested'::public.phase85_pretour_state, 'rendered'::public.phase85_pretour_state]))))),
    CONSTRAINT phase85_pretour_request_check2 CHECK (((state <> 'internal_only'::public.phase85_pretour_state) OR (NOT delivery_allowed))),
    CONSTRAINT phase85_pretour_request_check3 CHECK (((request_json ->> 'request_id'::text) = request_id)),
    CONSTRAINT phase85_pretour_request_check4 CHECK (((request_json ->> 'content_checksum'::text) = content_checksum)),
    CONSTRAINT phase85_pretour_request_content_checksum_check CHECK ((content_checksum ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT phase85_pretour_request_gate_checksum_check CHECK ((gate_checksum ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT phase85_pretour_request_request_id_check CHECK (public.source_text_nonblank(request_id)),
    CONSTRAINT phase85_pretour_request_request_json_check CHECK ((jsonb_typeof(request_json) = 'object'::text)),
    CONSTRAINT phase85_pretour_request_safety_checksum_check CHECK ((safety_checksum ~ '^[0-9a-f]{64}$'::text))
);


--
-- Name: phase85_current_pretour_request; Type: VIEW; Schema: public; Owner: -
--

CREATE VIEW public.phase85_current_pretour_request AS
 SELECT request_id,
    household_id,
    source_id,
    evidence_scope,
    origin_class,
    triggering_transition_id,
    triggering_canonical_revision_id,
    render_id,
    safety_checksum,
    gate_checksum,
    state,
    delivery_allowed,
    requested_at,
    content_checksum,
    request_json,
    current_rank
   FROM ( SELECT request.request_id,
            request.household_id,
            request.source_id,
            request.evidence_scope,
            request.origin_class,
            request.triggering_transition_id,
            request.triggering_canonical_revision_id,
            request.render_id,
            request.safety_checksum,
            request.gate_checksum,
            request.state,
            request.delivery_allowed,
            request.requested_at,
            request.content_checksum,
            request.request_json,
            row_number() OVER (PARTITION BY request.triggering_transition_id ORDER BY request.requested_at DESC, request.request_id DESC) AS current_rank
           FROM public.phase85_pretour_request request) ranked
  WHERE (current_rank = 1);


--
-- Name: phase85_folio_entry; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.phase85_folio_entry (
    entry_id text NOT NULL,
    household_id text NOT NULL,
    source_id text NOT NULL,
    evidence_scope public.evidence_scope NOT NULL,
    origin_class public.first_party_origin_class NOT NULL,
    mapping_version text NOT NULL,
    transition_id text NOT NULL,
    source_event_at timestamp with time zone NOT NULL,
    recorded_at timestamp with time zone NOT NULL,
    content_checksum text NOT NULL,
    entry_json jsonb NOT NULL,
    CONSTRAINT phase85_folio_entry_check CHECK (public.first_party_scope_origin_valid(evidence_scope, origin_class)),
    CONSTRAINT phase85_folio_entry_check1 CHECK (((entry_json ->> 'entry_id'::text) = entry_id)),
    CONSTRAINT phase85_folio_entry_check2 CHECK (((entry_json ->> 'content_checksum'::text) = content_checksum)),
    CONSTRAINT phase85_folio_entry_content_checksum_check CHECK ((content_checksum ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT phase85_folio_entry_entry_id_check CHECK (public.source_text_nonblank(entry_id)),
    CONSTRAINT phase85_folio_entry_entry_json_check CHECK ((jsonb_typeof(entry_json) = 'object'::text))
);


--
-- Name: phase85_outcome_appearance; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.phase85_outcome_appearance (
    appearance_id text NOT NULL,
    household_id text NOT NULL,
    render_id text NOT NULL,
    render_checksum text NOT NULL,
    section text NOT NULL,
    row_ordinal integer NOT NULL,
    row_checksum text NOT NULL,
    delivery_key text NOT NULL,
    lead_event_id text,
    lead_revision_id text,
    attribution_eligible boolean NOT NULL,
    appeared_at timestamp with time zone NOT NULL,
    content_checksum text NOT NULL,
    appearance_json jsonb NOT NULL,
    CONSTRAINT phase85_outcome_appearance_appearance_id_check CHECK (public.source_text_nonblank(appearance_id)),
    CONSTRAINT phase85_outcome_appearance_appearance_json_check CHECK ((jsonb_typeof(appearance_json) = 'object'::text)),
    CONSTRAINT phase85_outcome_appearance_check CHECK (((appearance_json ->> 'appearance_id'::text) = appearance_id)),
    CONSTRAINT phase85_outcome_appearance_check1 CHECK (((appearance_json ->> 'content_checksum'::text) = content_checksum)),
    CONSTRAINT phase85_outcome_appearance_content_checksum_check CHECK ((content_checksum ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT phase85_outcome_appearance_render_checksum_check CHECK ((render_checksum ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT phase85_outcome_appearance_row_checksum_check CHECK ((row_checksum ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT phase85_outcome_appearance_row_ordinal_check CHECK ((row_ordinal >= 0)),
    CONSTRAINT phase85_outcome_appearance_section_check CHECK (public.source_text_nonblank(section))
);


--
-- Name: phase85_outcome_quarantine; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.phase85_outcome_quarantine (
    quarantine_id text NOT NULL,
    source_id text NOT NULL,
    evidence_scope public.evidence_scope NOT NULL,
    origin_class public.first_party_origin_class NOT NULL,
    canonical_event_id text NOT NULL,
    canonical_revision_id text NOT NULL,
    mapping_version text NOT NULL,
    reason text NOT NULL,
    recorded_at timestamp with time zone NOT NULL,
    content_checksum text NOT NULL,
    quarantine_json jsonb NOT NULL,
    CONSTRAINT phase85_outcome_quarantine_check CHECK (public.first_party_scope_origin_valid(evidence_scope, origin_class)),
    CONSTRAINT phase85_outcome_quarantine_check1 CHECK (((quarantine_json ->> 'quarantine_id'::text) = quarantine_id)),
    CONSTRAINT phase85_outcome_quarantine_check2 CHECK (((quarantine_json ->> 'content_checksum'::text) = content_checksum)),
    CONSTRAINT phase85_outcome_quarantine_content_checksum_check CHECK ((content_checksum ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT phase85_outcome_quarantine_quarantine_id_check CHECK (public.source_text_nonblank(quarantine_id)),
    CONSTRAINT phase85_outcome_quarantine_quarantine_json_check CHECK ((jsonb_typeof(quarantine_json) = 'object'::text)),
    CONSTRAINT phase85_outcome_quarantine_reason_check CHECK ((reason = ANY (ARRAY['unapproved_canonical_binding'::text, 'unrecognized_pipeline_state'::text, 'unknown_product_assignment'::text, 'unknown_lead_event'::text])))
);


--
-- Name: phase85_rate_decision; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.phase85_rate_decision (
    decision_id text NOT NULL,
    source_id text NOT NULL,
    evidence_scope public.evidence_scope NOT NULL,
    origin_class public.first_party_origin_class NOT NULL,
    lead_event_id text NOT NULL,
    lead_revision_id text NOT NULL,
    policy_version text NOT NULL,
    safety_checksum text NOT NULL,
    state public.phase85_rate_state NOT NULL,
    production_effect boolean NOT NULL,
    decided_at timestamp with time zone NOT NULL,
    content_checksum text NOT NULL,
    decision_json jsonb NOT NULL,
    CONSTRAINT phase85_rate_decision_check CHECK (public.first_party_scope_origin_valid(evidence_scope, origin_class)),
    CONSTRAINT phase85_rate_decision_check1 CHECK (((NOT production_effect) OR ((evidence_scope = 'production'::public.evidence_scope) AND (origin_class = 'live'::public.first_party_origin_class) AND (state = 'surfaced'::public.phase85_rate_state)))),
    CONSTRAINT phase85_rate_decision_check2 CHECK (((decision_json ->> 'decision_id'::text) = decision_id)),
    CONSTRAINT phase85_rate_decision_check3 CHECK (((decision_json ->> 'content_checksum'::text) = content_checksum)),
    CONSTRAINT phase85_rate_decision_content_checksum_check CHECK ((content_checksum ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT phase85_rate_decision_decision_id_check CHECK (public.source_text_nonblank(decision_id)),
    CONSTRAINT phase85_rate_decision_decision_json_check CHECK ((jsonb_typeof(decision_json) = 'object'::text)),
    CONSTRAINT phase85_rate_decision_safety_checksum_check CHECK ((safety_checksum ~ '^[0-9a-f]{64}$'::text))
);


--
-- Name: raw_hit; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.raw_hit (
    hit_id text NOT NULL,
    feed_id text NOT NULL,
    url text NOT NULL,
    title text DEFAULT ''::text NOT NULL,
    body_snippet text DEFAULT ''::text NOT NULL,
    published_at timestamp with time zone,
    fetched_at timestamp with time zone DEFAULT now() NOT NULL,
    dedupe_hash text NOT NULL,
    incident_location jsonb,
    dnt_class boolean DEFAULT false NOT NULL,
    upstream_event_id text,
    upstream_revision_id text,
    operation text DEFAULT 'upsert'::text NOT NULL,
    CONSTRAINT raw_hit_certified_identity_pair CHECK ((((upstream_event_id IS NULL) AND (upstream_revision_id IS NULL)) OR (public.phase88_nonblank(upstream_event_id) AND public.phase88_nonblank(upstream_revision_id)))),
    CONSTRAINT raw_hit_deletion_tombstone CHECK (((operation <> 'deletion'::text) OR ((title = ''::text) AND (body_snippet = ''::text) AND (incident_location IS NULL)))),
    CONSTRAINT raw_hit_operation_check CHECK ((operation = ANY (ARRAY['upsert'::text, 'correction'::text, 'deletion'::text])))
);


--
-- Name: recorded_feed_observation; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.recorded_feed_observation (
    observation_id text NOT NULL,
    replay_id text NOT NULL,
    feed_id text NOT NULL,
    upstream_event_id text NOT NULL,
    upstream_revision_id text NOT NULL,
    captured_at timestamp with time zone NOT NULL,
    CONSTRAINT recorded_feed_observation_check CHECK ((observation_id = ('feed-observation-'::text || "left"(md5(((((((((replay_id || ''::text) || feed_id) || ''::text) || upstream_event_id) || ''::text) || upstream_revision_id) || ''::text) || to_char((captured_at AT TIME ZONE 'UTC'::text), 'YYYY-MM-DD"T"HH24:MI:SS.US"+00:00"'::text))), 24)))),
    CONSTRAINT recorded_feed_observation_replay_id_check CHECK (public.phase88_nonblank(replay_id))
);


--
-- Name: recorded_feed_revision; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.recorded_feed_revision (
    feed_id text NOT NULL,
    upstream_event_id text NOT NULL,
    upstream_revision_id text NOT NULL,
    operation text NOT NULL,
    supersedes_revision_id text,
    published_at timestamp with time zone NOT NULL,
    available_at timestamp with time zone NOT NULL,
    source_url text NOT NULL,
    title text NOT NULL,
    body_snippet text NOT NULL,
    incident_location jsonb,
    dnt_class boolean NOT NULL,
    content_sha256 character(64) NOT NULL,
    CONSTRAINT recorded_feed_revision_body_snippet_check CHECK ((length(body_snippet) <= 8192)),
    CONSTRAINT recorded_feed_revision_check CHECK ((published_at <= available_at)),
    CONSTRAINT recorded_feed_revision_check1 CHECK ((((operation = ANY (ARRAY['correction'::text, 'deletion'::text])) AND (supersedes_revision_id IS NOT NULL) AND public.phase88_nonblank(supersedes_revision_id) AND (supersedes_revision_id <> upstream_revision_id)) OR ((operation = 'upsert'::text) AND (supersedes_revision_id IS NULL)))),
    CONSTRAINT recorded_feed_revision_check2 CHECK (((operation <> 'deletion'::text) OR ((title = ''::text) AND (body_snippet = ''::text) AND (incident_location IS NULL)))),
    CONSTRAINT recorded_feed_revision_content_sha256_check CHECK ((content_sha256 ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT recorded_feed_revision_feed_id_check CHECK (public.phase88_nonblank(feed_id)),
    CONSTRAINT recorded_feed_revision_operation_check CHECK ((operation = ANY (ARRAY['upsert'::text, 'correction'::text, 'deletion'::text]))),
    CONSTRAINT recorded_feed_revision_source_url_check CHECK (public.phase88_nonblank(source_url)),
    CONSTRAINT recorded_feed_revision_title_check CHECK ((length(title) <= 2048)),
    CONSTRAINT recorded_feed_revision_upstream_event_id_check CHECK (public.phase88_nonblank(upstream_event_id)),
    CONSTRAINT recorded_feed_revision_upstream_revision_id_check CHECK (public.phase88_nonblank(upstream_revision_id))
);


--
-- Name: render; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.render (
    render_id text NOT NULL,
    kind public.render_kind NOT NULL,
    person_id text,
    household_id text,
    event_id text,
    body_ref text,
    status public.render_status DEFAULT 'draft'::public.render_status NOT NULL,
    doc jsonb DEFAULT '{}'::jsonb NOT NULL,
    reviewed_by text,
    reviewed_at timestamp with time zone,
    delivered_at timestamp with time zone,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    review_reasons jsonb DEFAULT '[]'::jsonb NOT NULL,
    evaluation_run_id text
);


--
-- Name: render_gate_proof; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.render_gate_proof (
    render_id text NOT NULL,
    gate_kind text NOT NULL,
    gate_version text NOT NULL,
    passed boolean NOT NULL,
    checked_at timestamp with time zone NOT NULL,
    evaluation_run_id text,
    CONSTRAINT render_gate_proof_passed_check CHECK (passed)
);


--
-- Name: render_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.render_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: research_claim; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.research_claim (
    claim_id text NOT NULL,
    run_id text NOT NULL,
    category public.claim_category NOT NULL,
    state public.research_claim_state NOT NULL,
    claim text NOT NULL,
    source_url text NOT NULL,
    source_date date,
    date_status public.date_status NOT NULL,
    confidence public.claim_confidence NOT NULL,
    anchors jsonb DEFAULT '[]'::jsonb NOT NULL,
    corroborating_models integer DEFAULT 0 NOT NULL,
    mapped_slot text,
    quarantine_reason text,
    claim_seq bigint NOT NULL,
    slot text,
    evidence_record_id text,
    education jsonb,
    CONSTRAINT research_claim_date_field_present CHECK ((NOT ((source_date IS NULL) AND (date_status = 'dated'::public.date_status)))),
    CONSTRAINT research_claim_education_is_an_education_claim CHECK (((education IS NULL) OR (category = 'education'::public.claim_category))),
    CONSTRAINT research_claim_education_names_school_and_anchor CHECK (((education IS NULL) OR ((btrim(COALESCE((education ->> 'institution_name'::text), ''::text)) <> ''::text) AND (btrim(COALESCE(((education -> 'identity_anchor'::text) ->> 'value'::text), ''::text)) <> ''::text) AND (btrim(COALESCE(((education -> 'identity_anchor'::text) ->> 'kind'::text), ''::text)) <> ''::text)))),
    CONSTRAINT research_claim_retained_is_not_quarantined CHECK ((NOT ((evidence_record_id IS NOT NULL) AND (quarantine_reason IS NOT NULL)))),
    CONSTRAINT research_claim_retained_or_mapped CHECK ((NOT ((evidence_record_id IS NOT NULL) AND (mapped_slot IS NOT NULL))))
);


--
-- Name: research_claim_claim_seq_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.research_claim_claim_seq_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: research_claim_claim_seq_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.research_claim_claim_seq_seq OWNED BY public.research_claim.claim_seq;


--
-- Name: research_evidence_record; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.research_evidence_record (
    record_id text NOT NULL,
    household_id text NOT NULL,
    category public.claim_category NOT NULL,
    run_id text NOT NULL,
    claim_id text NOT NULL,
    record_kind text NOT NULL,
    temporal_status text NOT NULL,
    subject_attribution text NOT NULL,
    scoring_eligibility text DEFAULT 'non_scoring'::text NOT NULL,
    resolution_state text DEFAULT 'unresolved'::text NOT NULL,
    proposition_key text,
    underlying_event_key text,
    qualifies_record_id text,
    supersedes_record_id text,
    recorded_at timestamp with time zone NOT NULL,
    document jsonb NOT NULL,
    record_seq bigint NOT NULL,
    person_id text,
    record_subtype text,
    region_key text,
    amount_kind text,
    personal_bridge_supported boolean DEFAULT false NOT NULL,
    institution_key text,
    CONSTRAINT research_evidence_amount_agrees CHECK (((NOT (((document -> 'detail'::text) ->> 'amount_kind'::text) IS DISTINCT FROM amount_kind)) AND (COALESCE((((document -> 'detail'::text) ->> 'personal_bridge_supported'::text))::boolean, false) = personal_bridge_supported))),
    CONSTRAINT research_evidence_attachment_agrees CHECK (((NOT ((document ->> 'person_id'::text) IS DISTINCT FROM person_id)) AND (NOT (((document -> 'detail'::text) ->> 'subtype'::text) IS DISTINCT FROM record_subtype)))),
    CONSTRAINT research_evidence_bridge_needs_a_person CHECK (((NOT personal_bridge_supported) OR (subject_attribution <> ALL (ARRAY['firm'::text, 'fund'::text, 'foundation'::text, 'other'::text, 'parent'::text, 'adult_child'::text])))),
    CONSTRAINT research_evidence_contradiction_visible CHECK ((((document ->> 'state'::text) <> 'CONTRADICTED'::text) OR (temporal_status = 'contradicted'::text))),
    CONSTRAINT research_evidence_detail_carries_no_address CHECK (((jsonb_typeof((document -> 'detail'::text)) <> 'object'::text) OR (NOT ((document -> 'detail'::text) ?| ARRAY['street_address'::text, 'address'::text, 'address_line'::text, 'address_line_1'::text, 'street'::text, 'mailing_address'::text, 'postal_address'::text])))),
    CONSTRAINT research_evidence_document_agrees CHECK ((((document ->> 'record_id'::text) = record_id) AND ((document ->> 'household_id'::text) = household_id) AND ((document ->> 'category'::text) = (category)::text) AND ((document ->> 'run_id'::text) = run_id) AND ((document ->> 'claim_id'::text) = claim_id) AND ((document ->> 'record_kind'::text) = record_kind) AND ((document ->> 'temporal_status'::text) = temporal_status) AND ((document ->> 'subject_attribution'::text) = subject_attribution) AND ((document ->> 'scoring_eligibility'::text) = scoring_eligibility) AND ((document ->> 'resolution_state'::text) = resolution_state))),
    CONSTRAINT research_evidence_education_names_a_person CHECK (((((document -> 'detail'::text) ->> 'institution_key'::text) IS NULL) OR (person_id IS NOT NULL))),
    CONSTRAINT research_evidence_education_names_no_slot CHECK ((((document ->> 'category'::text) <> 'education'::text) OR ((document ->> 'candidate_slot'::text) IS NULL))),
    CONSTRAINT research_evidence_education_states_no_interval CHECK (((((document -> 'detail'::text) ->> 'institution_key'::text) IS NULL) OR (((document ->> 'effective_from'::text) IS NULL) AND ((document ->> 'effective_to'::text) IS NULL)))),
    CONSTRAINT research_evidence_institution_agrees CHECK ((NOT (((document -> 'detail'::text) ->> 'institution_key'::text) IS DISTINCT FROM institution_key))),
    CONSTRAINT research_evidence_instrument_names_its_holders CHECK (((((document -> 'detail'::text) ->> 'subtype'::text) <> ALL (ARRAY['owned_residential_property'::text, 'owned_nonresidential_property'::text])) OR (((document -> 'detail'::text) ->> 'tie_basis'::text) <> 'public_instrument'::text) OR (jsonb_array_length(COALESCE(((document -> 'detail'::text) -> 'ownership_named_holders'::text), '[]'::jsonb)) > 0))),
    CONSTRAINT research_evidence_no_self_reference CHECK (((record_id <> COALESCE(qualifies_record_id, ''::text)) AND (record_id <> COALESCE(supersedes_record_id, ''::text)))),
    CONSTRAINT research_evidence_profile_attachment CHECK (((person_id IS NULL) OR (subject_attribution = 'primary_person'::text))),
    CONSTRAINT research_evidence_qualifier_asserts_no_bridge CHECK (((record_kind <> 'qualifier'::text) OR (NOT personal_bridge_supported))),
    CONSTRAINT research_evidence_qualifier_bound CHECK (((record_kind = 'qualifier'::text) = (qualifies_record_id IS NOT NULL))),
    CONSTRAINT research_evidence_record_amount_kind_check CHECK (((amount_kind IS NULL) OR (amount_kind = ANY (ARRAY['personal'::text, 'household'::text, 'firm'::text, 'fund'::text, 'foundation'::text, 'property'::text, 'transaction'::text])))),
    CONSTRAINT research_evidence_record_document_check CHECK ((jsonb_typeof(document) = 'object'::text)),
    CONSTRAINT research_evidence_record_institution_key_check CHECK (((institution_key IS NULL) OR (btrim(institution_key) <> ''::text))),
    CONSTRAINT research_evidence_record_record_id_check CHECK ((record_id ~ '^evidence-[0-9a-f]{64}$'::text)),
    CONSTRAINT research_evidence_record_record_kind_check CHECK ((record_kind = ANY (ARRAY['assertion'::text, 'qualifier'::text, 'correction'::text]))),
    CONSTRAINT research_evidence_record_record_subtype_check CHECK (((record_subtype IS NULL) OR (btrim(record_subtype) <> ''::text))),
    CONSTRAINT research_evidence_record_region_key_check CHECK (((region_key IS NULL) OR (btrim(region_key) <> ''::text))),
    CONSTRAINT research_evidence_record_resolution_state_check CHECK ((resolution_state = ANY (ARRAY['unresolved'::text, 'resolved_by_time'::text, 'corrected'::text, 'superseded'::text, 'human_dispositioned'::text]))),
    CONSTRAINT research_evidence_record_scoring_eligibility_check CHECK ((scoring_eligibility = ANY (ARRAY['non_scoring'::text, 'requires_human_resolution'::text]))),
    CONSTRAINT research_evidence_record_subject_attribution_check CHECK ((subject_attribution = ANY (ARRAY['primary_person'::text, 'spouse'::text, 'parent'::text, 'adult_child'::text, 'household'::text, 'firm'::text, 'fund'::text, 'foundation'::text, 'other'::text]))),
    CONSTRAINT research_evidence_record_temporal_status_check CHECK ((temporal_status = ANY (ARRAY['current'::text, 'historical'::text, 'future_announced'::text, 'undated'::text, 'contradicted'::text, 'unknown'::text]))),
    CONSTRAINT research_evidence_region_agrees CHECK ((NOT (((document -> 'detail'::text) ->> 'region_key'::text) IS DISTINCT FROM region_key)))
);


--
-- Name: research_evidence_record_record_seq_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.research_evidence_record_record_seq_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: research_evidence_record_record_seq_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.research_evidence_record_record_seq_seq OWNED BY public.research_evidence_record.record_seq;


--
-- Name: research_identity_subject; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.research_identity_subject (
    confirmation_seq bigint NOT NULL,
    person_id text NOT NULL,
    subject text NOT NULL,
    confirmed_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT research_identity_subject_subject_check CHECK ((length(subject) > 0))
);


--
-- Name: research_identity_subject_confirmation_seq_seq; Type: SEQUENCE; Schema: public; Owner: -
--

ALTER TABLE public.research_identity_subject ALTER COLUMN confirmation_seq ADD GENERATED ALWAYS AS IDENTITY (
    SEQUENCE NAME public.research_identity_subject_confirmation_seq_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);


--
-- Name: research_run; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.research_run (
    run_id text NOT NULL,
    household_id text,
    call_site public.call_site NOT NULL,
    prompt_version text NOT NULL,
    model text,
    gateway text,
    search_engine text,
    identity_status public.identity_status,
    identity_anchors_used jsonb DEFAULT '[]'::jsonb NOT NULL,
    ambiguous_candidates jsonb DEFAULT '[]'::jsonb NOT NULL,
    footprint_verdict public.footprint_verdict,
    outcome public.run_outcome NOT NULL,
    searches_used integer DEFAULT 0 NOT NULL,
    tokens_in integer DEFAULT 0 NOT NULL,
    tokens_out integer DEFAULT 0 NOT NULL,
    cost numeric(12,4) DEFAULT 0 NOT NULL,
    claims_returned integer DEFAULT 0 NOT NULL,
    claims_mapped integer DEFAULT 0 NOT NULL,
    review_state public.review_state DEFAULT 'pending'::public.review_state NOT NULL,
    review_reasons jsonb DEFAULT '[]'::jsonb NOT NULL,
    run_kind public.run_kind DEFAULT 'single'::public.run_kind NOT NULL,
    parent_run_id text,
    narrative text DEFAULT ''::text NOT NULL,
    unknowns jsonb DEFAULT '[]'::jsonb NOT NULL,
    contradictions jsonb DEFAULT '[]'::jsonb NOT NULL,
    sources_checked_but_empty jsonb DEFAULT '[]'::jsonb NOT NULL,
    refusal_reason text,
    started_at timestamp with time zone,
    completed_at timestamp with time zone,
    cache_key text NOT NULL,
    source_leads jsonb DEFAULT '[]'::jsonb NOT NULL,
    deed_id text,
    evaluation_run_id text,
    exhaustion_cause text,
    truncation_axis text,
    truncation_mode text,
    profile_id text,
    person_id text,
    CONSTRAINT research_run_ambiguity_shape CHECK (((identity_status = 'AMBIGUOUS'::public.identity_status) = (jsonb_array_length(ambiguous_candidates) > 0))),
    CONSTRAINT research_run_exhaustion_cause_shape CHECK (((exhaustion_cause IS NULL) OR ((outcome = 'exhausted'::public.run_outcome) AND (exhaustion_cause = ANY (ARRAY['refused'::text, 'unavailable'::text, 'mixed'::text]))))),
    CONSTRAINT research_run_profile_pair CHECK (((profile_id IS NULL) = (person_id IS NULL))),
    CONSTRAINT research_run_subject_shape CHECK ((((call_site = 'R3'::public.call_site) AND (deed_id IS NOT NULL) AND (household_id IS NULL) AND (identity_status IS NULL) AND (jsonb_array_length(identity_anchors_used) = 0) AND (jsonb_array_length(ambiguous_candidates) = 0) AND (footprint_verdict IS NULL) AND (jsonb_array_length(source_leads) = 0) AND (claims_returned = 0) AND (claims_mapped = 0)) OR ((call_site <> 'R3'::public.call_site) AND (deed_id IS NULL) AND (household_id IS NOT NULL) AND (identity_status IS NOT NULL)))),
    CONSTRAINT research_run_truncation_axis_check CHECK (((truncation_axis IS NULL) OR (truncation_axis = ANY (ARRAY['search'::text, 'token'::text])))),
    CONSTRAINT research_run_truncation_mode_check CHECK (((truncation_mode IS NULL) OR (truncation_mode = ANY (ARRAY['truncated_at_bound'::text, 'overran_bound'::text])))),
    CONSTRAINT research_run_truncation_pair_check CHECK (((truncation_axis IS NULL) = (truncation_mode IS NULL)))
);


--
-- Name: retention_run; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.retention_run (
    retention_run_id bigint NOT NULL,
    dry_run boolean NOT NULL,
    raw_hits integer DEFAULT 0 NOT NULL,
    dnt_hits integer DEFAULT 0 NOT NULL,
    vault_references integer DEFAULT 0 NOT NULL,
    vault_files integer DEFAULT 0 NOT NULL,
    vault_unreferenced_files integer DEFAULT 0 NOT NULL,
    failed boolean DEFAULT false NOT NULL,
    completed_at timestamp with time zone DEFAULT now() NOT NULL,
    detail text DEFAULT ''::text NOT NULL
);


--
-- Name: retention_run_retention_run_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.retention_run_retention_run_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: retention_run_retention_run_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.retention_run_retention_run_id_seq OWNED BY public.retention_run.retention_run_id;


--
-- Name: run_state; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.run_state (
    run_id text NOT NULL,
    record_id text NOT NULL,
    stage text NOT NULL,
    status public.stage_status NOT NULL,
    cost numeric(12,4) DEFAULT 0 NOT NULL,
    completed_at timestamp with time zone,
    attempt_seq bigint NOT NULL
);


--
-- Name: run_state_attempt_seq_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.run_state_attempt_seq_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: run_state_attempt_seq_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.run_state_attempt_seq_seq OWNED BY public.run_state.attempt_seq;


--
-- Name: score; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.score (
    score_seq bigint NOT NULL,
    household_id text NOT NULL,
    run_id text,
    fit double precision NOT NULL,
    evidence_strength double precision NOT NULL,
    completeness double precision NOT NULL,
    quadrant public.quadrant NOT NULL,
    tier public.tier NOT NULL,
    capacity_norm double precision DEFAULT 0 NOT NULL,
    lookalike_norm double precision DEFAULT 0 NOT NULL,
    social_boost double precision DEFAULT 0 NOT NULL,
    families_evidenced integer DEFAULT 0 NOT NULL,
    reason_codes jsonb DEFAULT '[]'::jsonb NOT NULL,
    referral_route text,
    surfaced_by text,
    model_version text NOT NULL,
    include_research boolean DEFAULT true NOT NULL,
    exploration_eligible boolean DEFAULT false NOT NULL,
    territorial_ceiling_applied boolean DEFAULT false NOT NULL,
    computed_at timestamp with time zone DEFAULT now() NOT NULL,
    evaluation_run_id text
);


--
-- Name: score_score_seq_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.score_score_seq_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: score_score_seq_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.score_score_seq_seq OWNED BY public.score.score_seq;


--
-- Name: shadow_comparison; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.shadow_comparison (
    candidate_ref text NOT NULL,
    cohort_ref text NOT NULL,
    household_ref text NOT NULL,
    delta double precision NOT NULL,
    rank_churn integer NOT NULL,
    tier_migrated boolean NOT NULL,
    row_json jsonb NOT NULL,
    CONSTRAINT shadow_comparison_check CHECK (((row_json ->> 'candidate_ref'::text) = candidate_ref)),
    CONSTRAINT shadow_comparison_check1 CHECK (((row_json ->> 'cohort_ref'::text) = cohort_ref)),
    CONSTRAINT shadow_comparison_check2 CHECK (((row_json ->> 'household_ref'::text) = household_ref)),
    CONSTRAINT shadow_comparison_check3 CHECK ((((row_json ->> 'rank_churn'::text))::integer = rank_churn)),
    CONSTRAINT shadow_comparison_check4 CHECK ((((row_json ->> 'tier_migrated'::text))::boolean = tier_migrated)),
    CONSTRAINT shadow_comparison_cohort_ref_check CHECK (public.source_text_nonblank(cohort_ref)),
    CONSTRAINT shadow_comparison_household_ref_check CHECK (public.source_text_nonblank(household_ref)),
    CONSTRAINT shadow_comparison_rank_churn_check CHECK ((rank_churn >= 0)),
    CONSTRAINT shadow_comparison_row_json_check CHECK ((jsonb_typeof(row_json) = 'object'::text))
);


--
-- Name: slot; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.slot (
    household_id text NOT NULL,
    slot_name text NOT NULL,
    family public.signal_family NOT NULL,
    state public.slot_state DEFAULT 'UNKNOWN'::public.slot_state NOT NULL,
    fact_ref text,
    applicable boolean DEFAULT true NOT NULL,
    value_weight double precision DEFAULT 1.0 NOT NULL,
    cost numeric(12,4),
    as_of timestamp with time zone,
    resolved_by public.resolved_by,
    research_contributed boolean DEFAULT false NOT NULL,
    person_id text NOT NULL,
    CONSTRAINT slot_research_never_absent CHECK ((NOT ((resolved_by = 'research'::public.resolved_by) AND (state = 'ABSENT'::public.slot_state))))
);


--
-- Name: smtp_drill_attempt; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.smtp_drill_attempt (
    drill_id text NOT NULL,
    request_key_sha256 character(64) NOT NULL,
    request_fingerprint character(64) NOT NULL,
    operator text NOT NULL,
    recipient text NOT NULL,
    payload_sha256 character(64) NOT NULL,
    attempted_at timestamp with time zone NOT NULL,
    send_claim_sha256 character(64) NOT NULL,
    send_lease_expires_at timestamp with time zone NOT NULL,
    is_test boolean DEFAULT true NOT NULL,
    CONSTRAINT smtp_drill_attempt_check CHECK ((send_lease_expires_at > attempted_at)),
    CONSTRAINT smtp_drill_attempt_check1 CHECK (((request_fingerprint)::text = (md5((((((((request_key_sha256)::text || ''::text) || operator) || ''::text) || recipient) || ''::text) || (payload_sha256)::text)) || md5(((((((('phase8.8'::text || (request_key_sha256)::text) || ''::text) || operator) || ''::text) || recipient) || ''::text) || (payload_sha256)::text))))),
    CONSTRAINT smtp_drill_attempt_drill_id_check CHECK (public.phase88_nonblank(drill_id)),
    CONSTRAINT smtp_drill_attempt_is_test_check CHECK (is_test),
    CONSTRAINT smtp_drill_attempt_operator_check CHECK (public.phase88_nonblank(operator)),
    CONSTRAINT smtp_drill_attempt_payload_sha256_check CHECK ((payload_sha256 ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT smtp_drill_attempt_recipient_check CHECK (public.phase88_nonblank(recipient)),
    CONSTRAINT smtp_drill_attempt_request_fingerprint_check CHECK ((request_fingerprint ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT smtp_drill_attempt_request_key_sha256_check CHECK ((request_key_sha256 ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT smtp_drill_attempt_send_claim_sha256_check CHECK ((send_claim_sha256 ~ '^[0-9a-f]{64}$'::text))
);


--
-- Name: smtp_drill_result; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.smtp_drill_result (
    result_id text NOT NULL,
    drill_id text NOT NULL,
    status text NOT NULL,
    completed_at timestamp with time zone NOT NULL,
    transport_message_id text,
    failure_type text DEFAULT ''::text NOT NULL,
    completed_by text NOT NULL,
    evidence_ref text NOT NULL,
    evidence_checksum character(64) NOT NULL,
    completion_kind text NOT NULL,
    attended_takeover boolean DEFAULT false NOT NULL,
    CONSTRAINT smtp_drill_result_check CHECK ((((status = 'accepted'::text) AND (transport_message_id IS NOT NULL) AND public.phase88_nonblank(transport_message_id) AND (failure_type = ''::text)) OR ((status = 'rejected'::text) AND (transport_message_id IS NULL) AND public.phase88_nonblank(failure_type)))),
    CONSTRAINT smtp_drill_result_check1 CHECK (((completion_kind <> 'sender'::text) OR (NOT attended_takeover))),
    CONSTRAINT smtp_drill_result_completed_by_check CHECK (public.phase88_nonblank(completed_by)),
    CONSTRAINT smtp_drill_result_completion_kind_check CHECK ((completion_kind = ANY (ARRAY['sender'::text, 'reconciliation'::text]))),
    CONSTRAINT smtp_drill_result_evidence_checksum_check CHECK ((evidence_checksum ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT smtp_drill_result_evidence_ref_check CHECK (public.phase88_nonblank(evidence_ref)),
    CONSTRAINT smtp_drill_result_result_id_check CHECK (public.phase88_nonblank(result_id)),
    CONSTRAINT smtp_drill_result_status_check CHECK ((status = ANY (ARRAY['accepted'::text, 'rejected'::text])))
);


--
-- Name: source_chassis_installation; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.source_chassis_installation (
    schema_name name NOT NULL,
    marker text NOT NULL,
    CONSTRAINT source_chassis_installation_marker_check CHECK ((marker = 'MIP_MANAGED_SCHEMA:phase82:v1'::text))
);


--
-- Name: source_checkpoint; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.source_checkpoint (
    replay_id text NOT NULL,
    source_id text NOT NULL,
    evidence_scope public.evidence_scope NOT NULL,
    generation bigint NOT NULL,
    watermark text NOT NULL,
    effective_cutoff timestamp with time zone NOT NULL,
    overlap_start timestamp with time zone NOT NULL,
    artifact_checksum text NOT NULL,
    schema_fingerprint text NOT NULL,
    advanced_at timestamp with time zone NOT NULL,
    CONSTRAINT source_checkpoint_artifact_checksum_check CHECK ((artifact_checksum ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT source_checkpoint_check CHECK ((overlap_start <= effective_cutoff)),
    CONSTRAINT source_checkpoint_generation_check CHECK ((generation >= 1)),
    CONSTRAINT source_checkpoint_schema_fingerprint_check CHECK ((schema_fingerprint ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT source_checkpoint_source_id_check CHECK (public.source_text_nonblank(source_id)),
    CONSTRAINT source_checkpoint_watermark_check CHECK (public.source_text_nonblank(watermark))
);


--
-- Name: source_mapping_approval; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.source_mapping_approval (
    approval_id text NOT NULL,
    mapping_id text NOT NULL,
    expected_proposal_checksum text NOT NULL,
    actor text NOT NULL,
    decision_ref text NOT NULL,
    approved_at timestamp with time zone NOT NULL,
    CONSTRAINT source_mapping_approval_actor_check CHECK (public.source_text_nonblank(actor)),
    CONSTRAINT source_mapping_approval_approval_id_check CHECK (public.source_text_nonblank(approval_id)),
    CONSTRAINT source_mapping_approval_decision_ref_check CHECK (public.source_text_nonblank(decision_ref)),
    CONSTRAINT source_mapping_approval_expected_proposal_checksum_check CHECK ((expected_proposal_checksum ~ '^[0-9a-f]{64}$'::text))
);


--
-- Name: source_mapping_proposal; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.source_mapping_proposal (
    mapping_id text NOT NULL,
    source_id text NOT NULL,
    evidence_scope public.evidence_scope NOT NULL,
    version text NOT NULL,
    schema_fingerprint text NOT NULL,
    parser_version text NOT NULL,
    profile_checksum text NOT NULL,
    proposal_checksum text NOT NULL,
    proposal_json jsonb NOT NULL,
    proposed_at timestamp with time zone NOT NULL,
    CONSTRAINT source_mapping_proposal_check CHECK (((proposal_json ->> 'mapping_id'::text) = mapping_id)),
    CONSTRAINT source_mapping_proposal_check1 CHECK (((proposal_json ->> 'source_id'::text) = source_id)),
    CONSTRAINT source_mapping_proposal_check2 CHECK (((proposal_json ->> 'evidence_scope'::text) = (evidence_scope)::text)),
    CONSTRAINT source_mapping_proposal_check3 CHECK (((proposal_json ->> 'version'::text) = version)),
    CONSTRAINT source_mapping_proposal_check4 CHECK (((proposal_json ->> 'schema_fingerprint'::text) = schema_fingerprint)),
    CONSTRAINT source_mapping_proposal_check5 CHECK (((proposal_json ->> 'parser_version'::text) = parser_version)),
    CONSTRAINT source_mapping_proposal_check6 CHECK (((proposal_json ->> 'profile_checksum'::text) = profile_checksum)),
    CONSTRAINT source_mapping_proposal_check7 CHECK (((proposal_json ->> 'proposal_checksum'::text) = proposal_checksum)),
    CONSTRAINT source_mapping_proposal_check8 CHECK ((((proposal_json ->> 'proposed_at'::text))::timestamp with time zone = proposed_at)),
    CONSTRAINT source_mapping_proposal_check9 CHECK ((proposal_checksum = public.source_mapping_semantic_checksum(proposal_json))),
    CONSTRAINT source_mapping_proposal_mapping_id_check CHECK (public.source_text_nonblank(mapping_id)),
    CONSTRAINT source_mapping_proposal_parser_version_check CHECK (public.source_text_nonblank(parser_version)),
    CONSTRAINT source_mapping_proposal_profile_checksum_check CHECK ((profile_checksum ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT source_mapping_proposal_proposal_checksum_check CHECK ((proposal_checksum ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT source_mapping_proposal_proposal_json_check CHECK ((jsonb_typeof(proposal_json) = 'object'::text)),
    CONSTRAINT source_mapping_proposal_proposal_json_check1 CHECK (public.source_mapping_document_valid(proposal_json)),
    CONSTRAINT source_mapping_proposal_schema_fingerprint_check CHECK ((schema_fingerprint ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT source_mapping_proposal_source_id_check CHECK (public.source_text_nonblank(source_id)),
    CONSTRAINT source_mapping_proposal_version_check CHECK (public.source_text_nonblank(version))
);


--
-- Name: source_observation; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.source_observation (
    observation_id text NOT NULL,
    replay_id text NOT NULL,
    source_id text NOT NULL,
    source_record_id text NOT NULL,
    artifact_checksum text NOT NULL,
    row_ordinal bigint NOT NULL,
    mapping_version text NOT NULL,
    evidence_scope public.evidence_scope NOT NULL,
    canonical_fields jsonb NOT NULL,
    observed_at timestamp with time zone,
    CONSTRAINT source_observation_artifact_checksum_check CHECK ((artifact_checksum ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT source_observation_canonical_fields_check CHECK ((jsonb_typeof(canonical_fields) = 'object'::text)),
    CONSTRAINT source_observation_check CHECK ((observation_id = public.source_observation_identity(source_id, evidence_scope, source_record_id, mapping_version, canonical_fields, observed_at))),
    CONSTRAINT source_observation_mapping_version_check CHECK (public.source_text_nonblank(mapping_version)),
    CONSTRAINT source_observation_observation_id_check CHECK (public.source_text_nonblank(observation_id)),
    CONSTRAINT source_observation_row_ordinal_check CHECK ((row_ordinal >= 0)),
    CONSTRAINT source_observation_source_id_check CHECK (public.source_text_nonblank(source_id)),
    CONSTRAINT source_observation_source_record_id_check CHECK (public.source_text_nonblank(source_record_id))
);


--
-- Name: source_observation_occurrence; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.source_observation_occurrence (
    replay_id text NOT NULL,
    row_ordinal bigint NOT NULL,
    observation_id text NOT NULL,
    source_id text NOT NULL,
    artifact_checksum text NOT NULL,
    mapping_version text NOT NULL,
    evidence_scope public.evidence_scope NOT NULL,
    CONSTRAINT source_observation_occurrence_artifact_checksum_check CHECK ((artifact_checksum ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT source_observation_occurrence_row_ordinal_check CHECK ((row_ordinal >= 0))
);


--
-- Name: source_profile; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.source_profile (
    artifact_checksum text NOT NULL,
    parser_version text NOT NULL,
    profile_checksum text NOT NULL,
    schema_fingerprint text NOT NULL,
    row_count bigint NOT NULL,
    duplicate_row_rate double precision,
    duplicate_row_rate_lower_bound double precision DEFAULT 0 NOT NULL,
    duplicate_row_rate_upper_bound double precision DEFAULT 0 NOT NULL,
    profile_json jsonb NOT NULL,
    CONSTRAINT source_profile_artifact_checksum_check CHECK ((artifact_checksum ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT source_profile_check CHECK (((profile_json ->> 'artifact_checksum'::text) = artifact_checksum)),
    CONSTRAINT source_profile_check1 CHECK (((profile_json ->> 'parser_version'::text) = parser_version)),
    CONSTRAINT source_profile_check2 CHECK (((profile_json ->> 'schema_fingerprint'::text) = schema_fingerprint)),
    CONSTRAINT source_profile_check3 CHECK ((((profile_json ->> 'row_count'::text))::bigint = row_count)),
    CONSTRAINT source_profile_check4 CHECK ((NOT (((profile_json ->> 'duplicate_row_rate'::text))::double precision IS DISTINCT FROM duplicate_row_rate))),
    CONSTRAINT source_profile_check5 CHECK ((((profile_json ->> 'duplicate_row_rate_lower_bound'::text))::double precision = duplicate_row_rate_lower_bound)),
    CONSTRAINT source_profile_check6 CHECK ((((profile_json ->> 'duplicate_row_rate_upper_bound'::text))::double precision = duplicate_row_rate_upper_bound)),
    CONSTRAINT source_profile_check7 CHECK ((duplicate_row_rate_lower_bound <= duplicate_row_rate_upper_bound)),
    CONSTRAINT source_profile_check8 CHECK (((duplicate_row_rate IS NULL) OR ((duplicate_row_rate = duplicate_row_rate_lower_bound) AND (duplicate_row_rate = duplicate_row_rate_upper_bound)))),
    CONSTRAINT source_profile_check9 CHECK ((profile_checksum = public.source_profile_semantic_checksum(profile_json))),
    CONSTRAINT source_profile_duplicate_row_rate_check CHECK (((duplicate_row_rate >= (0)::double precision) AND (duplicate_row_rate <= (1)::double precision))),
    CONSTRAINT source_profile_duplicate_row_rate_lower_bound_check CHECK (((duplicate_row_rate_lower_bound >= (0)::double precision) AND (duplicate_row_rate_lower_bound <= (1)::double precision))),
    CONSTRAINT source_profile_duplicate_row_rate_upper_bound_check CHECK (((duplicate_row_rate_upper_bound >= (0)::double precision) AND (duplicate_row_rate_upper_bound <= (1)::double precision))),
    CONSTRAINT source_profile_parser_version_check CHECK (public.source_text_nonblank(parser_version)),
    CONSTRAINT source_profile_profile_checksum_check CHECK ((profile_checksum ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT source_profile_profile_json_check CHECK ((jsonb_typeof(profile_json) = 'object'::text)),
    CONSTRAINT source_profile_profile_json_check1 CHECK (public.source_profile_document_valid(profile_json)),
    CONSTRAINT source_profile_row_count_check CHECK ((row_count >= 0)),
    CONSTRAINT source_profile_schema_fingerprint_check CHECK ((schema_fingerprint ~ '^[0-9a-f]{64}$'::text))
);


--
-- Name: source_quarantine; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.source_quarantine (
    replay_id text NOT NULL,
    source_id text NOT NULL,
    artifact_checksum text NOT NULL,
    mapping_version text NOT NULL,
    evidence_scope public.evidence_scope NOT NULL,
    row_ordinal bigint NOT NULL,
    reason public.source_quarantine_reason NOT NULL,
    source_record_token text,
    CONSTRAINT source_quarantine_artifact_checksum_check CHECK ((artifact_checksum ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT source_quarantine_row_ordinal_check CHECK ((row_ordinal >= 0)),
    CONSTRAINT source_quarantine_source_record_token_check CHECK (((source_record_token IS NULL) OR (source_record_token ~ '^[0-9a-f]{16}$'::text)))
);


--
-- Name: source_record; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.source_record (
    source_kind public.identity_source_kind NOT NULL,
    upstream_id text NOT NULL,
    person_id text NOT NULL,
    observed_at timestamp with time zone NOT NULL,
    payload_fingerprint text NOT NULL,
    recorded_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT source_record_payload_fingerprint_check CHECK ((payload_fingerprint ~ '^[0-9a-f]{64}$'::text))
);


--
-- Name: source_record_assignment; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.source_record_assignment (
    assignment_seq bigint NOT NULL,
    source_kind public.identity_source_kind NOT NULL,
    upstream_id text NOT NULL,
    person_id text NOT NULL,
    operation text NOT NULL,
    reason text NOT NULL,
    operator text NOT NULL,
    assigned_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT source_record_assignment_operation_check CHECK ((operation = ANY (ARRAY['merge'::text, 'split'::text]))),
    CONSTRAINT source_record_assignment_operator_check CHECK ((length(operator) > 0)),
    CONSTRAINT source_record_assignment_reason_check CHECK ((length(reason) > 0))
);


--
-- Name: source_record_assignment_assignment_seq_seq; Type: SEQUENCE; Schema: public; Owner: -
--

ALTER TABLE public.source_record_assignment ALTER COLUMN assignment_seq ADD GENERATED ALWAYS AS IDENTITY (
    SEQUENCE NAME public.source_record_assignment_assignment_seq_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);


--
-- Name: source_replay; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.source_replay (
    replay_id text NOT NULL,
    replay_fingerprint text NOT NULL,
    source_id text NOT NULL,
    mapping_id text NOT NULL,
    approved_proposal_checksum text NOT NULL,
    artifact_checksum text NOT NULL,
    parser_version text NOT NULL,
    mapping_version text NOT NULL,
    effective_cutoff timestamp with time zone NOT NULL,
    evidence_scope public.evidence_scope NOT NULL,
    state public.source_replay_state NOT NULL,
    received_count bigint NOT NULL,
    parsed_count bigint NOT NULL,
    quarantined_count bigint NOT NULL,
    canonicalized_count bigint NOT NULL,
    deduplicated_count bigint NOT NULL,
    schema_fingerprint text,
    started_at timestamp with time zone NOT NULL,
    completed_at timestamp with time zone,
    lease_expires_at timestamp with time zone,
    attempt bigint DEFAULT 1 NOT NULL,
    claim_token_hash text NOT NULL,
    replay_json jsonb NOT NULL,
    CONSTRAINT source_replay_approved_proposal_checksum_check CHECK ((approved_proposal_checksum ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT source_replay_artifact_checksum_check CHECK ((artifact_checksum ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT source_replay_attempt_check CHECK ((attempt >= 1)),
    CONSTRAINT source_replay_canonicalized_count_check CHECK ((canonicalized_count >= 0)),
    CONSTRAINT source_replay_check CHECK ((((state = 'complete'::public.source_replay_state) AND (completed_at IS NOT NULL)) OR ((state <> 'complete'::public.source_replay_state) AND (completed_at IS NULL)))),
    CONSTRAINT source_replay_check1 CHECK ((parsed_count <= received_count)),
    CONSTRAINT source_replay_check10 CHECK ((((replay_json ->> 'canonicalized_count'::text))::bigint = canonicalized_count)),
    CONSTRAINT source_replay_check11 CHECK ((((replay_json ->> 'deduplicated_count'::text))::bigint = deduplicated_count)),
    CONSTRAINT source_replay_check12 CHECK (((replay_json ->> 'state'::text) = (state)::text)),
    CONSTRAINT source_replay_check13 CHECK ((NOT ((replay_json ->> 'schema_fingerprint'::text) IS DISTINCT FROM schema_fingerprint))),
    CONSTRAINT source_replay_check14 CHECK ((((replay_json ->> 'started_at'::text))::timestamp with time zone = started_at)),
    CONSTRAINT source_replay_check15 CHECK ((NOT (((replay_json ->> 'completed_at'::text))::timestamp with time zone IS DISTINCT FROM completed_at))),
    CONSTRAINT source_replay_check16 CHECK ((NOT (((replay_json ->> 'lease_expires_at'::text))::timestamp with time zone IS DISTINCT FROM lease_expires_at))),
    CONSTRAINT source_replay_check17 CHECK ((((replay_json ->> 'attempt'::text))::bigint = attempt)),
    CONSTRAINT source_replay_check18 CHECK ((((replay_json -> 'key'::text) ->> 'source_id'::text) = source_id)),
    CONSTRAINT source_replay_check19 CHECK ((((replay_json -> 'key'::text) ->> 'mapping_id'::text) = mapping_id)),
    CONSTRAINT source_replay_check2 CHECK (((quarantined_count + canonicalized_count) <= parsed_count)),
    CONSTRAINT source_replay_check20 CHECK ((((replay_json -> 'key'::text) ->> 'approved_proposal_checksum'::text) = approved_proposal_checksum)),
    CONSTRAINT source_replay_check21 CHECK ((((replay_json -> 'key'::text) ->> 'artifact_checksum'::text) = artifact_checksum)),
    CONSTRAINT source_replay_check22 CHECK ((((replay_json -> 'key'::text) ->> 'mapping_version'::text) = mapping_version)),
    CONSTRAINT source_replay_check23 CHECK ((((replay_json -> 'key'::text) ->> 'parser_version'::text) = parser_version)),
    CONSTRAINT source_replay_check24 CHECK ((((replay_json -> 'key'::text) ->> 'evidence_scope'::text) = (evidence_scope)::text)),
    CONSTRAINT source_replay_check25 CHECK (((((replay_json -> 'key'::text) ->> 'effective_cutoff'::text))::timestamp with time zone = effective_cutoff)),
    CONSTRAINT source_replay_check3 CHECK ((replay_fingerprint = public.source_replay_fingerprint(source_id, mapping_id, approved_proposal_checksum, artifact_checksum, parser_version, mapping_version, effective_cutoff, evidence_scope))),
    CONSTRAINT source_replay_check4 CHECK (((replay_json ->> 'replay_id'::text) = replay_id)),
    CONSTRAINT source_replay_check5 CHECK (((replay_json ->> 'mapping_id'::text) = mapping_id)),
    CONSTRAINT source_replay_check6 CHECK (((replay_json ->> 'source_id'::text) = source_id)),
    CONSTRAINT source_replay_check7 CHECK ((((replay_json ->> 'received_count'::text))::bigint = received_count)),
    CONSTRAINT source_replay_check8 CHECK ((((replay_json ->> 'parsed_count'::text))::bigint = parsed_count)),
    CONSTRAINT source_replay_check9 CHECK ((((replay_json ->> 'quarantined_count'::text))::bigint = quarantined_count)),
    CONSTRAINT source_replay_claim_token_hash_check CHECK ((claim_token_hash ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT source_replay_deduplicated_count_check CHECK ((deduplicated_count >= 0)),
    CONSTRAINT source_replay_mapping_version_check CHECK (public.source_text_nonblank(mapping_version)),
    CONSTRAINT source_replay_parsed_count_check CHECK ((parsed_count >= 0)),
    CONSTRAINT source_replay_parser_version_check CHECK (public.source_text_nonblank(parser_version)),
    CONSTRAINT source_replay_quarantined_count_check CHECK ((quarantined_count >= 0)),
    CONSTRAINT source_replay_received_count_check CHECK ((received_count >= 0)),
    CONSTRAINT source_replay_replay_fingerprint_check CHECK ((replay_fingerprint ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT source_replay_replay_id_check CHECK (public.source_text_nonblank(replay_id)),
    CONSTRAINT source_replay_replay_json_check CHECK ((jsonb_typeof(replay_json) = 'object'::text)),
    CONSTRAINT source_replay_replay_json_check1 CHECK (public.source_replay_document_valid(replay_json)),
    CONSTRAINT source_replay_schema_fingerprint_check CHECK (((schema_fingerprint IS NULL) OR (schema_fingerprint ~ '^[0-9a-f]{64}$'::text))),
    CONSTRAINT source_replay_source_id_check CHECK (public.source_text_nonblank(source_id))
);


--
-- Name: suppression; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.suppression (
    person_key text NOT NULL,
    basis public.suppression_basis NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL
);


--
-- Name: territorial_deed; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.territorial_deed (
    deed_id text NOT NULL,
    source_id text NOT NULL,
    instrument_ref text NOT NULL,
    grantee_name text NOT NULL,
    grantee_kind text NOT NULL,
    household_id text,
    person_id text,
    fact_ref text,
    consideration_band text NOT NULL,
    municipality text NOT NULL,
    recorded_on date,
    parcel_ref text,
    property_address_hash text,
    tax_mailing_address_hash text,
    vault_path text NOT NULL,
    ingested_at timestamp with time zone NOT NULL,
    vault_deleted_at timestamp with time zone,
    vault_deletion_reason text,
    CONSTRAINT territorial_deed_binding_shape CHECK ((((grantee_kind = 'person'::text) AND (household_id IS NOT NULL) AND (person_id IS NOT NULL) AND (fact_ref IS NOT NULL)) OR ((grantee_kind = 'entity'::text) AND (household_id IS NULL) AND (person_id IS NULL) AND (fact_ref IS NULL)))),
    CONSTRAINT territorial_deed_grantee_kind_check CHECK ((grantee_kind = ANY (ARRAY['person'::text, 'entity'::text]))),
    CONSTRAINT territorial_deed_vault_tombstone_shape CHECK ((((vault_deleted_at IS NULL) AND (vault_deletion_reason IS NULL) AND (vault_path !~~ 'deleted://%'::text)) OR ((vault_deleted_at IS NOT NULL) AND (vault_deletion_reason = 'retention_1y'::text) AND (vault_path ~~ 'deleted://retention/territorial_deed/%'::text))))
);


--
-- Name: training_batch; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.training_batch (
    batch_id text NOT NULL,
    spec_ref text NOT NULL,
    sample_size integer NOT NULL,
    content_checksum text NOT NULL,
    batch_json jsonb NOT NULL,
    CONSTRAINT training_batch_batch_id_check CHECK (public.source_text_nonblank(batch_id)),
    CONSTRAINT training_batch_batch_json_check CHECK ((jsonb_typeof(batch_json) = 'object'::text)),
    CONSTRAINT training_batch_batch_json_check1 CHECK ((jsonb_array_length((batch_json -> 'guards'::text)) = 6)),
    CONSTRAINT training_batch_batch_json_check2 CHECK ((public.learning_failed_guard_count((batch_json -> 'guards'::text)) = 0)),
    CONSTRAINT training_batch_check CHECK (((batch_json ->> 'batch_id'::text) = batch_id)),
    CONSTRAINT training_batch_check1 CHECK (((batch_json ->> 'spec_ref'::text) = spec_ref)),
    CONSTRAINT training_batch_check2 CHECK (((batch_json ->> 'content_checksum'::text) = content_checksum)),
    CONSTRAINT training_batch_check3 CHECK ((sample_size = jsonb_array_length((batch_json -> 'examples'::text)))),
    CONSTRAINT training_batch_check4 CHECK ((content_checksum = public.learning_checksum(((batch_json - 'batch_id'::text) - 'content_checksum'::text)))),
    CONSTRAINT training_batch_check5 CHECK ((batch_id = ('training-batch-'::text || content_checksum))),
    CONSTRAINT training_batch_content_checksum_check CHECK ((content_checksum ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT training_batch_sample_size_check CHECK ((sample_size >= 0))
);


--
-- Name: training_lease; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.training_lease (
    spec_ref text NOT NULL,
    claim_token text NOT NULL,
    owner text NOT NULL,
    claimed_at timestamp with time zone NOT NULL,
    expires_at timestamp with time zone NOT NULL,
    attempt integer NOT NULL,
    CONSTRAINT training_lease_attempt_check CHECK ((attempt >= 1)),
    CONSTRAINT training_lease_check CHECK ((expires_at > claimed_at)),
    CONSTRAINT training_lease_claim_token_check CHECK ((claim_token ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT training_lease_owner_check CHECK (public.source_text_nonblank(owner))
);


--
-- Name: training_refusal; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.training_refusal (
    refusal_id text NOT NULL,
    spec_ref text NOT NULL,
    failed_guard_count integer NOT NULL,
    content_checksum text NOT NULL,
    refusal_json jsonb NOT NULL,
    CONSTRAINT training_refusal_check CHECK (((refusal_json ->> 'refusal_id'::text) = refusal_id)),
    CONSTRAINT training_refusal_check1 CHECK (((refusal_json ->> 'spec_ref'::text) = spec_ref)),
    CONSTRAINT training_refusal_check2 CHECK (((refusal_json ->> 'content_checksum'::text) = content_checksum)),
    CONSTRAINT training_refusal_check3 CHECK ((failed_guard_count = jsonb_array_length((refusal_json -> 'failed_guards'::text)))),
    CONSTRAINT training_refusal_check4 CHECK ((failed_guard_count = public.learning_failed_guard_count((refusal_json -> 'guards'::text)))),
    CONSTRAINT training_refusal_check5 CHECK ((content_checksum = public.learning_checksum(((refusal_json - 'refusal_id'::text) - 'content_checksum'::text)))),
    CONSTRAINT training_refusal_check6 CHECK ((refusal_id = ('training-refusal-'::text || content_checksum))),
    CONSTRAINT training_refusal_content_checksum_check CHECK ((content_checksum ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT training_refusal_failed_guard_count_check CHECK ((failed_guard_count >= 1)),
    CONSTRAINT training_refusal_refusal_id_check CHECK (public.source_text_nonblank(refusal_id)),
    CONSTRAINT training_refusal_refusal_json_check CHECK ((jsonb_typeof(refusal_json) = 'object'::text)),
    CONSTRAINT training_refusal_refusal_json_check1 CHECK ((jsonb_array_length((refusal_json -> 'guards'::text)) = 6))
);


--
-- Name: vault_retention_tombstone; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.vault_retention_tombstone (
    vault_path text NOT NULL,
    deleted_at timestamp with time zone NOT NULL,
    reason text DEFAULT 'retention_1y'::text NOT NULL
);


--
-- Name: audit audit_id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.audit ALTER COLUMN audit_id SET DEFAULT nextval('public.audit_audit_id_seq'::regclass);


--
-- Name: call_log call_seq; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.call_log ALTER COLUMN call_seq SET DEFAULT nextval('public.call_log_call_seq_seq'::regclass);


--
-- Name: candidate_queue queue_seq; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.candidate_queue ALTER COLUMN queue_seq SET DEFAULT nextval('public.candidate_queue_queue_seq_seq'::regclass);


--
-- Name: graph_edge_history history_seq; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.graph_edge_history ALTER COLUMN history_seq SET DEFAULT nextval('public.graph_edge_history_history_seq_seq'::regclass);


--
-- Name: operational_alert_evaluation event_seq; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.operational_alert_evaluation ALTER COLUMN event_seq SET DEFAULT nextval('public.operational_alert_evaluation_event_seq_seq'::regclass);


--
-- Name: operational_drill_receipt event_seq; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.operational_drill_receipt ALTER COLUMN event_seq SET DEFAULT nextval('public.operational_drill_receipt_event_seq_seq'::regclass);


--
-- Name: operational_stage_success event_seq; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.operational_stage_success ALTER COLUMN event_seq SET DEFAULT nextval('public.operational_stage_success_event_seq_seq'::regclass);


--
-- Name: operational_supervision_heartbeat event_seq; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.operational_supervision_heartbeat ALTER COLUMN event_seq SET DEFAULT nextval('public.operational_supervision_heartbeat_event_seq_seq'::regclass);


--
-- Name: outcome_event event_seq; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.outcome_event ALTER COLUMN event_seq SET DEFAULT nextval('public.outcome_event_event_seq_seq'::regclass);


--
-- Name: research_claim claim_seq; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.research_claim ALTER COLUMN claim_seq SET DEFAULT nextval('public.research_claim_claim_seq_seq'::regclass);


--
-- Name: research_evidence_record record_seq; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.research_evidence_record ALTER COLUMN record_seq SET DEFAULT nextval('public.research_evidence_record_record_seq_seq'::regclass);


--
-- Name: retention_run retention_run_id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.retention_run ALTER COLUMN retention_run_id SET DEFAULT nextval('public.retention_run_retention_run_id_seq'::regclass);


--
-- Name: run_state attempt_seq; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.run_state ALTER COLUMN attempt_seq SET DEFAULT nextval('public.run_state_attempt_seq_seq'::regclass);


--
-- Name: score score_seq; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.score ALTER COLUMN score_seq SET DEFAULT nextval('public.score_score_seq_seq'::regclass);


--
-- Name: activation_gate_evidence activation_gate_evidence_event_seq_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.activation_gate_evidence
    ADD CONSTRAINT activation_gate_evidence_event_seq_key UNIQUE (event_seq);


--
-- Name: activation_gate_evidence activation_gate_evidence_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.activation_gate_evidence
    ADD CONSTRAINT activation_gate_evidence_pkey PRIMARY KEY (evidence_id);


--
-- Name: activation_gate_evidence activation_gate_evidence_request_fingerprint_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.activation_gate_evidence
    ADD CONSTRAINT activation_gate_evidence_request_fingerprint_key UNIQUE (request_fingerprint);


--
-- Name: activation_required_gate activation_required_gate_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.activation_required_gate
    ADD CONSTRAINT activation_required_gate_pkey PRIMARY KEY (capability_kind, gate_kind);


--
-- Name: activation_transition activation_transition_event_seq_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.activation_transition
    ADD CONSTRAINT activation_transition_event_seq_key UNIQUE (event_seq);


--
-- Name: activation_transition activation_transition_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.activation_transition
    ADD CONSTRAINT activation_transition_pkey PRIMARY KEY (transition_id);


--
-- Name: activation_transition activation_transition_request_fingerprint_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.activation_transition
    ADD CONSTRAINT activation_transition_request_fingerprint_key UNIQUE (request_fingerprint);


--
-- Name: anchor_index anchor_index_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.anchor_index
    ADD CONSTRAINT anchor_index_pkey PRIMARY KEY (person_id, anchor_kind, value_normalized);


--
-- Name: anchor_index_stamp anchor_index_stamp_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.anchor_index_stamp
    ADD CONSTRAINT anchor_index_stamp_pkey PRIMARY KEY (only_row);


--
-- Name: audit audit_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.audit
    ADD CONSTRAINT audit_pkey PRIMARY KEY (audit_id);


--
-- Name: backtest_candidate_model_version backtest_candidate_model_version_content_checksum_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.backtest_candidate_model_version
    ADD CONSTRAINT backtest_candidate_model_version_content_checksum_key UNIQUE (content_checksum);


--
-- Name: backtest_candidate_model_version backtest_candidate_model_version_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.backtest_candidate_model_version
    ADD CONSTRAINT backtest_candidate_model_version_pkey PRIMARY KEY (candidate_version_id);


--
-- Name: backtest_cohort_spec backtest_cohort_spec_content_checksum_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.backtest_cohort_spec
    ADD CONSTRAINT backtest_cohort_spec_content_checksum_key UNIQUE (content_checksum);


--
-- Name: backtest_cohort_spec backtest_cohort_spec_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.backtest_cohort_spec
    ADD CONSTRAINT backtest_cohort_spec_pkey PRIMARY KEY (cohort_id);


--
-- Name: backtest_label_exclusion backtest_label_exclusion_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.backtest_label_exclusion
    ADD CONSTRAINT backtest_label_exclusion_pkey PRIMARY KEY (cohort_id, subject_ref, reason, detail);


--
-- Name: backtest_label_record backtest_label_record_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.backtest_label_record
    ADD CONSTRAINT backtest_label_record_pkey PRIMARY KEY (cohort_id, household_ref, label_source_ref);


--
-- Name: backtest_run backtest_run_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.backtest_run
    ADD CONSTRAINT backtest_run_pkey PRIMARY KEY (run_id);


--
-- Name: backtest_run backtest_run_run_fingerprint_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.backtest_run
    ADD CONSTRAINT backtest_run_run_fingerprint_key UNIQUE (run_fingerprint);


--
-- Name: backtest_snapshot_manifest backtest_snapshot_manifest_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.backtest_snapshot_manifest
    ADD CONSTRAINT backtest_snapshot_manifest_pkey PRIMARY KEY (content_checksum);


--
-- Name: backtest_variant_result backtest_variant_result_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.backtest_variant_result
    ADD CONSTRAINT backtest_variant_result_pkey PRIMARY KEY (run_id, variant);


--
-- Name: call_log call_log_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.call_log
    ADD CONSTRAINT call_log_pkey PRIMARY KEY (call_seq);


--
-- Name: candidate_admission_history candidate_admission_history_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.candidate_admission_history
    ADD CONSTRAINT candidate_admission_history_pkey PRIMARY KEY (effect_id);


--
-- Name: candidate_queue candidate_queue_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.candidate_queue
    ADD CONSTRAINT candidate_queue_pkey PRIMARY KEY (queue_seq);


--
-- Name: canonical_apply canonical_apply_apply_fingerprint_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.canonical_apply
    ADD CONSTRAINT canonical_apply_apply_fingerprint_key UNIQUE (apply_fingerprint);


--
-- Name: canonical_apply canonical_apply_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.canonical_apply
    ADD CONSTRAINT canonical_apply_pkey PRIMARY KEY (apply_id);


--
-- Name: canonical_apply_quarantine canonical_apply_quarantine_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.canonical_apply_quarantine
    ADD CONSTRAINT canonical_apply_quarantine_pkey PRIMARY KEY (apply_id, observation_id);


--
-- Name: canonical_binding_approval canonical_binding_approval_binding_id_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.canonical_binding_approval
    ADD CONSTRAINT canonical_binding_approval_binding_id_key UNIQUE (binding_id);


--
-- Name: canonical_binding_approval canonical_binding_approval_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.canonical_binding_approval
    ADD CONSTRAINT canonical_binding_approval_pkey PRIMARY KEY (approval_id);


--
-- Name: canonical_event_revision canonical_event_revision_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.canonical_event_revision
    ADD CONSTRAINT canonical_event_revision_pkey PRIMARY KEY (revision_id);


--
-- Name: canonical_first_party_event canonical_first_party_event_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.canonical_first_party_event
    ADD CONSTRAINT canonical_first_party_event_pkey PRIMARY KEY (event_id);


--
-- Name: canonical_first_party_event canonical_first_party_event_source_id_evidence_scope_origin_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.canonical_first_party_event
    ADD CONSTRAINT canonical_first_party_event_source_id_evidence_scope_origin_key UNIQUE (source_id, evidence_scope, origin_class, event_kind, logical_source_event_key);


--
-- Name: canonical_mapping_binding canonical_mapping_binding_binding_id_binding_checksum_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.canonical_mapping_binding
    ADD CONSTRAINT canonical_mapping_binding_binding_id_binding_checksum_key UNIQUE (binding_id, binding_checksum);


--
-- Name: canonical_mapping_binding canonical_mapping_binding_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.canonical_mapping_binding
    ADD CONSTRAINT canonical_mapping_binding_pkey PRIMARY KEY (binding_id);


--
-- Name: canonical_mapping_binding canonical_mapping_binding_source_id_evidence_scope_version_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.canonical_mapping_binding
    ADD CONSTRAINT canonical_mapping_binding_source_id_evidence_scope_version_key UNIQUE (source_id, evidence_scope, version);


--
-- Name: canonical_revision_observation canonical_revision_observation_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.canonical_revision_observation
    ADD CONSTRAINT canonical_revision_observation_pkey PRIMARY KEY (revision_id, observation_id);


--
-- Name: captured_artifact captured_artifact_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.captured_artifact
    ADD CONSTRAINT captured_artifact_pkey PRIMARY KEY (receipt_id);


--
-- Name: captured_artifact captured_artifact_source_id_artifact_checksum_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.captured_artifact
    ADD CONSTRAINT captured_artifact_source_id_artifact_checksum_key UNIQUE (source_id, artifact_checksum);


--
-- Name: captured_artifact captured_artifact_source_id_evidence_scope_artifact_checksu_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.captured_artifact
    ADD CONSTRAINT captured_artifact_source_id_evidence_scope_artifact_checksu_key UNIQUE (source_id, evidence_scope, artifact_checksum);


--
-- Name: captured_artifact captured_artifact_vault_path_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.captured_artifact
    ADD CONSTRAINT captured_artifact_vault_path_key UNIQUE (vault_path);


--
-- Name: consent consent_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.consent
    ADD CONSTRAINT consent_pkey PRIMARY KEY (person_id, basis);


--
-- Name: delivery_receipt delivery_receipt_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.delivery_receipt
    ADD CONSTRAINT delivery_receipt_pkey PRIMARY KEY (delivery_key);


--
-- Name: detector_decision_dependency detector_decision_dependency_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.detector_decision_dependency
    ADD CONSTRAINT detector_decision_dependency_pkey PRIMARY KEY (decision_id, revision_id);


--
-- Name: detector_decision detector_decision_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.detector_decision
    ADD CONSTRAINT detector_decision_pkey PRIMARY KEY (decision_id);


--
-- Name: detector_policy detector_policy_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.detector_policy
    ADD CONSTRAINT detector_policy_pkey PRIMARY KEY (version);


--
-- Name: detector_policy detector_policy_policy_checksum_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.detector_policy
    ADD CONSTRAINT detector_policy_policy_checksum_key UNIQUE (policy_checksum);


--
-- Name: detector_policy detector_policy_version_policy_checksum_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.detector_policy
    ADD CONSTRAINT detector_policy_version_policy_checksum_key UNIQUE (version, policy_checksum);


--
-- Name: dial dial_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.dial
    ADD CONSTRAINT dial_pkey PRIMARY KEY (dial);


--
-- Name: enrich_cache enrich_cache_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.enrich_cache
    ADD CONSTRAINT enrich_cache_pkey PRIMARY KEY (household_id, field_name, source);


--
-- Name: entity_route_evidence entity_route_evidence_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.entity_route_evidence
    ADD CONSTRAINT entity_route_evidence_pkey PRIMARY KEY (entity_identity, route, address_join_key, origin_kind, origin_ref);


--
-- Name: evaluation_artifact_lineage evaluation_artifact_lineage_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evaluation_artifact_lineage
    ADD CONSTRAINT evaluation_artifact_lineage_pkey PRIMARY KEY (run_id, kind, artifact_id);


--
-- Name: evaluation_comparison_membership evaluation_comparison_membership_comparison_id_ordinal_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evaluation_comparison_membership
    ADD CONSTRAINT evaluation_comparison_membership_comparison_id_ordinal_key UNIQUE (comparison_id, ordinal);


--
-- Name: evaluation_comparison_membership evaluation_comparison_membership_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evaluation_comparison_membership
    ADD CONSTRAINT evaluation_comparison_membership_pkey PRIMARY KEY (comparison_id, run_id);


--
-- Name: evaluation_comparison evaluation_comparison_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evaluation_comparison
    ADD CONSTRAINT evaluation_comparison_pkey PRIMARY KEY (comparison_id);


--
-- Name: evaluation_correction_intent evaluation_correction_intent_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evaluation_correction_intent
    ADD CONSTRAINT evaluation_correction_intent_pkey PRIMARY KEY (intent_id);


--
-- Name: evaluation_correction_link evaluation_correction_link_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evaluation_correction_link
    ADD CONSTRAINT evaluation_correction_link_pkey PRIMARY KEY (run_id, claim_id, correction_ref);


--
-- Name: evaluation_execution_lease evaluation_execution_lease_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evaluation_execution_lease
    ADD CONSTRAINT evaluation_execution_lease_pkey PRIMARY KEY (only_row);


--
-- Name: evaluation_experiment_membership evaluation_experiment_membership_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evaluation_experiment_membership
    ADD CONSTRAINT evaluation_experiment_membership_pkey PRIMARY KEY (experiment_id, run_id);


--
-- Name: evaluation_experiment_membership evaluation_experiment_membership_run_id_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evaluation_experiment_membership
    ADD CONSTRAINT evaluation_experiment_membership_run_id_key UNIQUE (run_id);


--
-- Name: evaluation_experiment evaluation_experiment_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evaluation_experiment
    ADD CONSTRAINT evaluation_experiment_pkey PRIMARY KEY (experiment_id);


--
-- Name: evaluation_feedback evaluation_feedback_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evaluation_feedback
    ADD CONSTRAINT evaluation_feedback_pkey PRIMARY KEY (feedback_id);


--
-- Name: evaluation_golden_case_link evaluation_golden_case_link_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evaluation_golden_case_link
    ADD CONSTRAINT evaluation_golden_case_link_pkey PRIMARY KEY (golden_case_id);


--
-- Name: evaluation_golden_case_link evaluation_golden_case_link_seed_revision_id_source_run_id_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evaluation_golden_case_link
    ADD CONSTRAINT evaluation_golden_case_link_seed_revision_id_source_run_id_key UNIQUE (seed_revision_id, source_run_id);


--
-- Name: evaluation_job_event evaluation_job_event_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evaluation_job_event
    ADD CONSTRAINT evaluation_job_event_pkey PRIMARY KEY (event_id);


--
-- Name: evaluation_job evaluation_job_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evaluation_job
    ADD CONSTRAINT evaluation_job_pkey PRIMARY KEY (job_id);


--
-- Name: evaluation_job evaluation_job_run_id_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evaluation_job
    ADD CONSTRAINT evaluation_job_run_id_key UNIQUE (run_id);


--
-- Name: evaluation_job evaluation_job_sequence_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evaluation_job
    ADD CONSTRAINT evaluation_job_sequence_key UNIQUE (sequence);


--
-- Name: evaluation_provider_call evaluation_provider_call_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evaluation_provider_call
    ADD CONSTRAINT evaluation_provider_call_pkey PRIMARY KEY (call_id);


--
-- Name: evaluation_quality_cohort_membership evaluation_quality_cohort_membership_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evaluation_quality_cohort_membership
    ADD CONSTRAINT evaluation_quality_cohort_membership_pkey PRIMARY KEY (cohort_id, run_id);


--
-- Name: evaluation_quality_cohort evaluation_quality_cohort_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evaluation_quality_cohort
    ADD CONSTRAINT evaluation_quality_cohort_pkey PRIMARY KEY (cohort_id);


--
-- Name: evaluation_quality_metric evaluation_quality_metric_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evaluation_quality_metric
    ADD CONSTRAINT evaluation_quality_metric_pkey PRIMARY KEY (metric_id);


--
-- Name: evaluation_quality_metric evaluation_quality_metric_unique_snapshot; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evaluation_quality_metric
    ADD CONSTRAINT evaluation_quality_metric_unique_snapshot UNIQUE (cohort_id, metric_version, created_at);


--
-- Name: evaluation_rubric_version evaluation_rubric_version_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evaluation_rubric_version
    ADD CONSTRAINT evaluation_rubric_version_pkey PRIMARY KEY (rubric_version_id, scope);


--
-- Name: evaluation_run evaluation_run_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evaluation_run
    ADD CONSTRAINT evaluation_run_pkey PRIMARY KEY (run_id);


--
-- Name: evaluation_seed_revision evaluation_seed_revision_candidate_effect_id_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evaluation_seed_revision
    ADD CONSTRAINT evaluation_seed_revision_candidate_effect_id_key UNIQUE (candidate_effect_id);


--
-- Name: evaluation_seed_revision evaluation_seed_revision_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evaluation_seed_revision
    ADD CONSTRAINT evaluation_seed_revision_pkey PRIMARY KEY (revision_id);


--
-- Name: evaluation_seed_revision evaluation_seed_revision_subject_id_content_hash_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evaluation_seed_revision
    ADD CONSTRAINT evaluation_seed_revision_subject_id_content_hash_key UNIQUE (subject_id, content_hash);


--
-- Name: evaluation_seed_revision evaluation_seed_revision_subject_id_version_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evaluation_seed_revision
    ADD CONSTRAINT evaluation_seed_revision_subject_id_version_key UNIQUE (subject_id, version);


--
-- Name: evaluation_stage_event evaluation_stage_event_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evaluation_stage_event
    ADD CONSTRAINT evaluation_stage_event_pkey PRIMARY KEY (event_id);


--
-- Name: evaluation_stage_event evaluation_stage_event_run_id_stage_attempt_state_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evaluation_stage_event
    ADD CONSTRAINT evaluation_stage_event_run_id_stage_attempt_state_key UNIQUE (run_id, stage, attempt, state);


--
-- Name: evaluation_subject evaluation_subject_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evaluation_subject
    ADD CONSTRAINT evaluation_subject_pkey PRIMARY KEY (subject_id);


--
-- Name: event event_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.event
    ADD CONSTRAINT event_pkey PRIMARY KEY (event_id);


--
-- Name: exploration_appearance_link exploration_appearance_link_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.exploration_appearance_link
    ADD CONSTRAINT exploration_appearance_link_pkey PRIMARY KEY (cohort_id, household_ref, appearance_ref);


--
-- Name: exploration_cohort exploration_cohort_content_checksum_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.exploration_cohort
    ADD CONSTRAINT exploration_cohort_content_checksum_key UNIQUE (content_checksum);


--
-- Name: exploration_cohort exploration_cohort_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.exploration_cohort
    ADD CONSTRAINT exploration_cohort_pkey PRIMARY KEY (cohort_id);


--
-- Name: exploration_cohort exploration_cohort_render_ref_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.exploration_cohort
    ADD CONSTRAINT exploration_cohort_render_ref_key UNIQUE (render_ref);


--
-- Name: fact fact_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.fact
    ADD CONSTRAINT fact_pkey PRIMARY KEY (fact_id);


--
-- Name: fact_source_record fact_source_record_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.fact_source_record
    ADD CONSTRAINT fact_source_record_pkey PRIMARY KEY (fact_id, source_kind, upstream_id);


--
-- Name: family_relationship_fact family_relationship_fact_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.family_relationship_fact
    ADD CONSTRAINT family_relationship_fact_pkey PRIMARY KEY (relationship_fact_id);


--
-- Name: family_relationship_fact family_relationship_fact_revision_id_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.family_relationship_fact
    ADD CONSTRAINT family_relationship_fact_revision_id_key UNIQUE (revision_id);


--
-- Name: family_relationship_hold family_relationship_hold_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.family_relationship_hold
    ADD CONSTRAINT family_relationship_hold_pkey PRIMARY KEY (hold_id);


--
-- Name: fastlane_health fastlane_health_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.fastlane_health
    ADD CONSTRAINT fastlane_health_pkey PRIMARY KEY (only_row);


--
-- Name: fastlane_processing fastlane_processing_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.fastlane_processing
    ADD CONSTRAINT fastlane_processing_pkey PRIMARY KEY (dedupe_hash);


--
-- Name: feed_certification feed_certification_feed_id_scope_revision_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.feed_certification
    ADD CONSTRAINT feed_certification_feed_id_scope_revision_key UNIQUE (feed_id, scope, revision);


--
-- Name: feed_certification feed_certification_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.feed_certification
    ADD CONSTRAINT feed_certification_pkey PRIMARY KEY (certification_id);


--
-- Name: feed_quality_report feed_quality_report_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.feed_quality_report
    ADD CONSTRAINT feed_quality_report_pkey PRIMARY KEY (report_id);


--
-- Name: feed_timing_sample feed_timing_sample_feed_id_upstream_event_id_upstream_revis_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.feed_timing_sample
    ADD CONSTRAINT feed_timing_sample_feed_id_upstream_event_id_upstream_revis_key UNIQUE NULLS NOT DISTINCT (feed_id, upstream_event_id, upstream_revision_id, scope, stage, delivery_identity);


--
-- Name: feed_timing_sample feed_timing_sample_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.feed_timing_sample
    ADD CONSTRAINT feed_timing_sample_pkey PRIMARY KEY (sample_id);


--
-- Name: first_party_fact_projection first_party_fact_projection_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.first_party_fact_projection
    ADD CONSTRAINT first_party_fact_projection_pkey PRIMARY KEY (scoped_fact_id);


--
-- Name: first_party_slot_projection first_party_slot_projection_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.first_party_slot_projection
    ADD CONSTRAINT first_party_slot_projection_pkey PRIMARY KEY (subject_node_id, slot_name, evidence_scope);


--
-- Name: first_party_source_registration first_party_source_registration_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.first_party_source_registration
    ADD CONSTRAINT first_party_source_registration_pkey PRIMARY KEY (source_id, evidence_scope);


--
-- Name: first_party_subject_assignment first_party_subject_assignment_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.first_party_subject_assignment
    ADD CONSTRAINT first_party_subject_assignment_pkey PRIMARY KEY (assignment_id);


--
-- Name: first_party_subject_node first_party_subject_node_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.first_party_subject_node
    ADD CONSTRAINT first_party_subject_node_pkey PRIMARY KEY (subject_node_id);


--
-- Name: first_party_subject_node first_party_subject_node_provisional_household_id_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.first_party_subject_node
    ADD CONSTRAINT first_party_subject_node_provisional_household_id_key UNIQUE (provisional_household_id);


--
-- Name: first_party_subject_node first_party_subject_node_provisional_person_id_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.first_party_subject_node
    ADD CONSTRAINT first_party_subject_node_provisional_person_id_key UNIQUE (provisional_person_id);


--
-- Name: first_party_subject_node first_party_subject_node_source_id_evidence_scope_origin_cl_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.first_party_subject_node
    ADD CONSTRAINT first_party_subject_node_source_id_evidence_scope_origin_cl_key UNIQUE (source_id, evidence_scope, origin_class, source_subject_key);


--
-- Name: first_party_suppression_decision first_party_suppression_decision_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.first_party_suppression_decision
    ADD CONSTRAINT first_party_suppression_decision_pkey PRIMARY KEY (suppression_decision_id);


--
-- Name: graph_core_edge graph_core_edge_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.graph_core_edge
    ADD CONSTRAINT graph_core_edge_pkey PRIMARY KEY (edge_id);


--
-- Name: graph_edge_history graph_edge_history_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.graph_edge_history
    ADD CONSTRAINT graph_edge_history_pkey PRIMARY KEY (history_seq);


--
-- Name: graph_edge graph_edge_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.graph_edge
    ADD CONSTRAINT graph_edge_pkey PRIMARY KEY (household_id, member_id, kind);


--
-- Name: graph_rebuild_receipt graph_rebuild_receipt_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.graph_rebuild_receipt
    ADD CONSTRAINT graph_rebuild_receipt_pkey PRIMARY KEY (rebuild_version);


--
-- Name: household household_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.household
    ADD CONSTRAINT household_pkey PRIMARY KEY (household_id);


--
-- Name: household_projection_receipt household_projection_receipt_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.household_projection_receipt
    ADD CONSTRAINT household_projection_receipt_pkey PRIMARY KEY (household_id, projection_version);


--
-- Name: household_projection_slot household_projection_slot_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.household_projection_slot
    ADD CONSTRAINT household_projection_slot_pkey PRIMARY KEY (household_id, projection_version, slot_name);


--
-- Name: identity_fact_assignment identity_fact_assignment_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.identity_fact_assignment
    ADD CONSTRAINT identity_fact_assignment_pkey PRIMARY KEY (assignment_seq);


--
-- Name: identity_hold identity_hold_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.identity_hold
    ADD CONSTRAINT identity_hold_pkey PRIMARY KEY (hold_id);


--
-- Name: identity_link_batch identity_link_batch_batch_fingerprint_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.identity_link_batch
    ADD CONSTRAINT identity_link_batch_batch_fingerprint_key UNIQUE (batch_fingerprint);


--
-- Name: identity_link_batch identity_link_batch_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.identity_link_batch
    ADD CONSTRAINT identity_link_batch_pkey PRIMARY KEY (batch_id);


--
-- Name: identity_link_hold identity_link_hold_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.identity_link_hold
    ADD CONSTRAINT identity_link_hold_pkey PRIMARY KEY (hold_id);


--
-- Name: identity_link_hold identity_link_hold_proposal_id_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.identity_link_hold
    ADD CONSTRAINT identity_link_hold_proposal_id_key UNIQUE (proposal_id);


--
-- Name: identity_link_proposal identity_link_proposal_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.identity_link_proposal
    ADD CONSTRAINT identity_link_proposal_pkey PRIMARY KEY (proposal_id);


--
-- Name: identity_link_record_outcome identity_link_record_outcome_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.identity_link_record_outcome
    ADD CONSTRAINT identity_link_record_outcome_pkey PRIMARY KEY (batch_id, left_record_id);


--
-- Name: identity_link_record identity_link_record_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.identity_link_record
    ADD CONSTRAINT identity_link_record_pkey PRIMARY KEY (record_id);


--
-- Name: identity_link_record identity_link_record_source_id_evidence_scope_canonical_rev_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.identity_link_record
    ADD CONSTRAINT identity_link_record_source_id_evidence_scope_canonical_rev_key UNIQUE (source_id, evidence_scope, canonical_revision_id);


--
-- Name: identity_link_resolution identity_link_resolution_hold_id_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.identity_link_resolution
    ADD CONSTRAINT identity_link_resolution_hold_id_key UNIQUE (hold_id);


--
-- Name: identity_link_resolution identity_link_resolution_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.identity_link_resolution
    ADD CONSTRAINT identity_link_resolution_pkey PRIMARY KEY (decision_id);


--
-- Name: identity_link_token identity_link_token_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.identity_link_token
    ADD CONSTRAINT identity_link_token_pkey PRIMARY KEY (record_id, kind, token_hash);


--
-- Name: identity_slot_assignment identity_slot_assignment_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.identity_slot_assignment
    ADD CONSTRAINT identity_slot_assignment_pkey PRIMARY KEY (assignment_seq);


--
-- Name: learning_candidate_version learning_candidate_version_content_checksum_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.learning_candidate_version
    ADD CONSTRAINT learning_candidate_version_content_checksum_key UNIQUE (content_checksum);


--
-- Name: learning_candidate_version learning_candidate_version_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.learning_candidate_version
    ADD CONSTRAINT learning_candidate_version_pkey PRIMARY KEY (candidate_version_id);


--
-- Name: match match_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.match
    ADD CONSTRAINT match_pkey PRIMARY KEY (match_id);


--
-- Name: merge_decision merge_decision_decision_seq_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.merge_decision
    ADD CONSTRAINT merge_decision_decision_seq_key UNIQUE (decision_seq);


--
-- Name: merge_decision merge_decision_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.merge_decision
    ADD CONSTRAINT merge_decision_pkey PRIMARY KEY (merge_decision_id);


--
-- Name: model_promotion_event model_promotion_event_content_checksum_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.model_promotion_event
    ADD CONSTRAINT model_promotion_event_content_checksum_key UNIQUE (content_checksum);


--
-- Name: model_promotion_event model_promotion_event_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.model_promotion_event
    ADD CONSTRAINT model_promotion_event_pkey PRIMARY KEY (event_id);


--
-- Name: model_promotion_event model_promotion_event_sequence_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.model_promotion_event
    ADD CONSTRAINT model_promotion_event_sequence_key UNIQUE (sequence);


--
-- Name: operational_alert_evaluation operational_alert_evaluation_evaluation_id_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.operational_alert_evaluation
    ADD CONSTRAINT operational_alert_evaluation_evaluation_id_key UNIQUE (evaluation_id);


--
-- Name: operational_alert_evaluation operational_alert_evaluation_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.operational_alert_evaluation
    ADD CONSTRAINT operational_alert_evaluation_pkey PRIMARY KEY (event_seq);


--
-- Name: operational_drill_receipt operational_drill_receipt_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.operational_drill_receipt
    ADD CONSTRAINT operational_drill_receipt_pkey PRIMARY KEY (event_seq);


--
-- Name: operational_drill_receipt operational_drill_receipt_receipt_id_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.operational_drill_receipt
    ADD CONSTRAINT operational_drill_receipt_receipt_id_key UNIQUE (receipt_id);


--
-- Name: operational_stage_success operational_stage_success_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.operational_stage_success
    ADD CONSTRAINT operational_stage_success_pkey PRIMARY KEY (event_seq);


--
-- Name: operational_stage_success operational_stage_success_success_id_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.operational_stage_success
    ADD CONSTRAINT operational_stage_success_success_id_key UNIQUE (success_id);


--
-- Name: operational_supervision_heartbeat operational_supervision_heartbeat_heartbeat_id_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.operational_supervision_heartbeat
    ADD CONSTRAINT operational_supervision_heartbeat_heartbeat_id_key UNIQUE (heartbeat_id);


--
-- Name: operational_supervision_heartbeat operational_supervision_heartbeat_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.operational_supervision_heartbeat
    ADD CONSTRAINT operational_supervision_heartbeat_pkey PRIMARY KEY (event_seq);


--
-- Name: outcome_appearance outcome_appearance_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.outcome_appearance
    ADD CONSTRAINT outcome_appearance_pkey PRIMARY KEY (household_id, render_id);


--
-- Name: outcome_batch_spec outcome_batch_spec_content_checksum_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.outcome_batch_spec
    ADD CONSTRAINT outcome_batch_spec_content_checksum_key UNIQUE (content_checksum);


--
-- Name: outcome_batch_spec outcome_batch_spec_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.outcome_batch_spec
    ADD CONSTRAINT outcome_batch_spec_pkey PRIMARY KEY (batch_spec_id);


--
-- Name: outcome_event outcome_event_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.outcome_event
    ADD CONSTRAINT outcome_event_pkey PRIMARY KEY (event_seq);


--
-- Name: outcome outcome_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.outcome
    ADD CONSTRAINT outcome_pkey PRIMARY KEY (household_id);


--
-- Name: outreach_log outreach_log_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.outreach_log
    ADD CONSTRAINT outreach_log_pkey PRIMARY KEY (log_id);


--
-- Name: person person_household_person_unique; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.person
    ADD CONSTRAINT person_household_person_unique UNIQUE (household_id, person_id);


--
-- Name: person person_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.person
    ADD CONSTRAINT person_pkey PRIMARY KEY (person_id);


--
-- Name: person_profile person_profile_person_once; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.person_profile
    ADD CONSTRAINT person_profile_person_once UNIQUE (household_id, person_id);


--
-- Name: person_profile person_profile_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.person_profile
    ADD CONSTRAINT person_profile_pkey PRIMARY KEY (profile_id);


--
-- Name: person_profile_supersession person_profile_supersession_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.person_profile_supersession
    ADD CONSTRAINT person_profile_supersession_pkey PRIMARY KEY (superseded_profile_id);


--
-- Name: phase85_behavior_mapping phase85_behavior_mapping_mapping_checksum_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.phase85_behavior_mapping
    ADD CONSTRAINT phase85_behavior_mapping_mapping_checksum_key UNIQUE (mapping_checksum);


--
-- Name: phase85_behavior_mapping phase85_behavior_mapping_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.phase85_behavior_mapping
    ADD CONSTRAINT phase85_behavior_mapping_pkey PRIMARY KEY (version);


--
-- Name: phase85_behavior_transition phase85_behavior_transition_mapping_version_canonical_revis_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.phase85_behavior_transition
    ADD CONSTRAINT phase85_behavior_transition_mapping_version_canonical_revis_key UNIQUE (mapping_version, canonical_revision_id);


--
-- Name: phase85_behavior_transition phase85_behavior_transition_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.phase85_behavior_transition
    ADD CONSTRAINT phase85_behavior_transition_pkey PRIMARY KEY (transition_id);


--
-- Name: phase85_folio_entry phase85_folio_entry_household_id_source_id_evidence_scope_o_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.phase85_folio_entry
    ADD CONSTRAINT phase85_folio_entry_household_id_source_id_evidence_scope_o_key UNIQUE (household_id, source_id, evidence_scope, origin_class, mapping_version, transition_id);


--
-- Name: phase85_folio_entry phase85_folio_entry_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.phase85_folio_entry
    ADD CONSTRAINT phase85_folio_entry_pkey PRIMARY KEY (entry_id);


--
-- Name: phase85_outcome_appearance phase85_outcome_appearance_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.phase85_outcome_appearance
    ADD CONSTRAINT phase85_outcome_appearance_pkey PRIMARY KEY (appearance_id);


--
-- Name: phase85_outcome_appearance phase85_outcome_appearance_render_id_section_row_ordinal_de_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.phase85_outcome_appearance
    ADD CONSTRAINT phase85_outcome_appearance_render_id_section_row_ordinal_de_key UNIQUE (render_id, section, row_ordinal, delivery_key);


--
-- Name: phase85_outcome_quarantine phase85_outcome_quarantine_mapping_version_canonical_revisi_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.phase85_outcome_quarantine
    ADD CONSTRAINT phase85_outcome_quarantine_mapping_version_canonical_revisi_key UNIQUE (mapping_version, canonical_revision_id, reason);


--
-- Name: phase85_outcome_quarantine phase85_outcome_quarantine_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.phase85_outcome_quarantine
    ADD CONSTRAINT phase85_outcome_quarantine_pkey PRIMARY KEY (quarantine_id);


--
-- Name: phase85_pretour_request phase85_pretour_request_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.phase85_pretour_request
    ADD CONSTRAINT phase85_pretour_request_pkey PRIMARY KEY (request_id);


--
-- Name: phase85_rate_decision phase85_rate_decision_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.phase85_rate_decision
    ADD CONSTRAINT phase85_rate_decision_pkey PRIMARY KEY (decision_id);


--
-- Name: phase85_rate_decision phase85_rate_decision_policy_version_lead_revision_id_safet_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.phase85_rate_decision
    ADD CONSTRAINT phase85_rate_decision_policy_version_lead_revision_id_safet_key UNIQUE (policy_version, lead_revision_id, safety_checksum);


--
-- Name: raw_hit raw_hit_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.raw_hit
    ADD CONSTRAINT raw_hit_pkey PRIMARY KEY (hit_id);


--
-- Name: recorded_feed_observation recorded_feed_observation_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.recorded_feed_observation
    ADD CONSTRAINT recorded_feed_observation_pkey PRIMARY KEY (observation_id);


--
-- Name: recorded_feed_observation recorded_feed_observation_replay_id_feed_id_upstream_event__key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.recorded_feed_observation
    ADD CONSTRAINT recorded_feed_observation_replay_id_feed_id_upstream_event__key UNIQUE (replay_id, feed_id, upstream_event_id, upstream_revision_id, captured_at);


--
-- Name: recorded_feed_revision recorded_feed_revision_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.recorded_feed_revision
    ADD CONSTRAINT recorded_feed_revision_pkey PRIMARY KEY (feed_id, upstream_event_id, upstream_revision_id);


--
-- Name: render_gate_proof render_gate_proof_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.render_gate_proof
    ADD CONSTRAINT render_gate_proof_pkey PRIMARY KEY (render_id);


--
-- Name: render render_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.render
    ADD CONSTRAINT render_pkey PRIMARY KEY (render_id);


--
-- Name: research_claim research_claim_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.research_claim
    ADD CONSTRAINT research_claim_pkey PRIMARY KEY (claim_id);


--
-- Name: research_evidence_record research_evidence_record_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.research_evidence_record
    ADD CONSTRAINT research_evidence_record_pkey PRIMARY KEY (record_id);


--
-- Name: research_identity_subject research_identity_subject_person_id_subject_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.research_identity_subject
    ADD CONSTRAINT research_identity_subject_person_id_subject_key UNIQUE (person_id, subject);


--
-- Name: research_identity_subject research_identity_subject_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.research_identity_subject
    ADD CONSTRAINT research_identity_subject_pkey PRIMARY KEY (confirmation_seq);


--
-- Name: research_run research_run_cache_key_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.research_run
    ADD CONSTRAINT research_run_cache_key_key UNIQUE (cache_key);


--
-- Name: research_run research_run_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.research_run
    ADD CONSTRAINT research_run_pkey PRIMARY KEY (run_id);


--
-- Name: retention_run retention_run_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.retention_run
    ADD CONSTRAINT retention_run_pkey PRIMARY KEY (retention_run_id);


--
-- Name: run_state run_state_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.run_state
    ADD CONSTRAINT run_state_pkey PRIMARY KEY (attempt_seq);


--
-- Name: score score_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.score
    ADD CONSTRAINT score_pkey PRIMARY KEY (score_seq);


--
-- Name: shadow_comparison shadow_comparison_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.shadow_comparison
    ADD CONSTRAINT shadow_comparison_pkey PRIMARY KEY (candidate_ref, cohort_ref, household_ref);


--
-- Name: slot slot_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.slot
    ADD CONSTRAINT slot_pkey PRIMARY KEY (household_id, person_id, slot_name);


--
-- Name: smtp_drill_attempt smtp_drill_attempt_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.smtp_drill_attempt
    ADD CONSTRAINT smtp_drill_attempt_pkey PRIMARY KEY (drill_id);


--
-- Name: smtp_drill_attempt smtp_drill_attempt_request_fingerprint_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.smtp_drill_attempt
    ADD CONSTRAINT smtp_drill_attempt_request_fingerprint_key UNIQUE (request_fingerprint);


--
-- Name: smtp_drill_attempt smtp_drill_attempt_request_key_sha256_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.smtp_drill_attempt
    ADD CONSTRAINT smtp_drill_attempt_request_key_sha256_key UNIQUE (request_key_sha256);


--
-- Name: smtp_drill_result smtp_drill_result_drill_id_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.smtp_drill_result
    ADD CONSTRAINT smtp_drill_result_drill_id_key UNIQUE (drill_id);


--
-- Name: smtp_drill_result smtp_drill_result_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.smtp_drill_result
    ADD CONSTRAINT smtp_drill_result_pkey PRIMARY KEY (result_id);


--
-- Name: source_chassis_installation source_chassis_installation_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.source_chassis_installation
    ADD CONSTRAINT source_chassis_installation_pkey PRIMARY KEY (schema_name);


--
-- Name: source_checkpoint source_checkpoint_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.source_checkpoint
    ADD CONSTRAINT source_checkpoint_pkey PRIMARY KEY (source_id, evidence_scope);


--
-- Name: source_mapping_approval source_mapping_approval_mapping_id_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.source_mapping_approval
    ADD CONSTRAINT source_mapping_approval_mapping_id_key UNIQUE (mapping_id);


--
-- Name: source_mapping_approval source_mapping_approval_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.source_mapping_approval
    ADD CONSTRAINT source_mapping_approval_pkey PRIMARY KEY (approval_id);


--
-- Name: source_mapping_proposal source_mapping_proposal_mapping_id_proposal_checksum_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.source_mapping_proposal
    ADD CONSTRAINT source_mapping_proposal_mapping_id_proposal_checksum_key UNIQUE (mapping_id, proposal_checksum);


--
-- Name: source_mapping_proposal source_mapping_proposal_mapping_id_source_id_evidence_scop_key1; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.source_mapping_proposal
    ADD CONSTRAINT source_mapping_proposal_mapping_id_source_id_evidence_scop_key1 UNIQUE (mapping_id, source_id, evidence_scope, version, proposal_checksum);


--
-- Name: source_mapping_proposal source_mapping_proposal_mapping_id_source_id_evidence_scope_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.source_mapping_proposal
    ADD CONSTRAINT source_mapping_proposal_mapping_id_source_id_evidence_scope_key UNIQUE (mapping_id, source_id, evidence_scope, version);


--
-- Name: source_mapping_proposal source_mapping_proposal_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.source_mapping_proposal
    ADD CONSTRAINT source_mapping_proposal_pkey PRIMARY KEY (mapping_id);


--
-- Name: source_mapping_proposal source_mapping_proposal_source_id_evidence_scope_version_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.source_mapping_proposal
    ADD CONSTRAINT source_mapping_proposal_source_id_evidence_scope_version_key UNIQUE (source_id, evidence_scope, version);


--
-- Name: source_observation_occurrence source_observation_occurrence_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.source_observation_occurrence
    ADD CONSTRAINT source_observation_occurrence_pkey PRIMARY KEY (replay_id, row_ordinal);


--
-- Name: source_observation source_observation_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.source_observation
    ADD CONSTRAINT source_observation_pkey PRIMARY KEY (observation_id);


--
-- Name: source_profile source_profile_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.source_profile
    ADD CONSTRAINT source_profile_pkey PRIMARY KEY (artifact_checksum, parser_version);


--
-- Name: source_quarantine source_quarantine_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.source_quarantine
    ADD CONSTRAINT source_quarantine_pkey PRIMARY KEY (replay_id, row_ordinal);


--
-- Name: source_record_assignment source_record_assignment_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.source_record_assignment
    ADD CONSTRAINT source_record_assignment_pkey PRIMARY KEY (assignment_seq);


--
-- Name: source_record source_record_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.source_record
    ADD CONSTRAINT source_record_pkey PRIMARY KEY (source_kind, upstream_id);


--
-- Name: source_replay source_replay_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.source_replay
    ADD CONSTRAINT source_replay_pkey PRIMARY KEY (replay_id);


--
-- Name: source_replay source_replay_replay_fingerprint_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.source_replay
    ADD CONSTRAINT source_replay_replay_fingerprint_key UNIQUE (replay_fingerprint);


--
-- Name: source_replay source_replay_replay_id_source_id_artifact_checksum_eviden_key1; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.source_replay
    ADD CONSTRAINT source_replay_replay_id_source_id_artifact_checksum_eviden_key1 UNIQUE (replay_id, source_id, artifact_checksum, evidence_scope);


--
-- Name: source_replay source_replay_replay_id_source_id_artifact_checksum_eviden_key2; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.source_replay
    ADD CONSTRAINT source_replay_replay_id_source_id_artifact_checksum_eviden_key2 UNIQUE (replay_id, source_id, artifact_checksum, evidence_scope, effective_cutoff, schema_fingerprint);


--
-- Name: source_replay source_replay_replay_id_source_id_artifact_checksum_evidenc_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.source_replay
    ADD CONSTRAINT source_replay_replay_id_source_id_artifact_checksum_evidenc_key UNIQUE (replay_id, source_id, artifact_checksum, evidence_scope, mapping_version);


--
-- Name: suppression suppression_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.suppression
    ADD CONSTRAINT suppression_pkey PRIMARY KEY (person_key, basis);


--
-- Name: territorial_deed territorial_deed_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.territorial_deed
    ADD CONSTRAINT territorial_deed_pkey PRIMARY KEY (deed_id);


--
-- Name: territorial_deed territorial_deed_source_id_instrument_ref_grantee_name_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.territorial_deed
    ADD CONSTRAINT territorial_deed_source_id_instrument_ref_grantee_name_key UNIQUE (source_id, instrument_ref, grantee_name);


--
-- Name: training_batch training_batch_content_checksum_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.training_batch
    ADD CONSTRAINT training_batch_content_checksum_key UNIQUE (content_checksum);


--
-- Name: training_batch training_batch_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.training_batch
    ADD CONSTRAINT training_batch_pkey PRIMARY KEY (batch_id);


--
-- Name: training_lease training_lease_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.training_lease
    ADD CONSTRAINT training_lease_pkey PRIMARY KEY (spec_ref);


--
-- Name: training_refusal training_refusal_content_checksum_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.training_refusal
    ADD CONSTRAINT training_refusal_content_checksum_key UNIQUE (content_checksum);


--
-- Name: training_refusal training_refusal_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.training_refusal
    ADD CONSTRAINT training_refusal_pkey PRIMARY KEY (refusal_id);


--
-- Name: vault_retention_tombstone vault_retention_tombstone_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.vault_retention_tombstone
    ADD CONSTRAINT vault_retention_tombstone_pkey PRIMARY KEY (vault_path);


--
-- Name: activation_gate_history_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX activation_gate_history_idx ON public.activation_gate_evidence USING btree (capability_kind, capability_instance, event_seq);


--
-- Name: activation_gate_latest_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX activation_gate_latest_idx ON public.activation_gate_evidence USING btree (capability_kind, capability_instance, gate_kind, event_seq DESC);


--
-- Name: activation_transition_history_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX activation_transition_history_idx ON public.activation_transition USING btree (capability_kind, capability_instance, event_seq);


--
-- Name: anchor_index_household_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX anchor_index_household_idx ON public.anchor_index USING btree (household_id);


--
-- Name: audit_object_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX audit_object_idx ON public.audit USING btree (object_kind, object_id, at);


--
-- Name: backtest_candidate_run_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX backtest_candidate_run_idx ON public.backtest_candidate_model_version USING btree (run_id, candidate_version_id);


--
-- Name: backtest_label_record_class_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX backtest_label_record_class_idx ON public.backtest_label_record USING btree (cohort_id, label_class, household_ref);


--
-- Name: call_log_evaluation_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX call_log_evaluation_idx ON public.call_log USING btree (evaluation_run_id, task, at) WHERE (evaluation_run_id IS NOT NULL);


--
-- Name: call_log_provider_generation_id_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX call_log_provider_generation_id_idx ON public.call_log USING btree (provider_generation_id) WHERE (provider_generation_id IS NOT NULL);


--
-- Name: call_log_render_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX call_log_render_idx ON public.call_log USING btree (render_id, at) WHERE (render_id IS NOT NULL);


--
-- Name: call_log_research_run_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX call_log_research_run_idx ON public.call_log USING btree (research_run_id, at) WHERE (research_run_id IS NOT NULL);


--
-- Name: call_log_task_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX call_log_task_idx ON public.call_log USING btree (task, at DESC);


--
-- Name: candidate_queue_evidence_ref_uniq; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX candidate_queue_evidence_ref_uniq ON public.candidate_queue USING btree (evidence_ref) WHERE (evidence_ref IS NOT NULL);


--
-- Name: candidate_queue_household_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX candidate_queue_household_idx ON public.candidate_queue USING btree (household_id, fired_at);


--
-- Name: delivery_receipt_event_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX delivery_receipt_event_idx ON public.delivery_receipt USING btree (event_id, channel) WHERE (event_id IS NOT NULL);


--
-- Name: delivery_receipt_recovery_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX delivery_receipt_recovery_idx ON public.delivery_receipt USING btree (state, lease_until) WHERE (state = 'claimed'::text);


--
-- Name: delivery_receipt_render_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX delivery_receipt_render_idx ON public.delivery_receipt USING btree (render_id, channel);


--
-- Name: entity_route_evidence_lookup_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX entity_route_evidence_lookup_idx ON public.entity_route_evidence USING btree (entity_identity, route, disposition);


--
-- Name: evaluation_artifact_lineage_parent_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX evaluation_artifact_lineage_parent_idx ON public.evaluation_artifact_lineage USING btree (run_id, parent_artifact_id);


--
-- Name: evaluation_comparison_created_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX evaluation_comparison_created_idx ON public.evaluation_comparison USING btree (created_at DESC);


--
-- Name: evaluation_correction_derived_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX evaluation_correction_derived_idx ON public.evaluation_correction_link USING btree (derived_run_id) WHERE (derived_run_id IS NOT NULL);


--
-- Name: evaluation_correction_intent_recovery_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX evaluation_correction_intent_recovery_idx ON public.evaluation_correction_intent USING btree (state, updated_at) WHERE (state <> ALL (ARRAY['completed'::text, 'abandoned'::text]));


--
-- Name: evaluation_experiment_subject_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX evaluation_experiment_subject_idx ON public.evaluation_experiment USING btree (subject_id, created_at DESC);


--
-- Name: evaluation_feedback_current_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX evaluation_feedback_current_idx ON public.evaluation_feedback USING btree (run_id, scope, label, created_at DESC) WHERE (actor_type = 'human'::text);


--
-- Name: evaluation_feedback_scope_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX evaluation_feedback_scope_idx ON public.evaluation_feedback USING btree (scope, created_at DESC);


--
-- Name: evaluation_history_lineage_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX evaluation_history_lineage_idx ON public.evaluation_run USING btree (derived_from, created_at DESC, run_id DESC);


--
-- Name: evaluation_history_snapshot_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX evaluation_history_snapshot_idx ON public.evaluation_run USING btree (((snapshot ->> 'profile'::text)), ((snapshot ->> 'score_version'::text)), created_at DESC, run_id DESC);


--
-- Name: evaluation_job_candidate_effect_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX evaluation_job_candidate_effect_idx ON public.evaluation_job USING btree (candidate_effect_id) WHERE (candidate_effect_id IS NOT NULL);


--
-- Name: evaluation_job_claim_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX evaluation_job_claim_idx ON public.evaluation_job USING btree (state, sequence);


--
-- Name: evaluation_job_event_run_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX evaluation_job_event_run_idx ON public.evaluation_job_event USING btree (run_id, at, event_id);


--
-- Name: evaluation_provider_call_actual_model_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX evaluation_provider_call_actual_model_idx ON public.evaluation_provider_call USING btree (task, model, run_id) WHERE (outcome <> 'intended'::text);


--
-- Name: evaluation_provider_call_attempt_ordinal_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX evaluation_provider_call_attempt_ordinal_idx ON public.evaluation_provider_call USING btree (run_id, stage, attempt, provider_attempt_ordinal);


--
-- Name: evaluation_provider_call_run_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX evaluation_provider_call_run_idx ON public.evaluation_provider_call USING btree (run_id, task, started_at);


--
-- Name: evaluation_quality_metric_created_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX evaluation_quality_metric_created_idx ON public.evaluation_quality_metric USING btree (created_at DESC);


--
-- Name: evaluation_run_queue_idempotency_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX evaluation_run_queue_idempotency_idx ON public.evaluation_run USING btree (preflight_fingerprint, request_hash) WHERE (request_hash IS NOT NULL);


--
-- Name: evaluation_run_queue_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX evaluation_run_queue_idx ON public.evaluation_run USING btree (state, created_at, run_id);


--
-- Name: evaluation_run_seed_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX evaluation_run_seed_idx ON public.evaluation_run USING btree (seed_revision_id, created_at DESC);


--
-- Name: evaluation_seed_subject_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX evaluation_seed_subject_idx ON public.evaluation_seed_revision USING btree (subject_id, version DESC);


--
-- Name: evaluation_seed_supersedes_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX evaluation_seed_supersedes_idx ON public.evaluation_seed_revision USING btree (supersedes_seed_revision_id) WHERE (supersedes_seed_revision_id IS NOT NULL);


--
-- Name: evaluation_stage_one_start_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX evaluation_stage_one_start_idx ON public.evaluation_stage_event USING btree (run_id, stage, attempt) WHERE (state = 'running'::text);


--
-- Name: evaluation_stage_one_terminal_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX evaluation_stage_one_terminal_idx ON public.evaluation_stage_event USING btree (run_id, stage, attempt) WHERE (state <> ALL (ARRAY['pending'::text, 'running'::text]));


--
-- Name: evaluation_stage_run_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX evaluation_stage_run_idx ON public.evaluation_stage_event USING btree (run_id, stage, attempt);


--
-- Name: fact_household_history_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX fact_household_history_idx ON public.fact USING btree (household_id, valid_from, valid_to);


--
-- Name: fact_household_live_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX fact_household_live_idx ON public.fact USING btree (household_id) WHERE (valid_to IS NULL);


--
-- Name: fact_research_run_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX fact_research_run_idx ON public.fact USING btree (research_run_id);


--
-- Name: family_relationship_related_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX family_relationship_related_idx ON public.family_relationship_fact USING btree (related_subject_node_id, effective_at, relationship_fact_id);


--
-- Name: family_relationship_research_household_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX family_relationship_research_household_idx ON public.family_relationship_fact USING btree (research_household_id, valid_from, relationship_fact_id) WHERE (relationship_origin = 'research'::text);


--
-- Name: family_relationship_subject_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX family_relationship_subject_idx ON public.family_relationship_fact USING btree (subject_node_id, effective_at, relationship_fact_id);


--
-- Name: family_relationship_supersedes_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX family_relationship_supersedes_idx ON public.family_relationship_fact USING btree (supersedes_fact_id) WHERE (supersedes_fact_id IS NOT NULL);


--
-- Name: fastlane_processing_recovery_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX fastlane_processing_recovery_idx ON public.fastlane_processing USING btree (state, lease_until) WHERE (state = 'processing'::text);


--
-- Name: graph_core_edge_a_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX graph_core_edge_a_idx ON public.graph_core_edge USING btree (endpoint_a_household);


--
-- Name: graph_core_edge_b_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX graph_core_edge_b_idx ON public.graph_core_edge USING btree (endpoint_b_household);


--
-- Name: graph_edge_history_edge_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX graph_edge_history_edge_idx ON public.graph_edge_history USING btree (edge_id);


--
-- Name: household_projection_slot_person_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX household_projection_slot_person_idx ON public.household_projection_slot USING btree (household_id, contributing_person_id, projection_version);


--
-- Name: identity_fact_assignment_latest_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX identity_fact_assignment_latest_idx ON public.identity_fact_assignment USING btree (fact_id, assignment_seq DESC);


--
-- Name: identity_hold_open_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX identity_hold_open_idx ON public.identity_hold USING btree (created_at) WHERE (status = 'open'::text);


--
-- Name: identity_link_hold_triage_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX identity_link_hold_triage_idx ON public.identity_link_hold USING btree (class_rank, hold_id);


--
-- Name: identity_link_proposal_batch_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX identity_link_proposal_batch_idx ON public.identity_link_proposal USING btree (batch_id, proposal_id);


--
-- Name: identity_link_record_page_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX identity_link_record_page_idx ON public.identity_link_record USING btree (source_id, evidence_scope, origin_class, effective_at, record_id);


--
-- Name: identity_link_token_lookup_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX identity_link_token_lookup_idx ON public.identity_link_token USING btree (kind, token_hash, record_id) INCLUDE (authority_ref, authoritative);


--
-- Name: identity_slot_assignment_latest_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX identity_slot_assignment_latest_idx ON public.identity_slot_assignment USING btree (household_id, person_id, slot_name, assignment_seq DESC);


--
-- Name: match_household_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX match_household_idx ON public.match USING btree (household_id, hit_id) WHERE (household_id IS NOT NULL);


--
-- Name: merge_decision_person_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX merge_decision_person_idx ON public.merge_decision USING btree (person_id, decision_seq);


--
-- Name: operational_alert_latest_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX operational_alert_latest_idx ON public.operational_alert_evaluation USING btree (source_id, evidence_scope, alert_id, evaluated_at DESC, event_seq DESC);


--
-- Name: operational_drill_kind_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX operational_drill_kind_idx ON public.operational_drill_receipt USING btree (drill_kind, completed_at DESC, event_seq DESC);


--
-- Name: operational_heartbeat_unit_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX operational_heartbeat_unit_idx ON public.operational_supervision_heartbeat USING btree (unit, source_id, observed_at DESC, event_seq DESC);


--
-- Name: operational_stage_source_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX operational_stage_source_idx ON public.operational_stage_success USING btree (source_id, evidence_scope, stage, succeeded_at DESC, event_seq DESC);


--
-- Name: person_household_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX person_household_idx ON public.person USING btree (household_id);


--
-- Name: person_identity_tombstone_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX person_identity_tombstone_idx ON public.person USING btree (identity_tombstone_for) WHERE (identity_tombstone_for IS NOT NULL);


--
-- Name: person_profile_household_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX person_profile_household_idx ON public.person_profile USING btree (household_id, is_origin_profile DESC, person_id);


--
-- Name: person_profile_one_origin_per_household; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX person_profile_one_origin_per_household ON public.person_profile USING btree (household_id) WHERE is_origin_profile;


--
-- Name: person_profile_supersession_successor_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX person_profile_supersession_successor_idx ON public.person_profile_supersession USING btree (successor_profile_id);


--
-- Name: raw_hit_dedupe_hash_uniq; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX raw_hit_dedupe_hash_uniq ON public.raw_hit USING btree (dedupe_hash);


--
-- Name: raw_hit_dedupe_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX raw_hit_dedupe_idx ON public.raw_hit USING btree (dedupe_hash);


--
-- Name: raw_hit_retention_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX raw_hit_retention_idx ON public.raw_hit USING btree (dnt_class, fetched_at);


--
-- Name: raw_hit_upstream_revision_uq; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX raw_hit_upstream_revision_uq ON public.raw_hit USING btree (feed_id, upstream_event_id, upstream_revision_id) WHERE (upstream_event_id IS NOT NULL);


--
-- Name: recorded_feed_one_child_uq; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX recorded_feed_one_child_uq ON public.recorded_feed_revision USING btree (feed_id, upstream_event_id, supersedes_revision_id) WHERE (supersedes_revision_id IS NOT NULL);


--
-- Name: recorded_feed_one_root_uq; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX recorded_feed_one_root_uq ON public.recorded_feed_revision USING btree (feed_id, upstream_event_id) WHERE (operation = 'upsert'::text);


--
-- Name: recorded_feed_replay_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX recorded_feed_replay_idx ON public.recorded_feed_observation USING btree (replay_id, feed_id, upstream_event_id, upstream_revision_id, captured_at);


--
-- Name: render_evaluation_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX render_evaluation_idx ON public.render USING btree (evaluation_run_id) WHERE (evaluation_run_id IS NOT NULL);


--
-- Name: render_gate_proof_evaluation_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX render_gate_proof_evaluation_idx ON public.render_gate_proof USING btree (evaluation_run_id) WHERE (evaluation_run_id IS NOT NULL);


--
-- Name: research_claim_run_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX research_claim_run_idx ON public.research_claim USING btree (run_id, claim_seq);


--
-- Name: research_evidence_event_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX research_evidence_event_idx ON public.research_evidence_record USING btree (underlying_event_key) WHERE (underlying_event_key IS NOT NULL);


--
-- Name: research_evidence_household_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX research_evidence_household_idx ON public.research_evidence_record USING btree (household_id, category, recorded_at, record_id);


--
-- Name: research_evidence_institution_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX research_evidence_institution_idx ON public.research_evidence_record USING btree (household_id, institution_key) WHERE (institution_key IS NOT NULL);


--
-- Name: research_evidence_person_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX research_evidence_person_idx ON public.research_evidence_record USING btree (household_id, person_id, recorded_at, record_id) WHERE (person_id IS NOT NULL);


--
-- Name: research_evidence_personal_bridge_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX research_evidence_personal_bridge_idx ON public.research_evidence_record USING btree (household_id, amount_kind, record_id) WHERE personal_bridge_supported;


--
-- Name: research_evidence_proposition_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX research_evidence_proposition_idx ON public.research_evidence_record USING btree (proposition_key) WHERE (proposition_key IS NOT NULL);


--
-- Name: research_evidence_region_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX research_evidence_region_idx ON public.research_evidence_record USING btree (household_id, region_key) WHERE (region_key IS NOT NULL);


--
-- Name: research_evidence_subtype_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX research_evidence_subtype_idx ON public.research_evidence_record USING btree (household_id, record_subtype) WHERE (record_subtype IS NOT NULL);


--
-- Name: research_identity_subject_latest_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX research_identity_subject_latest_idx ON public.research_identity_subject USING btree (person_id, confirmation_seq DESC);


--
-- Name: research_run_deed_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX research_run_deed_idx ON public.research_run USING btree (deed_id, call_site);


--
-- Name: research_run_evaluation_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX research_run_evaluation_idx ON public.research_run USING btree (evaluation_run_id) WHERE (evaluation_run_id IS NOT NULL);


--
-- Name: research_run_household_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX research_run_household_idx ON public.research_run USING btree (household_id, call_site);


--
-- Name: research_run_latest_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX research_run_latest_idx ON public.research_run USING btree (household_id, call_site, completed_at DESC NULLS LAST);


--
-- Name: research_run_profile_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX research_run_profile_idx ON public.research_run USING btree (profile_id, call_site, completed_at DESC NULLS LAST);


--
-- Name: run_state_latest_attempt_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX run_state_latest_attempt_idx ON public.run_state USING btree (run_id, record_id, stage, attempt_seq DESC);


--
-- Name: score_evaluation_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX score_evaluation_idx ON public.score USING btree (evaluation_run_id) WHERE (evaluation_run_id IS NOT NULL);


--
-- Name: score_household_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX score_household_idx ON public.score USING btree (household_id, computed_at DESC);


--
-- Name: slot_household_name_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX slot_household_name_idx ON public.slot USING btree (household_id, slot_name, person_id);


--
-- Name: source_record_assignment_latest_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX source_record_assignment_latest_idx ON public.source_record_assignment USING btree (source_kind, upstream_id, assignment_seq DESC);


--
-- Name: source_record_person_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX source_record_person_idx ON public.source_record USING btree (person_id);


--
-- Name: territorial_deed_recorded_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX territorial_deed_recorded_idx ON public.territorial_deed USING btree (recorded_on, municipality);


--
-- Name: territorial_deed_vault_retention_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX territorial_deed_vault_retention_idx ON public.territorial_deed USING btree (ingested_at) WHERE (vault_deleted_at IS NULL);


--
-- Name: training_refusal_spec_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX training_refusal_spec_idx ON public.training_refusal USING btree (spec_ref, refusal_id);


--
-- Name: activation_gate_evidence activation_gate_audit_trg; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER activation_gate_audit_trg AFTER INSERT ON public.activation_gate_evidence FOR EACH ROW EXECUTE FUNCTION public.activation_audit_insert();


--
-- Name: activation_gate_evidence activation_gate_before_insert_trg; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER activation_gate_before_insert_trg BEFORE INSERT ON public.activation_gate_evidence FOR EACH ROW EXECUTE FUNCTION public.activation_gate_before_insert();


--
-- Name: activation_gate_evidence activation_gate_immutable_trg; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER activation_gate_immutable_trg BEFORE DELETE OR UPDATE ON public.activation_gate_evidence FOR EACH ROW EXECUTE FUNCTION public.activation_history_immutable();


--
-- Name: activation_transition activation_transition_audit_trg; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER activation_transition_audit_trg AFTER INSERT ON public.activation_transition FOR EACH ROW EXECUTE FUNCTION public.activation_audit_insert();


--
-- Name: activation_transition activation_transition_before_insert_trg; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER activation_transition_before_insert_trg BEFORE INSERT ON public.activation_transition FOR EACH ROW EXECUTE FUNCTION public.activation_transition_before_insert();


--
-- Name: activation_transition activation_transition_immutable_trg; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER activation_transition_immutable_trg BEFORE DELETE OR UPDATE ON public.activation_transition FOR EACH ROW EXECUTE FUNCTION public.activation_history_immutable();


--
-- Name: outcome_appearance appearance_immutable_trg; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER appearance_immutable_trg BEFORE DELETE OR UPDATE ON public.outcome_appearance FOR EACH ROW EXECUTE FUNCTION public.appearance_immutable();


--
-- Name: fact_source_record audit_fact_source_record_trg; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER audit_fact_source_record_trg AFTER INSERT ON public.fact_source_record FOR EACH ROW EXECUTE FUNCTION public.audit_identity_repair_write();


--
-- Name: fact audit_fact_trg; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER audit_fact_trg AFTER INSERT OR UPDATE ON public.fact FOR EACH ROW EXECUTE FUNCTION public.audit_write();


--
-- Name: household audit_household_trg; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER audit_household_trg AFTER INSERT OR UPDATE ON public.household FOR EACH ROW EXECUTE FUNCTION public.audit_write();


--
-- Name: identity_fact_assignment audit_identity_fact_assignment_trg; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER audit_identity_fact_assignment_trg AFTER INSERT ON public.identity_fact_assignment FOR EACH ROW EXECUTE FUNCTION public.audit_identity_repair_write();


--
-- Name: identity_hold audit_identity_hold_close_trg; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER audit_identity_hold_close_trg AFTER UPDATE ON public.identity_hold FOR EACH ROW WHEN (((old.status = 'open'::text) AND (new.status = 'closed'::text))) EXECUTE FUNCTION public.audit_identity_hold_transition();


--
-- Name: identity_hold audit_identity_hold_trg; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER audit_identity_hold_trg AFTER INSERT ON public.identity_hold FOR EACH ROW EXECUTE FUNCTION public.audit_identity_spine_write();


--
-- Name: identity_slot_assignment audit_identity_slot_assignment_trg; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER audit_identity_slot_assignment_trg AFTER INSERT ON public.identity_slot_assignment FOR EACH ROW EXECUTE FUNCTION public.audit_identity_repair_write();


--
-- Name: person audit_identity_tombstone_transition_trg; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER audit_identity_tombstone_transition_trg AFTER UPDATE OF identity_tombstone_for ON public.person FOR EACH ROW WHEN ((old.identity_tombstone_for IS DISTINCT FROM new.identity_tombstone_for)) EXECUTE FUNCTION public.audit_identity_tombstone_transition();


--
-- Name: merge_decision audit_merge_decision_trg; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER audit_merge_decision_trg AFTER INSERT ON public.merge_decision FOR EACH ROW EXECUTE FUNCTION public.audit_identity_spine_write();


--
-- Name: person audit_person_trg; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER audit_person_trg AFTER INSERT OR UPDATE ON public.person FOR EACH ROW EXECUTE FUNCTION public.audit_write();


--
-- Name: render audit_render_trg; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER audit_render_trg AFTER INSERT OR UPDATE ON public.render FOR EACH ROW EXECUTE FUNCTION public.audit_write();


--
-- Name: research_identity_subject audit_research_identity_subject_trg; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER audit_research_identity_subject_trg AFTER INSERT ON public.research_identity_subject FOR EACH ROW EXECUTE FUNCTION public.audit_identity_repair_write();


--
-- Name: research_run audit_research_run_trg; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER audit_research_run_trg AFTER INSERT OR UPDATE ON public.research_run FOR EACH ROW EXECUTE FUNCTION public.audit_write();


--
-- Name: slot audit_slot_trg; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER audit_slot_trg AFTER INSERT OR UPDATE ON public.slot FOR EACH ROW EXECUTE FUNCTION public.audit_write();


--
-- Name: source_record_assignment audit_source_record_assignment_trg; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER audit_source_record_assignment_trg AFTER INSERT ON public.source_record_assignment FOR EACH ROW EXECUTE FUNCTION public.audit_identity_repair_write();


--
-- Name: source_record audit_source_record_trg; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER audit_source_record_trg AFTER INSERT ON public.source_record FOR EACH ROW EXECUTE FUNCTION public.audit_identity_spine_write();


--
-- Name: territorial_deed audit_territorial_deed_trg; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER audit_territorial_deed_trg AFTER INSERT OR UPDATE ON public.territorial_deed FOR EACH ROW EXECUTE FUNCTION public.audit_territorial_deed_write();


--
-- Name: backtest_candidate_model_version backtest_candidate_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER backtest_candidate_immutable BEFORE DELETE OR UPDATE ON public.backtest_candidate_model_version FOR EACH ROW EXECUTE FUNCTION public.backtest_history_immutable();


--
-- Name: backtest_cohort_spec backtest_cohort_spec_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER backtest_cohort_spec_immutable BEFORE DELETE OR UPDATE ON public.backtest_cohort_spec FOR EACH ROW EXECUTE FUNCTION public.backtest_history_immutable();


--
-- Name: backtest_label_exclusion backtest_label_exclusion_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER backtest_label_exclusion_immutable BEFORE DELETE OR UPDATE ON public.backtest_label_exclusion FOR EACH ROW EXECUTE FUNCTION public.backtest_history_immutable();


--
-- Name: backtest_label_record backtest_label_record_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER backtest_label_record_immutable BEFORE DELETE OR UPDATE ON public.backtest_label_record FOR EACH ROW EXECUTE FUNCTION public.backtest_history_immutable();


--
-- Name: backtest_run backtest_run_no_delete; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER backtest_run_no_delete BEFORE DELETE ON public.backtest_run FOR EACH ROW EXECUTE FUNCTION public.backtest_run_delete_refused();


--
-- Name: backtest_snapshot_manifest backtest_snapshot_manifest_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER backtest_snapshot_manifest_immutable BEFORE DELETE OR UPDATE ON public.backtest_snapshot_manifest FOR EACH ROW EXECUTE FUNCTION public.backtest_history_immutable();


--
-- Name: backtest_variant_result backtest_variant_result_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER backtest_variant_result_immutable BEFORE DELETE OR UPDATE ON public.backtest_variant_result FOR EACH ROW EXECUTE FUNCTION public.backtest_history_immutable();


--
-- Name: candidate_admission_history candidate_admission_history_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER candidate_admission_history_immutable BEFORE DELETE OR UPDATE ON public.candidate_admission_history FOR EACH ROW EXECUTE FUNCTION public.first_party_history_immutable();


--
-- Name: candidate_queue candidate_queue_enforce_cooldown_trg; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER candidate_queue_enforce_cooldown_trg BEFORE INSERT ON public.candidate_queue FOR EACH ROW EXECUTE FUNCTION public.candidate_queue_enforce_cooldown();


--
-- Name: candidate_queue candidate_queue_profile_owner_trg; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER candidate_queue_profile_owner_trg BEFORE INSERT OR UPDATE OF household_id, person_id, triggering_profile_id ON public.candidate_queue FOR EACH ROW EXECUTE FUNCTION public.candidate_queue_profile_owner();


--
-- Name: canonical_apply_quarantine canonical_apply_quarantine_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER canonical_apply_quarantine_immutable BEFORE DELETE OR UPDATE ON public.canonical_apply_quarantine FOR EACH ROW EXECUTE FUNCTION public.first_party_history_immutable();


--
-- Name: canonical_apply canonical_apply_transition_guard_trg; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER canonical_apply_transition_guard_trg BEFORE UPDATE ON public.canonical_apply FOR EACH ROW EXECUTE FUNCTION public.first_party_apply_transition_guard();


--
-- Name: canonical_binding_approval canonical_binding_approval_guard_trg; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER canonical_binding_approval_guard_trg BEFORE INSERT ON public.canonical_binding_approval FOR EACH ROW EXECUTE FUNCTION public.canonical_binding_approval_guard();


--
-- Name: canonical_binding_approval canonical_binding_approval_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER canonical_binding_approval_immutable BEFORE DELETE OR UPDATE ON public.canonical_binding_approval FOR EACH ROW EXECUTE FUNCTION public.first_party_history_immutable();


--
-- Name: canonical_event_revision canonical_event_revision_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER canonical_event_revision_immutable BEFORE DELETE OR UPDATE ON public.canonical_event_revision FOR EACH ROW EXECUTE FUNCTION public.first_party_history_immutable();


--
-- Name: canonical_first_party_event canonical_first_party_event_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER canonical_first_party_event_immutable BEFORE DELETE OR UPDATE ON public.canonical_first_party_event FOR EACH ROW EXECUTE FUNCTION public.first_party_history_immutable();


--
-- Name: canonical_mapping_binding canonical_mapping_binding_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER canonical_mapping_binding_immutable BEFORE DELETE OR UPDATE ON public.canonical_mapping_binding FOR EACH ROW EXECUTE FUNCTION public.first_party_history_immutable();


--
-- Name: canonical_revision_observation canonical_revision_observation_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER canonical_revision_observation_immutable BEFORE DELETE OR UPDATE ON public.canonical_revision_observation FOR EACH ROW EXECUTE FUNCTION public.first_party_history_immutable();


--
-- Name: captured_artifact captured_artifact_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER captured_artifact_immutable BEFORE DELETE OR UPDATE ON public.captured_artifact FOR EACH ROW EXECUTE FUNCTION public.source_chassis_history_immutable();


--
-- Name: delivery_receipt delivery_receipt_audit; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER delivery_receipt_audit AFTER INSERT OR UPDATE ON public.delivery_receipt FOR EACH ROW EXECUTE FUNCTION public.audit_delivery_receipt_write();


--
-- Name: detector_decision_dependency detector_decision_dependency_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER detector_decision_dependency_immutable BEFORE DELETE OR UPDATE ON public.detector_decision_dependency FOR EACH ROW EXECUTE FUNCTION public.first_party_history_immutable();


--
-- Name: detector_decision detector_decision_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER detector_decision_immutable BEFORE DELETE OR UPDATE ON public.detector_decision FOR EACH ROW EXECUTE FUNCTION public.first_party_history_immutable();


--
-- Name: detector_policy detector_policy_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER detector_policy_immutable BEFORE DELETE OR UPDATE ON public.detector_policy FOR EACH ROW EXECUTE FUNCTION public.first_party_history_immutable();


--
-- Name: entity_route_evidence entity_route_evidence_audit; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER entity_route_evidence_audit AFTER INSERT OR UPDATE ON public.entity_route_evidence FOR EACH ROW EXECUTE FUNCTION public.audit_entity_route_evidence_write();


--
-- Name: evaluation_artifact_lineage evaluation_artifact_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER evaluation_artifact_immutable BEFORE DELETE OR UPDATE ON public.evaluation_artifact_lineage FOR EACH ROW EXECUTE FUNCTION public.evaluation_immutable_row();


--
-- Name: evaluation_comparison evaluation_comparison_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER evaluation_comparison_immutable BEFORE DELETE OR UPDATE ON public.evaluation_comparison FOR EACH ROW EXECUTE FUNCTION public.evaluation_immutable_row();


--
-- Name: evaluation_comparison_membership evaluation_comparison_membership_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER evaluation_comparison_membership_immutable BEFORE DELETE OR UPDATE ON public.evaluation_comparison_membership FOR EACH ROW EXECUTE FUNCTION public.evaluation_immutable_row();


--
-- Name: evaluation_correction_link evaluation_correction_link_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER evaluation_correction_link_immutable BEFORE DELETE OR UPDATE ON public.evaluation_correction_link FOR EACH ROW EXECUTE FUNCTION public.evaluation_immutable_row();


--
-- Name: evaluation_correction_link evaluation_correction_link_ownership_check; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER evaluation_correction_link_ownership_check BEFORE INSERT ON public.evaluation_correction_link FOR EACH ROW EXECUTE FUNCTION public.evaluation_correction_link_ownership();


--
-- Name: evaluation_experiment_membership evaluation_experiment_membership_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER evaluation_experiment_membership_immutable BEFORE DELETE OR UPDATE ON public.evaluation_experiment_membership FOR EACH ROW EXECUTE FUNCTION public.evaluation_immutable_row();


--
-- Name: evaluation_feedback evaluation_feedback_no_update; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER evaluation_feedback_no_update BEFORE DELETE OR UPDATE ON public.evaluation_feedback FOR EACH ROW EXECUTE FUNCTION public.evaluation_feedback_append_only();


--
-- Name: evaluation_feedback evaluation_feedback_shape_check; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER evaluation_feedback_shape_check BEFORE INSERT ON public.evaluation_feedback FOR EACH ROW EXECUTE FUNCTION public.evaluation_feedback_shape();


--
-- Name: evaluation_golden_case_link evaluation_golden_case_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER evaluation_golden_case_immutable BEFORE DELETE OR UPDATE ON public.evaluation_golden_case_link FOR EACH ROW EXECUTE FUNCTION public.evaluation_immutable_row();


--
-- Name: evaluation_job evaluation_job_candidate_seed_guard_trg; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER evaluation_job_candidate_seed_guard_trg BEFORE INSERT OR UPDATE OF run_id, candidate_effect_id ON public.evaluation_job FOR EACH ROW EXECUTE FUNCTION public.evaluation_job_candidate_seed_guard();


--
-- Name: evaluation_job_event evaluation_job_event_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER evaluation_job_event_immutable BEFORE DELETE OR UPDATE ON public.evaluation_job_event FOR EACH ROW EXECUTE FUNCTION public.evaluation_immutable_row();


--
-- Name: evaluation_job evaluation_job_state_machine; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER evaluation_job_state_machine BEFORE UPDATE ON public.evaluation_job FOR EACH ROW EXECUTE FUNCTION public.evaluation_job_legal_transition();


--
-- Name: evaluation_provider_call evaluation_provider_call_state_machine; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER evaluation_provider_call_state_machine BEFORE DELETE OR UPDATE ON public.evaluation_provider_call FOR EACH ROW EXECUTE FUNCTION public.evaluation_provider_call_transition();


--
-- Name: evaluation_quality_cohort evaluation_quality_cohort_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER evaluation_quality_cohort_immutable BEFORE DELETE OR UPDATE ON public.evaluation_quality_cohort FOR EACH ROW EXECUTE FUNCTION public.evaluation_immutable_row();


--
-- Name: evaluation_quality_cohort_membership evaluation_quality_cohort_membership_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER evaluation_quality_cohort_membership_immutable BEFORE DELETE OR UPDATE ON public.evaluation_quality_cohort_membership FOR EACH ROW EXECUTE FUNCTION public.evaluation_immutable_row();


--
-- Name: evaluation_quality_metric evaluation_quality_metric_exact_cohort; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER evaluation_quality_metric_exact_cohort BEFORE INSERT ON public.evaluation_quality_metric FOR EACH ROW EXECUTE FUNCTION public.evaluation_quality_metric_membership();


--
-- Name: evaluation_quality_metric evaluation_quality_metric_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER evaluation_quality_metric_immutable BEFORE DELETE OR UPDATE ON public.evaluation_quality_metric FOR EACH ROW EXECUTE FUNCTION public.evaluation_immutable_row();


--
-- Name: evaluation_rubric_version evaluation_rubric_version_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER evaluation_rubric_version_immutable BEFORE DELETE OR UPDATE ON public.evaluation_rubric_version FOR EACH ROW EXECUTE FUNCTION public.evaluation_immutable_row();


--
-- Name: evaluation_run evaluation_run_same_subject; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER evaluation_run_same_subject BEFORE INSERT OR UPDATE OF seed_revision_id, experiment_id ON public.evaluation_run FOR EACH ROW EXECUTE FUNCTION public.evaluation_same_subject();


--
-- Name: evaluation_run evaluation_run_state_machine; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER evaluation_run_state_machine BEFORE UPDATE ON public.evaluation_run FOR EACH ROW EXECUTE FUNCTION public.evaluation_run_legal_transition();


--
-- Name: evaluation_run evaluation_run_terminal_event_required; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER evaluation_run_terminal_event_required BEFORE UPDATE OF state ON public.evaluation_run FOR EACH ROW WHEN ((old.state IS DISTINCT FROM new.state)) EXECUTE FUNCTION public.evaluation_run_requires_terminal_job_event();


--
-- Name: evaluation_seed_revision evaluation_seed_candidate_admission_guard_trg; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER evaluation_seed_candidate_admission_guard_trg BEFORE INSERT OR UPDATE OF candidate_effect_id ON public.evaluation_seed_revision FOR EACH ROW EXECUTE FUNCTION public.evaluation_seed_candidate_admission_guard();


--
-- Name: evaluation_seed_revision evaluation_seed_no_update; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER evaluation_seed_no_update BEFORE DELETE OR UPDATE ON public.evaluation_seed_revision FOR EACH ROW EXECUTE FUNCTION public.evaluation_seed_immutable();


--
-- Name: evaluation_seed_revision evaluation_seed_revision_chain_check; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER evaluation_seed_revision_chain_check BEFORE INSERT ON public.evaluation_seed_revision FOR EACH ROW EXECUTE FUNCTION public.evaluation_seed_revision_chain();


--
-- Name: evaluation_stage_event evaluation_stage_event_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER evaluation_stage_event_immutable BEFORE DELETE OR UPDATE ON public.evaluation_stage_event FOR EACH ROW EXECUTE FUNCTION public.evaluation_immutable_row();


--
-- Name: exploration_appearance_link exploration_appearance_link_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER exploration_appearance_link_immutable BEFORE DELETE OR UPDATE ON public.exploration_appearance_link FOR EACH ROW EXECUTE FUNCTION public.learning_history_immutable();


--
-- Name: exploration_cohort exploration_cohort_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER exploration_cohort_immutable BEFORE DELETE OR UPDATE ON public.exploration_cohort FOR EACH ROW EXECUTE FUNCTION public.learning_history_immutable();


--
-- Name: fact fact_no_overwrite_trg; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER fact_no_overwrite_trg BEFORE UPDATE ON public.fact FOR EACH ROW EXECUTE FUNCTION public.fact_no_overwrite();


--
-- Name: fact fact_normalize_dates_trg; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER fact_normalize_dates_trg BEFORE INSERT ON public.fact FOR EACH ROW EXECUTE FUNCTION public.fact_normalize_dates();


--
-- Name: fact fact_reject_dnt_trg; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER fact_reject_dnt_trg BEFORE INSERT OR UPDATE ON public.fact FOR EACH ROW EXECUTE FUNCTION public.fact_reject_dnt();


--
-- Name: family_relationship_fact family_relationship_fact_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER family_relationship_fact_immutable BEFORE DELETE OR UPDATE ON public.family_relationship_fact FOR EACH ROW EXECUTE FUNCTION public.first_party_history_immutable();


--
-- Name: family_relationship_hold family_relationship_hold_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER family_relationship_hold_immutable BEFORE DELETE OR UPDATE ON public.family_relationship_hold FOR EACH ROW EXECUTE FUNCTION public.first_party_history_immutable();


--
-- Name: family_relationship_fact family_relationship_research_write_guard; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER family_relationship_research_write_guard BEFORE INSERT ON public.family_relationship_fact FOR EACH ROW EXECUTE FUNCTION public.family_relationship_research_guard();


--
-- Name: fastlane_health fastlane_health_audit; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER fastlane_health_audit AFTER INSERT OR UPDATE ON public.fastlane_health FOR EACH ROW EXECUTE FUNCTION public.audit_fastlane_health_write();


--
-- Name: fastlane_processing fastlane_processing_audit; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER fastlane_processing_audit AFTER INSERT OR UPDATE ON public.fastlane_processing FOR EACH ROW EXECUTE FUNCTION public.audit_fastlane_processing_write();


--
-- Name: feed_certification feed_certification_array_shape; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER feed_certification_array_shape BEFORE INSERT ON public.feed_certification FOR EACH ROW EXECUTE FUNCTION public.phase88_validate_arrays();


--
-- Name: feed_certification feed_certification_audit; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER feed_certification_audit AFTER INSERT ON public.feed_certification FOR EACH ROW EXECUTE FUNCTION public.phase88_audit_insert();


--
-- Name: feed_certification feed_certification_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER feed_certification_immutable BEFORE DELETE OR UPDATE ON public.feed_certification FOR EACH ROW EXECUTE FUNCTION public.phase88_append_only();


--
-- Name: feed_quality_report feed_quality_report_array_shape; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER feed_quality_report_array_shape BEFORE INSERT ON public.feed_quality_report FOR EACH ROW EXECUTE FUNCTION public.phase88_validate_arrays();


--
-- Name: feed_quality_report feed_quality_report_audit; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER feed_quality_report_audit AFTER INSERT ON public.feed_quality_report FOR EACH ROW EXECUTE FUNCTION public.phase88_audit_insert();


--
-- Name: feed_quality_report feed_quality_report_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER feed_quality_report_immutable BEFORE DELETE OR UPDATE ON public.feed_quality_report FOR EACH ROW EXECUTE FUNCTION public.phase88_append_only();


--
-- Name: feed_timing_sample feed_timing_sample_audit; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER feed_timing_sample_audit AFTER INSERT ON public.feed_timing_sample FOR EACH ROW EXECUTE FUNCTION public.phase88_audit_insert();


--
-- Name: feed_timing_sample feed_timing_sample_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER feed_timing_sample_immutable BEFORE DELETE OR UPDATE ON public.feed_timing_sample FOR EACH ROW EXECUTE FUNCTION public.phase88_append_only();


--
-- Name: first_party_fact_projection first_party_fact_projection_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER first_party_fact_projection_immutable BEFORE DELETE OR UPDATE ON public.first_party_fact_projection FOR EACH ROW EXECUTE FUNCTION public.first_party_history_immutable();


--
-- Name: first_party_source_registration first_party_source_registration_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER first_party_source_registration_immutable BEFORE DELETE OR UPDATE ON public.first_party_source_registration FOR EACH ROW EXECUTE FUNCTION public.first_party_history_immutable();


--
-- Name: first_party_subject_assignment first_party_subject_assignment_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER first_party_subject_assignment_immutable BEFORE DELETE OR UPDATE ON public.first_party_subject_assignment FOR EACH ROW EXECUTE FUNCTION public.first_party_history_immutable();


--
-- Name: first_party_subject_node first_party_subject_node_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER first_party_subject_node_immutable BEFORE DELETE OR UPDATE ON public.first_party_subject_node FOR EACH ROW EXECUTE FUNCTION public.first_party_history_immutable();


--
-- Name: first_party_suppression_decision first_party_suppression_decision_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER first_party_suppression_decision_immutable BEFORE DELETE OR UPDATE ON public.first_party_suppression_decision FOR EACH ROW EXECUTE FUNCTION public.first_party_history_immutable();


--
-- Name: graph_core_edge graph_core_edge_copresence_guard; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER graph_core_edge_copresence_guard BEFORE INSERT OR UPDATE ON public.graph_core_edge FOR EACH ROW EXECUTE FUNCTION public.graph_copresence_guard();


--
-- Name: graph_edge_history graph_edge_history_no_delete; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER graph_edge_history_no_delete BEFORE DELETE ON public.graph_edge_history FOR EACH ROW EXECUTE FUNCTION public.graph_history_immutable();


--
-- Name: graph_edge_history graph_edge_history_no_update; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER graph_edge_history_no_update BEFORE UPDATE ON public.graph_edge_history FOR EACH ROW EXECUTE FUNCTION public.graph_history_immutable();


--
-- Name: graph_rebuild_receipt graph_rebuild_receipt_no_delete; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER graph_rebuild_receipt_no_delete BEFORE DELETE ON public.graph_rebuild_receipt FOR EACH ROW EXECUTE FUNCTION public.graph_history_immutable();


--
-- Name: graph_rebuild_receipt graph_rebuild_receipt_no_update; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER graph_rebuild_receipt_no_update BEFORE UPDATE ON public.graph_rebuild_receipt FOR EACH ROW EXECUTE FUNCTION public.graph_history_immutable();


--
-- Name: identity_hold guard_identity_hold_transition_trg; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER guard_identity_hold_transition_trg BEFORE UPDATE ON public.identity_hold FOR EACH ROW EXECUTE FUNCTION public.guard_identity_hold_transition();


--
-- Name: person guard_identity_tombstone_transition_trg; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER guard_identity_tombstone_transition_trg BEFORE UPDATE OF identity_tombstone_for ON public.person FOR EACH ROW EXECUTE FUNCTION public.guard_identity_tombstone_transition();


--
-- Name: household_projection_receipt household_projection_receipt_immutable_trg; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER household_projection_receipt_immutable_trg BEFORE DELETE OR UPDATE ON public.household_projection_receipt FOR EACH ROW EXECUTE FUNCTION public.household_projection_append_only();


--
-- Name: household_projection_slot household_projection_slot_immutable_trg; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER household_projection_slot_immutable_trg BEFORE DELETE OR UPDATE ON public.household_projection_slot FOR EACH ROW EXECUTE FUNCTION public.household_projection_append_only();


--
-- Name: identity_link_hold identity_link_hold_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER identity_link_hold_immutable BEFORE DELETE OR UPDATE ON public.identity_link_hold FOR EACH ROW EXECUTE FUNCTION public.identity_link_history_immutable();


--
-- Name: identity_link_record_outcome identity_link_outcome_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER identity_link_outcome_immutable BEFORE DELETE OR UPDATE ON public.identity_link_record_outcome FOR EACH ROW EXECUTE FUNCTION public.identity_link_history_immutable();


--
-- Name: identity_link_proposal identity_link_proposal_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER identity_link_proposal_immutable BEFORE DELETE OR UPDATE ON public.identity_link_proposal FOR EACH ROW EXECUTE FUNCTION public.identity_link_history_immutable();


--
-- Name: identity_link_record identity_link_record_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER identity_link_record_immutable BEFORE DELETE OR UPDATE ON public.identity_link_record FOR EACH ROW EXECUTE FUNCTION public.identity_link_history_immutable();


--
-- Name: identity_link_resolution identity_link_resolution_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER identity_link_resolution_immutable BEFORE DELETE OR UPDATE ON public.identity_link_resolution FOR EACH ROW EXECUTE FUNCTION public.identity_link_history_immutable();


--
-- Name: identity_link_token identity_link_token_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER identity_link_token_immutable BEFORE DELETE OR UPDATE ON public.identity_link_token FOR EACH ROW EXECUTE FUNCTION public.identity_link_history_immutable();


--
-- Name: identity_slot_assignment identity_slot_assignment_fact_owner_trg; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER identity_slot_assignment_fact_owner_trg BEFORE INSERT ON public.identity_slot_assignment FOR EACH ROW EXECUTE FUNCTION public.identity_slot_assignment_fact_owner();


--
-- Name: fact_source_record immutable_fact_source_record_trg; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER immutable_fact_source_record_trg BEFORE DELETE OR UPDATE ON public.fact_source_record FOR EACH ROW EXECUTE FUNCTION public.reject_identity_repair_mutation();


--
-- Name: identity_fact_assignment immutable_identity_fact_assignment_trg; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER immutable_identity_fact_assignment_trg BEFORE DELETE OR UPDATE ON public.identity_fact_assignment FOR EACH ROW EXECUTE FUNCTION public.reject_identity_repair_mutation();


--
-- Name: identity_slot_assignment immutable_identity_slot_assignment_trg; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER immutable_identity_slot_assignment_trg BEFORE DELETE OR UPDATE ON public.identity_slot_assignment FOR EACH ROW EXECUTE FUNCTION public.reject_identity_repair_mutation();


--
-- Name: research_identity_subject immutable_research_identity_subject_trg; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER immutable_research_identity_subject_trg BEFORE DELETE OR UPDATE ON public.research_identity_subject FOR EACH ROW EXECUTE FUNCTION public.reject_identity_repair_mutation();


--
-- Name: source_record_assignment immutable_source_record_assignment_trg; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER immutable_source_record_assignment_trg BEFORE DELETE OR UPDATE ON public.source_record_assignment FOR EACH ROW EXECUTE FUNCTION public.reject_identity_repair_mutation();


--
-- Name: learning_candidate_version learning_candidate_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER learning_candidate_immutable BEFORE DELETE OR UPDATE ON public.learning_candidate_version FOR EACH ROW EXECUTE FUNCTION public.learning_history_immutable();


--
-- Name: merge_decision merge_decision_immutable_trg; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER merge_decision_immutable_trg BEFORE DELETE OR UPDATE ON public.merge_decision FOR EACH ROW EXECUTE FUNCTION public.identity_provenance_no_mutation();


--
-- Name: model_promotion_event model_promotion_event_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER model_promotion_event_immutable BEFORE DELETE OR UPDATE ON public.model_promotion_event FOR EACH ROW EXECUTE FUNCTION public.learning_history_immutable();


--
-- Name: operational_alert_evaluation operational_alert_no_update; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER operational_alert_no_update BEFORE DELETE OR UPDATE ON public.operational_alert_evaluation FOR EACH ROW EXECUTE FUNCTION public.operational_history_immutable();


--
-- Name: operational_drill_receipt operational_drill_no_update; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER operational_drill_no_update BEFORE DELETE OR UPDATE ON public.operational_drill_receipt FOR EACH ROW EXECUTE FUNCTION public.operational_history_immutable();


--
-- Name: operational_supervision_heartbeat operational_heartbeat_no_update; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER operational_heartbeat_no_update BEFORE DELETE OR UPDATE ON public.operational_supervision_heartbeat FOR EACH ROW EXECUTE FUNCTION public.operational_history_immutable();


--
-- Name: operational_stage_success operational_stage_no_update; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER operational_stage_no_update BEFORE DELETE OR UPDATE ON public.operational_stage_success FOR EACH ROW EXECUTE FUNCTION public.operational_history_immutable();


--
-- Name: outcome_batch_spec outcome_batch_spec_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER outcome_batch_spec_immutable BEFORE DELETE OR UPDATE ON public.outcome_batch_spec FOR EACH ROW EXECUTE FUNCTION public.learning_history_immutable();


--
-- Name: person_profile person_profile_adopt_preprofile_slots_trg; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER person_profile_adopt_preprofile_slots_trg BEFORE INSERT ON public.person_profile FOR EACH ROW EXECUTE FUNCTION public.person_profile_adopt_preprofile_slots();


--
-- Name: person_profile person_profile_immutable_trg; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER person_profile_immutable_trg BEFORE UPDATE ON public.person_profile FOR EACH ROW EXECUTE FUNCTION public.person_profile_immutable();


--
-- Name: person_profile person_profile_no_delete_trg; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER person_profile_no_delete_trg BEFORE DELETE ON public.person_profile FOR EACH ROW EXECUTE FUNCTION public.person_profile_no_delete();


--
-- Name: person_profile person_profile_seed_slots_trg; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER person_profile_seed_slots_trg AFTER INSERT ON public.person_profile FOR EACH ROW EXECUTE FUNCTION public.person_profile_seed_slots();


--
-- Name: person_profile_supersession person_profile_supersession_immutable_trg; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER person_profile_supersession_immutable_trg BEFORE DELETE OR UPDATE ON public.person_profile_supersession FOR EACH ROW EXECUTE FUNCTION public.person_profile_supersession_append_only();


--
-- Name: canonical_event_revision phase817_canonical_family_projection_trg; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER phase817_canonical_family_projection_trg AFTER INSERT ON public.canonical_event_revision FOR EACH ROW EXECUTE FUNCTION public.phase817_project_revision();


--
-- Name: first_party_subject_node phase817_subject_family_slots_trg; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER phase817_subject_family_slots_trg AFTER INSERT ON public.first_party_subject_node FOR EACH ROW EXECUTE FUNCTION public.phase817_seed_unknown_family_slots();


--
-- Name: phase85_behavior_mapping phase85_behavior_mapping_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER phase85_behavior_mapping_immutable BEFORE DELETE OR UPDATE ON public.phase85_behavior_mapping FOR EACH ROW EXECUTE FUNCTION public.phase85_history_immutable();


--
-- Name: phase85_behavior_transition phase85_behavior_transition_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER phase85_behavior_transition_immutable BEFORE DELETE OR UPDATE ON public.phase85_behavior_transition FOR EACH ROW EXECUTE FUNCTION public.phase85_history_immutable();


--
-- Name: phase85_folio_entry phase85_folio_entry_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER phase85_folio_entry_immutable BEFORE DELETE OR UPDATE ON public.phase85_folio_entry FOR EACH ROW EXECUTE FUNCTION public.phase85_history_immutable();


--
-- Name: phase85_outcome_appearance phase85_outcome_appearance_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER phase85_outcome_appearance_immutable BEFORE DELETE OR UPDATE ON public.phase85_outcome_appearance FOR EACH ROW EXECUTE FUNCTION public.phase85_history_immutable();


--
-- Name: phase85_outcome_quarantine phase85_outcome_quarantine_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER phase85_outcome_quarantine_immutable BEFORE DELETE OR UPDATE ON public.phase85_outcome_quarantine FOR EACH ROW EXECUTE FUNCTION public.phase85_history_immutable();


--
-- Name: phase85_pretour_request phase85_pretour_request_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER phase85_pretour_request_immutable BEFORE DELETE OR UPDATE ON public.phase85_pretour_request FOR EACH ROW EXECUTE FUNCTION public.phase85_history_immutable();


--
-- Name: phase85_rate_decision phase85_rate_decision_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER phase85_rate_decision_immutable BEFORE DELETE OR UPDATE ON public.phase85_rate_decision FOR EACH ROW EXECUTE FUNCTION public.phase85_history_immutable();


--
-- Name: delivery_receipt phase85_receipt_delivery_guard; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER phase85_receipt_delivery_guard BEFORE INSERT OR UPDATE ON public.delivery_receipt FOR EACH ROW EXECUTE FUNCTION public.phase85_delivery_guard();


--
-- Name: render phase85_render_delivery_guard; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER phase85_render_delivery_guard BEFORE UPDATE OF status ON public.render FOR EACH ROW WHEN ((new.status = 'delivered'::public.render_status)) EXECUTE FUNCTION public.phase85_delivery_guard();


--
-- Name: recorded_feed_observation recorded_feed_observation_audit; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER recorded_feed_observation_audit AFTER INSERT ON public.recorded_feed_observation FOR EACH ROW EXECUTE FUNCTION public.phase88_audit_insert();


--
-- Name: recorded_feed_observation recorded_feed_observation_capture_shape; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER recorded_feed_observation_capture_shape BEFORE INSERT ON public.recorded_feed_observation FOR EACH ROW EXECUTE FUNCTION public.phase88_validate_arrays();


--
-- Name: recorded_feed_observation recorded_feed_observation_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER recorded_feed_observation_immutable BEFORE DELETE OR UPDATE ON public.recorded_feed_observation FOR EACH ROW EXECUTE FUNCTION public.phase88_append_only();


--
-- Name: recorded_feed_revision recorded_feed_revision_audit; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER recorded_feed_revision_audit AFTER INSERT ON public.recorded_feed_revision FOR EACH ROW EXECUTE FUNCTION public.phase88_audit_insert();


--
-- Name: recorded_feed_revision recorded_feed_revision_content_shape; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER recorded_feed_revision_content_shape BEFORE INSERT ON public.recorded_feed_revision FOR EACH ROW EXECUTE FUNCTION public.phase88_validate_arrays();


--
-- Name: recorded_feed_revision recorded_feed_revision_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER recorded_feed_revision_immutable BEFORE DELETE OR UPDATE ON public.recorded_feed_revision FOR EACH ROW EXECUTE FUNCTION public.phase88_append_only();


--
-- Name: render_gate_proof render_gate_proof_audit; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER render_gate_proof_audit AFTER INSERT OR UPDATE ON public.render_gate_proof FOR EACH ROW EXECUTE FUNCTION public.audit_render_gate_proof_write();


--
-- Name: render render_transition_legal_trg; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER render_transition_legal_trg BEFORE UPDATE ON public.render FOR EACH ROW EXECUTE FUNCTION public.render_transition_legal();


--
-- Name: research_run research_run_profile_owner_trg; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER research_run_profile_owner_trg BEFORE INSERT OR UPDATE OF household_id, profile_id, person_id ON public.research_run FOR EACH ROW EXECUTE FUNCTION public.research_run_profile_owner();


--
-- Name: shadow_comparison shadow_comparison_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER shadow_comparison_immutable BEFORE DELETE OR UPDATE ON public.shadow_comparison FOR EACH ROW EXECUTE FUNCTION public.learning_history_immutable();


--
-- Name: slot slot_born_unknown_trg; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER slot_born_unknown_trg BEFORE INSERT ON public.slot FOR EACH ROW EXECUTE FUNCTION public.slot_born_unknown();


--
-- Name: slot slot_monotone_trg; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER slot_monotone_trg BEFORE UPDATE ON public.slot FOR EACH ROW EXECUTE FUNCTION public.slot_monotone();


--
-- Name: slot slot_profile_fact_owner_trg; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER slot_profile_fact_owner_trg BEFORE INSERT OR UPDATE OF fact_ref ON public.slot FOR EACH ROW EXECUTE FUNCTION public.slot_profile_fact_owner();


--
-- Name: slot slot_superseded_profile_frozen_trg; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER slot_superseded_profile_frozen_trg BEFORE UPDATE OF state, fact_ref, resolved_by ON public.slot FOR EACH ROW EXECUTE FUNCTION public.slot_superseded_profile_frozen();


--
-- Name: smtp_drill_attempt smtp_drill_attempt_audit; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER smtp_drill_attempt_audit AFTER INSERT ON public.smtp_drill_attempt FOR EACH ROW EXECUTE FUNCTION public.phase88_audit_insert();


--
-- Name: smtp_drill_attempt smtp_drill_attempt_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER smtp_drill_attempt_immutable BEFORE DELETE OR UPDATE ON public.smtp_drill_attempt FOR EACH ROW EXECUTE FUNCTION public.phase88_append_only();


--
-- Name: smtp_drill_result smtp_drill_result_audit; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER smtp_drill_result_audit AFTER INSERT ON public.smtp_drill_result FOR EACH ROW EXECUTE FUNCTION public.phase88_audit_insert();


--
-- Name: smtp_drill_result smtp_drill_result_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER smtp_drill_result_immutable BEFORE DELETE OR UPDATE ON public.smtp_drill_result FOR EACH ROW EXECUTE FUNCTION public.phase88_append_only();


--
-- Name: smtp_drill_result smtp_drill_result_terminal_shape; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER smtp_drill_result_terminal_shape BEFORE INSERT ON public.smtp_drill_result FOR EACH ROW EXECUTE FUNCTION public.phase88_validate_arrays();


--
-- Name: source_checkpoint source_checkpoint_delete_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER source_checkpoint_delete_immutable BEFORE DELETE ON public.source_checkpoint FOR EACH ROW EXECUTE FUNCTION public.source_chassis_history_immutable();


--
-- Name: source_checkpoint source_checkpoint_guard_trg; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER source_checkpoint_guard_trg BEFORE INSERT OR UPDATE ON public.source_checkpoint FOR EACH ROW EXECUTE FUNCTION public.source_checkpoint_guard();


--
-- Name: source_mapping_approval source_mapping_approval_audit_trg; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER source_mapping_approval_audit_trg AFTER INSERT ON public.source_mapping_approval FOR EACH ROW EXECUTE FUNCTION public.source_mapping_approval_audit();


--
-- Name: source_mapping_approval source_mapping_approval_guard_trg; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER source_mapping_approval_guard_trg BEFORE INSERT ON public.source_mapping_approval FOR EACH ROW EXECUTE FUNCTION public.source_mapping_approval_guard();


--
-- Name: source_mapping_approval source_mapping_approval_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER source_mapping_approval_immutable BEFORE DELETE OR UPDATE ON public.source_mapping_approval FOR EACH ROW EXECUTE FUNCTION public.source_chassis_history_immutable();


--
-- Name: source_mapping_proposal source_mapping_proposal_audit_trg; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER source_mapping_proposal_audit_trg AFTER INSERT ON public.source_mapping_proposal FOR EACH ROW EXECUTE FUNCTION public.source_mapping_proposal_audit();


--
-- Name: source_mapping_proposal source_mapping_proposal_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER source_mapping_proposal_immutable BEFORE DELETE OR UPDATE ON public.source_mapping_proposal FOR EACH ROW EXECUTE FUNCTION public.source_chassis_history_immutable();


--
-- Name: source_observation source_observation_approved_mapping_guard_trg; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER source_observation_approved_mapping_guard_trg BEFORE INSERT ON public.source_observation FOR EACH ROW EXECUTE FUNCTION public.source_observation_approved_mapping_guard();


--
-- Name: source_observation source_observation_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER source_observation_immutable BEFORE DELETE OR UPDATE ON public.source_observation FOR EACH ROW EXECUTE FUNCTION public.source_chassis_history_immutable();


--
-- Name: source_observation_occurrence source_observation_occurrence_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER source_observation_occurrence_immutable BEFORE DELETE OR UPDATE ON public.source_observation_occurrence FOR EACH ROW EXECUTE FUNCTION public.source_chassis_history_immutable();


--
-- Name: source_profile source_profile_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER source_profile_immutable BEFORE DELETE OR UPDATE ON public.source_profile FOR EACH ROW EXECUTE FUNCTION public.source_chassis_history_immutable();


--
-- Name: source_quarantine source_quarantine_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER source_quarantine_immutable BEFORE DELETE OR UPDATE ON public.source_quarantine FOR EACH ROW EXECUTE FUNCTION public.source_chassis_history_immutable();


--
-- Name: source_quarantine source_quarantine_provenance_guard_trg; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER source_quarantine_provenance_guard_trg BEFORE INSERT ON public.source_quarantine FOR EACH ROW EXECUTE FUNCTION public.source_quarantine_provenance_guard();


--
-- Name: source_record source_record_immutable_trg; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER source_record_immutable_trg BEFORE DELETE OR UPDATE ON public.source_record FOR EACH ROW EXECUTE FUNCTION public.identity_provenance_no_mutation();


--
-- Name: source_replay source_replay_claim_guard_trg; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER source_replay_claim_guard_trg BEFORE INSERT ON public.source_replay FOR EACH ROW EXECUTE FUNCTION public.source_replay_claim_guard();


--
-- Name: source_replay source_replay_delete_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER source_replay_delete_immutable BEFORE DELETE ON public.source_replay FOR EACH ROW EXECUTE FUNCTION public.source_chassis_history_immutable();


--
-- Name: source_replay source_replay_transition_guard_trg; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER source_replay_transition_guard_trg BEFORE UPDATE ON public.source_replay FOR EACH ROW EXECUTE FUNCTION public.source_replay_transition_guard();


--
-- Name: training_batch training_batch_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER training_batch_immutable BEFORE DELETE OR UPDATE ON public.training_batch FOR EACH ROW EXECUTE FUNCTION public.learning_history_immutable();


--
-- Name: training_refusal training_refusal_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER training_refusal_immutable BEFORE DELETE OR UPDATE ON public.training_refusal FOR EACH ROW EXECUTE FUNCTION public.learning_history_immutable();


--
-- Name: anchor_index anchor_index_household_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.anchor_index
    ADD CONSTRAINT anchor_index_household_id_fkey FOREIGN KEY (household_id) REFERENCES public.household(household_id) ON DELETE CASCADE;


--
-- Name: anchor_index anchor_index_person_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.anchor_index
    ADD CONSTRAINT anchor_index_person_id_fkey FOREIGN KEY (person_id) REFERENCES public.person(person_id) ON DELETE CASCADE;


--
-- Name: backtest_candidate_model_version backtest_candidate_model_version_cohort_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.backtest_candidate_model_version
    ADD CONSTRAINT backtest_candidate_model_version_cohort_id_fkey FOREIGN KEY (cohort_id) REFERENCES public.backtest_cohort_spec(cohort_id);


--
-- Name: backtest_candidate_model_version backtest_candidate_model_version_run_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.backtest_candidate_model_version
    ADD CONSTRAINT backtest_candidate_model_version_run_id_fkey FOREIGN KEY (run_id) REFERENCES public.backtest_run(run_id);


--
-- Name: backtest_label_exclusion backtest_label_exclusion_cohort_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.backtest_label_exclusion
    ADD CONSTRAINT backtest_label_exclusion_cohort_id_fkey FOREIGN KEY (cohort_id) REFERENCES public.backtest_cohort_spec(cohort_id);


--
-- Name: backtest_label_record backtest_label_record_cohort_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.backtest_label_record
    ADD CONSTRAINT backtest_label_record_cohort_id_fkey FOREIGN KEY (cohort_id) REFERENCES public.backtest_cohort_spec(cohort_id);


--
-- Name: backtest_snapshot_manifest backtest_snapshot_manifest_cohort_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.backtest_snapshot_manifest
    ADD CONSTRAINT backtest_snapshot_manifest_cohort_id_fkey FOREIGN KEY (cohort_id) REFERENCES public.backtest_cohort_spec(cohort_id);


--
-- Name: backtest_variant_result backtest_variant_result_run_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.backtest_variant_result
    ADD CONSTRAINT backtest_variant_result_run_id_fkey FOREIGN KEY (run_id) REFERENCES public.backtest_run(run_id);


--
-- Name: call_log call_log_evaluation_run_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.call_log
    ADD CONSTRAINT call_log_evaluation_run_id_fkey FOREIGN KEY (evaluation_run_id) REFERENCES public.evaluation_run(run_id) ON DELETE SET NULL;


--
-- Name: call_log call_log_render_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.call_log
    ADD CONSTRAINT call_log_render_id_fkey FOREIGN KEY (render_id) REFERENCES public.render(render_id) ON DELETE SET NULL;


--
-- Name: candidate_admission_history candidate_admission_history_decision_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.candidate_admission_history
    ADD CONSTRAINT candidate_admission_history_decision_id_fkey FOREIGN KEY (decision_id) REFERENCES public.detector_decision(decision_id);


--
-- Name: candidate_admission_history candidate_admission_history_subject_node_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.candidate_admission_history
    ADD CONSTRAINT candidate_admission_history_subject_node_id_fkey FOREIGN KEY (subject_node_id) REFERENCES public.first_party_subject_node(subject_node_id);


--
-- Name: candidate_admission_history candidate_admission_history_withdraws_effect_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.candidate_admission_history
    ADD CONSTRAINT candidate_admission_history_withdraws_effect_id_fkey FOREIGN KEY (withdraws_effect_id) REFERENCES public.candidate_admission_history(effect_id);


--
-- Name: candidate_queue candidate_queue_household_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.candidate_queue
    ADD CONSTRAINT candidate_queue_household_id_fkey FOREIGN KEY (household_id) REFERENCES public.household(household_id) ON DELETE CASCADE;


--
-- Name: candidate_queue candidate_queue_person_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.candidate_queue
    ADD CONSTRAINT candidate_queue_person_id_fkey FOREIGN KEY (person_id) REFERENCES public.person(person_id) ON DELETE CASCADE;


--
-- Name: candidate_queue candidate_queue_triggering_profile_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.candidate_queue
    ADD CONSTRAINT candidate_queue_triggering_profile_id_fkey FOREIGN KEY (triggering_profile_id) REFERENCES public.person_profile(profile_id) ON DELETE RESTRICT;


--
-- Name: canonical_apply canonical_apply_binding_id_binding_checksum_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.canonical_apply
    ADD CONSTRAINT canonical_apply_binding_id_binding_checksum_fkey FOREIGN KEY (binding_id, binding_checksum) REFERENCES public.canonical_mapping_binding(binding_id, binding_checksum);


--
-- Name: canonical_apply_quarantine canonical_apply_quarantine_apply_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.canonical_apply_quarantine
    ADD CONSTRAINT canonical_apply_quarantine_apply_id_fkey FOREIGN KEY (apply_id) REFERENCES public.canonical_apply(apply_id);


--
-- Name: canonical_apply_quarantine canonical_apply_quarantine_observation_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.canonical_apply_quarantine
    ADD CONSTRAINT canonical_apply_quarantine_observation_id_fkey FOREIGN KEY (observation_id) REFERENCES public.source_observation(observation_id);


--
-- Name: canonical_apply canonical_apply_replay_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.canonical_apply
    ADD CONSTRAINT canonical_apply_replay_id_fkey FOREIGN KEY (replay_id) REFERENCES public.source_replay(replay_id);


--
-- Name: canonical_binding_approval canonical_binding_approval_binding_id_expected_binding_che_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.canonical_binding_approval
    ADD CONSTRAINT canonical_binding_approval_binding_id_expected_binding_che_fkey FOREIGN KEY (binding_id, expected_binding_checksum) REFERENCES public.canonical_mapping_binding(binding_id, binding_checksum);


--
-- Name: canonical_event_revision canonical_event_revision_binding_id_binding_checksum_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.canonical_event_revision
    ADD CONSTRAINT canonical_event_revision_binding_id_binding_checksum_fkey FOREIGN KEY (binding_id, binding_checksum) REFERENCES public.canonical_mapping_binding(binding_id, binding_checksum);


--
-- Name: canonical_event_revision canonical_event_revision_event_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.canonical_event_revision
    ADD CONSTRAINT canonical_event_revision_event_id_fkey FOREIGN KEY (event_id) REFERENCES public.canonical_first_party_event(event_id);


--
-- Name: canonical_event_revision canonical_event_revision_mapping_id_approved_mapping_check_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.canonical_event_revision
    ADD CONSTRAINT canonical_event_revision_mapping_id_approved_mapping_check_fkey FOREIGN KEY (mapping_id, approved_mapping_checksum) REFERENCES public.source_mapping_proposal(mapping_id, proposal_checksum);


--
-- Name: canonical_event_revision canonical_event_revision_observation_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.canonical_event_revision
    ADD CONSTRAINT canonical_event_revision_observation_id_fkey FOREIGN KEY (observation_id) REFERENCES public.source_observation(observation_id);


--
-- Name: canonical_event_revision canonical_event_revision_replay_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.canonical_event_revision
    ADD CONSTRAINT canonical_event_revision_replay_id_fkey FOREIGN KEY (replay_id) REFERENCES public.source_replay(replay_id);


--
-- Name: canonical_event_revision canonical_event_revision_source_id_evidence_scope_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.canonical_event_revision
    ADD CONSTRAINT canonical_event_revision_source_id_evidence_scope_fkey FOREIGN KEY (source_id, evidence_scope) REFERENCES public.first_party_source_registration(source_id, evidence_scope);


--
-- Name: canonical_first_party_event canonical_first_party_event_source_id_evidence_scope_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.canonical_first_party_event
    ADD CONSTRAINT canonical_first_party_event_source_id_evidence_scope_fkey FOREIGN KEY (source_id, evidence_scope) REFERENCES public.first_party_source_registration(source_id, evidence_scope);


--
-- Name: canonical_mapping_binding canonical_mapping_binding_mapping_id_approved_mapping_chec_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.canonical_mapping_binding
    ADD CONSTRAINT canonical_mapping_binding_mapping_id_approved_mapping_chec_fkey FOREIGN KEY (mapping_id, approved_mapping_checksum) REFERENCES public.source_mapping_proposal(mapping_id, proposal_checksum);


--
-- Name: canonical_mapping_binding canonical_mapping_binding_source_id_evidence_scope_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.canonical_mapping_binding
    ADD CONSTRAINT canonical_mapping_binding_source_id_evidence_scope_fkey FOREIGN KEY (source_id, evidence_scope) REFERENCES public.first_party_source_registration(source_id, evidence_scope);


--
-- Name: canonical_revision_observation canonical_revision_observation_observation_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.canonical_revision_observation
    ADD CONSTRAINT canonical_revision_observation_observation_id_fkey FOREIGN KEY (observation_id) REFERENCES public.source_observation(observation_id);


--
-- Name: canonical_revision_observation canonical_revision_observation_replay_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.canonical_revision_observation
    ADD CONSTRAINT canonical_revision_observation_replay_id_fkey FOREIGN KEY (replay_id) REFERENCES public.source_replay(replay_id);


--
-- Name: canonical_revision_observation canonical_revision_observation_revision_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.canonical_revision_observation
    ADD CONSTRAINT canonical_revision_observation_revision_id_fkey FOREIGN KEY (revision_id) REFERENCES public.canonical_event_revision(revision_id);


--
-- Name: consent consent_person_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.consent
    ADD CONSTRAINT consent_person_id_fkey FOREIGN KEY (person_id) REFERENCES public.person(person_id) ON DELETE CASCADE;


--
-- Name: delivery_receipt delivery_receipt_event_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.delivery_receipt
    ADD CONSTRAINT delivery_receipt_event_id_fkey FOREIGN KEY (event_id) REFERENCES public.event(event_id) ON DELETE SET NULL;


--
-- Name: delivery_receipt delivery_receipt_render_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.delivery_receipt
    ADD CONSTRAINT delivery_receipt_render_id_fkey FOREIGN KEY (render_id) REFERENCES public.render(render_id) ON DELETE CASCADE;


--
-- Name: detector_decision_dependency detector_decision_dependency_decision_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.detector_decision_dependency
    ADD CONSTRAINT detector_decision_dependency_decision_id_fkey FOREIGN KEY (decision_id) REFERENCES public.detector_decision(decision_id);


--
-- Name: detector_decision_dependency detector_decision_dependency_revision_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.detector_decision_dependency
    ADD CONSTRAINT detector_decision_dependency_revision_id_fkey FOREIGN KEY (revision_id) REFERENCES public.canonical_event_revision(revision_id);


--
-- Name: detector_decision detector_decision_invalidating_revision_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.detector_decision
    ADD CONSTRAINT detector_decision_invalidating_revision_id_fkey FOREIGN KEY (invalidating_revision_id) REFERENCES public.canonical_event_revision(revision_id);


--
-- Name: detector_decision detector_decision_policy_version_policy_checksum_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.detector_decision
    ADD CONSTRAINT detector_decision_policy_version_policy_checksum_fkey FOREIGN KEY (policy_version, policy_checksum) REFERENCES public.detector_policy(version, policy_checksum);


--
-- Name: detector_decision detector_decision_prior_decision_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.detector_decision
    ADD CONSTRAINT detector_decision_prior_decision_id_fkey FOREIGN KEY (prior_decision_id) REFERENCES public.detector_decision(decision_id);


--
-- Name: detector_decision detector_decision_subject_node_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.detector_decision
    ADD CONSTRAINT detector_decision_subject_node_id_fkey FOREIGN KEY (subject_node_id) REFERENCES public.first_party_subject_node(subject_node_id);


--
-- Name: enrich_cache enrich_cache_household_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.enrich_cache
    ADD CONSTRAINT enrich_cache_household_id_fkey FOREIGN KEY (household_id) REFERENCES public.household(household_id) ON DELETE CASCADE;


--
-- Name: evaluation_artifact_lineage evaluation_artifact_lineage_run_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evaluation_artifact_lineage
    ADD CONSTRAINT evaluation_artifact_lineage_run_id_fkey FOREIGN KEY (run_id) REFERENCES public.evaluation_run(run_id) ON DELETE RESTRICT;


--
-- Name: evaluation_comparison_membership evaluation_comparison_membership_comparison_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evaluation_comparison_membership
    ADD CONSTRAINT evaluation_comparison_membership_comparison_id_fkey FOREIGN KEY (comparison_id) REFERENCES public.evaluation_comparison(comparison_id) ON DELETE RESTRICT;


--
-- Name: evaluation_comparison_membership evaluation_comparison_membership_run_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evaluation_comparison_membership
    ADD CONSTRAINT evaluation_comparison_membership_run_id_fkey FOREIGN KEY (run_id) REFERENCES public.evaluation_run(run_id) ON DELETE RESTRICT;


--
-- Name: evaluation_correction_intent evaluation_correction_intent_derived_run_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evaluation_correction_intent
    ADD CONSTRAINT evaluation_correction_intent_derived_run_id_fkey FOREIGN KEY (derived_run_id) REFERENCES public.evaluation_run(run_id) ON DELETE RESTRICT;


--
-- Name: evaluation_correction_intent evaluation_correction_intent_household_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evaluation_correction_intent
    ADD CONSTRAINT evaluation_correction_intent_household_id_fkey FOREIGN KEY (household_id) REFERENCES public.household(household_id) ON DELETE RESTRICT;


--
-- Name: evaluation_correction_intent evaluation_correction_intent_render_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evaluation_correction_intent
    ADD CONSTRAINT evaluation_correction_intent_render_id_fkey FOREIGN KEY (render_id) REFERENCES public.render(render_id) ON DELETE RESTRICT;


--
-- Name: evaluation_correction_intent evaluation_correction_intent_run_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evaluation_correction_intent
    ADD CONSTRAINT evaluation_correction_intent_run_id_fkey FOREIGN KEY (run_id) REFERENCES public.evaluation_run(run_id) ON DELETE RESTRICT;


--
-- Name: evaluation_correction_link evaluation_correction_link_derived_run_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evaluation_correction_link
    ADD CONSTRAINT evaluation_correction_link_derived_run_id_fkey FOREIGN KEY (derived_run_id) REFERENCES public.evaluation_run(run_id) ON DELETE RESTRICT;


--
-- Name: evaluation_correction_link evaluation_correction_link_run_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evaluation_correction_link
    ADD CONSTRAINT evaluation_correction_link_run_id_fkey FOREIGN KEY (run_id) REFERENCES public.evaluation_run(run_id) ON DELETE RESTRICT;


--
-- Name: evaluation_execution_lease evaluation_execution_lease_job_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evaluation_execution_lease
    ADD CONSTRAINT evaluation_execution_lease_job_id_fkey FOREIGN KEY (job_id) REFERENCES public.evaluation_job(job_id) ON DELETE SET NULL;


--
-- Name: evaluation_experiment_membership evaluation_experiment_membership_experiment_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evaluation_experiment_membership
    ADD CONSTRAINT evaluation_experiment_membership_experiment_id_fkey FOREIGN KEY (experiment_id) REFERENCES public.evaluation_experiment(experiment_id) ON DELETE RESTRICT;


--
-- Name: evaluation_experiment_membership evaluation_experiment_membership_run_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evaluation_experiment_membership
    ADD CONSTRAINT evaluation_experiment_membership_run_id_fkey FOREIGN KEY (run_id) REFERENCES public.evaluation_run(run_id) ON DELETE RESTRICT;


--
-- Name: evaluation_experiment evaluation_experiment_subject_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evaluation_experiment
    ADD CONSTRAINT evaluation_experiment_subject_id_fkey FOREIGN KEY (subject_id) REFERENCES public.evaluation_subject(subject_id) ON DELETE RESTRICT;


--
-- Name: evaluation_feedback evaluation_feedback_comparison_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evaluation_feedback
    ADD CONSTRAINT evaluation_feedback_comparison_id_fkey FOREIGN KEY (comparison_id) REFERENCES public.evaluation_comparison(comparison_id) ON DELETE RESTRICT;


--
-- Name: evaluation_feedback evaluation_feedback_rubric_fk; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evaluation_feedback
    ADD CONSTRAINT evaluation_feedback_rubric_fk FOREIGN KEY (rubric_version, scope) REFERENCES public.evaluation_rubric_version(rubric_version_id, scope) ON DELETE RESTRICT;


--
-- Name: evaluation_feedback evaluation_feedback_run_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evaluation_feedback
    ADD CONSTRAINT evaluation_feedback_run_id_fkey FOREIGN KEY (run_id) REFERENCES public.evaluation_run(run_id) ON DELETE RESTRICT;


--
-- Name: evaluation_feedback evaluation_feedback_supersedes_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evaluation_feedback
    ADD CONSTRAINT evaluation_feedback_supersedes_fkey FOREIGN KEY (supersedes) REFERENCES public.evaluation_feedback(feedback_id) ON DELETE RESTRICT;


--
-- Name: evaluation_golden_case_link evaluation_golden_case_link_seed_revision_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evaluation_golden_case_link
    ADD CONSTRAINT evaluation_golden_case_link_seed_revision_id_fkey FOREIGN KEY (seed_revision_id) REFERENCES public.evaluation_seed_revision(revision_id) ON DELETE RESTRICT;


--
-- Name: evaluation_golden_case_link evaluation_golden_case_link_source_run_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evaluation_golden_case_link
    ADD CONSTRAINT evaluation_golden_case_link_source_run_id_fkey FOREIGN KEY (source_run_id) REFERENCES public.evaluation_run(run_id) ON DELETE RESTRICT;


--
-- Name: evaluation_job evaluation_job_candidate_effect_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evaluation_job
    ADD CONSTRAINT evaluation_job_candidate_effect_id_fkey FOREIGN KEY (candidate_effect_id) REFERENCES public.candidate_admission_history(effect_id) ON DELETE RESTRICT;


--
-- Name: evaluation_job_event evaluation_job_event_job_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evaluation_job_event
    ADD CONSTRAINT evaluation_job_event_job_id_fkey FOREIGN KEY (job_id) REFERENCES public.evaluation_job(job_id) ON DELETE RESTRICT;


--
-- Name: evaluation_job_event evaluation_job_event_run_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evaluation_job_event
    ADD CONSTRAINT evaluation_job_event_run_id_fkey FOREIGN KEY (run_id) REFERENCES public.evaluation_run(run_id) ON DELETE RESTRICT;


--
-- Name: evaluation_job evaluation_job_run_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evaluation_job
    ADD CONSTRAINT evaluation_job_run_id_fkey FOREIGN KEY (run_id) REFERENCES public.evaluation_run(run_id) ON DELETE RESTRICT;


--
-- Name: evaluation_provider_call evaluation_provider_call_render_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evaluation_provider_call
    ADD CONSTRAINT evaluation_provider_call_render_id_fkey FOREIGN KEY (render_id) REFERENCES public.render(render_id) ON DELETE SET NULL;


--
-- Name: evaluation_provider_call evaluation_provider_call_research_run_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evaluation_provider_call
    ADD CONSTRAINT evaluation_provider_call_research_run_id_fkey FOREIGN KEY (research_run_id) REFERENCES public.research_run(run_id) ON DELETE SET NULL;


--
-- Name: evaluation_provider_call evaluation_provider_call_run_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evaluation_provider_call
    ADD CONSTRAINT evaluation_provider_call_run_id_fkey FOREIGN KEY (run_id) REFERENCES public.evaluation_run(run_id) ON DELETE RESTRICT;


--
-- Name: evaluation_quality_cohort_membership evaluation_quality_cohort_membership_cohort_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evaluation_quality_cohort_membership
    ADD CONSTRAINT evaluation_quality_cohort_membership_cohort_id_fkey FOREIGN KEY (cohort_id) REFERENCES public.evaluation_quality_cohort(cohort_id) ON DELETE RESTRICT;


--
-- Name: evaluation_quality_cohort_membership evaluation_quality_cohort_membership_run_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evaluation_quality_cohort_membership
    ADD CONSTRAINT evaluation_quality_cohort_membership_run_id_fkey FOREIGN KEY (run_id) REFERENCES public.evaluation_run(run_id) ON DELETE RESTRICT;


--
-- Name: evaluation_quality_metric evaluation_quality_metric_cohort_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evaluation_quality_metric
    ADD CONSTRAINT evaluation_quality_metric_cohort_id_fkey FOREIGN KEY (cohort_id) REFERENCES public.evaluation_quality_cohort(cohort_id) ON DELETE RESTRICT;


--
-- Name: evaluation_run evaluation_run_derived_from_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evaluation_run
    ADD CONSTRAINT evaluation_run_derived_from_fkey FOREIGN KEY (derived_from) REFERENCES public.evaluation_run(run_id) ON DELETE RESTRICT;


--
-- Name: evaluation_run evaluation_run_experiment_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evaluation_run
    ADD CONSTRAINT evaluation_run_experiment_id_fkey FOREIGN KEY (experiment_id) REFERENCES public.evaluation_experiment(experiment_id) ON DELETE RESTRICT;


--
-- Name: evaluation_run evaluation_run_retry_of_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evaluation_run
    ADD CONSTRAINT evaluation_run_retry_of_fkey FOREIGN KEY (retry_of) REFERENCES public.evaluation_run(run_id) ON DELETE RESTRICT;


--
-- Name: evaluation_run evaluation_run_sandbox_household_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evaluation_run
    ADD CONSTRAINT evaluation_run_sandbox_household_id_fkey FOREIGN KEY (sandbox_household_id) REFERENCES public.household(household_id) ON DELETE RESTRICT;


--
-- Name: evaluation_run evaluation_run_sandbox_person_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evaluation_run
    ADD CONSTRAINT evaluation_run_sandbox_person_id_fkey FOREIGN KEY (sandbox_person_id) REFERENCES public.person(person_id) ON DELETE RESTRICT;


--
-- Name: evaluation_run evaluation_run_seed_revision_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evaluation_run
    ADD CONSTRAINT evaluation_run_seed_revision_id_fkey FOREIGN KEY (seed_revision_id) REFERENCES public.evaluation_seed_revision(revision_id) ON DELETE RESTRICT;


--
-- Name: evaluation_seed_revision evaluation_seed_revision_candidate_effect_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evaluation_seed_revision
    ADD CONSTRAINT evaluation_seed_revision_candidate_effect_id_fkey FOREIGN KEY (candidate_effect_id) REFERENCES public.candidate_admission_history(effect_id) ON DELETE RESTRICT;


--
-- Name: evaluation_seed_revision evaluation_seed_revision_subject_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evaluation_seed_revision
    ADD CONSTRAINT evaluation_seed_revision_subject_id_fkey FOREIGN KEY (subject_id) REFERENCES public.evaluation_subject(subject_id) ON DELETE RESTRICT;


--
-- Name: evaluation_seed_revision evaluation_seed_revision_supersedes_seed_revision_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evaluation_seed_revision
    ADD CONSTRAINT evaluation_seed_revision_supersedes_seed_revision_id_fkey FOREIGN KEY (supersedes_seed_revision_id) REFERENCES public.evaluation_seed_revision(revision_id) ON DELETE RESTRICT;


--
-- Name: evaluation_stage_event evaluation_stage_event_run_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evaluation_stage_event
    ADD CONSTRAINT evaluation_stage_event_run_id_fkey FOREIGN KEY (run_id) REFERENCES public.evaluation_run(run_id) ON DELETE RESTRICT;


--
-- Name: event event_match_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.event
    ADD CONSTRAINT event_match_id_fkey FOREIGN KEY (match_id) REFERENCES public.match(match_id) ON DELETE SET NULL;


--
-- Name: event event_person_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.event
    ADD CONSTRAINT event_person_id_fkey FOREIGN KEY (person_id) REFERENCES public.person(person_id) ON DELETE CASCADE;


--
-- Name: exploration_appearance_link exploration_appearance_link_cohort_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.exploration_appearance_link
    ADD CONSTRAINT exploration_appearance_link_cohort_id_fkey FOREIGN KEY (cohort_id) REFERENCES public.exploration_cohort(cohort_id);


--
-- Name: exploration_cohort exploration_cohort_render_ref_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.exploration_cohort
    ADD CONSTRAINT exploration_cohort_render_ref_fkey FOREIGN KEY (render_ref) REFERENCES public.render(render_id);


--
-- Name: fact fact_household_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.fact
    ADD CONSTRAINT fact_household_id_fkey FOREIGN KEY (household_id) REFERENCES public.household(household_id) ON DELETE CASCADE;


--
-- Name: fact fact_person_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.fact
    ADD CONSTRAINT fact_person_id_fkey FOREIGN KEY (person_id) REFERENCES public.person(person_id) ON DELETE CASCADE;


--
-- Name: fact fact_research_run_fk; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.fact
    ADD CONSTRAINT fact_research_run_fk FOREIGN KEY (research_run_id) REFERENCES public.research_run(run_id) ON DELETE SET NULL;


--
-- Name: fact_source_record fact_source_record_fact_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.fact_source_record
    ADD CONSTRAINT fact_source_record_fact_id_fkey FOREIGN KEY (fact_id) REFERENCES public.fact(fact_id) ON DELETE RESTRICT;


--
-- Name: fact_source_record fact_source_record_source_kind_upstream_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.fact_source_record
    ADD CONSTRAINT fact_source_record_source_kind_upstream_id_fkey FOREIGN KEY (source_kind, upstream_id) REFERENCES public.source_record(source_kind, upstream_id) ON DELETE RESTRICT;


--
-- Name: family_relationship_fact family_relationship_fact_event_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.family_relationship_fact
    ADD CONSTRAINT family_relationship_fact_event_id_fkey FOREIGN KEY (event_id) REFERENCES public.canonical_first_party_event(event_id);


--
-- Name: family_relationship_fact family_relationship_fact_related_subject_node_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.family_relationship_fact
    ADD CONSTRAINT family_relationship_fact_related_subject_node_id_fkey FOREIGN KEY (related_subject_node_id) REFERENCES public.first_party_subject_node(subject_node_id);


--
-- Name: family_relationship_fact family_relationship_fact_research_household_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.family_relationship_fact
    ADD CONSTRAINT family_relationship_fact_research_household_id_fkey FOREIGN KEY (research_household_id) REFERENCES public.household(household_id);


--
-- Name: family_relationship_fact family_relationship_fact_revision_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.family_relationship_fact
    ADD CONSTRAINT family_relationship_fact_revision_id_fkey FOREIGN KEY (revision_id) REFERENCES public.canonical_event_revision(revision_id);


--
-- Name: family_relationship_fact family_relationship_fact_subject_node_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.family_relationship_fact
    ADD CONSTRAINT family_relationship_fact_subject_node_id_fkey FOREIGN KEY (subject_node_id) REFERENCES public.first_party_subject_node(subject_node_id);


--
-- Name: family_relationship_fact family_relationship_fact_supersedes_fact_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.family_relationship_fact
    ADD CONSTRAINT family_relationship_fact_supersedes_fact_id_fkey FOREIGN KEY (supersedes_fact_id) REFERENCES public.family_relationship_fact(relationship_fact_id);


--
-- Name: family_relationship_hold family_relationship_hold_related_subject_node_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.family_relationship_hold
    ADD CONSTRAINT family_relationship_hold_related_subject_node_id_fkey FOREIGN KEY (related_subject_node_id) REFERENCES public.first_party_subject_node(subject_node_id);


--
-- Name: family_relationship_hold family_relationship_hold_relationship_fact_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.family_relationship_hold
    ADD CONSTRAINT family_relationship_hold_relationship_fact_id_fkey FOREIGN KEY (relationship_fact_id) REFERENCES public.family_relationship_fact(relationship_fact_id);


--
-- Name: family_relationship_hold family_relationship_hold_subject_node_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.family_relationship_hold
    ADD CONSTRAINT family_relationship_hold_subject_node_id_fkey FOREIGN KEY (subject_node_id) REFERENCES public.first_party_subject_node(subject_node_id);


--
-- Name: fastlane_processing fastlane_processing_dedupe_hash_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.fastlane_processing
    ADD CONSTRAINT fastlane_processing_dedupe_hash_fkey FOREIGN KEY (dedupe_hash) REFERENCES public.raw_hit(dedupe_hash) ON DELETE CASCADE;


--
-- Name: first_party_fact_projection first_party_fact_projection_revision_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.first_party_fact_projection
    ADD CONSTRAINT first_party_fact_projection_revision_id_fkey FOREIGN KEY (revision_id) REFERENCES public.canonical_event_revision(revision_id);


--
-- Name: first_party_fact_projection first_party_fact_projection_subject_node_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.first_party_fact_projection
    ADD CONSTRAINT first_party_fact_projection_subject_node_id_fkey FOREIGN KEY (subject_node_id) REFERENCES public.first_party_subject_node(subject_node_id);


--
-- Name: first_party_slot_projection first_party_slot_projection_subject_node_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.first_party_slot_projection
    ADD CONSTRAINT first_party_slot_projection_subject_node_id_fkey FOREIGN KEY (subject_node_id) REFERENCES public.first_party_subject_node(subject_node_id);


--
-- Name: first_party_slot_projection first_party_slot_projection_supporting_revision_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.first_party_slot_projection
    ADD CONSTRAINT first_party_slot_projection_supporting_revision_id_fkey FOREIGN KEY (supporting_revision_id) REFERENCES public.canonical_event_revision(revision_id);


--
-- Name: first_party_subject_assignment first_party_subject_assignment_subject_node_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.first_party_subject_assignment
    ADD CONSTRAINT first_party_subject_assignment_subject_node_id_fkey FOREIGN KEY (subject_node_id) REFERENCES public.first_party_subject_node(subject_node_id);


--
-- Name: first_party_subject_node first_party_subject_node_source_id_evidence_scope_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.first_party_subject_node
    ADD CONSTRAINT first_party_subject_node_source_id_evidence_scope_fkey FOREIGN KEY (source_id, evidence_scope) REFERENCES public.first_party_source_registration(source_id, evidence_scope);


--
-- Name: first_party_suppression_decision first_party_suppression_decision_revision_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.first_party_suppression_decision
    ADD CONSTRAINT first_party_suppression_decision_revision_id_fkey FOREIGN KEY (revision_id) REFERENCES public.canonical_event_revision(revision_id);


--
-- Name: first_party_suppression_decision first_party_suppression_decision_subject_node_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.first_party_suppression_decision
    ADD CONSTRAINT first_party_suppression_decision_subject_node_id_fkey FOREIGN KEY (subject_node_id) REFERENCES public.first_party_subject_node(subject_node_id);


--
-- Name: graph_core_edge graph_core_edge_rebuild_version_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.graph_core_edge
    ADD CONSTRAINT graph_core_edge_rebuild_version_fkey FOREIGN KEY (rebuild_version) REFERENCES public.graph_rebuild_receipt(rebuild_version);


--
-- Name: graph_edge_history graph_edge_history_expired_by_rebuild_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.graph_edge_history
    ADD CONSTRAINT graph_edge_history_expired_by_rebuild_fkey FOREIGN KEY (expired_by_rebuild) REFERENCES public.graph_rebuild_receipt(rebuild_version);


--
-- Name: graph_edge graph_edge_household_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.graph_edge
    ADD CONSTRAINT graph_edge_household_id_fkey FOREIGN KEY (household_id) REFERENCES public.household(household_id) ON DELETE CASCADE;


--
-- Name: household_projection_receipt household_projection_receipt_household_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.household_projection_receipt
    ADD CONSTRAINT household_projection_receipt_household_id_fkey FOREIGN KEY (household_id) REFERENCES public.household(household_id) ON DELETE CASCADE;


--
-- Name: household_projection_slot household_projection_slot_contributing_fact_ref_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.household_projection_slot
    ADD CONSTRAINT household_projection_slot_contributing_fact_ref_fkey FOREIGN KEY (contributing_fact_ref) REFERENCES public.fact(fact_id) ON DELETE RESTRICT;


--
-- Name: household_projection_slot household_projection_slot_household_id_contributing_person_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.household_projection_slot
    ADD CONSTRAINT household_projection_slot_household_id_contributing_person_fkey FOREIGN KEY (household_id, contributing_person_id) REFERENCES public.person(household_id, person_id) ON DELETE RESTRICT;


--
-- Name: household_projection_slot household_projection_slot_household_id_projection_version_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.household_projection_slot
    ADD CONSTRAINT household_projection_slot_household_id_projection_version_fkey FOREIGN KEY (household_id, projection_version) REFERENCES public.household_projection_receipt(household_id, projection_version) ON DELETE CASCADE;


--
-- Name: identity_fact_assignment identity_fact_assignment_fact_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.identity_fact_assignment
    ADD CONSTRAINT identity_fact_assignment_fact_id_fkey FOREIGN KEY (fact_id) REFERENCES public.fact(fact_id) ON DELETE RESTRICT;


--
-- Name: identity_fact_assignment identity_fact_assignment_household_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.identity_fact_assignment
    ADD CONSTRAINT identity_fact_assignment_household_id_fkey FOREIGN KEY (household_id) REFERENCES public.household(household_id) ON DELETE RESTRICT;


--
-- Name: identity_fact_assignment identity_fact_assignment_person_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.identity_fact_assignment
    ADD CONSTRAINT identity_fact_assignment_person_id_fkey FOREIGN KEY (person_id) REFERENCES public.person(person_id) ON DELETE RESTRICT;


--
-- Name: identity_hold identity_hold_existing_person_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.identity_hold
    ADD CONSTRAINT identity_hold_existing_person_id_fkey FOREIGN KEY (existing_person_id) REFERENCES public.person(person_id) ON DELETE RESTRICT;


--
-- Name: identity_hold identity_hold_incoming_person_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.identity_hold
    ADD CONSTRAINT identity_hold_incoming_person_id_fkey FOREIGN KEY (incoming_person_id) REFERENCES public.person(person_id) ON DELETE RESTRICT;


--
-- Name: identity_link_hold identity_link_hold_proposal_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.identity_link_hold
    ADD CONSTRAINT identity_link_hold_proposal_id_fkey FOREIGN KEY (proposal_id) REFERENCES public.identity_link_proposal(proposal_id);


--
-- Name: identity_link_proposal identity_link_proposal_batch_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.identity_link_proposal
    ADD CONSTRAINT identity_link_proposal_batch_id_fkey FOREIGN KEY (batch_id) REFERENCES public.identity_link_batch(batch_id);


--
-- Name: identity_link_proposal identity_link_proposal_left_record_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.identity_link_proposal
    ADD CONSTRAINT identity_link_proposal_left_record_id_fkey FOREIGN KEY (left_record_id) REFERENCES public.identity_link_record(record_id);


--
-- Name: identity_link_proposal identity_link_proposal_right_record_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.identity_link_proposal
    ADD CONSTRAINT identity_link_proposal_right_record_id_fkey FOREIGN KEY (right_record_id) REFERENCES public.identity_link_record(record_id);


--
-- Name: identity_link_record identity_link_record_canonical_revision_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.identity_link_record
    ADD CONSTRAINT identity_link_record_canonical_revision_id_fkey FOREIGN KEY (canonical_revision_id) REFERENCES public.canonical_event_revision(revision_id);


--
-- Name: identity_link_record_outcome identity_link_record_outcome_batch_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.identity_link_record_outcome
    ADD CONSTRAINT identity_link_record_outcome_batch_id_fkey FOREIGN KEY (batch_id) REFERENCES public.identity_link_batch(batch_id);


--
-- Name: identity_link_record_outcome identity_link_record_outcome_left_record_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.identity_link_record_outcome
    ADD CONSTRAINT identity_link_record_outcome_left_record_id_fkey FOREIGN KEY (left_record_id) REFERENCES public.identity_link_record(record_id);


--
-- Name: identity_link_record identity_link_record_subject_node_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.identity_link_record
    ADD CONSTRAINT identity_link_record_subject_node_id_fkey FOREIGN KEY (subject_node_id) REFERENCES public.first_party_subject_node(subject_node_id);


--
-- Name: identity_link_resolution identity_link_resolution_hold_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.identity_link_resolution
    ADD CONSTRAINT identity_link_resolution_hold_id_fkey FOREIGN KEY (hold_id) REFERENCES public.identity_link_hold(hold_id);


--
-- Name: identity_link_token identity_link_token_record_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.identity_link_token
    ADD CONSTRAINT identity_link_token_record_id_fkey FOREIGN KEY (record_id) REFERENCES public.identity_link_record(record_id);


--
-- Name: identity_slot_assignment identity_slot_assignment_fact_ref_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.identity_slot_assignment
    ADD CONSTRAINT identity_slot_assignment_fact_ref_fkey FOREIGN KEY (fact_ref) REFERENCES public.fact(fact_id) ON DELETE RESTRICT;


--
-- Name: identity_slot_assignment identity_slot_assignment_household_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.identity_slot_assignment
    ADD CONSTRAINT identity_slot_assignment_household_id_fkey FOREIGN KEY (household_id) REFERENCES public.household(household_id) ON DELETE RESTRICT;


--
-- Name: identity_slot_assignment identity_slot_assignment_person_fk; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.identity_slot_assignment
    ADD CONSTRAINT identity_slot_assignment_person_fk FOREIGN KEY (household_id, person_id) REFERENCES public.person(household_id, person_id) ON DELETE RESTRICT;


--
-- Name: learning_candidate_version learning_candidate_version_training_batch_ref_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.learning_candidate_version
    ADD CONSTRAINT learning_candidate_version_training_batch_ref_fkey FOREIGN KEY (training_batch_ref) REFERENCES public.training_batch(content_checksum);


--
-- Name: match match_hit_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.match
    ADD CONSTRAINT match_hit_id_fkey FOREIGN KEY (hit_id) REFERENCES public.raw_hit(hit_id) ON DELETE CASCADE;


--
-- Name: match match_household_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.match
    ADD CONSTRAINT match_household_id_fkey FOREIGN KEY (household_id) REFERENCES public.household(household_id) ON DELETE SET NULL;


--
-- Name: match match_person_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.match
    ADD CONSTRAINT match_person_id_fkey FOREIGN KEY (person_id) REFERENCES public.person(person_id) ON DELETE CASCADE;


--
-- Name: merge_decision merge_decision_person_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.merge_decision
    ADD CONSTRAINT merge_decision_person_id_fkey FOREIGN KEY (person_id) REFERENCES public.person(person_id) ON DELETE RESTRICT;


--
-- Name: outcome_appearance outcome_appearance_household_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.outcome_appearance
    ADD CONSTRAINT outcome_appearance_household_id_fkey FOREIGN KEY (household_id) REFERENCES public.household(household_id) ON DELETE CASCADE;


--
-- Name: outcome_event outcome_event_household_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.outcome_event
    ADD CONSTRAINT outcome_event_household_id_fkey FOREIGN KEY (household_id) REFERENCES public.household(household_id) ON DELETE CASCADE;


--
-- Name: outcome outcome_household_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.outcome
    ADD CONSTRAINT outcome_household_id_fkey FOREIGN KEY (household_id) REFERENCES public.household(household_id) ON DELETE CASCADE;


--
-- Name: outreach_log outreach_log_person_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.outreach_log
    ADD CONSTRAINT outreach_log_person_id_fkey FOREIGN KEY (person_id) REFERENCES public.person(person_id) ON DELETE CASCADE;


--
-- Name: outreach_log outreach_log_render_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.outreach_log
    ADD CONSTRAINT outreach_log_render_id_fkey FOREIGN KEY (render_id) REFERENCES public.render(render_id) ON DELETE CASCADE;


--
-- Name: person person_household_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.person
    ADD CONSTRAINT person_household_id_fkey FOREIGN KEY (household_id) REFERENCES public.household(household_id) ON DELETE CASCADE;


--
-- Name: person person_identity_tombstone_for_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.person
    ADD CONSTRAINT person_identity_tombstone_for_fkey FOREIGN KEY (identity_tombstone_for) REFERENCES public.person(person_id) ON DELETE RESTRICT;


--
-- Name: person_profile person_profile_household_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.person_profile
    ADD CONSTRAINT person_profile_household_id_fkey FOREIGN KEY (household_id) REFERENCES public.household(household_id) ON DELETE CASCADE;


--
-- Name: person_profile person_profile_household_person_fk; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.person_profile
    ADD CONSTRAINT person_profile_household_person_fk FOREIGN KEY (household_id, person_id) REFERENCES public.person(household_id, person_id) ON DELETE RESTRICT;


--
-- Name: person_profile person_profile_person_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.person_profile
    ADD CONSTRAINT person_profile_person_id_fkey FOREIGN KEY (person_id) REFERENCES public.person(person_id) ON DELETE RESTRICT;


--
-- Name: person_profile_supersession person_profile_supersession_successor_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.person_profile_supersession
    ADD CONSTRAINT person_profile_supersession_successor_fkey FOREIGN KEY (successor_profile_id) REFERENCES public.person_profile(profile_id) ON DELETE CASCADE;


--
-- Name: person_profile_supersession person_profile_supersession_superseded_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.person_profile_supersession
    ADD CONSTRAINT person_profile_supersession_superseded_fkey FOREIGN KEY (superseded_profile_id) REFERENCES public.person_profile(profile_id) ON DELETE CASCADE;


--
-- Name: phase85_behavior_transition phase85_behavior_transition_appearance_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.phase85_behavior_transition
    ADD CONSTRAINT phase85_behavior_transition_appearance_id_fkey FOREIGN KEY (appearance_id) REFERENCES public.phase85_outcome_appearance(appearance_id);


--
-- Name: phase85_behavior_transition phase85_behavior_transition_canonical_revision_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.phase85_behavior_transition
    ADD CONSTRAINT phase85_behavior_transition_canonical_revision_id_fkey FOREIGN KEY (canonical_revision_id) REFERENCES public.canonical_event_revision(revision_id);


--
-- Name: phase85_behavior_transition phase85_behavior_transition_mapping_version_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.phase85_behavior_transition
    ADD CONSTRAINT phase85_behavior_transition_mapping_version_fkey FOREIGN KEY (mapping_version) REFERENCES public.phase85_behavior_mapping(version);


--
-- Name: phase85_folio_entry phase85_folio_entry_mapping_version_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.phase85_folio_entry
    ADD CONSTRAINT phase85_folio_entry_mapping_version_fkey FOREIGN KEY (mapping_version) REFERENCES public.phase85_behavior_mapping(version);


--
-- Name: phase85_folio_entry phase85_folio_entry_transition_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.phase85_folio_entry
    ADD CONSTRAINT phase85_folio_entry_transition_id_fkey FOREIGN KEY (transition_id) REFERENCES public.phase85_behavior_transition(transition_id);


--
-- Name: phase85_outcome_appearance phase85_outcome_appearance_lead_revision_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.phase85_outcome_appearance
    ADD CONSTRAINT phase85_outcome_appearance_lead_revision_id_fkey FOREIGN KEY (lead_revision_id) REFERENCES public.canonical_event_revision(revision_id);


--
-- Name: phase85_outcome_quarantine phase85_outcome_quarantine_canonical_revision_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.phase85_outcome_quarantine
    ADD CONSTRAINT phase85_outcome_quarantine_canonical_revision_id_fkey FOREIGN KEY (canonical_revision_id) REFERENCES public.canonical_event_revision(revision_id);


--
-- Name: phase85_outcome_quarantine phase85_outcome_quarantine_mapping_version_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.phase85_outcome_quarantine
    ADD CONSTRAINT phase85_outcome_quarantine_mapping_version_fkey FOREIGN KEY (mapping_version) REFERENCES public.phase85_behavior_mapping(version);


--
-- Name: phase85_pretour_request phase85_pretour_request_render_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.phase85_pretour_request
    ADD CONSTRAINT phase85_pretour_request_render_id_fkey FOREIGN KEY (render_id) REFERENCES public.render(render_id);


--
-- Name: phase85_pretour_request phase85_pretour_request_triggering_canonical_revision_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.phase85_pretour_request
    ADD CONSTRAINT phase85_pretour_request_triggering_canonical_revision_id_fkey FOREIGN KEY (triggering_canonical_revision_id) REFERENCES public.canonical_event_revision(revision_id);


--
-- Name: phase85_pretour_request phase85_pretour_request_triggering_transition_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.phase85_pretour_request
    ADD CONSTRAINT phase85_pretour_request_triggering_transition_id_fkey FOREIGN KEY (triggering_transition_id) REFERENCES public.phase85_behavior_transition(transition_id);


--
-- Name: phase85_rate_decision phase85_rate_decision_lead_revision_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.phase85_rate_decision
    ADD CONSTRAINT phase85_rate_decision_lead_revision_id_fkey FOREIGN KEY (lead_revision_id) REFERENCES public.canonical_event_revision(revision_id);


--
-- Name: phase85_rate_decision phase85_rate_decision_policy_version_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.phase85_rate_decision
    ADD CONSTRAINT phase85_rate_decision_policy_version_fkey FOREIGN KEY (policy_version) REFERENCES public.phase85_behavior_mapping(version);


--
-- Name: recorded_feed_observation recorded_feed_observation_feed_id_upstream_event_id_upstre_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.recorded_feed_observation
    ADD CONSTRAINT recorded_feed_observation_feed_id_upstream_event_id_upstre_fkey FOREIGN KEY (feed_id, upstream_event_id, upstream_revision_id) REFERENCES public.recorded_feed_revision(feed_id, upstream_event_id, upstream_revision_id);


--
-- Name: recorded_feed_revision recorded_feed_revision_feed_id_upstream_event_id_supersede_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.recorded_feed_revision
    ADD CONSTRAINT recorded_feed_revision_feed_id_upstream_event_id_supersede_fkey FOREIGN KEY (feed_id, upstream_event_id, supersedes_revision_id) REFERENCES public.recorded_feed_revision(feed_id, upstream_event_id, upstream_revision_id);


--
-- Name: render render_evaluation_run_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.render
    ADD CONSTRAINT render_evaluation_run_id_fkey FOREIGN KEY (evaluation_run_id) REFERENCES public.evaluation_run(run_id) ON DELETE SET NULL;


--
-- Name: render render_event_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.render
    ADD CONSTRAINT render_event_id_fkey FOREIGN KEY (event_id) REFERENCES public.event(event_id) ON DELETE SET NULL;


--
-- Name: render_gate_proof render_gate_proof_evaluation_run_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.render_gate_proof
    ADD CONSTRAINT render_gate_proof_evaluation_run_id_fkey FOREIGN KEY (evaluation_run_id) REFERENCES public.evaluation_run(run_id) ON DELETE SET NULL;


--
-- Name: render_gate_proof render_gate_proof_render_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.render_gate_proof
    ADD CONSTRAINT render_gate_proof_render_id_fkey FOREIGN KEY (render_id) REFERENCES public.render(render_id) ON DELETE CASCADE;


--
-- Name: render render_household_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.render
    ADD CONSTRAINT render_household_id_fkey FOREIGN KEY (household_id) REFERENCES public.household(household_id) ON DELETE CASCADE;


--
-- Name: render render_person_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.render
    ADD CONSTRAINT render_person_id_fkey FOREIGN KEY (person_id) REFERENCES public.person(person_id) ON DELETE SET NULL;


--
-- Name: research_claim research_claim_evidence_record_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.research_claim
    ADD CONSTRAINT research_claim_evidence_record_id_fkey FOREIGN KEY (evidence_record_id) REFERENCES public.research_evidence_record(record_id);


--
-- Name: research_claim research_claim_run_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.research_claim
    ADD CONSTRAINT research_claim_run_id_fkey FOREIGN KEY (run_id) REFERENCES public.research_run(run_id) ON DELETE CASCADE;


--
-- Name: research_evidence_record research_evidence_person_fk; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.research_evidence_record
    ADD CONSTRAINT research_evidence_person_fk FOREIGN KEY (household_id, person_id) REFERENCES public.person(household_id, person_id) ON DELETE RESTRICT;


--
-- Name: research_evidence_record research_evidence_record_household_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.research_evidence_record
    ADD CONSTRAINT research_evidence_record_household_id_fkey FOREIGN KEY (household_id) REFERENCES public.household(household_id);


--
-- Name: research_evidence_record research_evidence_record_qualifies_record_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.research_evidence_record
    ADD CONSTRAINT research_evidence_record_qualifies_record_id_fkey FOREIGN KEY (qualifies_record_id) REFERENCES public.research_evidence_record(record_id);


--
-- Name: research_evidence_record research_evidence_record_supersedes_record_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.research_evidence_record
    ADD CONSTRAINT research_evidence_record_supersedes_record_id_fkey FOREIGN KEY (supersedes_record_id) REFERENCES public.research_evidence_record(record_id);


--
-- Name: research_identity_subject research_identity_subject_person_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.research_identity_subject
    ADD CONSTRAINT research_identity_subject_person_id_fkey FOREIGN KEY (person_id) REFERENCES public.person(person_id) ON DELETE RESTRICT;


--
-- Name: research_run research_run_deed_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.research_run
    ADD CONSTRAINT research_run_deed_id_fkey FOREIGN KEY (deed_id) REFERENCES public.territorial_deed(deed_id) ON DELETE RESTRICT;


--
-- Name: research_run research_run_evaluation_run_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.research_run
    ADD CONSTRAINT research_run_evaluation_run_id_fkey FOREIGN KEY (evaluation_run_id) REFERENCES public.evaluation_run(run_id) ON DELETE SET NULL;


--
-- Name: research_run research_run_parent_run_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.research_run
    ADD CONSTRAINT research_run_parent_run_id_fkey FOREIGN KEY (parent_run_id) REFERENCES public.research_run(run_id) ON DELETE SET NULL;


--
-- Name: research_run research_run_person_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.research_run
    ADD CONSTRAINT research_run_person_id_fkey FOREIGN KEY (person_id) REFERENCES public.person(person_id) ON DELETE RESTRICT;


--
-- Name: research_run research_run_profile_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.research_run
    ADD CONSTRAINT research_run_profile_id_fkey FOREIGN KEY (profile_id) REFERENCES public.person_profile(profile_id) ON DELETE RESTRICT;


--
-- Name: score score_evaluation_run_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.score
    ADD CONSTRAINT score_evaluation_run_id_fkey FOREIGN KEY (evaluation_run_id) REFERENCES public.evaluation_run(run_id) ON DELETE SET NULL;


--
-- Name: score score_household_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.score
    ADD CONSTRAINT score_household_id_fkey FOREIGN KEY (household_id) REFERENCES public.household(household_id) ON DELETE CASCADE;


--
-- Name: shadow_comparison shadow_comparison_candidate_ref_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.shadow_comparison
    ADD CONSTRAINT shadow_comparison_candidate_ref_fkey FOREIGN KEY (candidate_ref) REFERENCES public.learning_candidate_version(content_checksum);


--
-- Name: slot slot_fact_ref_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.slot
    ADD CONSTRAINT slot_fact_ref_fkey FOREIGN KEY (fact_ref) REFERENCES public.fact(fact_id) ON DELETE SET NULL;


--
-- Name: slot slot_household_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.slot
    ADD CONSTRAINT slot_household_id_fkey FOREIGN KEY (household_id) REFERENCES public.household(household_id) ON DELETE CASCADE;


--
-- Name: slot slot_person_household_fk; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.slot
    ADD CONSTRAINT slot_person_household_fk FOREIGN KEY (household_id, person_id) REFERENCES public.person(household_id, person_id) ON DELETE CASCADE;


--
-- Name: smtp_drill_result smtp_drill_result_drill_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.smtp_drill_result
    ADD CONSTRAINT smtp_drill_result_drill_id_fkey FOREIGN KEY (drill_id) REFERENCES public.smtp_drill_attempt(drill_id);


--
-- Name: source_checkpoint source_checkpoint_replay_id_source_id_artifact_checksum_e_fkey1; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.source_checkpoint
    ADD CONSTRAINT source_checkpoint_replay_id_source_id_artifact_checksum_e_fkey1 FOREIGN KEY (replay_id, source_id, artifact_checksum, evidence_scope, effective_cutoff, schema_fingerprint) REFERENCES public.source_replay(replay_id, source_id, artifact_checksum, evidence_scope, effective_cutoff, schema_fingerprint);


--
-- Name: source_checkpoint source_checkpoint_replay_id_source_id_artifact_checksum_ev_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.source_checkpoint
    ADD CONSTRAINT source_checkpoint_replay_id_source_id_artifact_checksum_ev_fkey FOREIGN KEY (replay_id, source_id, artifact_checksum, evidence_scope) REFERENCES public.source_replay(replay_id, source_id, artifact_checksum, evidence_scope);


--
-- Name: source_checkpoint source_checkpoint_source_id_evidence_scope_artifact_checks_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.source_checkpoint
    ADD CONSTRAINT source_checkpoint_source_id_evidence_scope_artifact_checks_fkey FOREIGN KEY (source_id, evidence_scope, artifact_checksum) REFERENCES public.captured_artifact(source_id, evidence_scope, artifact_checksum);


--
-- Name: source_mapping_approval source_mapping_approval_mapping_id_expected_proposal_check_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.source_mapping_approval
    ADD CONSTRAINT source_mapping_approval_mapping_id_expected_proposal_check_fkey FOREIGN KEY (mapping_id, expected_proposal_checksum) REFERENCES public.source_mapping_proposal(mapping_id, proposal_checksum);


--
-- Name: source_observation_occurrence source_observation_occurrence_observation_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.source_observation_occurrence
    ADD CONSTRAINT source_observation_occurrence_observation_id_fkey FOREIGN KEY (observation_id) REFERENCES public.source_observation(observation_id);


--
-- Name: source_observation_occurrence source_observation_occurrence_replay_id_source_id_artifact_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.source_observation_occurrence
    ADD CONSTRAINT source_observation_occurrence_replay_id_source_id_artifact_fkey FOREIGN KEY (replay_id, source_id, artifact_checksum, evidence_scope, mapping_version) REFERENCES public.source_replay(replay_id, source_id, artifact_checksum, evidence_scope, mapping_version);


--
-- Name: source_observation source_observation_replay_id_source_id_artifact_checksum_e_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.source_observation
    ADD CONSTRAINT source_observation_replay_id_source_id_artifact_checksum_e_fkey FOREIGN KEY (replay_id, source_id, artifact_checksum, evidence_scope, mapping_version) REFERENCES public.source_replay(replay_id, source_id, artifact_checksum, evidence_scope, mapping_version);


--
-- Name: source_quarantine source_quarantine_replay_id_source_id_artifact_checksum_ev_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.source_quarantine
    ADD CONSTRAINT source_quarantine_replay_id_source_id_artifact_checksum_ev_fkey FOREIGN KEY (replay_id, source_id, artifact_checksum, evidence_scope, mapping_version) REFERENCES public.source_replay(replay_id, source_id, artifact_checksum, evidence_scope, mapping_version);


--
-- Name: source_record_assignment source_record_assignment_person_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.source_record_assignment
    ADD CONSTRAINT source_record_assignment_person_id_fkey FOREIGN KEY (person_id) REFERENCES public.person(person_id) ON DELETE RESTRICT;


--
-- Name: source_record_assignment source_record_assignment_source_kind_upstream_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.source_record_assignment
    ADD CONSTRAINT source_record_assignment_source_kind_upstream_id_fkey FOREIGN KEY (source_kind, upstream_id) REFERENCES public.source_record(source_kind, upstream_id) ON DELETE RESTRICT;


--
-- Name: source_record source_record_person_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.source_record
    ADD CONSTRAINT source_record_person_id_fkey FOREIGN KEY (person_id) REFERENCES public.person(person_id) ON DELETE RESTRICT;


--
-- Name: source_replay source_replay_mapping_id_source_id_evidence_scope_mapping__fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.source_replay
    ADD CONSTRAINT source_replay_mapping_id_source_id_evidence_scope_mapping__fkey FOREIGN KEY (mapping_id, source_id, evidence_scope, mapping_version) REFERENCES public.source_mapping_proposal(mapping_id, source_id, evidence_scope, version);


--
-- Name: source_replay source_replay_mapping_id_source_id_evidence_scope_mapping_fkey1; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.source_replay
    ADD CONSTRAINT source_replay_mapping_id_source_id_evidence_scope_mapping_fkey1 FOREIGN KEY (mapping_id, source_id, evidence_scope, mapping_version, approved_proposal_checksum) REFERENCES public.source_mapping_proposal(mapping_id, source_id, evidence_scope, version, proposal_checksum);


--
-- Name: source_replay source_replay_source_id_evidence_scope_artifact_checksum_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.source_replay
    ADD CONSTRAINT source_replay_source_id_evidence_scope_artifact_checksum_fkey FOREIGN KEY (source_id, evidence_scope, artifact_checksum) REFERENCES public.captured_artifact(source_id, evidence_scope, artifact_checksum);


--
-- Name: territorial_deed territorial_deed_fact_ref_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.territorial_deed
    ADD CONSTRAINT territorial_deed_fact_ref_fkey FOREIGN KEY (fact_ref) REFERENCES public.fact(fact_id) ON DELETE SET NULL;


--
-- Name: territorial_deed territorial_deed_household_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.territorial_deed
    ADD CONSTRAINT territorial_deed_household_id_fkey FOREIGN KEY (household_id) REFERENCES public.household(household_id) ON DELETE CASCADE;


--
-- Name: territorial_deed territorial_deed_person_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.territorial_deed
    ADD CONSTRAINT territorial_deed_person_id_fkey FOREIGN KEY (person_id) REFERENCES public.person(person_id) ON DELETE CASCADE;


--
-- Name: training_batch training_batch_spec_ref_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.training_batch
    ADD CONSTRAINT training_batch_spec_ref_fkey FOREIGN KEY (spec_ref) REFERENCES public.outcome_batch_spec(content_checksum);


--
-- Name: training_lease training_lease_spec_ref_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.training_lease
    ADD CONSTRAINT training_lease_spec_ref_fkey FOREIGN KEY (spec_ref) REFERENCES public.outcome_batch_spec(content_checksum);


--
-- Name: training_refusal training_refusal_spec_ref_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.training_refusal
    ADD CONSTRAINT training_refusal_spec_ref_fkey FOREIGN KEY (spec_ref) REFERENCES public.outcome_batch_spec(content_checksum);


--
-- Name: SCHEMA public; Type: ACL; Schema: -; Owner: -
--

GRANT USAGE ON SCHEMA public TO operator;
GRANT USAGE ON SCHEMA public TO render_ro;
GRANT USAGE ON SCHEMA public TO activation_operator;
GRANT USAGE ON SCHEMA public TO phase88_watch_writer;
GRANT USAGE ON SCHEMA public TO phase88_timing_writer;
GRANT USAGE ON SCHEMA public TO phase88_smtp_writer;
GRANT USAGE ON SCHEMA public TO phase85_writer;
GRANT USAGE ON SCHEMA public TO backtest_operator;
GRANT USAGE ON SCHEMA public TO learning_operator;
GRANT USAGE ON SCHEMA public TO graph_operator;
GRANT USAGE ON SCHEMA public TO operational_writer;
GRANT USAGE ON SCHEMA public TO research_relationship_writer;


--
-- Name: FUNCTION activation_audit_insert(); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.activation_audit_insert() FROM PUBLIC;


--
-- Name: FUNCTION activation_authority_allowed(activation_schema name); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.activation_authority_allowed(activation_schema name) FROM PUBLIC;
GRANT ALL ON FUNCTION public.activation_authority_allowed(activation_schema name) TO operator;
GRANT ALL ON FUNCTION public.activation_authority_allowed(activation_schema name) TO activation_operator;


--
-- Name: FUNCTION activation_gate_before_insert(); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.activation_gate_before_insert() FROM PUBLIC;


--
-- Name: FUNCTION activation_history_immutable(); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.activation_history_immutable() FROM PUBLIC;


--
-- Name: FUNCTION activation_lock(capability public.capability_kind, instance text); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.activation_lock(capability public.capability_kind, instance text) FROM PUBLIC;
GRANT ALL ON FUNCTION public.activation_lock(capability public.capability_kind, instance text) TO operator;
GRANT ALL ON FUNCTION public.activation_lock(capability public.capability_kind, instance text) TO activation_operator;


--
-- Name: FUNCTION activation_runtime_authority_allowed(activation_schema name); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.activation_runtime_authority_allowed(activation_schema name) FROM PUBLIC;
GRANT ALL ON FUNCTION public.activation_runtime_authority_allowed(activation_schema name) TO operator;
GRANT ALL ON FUNCTION public.activation_runtime_authority_allowed(activation_schema name) TO activation_operator;
GRANT ALL ON FUNCTION public.activation_runtime_authority_allowed(activation_schema name) TO first_party_writer;


--
-- Name: FUNCTION activation_session_lock(capability public.capability_kind, instance text); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.activation_session_lock(capability public.capability_kind, instance text) FROM PUBLIC;
GRANT ALL ON FUNCTION public.activation_session_lock(capability public.capability_kind, instance text) TO operator;
GRANT ALL ON FUNCTION public.activation_session_lock(capability public.capability_kind, instance text) TO activation_operator;
GRANT ALL ON FUNCTION public.activation_session_lock(capability public.capability_kind, instance text) TO first_party_writer;


--
-- Name: FUNCTION activation_session_unlock(capability public.capability_kind, instance text); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.activation_session_unlock(capability public.capability_kind, instance text) FROM PUBLIC;
GRANT ALL ON FUNCTION public.activation_session_unlock(capability public.capability_kind, instance text) TO operator;
GRANT ALL ON FUNCTION public.activation_session_unlock(capability public.capability_kind, instance text) TO activation_operator;
GRANT ALL ON FUNCTION public.activation_session_unlock(capability public.capability_kind, instance text) TO first_party_writer;


--
-- Name: FUNCTION activation_transition_before_insert(); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.activation_transition_before_insert() FROM PUBLIC;


--
-- Name: FUNCTION backtest_checksum(document jsonb); Type: ACL; Schema: public; Owner: -
--

GRANT ALL ON FUNCTION public.backtest_checksum(document jsonb) TO operator;
GRANT ALL ON FUNCTION public.backtest_checksum(document jsonb) TO backtest_operator;


--
-- Name: FUNCTION backtest_claim_run(document jsonb, requested_token text); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.backtest_claim_run(document jsonb, requested_token text) FROM PUBLIC;
GRANT ALL ON FUNCTION public.backtest_claim_run(document jsonb, requested_token text) TO operator;
GRANT ALL ON FUNCTION public.backtest_claim_run(document jsonb, requested_token text) TO backtest_operator;


--
-- Name: FUNCTION backtest_complete_run(requested_run text, requested_token text, results jsonb, household_count integer, label_count integer, exclusion_count integer); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.backtest_complete_run(requested_run text, requested_token text, results jsonb, household_count integer, label_count integer, exclusion_count integer) FROM PUBLIC;
GRANT ALL ON FUNCTION public.backtest_complete_run(requested_run text, requested_token text, results jsonb, household_count integer, label_count integer, exclusion_count integer) TO operator;
GRANT ALL ON FUNCTION public.backtest_complete_run(requested_run text, requested_token text, results jsonb, household_count integer, label_count integer, exclusion_count integer) TO backtest_operator;


--
-- Name: FUNCTION backtest_fail_run(requested_run text, requested_token text, reason text); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.backtest_fail_run(requested_run text, requested_token text, reason text) FROM PUBLIC;
GRANT ALL ON FUNCTION public.backtest_fail_run(requested_run text, requested_token text, reason text) TO operator;
GRANT ALL ON FUNCTION public.backtest_fail_run(requested_run text, requested_token text, reason text) TO backtest_operator;


--
-- Name: FUNCTION backtest_history_immutable(); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.backtest_history_immutable() FROM PUBLIC;


--
-- Name: FUNCTION backtest_run_delete_refused(); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.backtest_run_delete_refused() FROM PUBLIC;


--
-- Name: FUNCTION backtest_write_allowed(); Type: ACL; Schema: public; Owner: -
--

GRANT ALL ON FUNCTION public.backtest_write_allowed() TO operator;
GRANT ALL ON FUNCTION public.backtest_write_allowed() TO backtest_operator;


--
-- Name: FUNCTION candidate_queue_enforce_cooldown(); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.candidate_queue_enforce_cooldown() FROM PUBLIC;


--
-- Name: FUNCTION candidate_queue_profile_owner(); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.candidate_queue_profile_owner() FROM PUBLIC;


--
-- Name: FUNCTION canonical_binding_approval_guard(); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.canonical_binding_approval_guard() FROM PUBLIC;


--
-- Name: FUNCTION evaluation_job_candidate_seed_guard(); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.evaluation_job_candidate_seed_guard() FROM PUBLIC;


--
-- Name: FUNCTION evaluation_seed_candidate_admission_guard(); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.evaluation_seed_candidate_admission_guard() FROM PUBLIC;


--
-- Name: FUNCTION family_relationship_research_guard(); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.family_relationship_research_guard() FROM PUBLIC;


--
-- Name: FUNCTION first_party_admission_allowed(source_schema name, document jsonb); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.first_party_admission_allowed(source_schema name, document jsonb) FROM PUBLIC;


--
-- Name: FUNCTION first_party_append_decisions(source_schema name, decisions jsonb); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.first_party_append_decisions(source_schema name, decisions jsonb) FROM PUBLIC;


--
-- Name: FUNCTION first_party_apply_admissions(source_schema name, admissions jsonb); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.first_party_apply_admissions(source_schema name, admissions jsonb) FROM PUBLIC;


--
-- Name: FUNCTION first_party_apply_transition_guard(); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.first_party_apply_transition_guard() FROM PUBLIC;


--
-- Name: FUNCTION first_party_approve_binding(source_schema name, document jsonb); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.first_party_approve_binding(source_schema name, document jsonb) FROM PUBLIC;
GRANT ALL ON FUNCTION public.first_party_approve_binding(source_schema name, document jsonb) TO mapping_approver;


--
-- Name: FUNCTION first_party_claim_apply(source_schema name, document jsonb, claim_token text); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.first_party_claim_apply(source_schema name, document jsonb, claim_token text) FROM PUBLIC;
GRANT ALL ON FUNCTION public.first_party_claim_apply(source_schema name, document jsonb, claim_token text) TO first_party_writer;


--
-- Name: FUNCTION first_party_complete_apply(source_schema name, receipt jsonb, claim_token text, subjects jsonb, events jsonb, revisions jsonb, links jsonb, quarantines jsonb, assignments jsonb, facts jsonb, slots jsonb, suppressions jsonb, decisions jsonb, admissions jsonb); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.first_party_complete_apply(source_schema name, receipt jsonb, claim_token text, subjects jsonb, events jsonb, revisions jsonb, links jsonb, quarantines jsonb, assignments jsonb, facts jsonb, slots jsonb, suppressions jsonb, decisions jsonb, admissions jsonb) FROM PUBLIC;
GRANT ALL ON FUNCTION public.first_party_complete_apply(source_schema name, receipt jsonb, claim_token text, subjects jsonb, events jsonb, revisions jsonb, links jsonb, quarantines jsonb, assignments jsonb, facts jsonb, slots jsonb, suppressions jsonb, decisions jsonb, admissions jsonb) TO first_party_writer;


--
-- Name: FUNCTION first_party_history_immutable(); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.first_party_history_immutable() FROM PUBLIC;


--
-- Name: FUNCTION first_party_lock_and_validate_admission(source_schema name, effect text); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.first_party_lock_and_validate_admission(source_schema name, effect text) FROM PUBLIC;
GRANT ALL ON FUNCTION public.first_party_lock_and_validate_admission(source_schema name, effect text) TO operator;


--
-- Name: FUNCTION first_party_mapping_session_allowed(); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.first_party_mapping_session_allowed() FROM PUBLIC;


--
-- Name: FUNCTION first_party_mutation_authority_allowed(); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.first_party_mutation_authority_allowed() FROM PUBLIC;
GRANT ALL ON FUNCTION public.first_party_mutation_authority_allowed() TO operator;
GRANT ALL ON FUNCTION public.first_party_mutation_authority_allowed() TO first_party_writer;


--
-- Name: FUNCTION first_party_persist_configured_policy(source_schema name, document jsonb, reviewed_config jsonb, reviewed_config_canonical text); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.first_party_persist_configured_policy(source_schema name, document jsonb, reviewed_config jsonb, reviewed_config_canonical text) FROM PUBLIC;
GRANT ALL ON FUNCTION public.first_party_persist_configured_policy(source_schema name, document jsonb, reviewed_config jsonb, reviewed_config_canonical text) TO first_party_writer;


--
-- Name: FUNCTION first_party_persist_policy(source_schema name, document jsonb); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.first_party_persist_policy(source_schema name, document jsonb) FROM PUBLIC;


--
-- Name: FUNCTION first_party_propose_binding(source_schema name, document jsonb); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.first_party_propose_binding(source_schema name, document jsonb) FROM PUBLIC;
GRANT ALL ON FUNCTION public.first_party_propose_binding(source_schema name, document jsonb) TO first_party_writer;


--
-- Name: FUNCTION first_party_register_source(source_schema name, document jsonb); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.first_party_register_source(source_schema name, document jsonb) FROM PUBLIC;
GRANT ALL ON FUNCTION public.first_party_register_source(source_schema name, document jsonb) TO first_party_writer;


--
-- Name: FUNCTION first_party_scope_origin_valid(scope public.evidence_scope, origin public.first_party_origin_class); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.first_party_scope_origin_valid(scope public.evidence_scope, origin public.first_party_origin_class) FROM PUBLIC;


--
-- Name: FUNCTION first_party_semantic_checksum(document jsonb, excluded_key text); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.first_party_semantic_checksum(document jsonb, excluded_key text) FROM PUBLIC;


--
-- Name: FUNCTION first_party_semantic_writer_allowed(source_schema name); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.first_party_semantic_writer_allowed(source_schema name) FROM PUBLIC;


--
-- Name: FUNCTION graph_address_like(value text); Type: ACL; Schema: public; Owner: -
--

GRANT ALL ON FUNCTION public.graph_address_like(value text) TO operator;
GRANT ALL ON FUNCTION public.graph_address_like(value text) TO graph_operator;


--
-- Name: FUNCTION graph_checksum(document jsonb); Type: ACL; Schema: public; Owner: -
--

GRANT ALL ON FUNCTION public.graph_checksum(document jsonb) TO operator;
GRANT ALL ON FUNCTION public.graph_checksum(document jsonb) TO graph_operator;


--
-- Name: FUNCTION graph_commit_rebuild(receipt jsonb, edges jsonb, expiry public.graph_expiry_reason, projection jsonb); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.graph_commit_rebuild(receipt jsonb, edges jsonb, expiry public.graph_expiry_reason, projection jsonb) FROM PUBLIC;
GRANT ALL ON FUNCTION public.graph_commit_rebuild(receipt jsonb, edges jsonb, expiry public.graph_expiry_reason, projection jsonb) TO operator;
GRANT ALL ON FUNCTION public.graph_commit_rebuild(receipt jsonb, edges jsonb, expiry public.graph_expiry_reason, projection jsonb) TO graph_operator;


--
-- Name: FUNCTION graph_copresence_gates_open(); Type: ACL; Schema: public; Owner: -
--

GRANT ALL ON FUNCTION public.graph_copresence_gates_open() TO operator;
GRANT ALL ON FUNCTION public.graph_copresence_gates_open() TO graph_operator;


--
-- Name: FUNCTION graph_copresence_guard(); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.graph_copresence_guard() FROM PUBLIC;


--
-- Name: FUNCTION graph_evidence_valid(kind public.graph_signal_kind, evidence jsonb); Type: ACL; Schema: public; Owner: -
--

GRANT ALL ON FUNCTION public.graph_evidence_valid(kind public.graph_signal_kind, evidence jsonb) TO operator;
GRANT ALL ON FUNCTION public.graph_evidence_valid(kind public.graph_signal_kind, evidence jsonb) TO graph_operator;


--
-- Name: FUNCTION graph_history_immutable(); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.graph_history_immutable() FROM PUBLIC;


--
-- Name: FUNCTION graph_write_allowed(); Type: ACL; Schema: public; Owner: -
--

GRANT ALL ON FUNCTION public.graph_write_allowed() TO operator;
GRANT ALL ON FUNCTION public.graph_write_allowed() TO graph_operator;


--
-- Name: FUNCTION household_projection_append(p_household_id text, p_projection jsonb, p_checksum text, p_computed_at timestamp with time zone); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.household_projection_append(p_household_id text, p_projection jsonb, p_checksum text, p_computed_at timestamp with time zone) FROM PUBLIC;
GRANT ALL ON FUNCTION public.household_projection_append(p_household_id text, p_projection jsonb, p_checksum text, p_computed_at timestamp with time zone) TO operator;


--
-- Name: FUNCTION identity_link_claim_batch(source_schema name, document jsonb, requested_token text); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.identity_link_claim_batch(source_schema name, document jsonb, requested_token text) FROM PUBLIC;
GRANT ALL ON FUNCTION public.identity_link_claim_batch(source_schema name, document jsonb, requested_token text) TO first_party_writer;


--
-- Name: FUNCTION identity_link_commit_page(source_schema name, requested_batch text, requested_token text, page jsonb); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.identity_link_commit_page(source_schema name, requested_batch text, requested_token text, page jsonb) FROM PUBLIC;
GRANT ALL ON FUNCTION public.identity_link_commit_page(source_schema name, requested_batch text, requested_token text, page jsonb) TO first_party_writer;


--
-- Name: FUNCTION identity_link_history_immutable(); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.identity_link_history_immutable() FROM PUBLIC;


--
-- Name: FUNCTION identity_link_put_records(source_schema name, documents jsonb); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.identity_link_put_records(source_schema name, documents jsonb) FROM PUBLIC;
GRANT ALL ON FUNCTION public.identity_link_put_records(source_schema name, documents jsonb) TO first_party_writer;


--
-- Name: FUNCTION identity_link_resolve_hold(source_schema name, document jsonb); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.identity_link_resolve_hold(source_schema name, document jsonb) FROM PUBLIC;
GRANT ALL ON FUNCTION public.identity_link_resolve_hold(source_schema name, document jsonb) TO first_party_writer;


--
-- Name: FUNCTION identity_repair_disposition_is_web_only(p_disposition_ref text); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.identity_repair_disposition_is_web_only(p_disposition_ref text) FROM PUBLIC;
GRANT ALL ON FUNCTION public.identity_repair_disposition_is_web_only(p_disposition_ref text) TO operator;


--
-- Name: FUNCTION identity_repair_profile_move(p_repair_kind text, p_superseded_profile_id text, p_successor_profile_id text, p_destination_household_id text, p_person_id text, p_display_name text, p_operator text, p_reason text, p_disposition_ref text, p_repaired_at timestamp with time zone, p_research_posture text, p_last_research_attempt_at timestamp with time zone, p_next_refresh_due_at timestamp with time zone); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.identity_repair_profile_move(p_repair_kind text, p_superseded_profile_id text, p_successor_profile_id text, p_destination_household_id text, p_person_id text, p_display_name text, p_operator text, p_reason text, p_disposition_ref text, p_repaired_at timestamp with time zone, p_research_posture text, p_last_research_attempt_at timestamp with time zone, p_next_refresh_due_at timestamp with time zone) FROM PUBLIC;
GRANT ALL ON FUNCTION public.identity_repair_profile_move(p_repair_kind text, p_superseded_profile_id text, p_successor_profile_id text, p_destination_household_id text, p_person_id text, p_display_name text, p_operator text, p_reason text, p_disposition_ref text, p_repaired_at timestamp with time zone, p_research_posture text, p_last_research_attempt_at timestamp with time zone, p_next_refresh_due_at timestamp with time zone) TO operator;


--
-- Name: FUNCTION identity_slot_assignment_fact_owner(); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.identity_slot_assignment_fact_owner() FROM PUBLIC;


--
-- Name: FUNCTION learning_append_promotion(document jsonb, expected_current text); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.learning_append_promotion(document jsonb, expected_current text) FROM PUBLIC;
GRANT ALL ON FUNCTION public.learning_append_promotion(document jsonb, expected_current text) TO operator;
GRANT ALL ON FUNCTION public.learning_append_promotion(document jsonb, expected_current text) TO learning_operator;


--
-- Name: FUNCTION learning_checksum(document jsonb); Type: ACL; Schema: public; Owner: -
--

GRANT ALL ON FUNCTION public.learning_checksum(document jsonb) TO operator;
GRANT ALL ON FUNCTION public.learning_checksum(document jsonb) TO learning_operator;


--
-- Name: FUNCTION learning_claim_training_run(document jsonb); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.learning_claim_training_run(document jsonb) FROM PUBLIC;
GRANT ALL ON FUNCTION public.learning_claim_training_run(document jsonb) TO operator;
GRANT ALL ON FUNCTION public.learning_claim_training_run(document jsonb) TO learning_operator;


--
-- Name: FUNCTION learning_failed_guard_count(guards jsonb); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.learning_failed_guard_count(guards jsonb) FROM PUBLIC;
GRANT ALL ON FUNCTION public.learning_failed_guard_count(guards jsonb) TO operator;
GRANT ALL ON FUNCTION public.learning_failed_guard_count(guards jsonb) TO learning_operator;


--
-- Name: FUNCTION learning_history_immutable(); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.learning_history_immutable() FROM PUBLIC;


--
-- Name: FUNCTION learning_release_training_lease(requested_spec text, requested_token text); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.learning_release_training_lease(requested_spec text, requested_token text) FROM PUBLIC;
GRANT ALL ON FUNCTION public.learning_release_training_lease(requested_spec text, requested_token text) TO operator;
GRANT ALL ON FUNCTION public.learning_release_training_lease(requested_spec text, requested_token text) TO learning_operator;


--
-- Name: FUNCTION learning_write_allowed(); Type: ACL; Schema: public; Owner: -
--

GRANT ALL ON FUNCTION public.learning_write_allowed() TO operator;
GRANT ALL ON FUNCTION public.learning_write_allowed() TO learning_operator;


--
-- Name: FUNCTION mapping_approval_authority_allowed(); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.mapping_approval_authority_allowed() FROM PUBLIC;
GRANT ALL ON FUNCTION public.mapping_approval_authority_allowed() TO operator;
GRANT ALL ON FUNCTION public.mapping_approval_authority_allowed() TO mapping_approver;


--
-- Name: FUNCTION operational_append_alerts(payloads jsonb); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.operational_append_alerts(payloads jsonb) FROM PUBLIC;
GRANT ALL ON FUNCTION public.operational_append_alerts(payloads jsonb) TO operational_writer;


--
-- Name: FUNCTION operational_append_drill(payload jsonb); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.operational_append_drill(payload jsonb) FROM PUBLIC;
GRANT ALL ON FUNCTION public.operational_append_drill(payload jsonb) TO operational_writer;


--
-- Name: FUNCTION operational_append_heartbeat(payload jsonb); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.operational_append_heartbeat(payload jsonb) FROM PUBLIC;
GRANT ALL ON FUNCTION public.operational_append_heartbeat(payload jsonb) TO operational_writer;


--
-- Name: FUNCTION operational_append_stage(payload jsonb); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.operational_append_stage(payload jsonb) FROM PUBLIC;
GRANT ALL ON FUNCTION public.operational_append_stage(payload jsonb) TO operational_writer;


--
-- Name: FUNCTION operational_history_immutable(); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.operational_history_immutable() FROM PUBLIC;


--
-- Name: FUNCTION person_profile_adopt_preprofile_slots(); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.person_profile_adopt_preprofile_slots() FROM PUBLIC;


--
-- Name: FUNCTION person_profile_immutable(); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.person_profile_immutable() FROM PUBLIC;


--
-- Name: FUNCTION person_profile_instantiate(p_profile_id text, p_household_id text, p_person_id text, p_display_name text, p_basis text, p_source_ref text, p_human text, p_instantiated_at timestamp with time zone, p_is_origin_profile boolean); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.person_profile_instantiate(p_profile_id text, p_household_id text, p_person_id text, p_display_name text, p_basis text, p_source_ref text, p_human text, p_instantiated_at timestamp with time zone, p_is_origin_profile boolean) FROM PUBLIC;
GRANT ALL ON FUNCTION public.person_profile_instantiate(p_profile_id text, p_household_id text, p_person_id text, p_display_name text, p_basis text, p_source_ref text, p_human text, p_instantiated_at timestamp with time zone, p_is_origin_profile boolean) TO operator;


--
-- Name: FUNCTION person_profile_no_delete(); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.person_profile_no_delete() FROM PUBLIC;


--
-- Name: FUNCTION person_profile_record_posture(p_profile_id text, p_posture text, p_attempted_at timestamp with time zone, p_next_refresh_due_at timestamp with time zone); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.person_profile_record_posture(p_profile_id text, p_posture text, p_attempted_at timestamp with time zone, p_next_refresh_due_at timestamp with time zone) FROM PUBLIC;
GRANT ALL ON FUNCTION public.person_profile_record_posture(p_profile_id text, p_posture text, p_attempted_at timestamp with time zone, p_next_refresh_due_at timestamp with time zone) TO operator;


--
-- Name: FUNCTION person_profile_seed_slots(); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.person_profile_seed_slots() FROM PUBLIC;


--
-- Name: FUNCTION person_profile_supersede(p_superseded_profile_id text, p_successor_profile_id text, p_repair_kind text, p_operator text, p_reason text, p_disposition_ref text, p_repaired_at timestamp with time zone); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.person_profile_supersede(p_superseded_profile_id text, p_successor_profile_id text, p_repair_kind text, p_operator text, p_reason text, p_disposition_ref text, p_repaired_at timestamp with time zone) FROM PUBLIC;


--
-- Name: FUNCTION person_profile_supersession_append_only(); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.person_profile_supersession_append_only() FROM PUBLIC;


--
-- Name: FUNCTION phase817_digest(value text); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.phase817_digest(value text) FROM PUBLIC;


--
-- Name: FUNCTION phase817_project_revision(); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.phase817_project_revision() FROM PUBLIC;


--
-- Name: FUNCTION phase817_refresh_family_projection(parent_id text); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.phase817_refresh_family_projection(parent_id text) FROM PUBLIC;


--
-- Name: FUNCTION phase817_seed_unknown_family_slots(); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.phase817_seed_unknown_family_slots() FROM PUBLIC;


--
-- Name: FUNCTION phase85_complete_sync(source_schema name, sync_source_id text, sync_scope text, sync_origin text, sync_mapping_version text, sync_cutoff timestamp with time zone, decisions jsonb, transitions jsonb, quarantines jsonb, folio_entries jsonb, pretour_requests jsonb); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.phase85_complete_sync(source_schema name, sync_source_id text, sync_scope text, sync_origin text, sync_mapping_version text, sync_cutoff timestamp with time zone, decisions jsonb, transitions jsonb, quarantines jsonb, folio_entries jsonb, pretour_requests jsonb) FROM PUBLIC;
GRANT ALL ON FUNCTION public.phase85_complete_sync(source_schema name, sync_source_id text, sync_scope text, sync_origin text, sync_mapping_version text, sync_cutoff timestamp with time zone, decisions jsonb, transitions jsonb, quarantines jsonb, folio_entries jsonb, pretour_requests jsonb) TO phase85_writer;


--
-- Name: FUNCTION phase85_delivery_guard(); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.phase85_delivery_guard() FROM PUBLIC;


--
-- Name: FUNCTION phase85_history_immutable(); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.phase85_history_immutable() FROM PUBLIC;


--
-- Name: FUNCTION phase85_persist_mapping(source_schema name, document jsonb); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.phase85_persist_mapping(source_schema name, document jsonb) FROM PUBLIC;
GRANT ALL ON FUNCTION public.phase85_persist_mapping(source_schema name, document jsonb) TO phase85_writer;


--
-- Name: FUNCTION phase85_record_appearance(source_schema name, document jsonb); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.phase85_record_appearance(source_schema name, document jsonb) FROM PUBLIC;
GRANT ALL ON FUNCTION public.phase85_record_appearance(source_schema name, document jsonb) TO phase85_writer;


--
-- Name: FUNCTION phase88_append_only(); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.phase88_append_only() FROM PUBLIC;


--
-- Name: FUNCTION phase88_audit_insert(); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.phase88_audit_insert() FROM PUBLIC;


--
-- Name: FUNCTION phase88_validate_arrays(); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.phase88_validate_arrays() FROM PUBLIC;


--
-- Name: FUNCTION research_relationship_write_allowed(); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.research_relationship_write_allowed() FROM PUBLIC;
GRANT ALL ON FUNCTION public.research_relationship_write_allowed() TO operator;
GRANT ALL ON FUNCTION public.research_relationship_write_allowed() TO research_relationship_writer;


--
-- Name: FUNCTION research_run_profile_owner(); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.research_run_profile_owner() FROM PUBLIC;


--
-- Name: FUNCTION slot_superseded_profile_frozen(); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.slot_superseded_profile_frozen() FROM PUBLIC;


--
-- Name: FUNCTION source_chassis_history_immutable(); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.source_chassis_history_immutable() FROM PUBLIC;


--
-- Name: FUNCTION source_checkpoint_guard(); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.source_checkpoint_guard() FROM PUBLIC;


--
-- Name: FUNCTION source_complete_replay(source_schema name, claim_token text, complete_json jsonb, observations_json jsonb, quarantines_json jsonb, checkpoint_json jsonb); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.source_complete_replay(source_schema name, claim_token text, complete_json jsonb, observations_json jsonb, quarantines_json jsonb, checkpoint_json jsonb) FROM PUBLIC;
GRANT ALL ON FUNCTION public.source_complete_replay(source_schema name, claim_token text, complete_json jsonb, observations_json jsonb, quarantines_json jsonb, checkpoint_json jsonb) TO operator;


--
-- Name: FUNCTION source_mapping_approval_audit(); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.source_mapping_approval_audit() FROM PUBLIC;


--
-- Name: FUNCTION source_mapping_approval_guard(); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.source_mapping_approval_guard() FROM PUBLIC;


--
-- Name: FUNCTION source_mapping_proposal_audit(); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.source_mapping_proposal_audit() FROM PUBLIC;


--
-- Name: FUNCTION source_observation_approved_mapping_guard(); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.source_observation_approved_mapping_guard() FROM PUBLIC;


--
-- Name: FUNCTION source_quarantine_provenance_guard(); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.source_quarantine_provenance_guard() FROM PUBLIC;


--
-- Name: FUNCTION source_recover_replay(source_schema name, fingerprint text, recovery_json jsonb, new_claim_token text); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.source_recover_replay(source_schema name, fingerprint text, recovery_json jsonb, new_claim_token text) FROM PUBLIC;
GRANT ALL ON FUNCTION public.source_recover_replay(source_schema name, fingerprint text, recovery_json jsonb, new_claim_token text) TO operator;


--
-- Name: FUNCTION source_replay_claim_guard(); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.source_replay_claim_guard() FROM PUBLIC;


--
-- Name: FUNCTION source_replay_transition_guard(); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.source_replay_transition_guard() FROM PUBLIC;


--
-- Name: SEQUENCE activation_event_seq; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,USAGE ON SEQUENCE public.activation_event_seq TO activation_operator;


--
-- Name: TABLE activation_gate_evidence; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT ON TABLE public.activation_gate_evidence TO operator;
GRANT SELECT,INSERT ON TABLE public.activation_gate_evidence TO activation_operator;
GRANT SELECT ON TABLE public.activation_gate_evidence TO first_party_writer;


--
-- Name: TABLE activation_required_gate; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT ON TABLE public.activation_required_gate TO operator;
GRANT SELECT ON TABLE public.activation_required_gate TO activation_operator;
GRANT SELECT ON TABLE public.activation_required_gate TO first_party_writer;


--
-- Name: TABLE activation_transition; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT ON TABLE public.activation_transition TO operator;
GRANT SELECT,INSERT ON TABLE public.activation_transition TO activation_operator;
GRANT SELECT ON TABLE public.activation_transition TO first_party_writer;


--
-- Name: TABLE anchor_index; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT ON TABLE public.anchor_index TO render_ro;
GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.anchor_index TO operator;


--
-- Name: TABLE anchor_index_stamp; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT ON TABLE public.anchor_index_stamp TO render_ro;
GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.anchor_index_stamp TO operator;


--
-- Name: TABLE audit; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT ON TABLE public.audit TO render_ro;
GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.audit TO operator;


--
-- Name: SEQUENCE audit_audit_id_seq; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,USAGE ON SEQUENCE public.audit_audit_id_seq TO operator;


--
-- Name: TABLE backtest_candidate_model_version; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT ON TABLE public.backtest_candidate_model_version TO backtest_operator;
GRANT SELECT ON TABLE public.backtest_candidate_model_version TO operator;


--
-- Name: TABLE backtest_cohort_spec; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT ON TABLE public.backtest_cohort_spec TO backtest_operator;
GRANT SELECT ON TABLE public.backtest_cohort_spec TO operator;


--
-- Name: TABLE backtest_label_exclusion; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT ON TABLE public.backtest_label_exclusion TO backtest_operator;
GRANT SELECT ON TABLE public.backtest_label_exclusion TO operator;


--
-- Name: TABLE backtest_label_record; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT ON TABLE public.backtest_label_record TO backtest_operator;
GRANT SELECT ON TABLE public.backtest_label_record TO operator;


--
-- Name: TABLE backtest_run; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT,UPDATE ON TABLE public.backtest_run TO backtest_operator;
GRANT SELECT ON TABLE public.backtest_run TO operator;


--
-- Name: TABLE backtest_snapshot_manifest; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT ON TABLE public.backtest_snapshot_manifest TO backtest_operator;
GRANT SELECT ON TABLE public.backtest_snapshot_manifest TO operator;


--
-- Name: TABLE backtest_variant_result; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT ON TABLE public.backtest_variant_result TO backtest_operator;
GRANT SELECT ON TABLE public.backtest_variant_result TO operator;


--
-- Name: TABLE call_log; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT ON TABLE public.call_log TO render_ro;
GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.call_log TO operator;


--
-- Name: SEQUENCE call_log_call_seq_seq; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,USAGE ON SEQUENCE public.call_log_call_seq_seq TO operator;


--
-- Name: TABLE candidate_admission_history; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT ON TABLE public.candidate_admission_history TO operator;
GRANT SELECT ON TABLE public.candidate_admission_history TO first_party_writer;


--
-- Name: TABLE candidate_queue; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT ON TABLE public.candidate_queue TO render_ro;
GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.candidate_queue TO operator;


--
-- Name: SEQUENCE candidate_queue_queue_seq_seq; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,USAGE ON SEQUENCE public.candidate_queue_queue_seq_seq TO operator;


--
-- Name: TABLE canonical_apply; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT ON TABLE public.canonical_apply TO operator;
GRANT SELECT ON TABLE public.canonical_apply TO first_party_writer;


--
-- Name: TABLE canonical_apply_quarantine; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT ON TABLE public.canonical_apply_quarantine TO operator;
GRANT SELECT ON TABLE public.canonical_apply_quarantine TO first_party_writer;


--
-- Name: TABLE canonical_binding_approval; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT ON TABLE public.canonical_binding_approval TO operator;
GRANT SELECT ON TABLE public.canonical_binding_approval TO first_party_writer;


--
-- Name: TABLE canonical_event_revision; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT ON TABLE public.canonical_event_revision TO operator;
GRANT SELECT ON TABLE public.canonical_event_revision TO first_party_writer;


--
-- Name: TABLE canonical_first_party_event; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT ON TABLE public.canonical_first_party_event TO operator;
GRANT SELECT ON TABLE public.canonical_first_party_event TO first_party_writer;


--
-- Name: TABLE canonical_mapping_binding; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT ON TABLE public.canonical_mapping_binding TO operator;
GRANT SELECT ON TABLE public.canonical_mapping_binding TO first_party_writer;


--
-- Name: TABLE canonical_revision_observation; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT ON TABLE public.canonical_revision_observation TO operator;
GRANT SELECT ON TABLE public.canonical_revision_observation TO first_party_writer;


--
-- Name: TABLE captured_artifact; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT ON TABLE public.captured_artifact TO operator;


--
-- Name: TABLE consent; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT ON TABLE public.consent TO render_ro;
GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.consent TO operator;


--
-- Name: TABLE current_candidate_admission; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT ON TABLE public.current_candidate_admission TO operator;
GRANT SELECT ON TABLE public.current_candidate_admission TO first_party_writer;


--
-- Name: TABLE delivery_receipt; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.delivery_receipt TO operator;


--
-- Name: TABLE detector_decision; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT ON TABLE public.detector_decision TO operator;
GRANT SELECT ON TABLE public.detector_decision TO first_party_writer;


--
-- Name: TABLE detector_decision_dependency; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT ON TABLE public.detector_decision_dependency TO operator;
GRANT SELECT ON TABLE public.detector_decision_dependency TO first_party_writer;


--
-- Name: TABLE detector_policy; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT ON TABLE public.detector_policy TO operator;
GRANT SELECT ON TABLE public.detector_policy TO first_party_writer;


--
-- Name: TABLE dial; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT ON TABLE public.dial TO render_ro;
GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.dial TO operator;


--
-- Name: TABLE enrich_cache; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT ON TABLE public.enrich_cache TO render_ro;
GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.enrich_cache TO operator;


--
-- Name: TABLE entity_route_evidence; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.entity_route_evidence TO operator;


--
-- Name: TABLE evaluation_artifact_lineage; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.evaluation_artifact_lineage TO operator;


--
-- Name: TABLE evaluation_comparison; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.evaluation_comparison TO operator;


--
-- Name: TABLE evaluation_comparison_membership; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.evaluation_comparison_membership TO operator;


--
-- Name: TABLE evaluation_correction_intent; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.evaluation_correction_intent TO operator;


--
-- Name: TABLE evaluation_correction_link; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.evaluation_correction_link TO operator;


--
-- Name: TABLE evaluation_execution_lease; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.evaluation_execution_lease TO operator;


--
-- Name: TABLE evaluation_experiment; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.evaluation_experiment TO operator;


--
-- Name: TABLE evaluation_experiment_membership; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.evaluation_experiment_membership TO operator;


--
-- Name: TABLE evaluation_feedback; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.evaluation_feedback TO operator;


--
-- Name: TABLE evaluation_golden_case_link; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.evaluation_golden_case_link TO operator;


--
-- Name: TABLE evaluation_job; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.evaluation_job TO operator;


--
-- Name: TABLE evaluation_job_event; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.evaluation_job_event TO operator;


--
-- Name: SEQUENCE evaluation_job_sequence; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,USAGE ON SEQUENCE public.evaluation_job_sequence TO operator;


--
-- Name: TABLE evaluation_provider_call; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.evaluation_provider_call TO operator;


--
-- Name: TABLE evaluation_quality_cohort; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.evaluation_quality_cohort TO operator;


--
-- Name: TABLE evaluation_quality_cohort_membership; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.evaluation_quality_cohort_membership TO operator;


--
-- Name: TABLE evaluation_quality_metric; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.evaluation_quality_metric TO operator;


--
-- Name: TABLE evaluation_rubric_version; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.evaluation_rubric_version TO operator;


--
-- Name: TABLE evaluation_run; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.evaluation_run TO operator;


--
-- Name: TABLE evaluation_seed_revision; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.evaluation_seed_revision TO operator;


--
-- Name: TABLE evaluation_stage_event; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.evaluation_stage_event TO operator;


--
-- Name: TABLE evaluation_subject; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.evaluation_subject TO operator;


--
-- Name: TABLE event; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT ON TABLE public.event TO render_ro;
GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.event TO operator;


--
-- Name: SEQUENCE event_id_seq; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,USAGE ON SEQUENCE public.event_id_seq TO operator;


--
-- Name: TABLE exploration_appearance_link; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT ON TABLE public.exploration_appearance_link TO learning_operator;
GRANT SELECT,INSERT ON TABLE public.exploration_appearance_link TO operator;


--
-- Name: TABLE exploration_cohort; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT ON TABLE public.exploration_cohort TO learning_operator;
GRANT SELECT,INSERT ON TABLE public.exploration_cohort TO operator;


--
-- Name: TABLE fact; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT ON TABLE public.fact TO render_ro;
GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.fact TO operator;


--
-- Name: SEQUENCE fact_id_seq; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,USAGE ON SEQUENCE public.fact_id_seq TO operator;


--
-- Name: TABLE fact_source_record; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.fact_source_record TO operator;


--
-- Name: TABLE family_relationship_fact; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT ON TABLE public.family_relationship_fact TO operator;
GRANT SELECT,INSERT ON TABLE public.family_relationship_fact TO research_relationship_writer;


--
-- Name: TABLE family_relationship_hold; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT ON TABLE public.family_relationship_hold TO operator;


--
-- Name: TABLE fastlane_health; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.fastlane_health TO operator;


--
-- Name: TABLE fastlane_processing; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.fastlane_processing TO operator;


--
-- Name: TABLE feed_certification; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT ON TABLE public.feed_certification TO operator;
GRANT SELECT,INSERT ON TABLE public.feed_certification TO phase88_watch_writer;


--
-- Name: TABLE feed_quality_report; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT ON TABLE public.feed_quality_report TO operator;
GRANT SELECT,INSERT ON TABLE public.feed_quality_report TO phase88_watch_writer;


--
-- Name: TABLE feed_timing_sample; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT ON TABLE public.feed_timing_sample TO operator;
GRANT SELECT,INSERT ON TABLE public.feed_timing_sample TO phase88_timing_writer;


--
-- Name: TABLE first_party_fact_projection; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT ON TABLE public.first_party_fact_projection TO operator;
GRANT SELECT ON TABLE public.first_party_fact_projection TO first_party_writer;


--
-- Name: TABLE first_party_slot_projection; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT ON TABLE public.first_party_slot_projection TO operator;
GRANT SELECT ON TABLE public.first_party_slot_projection TO first_party_writer;


--
-- Name: TABLE first_party_source_registration; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT ON TABLE public.first_party_source_registration TO operator;
GRANT SELECT ON TABLE public.first_party_source_registration TO first_party_writer;


--
-- Name: TABLE first_party_subject_assignment; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT ON TABLE public.first_party_subject_assignment TO operator;
GRANT SELECT ON TABLE public.first_party_subject_assignment TO first_party_writer;


--
-- Name: TABLE first_party_subject_node; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT ON TABLE public.first_party_subject_node TO operator;
GRANT SELECT ON TABLE public.first_party_subject_node TO first_party_writer;


--
-- Name: TABLE first_party_suppression_decision; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT ON TABLE public.first_party_suppression_decision TO operator;
GRANT SELECT ON TABLE public.first_party_suppression_decision TO first_party_writer;


--
-- Name: TABLE graph_core_edge; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT,DELETE ON TABLE public.graph_core_edge TO graph_operator;
GRANT SELECT ON TABLE public.graph_core_edge TO operator;


--
-- Name: TABLE graph_edge; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT ON TABLE public.graph_edge TO render_ro;
GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.graph_edge TO operator;
GRANT SELECT,INSERT,DELETE ON TABLE public.graph_edge TO graph_operator;


--
-- Name: TABLE graph_edge_history; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT ON TABLE public.graph_edge_history TO graph_operator;
GRANT SELECT ON TABLE public.graph_edge_history TO operator;


--
-- Name: SEQUENCE graph_edge_history_history_seq_seq; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,USAGE ON SEQUENCE public.graph_edge_history_history_seq_seq TO graph_operator;


--
-- Name: TABLE graph_rebuild_receipt; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT ON TABLE public.graph_rebuild_receipt TO graph_operator;
GRANT SELECT ON TABLE public.graph_rebuild_receipt TO operator;


--
-- Name: TABLE household; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT ON TABLE public.household TO render_ro;
GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.household TO operator;


--
-- Name: TABLE household_projection_receipt; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT ON TABLE public.household_projection_receipt TO operator;


--
-- Name: TABLE household_projection_slot; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT ON TABLE public.household_projection_slot TO operator;


--
-- Name: TABLE identity_fact_assignment; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.identity_fact_assignment TO operator;


--
-- Name: SEQUENCE identity_fact_assignment_assignment_seq_seq; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,USAGE ON SEQUENCE public.identity_fact_assignment_assignment_seq_seq TO operator;


--
-- Name: TABLE identity_hold; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.identity_hold TO operator;


--
-- Name: TABLE identity_link_batch; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT ON TABLE public.identity_link_batch TO first_party_writer;


--
-- Name: TABLE identity_link_hold; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT ON TABLE public.identity_link_hold TO first_party_writer;


--
-- Name: TABLE identity_link_proposal; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT ON TABLE public.identity_link_proposal TO first_party_writer;


--
-- Name: TABLE identity_link_record; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT ON TABLE public.identity_link_record TO first_party_writer;


--
-- Name: TABLE identity_link_record_outcome; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT ON TABLE public.identity_link_record_outcome TO first_party_writer;


--
-- Name: TABLE identity_link_resolution; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT ON TABLE public.identity_link_resolution TO first_party_writer;


--
-- Name: TABLE identity_link_token; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT ON TABLE public.identity_link_token TO first_party_writer;


--
-- Name: TABLE identity_slot_assignment; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.identity_slot_assignment TO operator;


--
-- Name: SEQUENCE identity_slot_assignment_assignment_seq_seq; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,USAGE ON SEQUENCE public.identity_slot_assignment_assignment_seq_seq TO operator;


--
-- Name: TABLE learning_candidate_version; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT ON TABLE public.learning_candidate_version TO learning_operator;
GRANT SELECT ON TABLE public.learning_candidate_version TO operator;


--
-- Name: TABLE match; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT ON TABLE public.match TO render_ro;
GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.match TO operator;


--
-- Name: TABLE merge_decision; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.merge_decision TO operator;


--
-- Name: SEQUENCE merge_decision_decision_seq_seq; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,USAGE ON SEQUENCE public.merge_decision_decision_seq_seq TO operator;


--
-- Name: TABLE model_promotion_event; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT ON TABLE public.model_promotion_event TO learning_operator;
GRANT SELECT ON TABLE public.model_promotion_event TO operator;


--
-- Name: TABLE operational_alert_evaluation; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT ON TABLE public.operational_alert_evaluation TO operator;
GRANT SELECT,INSERT ON TABLE public.operational_alert_evaluation TO operational_writer;


--
-- Name: SEQUENCE operational_alert_evaluation_event_seq_seq; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,USAGE ON SEQUENCE public.operational_alert_evaluation_event_seq_seq TO operational_writer;


--
-- Name: TABLE operational_drill_receipt; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT ON TABLE public.operational_drill_receipt TO operator;
GRANT SELECT,INSERT ON TABLE public.operational_drill_receipt TO operational_writer;


--
-- Name: SEQUENCE operational_drill_receipt_event_seq_seq; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,USAGE ON SEQUENCE public.operational_drill_receipt_event_seq_seq TO operational_writer;


--
-- Name: TABLE operational_stage_success; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT ON TABLE public.operational_stage_success TO operator;
GRANT SELECT,INSERT ON TABLE public.operational_stage_success TO operational_writer;


--
-- Name: SEQUENCE operational_stage_success_event_seq_seq; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,USAGE ON SEQUENCE public.operational_stage_success_event_seq_seq TO operational_writer;


--
-- Name: TABLE operational_supervision_heartbeat; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT ON TABLE public.operational_supervision_heartbeat TO operator;
GRANT SELECT,INSERT ON TABLE public.operational_supervision_heartbeat TO operational_writer;


--
-- Name: SEQUENCE operational_supervision_heartbeat_event_seq_seq; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,USAGE ON SEQUENCE public.operational_supervision_heartbeat_event_seq_seq TO operational_writer;


--
-- Name: TABLE outcome; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT ON TABLE public.outcome TO render_ro;
GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.outcome TO operator;


--
-- Name: TABLE outcome_appearance; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT ON TABLE public.outcome_appearance TO render_ro;
GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.outcome_appearance TO operator;


--
-- Name: TABLE outcome_batch_spec; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT ON TABLE public.outcome_batch_spec TO learning_operator;
GRANT SELECT ON TABLE public.outcome_batch_spec TO operator;


--
-- Name: TABLE outcome_event; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT ON TABLE public.outcome_event TO render_ro;
GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.outcome_event TO operator;


--
-- Name: SEQUENCE outcome_event_event_seq_seq; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,USAGE ON SEQUENCE public.outcome_event_event_seq_seq TO operator;


--
-- Name: TABLE outreach_log; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT ON TABLE public.outreach_log TO render_ro;
GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.outreach_log TO operator;


--
-- Name: TABLE person; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT ON TABLE public.person TO render_ro;
GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.person TO operator;


--
-- Name: TABLE person_profile; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT ON TABLE public.person_profile TO operator;


--
-- Name: TABLE person_profile_supersession; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT ON TABLE public.person_profile_supersession TO operator;


--
-- Name: TABLE phase85_behavior_mapping; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT ON TABLE public.phase85_behavior_mapping TO operator;
GRANT SELECT ON TABLE public.phase85_behavior_mapping TO phase85_writer;


--
-- Name: TABLE phase85_behavior_transition; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT ON TABLE public.phase85_behavior_transition TO operator;
GRANT SELECT ON TABLE public.phase85_behavior_transition TO phase85_writer;


--
-- Name: TABLE phase85_current_behavior_transition; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT ON TABLE public.phase85_current_behavior_transition TO phase85_writer;
GRANT SELECT ON TABLE public.phase85_current_behavior_transition TO operator;
GRANT SELECT ON TABLE public.phase85_current_behavior_transition TO render_ro;


--
-- Name: TABLE phase85_current_folio; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT ON TABLE public.phase85_current_folio TO phase85_writer;
GRANT SELECT ON TABLE public.phase85_current_folio TO operator;
GRANT SELECT ON TABLE public.phase85_current_folio TO render_ro;


--
-- Name: TABLE phase85_pretour_request; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT ON TABLE public.phase85_pretour_request TO operator;
GRANT SELECT ON TABLE public.phase85_pretour_request TO phase85_writer;


--
-- Name: TABLE phase85_current_pretour_request; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT ON TABLE public.phase85_current_pretour_request TO phase85_writer;
GRANT SELECT ON TABLE public.phase85_current_pretour_request TO operator;
GRANT SELECT ON TABLE public.phase85_current_pretour_request TO render_ro;


--
-- Name: TABLE phase85_folio_entry; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT ON TABLE public.phase85_folio_entry TO operator;
GRANT SELECT ON TABLE public.phase85_folio_entry TO phase85_writer;


--
-- Name: TABLE phase85_outcome_appearance; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT ON TABLE public.phase85_outcome_appearance TO operator;
GRANT SELECT ON TABLE public.phase85_outcome_appearance TO phase85_writer;


--
-- Name: TABLE phase85_outcome_quarantine; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT ON TABLE public.phase85_outcome_quarantine TO operator;
GRANT SELECT ON TABLE public.phase85_outcome_quarantine TO phase85_writer;


--
-- Name: TABLE phase85_rate_decision; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT ON TABLE public.phase85_rate_decision TO operator;
GRANT SELECT ON TABLE public.phase85_rate_decision TO phase85_writer;


--
-- Name: TABLE raw_hit; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT ON TABLE public.raw_hit TO render_ro;
GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.raw_hit TO operator;


--
-- Name: TABLE recorded_feed_observation; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT ON TABLE public.recorded_feed_observation TO operator;
GRANT SELECT,INSERT ON TABLE public.recorded_feed_observation TO phase88_watch_writer;


--
-- Name: TABLE recorded_feed_revision; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT ON TABLE public.recorded_feed_revision TO operator;
GRANT SELECT,INSERT ON TABLE public.recorded_feed_revision TO phase88_watch_writer;


--
-- Name: TABLE render; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT ON TABLE public.render TO render_ro;
GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.render TO operator;


--
-- Name: TABLE render_gate_proof; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.render_gate_proof TO operator;


--
-- Name: SEQUENCE render_id_seq; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,USAGE ON SEQUENCE public.render_id_seq TO operator;


--
-- Name: TABLE research_claim; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT ON TABLE public.research_claim TO render_ro;
GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.research_claim TO operator;


--
-- Name: SEQUENCE research_claim_claim_seq_seq; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,USAGE ON SEQUENCE public.research_claim_claim_seq_seq TO operator;


--
-- Name: TABLE research_evidence_record; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT ON TABLE public.research_evidence_record TO operator;
GRANT SELECT ON TABLE public.research_evidence_record TO render_ro;


--
-- Name: SEQUENCE research_evidence_record_record_seq_seq; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,USAGE ON SEQUENCE public.research_evidence_record_record_seq_seq TO operator;


--
-- Name: TABLE research_identity_subject; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.research_identity_subject TO operator;


--
-- Name: SEQUENCE research_identity_subject_confirmation_seq_seq; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,USAGE ON SEQUENCE public.research_identity_subject_confirmation_seq_seq TO operator;


--
-- Name: TABLE research_run; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT ON TABLE public.research_run TO render_ro;
GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.research_run TO operator;


--
-- Name: TABLE retention_run; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.retention_run TO operator;


--
-- Name: SEQUENCE retention_run_retention_run_id_seq; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,USAGE ON SEQUENCE public.retention_run_retention_run_id_seq TO operator;


--
-- Name: TABLE run_state; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT ON TABLE public.run_state TO render_ro;
GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.run_state TO operator;


--
-- Name: SEQUENCE run_state_attempt_seq_seq; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,USAGE ON SEQUENCE public.run_state_attempt_seq_seq TO operator;


--
-- Name: TABLE score; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT ON TABLE public.score TO render_ro;
GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.score TO operator;


--
-- Name: SEQUENCE score_score_seq_seq; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,USAGE ON SEQUENCE public.score_score_seq_seq TO operator;


--
-- Name: TABLE shadow_comparison; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT ON TABLE public.shadow_comparison TO learning_operator;
GRANT SELECT ON TABLE public.shadow_comparison TO operator;


--
-- Name: TABLE slot; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT ON TABLE public.slot TO render_ro;
GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.slot TO operator;


--
-- Name: TABLE smtp_drill_attempt; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT ON TABLE public.smtp_drill_attempt TO operator;
GRANT SELECT,INSERT,UPDATE ON TABLE public.smtp_drill_attempt TO phase88_smtp_writer;


--
-- Name: TABLE smtp_drill_result; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT ON TABLE public.smtp_drill_result TO operator;
GRANT SELECT,INSERT ON TABLE public.smtp_drill_result TO phase88_smtp_writer;


--
-- Name: TABLE source_checkpoint; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT ON TABLE public.source_checkpoint TO operator;


--
-- Name: TABLE source_mapping_approval; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT ON TABLE public.source_mapping_approval TO mapping_approver;
GRANT SELECT ON TABLE public.source_mapping_approval TO operator;
GRANT SELECT ON TABLE public.source_mapping_approval TO first_party_writer;


--
-- Name: TABLE source_mapping_proposal; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT ON TABLE public.source_mapping_proposal TO mapping_approver;
GRANT SELECT,INSERT ON TABLE public.source_mapping_proposal TO operator;
GRANT SELECT ON TABLE public.source_mapping_proposal TO first_party_writer;


--
-- Name: TABLE source_observation; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT ON TABLE public.source_observation TO operator;
GRANT SELECT ON TABLE public.source_observation TO first_party_writer;


--
-- Name: TABLE source_observation_occurrence; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT ON TABLE public.source_observation_occurrence TO operator;


--
-- Name: TABLE source_profile; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT ON TABLE public.source_profile TO operator;


--
-- Name: TABLE source_quarantine; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT ON TABLE public.source_quarantine TO operator;


--
-- Name: TABLE source_record; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.source_record TO operator;


--
-- Name: TABLE source_record_assignment; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.source_record_assignment TO operator;


--
-- Name: SEQUENCE source_record_assignment_assignment_seq_seq; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,USAGE ON SEQUENCE public.source_record_assignment_assignment_seq_seq TO operator;


--
-- Name: TABLE source_replay; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT ON TABLE public.source_replay TO operator;
GRANT SELECT ON TABLE public.source_replay TO first_party_writer;


--
-- Name: TABLE suppression; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT ON TABLE public.suppression TO render_ro;
GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.suppression TO operator;


--
-- Name: TABLE territorial_deed; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.territorial_deed TO operator;


--
-- Name: TABLE training_batch; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT ON TABLE public.training_batch TO learning_operator;
GRANT SELECT ON TABLE public.training_batch TO operator;


--
-- Name: TABLE training_lease; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.training_lease TO learning_operator;
GRANT SELECT ON TABLE public.training_lease TO operator;


--
-- Name: TABLE training_refusal; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT ON TABLE public.training_refusal TO learning_operator;
GRANT SELECT ON TABLE public.training_refusal TO operator;


--
-- Name: TABLE vault_retention_tombstone; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.vault_retention_tombstone TO operator;


--
-- PostgreSQL database dump complete
--

-- Deterministic control-plane rows created by the historical migration series. A
-- schema-only dump cannot carry these, but the live schema fails closed without them.
INSERT INTO public.activation_required_gate (capability_kind, gate_kind) VALUES
    ('patron_crm', 'source_contract'), ('patron_crm', 'identity_map'),
    ('retail_ticketing', 'source_contract'), ('retail_ticketing', 'identity_map'),
    ('pms', 'source_contract'), ('pms', 'identity_map'),
    ('paid_vendor', 'source_contract'), ('paid_vendor', 'permitted_use'),
    ('paid_vendor', 'commercial_classification'),
    ('access_rfid', 'source_contract'), ('access_rfid', 'identity_map'),
    ('access_rfid', 'data_granularity_retention'), ('access_rfid', 'privacy_basis'),
    ('watch_feed', 'source_contract'), ('watch_feed', 'permitted_use'),
    ('watch_feed', 'feed_approval'),
    ('incident_feed', 'source_contract'), ('incident_feed', 'permitted_use'),
    ('incident_feed', 'feed_approval'),
    ('new_flow_delivery', 'mailbox_ownership');

INSERT INTO public.evaluation_rubric_version (rubric_version_id, scope, schema_json)
SELECT 'phase6-v1', scope, '{"legacy":true}'::jsonb
FROM unnest(ARRAY['run','comparison','claim','stage','section']) AS scope;

INSERT INTO public.source_chassis_installation (schema_name, marker) VALUES
    ('public', 'MIP_MANAGED_SCHEMA:phase82:v1');
