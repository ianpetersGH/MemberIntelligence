-- Issue #369: immutable reviewed profile batches plus append-only attempt/result history.

CREATE TABLE public.bootstrap_research_batch (
    batch_id text PRIMARY KEY,
    batch_checksum text NOT NULL UNIQUE,
    kind text NOT NULL,
    source_manifest_checksum text NOT NULL,
    source_content_checksum text NOT NULL,
    planned_by text NOT NULL,
    decision_ref text NOT NULL,
    profile_count integer NOT NULL,
    registered_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT bootstrap_research_batch_id_check
        CHECK (batch_id ~ '^bootstrap-batch-[0-9a-f]{24}$'),
    CONSTRAINT bootstrap_research_batch_checksum_check
        CHECK (batch_checksum ~ '^[0-9a-f]{64}$'),
    CONSTRAINT bootstrap_research_batch_kind_check
        CHECK (kind IN ('initial', 'rerun')),
    CONSTRAINT bootstrap_research_batch_manifest_checksum_check
        CHECK (source_manifest_checksum ~ '^[0-9a-f]{64}$'),
    CONSTRAINT bootstrap_research_batch_content_checksum_check
        CHECK (source_content_checksum ~ '^[0-9a-f]{64}$'),
    CONSTRAINT bootstrap_research_batch_planned_by_check CHECK (btrim(planned_by) <> ''),
    CONSTRAINT bootstrap_research_batch_decision_ref_check CHECK (btrim(decision_ref) <> ''),
    CONSTRAINT bootstrap_research_batch_profile_count_check CHECK (profile_count > 0)
);

CREATE UNIQUE INDEX person_profile_full_owner_idx
    ON public.person_profile(profile_id, household_id, person_id);

CREATE TABLE public.bootstrap_research_batch_profile (
    batch_id text NOT NULL REFERENCES public.bootstrap_research_batch(batch_id) ON DELETE RESTRICT,
    ordinal integer NOT NULL,
    kind text NOT NULL,
    household_id text NOT NULL,
    person_id text NOT NULL,
    profile_id text NOT NULL,
    PRIMARY KEY (batch_id, ordinal),
    UNIQUE (batch_id, profile_id),
    CONSTRAINT bootstrap_research_batch_profile_kind_check
        CHECK (kind IN ('initial', 'rerun')),
    CONSTRAINT bootstrap_research_batch_profile_ordinal_check CHECK (ordinal > 0),
    CONSTRAINT bootstrap_research_batch_profile_owner_fk
        FOREIGN KEY (profile_id, household_id, person_id)
        REFERENCES public.person_profile(profile_id, household_id, person_id) ON DELETE RESTRICT
);

CREATE UNIQUE INDEX bootstrap_research_initial_profile_once_idx
    ON public.bootstrap_research_batch_profile(profile_id) WHERE kind = 'initial';

CREATE TABLE public.bootstrap_research_attempt (
    attempt_id text PRIMARY KEY,
    batch_id text NOT NULL,
    profile_id text NOT NULL,
    attempt_number integer NOT NULL,
    started_at timestamptz NOT NULL,
    UNIQUE (batch_id, profile_id, attempt_number),
    CONSTRAINT bootstrap_research_attempt_id_check
        CHECK (attempt_id ~ '^bootstrap-attempt-[0-9a-f]{24}$'),
    CONSTRAINT bootstrap_research_attempt_number_check CHECK (attempt_number > 0),
    CONSTRAINT bootstrap_research_attempt_profile_fk
        FOREIGN KEY (batch_id, profile_id)
        REFERENCES public.bootstrap_research_batch_profile(batch_id, profile_id) ON DELETE RESTRICT
);

CREATE TABLE public.bootstrap_research_attempt_result (
    attempt_id text PRIMARY KEY
        REFERENCES public.bootstrap_research_attempt(attempt_id) ON DELETE RESTRICT,
    outcome text NOT NULL,
    identity_status public.identity_status,
    r1_run_id text REFERENCES public.research_run(run_id) ON DELETE RESTRICT,
    r2_run_id text REFERENCES public.research_run(run_id) ON DELETE RESTRICT,
    r1_cached boolean NOT NULL DEFAULT false,
    r2_cached boolean NOT NULL DEFAULT false,
    marginal_spend numeric(12,4) NOT NULL DEFAULT 0,
    review_state public.review_state,
    review_reasons jsonb NOT NULL DEFAULT '[]'::jsonb,
    failure_type text,
    completed_at timestamptz NOT NULL,
    CONSTRAINT bootstrap_research_attempt_result_outcome_check
        CHECK (outcome IN ('confirmed','ambiguous','not_found','refused','failed','cached')),
    CONSTRAINT bootstrap_research_attempt_result_spend_check CHECK (marginal_spend >= 0),
    CONSTRAINT bootstrap_research_attempt_result_reasons_check
        CHECK (jsonb_typeof(review_reasons) = 'array'),
    CONSTRAINT bootstrap_research_attempt_result_failure_check CHECK (
        (outcome = 'failed' AND failure_type IS NOT NULL AND btrim(failure_type) <> '')
        OR (outcome <> 'failed' AND failure_type IS NULL)
    ),
    CONSTRAINT bootstrap_research_attempt_result_run_pair_check CHECK (
        (outcome = 'failed') OR (r1_run_id IS NOT NULL AND r2_run_id IS NOT NULL)
    ),
    CONSTRAINT bootstrap_research_attempt_result_cached_check CHECK (
        outcome <> 'cached' OR (r1_cached AND r2_cached AND marginal_spend = 0)
    ),
    CONSTRAINT bootstrap_research_attempt_result_identity_check CHECK (
        (outcome = 'confirmed' AND identity_status = 'CONFIRMED')
        OR (outcome = 'ambiguous' AND identity_status = 'AMBIGUOUS')
        OR (outcome = 'not_found' AND identity_status = 'NOT_FOUND')
        OR outcome IN ('refused','failed','cached')
    )
);

CREATE FUNCTION public.audit_bootstrap_research_write() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'pg_catalog'
AS $$
DECLARE row_json jsonb := to_jsonb(NEW);
DECLARE object_id text;
BEGIN
    object_id := COALESCE(row_json->>'attempt_id', row_json->>'batch_id', '(unknown)');
    EXECUTE pg_catalog.format(
        'INSERT INTO %I.audit(actor,action,object_kind,object_id) '
        'VALUES (%I.mip_actor(),$1,$2,$3)', TG_TABLE_SCHEMA, TG_TABLE_SCHEMA
    ) USING pg_catalog.lower(TG_OP), TG_TABLE_NAME, object_id;
    RETURN NULL;
END;
$$;

CREATE TRIGGER audit_bootstrap_research_batch_trg
    AFTER INSERT ON public.bootstrap_research_batch
    FOR EACH ROW EXECUTE FUNCTION public.audit_bootstrap_research_write();
CREATE TRIGGER audit_bootstrap_research_batch_profile_trg
    AFTER INSERT ON public.bootstrap_research_batch_profile
    FOR EACH ROW EXECUTE FUNCTION public.audit_bootstrap_research_write();
CREATE TRIGGER audit_bootstrap_research_attempt_trg
    AFTER INSERT ON public.bootstrap_research_attempt
    FOR EACH ROW EXECUTE FUNCTION public.audit_bootstrap_research_write();
CREATE TRIGGER audit_bootstrap_research_attempt_result_trg
    AFTER INSERT ON public.bootstrap_research_attempt_result
    FOR EACH ROW EXECUTE FUNCTION public.audit_bootstrap_research_write();

CREATE TRIGGER immutable_bootstrap_research_batch_trg
    BEFORE UPDATE OR DELETE ON public.bootstrap_research_batch
    FOR EACH ROW EXECUTE FUNCTION public.reject_identity_repair_mutation();
CREATE TRIGGER immutable_bootstrap_research_batch_profile_trg
    BEFORE UPDATE OR DELETE ON public.bootstrap_research_batch_profile
    FOR EACH ROW EXECUTE FUNCTION public.reject_identity_repair_mutation();
CREATE TRIGGER immutable_bootstrap_research_attempt_trg
    BEFORE UPDATE OR DELETE ON public.bootstrap_research_attempt
    FOR EACH ROW EXECUTE FUNCTION public.reject_identity_repair_mutation();
CREATE TRIGGER immutable_bootstrap_research_attempt_result_trg
    BEFORE UPDATE OR DELETE ON public.bootstrap_research_attempt_result
    FOR EACH ROW EXECUTE FUNCTION public.reject_identity_repair_mutation();

REVOKE ALL ON TABLE public.bootstrap_research_batch FROM PUBLIC;
REVOKE ALL ON TABLE public.bootstrap_research_batch_profile FROM PUBLIC;
REVOKE ALL ON TABLE public.bootstrap_research_attempt FROM PUBLIC;
REVOKE ALL ON TABLE public.bootstrap_research_attempt_result FROM PUBLIC;
GRANT SELECT, INSERT ON TABLE public.bootstrap_research_batch TO operator;
GRANT SELECT, INSERT ON TABLE public.bootstrap_research_batch_profile TO operator;
GRANT SELECT, INSERT ON TABLE public.bootstrap_research_attempt TO operator;
GRANT SELECT, INSERT ON TABLE public.bootstrap_research_attempt_result TO operator;
