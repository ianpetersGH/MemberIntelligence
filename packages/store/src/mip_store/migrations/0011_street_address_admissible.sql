-- ADR-0029 (issue #589): street addresses are admissible in research, ingest and render.
-- Spec: docs/decisions/street-address-admissible.md.
--
-- Three things move together here so the store and the contracts cannot disagree:
--   1. the territorial deed staging row keeps the parsed addresses beside their join-key
--      hashes (the hashes stay: entity resolution joins the DOS, parcel and deed sources
--      on them);
--   2. the research evidence document is no longer refused for carrying an address key;
--   3. graph neighbour anchor references are checked for a precise coordinate only, not
--      for an address shape.
-- The research-anchor class list gains 'street_address' as the fourth operator anchor.

ALTER TABLE public.territorial_deed
    ADD COLUMN property_address text,
    ADD COLUMN tax_mailing_address text;

ALTER TABLE public.research_evidence_record
    DROP CONSTRAINT research_evidence_detail_carries_no_address;

-- The anchor reference guard narrows from "address, ZIP or precise coordinate" to the one
-- value that still de-anonymises beside a 100-metre distance: a precise coordinate.
CREATE FUNCTION public.graph_precise_coordinate_like(value text) RETURNS boolean
    LANGUAGE sql IMMUTABLE
    SET search_path TO 'pg_catalog'
    AS $$
    SELECT value ~ '-?[0-9]{1,3}\.[0-9]{3,}';
$$;

GRANT ALL ON FUNCTION public.graph_precise_coordinate_like(value text) TO operator;
GRANT ALL ON FUNCTION public.graph_precise_coordinate_like(value text) TO graph_operator;

CREATE OR REPLACE FUNCTION public.graph_evidence_valid(kind public.graph_signal_kind, evidence jsonb) RETURNS boolean
    LANGUAGE sql IMMUTABLE
    SET search_path TO '$user', 'public'
    AS $_$
    SELECT CASE kind
      WHEN 'neighbor_proximity' THEN
        evidence ? 'band' AND evidence ? 'distance_meters' AND evidence ? 'anchor_refs'
        AND (evidence->>'band') IN ('same_street','within_half_mile','within_two_miles')
        AND (evidence->>'distance_meters')::numeric >= 0
        AND (evidence->>'distance_meters')::numeric % 100 = 0
        AND jsonb_array_length(evidence->'anchor_refs') = 2
        AND NOT EXISTS (
          SELECT 1 FROM jsonb_array_elements_text(evidence->'anchor_refs') ref
           WHERE graph_precise_coordinate_like(ref))
      WHEN 'shared_employer' THEN
        (evidence->>'normalized_employer_hash') ~ '^[0-9a-f]{64}$'
        AND source_text_nonblank(evidence->>'normalization_rule')
        AND jsonb_array_length(evidence->'fact_refs') >= 2
      WHEN 'household_party' THEN
        jsonb_array_length(evidence->'booking_keys') >= 1
        AND jsonb_array_length(evidence->'canonical_event_refs') >= 2
        AND (evidence->>'party_links')::int >= 1
      WHEN 'rfid_copresence' THEN
        (evidence->>'co_scans')::int >= 1
        AND (evidence->>'distinct_days')::int >= 1
        AND jsonb_array_length(evidence->'seasons') >= 1
        AND (evidence->>'lift')::numeric > 1.0
        AND jsonb_array_length(evidence->'scan_refs') >= 1
    END AND (evidence->>'signal_kind') = kind::text;
$_$;

DROP FUNCTION public.graph_address_like(text);

ALTER TABLE public.profile_research_anchor
    DROP CONSTRAINT profile_research_anchor_class_check;
ALTER TABLE public.profile_research_anchor
    ADD CONSTRAINT profile_research_anchor_class_check
        CHECK (anchor_class IN ('municipality','occupation_hint','spouse_name','street_address'));
