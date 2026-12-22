"""Shared memory/PostgreSQL behavioral checks for Phase 8.2 persistence."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from time import sleep
from typing import Callable

from mip_contracts.source_chassis import (
    CanonicalObservation,
    CapturedArtifact,
    CaptureFormat,
    CardinalityBand,
    EvidenceScope,
    FieldProfile,
    MappingApproval,
    MappingProposal,
    QuarantineReason,
    QuarantineRecord,
    ReplayCursor,
    ReplayKey,
    ReplayReceipt,
    ReplayState,
    SourceCheckpoint,
    SourceProfile,
    mapping_checksum,
    observation_identity,
    source_profile_checksum,
)


def check_source_chassis_store(
    store: object,
    *,
    approve: Callable[[MappingApproval], MappingApproval] | None = None,
) -> None:
    def rejected(call: Callable[[], object]) -> None:
        try:
            call()
        except Exception:
            return
        raise AssertionError("invalid source chassis mutation was accepted")

    scope = EvidenceScope.fixture
    now = datetime(2026, 8, 8, 12, tzinfo=UTC)
    checksum = "a" * 64
    artifact = CapturedArtifact(
        receipt_id="capture-conformance",
        source_id="synthetic-crm",
        evidence_scope=scope,
        capture_format=CaptureFormat.csv,
        artifact_checksum=checksum,
        byte_count=8,
        vault_path="/vault/a",
        completeness="complete",
        received_at=now,
    )
    assert store.record_captured_artifact(artifact) == artifact  # type: ignore[attr-defined]
    duplicate = artifact.model_copy(update={"receipt_id": "capture-other"})
    assert store.record_captured_artifact(duplicate) == artifact  # type: ignore[attr-defined]
    try:
        store.record_captured_artifact(  # type: ignore[attr-defined]
            artifact.model_copy(
                update={"receipt_id": "cross-scope", "evidence_scope": EvidenceScope.shadow}
            )
        )
    except ValueError as exc:
        assert "across evidence scopes" in str(exc)
    else:
        raise AssertionError("same artifact was relabeled across evidence scopes")
    profile = SourceProfile(
        artifact_checksum=checksum,
        parser_version="p1",
        schema_fingerprint="b" * 64,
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
    store.record_profile(profile)  # type: ignore[attr-defined]
    document: dict[str, object] = {
        "source_id": "synthetic-crm",
        "evidence_scope": "fixture",
        "version": "v1",
        "schema_fingerprint": "b" * 64,
        "parser_version": "p1",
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
    proposal = MappingProposal.model_validate_json(
        json.dumps(
            {
                "mapping_id": "mapping-conformance",
                **document,
                "proposal_checksum": mapping_checksum(document),
                "proposed_at": now.isoformat(),
            }
        )
    )
    assert store.propose_mapping(proposal) == proposal  # type: ignore[attr-defined]
    assert store.mapping_approval(proposal.mapping_id) is None  # type: ignore[attr-defined]
    approval = MappingApproval(
        approval_id="approval-conformance",
        mapping_id=proposal.mapping_id,
        expected_proposal_checksum=proposal.proposal_checksum,
        actor="operator",
        decision_ref="decision:test",
        approved_at=now,
    )
    approve_call = approve or store.approve_mapping  # type: ignore[attr-defined]
    stored_approval = approve_call(approval)
    assert stored_approval.mapping_id == approval.mapping_id
    assert stored_approval.expected_proposal_checksum == approval.expected_proposal_checksum
    assert approve_call(approval.model_copy(update={"approval_id": "again"})) == stored_approval
    audit_for = getattr(store, "audit_for", None)
    if callable(audit_for):
        audits = audit_for("source_mapping_approval", approval.approval_id)
    else:
        audits = [
            row
            for row in store.audit  # type: ignore[attr-defined]
            if row.object_kind == "source_mapping_approval"
            and row.object_id == approval.approval_id
        ]
    assert len(audits) == 1
    assert audits[0].action == "approve_source_mapping"
    key = ReplayKey(
        source_id="synthetic-crm",
        mapping_id=proposal.mapping_id,
        approved_proposal_checksum=proposal.proposal_checksum,
        artifact_checksum=checksum,
        parser_version="p1",
        mapping_version="v1",
        effective_cutoff=now,
        evidence_scope=scope,
    )
    running = ReplayReceipt(
        replay_id="replay-conformance",
        key=key,
        mapping_id=proposal.mapping_id,
        source_id="synthetic-crm",
        state=ReplayState.running,
        received_count=0,
        parsed_count=0,
        quarantined_count=0,
        canonicalized_count=0,
        schema_fingerprint="b" * 64,
        started_at=now,
        lease_expires_at=datetime.now(tz=UTC) + timedelta(minutes=15),
        claim_token="d" * 64,
    )
    claim_mutations = (
        running.model_copy(update={"state": ReplayState.complete, "completed_at": now}),
        running.model_copy(update={"received_count": 1}),
        running.model_copy(update={"claim_token": "short"}),
        running.model_copy(update={"schema_fingerprint": "c" * 64}),
        running.model_copy(update={"source_id": "other-source"}),
        running.model_copy(update={"mapping_id": "other-mapping"}),
        running.model_copy(update={"key": key.model_copy(update={"source_id": "other-source"})}),
        running.model_copy(update={"key": key.model_copy(update={"artifact_checksum": "c" * 64})}),
        running.model_copy(
            update={"key": key.model_copy(update={"evidence_scope": EvidenceScope.shadow})}
        ),
        running.model_copy(
            update={"lease_expires_at": datetime.now(tz=UTC) - timedelta(seconds=1)}
        ),
    )
    for mutation in claim_mutations:
        rejected(lambda mutation=mutation: store.claim_replay(mutation))  # type: ignore[attr-defined]
    assert store.claim_replay(running) == running  # type: ignore[attr-defined]
    assert store.replay_receipt_by_id(running.replay_id) == running.model_copy(  # type: ignore[attr-defined]
        update={"claim_token": None}
    )
    assert store.replay_receipt_by_id("absent-replay") is None  # type: ignore[attr-defined]
    rejected(
        lambda: store.claim_replay(  # type: ignore[attr-defined]
            running.model_copy(update={"replay_id": "concurrent", "claim_token": "e" * 64})
        )
    )
    different_key_same_id = running.model_copy(
        update={
            "key": key.model_copy(update={"effective_cutoff": now + timedelta(seconds=1)}),
            "claim_token": "f" * 64,
        }
    )
    rejected(lambda: store.claim_replay(different_key_same_id))  # type: ignore[attr-defined]
    observation_fields = {"source_record_id": "one"}
    observation = CanonicalObservation(
        observation_id=observation_identity(
            source_id="synthetic-crm",
            evidence_scope=scope,
            source_record_id="one",
            mapping_version="v1",
            canonical_fields=observation_fields,
            observed_at=now,
        ),
        replay_id=running.replay_id,
        source_id="synthetic-crm",
        source_record_id="one",
        artifact_checksum=checksum,
        row_ordinal=0,
        mapping_version="v1",
        evidence_scope=scope,
        canonical_fields=observation_fields,
        observed_at=now,
    )
    completed = running.model_copy(
        update={
            "state": ReplayState.complete,
            "received_count": 1,
            "parsed_count": 1,
            "canonicalized_count": 1,
            "schema_fingerprint": "b" * 64,
            "completed_at": now,
        }
    )
    checkpoint = SourceCheckpoint(
        replay_id=running.replay_id,
        source_id="synthetic-crm",
        evidence_scope=scope,
        generation=1,
        watermark="file:1",
        effective_cutoff=now,
        overlap_start=now,
        artifact_checksum=checksum,
        schema_fingerprint="b" * 64,
        advanced_at=now,
    )
    rejected(
        lambda: store.complete_replay(  # type: ignore[attr-defined]
            running, (), (), expected_checkpoint_generation=0, checkpoint=None
        )
    )
    rejected(
        lambda: store.complete_replay(  # type: ignore[attr-defined]
            completed.model_copy(update={"claim_token": "e" * 64}),
            (observation,),
            (),
            expected_checkpoint_generation=0,
            checkpoint=checkpoint,
        )
    )
    for field, value in (
        ("replay_id", "wrong-replay"),
        ("source_id", "wrong-source"),
        ("mapping_id", "wrong-mapping"),
    ):
        rejected(
            lambda field=field, value=value: store.complete_replay(  # type: ignore[attr-defined]
                completed.model_copy(update={field: value}),
                (observation,),
                (),
                expected_checkpoint_generation=0,
                checkpoint=checkpoint,
            )
        )
    for key_change in (
        {"artifact_checksum": "c" * 64},
        {"evidence_scope": EvidenceScope.shadow},
        {"mapping_id": "wrong-mapping"},
        {"source_id": "wrong-source"},
    ):
        rejected(
            lambda key_change=key_change: store.complete_replay(  # type: ignore[attr-defined]
                completed.model_copy(update={"key": key.model_copy(update=key_change)}),
                (observation,),
                (),
                expected_checkpoint_generation=0,
                checkpoint=checkpoint,
            )
        )
    observation_mutations = (
        (observation.model_copy(update={"replay_id": "wrong-replay"}),),
        (observation.model_copy(update={"source_id": "wrong-source"}),),
        (observation.model_copy(update={"artifact_checksum": "c" * 64}),),
        (observation.model_copy(update={"evidence_scope": EvidenceScope.shadow}),),
        (observation.model_copy(update={"mapping_version": "wrong-version"}),),
        (
            observation,
            observation.model_copy(update={"observation_id": "duplicate-row-ordinal"}),
        ),
    )
    for mutation in observation_mutations:
        rejected(
            lambda mutation=mutation: store.complete_replay(  # type: ignore[attr-defined]
                completed,
                mutation,
                (),
                expected_checkpoint_generation=0,
                checkpoint=checkpoint,
            )
        )
    quarantine = QuarantineRecord(
        replay_id=running.replay_id,
        row_ordinal=0,
        reason=QuarantineReason.invalid_time,
        source_id=running.source_id,
        artifact_checksum=checksum,
        mapping_version="v1",
        evidence_scope=scope,
    )
    for mutation in (
        quarantine.model_copy(update={"replay_id": "wrong-replay"}),
        quarantine.model_copy(update={"source_id": "wrong-source"}),
        quarantine.model_copy(update={"artifact_checksum": "c" * 64}),
        quarantine.model_copy(update={"evidence_scope": EvidenceScope.shadow}),
        quarantine.model_copy(update={"mapping_version": "wrong-version"}),
    ):
        rejected(
            lambda mutation=mutation: store.complete_replay(  # type: ignore[attr-defined]
                completed.model_copy(update={"canonicalized_count": 0, "quarantined_count": 1}),
                (),
                (mutation,),
                expected_checkpoint_generation=0,
                checkpoint=None,
            )
        )
    rejected(
        lambda: store.complete_replay(  # type: ignore[attr-defined]
            completed,
            (observation,),
            (quarantine,),
            expected_checkpoint_generation=0,
            checkpoint=checkpoint,
        )
    )
    expiring = running.model_copy(
        update={
            "replay_id": "replay-expiring",
            "key": key.model_copy(update={"effective_cutoff": now + timedelta(seconds=2)}),
            "started_at": datetime.now(tz=UTC),
            "lease_expires_at": datetime.now(tz=UTC) + timedelta(milliseconds=50),
            "claim_token": "7" * 64,
        }
    )
    store.claim_replay(expiring)  # type: ignore[attr-defined]
    sleep(0.08)
    expired_completion = expiring.model_copy(
        update={"state": ReplayState.complete, "completed_at": datetime.now(tz=UTC)}
    )
    rejected(
        lambda: store.complete_replay(  # type: ignore[attr-defined]
            expired_completion, (), (), expected_checkpoint_generation=0, checkpoint=None
        )
    )
    recovery_request = expiring.model_copy(
        update={
            "started_at": datetime.now(tz=UTC),
            "lease_expires_at": datetime.now(tz=UTC) + timedelta(minutes=5),
            "claim_token": "8" * 64,
        }
    )
    recovered = store.claim_replay(recovery_request)  # type: ignore[attr-defined]
    assert recovered.replay_id == expiring.replay_id and recovered.attempt == 2
    rejected(
        lambda: store.complete_replay(  # type: ignore[attr-defined]
            recovered.model_copy(
                update={
                    "state": ReplayState.complete,
                    "completed_at": datetime.now(tz=UTC),
                    "claim_token": expiring.claim_token,
                }
            ),
            (),
            (),
            expected_checkpoint_generation=0,
            checkpoint=None,
        )
    )
    recovered_complete = recovered.model_copy(
        update={"state": ReplayState.complete, "completed_at": datetime.now(tz=UTC)}
    )
    assert (
        store.complete_replay(  # type: ignore[attr-defined]
            recovered_complete, (), (), expected_checkpoint_generation=0, checkpoint=None
        )
        == recovered_complete
    )
    checkpoint_mutations = (
        checkpoint.model_copy(update={"replay_id": "wrong-replay"}),
        checkpoint.model_copy(update={"source_id": "wrong-source"}),
        checkpoint.model_copy(update={"evidence_scope": EvidenceScope.shadow}),
        checkpoint.model_copy(update={"artifact_checksum": "c" * 64}),
        checkpoint.model_copy(update={"schema_fingerprint": "c" * 64}),
        checkpoint.model_copy(update={"effective_cutoff": now + timedelta(seconds=1)}),
        checkpoint.model_copy(update={"generation": 99}),
    )
    for mutation in checkpoint_mutations:
        rejected(
            lambda mutation=mutation: store.complete_replay(  # type: ignore[attr-defined]
                completed,
                (observation,),
                (),
                expected_checkpoint_generation=0,
                checkpoint=mutation,
            )
        )
    forged_counts = completed.model_copy(
        update={
            "received_count": 99,
            "parsed_count": 98,
            "quarantined_count": 97,
            "canonicalized_count": 96,
            "deduplicated_count": 95,
        }
    )
    assert (
        store.complete_replay(  # type: ignore[attr-defined]
            forged_counts,
            (observation,),
            (),
            expected_checkpoint_generation=0,
            checkpoint=checkpoint,
        )
        == completed
    )
    assert (
        store.complete_replay(  # type: ignore[attr-defined]
            completed, (observation,), (), expected_checkpoint_generation=0, checkpoint=checkpoint
        )
        == completed
    )
    assert store.observations_for_source("synthetic-crm", scope) == (observation,)  # type: ignore[attr-defined]
    assert store.observations_for_replay(completed.replay_id) == (observation,)  # type: ignore[attr-defined]
    assert store.source_quarantines_for_replay(completed.replay_id) == ()  # type: ignore[attr-defined]
    assert store.source_checkpoint("synthetic-crm", scope) == checkpoint  # type: ignore[attr-defined]
    rejected(
        lambda: store.complete_replay(  # type: ignore[attr-defined]
            completed.model_copy(update={"received_count": 2}),
            (observation,),
            (),
            expected_checkpoint_generation=0,
            checkpoint=checkpoint,
        )
    )
    rejected(
        lambda: store.complete_replay(  # type: ignore[attr-defined]
            completed,
            (observation.model_copy(update={"canonical_fields": {"changed": True}}),),
            (),
            expected_checkpoint_generation=0,
            checkpoint=checkpoint,
        )
    )
    second_document = {**document, "version": "v2"}
    second_proposal = MappingProposal.model_validate_json(
        json.dumps(
            {
                "mapping_id": "mapping-conformance-v2",
                **second_document,
                "proposal_checksum": mapping_checksum(second_document),
                "proposed_at": now.isoformat(),
            }
        )
    )
    store.propose_mapping(second_proposal)  # type: ignore[attr-defined]
    second_key = key.model_copy(
        update={
            "mapping_version": "v2",
            "mapping_id": second_proposal.mapping_id,
            "approved_proposal_checksum": second_proposal.proposal_checksum,
        }
    )
    second = running.model_copy(
        update={
            "replay_id": "replay-second",
            "key": second_key,
            "mapping_id": second_proposal.mapping_id,
            "claim_token": "e" * 64,
        }
    )
    store.claim_replay(second)  # type: ignore[attr-defined]
    try:
        store.complete_replay(  # type: ignore[attr-defined]
            second.model_copy(update={"state": ReplayState.complete, "completed_at": now}),
            (),
            (),
            expected_checkpoint_generation=0,
            checkpoint=checkpoint.model_copy(update={"generation": 1, "watermark": "stale"}),
        )
    except ValueError as exc:
        assert "compare-and-set" in str(exc)
    else:
        raise AssertionError("stale checkpoint generation was accepted")

    generation_two_key = key.model_copy(update={"effective_cutoff": now + timedelta(seconds=200)})
    generation_two = running.model_copy(
        update={
            "replay_id": "replay-checkpoint-generation-two",
            "key": generation_two_key,
            "started_at": datetime.now(tz=UTC),
            "lease_expires_at": datetime.now(tz=UTC) + timedelta(minutes=15),
            "claim_token": "6" * 64,
        }
    )
    store.claim_replay(generation_two)  # type: ignore[attr-defined]
    generation_two_complete = generation_two.model_copy(
        update={"state": ReplayState.complete, "completed_at": datetime.now(tz=UTC)}
    )
    generation_two_checkpoint = checkpoint.model_copy(
        update={
            "replay_id": generation_two.replay_id,
            "generation": 2,
            "watermark": "file:2",
            "effective_cutoff": generation_two_key.effective_cutoff,
            "overlap_start": generation_two_key.effective_cutoff,
            "advanced_at": generation_two_complete.completed_at,
        }
    )
    assert (
        store.complete_replay(  # type: ignore[attr-defined]
            generation_two_complete,
            (),
            (),
            expected_checkpoint_generation=1,
            checkpoint=generation_two_checkpoint,
        )
        == generation_two_complete
    )
    assert store.source_checkpoint("synthetic-crm", scope) == generation_two_checkpoint  # type: ignore[attr-defined]

    failed_key = key.model_copy(update={"effective_cutoff": now + timedelta(seconds=3)})
    failed_started_at = datetime.now(tz=UTC) + timedelta(seconds=3)
    failed = running.model_copy(
        update={
            "replay_id": "replay-failed",
            "key": failed_key,
            "started_at": failed_started_at,
            "lease_expires_at": datetime.now(tz=UTC) + timedelta(minutes=15),
            "claim_token": "9" * 64,
        }
    )
    store.claim_replay(failed)  # type: ignore[attr-defined]
    terminal_failed = failed.model_copy(update={"state": ReplayState.failed})
    assert (
        store.complete_replay(  # type: ignore[attr-defined]
            terminal_failed, (), (), expected_checkpoint_generation=1, checkpoint=None
        )
        == terminal_failed
    )
    rejected(
        lambda: store.complete_replay(  # type: ignore[attr-defined]
            terminal_failed,
            (observation.model_copy(update={"replay_id": failed.replay_id}),),
            (),
            expected_checkpoint_generation=1,
            checkpoint=None,
        )
    )
    failed_health = store.source_health("synthetic-crm", scope)  # type: ignore[attr-defined]
    assert failed_health.last_success_ref == generation_two_complete.replay_id
    assert failed_health.last_attempt_ref == failed.replay_id
    assert failed_health.last_attempt_at == failed.started_at

    latest_started_at = datetime.now(tz=UTC) + timedelta(seconds=4)
    latest_running = running.model_copy(
        update={
            "replay_id": "replay-latest-running",
            "key": key.model_copy(update={"effective_cutoff": now + timedelta(seconds=4)}),
            "started_at": latest_started_at,
            "lease_expires_at": datetime.now(tz=UTC) + timedelta(minutes=15),
            "claim_token": "a" * 64,
        }
    )
    store.claim_replay(latest_running)  # type: ignore[attr-defined]
    running_health = store.source_health("synthetic-crm", scope)  # type: ignore[attr-defined]
    assert running_health.last_success_ref == generation_two_complete.replay_id
    assert running_health.last_attempt_ref == latest_running.replay_id
    assert running_health.last_attempt_at == latest_running.started_at

    chunk_key = key.model_copy(update={"effective_cutoff": now + timedelta(seconds=300)})
    chunk_running = running.model_copy(
        update={
            "replay_id": "replay-chunked",
            "key": chunk_key,
            "started_at": datetime.now(tz=UTC),
            "lease_expires_at": datetime.now(tz=UTC) + timedelta(minutes=15),
            "claim_token": "b" * 64,
            "checkpoint_generation": 2,
        }
    )
    store.claim_replay(chunk_running)  # type: ignore[attr-defined]

    def chunk_observation(ordinal: int) -> CanonicalObservation:
        fields = {"source_record_id": f"chunk-{ordinal}"}
        return CanonicalObservation(
            observation_id=observation_identity(
                source_id=chunk_running.source_id,
                evidence_scope=scope,
                source_record_id=f"chunk-{ordinal}",
                mapping_version="v1",
                canonical_fields=fields,
                observed_at=now,
            ),
            replay_id=chunk_running.replay_id,
            source_id=chunk_running.source_id,
            source_record_id=f"chunk-{ordinal}",
            artifact_checksum=checksum,
            row_ordinal=ordinal,
            mapping_version="v1",
            evidence_scope=scope,
            canonical_fields=fields,
            observed_at=now,
        )

    wrong_generation_key = key.model_copy(update={"effective_cutoff": now + timedelta(seconds=250)})
    wrong_generation_running = running.model_copy(
        update={
            "replay_id": "replay-chunk-wrong-generation",
            "key": wrong_generation_key,
            "started_at": datetime.now(tz=UTC),
            "lease_expires_at": datetime.now(tz=UTC) + timedelta(minutes=15),
            "claim_token": "7" * 64,
            "checkpoint_generation": 1,
        }
    )
    store.claim_replay(wrong_generation_running)  # type: ignore[attr-defined]
    wrong_generation_observation = chunk_observation(0).model_copy(
        update={"replay_id": wrong_generation_running.replay_id}
    )
    rejected(
        lambda: store.complete_replay_chunk(  # type: ignore[attr-defined]
            wrong_generation_running.model_copy(
                update={
                    "received_count": 1,
                    "parsed_count": 1,
                    "canonicalized_count": 1,
                    "input_checkpoint": ReplayCursor(
                        records_read=1, byte_offset=20, chunk_ordinal=1
                    ),
                }
            ),
            (wrong_generation_observation,),
            (),
            expected_checkpoint_generation=2,
            checkpoint=None,
        )
    )

    first_observation = chunk_observation(0)
    first_target = chunk_running.model_copy(
        update={
            "received_count": 1,
            "parsed_count": 1,
            "canonicalized_count": 1,
            "input_checkpoint": ReplayCursor(records_read=1, byte_offset=20, chunk_ordinal=1),
            "lease_expires_at": datetime.now(tz=UTC) + timedelta(minutes=15),
        }
    )
    first_committed = store.complete_replay_chunk(  # type: ignore[attr-defined]
        first_target,
        (first_observation,),
        (),
        expected_checkpoint_generation=2,
        checkpoint=None,
    )
    assert first_committed.received_count == first_committed.parsed_count == 1
    assert first_committed.lease_expires_at is not None
    assert store.source_checkpoint("synthetic-crm", scope) == generation_two_checkpoint  # type: ignore[attr-defined]
    assert (
        store.complete_replay_chunk(  # type: ignore[attr-defined]
            first_target,
            (first_observation,),
            (),
            expected_checkpoint_generation=2,
            checkpoint=None,
        )
        == first_committed
    )
    rejected(
        lambda: store.complete_replay_chunk(  # type: ignore[attr-defined]
            first_target.model_copy(update={"claim_token": "c" * 64}),
            (first_observation,),
            (),
            expected_checkpoint_generation=2,
            checkpoint=None,
        )
    )
    rejected(
        lambda: store.complete_replay_chunk(  # type: ignore[attr-defined]
            first_target.model_copy(update={"attempt": 2}),
            (first_observation,),
            (),
            expected_checkpoint_generation=2,
            checkpoint=None,
        )
    )
    rejected(
        lambda: store.complete_replay_chunk(  # type: ignore[attr-defined]
            first_target,
            (first_observation.model_copy(update={"canonical_fields": {"changed": True}}),),
            (),
            expected_checkpoint_generation=2,
            checkpoint=None,
        )
    )
    second_observation = chunk_observation(1)
    second_target = first_committed.model_copy(
        update={
            "received_count": 2,
            "parsed_count": 2,
            "canonicalized_count": 2,
            "input_checkpoint": ReplayCursor(records_read=2, byte_offset=40, chunk_ordinal=2),
            "lease_expires_at": datetime.now(tz=UTC) + timedelta(minutes=15),
        }
    )
    rejected(
        lambda: store.complete_replay_chunk(  # type: ignore[attr-defined]
            second_target.model_copy(
                update={"lease_expires_at": first_committed.lease_expires_at - timedelta(seconds=1)}
            ),
            (second_observation,),
            (),
            expected_checkpoint_generation=2,
            checkpoint=None,
        )
    )
    for byte_offset in (20, 19):
        rejected(
            lambda byte_offset=byte_offset: store.complete_replay_chunk(  # type: ignore[attr-defined]
                second_target.model_copy(
                    update={
                        "input_checkpoint": ReplayCursor(
                            records_read=2,
                            byte_offset=byte_offset,
                            chunk_ordinal=2,
                        )
                    }
                ),
                (second_observation,),
                (),
                expected_checkpoint_generation=2,
                checkpoint=None,
            )
        )
    premature_checkpoint = generation_two_checkpoint.model_copy(
        update={
            "replay_id": chunk_running.replay_id,
            "generation": 3,
            "watermark": "file:premature-partial",
            "effective_cutoff": chunk_key.effective_cutoff,
            "overlap_start": chunk_key.effective_cutoff,
            "advanced_at": datetime.now(tz=UTC),
        }
    )
    rejected(
        lambda: store.complete_replay_chunk(  # type: ignore[attr-defined]
            second_target.model_copy(update={"checkpoint_generation": 3}),
            (second_observation,),
            (),
            expected_checkpoint_generation=2,
            checkpoint=premature_checkpoint,
        )
    )
    gap_target = first_committed.model_copy(
        update={
            "received_count": 3,
            "parsed_count": 2,
            "input_checkpoint": ReplayCursor(records_read=3, byte_offset=60, chunk_ordinal=2),
            "lease_expires_at": datetime.now(tz=UTC) + timedelta(minutes=15),
        }
    )
    rejected(
        lambda: store.complete_replay_chunk(  # type: ignore[attr-defined]
            gap_target,
            (second_observation,),
            (),
            expected_checkpoint_generation=2,
            checkpoint=None,
        )
    )
    assert len(store.observations_for_replay(chunk_running.replay_id)) == 1  # type: ignore[attr-defined]

    completed_at = datetime.now(tz=UTC)
    final_target = first_committed.model_copy(
        update={
            "state": ReplayState.complete,
            "received_count": 2,
            "parsed_count": 2,
            "canonicalized_count": 2,
            "input_checkpoint": ReplayCursor(records_read=2, byte_offset=40, chunk_ordinal=2),
            "checkpoint_generation": 3,
            "completed_at": completed_at,
            "lease_expires_at": datetime.now(tz=UTC) + timedelta(minutes=15),
        }
    )
    final_checkpoint = generation_two_checkpoint.model_copy(
        update={
            "replay_id": chunk_running.replay_id,
            "generation": 3,
            "watermark": "file:chunked-complete",
            "effective_cutoff": chunk_key.effective_cutoff,
            "overlap_start": chunk_key.effective_cutoff,
            "advanced_at": completed_at,
        }
    )
    final_committed = store.complete_replay_chunk(  # type: ignore[attr-defined]
        final_target,
        (second_observation,),
        (),
        expected_checkpoint_generation=2,
        checkpoint=final_checkpoint,
    )
    assert final_committed.state is ReplayState.complete
    assert final_committed.received_count == final_committed.parsed_count == 2
    assert final_committed.canonicalized_count == 2
    assert store.source_checkpoint("synthetic-crm", scope) == final_checkpoint  # type: ignore[attr-defined]

    empty_key = key.model_copy(update={"effective_cutoff": now + timedelta(seconds=400)})
    empty_running = running.model_copy(
        update={
            "replay_id": "replay-empty-chunked",
            "key": empty_key,
            "started_at": datetime.now(tz=UTC),
            "lease_expires_at": datetime.now(tz=UTC) + timedelta(minutes=15),
            "claim_token": "d" * 64,
            "checkpoint_generation": 3,
        }
    )
    store.claim_replay(empty_running)  # type: ignore[attr-defined]
    empty_cursor = ReplayCursor(records_read=0, byte_offset=0, chunk_ordinal=1)
    empty_running_target = empty_running.model_copy(
        update={
            "input_checkpoint": empty_cursor,
            "lease_expires_at": datetime.now(tz=UTC) + timedelta(minutes=15),
        }
    )
    rejected(
        lambda: store.complete_replay_chunk(  # type: ignore[attr-defined]
            empty_running_target,
            (),
            (),
            expected_checkpoint_generation=3,
            checkpoint=None,
        )
    )
    empty_completed_at = datetime.now(tz=UTC)
    empty_complete = empty_running_target.model_copy(
        update={
            "state": ReplayState.complete,
            "completed_at": empty_completed_at,
            "checkpoint_generation": 4,
        }
    )
    empty_checkpoint = final_checkpoint.model_copy(
        update={
            "replay_id": empty_running.replay_id,
            "generation": 4,
            "watermark": "file:empty-complete",
            "effective_cutoff": empty_key.effective_cutoff,
            "overlap_start": empty_key.effective_cutoff,
            "advanced_at": empty_completed_at,
        }
    )
    assert (
        store.complete_replay_chunk(  # type: ignore[attr-defined]
            empty_complete,
            (),
            (),
            expected_checkpoint_generation=3,
            checkpoint=empty_checkpoint,
        )
        == empty_complete
    )
    assert store.source_checkpoint("synthetic-crm", scope) == empty_checkpoint  # type: ignore[attr-defined]


__all__ = ["check_source_chassis_store"]
