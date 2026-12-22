-- Issue #465 D4: retrieval-only artifact liveness and append-only retention tombstones.
-- Result rows stay immutable; this index is populated transactionally with result append.

CREATE TABLE retrieval.retrieval_artifact (
    checksum              CHAR(64) PRIMARY KEY
                          CHECK (checksum ~ '^[0-9a-f]{64}$'),
    first_observed_at     TIMESTAMPTZ NOT NULL
);

CREATE TABLE retrieval.retrieval_artifact_reference (
    reference_key         CHAR(64) PRIMARY KEY
                          CHECK (reference_key ~ '^[0-9a-f]{64}$'),
    result_id             TEXT NOT NULL REFERENCES retrieval.retrieval_result(result_id)
                          ON UPDATE RESTRICT ON DELETE RESTRICT,
    artifact_id           TEXT NOT NULL CHECK (btrim(artifact_id)<>''),
    role                  TEXT NOT NULL CHECK (role IN ('raw','admitted')),
    checksum              CHAR(64) NOT NULL REFERENCES retrieval.retrieval_artifact(checksum)
                          ON UPDATE RESTRICT ON DELETE RESTRICT,
    byte_size             BIGINT NOT NULL CHECK (byte_size>0),
    referenced_at         TIMESTAMPTZ NOT NULL,
    CONSTRAINT retrieval_artifact_reference_result_identity_unique
        UNIQUE (result_id, artifact_id)
);

CREATE TABLE retrieval.retrieval_artifact_reference_tombstone (
    reference_key         CHAR(64) PRIMARY KEY
                          REFERENCES retrieval.retrieval_artifact_reference(reference_key)
                          ON UPDATE RESTRICT ON DELETE RESTRICT,
    checksum              CHAR(64) NOT NULL REFERENCES retrieval.retrieval_artifact(checksum)
                          ON UPDATE RESTRICT ON DELETE RESTRICT,
    reason                TEXT NOT NULL CHECK (reason='retention_expired'),
    cutoff                TIMESTAMPTZ NOT NULL,
    tombstoned_at         TIMESTAMPTZ NOT NULL,
    CONSTRAINT retrieval_reference_tombstone_time_order
        CHECK (tombstoned_at>=cutoff)
);

CREATE TABLE retrieval.retrieval_artifact_tombstone (
    checksum               CHAR(64) PRIMARY KEY
                           REFERENCES retrieval.retrieval_artifact(checksum)
                           ON UPDATE RESTRICT ON DELETE RESTRICT,
    reason                 TEXT NOT NULL CHECK (reason='retention_expired'),
    cutoff                 TIMESTAMPTZ NOT NULL,
    tombstoned_at          TIMESTAMPTZ NOT NULL,
    reference_count        BIGINT NOT NULL CHECK (reference_count>=0),
    reference_set_checksum CHAR(64) NOT NULL
                           CHECK (reference_set_checksum ~ '^[0-9a-f]{64}$'),
    CONSTRAINT retrieval_artifact_tombstone_time_order
        CHECK (tombstoned_at>=cutoff)
);

CREATE INDEX retrieval_artifact_reference_live_idx
    ON retrieval.retrieval_artifact_reference (checksum, referenced_at, reference_key);
CREATE INDEX retrieval_reference_tombstone_checksum_idx
    ON retrieval.retrieval_artifact_reference_tombstone (checksum, reference_key);
CREATE INDEX retrieval_artifact_tombstone_time_idx
    ON retrieval.retrieval_artifact_tombstone (tombstoned_at, checksum);

-- Backfill accepted D3 rows.  chr(31) is forbidden by none of the identifiers but is
-- an unambiguous field separator for the SHA-256 identity; NUL itself is not legal in
-- PostgreSQL text.  The application uses this exact construction for new rows.
WITH artifact_rows AS (
    SELECT result.result_id, result.recorded_at,
           item.value->>'artifact_id' AS artifact_id,
           item.value->>'checksum' AS checksum
      FROM retrieval.retrieval_result AS result
      CROSS JOIN LATERAL jsonb_array_elements(
          result.raw_artifacts || result.admitted_artifacts
      ) WITH ORDINALITY AS item(value, ordinal)
)
INSERT INTO retrieval.retrieval_artifact (checksum, first_observed_at)
SELECT checksum, min(recorded_at)
  FROM artifact_rows
 GROUP BY checksum;

WITH artifact_rows AS (
    SELECT result.result_id, result.recorded_at, item.role, item.value
      FROM retrieval.retrieval_result AS result
      CROSS JOIN LATERAL (
          SELECT 'raw'::text AS role, value
            FROM jsonb_array_elements(result.raw_artifacts)
          UNION ALL
          SELECT 'admitted'::text AS role, value
            FROM jsonb_array_elements(result.admitted_artifacts)
      ) AS item
)
INSERT INTO retrieval.retrieval_artifact_reference (
    reference_key,result_id,artifact_id,role,checksum,byte_size,referenced_at
)
SELECT encode(sha256(convert_to(
           result_id || chr(31) || (value->>'artifact_id') || chr(31) || role || chr(31)
           || (value->>'checksum'), 'UTF8')), 'hex'),
       result_id, (value->>'artifact_id'), role, (value->>'checksum'),
       (value->>'byte_size')::bigint, recorded_at
  FROM artifact_rows;

CREATE TRIGGER retrieval_artifact_immutable
BEFORE UPDATE OR DELETE ON retrieval.retrieval_artifact
FOR EACH ROW EXECUTE FUNCTION retrieval.refuse_immutable_mutation();

CREATE TRIGGER retrieval_artifact_reference_immutable
BEFORE UPDATE OR DELETE ON retrieval.retrieval_artifact_reference
FOR EACH ROW EXECUTE FUNCTION retrieval.refuse_immutable_mutation();

CREATE TRIGGER retrieval_artifact_reference_tombstone_immutable
BEFORE UPDATE OR DELETE ON retrieval.retrieval_artifact_reference_tombstone
FOR EACH ROW EXECUTE FUNCTION retrieval.refuse_immutable_mutation();

CREATE TRIGGER retrieval_artifact_tombstone_immutable
BEFORE UPDATE OR DELETE ON retrieval.retrieval_artifact_tombstone
FOR EACH ROW EXECUTE FUNCTION retrieval.refuse_immutable_mutation();

REVOKE ALL ON retrieval.retrieval_artifact,
    retrieval.retrieval_artifact_reference,
    retrieval.retrieval_artifact_reference_tombstone,
    retrieval.retrieval_artifact_tombstone FROM PUBLIC;

GRANT SELECT, INSERT ON retrieval.retrieval_artifact,
    retrieval.retrieval_artifact_reference,
    retrieval.retrieval_artifact_reference_tombstone,
    retrieval.retrieval_artifact_tombstone TO retrieval_operator;
