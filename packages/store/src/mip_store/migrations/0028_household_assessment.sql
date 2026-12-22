-- #596 S2: immutable six-dimension assessments alongside versioned legacy score rows.

CREATE TABLE household_assessment (
  assessment_seq bigserial PRIMARY KEY,
  household_id text NOT NULL REFERENCES household(household_id),
  model_version text NOT NULL,
  weights_version text NOT NULL,
  opportunity_point double precision,
  readiness_state text NOT NULL CHECK (readiness_state IN
    ('unavailable','unknown','none_observed','signal','active_consideration','in_pipeline')),
  readiness_point double precision,
  confidence double precision NOT NULL CHECK (confidence >= 0 AND confidence <= 1),
  completeness double precision NOT NULL CHECK (completeness >= 0 AND completeness <= 1),
  unavailable_share double precision NOT NULL CHECK (unavailable_share >= 0 AND unavailable_share <= 1),
  assessed_weight double precision NOT NULL CHECK (assessed_weight >= 0 AND assessed_weight <= 1),
  assessment_state text NOT NULL CHECK (assessment_state IN ('unassessed','partial','assessed')),
  lane text NOT NULL CHECK (lane IN ('ranked','thin_evidence','unassessed')),
  document jsonb NOT NULL CHECK (jsonb_typeof(document) = 'object'),
  score_seq bigint REFERENCES score(score_seq),
  computed_at timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT household_assessment_point_iff_assessed CHECK (
    (assessment_state = 'unassessed') = (opportunity_point IS NULL)
  ),
  CONSTRAINT household_assessment_document_agrees CHECK (
    document->>'household_id' = household_id
    AND document->>'lane' = lane
    AND document->>'weights_version' = weights_version
  )
);

CREATE INDEX household_assessment_household_computed_idx
  ON household_assessment (household_id, computed_at DESC, assessment_seq DESC);

CREATE OR REPLACE FUNCTION household_assessment_append_only() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
  RAISE EXCEPTION 'household assessments are append-only' USING ERRCODE='MI028';
END;
$$;

CREATE TRIGGER household_assessment_append_only_trg
  BEFORE UPDATE OR DELETE ON household_assessment
  FOR EACH ROW EXECUTE FUNCTION household_assessment_append_only();

GRANT SELECT, INSERT ON household_assessment TO operator, learning_operator;
GRANT USAGE, SELECT ON SEQUENCE household_assessment_assessment_seq_seq TO operator, learning_operator;
