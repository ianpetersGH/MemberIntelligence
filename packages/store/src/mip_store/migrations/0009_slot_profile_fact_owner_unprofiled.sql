-- Fix slot_profile_fact_owner() and identity_slot_assignment_fact_owner()
-- to accept legacy unprofiled-origin facts whose joint_instrument_person_ids
-- names the profile subject.

CREATE OR REPLACE FUNCTION public.slot_profile_fact_owner() RETURNS trigger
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
    IF fact_person IS NULL
       AND NOT EXISTS (
           SELECT 1 FROM person_profile profile WHERE profile.household_id=NEW.household_id
       )
       AND (SELECT count(*) FROM person WHERE household_id=NEW.household_id)=1
    THEN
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

CREATE OR REPLACE FUNCTION public.identity_slot_assignment_fact_owner() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO '$user', 'public'
    AS $$
DECLARE fact_person TEXT; fact_household TEXT; fact_body JSONB;
BEGIN
    IF NEW.fact_ref IS NULL THEN RETURN NEW; END IF;
    SELECT f.person_id, f.household_id, f.body INTO fact_person, fact_household, fact_body
      FROM fact f
      JOIN LATERAL (
          SELECT 1 FROM identity_slot_assignment a
           WHERE a.household_id = NEW.household_id
             AND a.person_id = NEW.person_id
             AND a.slot_name = NEW.slot_name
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
