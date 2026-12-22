-- #622 S4: executable fitted model families. PostgreSQL 16 permits these enum additions
-- in a migration transaction, but their values are deliberately not consumed here.

ALTER TYPE public.learning_candidate_kind
    ADD VALUE IF NOT EXISTS 'regularized_linear';

ALTER TYPE public.learning_candidate_kind
    ADD VALUE IF NOT EXISTS 'rank_baseline';

ALTER TYPE public.learning_candidate_kind
    ADD VALUE IF NOT EXISTS 'discrete_time_hazard';
