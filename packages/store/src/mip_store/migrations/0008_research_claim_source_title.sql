-- Issue #519: preserve a source-supplied client display title from research output to render.
-- The URL remains the citation identity and audit value; this optional title is presentation
-- metadata only. Existing claims remain readable with NULL.

ALTER TABLE public.research_claim
    ADD COLUMN source_title text;

ALTER TABLE public.research_claim
    ADD CONSTRAINT research_claim_source_title_shape CHECK (
        source_title IS NULL
        OR (btrim(source_title) <> '' AND char_length(source_title) <= 300)
    );
