-- Let ordinary profile-slot resolution adjudicate a fact's current repair owner.
-- This mirrors migration 0010's effective-owner lookup for repair overlays so a
-- successor can re-resolve stored evidence after its fact assignment has moved.

CREATE OR REPLACE FUNCTION public.slot_profile_fact_owner() RETURNS trigger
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

-- A restored slot is projected in the same repair transaction. Keep the receipt's
-- protected one-profile-one-evidence validation aligned with the slot trigger above.
CREATE OR REPLACE FUNCTION public.household_projection_append(p_household_id text, p_projection jsonb, p_checksum text, p_computed_at timestamp with time zone) RETURNS jsonb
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
         WHERE f.fact_id=projected_slot->>'contributing_fact_ref';
        IF NOT FOUND OR fact_household IS DISTINCT FROM p_household_id THEN
            RAISE EXCEPTION 'projection slot fact must belong to the same household'
                USING ERRCODE='MI283';
        END IF;
        IF fact_person IS NOT DISTINCT FROM projected_slot->>'contributing_person_id' THEN
            CONTINUE;
        END IF;
        IF (fact_person IS NULL OR fact_person LIKE 'unprofiled-origin-%')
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
