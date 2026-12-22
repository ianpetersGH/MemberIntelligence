from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from cryptography.fernet import Fernet

from mip_contracts.source_chassis import (
    CaptureFormat,
    EvidenceScope,
    QuarantineReason,
    ReplayReceipt,
    SourceCheckpoint,
    mapping_proposal_checksum,
)
from mip_contracts.testing import InMemoryStore
from mip_ingest.source_chassis import CaptureService, ReplayService, approve_mapping
from mip_ingest.source_mapping import propose_mapping
from mip_ingest.source_raw import DEFAULT_STREAM_BOUNDS, StreamBounds
from mip_ingest.vault import Vault

NOW = datetime(2026, 9, 8, tzinfo=UTC)


class _CrashAfterFirstChunkStore(InMemoryStore):
    def __init__(self) -> None:
        super().__init__()
        self.chunk_sizes: list[int] = []
        self.crash = True

    def complete_replay_chunk(
        self,
        receipt: ReplayReceipt,
        observations,
        quarantines,
        *,
        expected_checkpoint_generation: int,
        checkpoint: SourceCheckpoint | None,
    ) -> ReplayReceipt:
        self.chunk_sizes.append(len(observations) + len(quarantines))
        committed = super().complete_replay_chunk(
            receipt,
            observations,
            quarantines,
            expected_checkpoint_generation=expected_checkpoint_generation,
            checkpoint=checkpoint,
        )
        if self.crash:
            self.crash = False
            raise RuntimeError("simulated process death after durable chunk commit")
        return committed


def _configured_replay(
    tmp_path,
    store: InMemoryStore,
    payload: bytes,
    *,
    format_: CaptureFormat = CaptureFormat.ndjson,
    bounds: StreamBounds = DEFAULT_STREAM_BOUNDS,
):
    capture = CaptureService(
        vault=Vault(tmp_path / "vault", key=Fernet.generate_key()),
        store=store,
    )
    artifact = capture.capture(
        payload,
        source_id="large-roster",
        filename=f"large.{format_.value}",
        format_=format_,
        evidence_scope=EvidenceScope.fixture,
        received_at=NOW,
    )
    profile = capture.profile(artifact, bounds=bounds)
    proposal = propose_mapping(
        profile,
        source_id=artifact.source_id,
        evidence_scope=artifact.evidence_scope,
        version="v1",
        now=NOW,
    )
    if profile.fields:
        proposal = proposal.model_copy(
            update={"fields": {"id": "source_record_id", "name": "name"}}
        )
        proposal = proposal.model_copy(
            update={"proposal_checksum": mapping_proposal_checksum(proposal)}
        )
    store.propose_mapping(proposal)
    approve_mapping(
        store,
        proposal,
        actor="operator",
        decision_ref="decision:large-roster",
        expected_proposal_checksum=proposal.proposal_checksum,
        now=NOW,
    )
    return ReplayService(capture=capture, store=store), artifact, proposal


@pytest.mark.parametrize(
    ("format_", "payload"),
    [
        (CaptureFormat.ndjson, b""),
        (CaptureFormat.json, b"[]"),
        (CaptureFormat.csv, b"id,name\n"),
    ],
)
def test_valid_empty_artifact_commits_terminal_zero_row_checkpoint(
    tmp_path, format_, payload
) -> None:
    store = InMemoryStore()
    replay, artifact, proposal = _configured_replay(tmp_path, store, payload, format_=format_)

    receipt = replay.replay(
        artifact,
        mapping=proposal,
        effective_cutoff=NOW,
        watermark="empty-artifact-complete",
    )

    assert receipt.state.value == "complete"
    assert (
        receipt.received_count,
        receipt.parsed_count,
        receipt.quarantined_count,
        receipt.canonicalized_count,
        receipt.deduplicated_count,
    ) == (0, 0, 0, 0, 0)
    assert receipt.input_checkpoint is not None
    assert receipt.input_checkpoint.records_read == 0
    assert receipt.input_checkpoint.chunk_ordinal == 1
    assert store.observations_for_replay(receipt.replay_id) == ()
    assert store.source_quarantines_for_replay(receipt.replay_id) == ()
    checkpoint = store.source_checkpoint(artifact.source_id, artifact.evidence_scope)
    assert checkpoint is not None
    assert checkpoint.replay_id == receipt.replay_id
    assert checkpoint.watermark == "empty-artifact-complete"


def test_custom_bounds_bind_profile_mapping_replay_and_resume_identity(tmp_path) -> None:
    payload = b'{"id":"1","name":"One"}\n{"id":"2","name":"Two"}\n'
    bounds = StreamBounds(max_chunk_records=1)
    store = _CrashAfterFirstChunkStore()
    replay, artifact, proposal = _configured_replay(tmp_path, store, payload, bounds=bounds)

    with pytest.raises(RuntimeError, match="simulated process death"):
        replay.replay(
            artifact,
            mapping=proposal,
            effective_cutoff=NOW,
            watermark="custom-bounds-complete",
            bounds=bounds,
        )

    interrupted = next(iter(store._replay_receipts.values()))
    assert interrupted.key.parser_version == proposal.parser_version
    assert interrupted.input_checkpoint is not None
    assert interrupted.input_checkpoint.records_read == 1
    fingerprint = interrupted.key.fingerprint()
    store._replay_receipts[fingerprint] = interrupted.model_copy(
        update={"lease_expires_at": datetime.now(tz=UTC) - timedelta(seconds=1)}
    )
    before_mismatch = store._replay_receipts[fingerprint]
    with pytest.raises(ValueError, match="parser provenance mismatch"):
        replay.replay(
            artifact,
            mapping=proposal,
            effective_cutoff=NOW,
            watermark="custom-bounds-complete",
            bounds=StreamBounds(max_chunk_records=2),
        )
    assert store._replay_receipts[fingerprint] == before_mismatch

    resumed = replay.replay(
        artifact,
        mapping=proposal,
        effective_cutoff=NOW,
        watermark="custom-bounds-complete",
        bounds=bounds,
    )
    assert resumed.state.value == "complete"
    assert resumed.replay_id == interrupted.replay_id
    assert resumed.attempt == 2
    assert resumed.received_count == resumed.parsed_count == resumed.canonicalized_count == 2


def _large_fixture() -> bytes:
    rows = []
    for ordinal in range(10_000):
        if ordinal == 5_432:
            rows.append(b'{"id":"private@example.test","name":')
        else:
            rows.append(f'{{"id":"{ordinal}","name":"Member {ordinal}"}}'.encode())
    return b"\n".join(rows) + b"\n"


def test_10000_row_replay_crash_resumes_atomic_chunks_without_loss_or_premature_watermark(
    tmp_path,
) -> None:
    payload = _large_fixture()
    store = _CrashAfterFirstChunkStore()
    replay, artifact, proposal = _configured_replay(tmp_path / "resumed", store, payload)

    with pytest.raises(RuntimeError, match="simulated process death"):
        replay.replay(
            artifact,
            mapping=proposal,
            effective_cutoff=NOW,
            watermark="whole-artifact-complete",
        )

    interrupted = store.replay_receipt_by_id(next(iter(store._replay_receipts.values())).replay_id)
    assert interrupted is not None
    assert interrupted.received_count == interrupted.parsed_count == 5_000
    assert interrupted.input_checkpoint is not None
    assert interrupted.input_checkpoint.records_read == 5_000
    assert store.source_checkpoint(artifact.source_id, artifact.evidence_scope) is None

    fingerprint = interrupted.key.fingerprint()
    store._replay_receipts[fingerprint] = store._replay_receipts[fingerprint].model_copy(
        update={"lease_expires_at": datetime.now(tz=UTC) - timedelta(seconds=1)}
    )
    resumed = ReplayService(capture=replay.capture, store=store).replay(
        artifact,
        mapping=proposal,
        effective_cutoff=NOW,
        watermark="whole-artifact-complete",
    )

    assert resumed.replay_id == interrupted.replay_id
    assert resumed.attempt == 2
    assert resumed.received_count == 10_000
    assert resumed.parsed_count == 9_999
    assert resumed.quarantined_count == 1
    assert resumed.canonicalized_count == 9_999
    assert resumed.deduplicated_count == 0
    assert max(store.chunk_sizes) <= 5_000
    observations = store.observations_for_replay(resumed.replay_id)
    quarantines = store.source_quarantines_for_replay(resumed.replay_id)
    assert len(observations) == 9_999
    assert [row.row_ordinal for row in quarantines] == [5_432]
    assert quarantines[0].reason is QuarantineReason.unparseable_record
    assert quarantines[0].source_record_token is None
    assert quarantines[0].diagnostic is not None
    assert "private@example.test" not in quarantines[0].diagnostic
    assert sorted([row.row_ordinal for row in observations] + [5_432]) == list(range(10_000))
    checkpoint = store.source_checkpoint(artifact.source_id, artifact.evidence_scope)
    assert checkpoint is not None
    assert checkpoint.watermark == "whole-artifact-complete"
    assert checkpoint.generation == 1

    uninterrupted_store = _CrashAfterFirstChunkStore()
    uninterrupted_store.crash = False
    clean_replay, clean_artifact, clean_proposal = _configured_replay(
        tmp_path / "uninterrupted", uninterrupted_store, payload
    )
    uninterrupted = clean_replay.replay(
        clean_artifact,
        mapping=clean_proposal,
        effective_cutoff=NOW,
        watermark="whole-artifact-complete",
    )
    assert (
        resumed.received_count,
        resumed.parsed_count,
        resumed.quarantined_count,
        resumed.canonicalized_count,
        resumed.deduplicated_count,
        resumed.input_checkpoint,
    ) == (
        uninterrupted.received_count,
        uninterrupted.parsed_count,
        uninterrupted.quarantined_count,
        uninterrupted.canonicalized_count,
        uninterrupted.deduplicated_count,
        uninterrupted.input_checkpoint,
    )
