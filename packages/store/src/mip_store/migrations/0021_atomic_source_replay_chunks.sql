-- Commit bounded source replay chunks atomically and retain a durable parser cursor.

ALTER TYPE public.source_quarantine_reason ADD VALUE IF NOT EXISTS 'unparseable_record';

ALTER TABLE public.source_quarantine
    ADD COLUMN diagnostic text;

ALTER TABLE public.source_quarantine
    ADD CONSTRAINT source_quarantine_diagnostic_check
    CHECK (diagnostic IS NULL OR (public.source_text_nonblank(diagnostic) AND length(diagnostic) <= 2048));

CREATE TABLE public.source_replay_chunk (
    replay_id text NOT NULL REFERENCES public.source_replay(replay_id),
    chunk_ordinal bigint NOT NULL CHECK (chunk_ordinal >= 1),
    checkpoint_generation bigint NOT NULL CHECK (checkpoint_generation >= 0),
    chunk_checksum text NOT NULL CHECK (chunk_checksum ~ '^[0-9a-f]{64}$'),
    receipt_json jsonb NOT NULL CHECK (public.source_replay_document_valid(receipt_json)),
    committed_at timestamptz NOT NULL DEFAULT pg_catalog.clock_timestamp(),
    PRIMARY KEY (replay_id, chunk_ordinal)
);

CREATE TRIGGER source_replay_chunk_immutable
    BEFORE UPDATE OR DELETE ON public.source_replay_chunk
    FOR EACH ROW EXECUTE FUNCTION public.source_chassis_history_immutable();

CREATE OR REPLACE FUNCTION public.source_quarantine_document_valid(document jsonb)
RETURNS boolean
LANGUAGE sql IMMUTABLE
SET search_path TO '$user', 'public'
AS $func$
    SELECT source_json_exact_keys(document,ARRAY[
        'replay_id','source_id','artifact_checksum','mapping_version','evidence_scope',
        'row_ordinal','reason','source_record_token','diagnostic'
    ])
    AND source_json_nonblank_string(document->'replay_id')
    AND source_json_nonblank_string(document->'source_id')
    AND source_json_lower_hex(document->'artifact_checksum',64)
    AND source_json_nonblank_string(document->'mapping_version')
    AND pg_catalog.jsonb_typeof(document->'evidence_scope')='string'
    AND document->>'evidence_scope' IN ('fixture','shadow','production')
    AND pg_catalog.jsonb_typeof(document->'row_ordinal')='number'
    AND (document->>'row_ordinal')::NUMERIC=pg_catalog.trunc((document->>'row_ordinal')::NUMERIC)
    AND (document->>'row_ordinal')::NUMERIC>=0
    AND pg_catalog.jsonb_typeof(document->'reason')='string'
    AND document->>'reason' IN (
        'schema_drift','unknown_mapping_version','invalid_time','missing_identity_key',
        'ambiguous_identity','reversal_inconsistency','prohibited_field','unparseable_record'
    )
    AND (
        pg_catalog.jsonb_typeof(document->'source_record_token')='null'
        OR source_json_lower_hex(document->'source_record_token',16)
    )
    AND (
        pg_catalog.jsonb_typeof(document->'diagnostic')='null'
        OR (
            source_json_nonblank_string(document->'diagnostic')
            AND length(document->>'diagnostic') <= 2048
        )
    )
    AND (
        (
            document->>'reason'='unparseable_record'
            AND pg_catalog.jsonb_typeof(document->'diagnostic')='string'
            AND pg_catalog.jsonb_typeof(document->'source_record_token')='null'
        )
        OR (
            document->>'reason'<>'unparseable_record'
            AND pg_catalog.jsonb_typeof(document->'diagnostic')='null'
        )
    );
$func$;

CREATE OR REPLACE FUNCTION public.source_replay_document_valid(document jsonb)
RETURNS boolean
LANGUAGE sql IMMUTABLE
SET search_path TO '$user', 'public'
AS $func$
    SELECT (
        source_json_exact_keys(document,ARRAY[
            'replay_id','key','mapping_id','source_id','state','received_count','parsed_count',
            'quarantined_count','canonicalized_count','deduplicated_count','schema_fingerprint',
            'started_at','completed_at','lease_expires_at','attempt'
        ])
        OR source_json_exact_keys(document,ARRAY[
            'replay_id','key','mapping_id','source_id','state','received_count','parsed_count',
            'quarantined_count','canonicalized_count','deduplicated_count','schema_fingerprint',
            'started_at','completed_at','lease_expires_at','attempt','input_checkpoint',
            'checkpoint_generation'
        ])
    )
    AND source_json_exact_keys(document->'key',ARRAY[
        'source_id','mapping_id','approved_proposal_checksum','artifact_checksum',
        'parser_version','mapping_version','effective_cutoff','evidence_scope'
    ])
    AND source_json_nonblank_string(document->'replay_id')
    AND source_json_nonblank_string(document->'mapping_id')
    AND source_json_nonblank_string(document->'source_id')
    AND pg_catalog.jsonb_typeof(document->'state')='string'
    AND document->>'state' IN ('running','complete','failed')
    AND NOT EXISTS (SELECT 1 FROM pg_catalog.jsonb_each(document) item
      WHERE item.key IN ('received_count','parsed_count','quarantined_count',
                         'canonicalized_count','deduplicated_count','attempt',
                         'checkpoint_generation')
        AND (pg_catalog.jsonb_typeof(item.value)<>'number'
             OR (item.value #>> '{}')::NUMERIC<>pg_catalog.trunc((item.value #>> '{}')::NUMERIC)))
    AND (pg_catalog.jsonb_typeof(document->'schema_fingerprint')='null'
         OR source_json_lower_hex(document->'schema_fingerprint',64))
    AND source_json_timestamp_valid(document->'started_at',FALSE)
    AND source_json_timestamp_valid(document->'completed_at',TRUE)
    AND source_json_timestamp_valid(document->'lease_expires_at',TRUE)
    AND source_json_timestamp_valid(document->'key'->'effective_cutoff',FALSE)
    AND source_json_nonblank_string(document->'key'->'source_id')
    AND source_json_nonblank_string(document->'key'->'mapping_id')
    AND source_json_lower_hex(document->'key'->'approved_proposal_checksum',64)
    AND source_json_lower_hex(document->'key'->'artifact_checksum',64)
    AND source_json_nonblank_string(document->'key'->'parser_version')
    AND source_json_nonblank_string(document->'key'->'mapping_version')
    AND pg_catalog.jsonb_typeof(document->'key'->'evidence_scope')='string'
    AND document->'key'->>'evidence_scope' IN ('fixture','shadow','production')
    AND (
        NOT (document ? 'input_checkpoint')
        OR pg_catalog.jsonb_typeof(document->'input_checkpoint')='null'
        OR (
            source_json_exact_keys(document->'input_checkpoint',ARRAY[
                'records_read','byte_offset','chunk_ordinal'
            ])
            AND NOT EXISTS (
                SELECT 1 FROM pg_catalog.jsonb_each(document->'input_checkpoint') item
                WHERE pg_catalog.jsonb_typeof(item.value)<>'number'
                   OR (item.value #>> '{}')::NUMERIC
                      <> pg_catalog.trunc((item.value #>> '{}')::NUMERIC)
                   OR (item.value #>> '{}')::NUMERIC < 0
            )
            AND (document->'input_checkpoint'->>'records_read')::BIGINT
                = (document->>'received_count')::BIGINT
        )
    )
    AND (
        NOT (document ? 'checkpoint_generation')
        OR (document->>'checkpoint_generation')::BIGINT >= 0
    );
$func$;

CREATE OR REPLACE FUNCTION public.source_checkpoint_guard() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER
SET search_path TO 'pg_catalog'
AS $func$
DECLARE valid_replay boolean;
DECLARE checkpoint_exists boolean;
BEGIN
    IF TG_OP='INSERT' AND NEW.generation<>1 THEN
        EXECUTE pg_catalog.format(
            'SELECT EXISTS (SELECT 1 FROM %I.%I WHERE source_id=$1 AND evidence_scope=$2)',
            TG_TABLE_SCHEMA,TG_TABLE_NAME
        ) INTO checkpoint_exists USING NEW.source_id,NEW.evidence_scope;
        IF NOT checkpoint_exists THEN
            RAISE EXCEPTION 'initial source checkpoint generation must be exactly 1'
                USING ERRCODE='MI071';
        END IF;
    END IF;
    IF TG_OP = 'UPDATE' AND (
        ROW(NEW.source_id, NEW.evidence_scope) IS DISTINCT FROM
        ROW(OLD.source_id, OLD.evidence_scope)
        OR NEW.generation <> OLD.generation + 1
    ) THEN
        RAISE EXCEPTION 'source checkpoint generation compare-and-set failed'
            USING ERRCODE = 'MI071';
    END IF;
    EXECUTE pg_catalog.format(
        'SELECT EXISTS ('
        'SELECT 1 FROM %I.source_replay r '
        'JOIN %I.source_mapping_proposal p ON p.mapping_id = r.mapping_id '
        'JOIN %I.source_mapping_approval a ON a.mapping_id = p.mapping_id '
        'WHERE r.replay_id = $1 AND r.source_id = $2 AND r.evidence_scope = $3 '
        'AND r.artifact_checksum = $4 AND r.effective_cutoff = $5 '
        'AND r.schema_fingerprint = $6 AND r.state = ''complete'' '
        'AND r.schema_fingerprint = p.schema_fingerprint)'
        , TG_TABLE_SCHEMA, TG_TABLE_SCHEMA, TG_TABLE_SCHEMA
    ) INTO valid_replay USING NEW.replay_id, NEW.source_id, NEW.evidence_scope,
        NEW.artifact_checksum, NEW.effective_cutoff, NEW.schema_fingerprint;
    IF NOT valid_replay THEN
        RAISE EXCEPTION 'checkpoint requires a completed approved schema-matched replay'
            USING ERRCODE = 'MI071';
    END IF;
    RETURN NEW;
END;
$func$;

CREATE OR REPLACE FUNCTION public.source_replay_transition_guard() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER
SET search_path TO 'pg_catalog'
AS $func$
DECLARE approved boolean;
DECLARE observation_count bigint;
DECLARE quarantine_count bigint;
DECLARE occurrence_count bigint;
DECLARE guard_hash text;
BEGIN
    guard_hash := pg_catalog.encode(pg_catalog.sha256(pg_catalog.convert_to(
        COALESCE(pg_catalog.current_setting('mip.source_completion_guard', TRUE),''),'UTF8'
    )),'hex');
    IF pg_catalog.current_setting('mip.source_completion_guard', TRUE) IS NULL
       OR (NEW.state <> 'running' AND guard_hash <> OLD.claim_token_hash)
       OR (NEW.state = 'running' AND guard_hash <> NEW.claim_token_hash)
    THEN
        RAISE EXCEPTION 'source replay transition requires guarded completion function'
            USING ERRCODE = '42501';
    END IF;
    IF OLD.state <> 'running' THEN
        RAISE EXCEPTION 'terminal source replay is immutable' USING ERRCODE = 'MI071';
    END IF;
    IF ROW(NEW.replay_id, NEW.replay_fingerprint, NEW.source_id, NEW.mapping_id,
           NEW.approved_proposal_checksum,NEW.artifact_checksum, NEW.parser_version,
           NEW.mapping_version,NEW.effective_cutoff, NEW.evidence_scope)
       IS DISTINCT FROM
       ROW(OLD.replay_id, OLD.replay_fingerprint, OLD.source_id, OLD.mapping_id,
           OLD.approved_proposal_checksum,OLD.artifact_checksum, OLD.parser_version,
           OLD.mapping_version,OLD.effective_cutoff, OLD.evidence_scope)
    THEN
        RAISE EXCEPTION 'illegal source replay transition' USING ERRCODE = 'MI071';
    END IF;
    IF NEW.state = 'running' AND NEW.claim_token_hash = OLD.claim_token_hash THEN
        IF NEW.started_at IS DISTINCT FROM OLD.started_at OR NEW.attempt <> OLD.attempt
           OR NEW.lease_expires_at < OLD.lease_expires_at
           OR NEW.received_count < OLD.received_count OR NEW.parsed_count < OLD.parsed_count
           OR NEW.quarantined_count < OLD.quarantined_count
           OR NEW.canonicalized_count < OLD.canonicalized_count
           OR NEW.deduplicated_count < OLD.deduplicated_count
        THEN
            RAISE EXCEPTION 'illegal replay chunk progress transition' USING ERRCODE='MI071';
        END IF;
    ELSIF NEW.state = 'running' THEN
        IF OLD.lease_expires_at >= pg_catalog.clock_timestamp()
           OR NEW.attempt <> OLD.attempt + 1
        THEN
            RAISE EXCEPTION 'illegal replay recovery transition' USING ERRCODE='MI071';
        END IF;
    ELSIF NEW.started_at IS DISTINCT FROM OLD.started_at THEN
        RAISE EXCEPTION 'illegal source replay transition' USING ERRCODE='MI071';
    END IF;
    IF NEW.state IN ('running','complete') AND NEW.received_count > 0 THEN
        EXECUTE pg_catalog.format(
            'SELECT EXISTS (SELECT 1 FROM %I.source_mapping_approval a '
            'JOIN %I.source_mapping_proposal p ON p.mapping_id=a.mapping_id '
            'WHERE p.mapping_id=$1 AND p.proposal_checksum=$2 '
            'AND p.schema_fingerprint=$3 AND a.expected_proposal_checksum=$2)',
            TG_TABLE_SCHEMA, TG_TABLE_SCHEMA
        ) INTO approved USING NEW.mapping_id, NEW.approved_proposal_checksum,
            NEW.schema_fingerprint;
        EXECUTE pg_catalog.format(
            'SELECT count(*) FROM %I.source_observation WHERE replay_id=$1', TG_TABLE_SCHEMA
        ) INTO observation_count USING NEW.replay_id;
        EXECUTE pg_catalog.format(
            'SELECT count(*) FROM %I.source_quarantine WHERE replay_id=$1', TG_TABLE_SCHEMA
        ) INTO quarantine_count USING NEW.replay_id;
        EXECUTE pg_catalog.format(
            'SELECT count(*) FROM %I.source_observation_occurrence WHERE replay_id=$1',
            TG_TABLE_SCHEMA
        ) INTO occurrence_count USING NEW.replay_id;
        IF (NEW.canonicalized_count > 0 AND NOT approved)
           OR NEW.received_count <> occurrence_count + quarantine_count
           OR NEW.canonicalized_count <> observation_count
           OR NEW.deduplicated_count <> occurrence_count - observation_count
           OR NEW.quarantined_count <> quarantine_count THEN
            RAISE EXCEPTION 'incoherent source replay progress' USING ERRCODE = 'MI071';
        END IF;
    END IF;
    RETURN NEW;
END;
$func$;

CREATE FUNCTION public.source_complete_replay_chunk(
    source_schema name,
    claim_token text,
    receipt_json jsonb,
    observations_json jsonb,
    quarantines_json jsonb,
    expected_checkpoint_generation bigint,
    checkpoint_json jsonb DEFAULT NULL
) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER
SET search_path TO 'pg_catalog'
AS $func$
DECLARE installed boolean;
DECLARE expected_owner oid;
DECLARE schema_oid oid;
DECLARE schema_owner oid;
DECLARE current_replay record;
DECLARE current_checkpoint_generation bigint;
DECLARE requested_chunk bigint;
DECLARE requested_records bigint;
DECLARE zero_terminal boolean;
DECLARE observation_rows bigint;
DECLARE quarantine_rows bigint;
DECLARE parsed_rows bigint;
DECLARE canonicalized_delta bigint;
DECLARE chunk_checksum text;
DECLARE prior_chunk record;
DECLARE collisions_valid boolean;
DECLARE documents_valid boolean;
DECLARE coverage_valid boolean;
DECLARE changed bigint;
DECLARE durable_receipt jsonb;
BEGIN
    IF claim_token !~ '^[0-9a-f]{64}$' THEN RAISE EXCEPTION 'invalid replay claim token'; END IF;
    SELECT oid INTO expected_owner FROM pg_catalog.pg_roles WHERE rolname=current_user;
    SELECT oid,nspowner INTO schema_oid,schema_owner FROM pg_catalog.pg_namespace
      WHERE nspname=source_schema;
    IF schema_oid IS NULL OR NOT (
        schema_owner=expected_owner OR (
            schema_owner=(SELECT oid FROM pg_catalog.pg_roles WHERE rolname='pg_database_owner')
            AND expected_owner=(SELECT datdba FROM pg_catalog.pg_database
                                 WHERE datname=pg_catalog.current_database())
        )
    ) OR (
        SELECT count(*) FROM pg_catalog.pg_class
         WHERE relnamespace=schema_oid AND relname IN (
            'source_chassis_installation','source_replay','source_observation',
            'source_observation_occurrence','source_quarantine','source_checkpoint',
            'source_mapping_proposal','source_mapping_approval','source_replay_chunk'
         ) AND relowner=expected_owner
    ) <> 9 THEN
        RAISE EXCEPTION 'unmanaged or incorrectly owned source chassis schema';
    END IF;
    EXECUTE pg_catalog.format(
        'SELECT EXISTS (SELECT 1 FROM %I.source_chassis_installation '
        'WHERE schema_name=$1 AND marker=''MIP_MANAGED_SCHEMA:phase82:v1'')', source_schema
    ) INTO installed USING source_schema;
    IF NOT installed THEN RAISE EXCEPTION 'unmanaged source chassis schema'; END IF;
    IF pg_catalog.jsonb_typeof(observations_json)<>'array'
       OR pg_catalog.jsonb_typeof(quarantines_json)<>'array'
       OR pg_catalog.jsonb_typeof(receipt_json)<>'object' THEN
        RAISE EXCEPTION 'source replay chunk documents have invalid shape';
    END IF;
    EXECUTE pg_catalog.format(
        'SELECT %I.source_replay_document_valid($1) '
        'AND NOT EXISTS (SELECT 1 FROM pg_catalog.jsonb_array_elements($2) item '
        ' WHERE NOT %I.source_observation_document_valid(item)) '
        'AND NOT EXISTS (SELECT 1 FROM pg_catalog.jsonb_array_elements($3) item '
        ' WHERE NOT %I.source_quarantine_document_valid(item)) '
        'AND ($4 IS NULL OR %I.source_checkpoint_document_valid($4))',
        source_schema,source_schema,source_schema,source_schema
    ) INTO documents_valid USING receipt_json,observations_json,quarantines_json,checkpoint_json;
    IF NOT documents_valid OR pg_catalog.jsonb_typeof(receipt_json->'input_checkpoint')<>'object'
    THEN RAISE EXCEPTION 'source replay chunk documents have invalid shape'; END IF;

    EXECUTE pg_catalog.format(
        'SELECT * FROM %I.source_replay WHERE replay_id=$1 FOR UPDATE', source_schema
    ) INTO current_replay USING receipt_json->>'replay_id';
    IF current_replay IS NULL
       OR current_replay.claim_token_hash<>pg_catalog.encode(pg_catalog.sha256(
            pg_catalog.convert_to(claim_token,'UTF8')),'hex')
       OR ROW(current_replay.replay_id,current_replay.source_id,current_replay.mapping_id,
              current_replay.artifact_checksum,current_replay.parser_version,
              current_replay.mapping_version,current_replay.effective_cutoff,
              current_replay.evidence_scope::text,current_replay.schema_fingerprint,
              current_replay.started_at,current_replay.attempt)
          IS DISTINCT FROM
          ROW(receipt_json->>'replay_id',receipt_json->>'source_id',
              receipt_json->>'mapping_id',receipt_json->'key'->>'artifact_checksum',
              receipt_json->'key'->>'parser_version',receipt_json->'key'->>'mapping_version',
              (receipt_json->'key'->>'effective_cutoff')::timestamptz,
              receipt_json->'key'->>'evidence_scope',receipt_json->>'schema_fingerprint',
              (receipt_json->>'started_at')::timestamptz,(receipt_json->>'attempt')::bigint)
    THEN RAISE EXCEPTION 'chunk document does not match the current locked replay claim'; END IF;

    requested_chunk := (receipt_json->'input_checkpoint'->>'chunk_ordinal')::bigint;
    requested_records := (receipt_json->'input_checkpoint'->>'records_read')::bigint;
    zero_terminal := requested_records=0
        AND current_replay.received_count=0
        AND COALESCE(
            pg_catalog.jsonb_typeof(current_replay.replay_json->'input_checkpoint'),
            'null'
        )='null'
        AND requested_chunk=1
        AND receipt_json->>'state'='complete'
        AND pg_catalog.jsonb_array_length(observations_json)=0
        AND pg_catalog.jsonb_array_length(quarantines_json)=0;
    SELECT pg_catalog.encode(pg_catalog.sha256(pg_catalog.convert_to(
        pg_catalog.jsonb_build_object(
            'replay_id',receipt_json->'replay_id',
            'key',receipt_json->'key',
            'state',receipt_json->'state',
            'input_checkpoint',receipt_json->'input_checkpoint',
            'expected_checkpoint_generation',expected_checkpoint_generation,
            'checkpoint',CASE WHEN checkpoint_json IS NULL THEN NULL
                              ELSE checkpoint_json - 'advanced_at' END,
            'observations',observations_json,
            'quarantines',COALESCE((
                SELECT pg_catalog.jsonb_agg(value - 'source_record_token' ORDER BY
                                           (value->>'row_ordinal')::bigint)
                FROM pg_catalog.jsonb_array_elements(quarantines_json)
            ),'[]'::jsonb)
        )::text,'UTF8')),'hex') INTO chunk_checksum;
    EXECUTE pg_catalog.format(
        'SELECT chunk_checksum,receipt_json FROM %I.source_replay_chunk '
        'WHERE replay_id=$1 AND chunk_ordinal=$2', source_schema
    ) INTO prior_chunk USING current_replay.replay_id,requested_chunk;
    IF prior_chunk IS NOT NULL THEN
        IF prior_chunk.chunk_checksum<>chunk_checksum THEN
            RAISE EXCEPTION 'replay chunk generation already has different content'
                USING ERRCODE='MI071';
        END IF;
        RETURN prior_chunk.receipt_json;
    END IF;
    IF current_replay.state<>'running'
       OR current_replay.lease_expires_at<pg_catalog.clock_timestamp()
       OR (receipt_json->>'state') NOT IN ('running','complete')
       OR ((receipt_json->>'state')='complete') <> (receipt_json->>'completed_at' IS NOT NULL)
       OR (receipt_json->>'lease_expires_at')::timestamptz < current_replay.lease_expires_at
       OR requested_chunk <> COALESCE(
            (current_replay.replay_json->'input_checkpoint'->>'chunk_ordinal')::bigint,0
          ) + 1
       OR (requested_records <= current_replay.received_count AND NOT zero_terminal)
       OR (
            (receipt_json->'input_checkpoint'->>'byte_offset')::bigint
                <= COALESCE(
                    (current_replay.replay_json->'input_checkpoint'->>'byte_offset')::bigint,
                    0
                )
            AND NOT zero_terminal
          )
    THEN RAISE EXCEPTION 'invalid replay chunk state, cursor, or lease' USING ERRCODE='MI071';
    END IF;

    observation_rows := pg_catalog.jsonb_array_length(observations_json);
    quarantine_rows := pg_catalog.jsonb_array_length(quarantines_json);
    SELECT observation_rows + count(*) INTO parsed_rows
      FROM pg_catalog.jsonb_array_elements(quarantines_json) item
     WHERE item->>'reason'<>'unparseable_record';
    IF requested_records=0 AND current_replay.received_count=0
       AND observation_rows=0 AND quarantine_rows=0 THEN
        coverage_valid := true;
    ELSE
        SELECT count(*) = requested_records-current_replay.received_count
               AND min(ordinal)=current_replay.received_count
               AND max(ordinal)=requested_records-1
               AND count(*)=count(DISTINCT ordinal)
          INTO coverage_valid
          FROM (
            SELECT (value->>'row_ordinal')::bigint ordinal
              FROM pg_catalog.jsonb_array_elements(observations_json)
            UNION ALL
            SELECT (value->>'row_ordinal')::bigint
              FROM pg_catalog.jsonb_array_elements(quarantines_json)
          ) ordinals;
    END IF;
    IF NOT coverage_valid THEN
        RAISE EXCEPTION 'replay chunk must cover every contiguous input ordinal'
            USING ERRCODE='MI071';
    END IF;
    IF EXISTS (
        SELECT 1 FROM pg_catalog.jsonb_array_elements(observations_json) item
        WHERE ROW(item->>'replay_id',item->>'source_id',item->>'artifact_checksum',
                  item->>'mapping_version',item->>'evidence_scope') IS DISTINCT FROM
              ROW(current_replay.replay_id,current_replay.source_id,
                  current_replay.artifact_checksum,current_replay.mapping_version,
                  current_replay.evidence_scope::text)
    ) OR EXISTS (
        SELECT 1 FROM pg_catalog.jsonb_array_elements(quarantines_json) item
        WHERE ROW(item->>'replay_id',item->>'source_id',item->>'artifact_checksum',
                  item->>'mapping_version',item->>'evidence_scope') IS DISTINCT FROM
              ROW(current_replay.replay_id,current_replay.source_id,
                  current_replay.artifact_checksum,current_replay.mapping_version,
                  current_replay.evidence_scope::text)
    ) THEN RAISE EXCEPTION 'source replay chunk provenance mismatch' USING ERRCODE='MI071';
    END IF;

    EXECUTE pg_catalog.format(
        'SELECT generation FROM %I.source_checkpoint WHERE source_id=$1 '
        'AND evidence_scope=$2::%I.evidence_scope FOR UPDATE', source_schema,source_schema
    ) INTO current_checkpoint_generation USING current_replay.source_id,
        current_replay.evidence_scope::text;
    current_checkpoint_generation := COALESCE(current_checkpoint_generation,0);
    IF current_checkpoint_generation<>expected_checkpoint_generation
       OR COALESCE((current_replay.replay_json->>'checkpoint_generation')::bigint,
                   expected_checkpoint_generation)<>expected_checkpoint_generation
    THEN RAISE EXCEPTION 'source checkpoint compare-and-set failed' USING ERRCODE='MI071';
    END IF;
    IF checkpoint_json IS NULL THEN
        IF (receipt_json->>'checkpoint_generation')::bigint<>expected_checkpoint_generation THEN
            RAISE EXCEPTION 'receipt checkpoint generation changed without a checkpoint'
                USING ERRCODE='MI071';
        END IF;
    ELSIF (receipt_json->>'state')<>'complete'
       OR (checkpoint_json->>'generation')::bigint<>expected_checkpoint_generation+1
       OR (receipt_json->>'checkpoint_generation')::bigint
          <>(checkpoint_json->>'generation')::bigint
       OR ROW(checkpoint_json->>'replay_id',checkpoint_json->>'source_id',
              checkpoint_json->>'evidence_scope',checkpoint_json->>'artifact_checksum',
              (checkpoint_json->>'effective_cutoff')::timestamptz,
              checkpoint_json->>'schema_fingerprint') IS DISTINCT FROM
          ROW(current_replay.replay_id,current_replay.source_id,
              current_replay.evidence_scope::text,current_replay.artifact_checksum,
              current_replay.effective_cutoff,current_replay.schema_fingerprint)
    THEN RAISE EXCEPTION 'checkpoint provenance does not match terminal replay chunk'
        USING ERRCODE='MI071';
    END IF;

    PERFORM pg_catalog.set_config('mip.source_completion_guard', claim_token, TRUE);
    EXECUTE pg_catalog.format(
        'INSERT INTO %I.source_observation '
        '(observation_id,replay_id,source_id,source_record_id,artifact_checksum,row_ordinal,'
        'mapping_version,evidence_scope,canonical_fields,observed_at) '
        'SELECT x.observation_id,x.replay_id,x.source_id,x.source_record_id,x.artifact_checksum,'
        'x.row_ordinal,x.mapping_version,x.evidence_scope::%I.evidence_scope,x.canonical_fields,'
        'x.observed_at FROM pg_catalog.jsonb_to_recordset($1) AS x('
        'observation_id text,replay_id text,source_id text,source_record_id text,'
        'artifact_checksum text,row_ordinal bigint,mapping_version text,evidence_scope text,'
        'canonical_fields jsonb,observed_at timestamptz) ON CONFLICT (observation_id) DO NOTHING',
        source_schema,source_schema
    ) USING observations_json;
    GET DIAGNOSTICS canonicalized_delta = ROW_COUNT;
    EXECUTE pg_catalog.format(
        'SELECT NOT EXISTS (SELECT 1 FROM pg_catalog.jsonb_to_recordset($1) AS x('
        'observation_id text,replay_id text,source_id text,source_record_id text,'
        'artifact_checksum text,row_ordinal bigint,mapping_version text,evidence_scope text,'
        'canonical_fields jsonb,observed_at timestamptz) '
        'JOIN %I.source_observation o USING (observation_id) WHERE '
        'ROW(o.source_id,o.source_record_id,o.mapping_version,o.evidence_scope::text,'
        'o.canonical_fields,o.observed_at) IS DISTINCT FROM '
        'ROW(x.source_id,x.source_record_id,x.mapping_version,x.evidence_scope,'
        'x.canonical_fields,x.observed_at))', source_schema
    ) INTO collisions_valid USING observations_json;
    IF NOT collisions_valid THEN
        RAISE EXCEPTION 'source observation identity collision has different content';
    END IF;
    EXECUTE pg_catalog.format(
        'INSERT INTO %I.source_observation_occurrence '
        '(replay_id,row_ordinal,observation_id,source_id,artifact_checksum,mapping_version,evidence_scope) '
        'SELECT x.replay_id,x.row_ordinal,x.observation_id,x.source_id,x.artifact_checksum,'
        'x.mapping_version,x.evidence_scope::%I.evidence_scope '
        'FROM pg_catalog.jsonb_to_recordset($1) AS x('
        'observation_id text,replay_id text,source_id text,source_record_id text,'
        'artifact_checksum text,row_ordinal bigint,mapping_version text,evidence_scope text,'
        'canonical_fields jsonb,observed_at timestamptz)', source_schema,source_schema
    ) USING observations_json;
    EXECUTE pg_catalog.format(
        'INSERT INTO %I.source_quarantine '
        '(replay_id,source_id,artifact_checksum,mapping_version,evidence_scope,row_ordinal,'
        'reason,source_record_token,diagnostic) SELECT x.replay_id,x.source_id,'
        'x.artifact_checksum,x.mapping_version,x.evidence_scope::%I.evidence_scope,'
        'x.row_ordinal,x.reason::%I.source_quarantine_reason,x.source_record_token,x.diagnostic '
        'FROM pg_catalog.jsonb_to_recordset($1) AS x(replay_id text,source_id text,'
        'artifact_checksum text,mapping_version text,evidence_scope text,row_ordinal bigint,'
        'reason text,source_record_token text,diagnostic text)',
        source_schema,source_schema,source_schema
    ) USING quarantines_json;

    durable_receipt := pg_catalog.jsonb_set(receipt_json,'{received_count}',
        pg_catalog.to_jsonb(requested_records));
    durable_receipt := pg_catalog.jsonb_set(durable_receipt,'{parsed_count}',
        pg_catalog.to_jsonb(current_replay.parsed_count+parsed_rows));
    durable_receipt := pg_catalog.jsonb_set(durable_receipt,'{quarantined_count}',
        pg_catalog.to_jsonb(current_replay.quarantined_count+quarantine_rows));
    durable_receipt := pg_catalog.jsonb_set(durable_receipt,'{canonicalized_count}',
        pg_catalog.to_jsonb(current_replay.canonicalized_count+canonicalized_delta));
    durable_receipt := pg_catalog.jsonb_set(durable_receipt,'{deduplicated_count}',
        pg_catalog.to_jsonb(current_replay.deduplicated_count+observation_rows-canonicalized_delta));
    EXECUTE pg_catalog.format(
        'UPDATE %I.source_replay SET state=($1->>''state'')::%I.source_replay_state,'
        'received_count=($1->>''received_count'')::bigint,'
        'parsed_count=($1->>''parsed_count'')::bigint,'
        'quarantined_count=($1->>''quarantined_count'')::bigint,'
        'canonicalized_count=($1->>''canonicalized_count'')::bigint,'
        'deduplicated_count=($1->>''deduplicated_count'')::bigint,'
        'completed_at=($1->>''completed_at'')::timestamptz,'
        'lease_expires_at=($1->>''lease_expires_at'')::timestamptz,replay_json=$1 '
        'WHERE replay_id=$1->>''replay_id'' AND claim_token_hash=$2',
        source_schema,source_schema
    ) USING durable_receipt,current_replay.claim_token_hash;
    GET DIAGNOSTICS changed = ROW_COUNT;
    IF changed<>1 THEN RAISE EXCEPTION 'unknown source replay claim'; END IF;
    IF checkpoint_json IS NOT NULL THEN
        IF (checkpoint_json->>'generation')::bigint=1 THEN
            EXECUTE pg_catalog.format(
                'INSERT INTO %I.source_checkpoint '
                '(replay_id,source_id,evidence_scope,generation,watermark,effective_cutoff,'
                'overlap_start,artifact_checksum,schema_fingerprint,advanced_at) '
                'VALUES ($1->>''replay_id'',$1->>''source_id'',($1->>''evidence_scope'')::%I.evidence_scope,'
                '1,$1->>''watermark'',($1->>''effective_cutoff'')::timestamptz,'
                '($1->>''overlap_start'')::timestamptz,$1->>''artifact_checksum'','
                '$1->>''schema_fingerprint'',($1->>''advanced_at'')::timestamptz)',
                source_schema,source_schema
            ) USING checkpoint_json;
        ELSE
            EXECUTE pg_catalog.format(
                'UPDATE %I.source_checkpoint SET replay_id=$1->>''replay_id'','
                'generation=($1->>''generation'')::bigint,watermark=$1->>''watermark'','
                'effective_cutoff=($1->>''effective_cutoff'')::timestamptz,'
                'overlap_start=($1->>''overlap_start'')::timestamptz,'
                'artifact_checksum=$1->>''artifact_checksum'','
                'schema_fingerprint=$1->>''schema_fingerprint'','
                'advanced_at=($1->>''advanced_at'')::timestamptz '
                'WHERE source_id=$1->>''source_id'' '
                'AND evidence_scope=($1->>''evidence_scope'')::%I.evidence_scope '
                'AND generation=($1->>''generation'')::bigint-1', source_schema,source_schema
            ) USING checkpoint_json;
        END IF;
        GET DIAGNOSTICS changed = ROW_COUNT;
        IF changed<>1 THEN RAISE EXCEPTION 'source checkpoint compare-and-set failed'; END IF;
    END IF;
    EXECUTE pg_catalog.format(
        'INSERT INTO %I.source_replay_chunk '
        '(replay_id,chunk_ordinal,checkpoint_generation,chunk_checksum,receipt_json) '
        'VALUES ($1,$2,$3,$4,$5)',source_schema
    ) USING current_replay.replay_id,requested_chunk,
        (durable_receipt->>'checkpoint_generation')::bigint,chunk_checksum,durable_receipt;
    RETURN durable_receipt;
END;
$func$;

REVOKE ALL ON FUNCTION public.source_complete_replay_chunk(
    name,text,jsonb,jsonb,jsonb,bigint,jsonb
) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.source_complete_replay_chunk(
    name,text,jsonb,jsonb,jsonb,bigint,jsonb
) TO operator;

REVOKE ALL ON TABLE public.source_replay_chunk FROM PUBLIC;
GRANT SELECT ON TABLE public.source_replay_chunk TO operator;
