-- Issue #618 S3: persistence for the six-dimension named-feature layer.
-- feature_measurement: append-only rows for one named feature (mip_contracts.features).
-- feature_admission_event: append-only, compare-and-set ledger of admission transitions
-- (mip_contracts.calibration.FeatureAdmissionEvent; #622 owns the trial/adopt/rollback
-- judgment, #618 provides the ablation hook and this writer).

CREATE TABLE public.feature_measurement (
    measurement_id          text PRIMARY KEY,
    household_id            text NOT NULL REFERENCES public.household(household_id),
    person_id               text,
    feature_key              text NOT NULL,
    feature_version           integer NOT NULL,
    dimension                 text NOT NULL,
    attribution                text NOT NULL,
    availability                text NOT NULL,
    value                       numeric,
    band_low                    bigint,
    band_high                   bigint,
    currency                    text,
    status                      text NOT NULL,
    admission_decision_ref      text,
    computed_as_of              date NOT NULL,
    recorded_at                 timestamptz NOT NULL DEFAULT now(),
    document                    jsonb NOT NULL,
    CONSTRAINT feature_measurement_id_check
        CHECK (btrim(measurement_id) <> ''),
    CONSTRAINT feature_measurement_key_check
        CHECK (btrim(feature_key) <> ''),
    CONSTRAINT feature_measurement_version_check
        CHECK (feature_version >= 1),
    CONSTRAINT feature_measurement_dimension_check CHECK (dimension IN (
        'capacity', 'engagement', 'use_case_fit', 'regional_attachment',
        'member_relationships', 'buying_readiness'
    )),
    CONSTRAINT feature_measurement_attribution_check CHECK (attribution IN (
        'personal', 'household_joint', 'company_or_fund', 'family_proxy',
        'possible_path', 'confirmed_direct'
    )),
    CONSTRAINT feature_measurement_availability_check CHECK (availability IN (
        'available', 'unavailable_no_source', 'unavailable_no_producer',
        'unavailable_identity_unconfirmed', 'contradicted'
    )),
    CONSTRAINT feature_measurement_status_check
        CHECK (status IN ('descriptive', 'provisional_heuristic', 'fitted')),
    CONSTRAINT feature_measurement_band_check
        CHECK (band_low IS NULL OR band_high IS NULL OR band_low <= band_high),
    CONSTRAINT feature_measurement_currency_check
        CHECK (currency IS NULL OR band_low IS NOT NULL OR band_high IS NOT NULL),
    -- Missing inputs are unknown, not a poor opportunity (#614 fixed decision; §3.1):
    -- a measurement never carries a value while it declares itself unavailable.
    CONSTRAINT feature_unknown_has_no_value CHECK (
        availability = 'available'
        OR (value IS NULL AND band_low IS NULL AND band_high IS NULL)
    ),
    -- A relative's or a company's fact never fills the subject's own feature slot (ADR-0026
    -- protected surface; §3.2 point 4 — family/company lanes are named, not general-purpose).
    CONSTRAINT feature_relative_lane CHECK (
        attribution NOT IN ('family_proxy', 'company_or_fund')
        OR feature_key LIKE 'family\_%' ESCAPE '\'
        OR feature_key LIKE 'affiliated\_%' ESCAPE '\'
    ),
    CONSTRAINT feature_household_joint_person_check
        CHECK ((attribution = 'household_joint') = (person_id IS NULL)),
    CONSTRAINT feature_measurement_document_type_check
        CHECK (jsonb_typeof(document) = 'object'),
    CONSTRAINT feature_document_agrees CHECK (
        document->>'measurement_id' IS NOT DISTINCT FROM measurement_id
        AND document->>'household_id' IS NOT DISTINCT FROM household_id
        AND document->>'person_id' IS NOT DISTINCT FROM person_id
        AND document->>'feature_key' IS NOT DISTINCT FROM feature_key
        AND (document->>'feature_version')::integer IS NOT DISTINCT FROM feature_version
        AND document->>'dimension' IS NOT DISTINCT FROM dimension
        AND document->>'attribution' IS NOT DISTINCT FROM attribution
        AND document->>'availability' IS NOT DISTINCT FROM availability
        AND document->>'status' IS NOT DISTINCT FROM status
        AND (document->>'computed_as_of')::date IS NOT DISTINCT FROM computed_as_of
    )
);

-- Idempotency identity for append: NULL person_id (household_joint) still participates in
-- uniqueness via coalesce, so two joint measurements for the same feature/date collide too.
CREATE UNIQUE INDEX feature_measurement_identity_idx ON public.feature_measurement (
    household_id, COALESCE(person_id, ''), feature_key, feature_version, computed_as_of
);

CREATE INDEX feature_measurement_household_idx
    ON public.feature_measurement (household_id, feature_key, computed_as_of DESC);

CREATE OR REPLACE FUNCTION public.feature_measurement_immutable() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'pg_catalog'
    AS $$
BEGIN
    RAISE EXCEPTION 'feature_measurement rows are append-only; updates are refused'
        USING ERRCODE = 'MI090';
END;
$$;

CREATE OR REPLACE FUNCTION public.feature_measurement_no_delete() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'pg_catalog'
    AS $$
BEGIN
    RAISE EXCEPTION 'feature_measurement rows are append-only; deletes are refused'
        USING ERRCODE = 'MI090';
END;
$$;

CREATE TRIGGER feature_measurement_immutable_trg BEFORE UPDATE ON public.feature_measurement
    FOR EACH ROW EXECUTE FUNCTION public.feature_measurement_immutable();

CREATE TRIGGER feature_measurement_no_delete_trg BEFORE DELETE ON public.feature_measurement
    FOR EACH ROW EXECUTE FUNCTION public.feature_measurement_no_delete();

GRANT SELECT, INSERT ON public.feature_measurement TO operator;
GRANT SELECT ON public.feature_measurement TO render_ro;

--
-- feature_admission_event: append-only compare-and-set ledger, one sequence per feature_key.
--

CREATE TABLE public.feature_admission_event (
    sequence               bigint NOT NULL,
    event_id               text NOT NULL UNIQUE,
    feature_key             text NOT NULL,
    from_state               text,
    to_state                 text NOT NULL,
    feature_version           integer NOT NULL,
    rollback_to_version       integer,
    decision_source           text NOT NULL,
    decision_ref              text NOT NULL,
    evaluation_ref            text,
    recorded_at               timestamptz NOT NULL DEFAULT now(),
    content_checksum          text NOT NULL,
    CONSTRAINT feature_admission_event_id_check
        CHECK (btrim(event_id) <> ''),
    CONSTRAINT feature_admission_event_key_check
        CHECK (btrim(feature_key) <> ''),
    CONSTRAINT feature_admission_event_sequence_check
        CHECK (sequence >= 1),
    CONSTRAINT feature_admission_event_from_state_check
        CHECK (from_state IS NULL OR from_state IN (
            'not_admitted', 'trial', 'admitted', 'rolled_back'
        )),
    CONSTRAINT feature_admission_event_to_state_check
        CHECK (to_state IN ('not_admitted', 'trial', 'admitted', 'rolled_back')),
    CONSTRAINT feature_admission_event_state_change_check
        CHECK (from_state IS DISTINCT FROM to_state),
    CONSTRAINT feature_admission_event_version_check
        CHECK (feature_version >= 1),
    CONSTRAINT feature_admission_event_rollback_version_check
        CHECK (rollback_to_version IS NULL OR rollback_to_version >= 1),
    -- Only a rollback names a rollback target, and every rollback must.
    CONSTRAINT feature_admission_event_rollback_shape_check
        CHECK ((to_state = 'rolled_back') = (rollback_to_version IS NOT NULL)),
    CONSTRAINT feature_admission_event_decision_source_check CHECK (decision_source IN (
        'registry_declaration', 'automatic_evaluation', 'automatic_rollback'
    )),
    CONSTRAINT feature_admission_event_automatic_rollback_check CHECK (
        decision_source <> 'automatic_rollback' OR to_state = 'rolled_back'
    ),
    CONSTRAINT feature_admission_event_decision_ref_check
        CHECK (btrim(decision_ref) <> ''),
    CONSTRAINT feature_admission_event_checksum_check
        CHECK (content_checksum ~ '^[0-9a-f]{64}$'),
    -- Sequence is per feature_key (one ledger per key), not a single global counter.
    CONSTRAINT feature_admission_event_pkey PRIMARY KEY (feature_key, sequence)
);

CREATE OR REPLACE FUNCTION public.feature_admission_event_immutable() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'pg_catalog'
    AS $$
BEGIN
    RAISE EXCEPTION 'feature_admission_event rows are append-only; updates are refused'
        USING ERRCODE = 'MI090';
END;
$$;

CREATE OR REPLACE FUNCTION public.feature_admission_event_no_delete() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'pg_catalog'
    AS $$
BEGIN
    RAISE EXCEPTION 'feature_admission_event rows are append-only; deletes are refused'
        USING ERRCODE = 'MI090';
END;
$$;

CREATE TRIGGER feature_admission_event_immutable_trg
    BEFORE UPDATE ON public.feature_admission_event
    FOR EACH ROW EXECUTE FUNCTION public.feature_admission_event_immutable();

CREATE TRIGGER feature_admission_event_no_delete_trg
    BEFORE DELETE ON public.feature_admission_event
    FOR EACH ROW EXECUTE FUNCTION public.feature_admission_event_no_delete();

-- The compare-and-set append: the caller states the sequence it believes is current for
-- this feature_key's ledger (0 for "no history yet"); a concurrent writer that landed
-- first makes the second caller's expectation stale and this raises rather than silently
-- reordering history. Modelled on learning_append_promotion (migration 0001).
CREATE FUNCTION public.feature_admission_append(
    p_event_id text,
    p_feature_key text,
    p_from_state text,
    p_to_state text,
    p_feature_version integer,
    p_rollback_to_version integer,
    p_decision_source text,
    p_decision_ref text,
    p_evaluation_ref text,
    p_recorded_at timestamptz,
    p_content_checksum text,
    expected_sequence bigint
) RETURNS bigint
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path TO pg_catalog, public
    AS $$
DECLARE latest RECORD; live_sequence BIGINT; next_sequence BIGINT;
BEGIN
    -- A row-level FOR UPDATE below locks nothing when this feature_key has no rows yet, so
    -- a second concurrent "first event for this key" writer would otherwise race the
    -- feature_key/sequence primary key instead of getting a clean CAS refusal. The
    -- transaction-scoped advisory lock serializes every writer for one feature_key,
    -- released automatically at commit or rollback.
    PERFORM pg_advisory_xact_lock(hashtextextended(p_feature_key, 0));
    SELECT * INTO latest FROM public.feature_admission_event
     WHERE feature_key = p_feature_key
     ORDER BY sequence DESC LIMIT 1 FOR UPDATE;
    IF FOUND THEN
        live_sequence := latest.sequence;
        IF latest.to_state IS DISTINCT FROM p_from_state THEN
            RAISE EXCEPTION 'admission event from_state disagrees with the ledger''s current state'
                USING ERRCODE = 'MI090';
        END IF;
    ELSE
        live_sequence := 0;
        IF p_from_state IS NOT NULL THEN
            RAISE EXCEPTION 'the first admission event for a feature_key must have no from_state'
                USING ERRCODE = 'MI090';
        END IF;
    END IF;
    IF live_sequence <> expected_sequence THEN
        RAISE EXCEPTION 'the feature_key % admission ledger is at sequence %, not %',
            p_feature_key, live_sequence, expected_sequence
            USING ERRCODE = 'MI090';
    END IF;
    next_sequence := live_sequence + 1;
    INSERT INTO public.feature_admission_event (
        sequence, event_id, feature_key, from_state, to_state, feature_version,
        rollback_to_version, decision_source, decision_ref, evaluation_ref, recorded_at,
        content_checksum
    ) VALUES (
        next_sequence, p_event_id, p_feature_key, p_from_state, p_to_state,
        p_feature_version, p_rollback_to_version, p_decision_source, p_decision_ref,
        p_evaluation_ref, p_recorded_at, p_content_checksum
    );
    RETURN next_sequence;
END;
$$;

REVOKE ALL ON FUNCTION public.feature_admission_append(
    text, text, text, text, integer, integer, text, text, text, timestamptz, text, bigint
) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.feature_admission_append(
    text, text, text, text, integer, integer, text, text, text, timestamptz, text, bigint
) TO operator;

GRANT SELECT, INSERT ON public.feature_admission_event TO operator;
GRANT SELECT ON public.feature_admission_event TO render_ro;
