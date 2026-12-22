-- Issue #93 M3: durable accounting for current-provider monitor cycles and cadence state.

CREATE TABLE public.monitor_cycle (
    cycle_id text PRIMARY KEY,
    feed_id text NOT NULL,
    route text NOT NULL CHECK (route IN ('R4', 'RETRIEVAL', 'R4_THEN_RETRIEVAL')),
    policy_version text NOT NULL,
    capability_state text NOT NULL,
    started_at timestamptz NOT NULL,
    completed_at timestamptz,
    subjects_due integer NOT NULL CHECK (subjects_due >= 0),
    subjects_probed integer NOT NULL DEFAULT 0,
    probes_failed integer NOT NULL DEFAULT 0,
    observations integer NOT NULL DEFAULT 0,
    raw_hits_new integer NOT NULL DEFAULT 0,
    raw_hits_duplicate integer NOT NULL DEFAULT 0,
    repeats integer NOT NULL DEFAULT 0,
    refused_subject_binding integer NOT NULL DEFAULT 0,
    unmatched integer NOT NULL DEFAULT 0,
    events_ordinary integer NOT NULL DEFAULT 0,
    events_urgent integer NOT NULL DEFAULT 0,
    cost numeric(20, 6) NOT NULL DEFAULT 0,
    failure_classes jsonb NOT NULL DEFAULT '{}'::jsonb,
    outage boolean NOT NULL DEFAULT false,
    run_ids jsonb NOT NULL DEFAULT '[]'::jsonb,
    CONSTRAINT monitor_cycle_counts CHECK (raw_hits_new + raw_hits_duplicate = observations)
);

CREATE TABLE public.monitor_subject_schedule (
    feed_id text NOT NULL,
    household_id text NOT NULL REFERENCES public.household(household_id),
    last_probe_at timestamptz,
    next_due_at timestamptz NOT NULL,
    consecutive_failures integer NOT NULL DEFAULT 0 CHECK (consecutive_failures >= 0),
    backoff_until timestamptz,
    last_cycle_id text REFERENCES public.monitor_cycle(cycle_id),
    eligibility text NOT NULL,
    updated_at timestamptz NOT NULL,
    PRIMARY KEY (feed_id, household_id)
);

CREATE INDEX monitor_subject_schedule_due
    ON public.monitor_subject_schedule (feed_id, next_due_at);

GRANT SELECT, INSERT, UPDATE ON TABLE public.monitor_cycle TO operator;
GRANT SELECT, INSERT, UPDATE ON TABLE public.monitor_subject_schedule TO operator;
