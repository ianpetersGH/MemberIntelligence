-- Issue #429: Resume parked identities with a hint.
-- Append-only research anchor table for lawful profile hints (town, employer/occupation, spouse).
-- Spec: specs/Issue-429-Ambiguity-Resume-Spec.md §5.

CREATE TABLE public.profile_research_anchor (
    anchor_id            text PRIMARY KEY,
    household_id         text NOT NULL,
    person_id            text NOT NULL,
    profile_id           text NOT NULL,
    anchor_class         text NOT NULL,
    anchor_value         text NOT NULL,
    anchor_value_norm    text NOT NULL,
    origin               text NOT NULL,
    origin_ref           text NOT NULL,
    source_url           text,
    source_date          date,
    recorded_by          text NOT NULL,
    recorded_at          timestamptz NOT NULL DEFAULT now(),
    supersedes_anchor_id text,
    CONSTRAINT profile_research_anchor_id_check
        CHECK (anchor_id ~ '^anchor-[0-9a-f]{24}$'),
    CONSTRAINT profile_research_anchor_class_check
        CHECK (anchor_class IN ('municipality','occupation_hint','spouse_name')),
    CONSTRAINT profile_research_anchor_origin_check
        CHECK (origin IN ('operator','retrieval','first_party')),
    CONSTRAINT profile_research_anchor_value_check
        CHECK (btrim(anchor_value) <> '' AND length(anchor_value) <= 120),
    CONSTRAINT profile_research_anchor_norm_check
        CHECK (anchor_value_norm = lower(btrim(anchor_value))),
    CONSTRAINT profile_research_anchor_origin_ref_check CHECK (btrim(origin_ref) <> ''),
    CONSTRAINT profile_research_anchor_not_self_superseding_check
        CHECK (supersedes_anchor_id IS NULL OR supersedes_anchor_id <> anchor_id),
    CONSTRAINT profile_research_anchor_withdrawal_shape CHECK (
        lower(btrim(anchor_value)) <> 'none'
        OR (anchor_value = 'none' AND origin = 'operator' AND supersedes_anchor_id IS NOT NULL)
    ),
    CONSTRAINT profile_research_anchor_recorded_by_check CHECK (btrim(recorded_by) <> ''),
    CONSTRAINT profile_research_anchor_source_shape CHECK (
        (origin = 'operator' AND source_url IS NULL)
        OR (origin <> 'operator' AND source_url IS NOT NULL)
    ),
    CONSTRAINT profile_research_anchor_owner_fk
        FOREIGN KEY (profile_id, household_id, person_id)
        REFERENCES public.person_profile(profile_id, household_id, person_id) ON DELETE RESTRICT,
    CONSTRAINT profile_research_anchor_self_identity UNIQUE
        (anchor_id, profile_id, anchor_class),
    CONSTRAINT profile_research_anchor_supersedes_same_class_fk
        FOREIGN KEY (supersedes_anchor_id, profile_id, anchor_class)
        REFERENCES public.profile_research_anchor(anchor_id, profile_id, anchor_class)
        ON DELETE RESTRICT
);

-- Idempotent append: the same value from the same origin reference is one row.
CREATE UNIQUE INDEX profile_research_anchor_once_idx
    ON public.profile_research_anchor(profile_id, anchor_class, anchor_value_norm, origin_ref);

CREATE UNIQUE INDEX profile_research_anchor_one_successor_idx
    ON public.profile_research_anchor(supersedes_anchor_id)
    WHERE supersedes_anchor_id IS NOT NULL;

CREATE INDEX profile_research_anchor_profile_idx
    ON public.profile_research_anchor(profile_id, anchor_class, recorded_at DESC);

-- Append-only triggers: no UPDATE / no DELETE
CREATE OR REPLACE FUNCTION public.profile_research_anchor_immutable() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO '$user', 'public'
    AS $$
BEGIN
    RAISE EXCEPTION 'profile_research_anchor rows are append-only; updates are refused';
END;
$$;

CREATE OR REPLACE FUNCTION public.profile_research_anchor_no_delete() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO '$user', 'public'
    AS $$
BEGIN
    RAISE EXCEPTION 'profile_research_anchor rows are append-only; deletes are refused';
END;
$$;

CREATE TRIGGER profile_research_anchor_immutable_trg BEFORE UPDATE ON public.profile_research_anchor
    FOR EACH ROW EXECUTE FUNCTION public.profile_research_anchor_immutable();

CREATE TRIGGER profile_research_anchor_no_delete_trg BEFORE DELETE ON public.profile_research_anchor
    FOR EACH ROW EXECUTE FUNCTION public.profile_research_anchor_no_delete();

-- Append-only is a privilege boundary, exactly as research_evidence_record.
GRANT SELECT, INSERT ON public.profile_research_anchor TO operator;
GRANT SELECT ON public.profile_research_anchor TO render_ro;

ALTER TABLE public.bootstrap_research_batch_profile
    ADD COLUMN anchor_digest text;

ALTER TABLE public.bootstrap_research_batch_profile
    ADD CONSTRAINT bootstrap_research_batch_profile_anchor_digest_check CHECK (
        (kind = 'initial' AND anchor_digest IS NULL)
        OR (kind = 'rerun' AND anchor_digest ~ '^[0-9a-f]{12}$')
    );
