-- #619 S3 / X27. New enum labels are compared as text within this transaction.
ALTER TYPE public.render_status ADD VALUE IF NOT EXISTS 'review_passed_fallback';
ALTER TYPE public.render_status ADD VALUE IF NOT EXISTS 'review_held';
ALTER TABLE public.render ADD COLUMN review_verdict jsonb;
ALTER TABLE public.render ADD COLUMN review_verdict_history jsonb NOT NULL DEFAULT '[]'::jsonb;
ALTER TABLE public.render ADD CONSTRAINT render_fallback_status_matches_depth CHECK (
    (status::text <> 'review_passed_fallback' OR COALESCE(review_verdict->>'depth' = 'factual_fallback', false))
    AND (status::text <> 'review_held' OR COALESCE(review_verdict->>'depth' = 'held', false))
    AND (status::text <> 'review_passed' OR review_verdict IS NULL OR COALESCE(review_verdict->>'depth' IN ('full','alternate'), false))
);

-- Same UTF-8, sorted-key, compact JSON used by render_checksum in contracts.
CREATE FUNCTION public.render_canonical_json(value jsonb) RETURNS text
LANGUAGE sql IMMUTABLE STRICT SET search_path = public AS $$
    SELECT CASE jsonb_typeof(value)
        WHEN 'object' THEN '{' || COALESCE((
            SELECT string_agg(to_jsonb(key)::text || ':' || public.render_canonical_json(val), ',' ORDER BY key COLLATE "C")
            FROM jsonb_each(value) AS fields(key, val)), '') || '}'
        WHEN 'array' THEN '[' || COALESCE((
            SELECT string_agg(public.render_canonical_json(val), ',' ORDER BY ord)
            FROM jsonb_array_elements(value) WITH ORDINALITY AS elements(val, ord)), '') || ']'
        ELSE value::text END
$$;

CREATE OR REPLACE FUNCTION public.render_transition_legal() RETURNS trigger
LANGUAGE plpgsql SET search_path = public AS $$
DECLARE
    legal text[];
    actor text := current_setting('mip.actor', true);
    retrying boolean := OLD.status::text IN ('draft','review_held') AND NEW.status::text = 'review_pending';
BEGIN
    IF NEW.review_verdict_history IS DISTINCT FROM (CASE WHEN retrying AND OLD.review_verdict IS NOT NULL
        THEN OLD.review_verdict_history || jsonb_build_array(OLD.review_verdict)
        ELSE OLD.review_verdict_history END) THEN
        RAISE EXCEPTION 'review history must preserve every prior verdict'
            USING ERRCODE='MI032', CONSTRAINT='render_review_integrity';
    END IF;
    IF NEW.review_verdict IS DISTINCT FROM OLD.review_verdict THEN
        IF NOT (retrying AND NEW.review_verdict IS NULL) AND
           (OLD.review_verdict IS NOT NULL OR OLD.status::text <> 'review_pending') THEN
            RAISE EXCEPTION 'review verdict requires pending and is immutable'
                USING ERRCODE='MI032', CONSTRAINT='render_review_integrity';
        END IF;
    END IF;
    IF NEW.review_verdict->>'depth' = 'factual_fallback' AND
        NEW.review_verdict->>'projection_checksum' IS DISTINCT FROM
        encode(sha256(convert_to(public.render_canonical_json(NEW.doc), 'UTF8')), 'hex') THEN
        RAISE EXCEPTION 'fallback projection checksum does not match document'
            USING ERRCODE='MI032', CONSTRAINT='render_review_integrity';
    END IF;
    IF NEW.status = OLD.status THEN RETURN NEW; END IF;
    IF NEW.status::text = 'review_passed_fallback' AND actor IS DISTINCT FROM 'factual_fallback_gate' THEN
        RAISE EXCEPTION 'fallback transition requires fallback actor'
            USING ERRCODE='MI032', CONSTRAINT='render_review_integrity';
    END IF;
    IF NEW.status::text = 'review_passed' AND actor = 'factual_fallback_gate' THEN
        RAISE EXCEPTION 'fallback actor cannot grant full review'
            USING ERRCODE='MI032', CONSTRAINT='render_review_integrity';
    END IF;
    IF NEW.status::text = 'draft' AND NEW.review_verdict->>'depth' IN ('held','factual_fallback') THEN
        RAISE EXCEPTION 'review verdict depth disagrees with draft transition'
            USING ERRCODE='MI032', CONSTRAINT='render_review_integrity';
    END IF;
    legal := CASE OLD.status::text
        WHEN 'draft' THEN CASE WHEN OLD.kind::text = 'alert'
            THEN ARRAY['review_pending', 'review_passed'] ELSE ARRAY['review_pending'] END
        WHEN 'review_pending' THEN ARRAY['review_passed','review_passed_fallback','review_held','draft']
        WHEN 'review_passed' THEN ARRAY['delivered']
        WHEN 'review_passed_fallback' THEN ARRAY['delivered']
        WHEN 'review_held' THEN ARRAY['review_pending','dismissed']
        WHEN 'delivered' THEN ARRAY['actioned','dismissed']
        ELSE ARRAY[]::text[] END;
    IF NOT (NEW.status::text = ANY(legal)) THEN
        RAISE EXCEPTION '% -> % is not a legal render transition', OLD.status, NEW.status
            USING ERRCODE='MI032', CONSTRAINT='render_review_integrity';
    END IF;
    RETURN NEW;
END;
$$;
