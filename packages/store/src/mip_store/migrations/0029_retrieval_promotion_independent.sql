-- Issue #617 S6: equivalent independent identity evidence does not buy a redundant rerun.
-- The receipt remains append-only; this only widens its closed disposition vocabulary.

ALTER TABLE public.retrieval_promotion
    DROP CONSTRAINT retrieval_promotion_disposition_check;

ALTER TABLE public.retrieval_promotion
    ADD CONSTRAINT retrieval_promotion_disposition_check CHECK (disposition IN
        ('anchored','conflicting','no_anchor','unconfirmed','already_confirmed',
         'independently_confirmed'));

ALTER TABLE public.retrieval_promotion
    DROP CONSTRAINT retrieval_promotion_anchored_shape;

ALTER TABLE public.retrieval_promotion
    ADD CONSTRAINT retrieval_promotion_anchored_shape CHECK (
        (disposition IN ('anchored','independently_confirmed'))
        = (jsonb_array_length(anchor_ids) > 0));
