-- Issue #257 S4: durable temporal-affiliation paths, rebuild receipts/history, and
-- source-backed organization aliases.  Edges remain derived from evidence records.

CREATE TYPE public.overlap_class AS ENUM (
    'confirmed_overlap', 'possible_overlap', 'no_overlap', 'unknown'
);

CREATE TABLE public.affiliation_rebuild_receipt (
    rebuild_version text PRIMARY KEY,
    rule_version text NOT NULL CHECK (btrim(rule_version) <> ''),
    as_of timestamptz NOT NULL,
    edge_count integer NOT NULL CHECK (edge_count >= 0),
    path_count integer NOT NULL CHECK (path_count >= 0),
    content_checksum text NOT NULL CHECK (content_checksum ~ '^[0-9a-f]{64}$'),
    receipt_json jsonb NOT NULL CHECK (
        jsonb_typeof(receipt_json) = 'object'
        AND receipt_json->>'rebuild_version' = rebuild_version
        AND receipt_json->>'rule_version' = rule_version
        AND receipt_json->>'content_checksum' = content_checksum
    ),
    recorded_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE public.affiliation_path (
    path_id text PRIMARY KEY CHECK (path_id ~ '^affiliation-path-[0-9a-f]{64}$'),
    subject_person text NOT NULL,
    subject_household text NOT NULL REFERENCES public.household(household_id) ON DELETE CASCADE,
    counterpart_person text NOT NULL,
    counterpart_household text NOT NULL REFERENCES public.household(household_id) ON DELETE CASCADE,
    organization_kind text NOT NULL,
    canonical_organization_key text NOT NULL CHECK (btrim(canonical_organization_key) <> ''),
    overlap public.overlap_class NOT NULL,
    edge_ids jsonb NOT NULL CHECK (
        jsonb_typeof(edge_ids) = 'array' AND jsonb_array_length(edge_ids) = 2
    ),
    rule_version text NOT NULL CHECK (btrim(rule_version) <> ''),
    rebuild_version text NOT NULL REFERENCES public.affiliation_rebuild_receipt(rebuild_version),
    path_json jsonb NOT NULL CONSTRAINT affiliation_path_path_json_check CHECK (
        jsonb_typeof(path_json) = 'object'
        AND path_json->>'path_id' = path_id
        AND path_json->>'overlap' = overlap::text
        AND path_json->>'rebuild_version' = rebuild_version
        AND NOT (path_json ? 'relationship_type')
        AND NOT (path_json ? 'relationship')
    ),
    CHECK (subject_person <> counterpart_person)
);

CREATE INDEX affiliation_path_subject_household_idx
    ON public.affiliation_path(subject_household, path_id);
CREATE INDEX affiliation_path_counterpart_household_idx
    ON public.affiliation_path(counterpart_household, path_id);

CREATE TABLE public.affiliation_path_history (
    history_seq bigserial PRIMARY KEY,
    path_id text NOT NULL CHECK (path_id ~ '^affiliation-path-[0-9a-f]{64}$'),
    path_json jsonb NOT NULL CHECK (jsonb_typeof(path_json) = 'object'),
    expired_at timestamptz NOT NULL,
    expired_by_rebuild text REFERENCES public.affiliation_rebuild_receipt(rebuild_version)
);

CREATE TABLE public.affiliation_organization_alias (
    alias_key text NOT NULL CHECK (btrim(alias_key) <> ''),
    organization_kind text NOT NULL CHECK (btrim(organization_kind) <> ''),
    canonical_key text NOT NULL CHECK (btrim(canonical_key) <> ''),
    basis text NOT NULL CHECK (basis IN ('same_source_page', 'operator', 'first_party')),
    source_refs jsonb NOT NULL CHECK (
        jsonb_typeof(source_refs) = 'array' AND jsonb_array_length(source_refs) >= 1
    ),
    decision_ref text,
    recorded_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (organization_kind, alias_key),
    CHECK (alias_key <> canonical_key),
    CHECK (basis <> 'operator' OR (decision_ref IS NOT NULL AND btrim(decision_ref) <> ''))
);

CREATE FUNCTION public.affiliation_history_immutable() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO pg_catalog
    AS $$
BEGIN
    RAISE EXCEPTION 'affiliation receipts, history, and aliases are append-only'
        USING ERRCODE = 'MI027';
END;
$$;

CREATE TRIGGER affiliation_rebuild_receipt_no_update
    BEFORE UPDATE ON public.affiliation_rebuild_receipt
    FOR EACH ROW EXECUTE FUNCTION public.affiliation_history_immutable();
CREATE TRIGGER affiliation_rebuild_receipt_no_delete
    BEFORE DELETE ON public.affiliation_rebuild_receipt
    FOR EACH ROW EXECUTE FUNCTION public.affiliation_history_immutable();
CREATE TRIGGER affiliation_path_history_no_update
    BEFORE UPDATE ON public.affiliation_path_history
    FOR EACH ROW EXECUTE FUNCTION public.affiliation_history_immutable();
CREATE TRIGGER affiliation_path_history_no_delete
    BEFORE DELETE ON public.affiliation_path_history
    FOR EACH ROW EXECUTE FUNCTION public.affiliation_history_immutable();
CREATE TRIGGER affiliation_organization_alias_no_update
    BEFORE UPDATE ON public.affiliation_organization_alias
    FOR EACH ROW EXECUTE FUNCTION public.affiliation_history_immutable();
CREATE TRIGGER affiliation_organization_alias_no_delete
    BEFORE DELETE ON public.affiliation_organization_alias
    FOR EACH ROW EXECUTE FUNCTION public.affiliation_history_immutable();

CREATE FUNCTION public.affiliation_commit_rebuild(receipt jsonb, paths jsonb) RETURNS jsonb
    LANGUAGE plpgsql
    SET search_path TO pg_catalog, public
    AS $$
DECLARE version text := receipt->>'rebuild_version';
DECLARE retired_at timestamptz := pg_catalog.now();
BEGIN
    IF NOT public.graph_write_allowed() THEN
        RAISE EXCEPTION 'affiliation rebuild writes require graph_operator authority'
            USING ERRCODE = 'MI027';
    END IF;

    INSERT INTO public.affiliation_rebuild_receipt(
        rebuild_version, rule_version, as_of, edge_count, path_count, content_checksum, receipt_json
    ) VALUES (
        version, receipt->>'rule_version', (receipt->>'as_of')::timestamptz,
        (receipt->>'edge_count')::integer, (receipt->>'path_count')::integer,
        receipt->>'content_checksum', receipt
    );

    INSERT INTO public.affiliation_path_history(path_id, path_json, expired_at, expired_by_rebuild)
    SELECT current_path.path_id, current_path.path_json, retired_at, version
      FROM public.affiliation_path current_path
     WHERE NOT EXISTS (
        SELECT 1 FROM jsonb_array_elements(paths) incoming
         WHERE incoming->>'path_id' = current_path.path_id
     )
     ORDER BY current_path.path_id;

    DELETE FROM public.affiliation_path;

    INSERT INTO public.affiliation_path(
        path_id, subject_person, subject_household, counterpart_person, counterpart_household,
        organization_kind, canonical_organization_key, overlap, edge_ids, rule_version,
        rebuild_version, path_json
    )
    SELECT
        document->>'path_id', document->>'subject_person_id', document->>'subject_household_id',
        document->>'counterpart_person_id', document->>'counterpart_household_id',
        document->>'organization_kind', document->>'canonical_organization_key',
        (document->>'overlap')::public.overlap_class, document->'edge_ids',
        document->>'rule_version', document->>'rebuild_version', document
      FROM jsonb_array_elements(paths) document;

    RETURN receipt;
END;
$$;

REVOKE ALL ON FUNCTION public.affiliation_commit_rebuild(jsonb, jsonb) FROM PUBLIC;
GRANT ALL ON FUNCTION public.affiliation_commit_rebuild(jsonb, jsonb) TO operator;
GRANT ALL ON FUNCTION public.affiliation_commit_rebuild(jsonb, jsonb) TO graph_operator;
GRANT SELECT, INSERT, DELETE ON public.affiliation_path TO graph_operator;
GRANT SELECT ON public.affiliation_path TO operator;
GRANT SELECT, INSERT ON public.affiliation_path_history TO graph_operator;
GRANT SELECT ON public.affiliation_path_history TO operator;
GRANT SELECT, USAGE ON SEQUENCE public.affiliation_path_history_history_seq_seq TO graph_operator;
GRANT SELECT, INSERT ON public.affiliation_rebuild_receipt TO graph_operator;
GRANT SELECT ON public.affiliation_rebuild_receipt TO operator;
GRANT SELECT, INSERT ON public.affiliation_organization_alias TO operator;
