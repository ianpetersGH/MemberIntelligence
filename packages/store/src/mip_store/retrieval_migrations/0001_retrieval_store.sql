-- Issue #465 D1: dedicated retrieval evaluation schema.  This file is deliberately
-- outside mip_store/migrations and must never be applied by the primary store runner.

DO $retrieval_role$
DECLARE
    existing RECORD;
    role_comment TEXT;
BEGIN
    SELECT rolcanlogin, rolsuper, rolcreatedb, rolcreaterole, rolreplication,
           rolbypassrls, rolinherit
      INTO existing
      FROM pg_catalog.pg_roles
     WHERE rolname='retrieval_operator';
    IF NOT FOUND THEN
        CREATE ROLE retrieval_operator NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE
            NOREPLICATION NOBYPASSRLS INHERIT;
        COMMENT ON ROLE retrieval_operator IS
            'MIP_MANAGED_ROLE:retrieval:operator:v1';
    ELSE
        SELECT pg_catalog.shobj_description(oid, 'pg_authid')
          INTO role_comment
          FROM pg_catalog.pg_roles
         WHERE rolname='retrieval_operator';
        IF existing.rolcanlogin OR existing.rolsuper OR existing.rolcreatedb
           OR existing.rolcreaterole OR existing.rolreplication OR existing.rolbypassrls
           OR NOT existing.rolinherit
           OR role_comment IS DISTINCT FROM 'MIP_MANAGED_ROLE:retrieval:operator:v1'
           OR EXISTS (
                SELECT 1 FROM pg_catalog.pg_auth_members
                 WHERE member=(SELECT oid FROM pg_catalog.pg_roles
                                WHERE rolname='retrieval_operator')
           ) THEN
            RAISE EXCEPTION 'unsafe or unmarked pre-existing retrieval_operator role';
        END IF;
    END IF;
END
$retrieval_role$;

CREATE TABLE retrieval.schema_marker (
    singleton      BOOLEAN PRIMARY KEY DEFAULT TRUE CHECK (singleton),
    marker         TEXT NOT NULL CHECK (marker='MIP_RETRIEVAL_SCHEMA:v1'),
    installed_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);

INSERT INTO retrieval.schema_marker (singleton, marker)
VALUES (TRUE, 'MIP_RETRIEVAL_SCHEMA:v1');

CREATE TABLE retrieval.retrieval_batch (
    batch_id                 TEXT PRIMARY KEY CHECK (btrim(batch_id)<>''),
    manifest_checksum        CHAR(64) NOT NULL
        CHECK (manifest_checksum ~ '^[0-9a-f]{64}$'),
    config_version           TEXT NOT NULL CHECK (btrim(config_version)<>''),
    config_checksum          CHAR(64) NOT NULL
        CHECK (config_checksum ~ '^[0-9a-f]{64}$'),
    schema_version           TEXT NOT NULL CHECK (btrim(schema_version)<>''),
    schema_checksum          CHAR(64) NOT NULL
        CHECK (schema_checksum ~ '^[0-9a-f]{64}$'),
    pricing_version          TEXT NOT NULL CHECK (btrim(pricing_version)<>''),
    pricing_checksum         CHAR(64) NOT NULL
        CHECK (pricing_checksum ~ '^[0-9a-f]{64}$'),
    requested_ceiling        BIGINT NOT NULL CHECK (requested_ceiling>0),
    created_at               TIMESTAMPTZ NOT NULL,
    sealed_at                TIMESTAMPTZ,
    total_calls              BIGINT NOT NULL DEFAULT 0 CHECK (total_calls>=0),
    completed_calls          BIGINT NOT NULL DEFAULT 0 CHECK (completed_calls>=0),
    failed_calls             BIGINT NOT NULL DEFAULT 0 CHECK (failed_calls>=0),
    computed_cost            NUMERIC NOT NULL DEFAULT 0 CHECK (computed_cost>=0),
    provider_reported_cost   NUMERIC CHECK (provider_reported_cost>=0),
    CONSTRAINT retrieval_batch_totals_closed CHECK (
        completed_calls<=total_calls AND failed_calls<=total_calls
        AND completed_calls+failed_calls<=total_calls
    ),
    CONSTRAINT retrieval_batch_sealed_time_order CHECK (
        sealed_at IS NULL OR sealed_at>=created_at
    )
);

CREATE TABLE retrieval.retrieval_call (
    call_id              TEXT PRIMARY KEY CHECK (btrim(call_id)<>''),
    batch_id             TEXT NOT NULL REFERENCES retrieval.retrieval_batch(batch_id)
                         ON UPDATE RESTRICT ON DELETE RESTRICT,
    subject_ref          TEXT NOT NULL CHECK (btrim(subject_ref)<>''),
    repeat_ordinal       INTEGER NOT NULL CHECK (repeat_ordinal>0),
    mode                 TEXT NOT NULL CHECK (mode IN ('search','research')),
    tier                 TEXT NOT NULL CHECK (tier IN ('cheap','standard','deep')),
    request_document     JSONB NOT NULL CHECK (jsonb_typeof(request_document)='object'),
    request_checksum     CHAR(64) NOT NULL CHECK (request_checksum ~ '^[0-9a-f]{64}$'),
    idempotency_key      TEXT NOT NULL UNIQUE CHECK (btrim(idempotency_key)<>''),
    status               TEXT NOT NULL DEFAULT 'intent_recorded' CHECK (status IN (
                             'intent_recorded','dispatched','outcome_unknown','reconciled',
                             'completed','failed','cancelled'
                         )),
    provider_name        TEXT CHECK (provider_name IS NULL OR btrim(provider_name)<>''),
    created_at           TIMESTAMPTZ NOT NULL,
    CONSTRAINT retrieval_call_batch_subject_repeat_unique
        UNIQUE (batch_id, subject_ref, repeat_ordinal)
);

CREATE TABLE retrieval.retrieval_call_event (
    event_id               TEXT PRIMARY KEY CHECK (btrim(event_id)<>''),
    call_id                TEXT NOT NULL REFERENCES retrieval.retrieval_call(call_id)
                           ON UPDATE RESTRICT ON DELETE RESTRICT,
    kind                   TEXT NOT NULL CHECK (kind IN (
                               'call_intent','dispatch','poll','provider_id_observed',
                               'timeout','reconciliation','terminal'
                           )),
    occurred_at            TIMESTAMPTZ NOT NULL,
    provider_run_id        TEXT CHECK (provider_run_id IS NULL OR btrim(provider_run_id)<>''),
    provider_request_id    TEXT CHECK (
                               provider_request_id IS NULL OR btrim(provider_request_id)<>''
                           ),
    outcome                TEXT CHECK (outcome IN (
                               'ok','provider_failed','cancelled','refused','outcome_unknown'
                           )),
    payload_artifact_id    TEXT CHECK (
                               payload_artifact_id IS NULL OR btrim(payload_artifact_id)<>''
                           ),
    CONSTRAINT retrieval_call_event_kind_outcome_closed CHECK (
        (kind IN ('timeout','reconciliation','terminal') AND outcome IS NOT NULL)
        OR (kind NOT IN ('timeout','reconciliation','terminal') AND outcome IS NULL)
    )
);

CREATE TABLE retrieval.retrieval_result (
    result_id                  TEXT PRIMARY KEY CHECK (btrim(result_id)<>''),
    call_id                    TEXT NOT NULL UNIQUE
                               REFERENCES retrieval.retrieval_call(call_id)
                               ON UPDATE RESTRICT ON DELETE RESTRICT,
    outcome                    TEXT NOT NULL CHECK (outcome IN (
                                   'completed','failed','cancelled'
                               )),
    requests                   BIGINT NOT NULL DEFAULT 0 CHECK (requests>=0),
    billable_units             BIGINT NOT NULL DEFAULT 0 CHECK (billable_units>=0),
    configured_price           NUMERIC CHECK (configured_price>=0),
    computed_cost              NUMERIC NOT NULL DEFAULT 0 CHECK (computed_cost>=0),
    provider_reported_cost     NUMERIC CHECK (provider_reported_cost>=0),
    raw_artifacts              JSONB NOT NULL DEFAULT '[]'::jsonb
                               CHECK (jsonb_typeof(raw_artifacts)='array'),
    admitted_artifacts         JSONB NOT NULL DEFAULT '[]'::jsonb
                               CHECK (jsonb_typeof(admitted_artifacts)='array'),
    provider_run_id            TEXT CHECK (
                                   provider_run_id IS NULL OR btrim(provider_run_id)<>''
                               ),
    provider_request_id        TEXT CHECK (
                                   provider_request_id IS NULL OR btrim(provider_request_id)<>''
                               ),
    recorded_at                TIMESTAMPTZ NOT NULL
);

CREATE TABLE retrieval.retrieval_quarantine (
    quarantine_id       TEXT PRIMARY KEY CHECK (btrim(quarantine_id)<>''),
    call_id             TEXT NOT NULL REFERENCES retrieval.retrieval_call(call_id)
                        ON UPDATE RESTRICT ON DELETE RESTRICT,
    admission_outcome   TEXT NOT NULL CHECK (admission_outcome IN (
                            'admitted','rejected','quarantined'
                        )),
    source_document     JSONB NOT NULL CHECK (jsonb_typeof(source_document)='object'),
    recorded_at         TIMESTAMPTZ NOT NULL
);

CREATE INDEX retrieval_batch_created_idx
    ON retrieval.retrieval_batch (created_at, batch_id);
CREATE INDEX retrieval_call_batch_status_idx
    ON retrieval.retrieval_call (batch_id, status, created_at, call_id);
CREATE INDEX retrieval_call_reconciliation_idx
    ON retrieval.retrieval_call (status, call_id)
    WHERE status IN ('outcome_unknown','reconciled');
CREATE INDEX retrieval_call_event_history_idx
    ON retrieval.retrieval_call_event (call_id, occurred_at, event_id);
CREATE INDEX retrieval_call_event_provider_run_idx
    ON retrieval.retrieval_call_event (provider_run_id)
    WHERE provider_run_id IS NOT NULL;
CREATE INDEX retrieval_result_outcome_idx
    ON retrieval.retrieval_result (outcome, recorded_at, result_id);
CREATE INDEX retrieval_quarantine_call_idx
    ON retrieval.retrieval_quarantine (call_id, recorded_at, quarantine_id);

CREATE FUNCTION retrieval.refuse_immutable_mutation() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION '% is append-only and immutable', TG_TABLE_NAME
        USING ERRCODE='55000';
END
$$;

CREATE TRIGGER retrieval_call_event_immutable
BEFORE UPDATE OR DELETE ON retrieval.retrieval_call_event
FOR EACH ROW EXECUTE FUNCTION retrieval.refuse_immutable_mutation();

CREATE TRIGGER retrieval_result_immutable
BEFORE UPDATE OR DELETE ON retrieval.retrieval_result
FOR EACH ROW EXECUTE FUNCTION retrieval.refuse_immutable_mutation();

CREATE TRIGGER retrieval_quarantine_immutable
BEFORE UPDATE OR DELETE ON retrieval.retrieval_quarantine
FOR EACH ROW EXECUTE FUNCTION retrieval.refuse_immutable_mutation();

REVOKE ALL ON SCHEMA retrieval FROM PUBLIC;
REVOKE ALL ON ALL TABLES IN SCHEMA retrieval FROM PUBLIC;
REVOKE ALL ON ALL FUNCTIONS IN SCHEMA retrieval FROM PUBLIC;

GRANT USAGE ON SCHEMA retrieval TO retrieval_operator;
GRANT SELECT ON retrieval.schema_marker, retrieval.schema_migrations
    TO retrieval_operator;
GRANT SELECT, INSERT, UPDATE ON retrieval.retrieval_batch, retrieval.retrieval_call
    TO retrieval_operator;
GRANT SELECT, INSERT ON retrieval.retrieval_call_event, retrieval.retrieval_result,
    retrieval.retrieval_quarantine TO retrieval_operator;
