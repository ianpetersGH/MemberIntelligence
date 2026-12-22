-- Restore the effective-owner lookup used by repair-overlay slot assignments.
-- Migration 0009 accidentally looked for the identity_slot_assignment row currently
-- being inserted, so every insert appeared to reference a fact from another household.

CREATE OR REPLACE FUNCTION public.identity_slot_assignment_fact_owner() RETURNS trigger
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
    IF NOT EXISTS (
        SELECT 1 FROM person_profile profile WHERE profile.household_id=NEW.household_id
    ) THEN
        RETURN NEW;
    END IF;
    IF (fact_person IS NULL OR fact_person LIKE 'unprofiled-origin-%')
       AND jsonb_typeof(fact_body->'joint_instrument_person_ids')='array'
       AND (fact_body->'joint_instrument_person_ids') ? NEW.person_id
    THEN
        RETURN NEW;
    END IF;
    RAISE EXCEPTION 'one profile evidence cannot resolve another profile slot' USING ERRCODE='MI283';
END;
$$;
