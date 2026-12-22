"""PostgreSQL repository for the Phase 8.2 source-neutral receiving chassis."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from psycopg.types.json import Jsonb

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
    mapping_proposal_checksum,
    source_profile_checksum,
)

if TYPE_CHECKING:
    from ._base import _PostgresBase
else:
    _PostgresBase = object

from ._base import _database_target_identity


def _strict_json_model(model: type[Any], document: dict[str, Any]) -> Any:
    return model.model_validate_json(
        json.dumps(
            document,
            default=lambda value: value.isoformat() if isinstance(value, datetime) else str(value),
        )
    )


def _artifact(row: dict[str, Any]) -> CapturedArtifact:
    return _strict_json_model(CapturedArtifact, row)


class SourceChassisRepo(_PostgresBase):
    def mapping_approval_target_identity(self) -> tuple[str, str, int | None]:
        return _database_target_identity(self._conn)

    def mapping_approval_principal_posture(self) -> MappingApprovalPrincipalPosture:
        row = self._fetchone(
            """SELECT session_user AS principal,
                      public.mapping_approval_authority_allowed() AS mapping_authority_allowed,
                      public.activation_runtime_authority_allowed('public') AS runtime_authority_allowed,
                      public.activation_authority_allowed('public') AS activation_authority_allowed"""
        )
        assert row is not None
        return MappingApprovalPrincipalPosture(**row)

    def require_mapping_approver(self) -> None:
        posture = self.mapping_approval_principal_posture()
        if not posture.mapping_authority_allowed:
            raise ConfigError(
                "mapping approval requires a separate least-privilege mapping_approver login; "
                "use MIP_MAPPING_APPROVER_PG_DSN"
            )

    def record_captured_artifact(self, artifact: CapturedArtifact) -> CapturedArtifact:
        cross_scope = self.captured_artifact_any_scope(
            artifact.source_id, artifact.artifact_checksum
        )
        if cross_scope is not None and cross_scope.evidence_scope is not artifact.evidence_scope:
            raise ValueError("captured artifact cannot be relabeled across evidence scopes")
        with self._write("ingest"):
            row = self._fetchone(
                """INSERT INTO public.captured_artifact
                   (receipt_id, source_id, evidence_scope, capture_format, inner_format,
                    artifact_checksum, byte_count, vault_path, completeness, received_at)
                   VALUES (%s,%s,%s::public.evidence_scope,%s::public.capture_format,
                           %s::public.capture_format,%s,%s,%s,%s,%s)
                   ON CONFLICT (source_id, artifact_checksum) DO NOTHING
                   RETURNING *""",
                (
                    artifact.receipt_id,
                    artifact.source_id,
                    artifact.evidence_scope.value,
                    artifact.capture_format.value,
                    artifact.inner_format.value if artifact.inner_format else None,
                    artifact.artifact_checksum,
                    artifact.byte_count,
                    artifact.vault_path,
                    artifact.completeness,
                    artifact.received_at,
                ),
            )
            if row is None:
                row = self._fetchone(
                    """SELECT * FROM public.captured_artifact WHERE source_id=%s
                       AND artifact_checksum=%s""",
                    (artifact.source_id, artifact.artifact_checksum),
                )
            assert row is not None
            stored = _artifact(row)
            if stored.evidence_scope is not artifact.evidence_scope:
                raise ValueError("captured artifact cannot be relabeled across evidence scopes")
            return stored

    def captured_artifact(self, receipt_id: str) -> CapturedArtifact | None:
        row = self._fetchone(
            "SELECT * FROM public.captured_artifact WHERE receipt_id=%s", (receipt_id,)
        )
        return _artifact(row) if row else None

    def captured_artifact_by_checksum(
        self, source_id: str, scope: EvidenceScope, checksum: str
    ) -> CapturedArtifact | None:
        row = self._fetchone(
            """SELECT * FROM public.captured_artifact WHERE source_id=%s
               AND evidence_scope=%s::public.evidence_scope AND artifact_checksum=%s""",
            (source_id, scope.value, checksum),
        )
        return _artifact(row) if row else None

    def captured_artifact_any_scope(self, source_id: str, checksum: str) -> CapturedArtifact | None:
        row = self._fetchone(
            """SELECT * FROM public.captured_artifact WHERE source_id=%s
               AND artifact_checksum=%s ORDER BY received_at LIMIT 1""",
            (source_id, checksum),
        )
        return _artifact(row) if row else None

    def record_profile(self, profile: SourceProfile) -> SourceProfile:
        document = profile.model_dump(mode="json")
        with self._write("ingest"):
            self._conn.execute(
                """INSERT INTO public.source_profile
                   (artifact_checksum, parser_version, schema_fingerprint, row_count,
                    duplicate_row_rate,duplicate_row_rate_lower_bound,
                    duplicate_row_rate_upper_bound,profile_checksum,profile_json)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
                   ON CONFLICT (artifact_checksum, parser_version) DO NOTHING""",
                (
                    profile.artifact_checksum,
                    profile.parser_version,
                    profile.schema_fingerprint,
                    profile.row_count,
                    profile.duplicate_row_rate,
                    profile.duplicate_row_rate_lower_bound,
                    profile.duplicate_row_rate_upper_bound,
                    source_profile_checksum(profile),
                    Jsonb(document),
                ),
            )
        stored = self.source_profile(profile.artifact_checksum, profile.parser_version)
        assert stored is not None
        if stored != profile:
            raise ValueError("source profile is immutable")
        return stored

    def source_profile(self, artifact_checksum: str, parser_version: str) -> SourceProfile | None:
        row = self._fetchone(
            """SELECT profile_json FROM public.source_profile
               WHERE artifact_checksum=%s AND parser_version=%s""",
            (artifact_checksum, parser_version),
        )
        return _strict_json_model(SourceProfile, row["profile_json"]) if row else None

    def propose_mapping(self, proposal: MappingProposal) -> MappingProposal:
        if mapping_proposal_checksum(proposal) != proposal.proposal_checksum:
            raise ValueError("mapping proposal checksum does not match its content")
        with self._write("ingest"):
            row = self._fetchone(
                """INSERT INTO public.source_mapping_proposal
                   (mapping_id, source_id, evidence_scope, version, schema_fingerprint,
                    parser_version, profile_checksum, proposal_checksum, proposal_json, proposed_at)
                   VALUES (%s,%s,%s::public.evidence_scope,%s,%s,%s,%s,%s,%s,%s)
                   ON CONFLICT (source_id, evidence_scope, version) DO NOTHING
                   RETURNING proposal_json""",
                (
                    proposal.mapping_id,
                    proposal.source_id,
                    proposal.evidence_scope.value,
                    proposal.version,
                    proposal.schema_fingerprint,
                    proposal.parser_version,
                    proposal.profile_checksum,
                    proposal.proposal_checksum,
                    Jsonb(proposal.model_dump(mode="json")),
                    proposal.proposed_at,
                ),
            )
            if row is None:
                row = self._fetchone(
                    """SELECT proposal_json FROM public.source_mapping_proposal
                       WHERE source_id=%s AND evidence_scope=%s::public.evidence_scope AND version=%s""",
                    (proposal.source_id, proposal.evidence_scope.value, proposal.version),
                )
        assert row is not None
        stored = _strict_json_model(MappingProposal, row["proposal_json"])
        if stored.proposal_checksum != proposal.proposal_checksum:
            raise ValueError("mapping version already has different content")
        return stored

    def approve_mapping(self, approval: MappingApproval) -> MappingApproval:
        with self._write(approval.actor):
            row = self._fetchone(
                """INSERT INTO public.source_mapping_approval
                   (approval_id, mapping_id, expected_proposal_checksum, actor, decision_ref, approved_at)
                   VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT (mapping_id) DO NOTHING RETURNING *""",
                (
                    approval.approval_id,
                    approval.mapping_id,
                    approval.expected_proposal_checksum,
                    approval.actor,
                    approval.decision_ref,
                    approval.approved_at,
                ),
            )
            if row is None:
                row = self._fetchone(
                    "SELECT * FROM public.source_mapping_approval WHERE mapping_id=%s",
                    (approval.mapping_id,),
                )
        assert row is not None
        stored = MappingApproval(**row)
        if stored.expected_proposal_checksum != approval.expected_proposal_checksum:
            raise ValueError("mapping approval is immutable")
        return stored

    def mapping_proposal(self, mapping_id: str) -> MappingProposal | None:
        row = self._fetchone(
            "SELECT proposal_json FROM public.source_mapping_proposal WHERE mapping_id=%s",
            (mapping_id,),
        )
        return _strict_json_model(MappingProposal, row["proposal_json"]) if row else None

    def mapping_approval(self, mapping_id: str) -> MappingApproval | None:
        row = self._fetchone(
            "SELECT * FROM public.source_mapping_approval WHERE mapping_id=%s", (mapping_id,)
        )
        return MappingApproval(**row) if row else None

    def claim_replay(self, receipt: ReplayReceipt) -> ReplayReceipt:
        if receipt.claim_token is None:
            raise ValueError("replay claim requires an unguessable claim token")
        if re.fullmatch(r"[0-9a-f]{64}", receipt.claim_token) is None:
            raise ValueError("replay claim token must be exactly 64 lowercase hex characters")
        if (
            receipt.source_id != receipt.key.source_id
            or receipt.mapping_id != receipt.key.mapping_id
        ):
            raise ValueError("replay receipt identity does not match its replay key")
        if receipt.input_checkpoint is not None:
            raise ValueError("new replay claim cannot carry an input checkpoint")
        fingerprint = receipt.key.fingerprint()
        with self._write("ingest"):
            inserted = False
            row = self._fetchone(
                """INSERT INTO public.source_replay
                   (replay_id,replay_fingerprint,source_id,mapping_id,artifact_checksum,parser_version,
                    approved_proposal_checksum,mapping_version,effective_cutoff,evidence_scope,state,received_count,
                    parsed_count,quarantined_count,canonicalized_count,schema_fingerprint,
                    deduplicated_count,
                    started_at,completed_at,lease_expires_at,attempt,claim_token_hash,replay_json)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::public.evidence_scope,
                           %s::public.source_replay_state,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,
                           pg_catalog.encode(pg_catalog.sha256(
                               pg_catalog.convert_to(%s,'UTF8')),'hex'),%s)
                   ON CONFLICT (replay_fingerprint) DO NOTHING RETURNING replay_json""",
                (
                    receipt.replay_id,
                    fingerprint,
                    receipt.source_id,
                    receipt.mapping_id,
                    receipt.key.artifact_checksum,
                    receipt.key.parser_version,
                    receipt.key.approved_proposal_checksum,
                    receipt.key.mapping_version,
                    receipt.key.effective_cutoff,
                    receipt.key.evidence_scope.value,
                    receipt.state.value,
                    receipt.received_count,
                    receipt.parsed_count,
                    receipt.quarantined_count,
                    receipt.canonicalized_count,
                    receipt.schema_fingerprint,
                    receipt.deduplicated_count,
                    receipt.started_at,
                    receipt.completed_at,
                    receipt.lease_expires_at,
                    receipt.attempt,
                    receipt.claim_token,
                    Jsonb(receipt.model_dump(mode="json")),
                ),
            )
            inserted = row is not None
            if row is None:
                row = self._fetchone(
                    "SELECT replay_json FROM public.source_replay WHERE replay_fingerprint=%s",
                    (fingerprint,),
                )
        assert row is not None
        existing = _strict_json_model(ReplayReceipt, row["replay_json"])
        if inserted:
            return receipt
        if existing.state is ReplayState.running:
            now = datetime.now(tz=UTC)
            if existing.lease_expires_at is None or existing.lease_expires_at > now:
                raise ValueError("replay is already running under an active lease")
            recovered = existing.model_copy(
                update={
                    "started_at": receipt.started_at,
                    "lease_expires_at": receipt.lease_expires_at,
                    "attempt": existing.attempt + 1,
                    "claim_token": receipt.claim_token,
                }
            )
            changed = self._fetchone(
                "SELECT public.source_recover_replay('public',%s,%s,%s) AS changed",
                (
                    fingerprint,
                    Jsonb(recovered.model_dump(mode="json")),
                    recovered.claim_token,
                ),
            )
            if not changed or not changed["changed"]:
                raise ValueError("replay recovery lease was concurrently claimed")
            return recovered
        return existing

    def replay_receipt(self, key: ReplayKey) -> ReplayReceipt | None:
        row = self._fetchone(
            "SELECT replay_json FROM public.source_replay WHERE replay_fingerprint=%s",
            (key.fingerprint(),),
        )
        return _strict_json_model(ReplayReceipt, row["replay_json"]) if row else None

    def replay_receipt_by_id(self, replay_id: str) -> ReplayReceipt | None:
        row = self._fetchone(
            "SELECT replay_json FROM public.source_replay WHERE replay_id=%s", (replay_id,)
        )
        return _strict_json_model(ReplayReceipt, row["replay_json"]) if row else None

    def complete_replay(
        self,
        receipt: ReplayReceipt,
        observations: tuple[CanonicalObservation, ...],
        quarantines: tuple[QuarantineRecord, ...],
        *,
        expected_checkpoint_generation: int,
        checkpoint: SourceCheckpoint | None,
    ) -> ReplayReceipt:
        fingerprint = receipt.key.fingerprint()
        with self._write("ingest"):
            current = self._fetchone(
                "SELECT state, replay_json FROM public.source_replay WHERE replay_fingerprint=%s FOR UPDATE",
                (fingerprint,),
            )
            if current is None:
                raise ValueError("replay was not claimed")
            claimed = _strict_json_model(ReplayReceipt, current["replay_json"]).model_copy(
                update={"claim_token": receipt.claim_token}
            )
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
            if any(getattr(receipt, name) != getattr(claimed, name) for name in identity_fields):
                raise ValueError("replay completion identity differs from the locked claim")
            if current["state"] in {ReplayState.complete.value, ReplayState.failed.value}:
                stored = _strict_json_model(ReplayReceipt, current["replay_json"]).model_copy(
                    update={"claim_token": receipt.claim_token}
                )
                if stored != receipt:
                    raise ValueError("terminal replay completion is immutable")
                occurrence_rows = self._fetchall(
                    """SELECT o.observation_id,x.replay_id,x.source_id,o.source_record_id,
                              x.artifact_checksum,x.row_ordinal,x.mapping_version,x.evidence_scope,
                              o.canonical_fields,o.observed_at
                         FROM public.source_observation_occurrence x
                         JOIN public.source_observation o USING (observation_id)
                        WHERE x.replay_id=%s ORDER BY x.row_ordinal""",
                    (receipt.replay_id,),
                )
                quarantine_rows = self._fetchall(
                    "SELECT * FROM public.source_quarantine WHERE replay_id=%s ORDER BY row_ordinal",
                    (receipt.replay_id,),
                )
                if tuple(
                    _strict_json_model(CanonicalObservation, row) for row in occurrence_rows
                ) != tuple(sorted(observations, key=lambda row: row.row_ordinal)) or tuple(
                    _strict_json_model(QuarantineRecord, row) for row in quarantine_rows
                ) != tuple(sorted(quarantines, key=lambda row: row.row_ordinal)):
                    raise ValueError("terminal replay children conflict with durable state")
                if (
                    checkpoint is not None
                    and self.source_checkpoint(checkpoint.source_id, checkpoint.evidence_scope)
                    != checkpoint
                ):
                    raise ValueError("terminal replay checkpoint conflicts with durable state")
                return stored
            checkpoint_row = self._fetchone(
                """SELECT generation FROM public.source_checkpoint WHERE source_id=%s
                   AND evidence_scope=%s::public.evidence_scope FOR UPDATE""",
                (receipt.source_id, receipt.key.evidence_scope.value),
            )
            generation = checkpoint_row["generation"] if checkpoint_row else 0
            if checkpoint is not None and generation != expected_checkpoint_generation:
                raise ValueError("source checkpoint compare-and-set failed")
            if checkpoint is not None and (
                checkpoint.generation != expected_checkpoint_generation + 1
                or checkpoint.replay_id != claimed.replay_id
                or checkpoint.source_id != claimed.source_id
                or checkpoint.evidence_scope is not claimed.key.evidence_scope
                or checkpoint.artifact_checksum != claimed.key.artifact_checksum
                or checkpoint.effective_cutoff != claimed.key.effective_cutoff
                or checkpoint.schema_fingerprint != receipt.schema_fingerprint
            ):
                raise ValueError("checkpoint provenance does not match the locked replay claim")
            self._conn.execute(
                "SELECT public.source_complete_replay('public',%s,%s,%s,%s,%s)",
                (
                    receipt.claim_token,
                    Jsonb(receipt.model_dump(mode="json")),
                    Jsonb([row.model_dump(mode="json") for row in observations]),
                    Jsonb([row.model_dump(mode="json") for row in quarantines]),
                    Jsonb(checkpoint.model_dump(mode="json")) if checkpoint else None,
                ),
            )
        completed_receipt = self.replay_receipt(receipt.key)
        assert completed_receipt is not None
        return completed_receipt.model_copy(update={"claim_token": receipt.claim_token})

    def complete_replay_chunk(
        self,
        receipt: ReplayReceipt,
        observations: tuple[CanonicalObservation, ...],
        quarantines: tuple[QuarantineRecord, ...],
        *,
        expected_checkpoint_generation: int,
        checkpoint: SourceCheckpoint | None,
    ) -> ReplayReceipt:
        if receipt.input_checkpoint is None or receipt.input_checkpoint.chunk_ordinal < 1:
            raise ValueError("replay chunk requires a durable input checkpoint")
        with self._write("ingest"):
            row = self._fetchone(
                "SELECT public.source_complete_replay_chunk('public',%s,%s,%s,%s,%s,%s) "
                "AS receipt_json",
                (
                    receipt.claim_token,
                    Jsonb(receipt.model_dump(mode="json")),
                    Jsonb([row.model_dump(mode="json") for row in observations]),
                    Jsonb([row.model_dump(mode="json") for row in quarantines]),
                    expected_checkpoint_generation,
                    Jsonb(checkpoint.model_dump(mode="json")) if checkpoint else None,
                ),
            )
        assert row is not None
        stored = _strict_json_model(ReplayReceipt, row["receipt_json"])
        return stored.model_copy(update={"claim_token": receipt.claim_token})

    def source_checkpoint(self, source_id: str, scope: EvidenceScope) -> SourceCheckpoint | None:
        row = self._fetchone(
            """SELECT * FROM public.source_checkpoint WHERE source_id=%s
               AND evidence_scope=%s::public.evidence_scope""",
            (source_id, scope.value),
        )
        return _strict_json_model(SourceCheckpoint, row) if row else None

    def canonical_observation(self, observation_id: str) -> CanonicalObservation | None:
        row = self._fetchone(
            "SELECT * FROM public.source_observation WHERE observation_id=%s", (observation_id,)
        )
        return _strict_json_model(CanonicalObservation, row) if row else None

    def observations_for_source(
        self, source_id: str, scope: EvidenceScope
    ) -> tuple[CanonicalObservation, ...]:
        rows = self._fetchall(
            """SELECT * FROM public.source_observation WHERE source_id=%s
               AND evidence_scope=%s::public.evidence_scope ORDER BY observation_id""",
            (source_id, scope.value),
        )
        return tuple(_strict_json_model(CanonicalObservation, row) for row in rows)

    def observations_for_replay(self, replay_id: str) -> tuple[CanonicalObservation, ...]:
        rows = self._fetchall(
            """SELECT o.observation_id,x.replay_id,x.source_id,o.source_record_id,
                      x.artifact_checksum,x.row_ordinal,x.mapping_version,x.evidence_scope,
                      o.canonical_fields,o.observed_at
                 FROM public.source_observation_occurrence x
                 JOIN public.source_observation o USING (observation_id)
                WHERE x.replay_id=%s ORDER BY x.row_ordinal""",
            (replay_id,),
        )
        return tuple(_strict_json_model(CanonicalObservation, row) for row in rows)

    def source_quarantines_for_replay(self, replay_id: str) -> tuple[QuarantineRecord, ...]:
        rows = self._fetchall(
            "SELECT * FROM public.source_quarantine WHERE replay_id=%s ORDER BY row_ordinal",
            (replay_id,),
        )
        return tuple(_strict_json_model(QuarantineRecord, row) for row in rows)

    def source_health(self, source_id: str, scope: EvidenceScope) -> SourceHealth:
        counts = self._fetchone(
            """SELECT COALESCE(sum(received_count),0)::BIGINT AS received_count,
                      COALESCE(sum(parsed_count),0)::BIGINT AS parsed_count,
                      COALESCE(sum(quarantined_count),0)::BIGINT AS quarantined_count,
                      COALESCE(sum(canonicalized_count),0)::BIGINT AS canonicalized_count
               FROM public.source_replay WHERE source_id=%s
                 AND evidence_scope=%s::public.evidence_scope AND state='complete'""",
            (source_id, scope.value),
        )
        latest_attempt = self._fetchone(
            """SELECT * FROM public.source_replay WHERE source_id=%s
               AND evidence_scope=%s::public.evidence_scope
               ORDER BY COALESCE(completed_at,started_at) DESC LIMIT 1""",
            (source_id, scope.value),
        )
        checkpoint = self.source_checkpoint(source_id, scope)
        latest = (
            self._fetchone(
                "SELECT * FROM public.source_replay WHERE replay_id=%s", (checkpoint.replay_id,)
            )
            if checkpoint
            else None
        )
        artifact = self._fetchone(
            """SELECT completeness FROM public.captured_artifact WHERE source_id=%s
               AND evidence_scope=%s::public.evidence_scope ORDER BY received_at DESC LIMIT 1""",
            (source_id, scope.value),
        )
        profile = (
            self.source_profile(latest["artifact_checksum"], latest["parser_version"])
            if latest
            else None
        )
        last_success = latest["completed_at"] if latest else None
        return SourceHealth(
            source_id=source_id,
            evidence_scope=scope,
            **(counts or {}),
            fill_rates={field.path: field.fill_rate for field in profile.fields} if profile else {},
            lag_seconds=max(0.0, (datetime.now(tz=UTC) - last_success).total_seconds())
            if last_success
            else None,
            schema_fingerprint=latest["schema_fingerprint"] if latest else None,
            completeness=artifact["completeness"] if artifact else "unestablished",
            last_good_checkpoint=checkpoint,
            last_success_at=last_success,
            last_success_ref=latest["replay_id"] if latest else None,
            last_attempt_at=(latest_attempt["completed_at"] or latest_attempt["started_at"])
            if latest_attempt
            else None,
            last_attempt_ref=latest_attempt["replay_id"] if latest_attempt else None,
        )


__all__ = ["SourceChassisRepo"]
