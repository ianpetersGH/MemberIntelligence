-- X20 durable execution authority. This is the dedicated retrieval stream.
CREATE TABLE retrieval.execution_policy (
    policy_id text PRIMARY KEY,
    policy_version integer NOT NULL CHECK (policy_version >= 1),
    created_at timestamptz NOT NULL,
    budget_ceiling_money numeric(20,6) NOT NULL
        CHECK (budget_ceiling_money > 0 AND budget_ceiling_money <> 'NaN'),
    budget_ceiling_calls bigint NOT NULL CHECK (budget_ceiling_calls >= 1),
    cohort_scope_checksum text NOT NULL CHECK (cohort_scope_checksum ~ '^[0-9a-f]{64}$'),
    cohort_scope_label text NOT NULL CHECK (length(cohort_scope_label) > 0),
    provider_set jsonb NOT NULL CHECK (jsonb_typeof(provider_set) = 'array'
        AND jsonb_array_length(provider_set) > 0),
    config_checksum text NOT NULL CHECK (config_checksum ~ '^[0-9a-f]{64}$'),
    pricing_version text NOT NULL CHECK (length(pricing_version) > 0),
    pricing_checksum text NOT NULL CHECK (pricing_checksum ~ '^[0-9a-f]{64}$'),
    database_name text NOT NULL CHECK (length(database_name) > 0),
    cluster_fingerprint text NOT NULL CHECK (cluster_fingerprint ~ '^[0-9a-f]{64}$'),
    runtime_role text NOT NULL CHECK (length(runtime_role) > 0),
    superseded_by text REFERENCES retrieval.execution_policy(policy_id),
    UNIQUE (cohort_scope_checksum, policy_version),
    UNIQUE (policy_id, policy_version)
);

ALTER TABLE retrieval.retrieval_batch ADD COLUMN policy_id text;
ALTER TABLE retrieval.retrieval_batch ADD COLUMN policy_version integer;
ALTER TABLE retrieval.retrieval_batch ADD CONSTRAINT batch_execution_policy
    FOREIGN KEY (policy_id, policy_version)
    REFERENCES retrieval.execution_policy(policy_id, policy_version) MATCH FULL;

CREATE FUNCTION retrieval.execution_policy_immutable() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE replacement retrieval.execution_policy;
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'execution policy history is immutable' USING ERRCODE='MI003';
    END IF;
    IF TG_OP = 'INSERT' THEN
        IF NEW.superseded_by IS NOT NULL THEN
            RAISE EXCEPTION 'new execution policy must be active' USING ERRCODE='MI003';
        END IF;
        RETURN NEW;
    END IF;
    IF (to_jsonb(NEW) - 'superseded_by') IS DISTINCT FROM
       (to_jsonb(OLD) - 'superseded_by') THEN
        RAISE EXCEPTION 'execution policy authority is immutable' USING ERRCODE='MI003';
    END IF;
    IF OLD.superseded_by IS NOT NULL THEN
        IF NEW.superseded_by IS DISTINCT FROM OLD.superseded_by THEN
            RAISE EXCEPTION 'execution policy supersession is final' USING ERRCODE='MI003';
        END IF;
        RETURN NEW;
    END IF;
    SELECT * INTO replacement FROM retrieval.execution_policy
        WHERE policy_id=NEW.superseded_by FOR UPDATE;
    IF NOT FOUND OR replacement.superseded_by IS NOT NULL
       OR replacement.cohort_scope_checksum <> OLD.cohort_scope_checksum
       OR replacement.policy_version <= OLD.policy_version THEN
        RAISE EXCEPTION 'invalid execution policy successor' USING ERRCODE='MI003';
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER execution_policy_immutable
BEFORE INSERT OR UPDATE OR DELETE ON retrieval.execution_policy
FOR EACH ROW EXECUTE FUNCTION retrieval.execution_policy_immutable();

REVOKE ALL ON retrieval.execution_policy FROM PUBLIC;
GRANT SELECT, INSERT ON retrieval.execution_policy TO retrieval_operator;
GRANT UPDATE (superseded_by) ON retrieval.execution_policy TO retrieval_operator;
