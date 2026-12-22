-- Issue #525 S3.2: retrieval promotion ledger and retrieval research-run provenance.
-- Spec: specs/Issue-525-Retrieval-Anchor-Bridge-Spec.md §9.

-- This migration is applied atomically. PostgreSQL does not permit a newly added enum
-- label to be used as an enum literal before the transaction commits, so every check in
-- this file compares call_site through text.
ALTER TYPE public.call_site ADD VALUE 'RETRIEVAL';

ALTER TABLE public.research_run
    ADD CONSTRAINT research_run_retrieval_provenance_check CHECK (
        call_site::text <> 'RETRIEVAL'
        OR (model IS NULL AND gateway IS NOT NULL)
    );

CREATE TABLE public.retrieval_promotion (
    promotion_id          text PRIMARY KEY,
    retrieval_batch_id    text NOT NULL,
    retrieval_call_ids    jsonb NOT NULL,
    household_id          text NOT NULL,
    person_id             text NOT NULL,
    profile_id            text NOT NULL,
    disposition           text NOT NULL,
    reasons               jsonb NOT NULL DEFAULT '[]'::jsonb,
    anchor_ids            jsonb NOT NULL DEFAULT '[]'::jsonb,
    retrieval_run_id      text REFERENCES public.research_run(run_id) ON DELETE RESTRICT,
    rerun_batch_id        text REFERENCES public.bootstrap_research_batch(batch_id) ON DELETE RESTRICT,
    promoted_at           timestamptz NOT NULL,
    evidence_promoted_at  timestamptz,
    evidence_record_ids   jsonb NOT NULL DEFAULT '[]'::jsonb,
    UNIQUE (retrieval_batch_id, profile_id),
    CONSTRAINT retrieval_promotion_id_check
        CHECK (promotion_id ~ '^promotion-[0-9a-f]{24}$'),
    CONSTRAINT retrieval_promotion_call_ids_array_check
        CHECK (
            jsonb_typeof(retrieval_call_ids) = 'array'
            AND jsonb_array_length(retrieval_call_ids) > 0
        ),
    CONSTRAINT retrieval_promotion_reasons_array_check
        CHECK (jsonb_typeof(reasons) = 'array'),
    CONSTRAINT retrieval_promotion_anchor_ids_array_check
        CHECK (jsonb_typeof(anchor_ids) = 'array'),
    CONSTRAINT retrieval_promotion_evidence_ids_array_check
        CHECK (jsonb_typeof(evidence_record_ids) = 'array'),
    CONSTRAINT retrieval_promotion_disposition_check CHECK (disposition IN
        ('anchored','conflicting','no_anchor','unconfirmed','already_confirmed')),
    CONSTRAINT retrieval_promotion_anchored_shape CHECK (
        (disposition = 'anchored') = (jsonb_array_length(anchor_ids) > 0)),
    CONSTRAINT retrieval_promotion_owner_fk
        FOREIGN KEY (profile_id, household_id, person_id)
        REFERENCES public.person_profile(profile_id, household_id, person_id) ON DELETE RESTRICT
);

CREATE INDEX retrieval_promotion_batch_idx
    ON public.retrieval_promotion(retrieval_batch_id, profile_id);

-- INSERT is always the disposition receipt. Evidence can be attached only later through
-- retrieval_promotion_record_evidence(); permitting these fields on INSERT would be a
-- second, unguarded evidence-promotion path.
CREATE OR REPLACE FUNCTION public.retrieval_promotion_pristine_insert() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO '$user', 'public'
    AS $$
BEGIN
    IF NEW.evidence_promoted_at IS NOT NULL
       OR NEW.evidence_record_ids <> '[]'::jsonb THEN
        RAISE EXCEPTION 'retrieval_promotion evidence fields must be pristine on insert';
    END IF;
    RETURN NEW;
END;
$$;

-- The trigger admits exactly one transition: evidence metadata from its pristine shape
-- to a recorded timestamp and (possibly empty) list of retained record ids. All promotion
-- identity, disposition, run, batch and anchor fields remain immutable.
CREATE OR REPLACE FUNCTION public.retrieval_promotion_immutable() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO '$user', 'public'
    AS $$
BEGIN
    IF ROW(
        NEW.promotion_id, NEW.retrieval_batch_id, NEW.retrieval_call_ids,
        NEW.household_id, NEW.person_id, NEW.profile_id, NEW.disposition,
        NEW.reasons, NEW.anchor_ids, NEW.retrieval_run_id, NEW.rerun_batch_id,
        NEW.promoted_at
    ) IS DISTINCT FROM ROW(
        OLD.promotion_id, OLD.retrieval_batch_id, OLD.retrieval_call_ids,
        OLD.household_id, OLD.person_id, OLD.profile_id, OLD.disposition,
        OLD.reasons, OLD.anchor_ids, OLD.retrieval_run_id, OLD.rerun_batch_id,
        OLD.promoted_at
    ) THEN
        RAISE EXCEPTION 'retrieval_promotion identity and disposition fields are immutable';
    END IF;
    IF OLD.evidence_promoted_at IS NOT NULL
       OR OLD.evidence_record_ids <> '[]'::jsonb
       OR NEW.evidence_promoted_at IS NULL THEN
        RAISE EXCEPTION 'retrieval_promotion evidence may be recorded exactly once';
    END IF;
    RETURN NEW;
END;
$$;

CREATE OR REPLACE FUNCTION public.retrieval_promotion_no_delete() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO '$user', 'public'
    AS $$
BEGIN
    RAISE EXCEPTION 'retrieval_promotion rows are append-only; deletes are refused';
END;
$$;

CREATE TRIGGER retrieval_promotion_immutable_trg
    BEFORE UPDATE ON public.retrieval_promotion
    FOR EACH ROW EXECUTE FUNCTION public.retrieval_promotion_immutable();

CREATE TRIGGER retrieval_promotion_pristine_insert_trg
    BEFORE INSERT ON public.retrieval_promotion
    FOR EACH ROW EXECUTE FUNCTION public.retrieval_promotion_pristine_insert();

CREATE TRIGGER retrieval_promotion_no_delete_trg
    BEFORE DELETE ON public.retrieval_promotion
    FOR EACH ROW EXECUTE FUNCTION public.retrieval_promotion_no_delete();

CREATE OR REPLACE FUNCTION public.retrieval_promotion_record_evidence(
    p_promotion_id text,
    p_at timestamptz,
    p_record_ids jsonb
) RETURNS void
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path TO 'pg_catalog'
    AS $$
DECLARE
    current_at timestamptz;
BEGIN
    IF p_at IS NULL THEN
        RAISE EXCEPTION 'evidence promotion timestamp is required';
    END IF;
    IF p_record_ids IS NULL OR jsonb_typeof(p_record_ids) <> 'array' THEN
        RAISE EXCEPTION 'evidence record ids must be a JSON array';
    END IF;

    SELECT evidence_promoted_at INTO current_at
      FROM public.retrieval_promotion
     WHERE promotion_id = p_promotion_id
     FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'unknown retrieval promotion %', p_promotion_id;
    END IF;
    IF current_at IS NOT NULL THEN
        RAISE EXCEPTION 'retrieval promotion % already recorded evidence', p_promotion_id;
    END IF;

    UPDATE public.retrieval_promotion
       SET evidence_promoted_at = p_at,
           evidence_record_ids = p_record_ids
     WHERE promotion_id = p_promotion_id;
END;
$$;

REVOKE ALL ON FUNCTION public.retrieval_promotion_record_evidence(text,timestamptz,jsonb)
    FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.retrieval_promotion_record_evidence(text,timestamptz,jsonb)
    TO operator;
GRANT SELECT, INSERT ON public.retrieval_promotion TO operator;
