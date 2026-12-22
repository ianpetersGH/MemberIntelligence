-- Admit typed, sourced contact, identity, relationship, and undated evidence (#616 S1).

-- D33: retire the fact-level do-not-track veto while keeping the enum readable.
DROP TRIGGER fact_reject_dnt_trg ON public.fact;
DROP FUNCTION public.fact_reject_dnt();

-- D31/E16: source-stated related birth dates and co-resident relationships are representable.
ALTER TABLE public.family_relationship_fact
    DROP CONSTRAINT family_relationship_fact_fact_json_check1;
ALTER TABLE public.family_relationship_fact
    DROP CONSTRAINT family_relationship_fact_relationship_type_check;
ALTER TABLE public.family_relationship_fact
    ADD CONSTRAINT family_relationship_fact_relationship_type_check CHECK (
        relationship_type = ANY (
            ARRAY[
                'SPOUSE'::text, 'PARTNER'::text, 'PARENT'::text, 'CHILD'::text,
                'CHILD_IN_LAW'::text, 'SIBLING'::text, 'CO_OWNER'::text,
                'CO_PARTY'::text, 'CO_RESIDENT'::text
            ]
        )
    );

-- D03/D06/D07: contact is a typed evidence category, rather than refused prose.
ALTER TYPE public.claim_category ADD VALUE 'contact';
ALTER TABLE public.research_claim
    ADD COLUMN contact jsonb,
    ADD COLUMN family jsonb,
    ADD CONSTRAINT research_claim_contact_matches_category CHECK ((
        (
            category::text = 'contact'
            AND jsonb_typeof(contact) = 'object'
            AND (contact->>'kind') IN ('phone', 'email')
            AND btrim(contact->>'value') <> ''
        )
        OR (category::text <> 'contact' AND contact IS NULL)
    ) IS TRUE),
    ADD CONSTRAINT research_claim_family_matches_category CHECK ((
        family IS NULL
        OR (
            category::text = 'family'
            AND jsonb_typeof(family) = 'object'
            AND btrim(family->>'related_person_name') <> ''
            AND (family->>'relationship_type') IN (
                'SPOUSE', 'PARTNER', 'PARENT', 'CHILD', 'CHILD_IN_LAW',
                'SIBLING', 'CO_OWNER', 'CO_PARTY', 'CO_RESIDENT'
            )
            AND (family->>'direction') IN ('subject_is', 'related_is')
            AND jsonb_typeof(family->'co_actor') = 'boolean'
        )
    ) IS TRUE);
ALTER TABLE public.research_evidence_record
    ADD CONSTRAINT research_evidence_contact_is_typed CHECK (
        category::text <> 'contact'
        OR ((
            (document->'detail'->>'subtype') = 'contact_point'
            AND (document->'detail'->>'kind') IN ('phone', 'email')
            AND btrim(document->'detail'->>'value') <> ''
            AND btrim(document->'detail'->>'value_norm') <> ''
        ) IS TRUE)
    );

-- E05: every new typed seed identity has a corresponding durable anchor class.
ALTER TABLE public.profile_research_anchor
    DROP CONSTRAINT profile_research_anchor_class_check;
ALTER TABLE public.profile_research_anchor
    ADD CONSTRAINT profile_research_anchor_class_check CHECK (
        anchor_class IN (
            'municipality', 'occupation_hint', 'spouse_name', 'street_address',
            'phone', 'email', 'birth_date', 'alias'
        )
    );

-- E22: undated confidence is capped by proposition class, not by one flat ceiling.
CREATE TABLE public.undated_confidence_policy (
    proposition_class text PRIMARY KEY CHECK (
        proposition_class IN ('enduring_affiliation', 'standing_role', 'recent_event')
    ),
    confidence_cap numeric(3,2) NOT NULL CHECK (
        confidence_cap > 0 AND confidence_cap <= 1
    ),
    policy_version text NOT NULL CHECK (btrim(policy_version) <> '')
);

INSERT INTO public.undated_confidence_policy(
    proposition_class, confidence_cap, policy_version
) VALUES
    ('enduring_affiliation', 0.85, 'e22-v1'),
    ('standing_role', 0.70, 'e22-v1'),
    ('recent_event', 0.50, 'e22-v1');

CREATE TABLE public.undated_slot_class (
    slot_or_category text PRIMARY KEY,
    proposition_class text NOT NULL REFERENCES public.undated_confidence_policy(proposition_class)
);

INSERT INTO public.undated_slot_class(slot_or_category, proposition_class) VALUES
    ('capacity_band', 'standing_role'),
    ('liquidity_event', 'recent_event'),
    ('exec_or_founder_role', 'standing_role'),
    ('philanthropic_capacity', 'standing_role'),
    ('visit_frequency', 'standing_role'),
    ('pass_or_ticket_tier', 'standing_role'),
    ('ancillary_spend_level', 'standing_role'),
    ('regional_property_tie', 'enduring_affiliation'),
    ('member_social_tie', 'enduring_affiliation'),
    ('club_or_membership_affiliation', 'enduring_affiliation'),
    ('public_profile_prominence', 'standing_role'),
    ('second_home_owner', 'enduring_affiliation'),
    ('relocation_signal', 'recent_event'),
    ('household_has_children', 'enduring_affiliation'),
    ('recent_life_milestone', 'recent_event'),
    ('career', 'standing_role'),
    ('capacity', 'standing_role'),
    ('regional', 'recent_event'),
    ('affiliation', 'enduring_affiliation'),
    ('life_stage', 'recent_event'),
    ('family', 'enduring_affiliation'),
    ('public_profile', 'standing_role'),
    ('education', 'enduring_affiliation'),
    ('contact', 'standing_role');

CREATE OR REPLACE FUNCTION public.fact_normalize_dates() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO '$user', 'public'
    AS $$
DECLARE cap numeric(3,2);
BEGIN
    IF NEW.source_date IS NOT NULL THEN
        NEW.valid_from := NEW.source_date::timestamp AT TIME ZONE 'UTC';
    END IF;
    IF NEW.date_status = 'undated' THEN
        SELECT policy.confidence_cap INTO cap
          FROM public.undated_slot_class AS class
          JOIN public.undated_confidence_policy AS policy USING (proposition_class)
         WHERE class.slot_or_category = NEW.category;
        NEW.confidence := LEAST(NEW.confidence, COALESCE(cap, 0.50));
    END IF;
    RETURN NEW;
END;
$$;

GRANT SELECT ON public.undated_confidence_policy, public.undated_slot_class TO operator;
GRANT SELECT ON public.undated_confidence_policy, public.undated_slot_class TO render_ro;

-- E27: every semantic/operator/reprocessing remap is an append-only audit record.
ALTER TABLE public.research_claim
    ADD CONSTRAINT research_claim_id_run_unique UNIQUE (claim_id, run_id);

CREATE TABLE public.claim_remap_record (
    remap_id text PRIMARY KEY CHECK (remap_id ~ '^remap-[0-9a-f]{24}$'),
    run_id text NOT NULL,
    claim_id text NOT NULL,
    from_disposition text NOT NULL CHECK (btrim(from_disposition) <> ''),
    to_slot text,
    basis text NOT NULL CHECK (
        basis IN (
            'producer_named_slot', 'unique_candidate', 'semantic_rule',
            'operator_remap', 'reprocess'
        )
    ),
    rule_id text,
    rule_version text NOT NULL CHECK (btrim(rule_version) <> ''),
    recorded_by text NOT NULL CHECK (btrim(recorded_by) <> ''),
    decision_ref text,
    recorded_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT claim_remap_semantic_names_rule CHECK (
        basis <> 'semantic_rule' OR (rule_id IS NOT NULL AND btrim(rule_id) <> '')
    ),
    CONSTRAINT claim_remap_claim_run_fk FOREIGN KEY (claim_id, run_id)
        REFERENCES public.research_claim(claim_id, run_id)
);

CREATE INDEX claim_remap_record_run_idx
    ON public.claim_remap_record(run_id, recorded_at, remap_id);

CREATE OR REPLACE FUNCTION public.claim_remap_record_immutable() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO '$user', 'public'
    AS $$
BEGIN
    RAISE EXCEPTION 'claim_remap_record rows are append-only; updates are refused'
        USING ERRCODE = 'MI284';
END;
$$;

CREATE OR REPLACE FUNCTION public.claim_remap_record_no_delete() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO '$user', 'public'
    AS $$
BEGIN
    RAISE EXCEPTION 'claim_remap_record rows are append-only; deletes are refused'
        USING ERRCODE = 'MI284';
END;
$$;

CREATE TRIGGER claim_remap_record_immutable_trg
    BEFORE UPDATE ON public.claim_remap_record
    FOR EACH ROW EXECUTE FUNCTION public.claim_remap_record_immutable();
CREATE TRIGGER claim_remap_record_no_delete_trg
    BEFORE DELETE ON public.claim_remap_record
    FOR EACH ROW EXECUTE FUNCTION public.claim_remap_record_no_delete();

GRANT SELECT, INSERT ON public.claim_remap_record TO operator;
GRANT SELECT ON public.claim_remap_record TO render_ro;
