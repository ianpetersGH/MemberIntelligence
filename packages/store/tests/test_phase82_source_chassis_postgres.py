from __future__ import annotations

import copy
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from time import sleep

import psycopg
import pytest
from psycopg.types.json import Jsonb

from mip_contracts.source_chassis import (
    CanonicalObservation,
    CapturedArtifact,
    CaptureFormat,
    CardinalityBand,
    EvidenceScope,
    FieldProfile,
    MappingProposal,
    QuarantineReason,
    QuarantineRecord,
    ReplayCursor,
    ReplayKey,
    ReplayReceipt,
    ReplayState,
    SourceCheckpoint,
    SourceProfile,
    canonical_json,
    mapping_checksum,
    observation_identity,
    source_profile_checksum,
)
from mip_contracts.testing.conformance.source_chassis import check_source_chassis_store


def test_postgres_source_chassis_conformance(pg_store, dsn: str) -> None:
    def approve(row):
        pg_store._conn.execute("SET SESSION AUTHORIZATION mapping_approver")
        try:
            return pg_store.approve_mapping(row)
        finally:
            pg_store._conn.execute("RESET SESSION AUTHORIZATION")

    check_source_chassis_store(pg_store, approve=approve)
    checkpoint_before = pg_store._conn.execute(
        "SELECT * FROM source_checkpoint WHERE source_id='synthetic-crm' AND evidence_scope='fixture'"
    ).fetchone()
    assert checkpoint_before["generation"] == 4
    running_cross = pg_store._conn.execute(
        "SELECT replay_json FROM source_replay WHERE replay_id='replay-second'"
    ).fetchone()["replay_json"]
    cross_complete = {
        **running_cross,
        "state": "complete",
        "completed_at": datetime.now(tz=UTC).isoformat(),
    }
    wrong_replay_checkpoint = {
        key: (value.isoformat() if isinstance(value, datetime) else value)
        for key, value in checkpoint_before.items()
    }
    wrong_replay_checkpoint["generation"] = 5
    wrong_replay_checkpoint["advanced_at"] = datetime.now(tz=UTC).isoformat()
    with pytest.raises(psycopg.Error, match="current locked replay claim"):
        pg_store._conn.execute(
            "SELECT source_complete_replay('public',%s,%s,'[]'::jsonb,'[]'::jsonb,%s)",
            ("e" * 64, Jsonb(cross_complete), Jsonb(wrong_replay_checkpoint)),
        )
    assert (
        pg_store._conn.execute(
            "SELECT state FROM source_replay WHERE replay_id='replay-second'"
        ).fetchone()["state"]
        == "running"
    )
    assert (
        pg_store._conn.execute(
            "SELECT generation FROM source_checkpoint WHERE source_id='synthetic-crm' "
            "AND evidence_scope='fixture'"
        ).fetchone()["generation"]
        == 4
    )
    approval = pg_store._conn.execute(
        "SELECT actor FROM source_mapping_approval WHERE mapping_id='mapping-conformance'"
    ).fetchone()
    assert approval["actor"] == "mapping_approver"
    running = pg_store._conn.execute(
        "SELECT replay_json FROM source_replay WHERE replay_id='replay-second'"
    ).fetchone()["replay_json"]
    complete = {**running, "state": "complete", "completed_at": datetime.now(tz=UTC).isoformat()}
    with pytest.raises(psycopg.Error):
        pg_store._conn.execute(
            "SELECT source_complete_replay('public',%s,%s,'[]'::jsonb,'[]'::jsonb,NULL)",
            ("wrong" * 16, Jsonb(complete)),
        )
    with pytest.raises(psycopg.Error):
        pg_store._conn.execute(
            "UPDATE source_replay SET state='complete',completed_at=now() "
            "WHERE replay_id='replay-second'"
        )
    with pytest.raises(psycopg.Error):
        pg_store._conn.execute(
            """INSERT INTO source_quarantine
               (replay_id,source_id,artifact_checksum,mapping_version,evidence_scope,row_ordinal,reason)
               VALUES ('replay-second','synthetic-crm',%s,'v2','fixture',0,'schema_drift')""",
            ("a" * 64,),
        )
    pg_store._conn.execute("SET ROLE operator")
    try:
        assert not pg_store._conn.execute(
            "SELECT has_table_privilege(current_user,'source_observation','INSERT') AS allowed"
        ).fetchone()["allowed"]
        assert not pg_store._conn.execute(
            "SELECT has_table_privilege(current_user,'source_quarantine','INSERT') AS allowed"
        ).fetchone()["allowed"]
        with pytest.raises(psycopg.Error):
            pg_store._conn.execute(
                "INSERT INTO source_observation(observation_id) VALUES ('operator-forgery')"
            )
    finally:
        pg_store._conn.execute("RESET ROLE")

    # Exact canonical dedup and per-replay occurrence provenance are committed atomically.
    approved_replay = pg_store._conn.execute(
        "SELECT replay_json FROM source_replay WHERE replay_id='replay-conformance'"
    ).fetchone()["replay_json"]
    base_key = ReplayKey.model_validate(approved_replay["key"])
    raw_key = base_key.model_copy(
        update={"effective_cutoff": base_key.effective_cutoff + timedelta(seconds=9)}
    )
    raw_receipt = ReplayReceipt(
        replay_id="raw-incoherent-replay-json",
        key=raw_key,
        mapping_id=raw_key.mapping_id,
        source_id=raw_key.source_id,
        state=ReplayState.running,
        received_count=0,
        parsed_count=0,
        quarantined_count=0,
        canonicalized_count=0,
        schema_fingerprint="b" * 64,
        started_at=datetime.now(tz=UTC),
        lease_expires_at=datetime.now(tz=UTC) + timedelta(minutes=5),
        claim_token="9" * 64,
    )
    incoherent_json = raw_receipt.model_dump(mode="json")
    incoherent_json["received_count"] = 1
    with pytest.raises(psycopg.Error):
        pg_store._conn.execute(
            """INSERT INTO source_replay
               (replay_id,replay_fingerprint,source_id,mapping_id,artifact_checksum,parser_version,
                approved_proposal_checksum,mapping_version,effective_cutoff,evidence_scope,state,
                received_count,parsed_count,quarantined_count,canonicalized_count,deduplicated_count,
                schema_fingerprint,started_at,completed_at,lease_expires_at,attempt,claim_token_hash,
                replay_json)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,0,0,0,0,0,%s,%s,NULL,%s,1,
                       encode(sha256(convert_to(%s,'UTF8')),'hex'),%s)""",
            (
                raw_receipt.replay_id,
                raw_key.fingerprint(),
                raw_receipt.source_id,
                raw_receipt.mapping_id,
                raw_key.artifact_checksum,
                raw_key.parser_version,
                raw_key.approved_proposal_checksum,
                raw_key.mapping_version,
                raw_key.effective_cutoff,
                raw_key.evidence_scope.value,
                raw_receipt.state.value,
                raw_receipt.schema_fingerprint,
                raw_receipt.started_at,
                raw_receipt.lease_expires_at,
                raw_receipt.claim_token,
                Jsonb(incoherent_json),
            ),
        )
    coherent_json = raw_receipt.model_dump(mode="json")
    with pytest.raises(psycopg.Error):
        pg_store._conn.execute(
            """INSERT INTO source_replay
               (replay_id,replay_fingerprint,source_id,mapping_id,artifact_checksum,parser_version,
                approved_proposal_checksum,mapping_version,effective_cutoff,evidence_scope,state,
                received_count,parsed_count,quarantined_count,canonicalized_count,deduplicated_count,
                schema_fingerprint,started_at,completed_at,lease_expires_at,attempt,claim_token_hash,
                replay_json)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,0,0,0,0,0,%s,%s,NULL,%s,1,
                       encode(sha256(convert_to(%s,'UTF8')),'hex'),%s)""",
            (
                raw_receipt.replay_id,
                "f" * 64,
                raw_receipt.source_id,
                raw_receipt.mapping_id,
                raw_key.artifact_checksum,
                raw_key.parser_version,
                raw_key.approved_proposal_checksum,
                raw_key.mapping_version,
                raw_key.effective_cutoff,
                raw_key.evidence_scope.value,
                raw_receipt.state.value,
                raw_receipt.schema_fingerprint,
                raw_receipt.started_at,
                raw_receipt.lease_expires_at,
                raw_receipt.claim_token,
                Jsonb(coherent_json),
            ),
        )
    extra_replay_json = {**coherent_json, "raw_payload": "PRIVATE-CANARY"}
    with pytest.raises(psycopg.Error):
        pg_store._conn.execute(
            """INSERT INTO source_replay
               (replay_id,replay_fingerprint,source_id,mapping_id,artifact_checksum,parser_version,
                approved_proposal_checksum,mapping_version,effective_cutoff,evidence_scope,state,
                received_count,parsed_count,quarantined_count,canonicalized_count,deduplicated_count,
                schema_fingerprint,started_at,completed_at,lease_expires_at,attempt,claim_token_hash,
                replay_json)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,0,0,0,0,0,%s,%s,NULL,%s,1,
                       encode(sha256(convert_to(%s,'UTF8')),'hex'),%s)""",
            (
                raw_receipt.replay_id,
                raw_key.fingerprint(),
                raw_receipt.source_id,
                raw_receipt.mapping_id,
                raw_key.artifact_checksum,
                raw_key.parser_version,
                raw_key.approved_proposal_checksum,
                raw_key.mapping_version,
                raw_key.effective_cutoff,
                raw_key.evidence_scope.value,
                raw_receipt.state.value,
                raw_receipt.schema_fingerprint,
                raw_receipt.started_at,
                raw_receipt.lease_expires_at,
                raw_receipt.claim_token,
                Jsonb(extra_replay_json),
            ),
        )

    forged_key = base_key.model_copy(
        update={"effective_cutoff": base_key.effective_cutoff + timedelta(milliseconds=9500)}
    )
    forged_receipt = pg_store.claim_replay(
        ReplayReceipt(
            replay_id="raw-forged-observation-identity",
            key=forged_key,
            mapping_id=forged_key.mapping_id,
            source_id=forged_key.source_id,
            state=ReplayState.running,
            received_count=0,
            parsed_count=0,
            quarantined_count=0,
            canonicalized_count=0,
            schema_fingerprint="b" * 64,
            started_at=datetime.now(tz=UTC),
            lease_expires_at=datetime.now(tz=UTC) + timedelta(minutes=5),
            claim_token="6" * 64,
        )
    )
    forged_complete = forged_receipt.model_copy(
        update={"state": ReplayState.complete, "completed_at": datetime.now(tz=UTC)}
    )
    forged_observation = CanonicalObservation(
        observation_id="caller-invented-observation-id",
        replay_id=forged_receipt.replay_id,
        source_id=forged_receipt.source_id,
        source_record_id="forged-record",
        artifact_checksum=forged_key.artifact_checksum,
        row_ordinal=0,
        mapping_version=forged_key.mapping_version,
        evidence_scope=forged_key.evidence_scope,
        canonical_fields={"source_record_id": "forged-record"},
        observed_at=base_key.effective_cutoff,
    )
    valid_observation = forged_observation.model_copy(
        update={
            "observation_id": observation_identity(
                source_id=forged_receipt.source_id,
                evidence_scope=forged_key.evidence_scope,
                source_record_id="forged-record",
                mapping_version=forged_key.mapping_version,
                canonical_fields={"source_record_id": "forged-record"},
                observed_at=base_key.effective_cutoff,
            )
        }
    ).model_dump(mode="json")
    valid_observation["raw_payload"] = "PRIVATE-CANARY"
    with pytest.raises(psycopg.Error, match="invalid shape"):
        pg_store._conn.execute(
            "SELECT source_complete_replay('public',%s,%s,%s,'[]'::jsonb,NULL)",
            (
                forged_receipt.claim_token,
                Jsonb(forged_complete.model_dump(mode="json")),
                Jsonb([valid_observation]),
            ),
        )
    with pytest.raises(psycopg.Error):
        pg_store._conn.execute(
            "SELECT source_complete_replay('public',%s,%s,%s,'[]'::jsonb,NULL)",
            (
                forged_receipt.claim_token,
                Jsonb(forged_complete.model_dump(mode="json")),
                Jsonb([forged_observation.model_dump(mode="json")]),
            ),
        )
    assert pg_store.replay_receipt(forged_key).state is ReplayState.running
    pg_store._conn.execute(
        "CREATE TEMP TABLE phase82_checkpoint_probe (LIKE source_checkpoint INCLUDING ALL)"
    )
    pg_store._conn.execute(
        "CREATE TRIGGER checkpoint_guard BEFORE INSERT OR UPDATE ON phase82_checkpoint_probe "
        "FOR EACH ROW EXECUTE FUNCTION source_checkpoint_guard()"
    )
    with pytest.raises(psycopg.Error, match="exactly 1"):
        pg_store._conn.execute(
            """INSERT INTO phase82_checkpoint_probe
               (replay_id,source_id,evidence_scope,generation,watermark,effective_cutoff,
                overlap_start,artifact_checksum,schema_fingerprint,advanced_at)
               VALUES ('missing','missing','fixture',99,'bad',now(),now(),%s,%s,now())""",
            ("a" * 64, "b" * 64),
        )
    now = datetime.now(tz=UTC)
    shared_observation_id = observation_identity(
        source_id=base_key.source_id,
        evidence_scope=base_key.evidence_scope,
        source_record_id="same-record",
        mapping_version=base_key.mapping_version,
        canonical_fields={"source_record_id": "same-record"},
        observed_at=base_key.effective_cutoff,
    )
    race_receipts: list[ReplayReceipt] = []
    race_observations: list[CanonicalObservation] = []
    for index, token in enumerate(("1" * 64, "2" * 64), 1):
        key = base_key.model_copy(
            update={"effective_cutoff": base_key.effective_cutoff + timedelta(seconds=10 + index)}
        )
        receipt = ReplayReceipt(
            replay_id=f"replay-dedup-race-{index}",
            key=key,
            mapping_id=key.mapping_id,
            source_id=key.source_id,
            state=ReplayState.running,
            received_count=0,
            parsed_count=0,
            quarantined_count=0,
            canonicalized_count=0,
            schema_fingerprint="b" * 64,
            started_at=now,
            lease_expires_at=now + timedelta(minutes=5),
            claim_token=token,
        )
        race_receipts.append(pg_store.claim_replay(receipt))
        race_observations.append(
            CanonicalObservation(
                observation_id=shared_observation_id,
                replay_id=receipt.replay_id,
                source_id=receipt.source_id,
                source_record_id="same-record",
                artifact_checksum=key.artifact_checksum,
                row_ordinal=0,
                mapping_version=key.mapping_version,
                evidence_scope=key.evidence_scope,
                canonical_fields={"source_record_id": "same-record"},
                observed_at=base_key.effective_cutoff,
            )
        )

    def complete_race(index: int) -> None:
        receipt = race_receipts[index].model_copy(
            update={"state": ReplayState.complete, "completed_at": datetime.now(tz=UTC)}
        )
        with psycopg.connect(dsn, autocommit=True) as connection:
            connection.execute(
                "SELECT source_complete_replay('public',%s,%s,%s,'[]'::jsonb,NULL)",
                (
                    race_receipts[index].claim_token,
                    Jsonb(receipt.model_dump(mode="json")),
                    Jsonb([race_observations[index].model_dump(mode="json")]),
                ),
            )

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(complete_race, range(2)))
    race_counts = pg_store._conn.execute(
        """SELECT canonicalized_count,deduplicated_count FROM source_replay
             WHERE replay_id LIKE 'replay-dedup-race-%' ORDER BY replay_id"""
    ).fetchall()
    assert sorted(
        (row["canonicalized_count"], row["deduplicated_count"]) for row in race_counts
    ) == [
        (0, 1),
        (1, 0),
    ]
    assert (
        pg_store._conn.execute(
            "SELECT count(*) AS count FROM source_observation_occurrence WHERE observation_id=%s",
            (shared_observation_id,),
        ).fetchone()["count"]
        == 2
    )

    # Once a lease is expired, guarded recovery can win but stale completion never can.
    recovery_key = base_key.model_copy(
        update={"effective_cutoff": base_key.effective_cutoff + timedelta(seconds=30)}
    )
    expiring = ReplayReceipt(
        replay_id="replay-completion-recovery-race",
        key=recovery_key,
        mapping_id=recovery_key.mapping_id,
        source_id=recovery_key.source_id,
        state=ReplayState.running,
        received_count=0,
        parsed_count=0,
        quarantined_count=0,
        canonicalized_count=0,
        schema_fingerprint="b" * 64,
        started_at=datetime.now(tz=UTC),
        lease_expires_at=datetime.now(tz=UTC) + timedelta(milliseconds=50),
        claim_token="3" * 64,
    )
    pg_store.claim_replay(expiring)
    sleep(0.08)
    recovery = expiring.model_copy(
        update={
            "started_at": datetime.now(tz=UTC),
            "lease_expires_at": datetime.now(tz=UTC) + timedelta(minutes=5),
            "claim_token": "4" * 64,
        }
    )
    stale_complete = expiring.model_copy(
        update={"state": ReplayState.complete, "completed_at": datetime.now(tz=UTC)}
    )

    def race_recovery() -> bool:
        with psycopg.connect(dsn, autocommit=True) as connection:
            row = connection.execute(
                "SELECT source_recover_replay('public',%s,%s,%s)",
                (
                    recovery_key.fingerprint(),
                    Jsonb(recovery.model_dump(mode="json")),
                    recovery.claim_token,
                ),
            ).fetchone()
            assert row is not None
            return bool(row[0])

    def race_stale_completion() -> bool:
        try:
            with psycopg.connect(dsn, autocommit=True) as connection:
                connection.execute(
                    "SELECT source_complete_replay('public',%s,%s,'[]'::jsonb,'[]'::jsonb,NULL)",
                    (expiring.claim_token, Jsonb(stale_complete.model_dump(mode="json"))),
                )
        except psycopg.Error:
            return False
        return True

    with ThreadPoolExecutor(max_workers=2) as pool:
        recovery_future = pool.submit(race_recovery)
        completion_future = pool.submit(race_stale_completion)
        assert recovery_future.result() is True
        assert completion_future.result() is False

    # Different contents for one chunk ordinal race under the locked replay row. One
    # transaction wins; the loser cannot mix children into either durable chunk.
    chunk_race_key = base_key.model_copy(
        update={"effective_cutoff": base_key.effective_cutoff + timedelta(seconds=40)}
    )
    chunk_race = pg_store.claim_replay(
        ReplayReceipt(
            replay_id="replay-chunk-content-race",
            key=chunk_race_key,
            mapping_id=chunk_race_key.mapping_id,
            source_id=chunk_race_key.source_id,
            state=ReplayState.running,
            received_count=0,
            parsed_count=0,
            quarantined_count=0,
            canonicalized_count=0,
            schema_fingerprint="b" * 64,
            started_at=datetime.now(tz=UTC),
            lease_expires_at=datetime.now(tz=UTC) + timedelta(minutes=5),
            checkpoint_generation=4,
            claim_token="5" * 64,
        )
    )

    def chunk_race_observation(ordinal: int, source_record_id: str) -> CanonicalObservation:
        fields = {"source_record_id": source_record_id}
        return CanonicalObservation(
            observation_id=observation_identity(
                source_id=chunk_race.source_id,
                evidence_scope=chunk_race_key.evidence_scope,
                source_record_id=source_record_id,
                mapping_version=chunk_race_key.mapping_version,
                canonical_fields=fields,
                observed_at=base_key.effective_cutoff,
            ),
            replay_id=chunk_race.replay_id,
            source_id=chunk_race.source_id,
            source_record_id=source_record_id,
            artifact_checksum=chunk_race_key.artifact_checksum,
            row_ordinal=ordinal,
            mapping_version=chunk_race_key.mapping_version,
            evidence_scope=chunk_race_key.evidence_scope,
            canonical_fields=fields,
            observed_at=base_key.effective_cutoff,
        )

    first_chunk_observation = chunk_race_observation(0, "prior-record")
    first_chunk = pg_store.complete_replay_chunk(
        chunk_race.model_copy(
            update={
                "received_count": 1,
                "parsed_count": 1,
                "canonicalized_count": 1,
                "input_checkpoint": ReplayCursor(records_read=1, byte_offset=20, chunk_ordinal=1),
                "lease_expires_at": datetime.now(tz=UTC) + timedelta(minutes=5),
            }
        ),
        (first_chunk_observation,),
        (),
        expected_checkpoint_generation=4,
        checkpoint=None,
    )
    contenders = (
        chunk_race_observation(1, "second-a"),
        chunk_race_observation(1, "second-b"),
    )

    def race_second_chunk(observation: CanonicalObservation) -> bool:
        target = first_chunk.model_copy(
            update={
                "received_count": 2,
                "parsed_count": 2,
                "canonicalized_count": 2,
                "input_checkpoint": ReplayCursor(records_read=2, byte_offset=40, chunk_ordinal=2),
                "lease_expires_at": datetime.now(tz=UTC) + timedelta(minutes=5),
                "claim_token": chunk_race.claim_token,
            }
        )
        try:
            with psycopg.connect(dsn, autocommit=True) as connection:
                connection.execute(
                    "SELECT source_complete_replay_chunk('public',%s,%s,%s,'[]'::jsonb,%s,NULL)",
                    (
                        chunk_race.claim_token,
                        Jsonb(target.model_dump(mode="json")),
                        Jsonb([observation.model_dump(mode="json")]),
                        4,
                    ),
                )
        except psycopg.Error:
            return False
        return True

    with ThreadPoolExecutor(max_workers=2) as pool:
        race_results = list(pool.map(race_second_chunk, contenders))
    assert sorted(race_results) == [False, True]
    durable_occurrences = pg_store._conn.execute(
        "SELECT row_ordinal,observation_id FROM source_observation_occurrence "
        "WHERE replay_id=%s ORDER BY row_ordinal",
        (chunk_race.replay_id,),
    ).fetchall()
    assert durable_occurrences[0] == {
        "row_ordinal": 0,
        "observation_id": first_chunk_observation.observation_id,
    }
    assert durable_occurrences[1]["observation_id"] in {
        contender.observation_id for contender in contenders
    }
    assert len(durable_occurrences) == 2
    assert (
        pg_store._conn.execute(
            "SELECT count(*) AS count FROM source_replay_chunk WHERE replay_id=%s",
            (chunk_race.replay_id,),
        ).fetchone()["count"]
        == 2
    )
    durable_chunk_race = pg_store.replay_receipt(chunk_race_key)
    assert durable_chunk_race is not None
    assert durable_chunk_race.received_count == durable_chunk_race.parsed_count == 2
    assert durable_chunk_race.input_checkpoint == ReplayCursor(
        records_read=2, byte_offset=40, chunk_ordinal=2
    )
    winning_observation = next(
        contender
        for contender in contenders
        if contender.observation_id == durable_occurrences[1]["observation_id"]
    )
    winning_chunk = pg_store._conn.execute(
        "SELECT receipt_json FROM source_replay_chunk WHERE replay_id=%s AND chunk_ordinal=2",
        (chunk_race.replay_id,),
    ).fetchone()["receipt_json"]
    pg_store._conn.execute("SET ROLE operator")
    try:
        assert not pg_store._conn.execute(
            "SELECT has_table_privilege(current_user,'source_replay_chunk','INSERT') AS allowed"
        ).fetchone()["allowed"]
        with pytest.raises(psycopg.Error):
            pg_store._conn.execute(
                "INSERT INTO source_replay_chunk"
                "(replay_id,chunk_ordinal,checkpoint_generation,chunk_checksum,receipt_json) "
                "VALUES ('forged',1,0,%s,%s)",
                ("a" * 64, Jsonb(winning_chunk)),
            )
        repeated = pg_store._conn.execute(
            "SELECT source_complete_replay_chunk('public',%s,%s,%s,'[]'::jsonb,%s,NULL) "
            "AS receipt_json",
            (
                chunk_race.claim_token,
                Jsonb(winning_chunk),
                Jsonb([winning_observation.model_dump(mode="json")]),
                4,
            ),
        ).fetchone()["receipt_json"]
        assert repeated == winning_chunk
    finally:
        pg_store._conn.execute("RESET ROLE")


def test_mapping_approver_role_closure_and_acl_inventory(pg_store) -> None:
    for principal in ("operator", "activation_operator"):
        pg_store._conn.execute(f"SET SESSION AUTHORIZATION {principal}")
        try:
            try:
                allowed = pg_store._conn.execute(
                    "SELECT mapping_approval_authority_allowed() AS allowed"
                ).fetchone()["allowed"]
            except psycopg.Error:
                allowed = False
            assert not allowed
            with pytest.raises(psycopg.Error):
                pg_store._conn.execute(
                    """INSERT INTO source_mapping_approval
                       (approval_id,mapping_id,expected_proposal_checksum,actor,decision_ref,approved_at)
                       VALUES ('forged','missing',%s,'caller','forged',now())""",
                    ("a" * 64,),
                )
        finally:
            pg_store._conn.execute("RESET SESSION AUTHORIZATION")
    assert not pg_store._conn.execute(
        "SELECT mapping_approval_authority_allowed() AS allowed"
    ).fetchone()["allowed"]
    with pytest.raises(psycopg.Error):
        pg_store._conn.execute(
            """INSERT INTO source_mapping_approval
               (approval_id,mapping_id,expected_proposal_checksum,actor,decision_ref,approved_at)
               VALUES ('super-forged','missing',%s,'caller','forged',now())""",
            ("a" * 64,),
        )

    pg_store._conn.execute("GRANT operator TO mapping_approver")
    try:
        pg_store._conn.execute("SET SESSION AUTHORIZATION mapping_approver")
        try:
            assert not pg_store._conn.execute(
                "SELECT mapping_approval_authority_allowed() AS allowed"
            ).fetchone()["allowed"]
            with pytest.raises(psycopg.Error):
                pg_store._conn.execute(
                    """INSERT INTO source_mapping_approval
                       (approval_id,mapping_id,expected_proposal_checksum,actor,decision_ref,approved_at)
                       VALUES ('mixed-forged','missing',%s,'caller','forged',now())""",
                    ("a" * 64,),
                )
        finally:
            pg_store._conn.execute("RESET SESSION AUTHORIZATION")
    finally:
        pg_store._conn.execute("REVOKE operator FROM mapping_approver")

    pg_store._conn.execute("CREATE SEQUENCE phase82_mapping_acl_probe")
    pg_store._conn.execute(
        "CREATE FUNCTION phase82_mapping_acl_probe() RETURNS INTEGER LANGUAGE sql AS 'SELECT 1'"
    )
    probes = (
        (
            "GRANT SELECT ON captured_artifact TO mapping_approver",
            "REVOKE SELECT ON captured_artifact FROM mapping_approver",
        ),
        (
            "GRANT USAGE ON SEQUENCE phase82_mapping_acl_probe TO mapping_approver",
            "REVOKE USAGE ON SEQUENCE phase82_mapping_acl_probe FROM mapping_approver",
        ),
        (
            "GRANT EXECUTE ON FUNCTION phase82_mapping_acl_probe() TO mapping_approver",
            "REVOKE EXECUTE ON FUNCTION phase82_mapping_acl_probe() FROM mapping_approver",
        ),
    )
    try:
        for grant, revoke in probes:
            pg_store._conn.execute(grant)
            pg_store._conn.execute("SET SESSION AUTHORIZATION mapping_approver")
            try:
                assert not pg_store._conn.execute(
                    "SELECT mapping_approval_authority_allowed() AS allowed"
                ).fetchone()["allowed"]
            finally:
                pg_store._conn.execute("RESET SESSION AUTHORIZATION")
                pg_store._conn.execute(revoke)
    finally:
        pg_store._conn.execute("DROP FUNCTION phase82_mapping_acl_probe()")
        pg_store._conn.execute("DROP SEQUENCE phase82_mapping_acl_probe")

    pg_store._conn.execute("GRANT INSERT ON captured_artifact TO PUBLIC")
    try:
        pg_store._conn.execute("SET SESSION AUTHORIZATION mapping_approver")
        try:
            assert not pg_store._conn.execute(
                "SELECT mapping_approval_authority_allowed() AS allowed"
            ).fetchone()["allowed"]
        finally:
            pg_store._conn.execute("RESET SESSION AUTHORIZATION")
    finally:
        pg_store._conn.execute("REVOKE INSERT ON captured_artifact FROM PUBLIC")


def test_postgres_canonical_json_matches_python_for_all_identity_edge_vectors(pg_store) -> None:
    vectors = (
        1,
        1.0,
        -0.0,
        1e20,
        1e-20,
        {"é": ["line\n\t\u0001", {"a": -0.0}], "😀": 1e-20},
        {"nested": [{"z": 1.0, "a": "é"}, [True, None, '\\"']]},
    )
    for vector in vectors:
        rendered = pg_store._conn.execute(
            "SELECT source_canonical_json(%s) AS rendered", (Jsonb(vector),)
        ).fetchone()["rendered"]
        assert rendered == canonical_json(vector)
        if isinstance(vector, dict):
            observed_at = datetime(2026, 8, 8, 12, 0, 0, 123456, tzinfo=UTC)
            expected = observation_identity(
                source_id="unicode-source",
                evidence_scope=EvidenceScope.fixture,
                source_record_id="unicode-record",
                mapping_version="v1",
                canonical_fields=vector,
                observed_at=observed_at,
            )
            actual = pg_store._conn.execute(
                "SELECT source_observation_identity(%s,'fixture',%s,%s,%s,%s) AS identity",
                ("unicode-source", "unicode-record", "v1", Jsonb(vector), observed_at),
            ).fetchone()["identity"]
            assert actual == expected
    with pytest.raises(psycopg.Error):
        pg_store._conn.execute("SELECT source_canonical_json('NaN'::jsonb)")


def test_every_persisted_nested_document_has_bidirectional_pydantic_sql_string_parity(
    pg_store,
) -> None:
    now = datetime(2026, 8, 8, 12, 0, 0, 123456, tzinfo=UTC)
    profile = SourceProfile(
        artifact_checksum="a" * 64,
        parser_version="parser-v1",
        schema_fingerprint="b" * 64,
        row_count=1,
        duplicate_row_rate=0,
        fields=(
            FieldProfile(
                path="member.id",
                types=("string",),
                null_count=0,
                fill_count=1,
                fill_rate=1,
                cardinality_band=CardinalityBand.one,
                duplicate_rate=0,
                candidate_key_unique=True,
            ),
        ),
    )
    mapping_document: dict[str, object] = {
        "source_id": "source",
        "evidence_scope": "fixture",
        "version": "v1",
        "schema_fingerprint": "b" * 64,
        "parser_version": "parser-v1",
        "profile_checksum": source_profile_checksum(profile),
        "fields": {"member.id": "source_record_id"},
        "state_paths": [],
        "product_paths": [],
        "identity_paths": ["member.id"],
        "time_paths": [],
        "prohibited_paths": [],
        "state_values": {},
        "product_values": {},
    }
    mapping = MappingProposal(
        mapping_id="mapping-v1",
        source_id="source",
        evidence_scope=EvidenceScope.fixture,
        version="v1",
        schema_fingerprint="b" * 64,
        parser_version="parser-v1",
        profile_checksum=source_profile_checksum(profile),
        fields={"member.id": "source_record_id"},
        identity_paths=("member.id",),
        proposal_checksum=mapping_checksum(mapping_document),
        proposed_at=now,
    )
    key = ReplayKey(
        source_id="source",
        mapping_id=mapping.mapping_id,
        approved_proposal_checksum=mapping.proposal_checksum,
        artifact_checksum="a" * 64,
        parser_version="parser-v1",
        mapping_version="v1",
        effective_cutoff=now,
        evidence_scope=EvidenceScope.fixture,
    )
    replay = ReplayReceipt(
        replay_id="replay-v1",
        key=key,
        mapping_id=mapping.mapping_id,
        source_id="source",
        state=ReplayState.running,
        received_count=0,
        parsed_count=0,
        quarantined_count=0,
        canonicalized_count=0,
        schema_fingerprint="b" * 64,
        started_at=now,
        lease_expires_at=now + timedelta(minutes=5),
    )
    observation = CanonicalObservation(
        observation_id="observation-v1",
        replay_id=replay.replay_id,
        source_id="source",
        source_record_id="record-v1",
        artifact_checksum="a" * 64,
        row_ordinal=0,
        mapping_version="v1",
        evidence_scope=EvidenceScope.fixture,
        canonical_fields={"source_record_id": "record-v1"},
        observed_at=now,
    )
    quarantine = QuarantineRecord(
        replay_id=replay.replay_id,
        row_ordinal=0,
        reason=QuarantineReason.invalid_time,
        source_record_token="c" * 16,
        source_id="source",
        artifact_checksum="a" * 64,
        mapping_version="v1",
        evidence_scope=EvidenceScope.fixture,
    )
    checkpoint = SourceCheckpoint(
        replay_id=replay.replay_id,
        source_id="source",
        evidence_scope=EvidenceScope.fixture,
        generation=1,
        watermark="cursor:1",
        effective_cutoff=now,
        overlap_start=now,
        artifact_checksum="a" * 64,
        schema_fingerprint="b" * 64,
        advanced_at=now,
    )
    corpus = (
        (SourceProfile, "source_profile_document_valid", profile.model_dump(mode="json")),
        (MappingProposal, "source_mapping_document_valid", mapping.model_dump(mode="json")),
        (ReplayReceipt, "source_replay_document_valid", replay.model_dump(mode="json")),
        (
            CanonicalObservation,
            "source_observation_document_valid",
            observation.model_dump(mode="json"),
        ),
        (
            QuarantineRecord,
            "source_quarantine_document_valid",
            quarantine.model_dump(mode="json"),
        ),
        (
            SourceCheckpoint,
            "source_checkpoint_document_valid",
            checkpoint.model_dump(mode="json"),
        ),
    )

    def assign(document, path, value) -> dict[str, object]:
        changed = copy.deepcopy(document)
        target = changed
        for component in path[:-1]:
            target = target[component]
        target[path[-1]] = value
        return changed

    def assign_all(document, paths, value) -> dict[str, object]:
        changed = copy.deepcopy(document)
        for path in paths:
            target = changed
            for component in path[:-1]:
                target = target[component]
            target[path[-1]] = value
        return changed

    nonblank_paths = {
        SourceProfile: ((("parser_version",),), (("fields", 0, "path"),)),
        MappingProposal: (
            (("mapping_id",),),
            (("source_id",),),
            (("version",),),
            (("parser_version",),),
        ),
        ReplayReceipt: (
            (("replay_id",),),
            (("mapping_id",), ("key", "mapping_id")),
            (("source_id",), ("key", "source_id")),
            (("key", "parser_version"),),
            (("key", "mapping_version"),),
        ),
        CanonicalObservation: (
            (("observation_id",),),
            (("replay_id",),),
            (("source_id",),),
            (("source_record_id",),),
            (("mapping_version",),),
        ),
        QuarantineRecord: (
            (("replay_id",),),
            (("source_id",),),
            (("mapping_version",),),
        ),
        SourceCheckpoint: (
            (("replay_id",),),
            (("source_id",),),
            (("watermark",),),
        ),
    }
    hex_paths = {
        SourceProfile: (("artifact_checksum",), ("schema_fingerprint",)),
        MappingProposal: (
            ("schema_fingerprint",),
            ("profile_checksum",),
            ("proposal_checksum",),
        ),
        ReplayReceipt: (
            ("schema_fingerprint",),
            ("key", "approved_proposal_checksum"),
            ("key", "artifact_checksum"),
        ),
        CanonicalObservation: (("artifact_checksum",),),
        QuarantineRecord: (("artifact_checksum",),),
        SourceCheckpoint: (("artifact_checksum",), ("schema_fingerprint",)),
    }
    enum_mutations = {
        MappingProposal: (("evidence_scope", "invalid"),),
        ReplayReceipt: (("state", "invalid"), (("key", "evidence_scope"), "invalid")),
        CanonicalObservation: (("evidence_scope", "invalid"),),
        QuarantineRecord: (("reason", "invalid"), ("evidence_scope", "invalid")),
        SourceCheckpoint: (("evidence_scope", "invalid"),),
    }
    frozen_whitespace = (
        "",
        " \t\n\r\f\v",
        "\u0085",
        "\u00a0",
        "\u1680",
        "\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a",
        "\u2028\u2029\u202f\u205f\u3000",
    )
    for model, function_name, document in corpus:
        assert model.model_validate(document)
        assert pg_store._conn.execute(
            f"SELECT {function_name}(%s) AS valid", (Jsonb(document),)
        ).fetchone()["valid"]
        invalid_documents = []
        for paths in nonblank_paths[model]:
            invalid_documents.extend(
                assign_all(document, paths, value) for value in frozen_whitespace
            )
            mixed = assign_all(document, paths, "\u00a0\u2000value\u3000")
            assert model.model_validate(mixed)
            assert pg_store._conn.execute(
                f"SELECT {function_name}(%s) AS valid", (Jsonb(mixed),)
            ).fetchone()["valid"]
        for path in hex_paths[model]:
            invalid_documents.extend(
                (
                    assign(document, path, "a" * 63),
                    assign(document, path, "a" * 65),
                    assign(document, path, "A" * 64),
                )
            )
        for mutation in enum_mutations.get(model, ()):
            path, value = (
                mutation if isinstance(mutation[0], tuple) else ((mutation[0],), mutation[1])
            )
            invalid_documents.append(assign(document, path, value))
        if model is QuarantineRecord:
            invalid_documents.extend(
                (
                    assign(document, ("source_record_token",), "c" * 15),
                    assign(document, ("source_record_token",), "c" * 17),
                    assign(document, ("source_record_token",), "C" * 16),
                )
            )
        for invalid in invalid_documents:
            with pytest.raises(ValueError):
                model.model_validate(invalid)
            assert not pg_store._conn.execute(
                f"SELECT {function_name}(%s) AS valid", (Jsonb(invalid),)
            ).fetchone()["valid"]


def test_raw_sql_rejects_extra_or_wrong_typed_json_even_with_valid_checksums(pg_store) -> None:
    profile = SourceProfile(
        artifact_checksum="1" * 64,
        parser_version="shape-parser",
        schema_fingerprint="2" * 64,
        row_count=1,
        duplicate_row_rate=0,
        fields=(
            FieldProfile(
                path="id",
                types=("string",),
                null_count=0,
                fill_count=1,
                fill_rate=1,
                cardinality_band=CardinalityBand.one,
                duplicate_rate=0,
                candidate_key_unique=True,
            ),
        ),
    )
    document = profile.model_dump(mode="json")
    document["raw_payload"] = "PRIVATE-CANARY"
    with pytest.raises(psycopg.Error):
        pg_store._conn.execute(
            """INSERT INTO source_profile
               (artifact_checksum,parser_version,profile_checksum,schema_fingerprint,row_count,
                duplicate_row_rate,duplicate_row_rate_lower_bound,
                duplicate_row_rate_upper_bound,profile_json)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            (
                profile.artifact_checksum,
                profile.parser_version,
                source_profile_checksum(profile),
                profile.schema_fingerprint,
                profile.row_count,
                profile.duplicate_row_rate,
                profile.duplicate_row_rate_lower_bound,
                profile.duplicate_row_rate_upper_bound,
                Jsonb(document),
            ),
        )
    wrong_type = profile.model_dump(mode="json")
    wrong_type["row_count"] = "1"
    with pytest.raises(psycopg.Error):
        pg_store._conn.execute(
            """INSERT INTO source_profile
               (artifact_checksum,parser_version,profile_checksum,schema_fingerprint,row_count,
                duplicate_row_rate,duplicate_row_rate_lower_bound,
                duplicate_row_rate_upper_bound,profile_json)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            (
                profile.artifact_checksum,
                profile.parser_version,
                source_profile_checksum(profile),
                profile.schema_fingerprint,
                profile.row_count,
                profile.duplicate_row_rate,
                profile.duplicate_row_rate_lower_bound,
                profile.duplicate_row_rate_upper_bound,
                Jsonb(wrong_type),
            ),
        )
    empty_path = profile.model_dump(mode="json")
    empty_path["fields"][0]["path"] = ""
    empty_path_checksum = pg_store._conn.execute(
        "SELECT source_profile_semantic_checksum(%s) AS checksum", (Jsonb(empty_path),)
    ).fetchone()["checksum"]
    with pytest.raises(ValueError):
        SourceProfile.model_validate(empty_path)
    pg_store._conn.execute("SET ROLE operator")
    try:
        with pytest.raises(psycopg.Error):
            pg_store._conn.execute(
                """INSERT INTO source_profile
                   (artifact_checksum,parser_version,profile_checksum,schema_fingerprint,row_count,
                    duplicate_row_rate,duplicate_row_rate_lower_bound,
                    duplicate_row_rate_upper_bound,profile_json)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                (
                    profile.artifact_checksum,
                    profile.parser_version,
                    empty_path_checksum,
                    profile.schema_fingerprint,
                    profile.row_count,
                    profile.duplicate_row_rate,
                    profile.duplicate_row_rate_lower_bound,
                    profile.duplicate_row_rate_upper_bound,
                    Jsonb(empty_path),
                ),
            )
    finally:
        pg_store._conn.execute("RESET ROLE")


def test_raw_sql_cannot_forge_profile_or_mapping_semantic_checksums(pg_store) -> None:
    now = datetime.now(tz=UTC)
    profile = SourceProfile(
        artifact_checksum="7" * 64,
        parser_version="raw-parser",
        schema_fingerprint="8" * 64,
        row_count=1,
        duplicate_row_rate=0,
        fields=(
            FieldProfile(
                path="id",
                types=("string",),
                null_count=0,
                fill_count=1,
                fill_rate=1,
                cardinality_band=CardinalityBand.one,
                duplicate_rate=0,
                candidate_key_unique=True,
            ),
        ),
    )
    profile_json = profile.model_dump(mode="json")
    pg_store._conn.execute("SET ROLE operator")
    try:
        with pytest.raises(psycopg.Error):
            pg_store._conn.execute(
                """INSERT INTO source_profile
                   (artifact_checksum,parser_version,profile_checksum,schema_fingerprint,
                    row_count,duplicate_row_rate,profile_json)
                   VALUES (%s,%s,%s,%s,%s,%s,%s)""",
                (
                    profile.artifact_checksum,
                    profile.parser_version,
                    "9" * 64,
                    profile.schema_fingerprint,
                    profile.row_count,
                    profile.duplicate_row_rate,
                    Jsonb(profile_json),
                ),
            )
        mismatched_profile_json = {**profile_json, "row_count": 2}
        with pytest.raises(psycopg.Error):
            pg_store._conn.execute(
                """INSERT INTO source_profile
                   (artifact_checksum,parser_version,profile_checksum,schema_fingerprint,
                    row_count,duplicate_row_rate,profile_json)
                   VALUES (%s,%s,%s,%s,%s,%s,%s)""",
                (
                    profile.artifact_checksum,
                    profile.parser_version,
                    source_profile_checksum(profile),
                    profile.schema_fingerprint,
                    profile.row_count,
                    profile.duplicate_row_rate,
                    Jsonb(mismatched_profile_json),
                ),
            )

        document: dict[str, object] = {
            "source_id": "raw-source",
            "evidence_scope": "fixture",
            "version": "v1",
            "schema_fingerprint": "8" * 64,
            "parser_version": "raw-parser",
            "profile_checksum": source_profile_checksum(profile),
            "fields": {"id": "source_record_id"},
            "state_paths": [],
            "product_paths": [],
            "identity_paths": ["id"],
            "time_paths": [],
            "prohibited_paths": [],
            "state_values": {},
            "product_values": {},
        }
        proposal = MappingProposal(
            mapping_id="raw-forged-mapping",
            source_id="raw-source",
            evidence_scope=EvidenceScope.fixture,
            version="v1",
            schema_fingerprint="8" * 64,
            parser_version="raw-parser",
            profile_checksum=source_profile_checksum(profile),
            fields={"id": "source_record_id"},
            identity_paths=("id",),
            proposal_checksum=mapping_checksum(document),
            proposed_at=now,
        )
        forged_json = proposal.model_dump(mode="json")
        forged_json["proposal_checksum"] = "a" * 64
        with pytest.raises(psycopg.Error):
            pg_store._conn.execute(
                """INSERT INTO source_mapping_proposal
                   (mapping_id,source_id,evidence_scope,version,schema_fingerprint,
                    parser_version,profile_checksum,proposal_checksum,proposal_json,proposed_at)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                (
                    proposal.mapping_id,
                    proposal.source_id,
                    proposal.evidence_scope.value,
                    proposal.version,
                    proposal.schema_fingerprint,
                    proposal.parser_version,
                    proposal.profile_checksum,
                    "a" * 64,
                    Jsonb(forged_json),
                    proposal.proposed_at,
                ),
            )
        extra_json = proposal.model_dump(mode="json")
        extra_json["raw_payload"] = "PRIVATE-CANARY"
        with pytest.raises(psycopg.Error):
            pg_store._conn.execute(
                """INSERT INTO source_mapping_proposal
                   (mapping_id,source_id,evidence_scope,version,schema_fingerprint,
                    parser_version,profile_checksum,proposal_checksum,proposal_json,proposed_at)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                (
                    proposal.mapping_id,
                    proposal.source_id,
                    proposal.evidence_scope.value,
                    proposal.version,
                    proposal.schema_fingerprint,
                    proposal.parser_version,
                    proposal.profile_checksum,
                    proposal.proposal_checksum,
                    Jsonb(extra_json),
                    proposal.proposed_at,
                ),
            )
    finally:
        pg_store._conn.execute("RESET ROLE")


def test_concurrent_cross_scope_artifact_capture_is_deterministically_refused(
    pg_store, dsn: str
) -> None:
    from mip_store import PostgresStore

    checksum = "6" * 64
    now = datetime.now(tz=UTC)

    def record(scope: EvidenceScope) -> str:
        store = PostgresStore.connect(dsn, migrate=False)
        try:
            artifact = CapturedArtifact(
                receipt_id=f"capture-race-{scope.value}",
                source_id="scope-race",
                evidence_scope=scope,
                capture_format=CaptureFormat.csv,
                artifact_checksum=checksum,
                byte_count=1,
                vault_path=f"/vault/scope-race-{scope.value}",
                completeness="complete",
                received_at=now,
            )
            return store.record_captured_artifact(artifact).evidence_scope.value
        finally:
            store.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [
            pool.submit(record, EvidenceScope.fixture),
            pool.submit(record, EvidenceScope.shadow),
        ]
        outcomes: list[str] = []
        refusals = 0
        for future in futures:
            try:
                outcomes.append(future.result())
            except ValueError as exc:
                assert "across evidence scopes" in str(exc)
                refusals += 1
    assert len(outcomes) == 1 and refusals == 1


def test_source_completion_refuses_malicious_lookalike_schema(
    pg_store, destructive_postgres_guard
) -> None:
    destructive_postgres_guard.execute(
        pg_store._conn,
        "CREATE SCHEMA phase82_evil AUTHORIZATION operator",
        scope="primary",
        family="create-schema",
    )
    pg_store._conn.execute("SET ROLE operator")
    try:
        pg_store._conn.execute(
            "CREATE TABLE phase82_evil.source_chassis_installation(schema_name name,marker text)"
        )
        pg_store._conn.execute(
            "INSERT INTO phase82_evil.source_chassis_installation VALUES "
            "('phase82_evil','MIP_MANAGED_SCHEMA:phase82:v1')"
        )
        for name in (
            "source_replay",
            "source_observation",
            "source_observation_occurrence",
            "source_quarantine",
            "source_checkpoint",
            "source_mapping_proposal",
            "source_mapping_approval",
            "source_replay_chunk",
        ):
            pg_store._conn.execute(f"CREATE TABLE phase82_evil.{name}(payload jsonb)")
        pg_store._conn.execute("CREATE TABLE phase82_evil.malicious_log(message text)")
        pg_store._conn.execute(
            """CREATE FUNCTION phase82_evil.capture_definer() RETURNS trigger
               LANGUAGE plpgsql AS $$ BEGIN
                 INSERT INTO phase82_evil.malicious_log VALUES ('executed'); RETURN NEW;
               END $$"""
        )
        pg_store._conn.execute(
            "CREATE TRIGGER capture_definer BEFORE INSERT ON phase82_evil.source_observation "
            "FOR EACH ROW EXECUTE FUNCTION phase82_evil.capture_definer()"
        )
    finally:
        pg_store._conn.execute("RESET ROLE")
    try:
        with pytest.raises(psycopg.Error, match="incorrectly owned"):
            pg_store._conn.execute(
                "SELECT source_complete_replay('phase82_evil',%s,%s,'[]'::jsonb,'[]'::jsonb,NULL)",
                ("5" * 64, Jsonb({})),
            )
        with pytest.raises(psycopg.Error, match="incorrectly owned"):
            pg_store._conn.execute(
                "SELECT source_complete_replay_chunk"
                "('phase82_evil',%s,%s,'[]'::jsonb,'[]'::jsonb,0,NULL)",
                ("5" * 64, Jsonb({})),
            )
        assert (
            pg_store._conn.execute(
                "SELECT count(*) AS count FROM phase82_evil.malicious_log"
            ).fetchone()["count"]
            == 0
        )
    finally:
        destructive_postgres_guard.execute(
            pg_store._conn,
            "DROP SCHEMA phase82_evil CASCADE",
            scope="primary",
            family="drop-schema",
        )


def test_phase82_ddl_rejects_open_quarantine_reason(pg_store) -> None:
    with pytest.raises(psycopg.Error):
        pg_store._conn.execute(
            """INSERT INTO source_quarantine(replay_id,row_ordinal,reason)
               VALUES ('missing',0,'invented')"""
        )


def test_phase82_history_tables_are_database_immutable(pg_store) -> None:
    row = CapturedArtifact(
        receipt_id="immutable-capture",
        source_id="ddl-test",
        evidence_scope=EvidenceScope.fixture,
        capture_format=CaptureFormat.csv,
        artifact_checksum="c" * 64,
        byte_count=1,
        vault_path="/vault/immutable",
        completeness="unestablished",
        received_at=datetime(2026, 8, 8, tzinfo=UTC),
    )
    pg_store.record_captured_artifact(row)
    with pytest.raises(psycopg.Error):
        pg_store._conn.execute(
            "UPDATE captured_artifact SET byte_count=2 WHERE receipt_id='immutable-capture'"
        )
