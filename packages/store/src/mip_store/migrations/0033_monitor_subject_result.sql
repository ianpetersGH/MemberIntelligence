-- Issue #93 M4 repair: durable per-subject accounting for crash-safe cycle recovery.

CREATE TABLE public.monitor_subject_result (
    cycle_id text NOT NULL REFERENCES public.monitor_cycle(cycle_id),
    feed_id text NOT NULL,
    household_id text NOT NULL REFERENCES public.household(household_id),
    completed_at timestamptz NOT NULL,
    probe_succeeded boolean NOT NULL,
    observations integer NOT NULL CHECK (observations >= 0),
    raw_hits_new integer NOT NULL CHECK (raw_hits_new >= 0),
    raw_hits_duplicate integer NOT NULL CHECK (raw_hits_duplicate >= 0),
    repeats integer NOT NULL CHECK (repeats >= 0),
    refused_subject_binding integer NOT NULL CHECK (refused_subject_binding >= 0),
    unmatched integer NOT NULL CHECK (unmatched >= 0),
    events_ordinary integer NOT NULL CHECK (events_ordinary >= 0),
    events_urgent integer NOT NULL CHECK (events_urgent >= 0),
    cost numeric(20, 6) NOT NULL CHECK (cost >= 0),
    failure_class text,
    run_ids jsonb NOT NULL DEFAULT '[]'::jsonb,
    PRIMARY KEY (cycle_id, household_id),
    CONSTRAINT monitor_subject_result_counts
        CHECK (raw_hits_new + raw_hits_duplicate = observations),
    CONSTRAINT monitor_subject_result_failure_shape
        CHECK ((probe_succeeded AND failure_class IS NULL)
            OR (NOT probe_succeeded AND failure_class IS NOT NULL AND btrim(failure_class) <> '')),
    CONSTRAINT monitor_subject_result_run_ids_array CHECK (jsonb_typeof(run_ids) = 'array')
);

CREATE INDEX monitor_subject_result_feed_cycle
    ON public.monitor_subject_result (feed_id, cycle_id, household_id);

GRANT SELECT, INSERT ON TABLE public.monitor_subject_result TO operator;
