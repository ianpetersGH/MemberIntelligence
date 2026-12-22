-- Preserve explicit undated provenance for research relationship edges (#616 S5).

ALTER TABLE public.family_relationship_fact
    DROP CONSTRAINT family_relationship_research_row_is_complete;

ALTER TABLE public.family_relationship_fact
    ADD CONSTRAINT family_relationship_research_row_is_complete CHECK ((
        relationship_origin <> 'research'::text
        OR (
            event_id IS NULL
            AND revision_id IS NULL
            AND source_id IS NULL
            AND evidence_scope IS NULL
            AND origin_class IS NULL
            AND subject_node_id IS NULL
            AND related_subject_node_id IS NULL
            AND relationship_class IS NULL
            AND declared_basis IS NULL
            AND research_household_id IS NOT NULL
            AND research_subject_key IS NOT NULL
            AND research_related_subject_key IS NOT NULL
            AND research_subject_key <> research_related_subject_key
            AND relationship_type IS NOT NULL
            AND confidence_tier IS NOT NULL
            AND source_url IS NOT NULL
            AND research_json ? 'source_date'
            AND valid_from IS NOT NULL
            AND research_json IS NOT NULL
        )
    ));

ALTER TABLE public.family_relationship_fact
    ADD CONSTRAINT family_relationship_research_source_date_agrees CHECK ((
        relationship_origin <> 'research'::text
        OR NOT (
            (research_json->>'source_date')::date IS DISTINCT FROM source_date
        )
    ));
