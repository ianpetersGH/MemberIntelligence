"""In-memory conformance repository for the Phase 8.2 source chassis."""

from __future__ import annotations

import hashlib
import hmac
import re
from datetime import UTC, datetime
from threading import RLock
from typing import TYPE_CHECKING

from mip_contracts.errors import ConfigError
from mip_contracts.source_chassis import (
    CanonicalObservation,
    CapturedArtifact,
    EvidenceScope,
    MappingApproval,
    MappingApprovalPrincipalPosture,
    MappingProposal,
    QuarantineRecord,
    ReplayKey,
    ReplayReceipt,
    ReplayState,
    SourceCheckpoint,
    SourceHealth,
    SourceProfile,
    canonical_json,
    mapping_proposal_checksum,
)

if TYPE_CHECKING:
    from ._base import _InMemoryBase
else:
    _InMemoryBase = object


def _chunk_identity(
    receipt: ReplayReceipt,
    observations: tuple[CanonicalObservation, ...],
    quarantines: tuple[QuarantineRecord, ...],
    expected_checkpoint_generation: int,
    checkpoint: SourceCheckpoint | None,
) -> str:
    checkpoint_document = checkpoint.model_dump(mode="json") if checkpoint else None
    if checkpoint_document is not None:
        checkpoint_document.pop("advanced_at")
    quarantine_documents = []
    for row in sorted(quarantines, key=lambda item: item.row_ordinal):
        document = row.model_dump(mode="json")
        document.pop("source_record_token")
        quarantine_documents.append(document)
    document = {
        "replay_id": receipt.replay_id,
        "replay_fingerprint": receipt.key.fingerprint(),
        "state": receipt.state.value,
        "input_checkpoint": receipt.input_checkpoint.model_dump(mode="json")
        if receipt.input_checkpoint
        else None,
        "expected_checkpoint_generation": expected_checkpoint_generation,
        "checkpoint": checkpoint_document,
        "observations": [
            row.model_dump(mode="json")
            for row in sorted(observations, key=lambda item: item.row_ordinal)
        ],
        "quarantines": quarantine_documents,
    }
    return hashlib.sha256(canonical_json(document).encode()).hexdigest()


class SourceChassisRepo(_InMemoryBase):
    def mapping_approval_target_identity(self) -> tuple[str, str, int | None]:
        raise ConfigError("mapping approval requires durable Postgres")

    def mapping_approval_principal_posture(self) -> MappingApprovalPrincipalPosture:
        raise ConfigError("mapping approval requires durable Postgres")

    def require_mapping_approver(self) -> None:
        raise ConfigError("mapping approval requires a durable mapping_approver store")

    def _source_state(self) -> None:
        if hasattr(self, "_source_chassis_lock"):
            return
        self._source_chassis_lock = RLock()
        self._captured_artifacts: dict[str, CapturedArtifact] = {}
        self._captured_checksums: dict[tuple[str, EvidenceScope, str], str] = {}
        self._source_profiles: dict[tuple[str, str], SourceProfile] = {}
        self._mapping_proposals: dict[str, MappingProposal] = {}
        self._mapping_approvals: dict[str, MappingApproval] = {}
        self._replay_receipts: dict[str, ReplayReceipt] = {}
        self._observations: dict[str, CanonicalObservation] = {}
        self._observation_occurrences: dict[tuple[str, int], str] = {}
        self._quarantines: dict[tuple[str, int], QuarantineRecord] = {}
        self._source_checkpoints: dict[tuple[str, EvidenceScope], SourceCheckpoint] = {}
        self._replay_chunks: dict[tuple[str, int], tuple[str, ReplayReceipt]] = {}

    def record_captured_artifact(self, artifact: CapturedArtifact) -> CapturedArtifact:
        self._source_state()
        with self._source_chassis_lock:
            cross_scope = self.captured_artifact_any_scope(
                artifact.source_id, artifact.artifact_checksum
            )
            if (
                cross_scope is not None
                and cross_scope.evidence_scope is not artifact.evidence_scope
            ):
                raise ValueError("captured artifact cannot be relabeled across evidence scopes")
            key = (artifact.source_id, artifact.evidence_scope, artifact.artifact_checksum)
            existing_id = self._captured_checksums.get(key)
            if existing_id is not None:
                return self._captured_artifacts[existing_id]
            if artifact.receipt_id in self._captured_artifacts:
                if self._captured_artifacts[artifact.receipt_id] != artifact:
                    raise ValueError("captured receipt is immutable")
                return artifact
            self._captured_artifacts[artifact.receipt_id] = artifact
            self._captured_checksums[key] = artifact.receipt_id
            return artifact

    def captured_artifact(self, receipt_id: str) -> CapturedArtifact | None:
        self._source_state()
        return self._captured_artifacts.get(receipt_id)

    def captured_artifact_by_checksum(
        self, source_id: str, scope: EvidenceScope, checksum: str
    ) -> CapturedArtifact | None:
        self._source_state()
        receipt_id = self._captured_checksums.get((source_id, scope, checksum))
        return self._captured_artifacts.get(receipt_id) if receipt_id else None

    def captured_artifact_any_scope(self, source_id: str, checksum: str) -> CapturedArtifact | None:
        self._source_state()
        return next(
            (
                row
                for row in self._captured_artifacts.values()
                if row.source_id == source_id and row.artifact_checksum == checksum
            ),
            None,
        )

    def record_profile(self, profile: SourceProfile) -> SourceProfile:
        self._source_state()
        key = (profile.artifact_checksum, profile.parser_version)
        with self._source_chassis_lock:
            existing = self._source_profiles.get(key)
            if existing is not None and existing != profile:
                raise ValueError("source profile is immutable")
            self._source_profiles[key] = profile
            return existing or profile

    def source_profile(self, artifact_checksum: str, parser_version: str) -> SourceProfile | None:
        self._source_state()
        return self._source_profiles.get((artifact_checksum, parser_version))

    def propose_mapping(self, proposal: MappingProposal) -> MappingProposal:
        self._source_state()
        if mapping_proposal_checksum(proposal) != proposal.proposal_checksum:
            raise ValueError("mapping proposal checksum does not match its content")
        with self._source_chassis_lock:
            existing = self._mapping_proposals.get(proposal.mapping_id)
            if existing is not None and existing != proposal:
                raise ValueError("mapping proposal is immutable")
            duplicate = next(
                (
                    row
                    for row in self._mapping_proposals.values()
                    if (row.source_id, row.evidence_scope, row.version)
                    == (proposal.source_id, proposal.evidence_scope, proposal.version)
                ),
                None,
            )
            if duplicate is not None and duplicate.proposal_checksum != proposal.proposal_checksum:
                raise ValueError("mapping version already has different content")
            if duplicate is not None:
                return duplicate
            self._mapping_proposals[proposal.mapping_id] = proposal
            if existing is None:
                self._record_audit(
                    "ingest",
                    "propose_source_mapping_inert",
                    "source_mapping_proposal",
                    proposal.mapping_id,
                )
            return existing or proposal

    def approve_mapping(self, approval: MappingApproval) -> MappingApproval:
        self._source_state()
        with self._source_chassis_lock:
            proposal = self._mapping_proposals.get(approval.mapping_id)
            if proposal is None:
                raise ValueError("unknown mapping proposal")
            if proposal.proposal_checksum != approval.expected_proposal_checksum:
                raise ValueError("mapping approval checksum mismatch")
            existing = self._mapping_approvals.get(approval.mapping_id)
            if existing is not None:
                if existing.expected_proposal_checksum != approval.expected_proposal_checksum:
                    raise ValueError("mapping approval is immutable")
                return existing
            self._mapping_approvals[approval.mapping_id] = approval
            self._record_audit(
                approval.actor,
                "approve_source_mapping",
                "source_mapping_approval",
                approval.approval_id,
            )
            return approval

    def mapping_proposal(self, mapping_id: str) -> MappingProposal | None:
        self._source_state()
        return self._mapping_proposals.get(mapping_id)

    def mapping_approval(self, mapping_id: str) -> MappingApproval | None:
        self._source_state()
        return self._mapping_approvals.get(mapping_id)

    def claim_replay(self, receipt: ReplayReceipt) -> ReplayReceipt:
        self._source_state()
        fingerprint = receipt.key.fingerprint()
        with self._source_chassis_lock:
            proposal = self._mapping_proposals.get(receipt.mapping_id)
            if proposal is None:
                raise ValueError("unknown mapping proposal")
            if (
                proposal.source_id != receipt.source_id
                or proposal.evidence_scope is not receipt.key.evidence_scope
                or proposal.version != receipt.key.mapping_version
                or proposal.parser_version != receipt.key.parser_version
            ):
                raise ValueError("replay mapping provenance mismatch")
            if (
                receipt.key.mapping_id != proposal.mapping_id
                or receipt.key.source_id != proposal.source_id
                or receipt.key.approved_proposal_checksum != proposal.proposal_checksum
            ):
                raise ValueError("replay key does not bind immutable mapping provenance")
            profile = self._source_profiles.get(
                (receipt.key.artifact_checksum, receipt.key.parser_version)
            )
            artifact_key = (
                receipt.source_id,
                receipt.key.evidence_scope,
                receipt.key.artifact_checksum,
            )
            if artifact_key not in self._captured_checksums:
                raise ValueError("replay artifact provenance is unknown")
            if profile is None or receipt.schema_fingerprint != profile.schema_fingerprint:
                raise ValueError("replay schema does not match persisted artifact profile")
            now = datetime.now(tz=UTC)
            if (
                receipt.state is not ReplayState.running
                or any(
                    (
                        receipt.received_count,
                        receipt.parsed_count,
                        receipt.quarantined_count,
                        receipt.canonicalized_count,
                        receipt.deduplicated_count,
                    )
                )
                or receipt.completed_at is not None
                or receipt.input_checkpoint is not None
                or receipt.lease_expires_at is None
                or receipt.lease_expires_at <= now
                or receipt.claim_token is None
                or re.fullmatch(r"[0-9a-f]{64}", receipt.claim_token) is None
            ):
                raise ValueError("invalid source replay claim state, counts, token, or lease")
            if any(
                row.replay_id == receipt.replay_id
                for key, row in self._replay_receipts.items()
                if key != fingerprint
            ):
                raise ValueError("replay_id already identifies another replay key")
            existing = self._replay_receipts.get(fingerprint)
            if existing is not None:
                if existing.state is ReplayState.running:
                    if existing.lease_expires_at is None or existing.lease_expires_at > now:
                        raise ValueError("replay is already running under an active lease")
                    recovered = receipt.model_copy(
                        update={
                            "key": existing.key,
                            "replay_id": existing.replay_id,
                            "mapping_id": existing.mapping_id,
                            "source_id": existing.source_id,
                            "state": ReplayState.running,
                            "received_count": existing.received_count,
                            "parsed_count": existing.parsed_count,
                            "quarantined_count": existing.quarantined_count,
                            "canonicalized_count": existing.canonicalized_count,
                            "deduplicated_count": existing.deduplicated_count,
                            "schema_fingerprint": existing.schema_fingerprint,
                            "completed_at": None,
                            "attempt": existing.attempt + 1,
                            "input_checkpoint": existing.input_checkpoint,
                            "checkpoint_generation": existing.checkpoint_generation,
                        }
                    )
                    self._replay_receipts[fingerprint] = recovered
                    return recovered
                return existing
            self._replay_receipts[fingerprint] = receipt
            return receipt

    def replay_receipt(self, key: ReplayKey) -> ReplayReceipt | None:
        self._source_state()
        return self._replay_receipts.get(key.fingerprint())

    def replay_receipt_by_id(self, replay_id: str) -> ReplayReceipt | None:
        self._source_state()
        receipt = next(
            (row for row in self._replay_receipts.values() if row.replay_id == replay_id), None
        )
        return receipt.model_copy(update={"claim_token": None}) if receipt else None

    def complete_replay_chunk(
        self,
        receipt: ReplayReceipt,
        observations: tuple[CanonicalObservation, ...],
        quarantines: tuple[QuarantineRecord, ...],
        *,
        expected_checkpoint_generation: int,
        checkpoint: SourceCheckpoint | None,
    ) -> ReplayReceipt:
        self._source_state()
        fingerprint = receipt.key.fingerprint()
        if receipt.input_checkpoint is None or receipt.input_checkpoint.chunk_ordinal < 1:
            raise ValueError("replay chunk requires a durable input checkpoint")
        digest = _chunk_identity(
            receipt,
            observations,
            quarantines,
            expected_checkpoint_generation,
            checkpoint,
        )
        chunk_key = (receipt.replay_id, receipt.input_checkpoint.chunk_ordinal)
        with self._source_chassis_lock:
            current = self._replay_receipts.get(fingerprint)
            if current is None:
                raise ValueError("replay was not claimed")
            if current.claim_token is None or not hmac.compare_digest(
                current.claim_token, receipt.claim_token or ""
            ):
                raise ValueError("replay chunk claim token mismatch")
            identity_fields = (
                "replay_id",
                "key",
                "mapping_id",
                "source_id",
                "schema_fingerprint",
                "started_at",
                "attempt",
            )
            if any(getattr(receipt, name) != getattr(current, name) for name in identity_fields):
                raise ValueError("replay chunk identity differs from the claimed replay")
            prior_chunk = self._replay_chunks.get(chunk_key)
            if prior_chunk is not None:
                if prior_chunk[0] != digest:
                    raise ValueError("replay chunk generation already has different content")
                return prior_chunk[1].model_copy(update={"claim_token": current.claim_token})
            if current.state is not ReplayState.running:
                raise ValueError("new replay chunks require a running replay")
            if current.lease_expires_at is None or current.lease_expires_at < datetime.now(tz=UTC):
                raise ValueError("source replay claim lease expired")
            if receipt.state not in {ReplayState.running, ReplayState.complete}:
                raise ValueError("replay chunk state must be running or complete")
            if receipt.state is ReplayState.complete and receipt.completed_at is None:
                raise ValueError("terminal replay chunk requires a completion time")
            if receipt.state is ReplayState.running and receipt.completed_at is not None:
                raise ValueError("running replay chunk cannot have a completion time")
            if (
                receipt.lease_expires_at is None
                or receipt.lease_expires_at <= datetime.now(tz=UTC)
                or receipt.lease_expires_at < current.lease_expires_at
            ):
                raise ValueError("replay chunk must renew the active lease")
            if receipt.input_checkpoint.chunk_ordinal != (
                current.input_checkpoint.chunk_ordinal + 1 if current.input_checkpoint else 1
            ):
                raise ValueError("replay chunk ordinal is not contiguous")
            start = current.received_count
            stop = receipt.input_checkpoint.records_read
            ordinals = [row.row_ordinal for row in observations] + [
                row.row_ordinal for row in quarantines
            ]
            zero_terminal = (
                start == stop == 0
                and current.input_checkpoint is None
                and receipt.input_checkpoint.chunk_ordinal == 1
                and receipt.state is ReplayState.complete
                and not ordinals
            )
            if stop <= start and not zero_terminal:
                raise ValueError("replay chunk input cursor must advance")
            current_byte_offset = (
                current.input_checkpoint.byte_offset if current.input_checkpoint else 0
            )
            if receipt.input_checkpoint.byte_offset <= current_byte_offset and not zero_terminal:
                raise ValueError("replay chunk byte cursor must advance")
            if sorted(ordinals) != list(range(start, stop)):
                raise ValueError("replay chunk must cover every contiguous input ordinal")
            proposal = self._mapping_proposals[current.mapping_id]
            approval = self._mapping_approvals.get(current.mapping_id)
            if observations and (
                approval is None
                or approval.expected_proposal_checksum != current.key.approved_proposal_checksum
                or receipt.schema_fingerprint != proposal.schema_fingerprint
            ):
                raise ValueError("canonical observations require approved schema-matched mapping")
            for row in (*observations, *quarantines):
                if (
                    row.replay_id != current.replay_id
                    or row.source_id != current.source_id
                    or row.artifact_checksum != current.key.artifact_checksum
                    or row.evidence_scope is not current.key.evidence_scope
                    or row.mapping_version != current.key.mapping_version
                ):
                    raise ValueError("source replay chunk provenance mismatch")
            checkpoint_key = (receipt.source_id, receipt.key.evidence_scope)
            existing_checkpoint = self._source_checkpoints.get(checkpoint_key)
            actual_generation = existing_checkpoint.generation if existing_checkpoint else 0
            if (
                actual_generation != expected_checkpoint_generation
                or current.checkpoint_generation != expected_checkpoint_generation
            ):
                raise ValueError("source checkpoint compare-and-set failed")
            if checkpoint is None:
                if receipt.checkpoint_generation != expected_checkpoint_generation:
                    raise ValueError("receipt checkpoint generation changed without a checkpoint")
            elif (
                receipt.state is not ReplayState.complete
                or checkpoint.generation != expected_checkpoint_generation + 1
                or receipt.checkpoint_generation != checkpoint.generation
                or checkpoint.replay_id != current.replay_id
                or checkpoint.source_id != current.source_id
                or checkpoint.evidence_scope is not current.key.evidence_scope
                or checkpoint.artifact_checksum != current.key.artifact_checksum
                or checkpoint.effective_cutoff != current.key.effective_cutoff
                or checkpoint.schema_fingerprint != receipt.schema_fingerprint
                or approval is None
            ):
                raise ValueError("checkpoint provenance does not match replay chunk")

            staged_observations = dict(self._observations)
            staged_occurrences = dict(self._observation_occurrences)
            staged_quarantines = dict(self._quarantines)
            canonicalized_delta = 0
            for observation in observations:
                existing = staged_observations.get(observation.observation_id)
                if existing is None:
                    staged_observations[observation.observation_id] = observation
                    canonicalized_delta += 1
                elif (
                    existing.source_id,
                    existing.source_record_id,
                    existing.mapping_version,
                    existing.evidence_scope,
                    existing.canonical_fields,
                    existing.observed_at,
                ) != (
                    observation.source_id,
                    observation.source_record_id,
                    observation.mapping_version,
                    observation.evidence_scope,
                    observation.canonical_fields,
                    observation.observed_at,
                ):
                    raise ValueError("source observation identity collision has different content")
                occurrence_key = (current.replay_id, observation.row_ordinal)
                if occurrence_key in staged_occurrences:
                    raise ValueError("source observation occurrence is immutable")
                staged_occurrences[occurrence_key] = observation.observation_id
            for quarantine in quarantines:
                quarantine_key = (current.replay_id, quarantine.row_ordinal)
                if quarantine_key in staged_quarantines:
                    raise ValueError("source quarantine occurrence is immutable")
                staged_quarantines[quarantine_key] = quarantine
            durable = receipt.model_copy(
                update={
                    "received_count": stop,
                    "parsed_count": current.parsed_count
                    + len(observations)
                    + sum(row.reason.value != "unparseable_record" for row in quarantines),
                    "quarantined_count": current.quarantined_count + len(quarantines),
                    "canonicalized_count": current.canonicalized_count + canonicalized_delta,
                    "deduplicated_count": current.deduplicated_count
                    + len(observations)
                    - canonicalized_delta,
                }
            )
            self._observations = staged_observations
            self._observation_occurrences = staged_occurrences
            self._quarantines = staged_quarantines
            self._replay_receipts[fingerprint] = durable
            if checkpoint is not None:
                self._source_checkpoints[checkpoint_key] = checkpoint
            self._replay_chunks[chunk_key] = (digest, durable)
            return durable

    def complete_replay(
        self,
        receipt: ReplayReceipt,
        observations: tuple[CanonicalObservation, ...],
        quarantines: tuple[QuarantineRecord, ...],
        *,
        expected_checkpoint_generation: int,
        checkpoint: SourceCheckpoint | None,
    ) -> ReplayReceipt:
        self._source_state()
        fingerprint = receipt.key.fingerprint()
        with self._source_chassis_lock:
            current = self._replay_receipts.get(fingerprint)
            if current is None:
                raise ValueError("replay was not claimed")
            if current.claim_token is None or not hmac.compare_digest(
                current.claim_token, receipt.claim_token or ""
            ):
                raise ValueError("replay completion claim token mismatch")
            identity_fields = (
                "replay_id",
                "key",
                "mapping_id",
                "source_id",
                "schema_fingerprint",
                "started_at",
                "lease_expires_at",
                "attempt",
            )
            if any(getattr(receipt, name) != getattr(current, name) for name in identity_fields):
                raise ValueError("replay completion identity differs from the claimed replay")
            if current.state in {ReplayState.complete, ReplayState.failed}:
                if receipt != current:
                    raise ValueError("terminal replay completion is immutable")
                for observation in observations:
                    stored_observation = self._observations.get(observation.observation_id)
                    if stored_observation is None or (
                        stored_observation.source_id,
                        stored_observation.source_record_id,
                        stored_observation.mapping_version,
                        stored_observation.evidence_scope,
                        stored_observation.canonical_fields,
                        stored_observation.observed_at,
                    ) != (
                        observation.source_id,
                        observation.source_record_id,
                        observation.mapping_version,
                        observation.evidence_scope,
                        observation.canonical_fields,
                        observation.observed_at,
                    ):
                        raise ValueError("terminal replay observation conflicts with durable state")
                    if (
                        self._observation_occurrences.get(
                            (current.replay_id, observation.row_ordinal)
                        )
                        != observation.observation_id
                    ):
                        raise ValueError("terminal replay occurrence conflicts with durable state")
                for quarantine in quarantines:
                    if (
                        self._quarantines.get((quarantine.replay_id, quarantine.row_ordinal))
                        != quarantine
                    ):
                        raise ValueError("terminal replay quarantine conflicts with durable state")
                if (
                    checkpoint is not None
                    and self._source_checkpoints.get(
                        (checkpoint.source_id, checkpoint.evidence_scope)
                    )
                    != checkpoint
                ):
                    raise ValueError("terminal replay checkpoint conflicts with durable state")
                return current
            if current.lease_expires_at is None or current.lease_expires_at < datetime.now(tz=UTC):
                raise ValueError("source replay claim lease expired")
            if receipt.state not in {ReplayState.complete, ReplayState.failed}:
                raise ValueError("source replay completion must be terminal")
            if receipt.state is ReplayState.failed and (
                observations
                or quarantines
                or checkpoint is not None
                or receipt.completed_at is not None
            ):
                raise ValueError("failed source replay cannot commit children or checkpoint")
            if receipt.state is ReplayState.complete and receipt.completed_at is None:
                raise ValueError("completed source replay requires a completion time")
            proposal = self._mapping_proposals[current.mapping_id]
            approval = self._mapping_approvals.get(current.mapping_id)
            if (
                receipt.state is ReplayState.complete
                and observations
                and (
                    approval is None
                    or approval.expected_proposal_checksum != current.key.approved_proposal_checksum
                    or receipt.schema_fingerprint != proposal.schema_fingerprint
                )
            ):
                raise ValueError("canonical observations require approved schema-matched mapping")
            for observation in observations:
                if (
                    observation.replay_id != current.replay_id
                    or observation.source_id != current.source_id
                    or observation.artifact_checksum != current.key.artifact_checksum
                    or observation.evidence_scope is not current.key.evidence_scope
                    or observation.mapping_version != current.key.mapping_version
                ):
                    raise ValueError("source observation replay provenance mismatch")
            for quarantine in quarantines:
                if (
                    quarantine.replay_id != current.replay_id
                    or quarantine.source_id != current.source_id
                    or quarantine.artifact_checksum != current.key.artifact_checksum
                    or quarantine.evidence_scope is not current.key.evidence_scope
                    or quarantine.mapping_version != current.key.mapping_version
                ):
                    raise ValueError("source quarantine replay provenance mismatch")
            ordinals = [row.row_ordinal for row in observations] + [
                row.row_ordinal for row in quarantines
            ]
            if len(ordinals) != len(set(ordinals)):
                raise ValueError("source replay row ordinal occurs more than once")
            staged_observations = dict(self._observations)
            staged_occurrences = dict(self._observation_occurrences)
            canonicalized_count = 0
            for observation in observations:
                existing = staged_observations.get(observation.observation_id)
                if existing is None:
                    staged_observations[observation.observation_id] = observation
                    canonicalized_count += 1
                elif (
                    existing.source_id,
                    existing.source_record_id,
                    existing.mapping_version,
                    existing.evidence_scope,
                    existing.canonical_fields,
                    existing.observed_at,
                ) != (
                    observation.source_id,
                    observation.source_record_id,
                    observation.mapping_version,
                    observation.evidence_scope,
                    observation.canonical_fields,
                    observation.observed_at,
                ):
                    raise ValueError("source observation identity collision has different content")
                occurrence_key = (current.replay_id, observation.row_ordinal)
                if occurrence_key in staged_occurrences:
                    raise ValueError("source observation occurrence is immutable")
                staged_occurrences[occurrence_key] = observation.observation_id
            derived_receipt = receipt.model_copy(
                update={
                    "received_count": len(observations) + len(quarantines),
                    "parsed_count": len(observations) + len(quarantines),
                    "quarantined_count": len(quarantines),
                    "canonicalized_count": canonicalized_count,
                    "deduplicated_count": len(observations) - canonicalized_count,
                }
            )
            checkpoint_key = (receipt.source_id, receipt.key.evidence_scope)
            existing_checkpoint = self._source_checkpoints.get(checkpoint_key)
            actual_generation = existing_checkpoint.generation if existing_checkpoint else 0
            if checkpoint is not None and actual_generation != expected_checkpoint_generation:
                raise ValueError("source checkpoint compare-and-set failed")
            if checkpoint is not None and (
                checkpoint.generation != expected_checkpoint_generation + 1
                or checkpoint.replay_id != current.replay_id
                or checkpoint.source_id != current.source_id
                or checkpoint.evidence_scope is not current.key.evidence_scope
                or checkpoint.artifact_checksum != current.key.artifact_checksum
                or checkpoint.effective_cutoff != current.key.effective_cutoff
                or checkpoint.schema_fingerprint != derived_receipt.schema_fingerprint
                or approval is None
            ):
                raise ValueError("checkpoint provenance does not match completed replay")
            staged_quarantines = dict(self._quarantines)
            for quarantine in quarantines:
                staged_quarantines.setdefault(
                    (quarantine.replay_id, quarantine.row_ordinal), quarantine
                )
            self._observations = staged_observations
            self._observation_occurrences = staged_occurrences
            self._quarantines = staged_quarantines
            self._replay_receipts[fingerprint] = derived_receipt
            if checkpoint is not None:
                self._source_checkpoints[checkpoint_key] = checkpoint
            return derived_receipt

    def source_checkpoint(self, source_id: str, scope: EvidenceScope) -> SourceCheckpoint | None:
        self._source_state()
        return self._source_checkpoints.get((source_id, scope))

    def canonical_observation(self, observation_id: str) -> CanonicalObservation | None:
        self._source_state()
        return self._observations.get(observation_id)

    def observations_for_source(
        self, source_id: str, scope: EvidenceScope
    ) -> tuple[CanonicalObservation, ...]:
        self._source_state()
        return tuple(
            sorted(
                (
                    row
                    for row in self._observations.values()
                    if row.source_id == source_id and row.evidence_scope is scope
                ),
                key=lambda row: row.observation_id,
            )
        )

    def observations_for_replay(self, replay_id: str) -> tuple[CanonicalObservation, ...]:
        self._source_state()
        receipt = self.replay_receipt_by_id(replay_id)
        if receipt is None:
            return ()
        return tuple(
            self._observations[observation_id].model_copy(
                update={
                    "replay_id": replay_id,
                    "source_id": receipt.source_id,
                    "artifact_checksum": receipt.key.artifact_checksum,
                    "row_ordinal": row_ordinal,
                    "mapping_version": receipt.key.mapping_version,
                    "evidence_scope": receipt.key.evidence_scope,
                }
            )
            for (stored_replay_id, row_ordinal), observation_id in sorted(
                self._observation_occurrences.items(), key=lambda item: item[0][1]
            )
            if stored_replay_id == replay_id
        )

    def source_quarantines_for_replay(self, replay_id: str) -> tuple[QuarantineRecord, ...]:
        self._source_state()
        return tuple(
            sorted(
                (
                    row
                    for (stored_replay_id, _), row in self._quarantines.items()
                    if stored_replay_id == replay_id
                ),
                key=lambda row: row.row_ordinal,
            )
        )

    def source_health(self, source_id: str, scope: EvidenceScope) -> SourceHealth:
        self._source_state()
        artifacts = [
            row
            for row in self._captured_artifacts.values()
            if row.source_id == source_id and row.evidence_scope is scope
        ]
        attempts = [
            row
            for row in self._replay_receipts.values()
            if row.source_id == source_id and row.key.evidence_scope is scope
        ]
        replays = [row for row in attempts if row.state is ReplayState.complete]
        latest_attempt = max(
            attempts, key=lambda row: row.completed_at or row.started_at, default=None
        )
        checkpoint = self._source_checkpoints.get((source_id, scope))
        latest = next(
            (
                row
                for row in replays
                if checkpoint is not None and row.replay_id == checkpoint.replay_id
            ),
            None,
        )
        profile = (
            self._source_profiles.get((latest.key.artifact_checksum, latest.key.parser_version))
            if latest
            else None
        )
        fill_rates = {field.path: field.fill_rate for field in profile.fields} if profile else {}
        last_success = latest.completed_at if latest else None
        lag = (
            max(0.0, (datetime.now(tz=UTC) - last_success).total_seconds())
            if last_success
            else None
        )
        return SourceHealth(
            source_id=source_id,
            evidence_scope=scope,
            received_count=sum(row.received_count for row in replays),
            parsed_count=sum(row.parsed_count for row in replays),
            quarantined_count=sum(row.quarantined_count for row in replays),
            canonicalized_count=sum(row.canonicalized_count for row in replays),
            fill_rates=fill_rates,
            lag_seconds=lag,
            schema_fingerprint=latest.schema_fingerprint if latest else None,
            completeness=(
                max(artifacts, key=lambda row: row.received_at).completeness
                if artifacts
                else "unestablished"
            ),
            last_good_checkpoint=checkpoint,
            last_success_at=last_success,
            last_success_ref=latest.replay_id if latest else None,
            last_attempt_at=(latest_attempt.completed_at or latest_attempt.started_at)
            if latest_attempt
            else None,
            last_attempt_ref=latest_attempt.replay_id if latest_attempt else None,
        )


__all__ = ["SourceChassisRepo"]
