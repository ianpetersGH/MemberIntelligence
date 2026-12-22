-- A first PersonProfile can arrive after the legacy research path has already created
-- an unprofiled slot inventory.  Some households also have an UNKNOWN inventory for the
-- now-approved person.  Adopt the researched inventory without colliding with that
-- duplicate primary key and without discarding any resolved state.

CREATE OR REPLACE FUNCTION public.person_profile_adopt_preprofile_slots() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO '$user', 'public'
    AS $$
BEGIN
    IF NEW.is_origin_profile
       AND NOT EXISTS (
           SELECT 1 FROM person_profile profile
            WHERE profile.household_id=NEW.household_id
       )
       -- Append-only repair history addressed to somebody else cannot be re-addressed.
       AND NOT EXISTS (
           SELECT 1 FROM identity_slot_assignment assignment
            WHERE assignment.household_id=NEW.household_id
              AND assignment.person_id IS DISTINCT FROM NEW.person_id
       )
       -- A multi-owner pre-profile surface is ambiguous.  Leave it in place and let the
       -- AFTER INSERT trigger seed this profile's own UNKNOWN inventory.
       AND 1 >= (
           SELECT count(DISTINCT existing.person_id)
             FROM slot existing
            WHERE existing.household_id=NEW.household_id
              AND existing.person_id IS DISTINCT FROM NEW.person_id
       )
       -- Never choose between two independently resolved rows.  As above, retaining both
       -- is lossless and gives the new profile its already-existing inventory.
       AND NOT EXISTS (
           SELECT 1
             FROM slot target
             JOIN slot source
               ON source.household_id=target.household_id
              AND source.slot_name=target.slot_name
              AND source.person_id IS DISTINCT FROM target.person_id
            WHERE target.household_id=NEW.household_id
              AND target.person_id=NEW.person_id
              AND target.state <> 'UNKNOWN'
              AND source.state <> 'UNKNOWN'
       )
    THEN
        -- Prefer the pre-profile row when the target is UNKNOWN: it can carry researched
        -- state and its update preserves the ordinary slot audit trail.
        DELETE FROM slot target
         USING slot source
         WHERE target.household_id=NEW.household_id
           AND target.person_id=NEW.person_id
           AND source.household_id=target.household_id
           AND source.person_id IS DISTINCT FROM NEW.person_id
           AND source.slot_name=target.slot_name
           AND target.state='UNKNOWN';

        -- If the target was already resolved and the pre-profile duplicate is UNKNOWN,
        -- retain the resolved target and remove only the empty duplicate.
        DELETE FROM slot source
         USING slot target
         WHERE source.household_id=NEW.household_id
           AND source.person_id IS DISTINCT FROM NEW.person_id
           AND source.state='UNKNOWN'
           AND target.household_id=source.household_id
           AND target.person_id=NEW.person_id
           AND target.slot_name=source.slot_name;

        UPDATE slot
           SET person_id=NEW.person_id
         WHERE household_id=NEW.household_id
           AND person_id IS DISTINCT FROM NEW.person_id;
    END IF;
    RETURN NEW;
END;
$$;
