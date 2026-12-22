-- Issue #618 S11: reconcile the persisted S3 feature-band contract with S6's
-- continuous fractional life-stage intervals.  PostgreSQL numeric retains existing
-- integer minor-unit values exactly while admitting fractional bounds.

DO $$
DECLARE
    low_type text;
    high_type text;
BEGIN
    SELECT data_type INTO low_type
      FROM information_schema.columns
     WHERE table_schema = 'public'
       AND table_name = 'feature_measurement'
       AND column_name = 'band_low';
    SELECT data_type INTO high_type
      FROM information_schema.columns
     WHERE table_schema = 'public'
       AND table_name = 'feature_measurement'
       AND column_name = 'band_high';

    IF low_type IS DISTINCT FROM 'bigint' OR high_type IS DISTINCT FROM 'bigint' THEN
        RAISE EXCEPTION
            'feature_measurement band columns must be bigint before migration 0030'
            USING ERRCODE = 'MI030';
    END IF;
END;
$$;

ALTER TABLE public.feature_measurement
    ALTER COLUMN band_low TYPE numeric USING band_low::numeric,
    ALTER COLUMN band_high TYPE numeric USING band_high::numeric;
