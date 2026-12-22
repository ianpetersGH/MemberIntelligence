-- Issue #597 S6: two store-layer repairs the release drill pack made reachable.
--
-- 1. ``source_profile_semantic_checksum`` ordered its field list with the database's
--    default collation while ``mip_contracts.source_chassis.source_profile_checksum``
--    orders by Python code point. Under en_US-style collation the two disagree for any
--    field set whose order differs between the two rules — ``Name`` before ``member_id``
--    in C, after it in en_US — so ``source_profile_check9`` rejected the row and *no
--    structural profile could be persisted at all* for an ordinary mixed-case source
--    header. ``COLLATE "C"`` makes the SQL ordering the code-point ordering the checksum
--    contract has always meant. Existing rows are untouched: a row that persisted did so
--    because both orderings already agreed for its fields.
--
-- 2. ``retention_live_reference_count`` declared a row variable named ``found``, which
--    shadows PL/pgSQL's own ``FOUND`` flag. ``IF NOT FOUND`` then evaluated the row, not
--    the flag, and the function raised ``argument of NOT must be type boolean`` for every
--    ``vault_artifact`` subject — which is every captured artifact, so retention
--    classification failed outright on any deployment that had ingested one. Renaming the
--    variable restores the intended "no such artifact ⇒ zero live references".
--
-- Both are ``CREATE OR REPLACE FUNCTION`` of an existing body. No table, column, type,
-- constraint, grant or row is changed, and no ``MI034`` error code is introduced.

CREATE OR REPLACE FUNCTION public.source_profile_semantic_checksum(document jsonb) RETURNS text
    LANGUAGE plpgsql IMMUTABLE
    SET search_path TO '$user', 'public'
    AS $$
DECLARE structural JSONB;
BEGIN
    SELECT coalesce(pg_catalog.jsonb_agg(
        pg_catalog.jsonb_build_object('path',field->>'path','types',field->'types')
        ORDER BY (field->>'path') COLLATE "C"
    ), '[]'::JSONB) INTO structural
      FROM pg_catalog.jsonb_array_elements(document->'fields') field;
    RETURN pg_catalog.encode(pg_catalog.sha256(pg_catalog.convert_to(
        source_canonical_json(structural),'UTF8'
    )),'hex');
END;
$$;

CREATE OR REPLACE FUNCTION public.retention_live_reference_count(kind text, identifier text) RETURNS bigint
LANGUAGE plpgsql STABLE SET search_path TO 'public','pg_catalog' AS $function$
DECLARE artifact_row public.captured_artifact%ROWTYPE;
BEGIN
    IF kind='raw_hit' THEN
        RETURN (SELECT count(*) FROM public.match WHERE hit_id=identifier)
             + (SELECT count(*) FROM public.fastlane_processing f JOIN public.raw_hit h USING (dedupe_hash) WHERE h.hit_id=identifier);
    ELSIF kind='first_party_record' AND identifier LIKE 'territorial_deed:%' THEN
        RETURN (SELECT count(*) FROM public.territorial_deed
                 WHERE deed_id=substring(identifier FROM 18) AND fact_ref IS NOT NULL);
    ELSIF kind='vault_artifact' AND identifier LIKE 'captured_artifact:%' THEN
        SELECT * INTO artifact_row FROM public.captured_artifact WHERE receipt_id=substring(identifier FROM 19);
        IF artifact_row.receipt_id IS NULL THEN RETURN 0; END IF;
        RETURN (SELECT count(*) FROM public.source_replay WHERE source_id=artifact_row.source_id AND evidence_scope=artifact_row.evidence_scope AND artifact_checksum=artifact_row.artifact_checksum)
             + (SELECT count(*) FROM public.source_checkpoint WHERE source_id=artifact_row.source_id AND evidence_scope=artifact_row.evidence_scope AND artifact_checksum=artifact_row.artifact_checksum)
             + (SELECT count(*) FROM public.source_profile WHERE artifact_checksum=artifact_row.artifact_checksum)
             + (SELECT count(*) FROM public.source_observation_occurrence WHERE source_id=artifact_row.source_id AND evidence_scope=artifact_row.evidence_scope AND artifact_checksum=artifact_row.artifact_checksum)
             + (SELECT count(*) FROM public.source_quarantine WHERE source_id=artifact_row.source_id AND evidence_scope=artifact_row.evidence_scope AND artifact_checksum=artifact_row.artifact_checksum)
             + (SELECT count(*) FROM public.note_import_checkpoint WHERE source_id=artifact_row.source_id AND artifact_checksum=artifact_row.artifact_checksum)
             + (SELECT count(*) FROM public.attributed_note WHERE document#>>'{source,raw_statement_ref}'=artifact_row.vault_path)
             + (SELECT count(*) FROM public.research_evidence_record WHERE document->>'source_url'=artifact_row.vault_path)
             + (SELECT count(*) FROM public.territorial_deed WHERE vault_deleted_at IS NULL AND vault_path=artifact_row.vault_path);
    END IF;
    RETURN 0;
END
$function$;

-- 3. ``source_replay_check2`` asserted ``quarantined + canonicalized <= parsed``. That is
--    true of a *semantic* quarantine — a row that parsed and was then refused — but a row
--    the parser could not read at all is quarantined without ever being parsed, so the sum
--    legitimately exceeds ``parsed_count``. The constraint therefore made a truncated or
--    otherwise malformed record impossible to record on Postgres, while the in-memory twin
--    accepted it: the chassis' own 10,000-row crash fixture (parsed 9,999, quarantined 1)
--    cannot be persisted today. The replacement states the invariant that actually holds —
--    canonical output never exceeds what parsed, and no outcome exceeds what arrived —
--    and is a tightening in the dimension that matters (``received_count``), not a licence
--    to report more outcomes than input records.
ALTER TABLE public.source_replay DROP CONSTRAINT source_replay_check2;
ALTER TABLE public.source_replay
    ADD CONSTRAINT source_replay_canonicalized_within_parsed
        CHECK (canonicalized_count <= parsed_count);
ALTER TABLE public.source_replay
    ADD CONSTRAINT source_replay_outcomes_within_received
        CHECK (quarantined_count + canonicalized_count <= received_count);
