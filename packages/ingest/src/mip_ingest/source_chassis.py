"""Offline coordinator for capture, profile, mapping, replay, and health."""

from __future__ import annotations

import hashlib
import hmac
import os
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from cryptography.fernet import Fernet, InvalidToken

from mip_contracts.source_chassis import (
    CanonicalObservation,
    CapturedArtifact,
    CaptureFormat,
    EvidenceScope,
    MappingApproval,
    MappingProposal,
    QuarantineReason,
    QuarantineRecord,
    ReplayCursor,
    ReplayKey,
    ReplayReceipt,
    ReplayState,
    SourceChassisStore,
    SourceCheckpoint,
    SourceProfile,
    mapping_proposal_checksum,
    observation_identity,
    source_profile_checksum,
)

from .source_mapping import MAPPING_TOKEN_KEY_ENV, mapping_value_token
from .source_profile import parser_version_for_bounds, profile_rows
from .source_raw import (
    DEFAULT_STREAM_BOUNDS,
    RawRow,
    RecordFailure,
    RecordOutcome,
    SourceRecordError,
    StreamBounds,
    StreamCheckpoint,
    iter_stream_events,
)
from .vault import Vault

FILE_DROP_KEY_ENV = "MIP_FILE_DROP_KEY"


class FileDropKeyError(RuntimeError):
    pass


def _drop_fernet(key: str | bytes | None = None) -> Fernet:
    raw = key if key is not None else os.getenv(FILE_DROP_KEY_ENV)
    if raw is None or raw == "":
        raise FileDropKeyError(
            f"no encrypted file-drop key: set {FILE_DROP_KEY_ENV}; it is distinct from MIP_VAULT_KEY"
        )
    encoded = raw.encode("ascii") if isinstance(raw, str) else raw
    try:
        return Fernet(encoded)
    except (TypeError, ValueError) as exc:
        raise FileDropKeyError(f"invalid Fernet key in {FILE_DROP_KEY_ENV}") from exc


def decrypt_file_drop(payload: bytes, *, key: str | bytes | None = None) -> bytes:
    try:
        return _drop_fernet(key).decrypt(payload)
    except InvalidToken as exc:
        raise FileDropKeyError("encrypted file-drop cannot be authenticated") from exc


class CaptureService:
    def __init__(self, *, vault: Vault, store: SourceChassisStore) -> None:
        self.vault = vault
        self.store = store

    def capture(
        self,
        payload: bytes,
        *,
        source_id: str,
        filename: str,
        format_: CaptureFormat,
        evidence_scope: EvidenceScope,
        completeness: str = "unestablished",
        inner_format: CaptureFormat | None = None,
        received_at: datetime | None = None,
    ) -> CapturedArtifact:
        at = received_at or datetime.now(tz=UTC)
        allowed_inner = {CaptureFormat.csv, CaptureFormat.json, CaptureFormat.ndjson}
        if at.tzinfo is None or at.utcoffset() is None:
            raise ValueError("received_at must include a timezone")
        if completeness not in {"complete", "unestablished"}:
            raise ValueError("unsupported completeness declaration")
        if format_ is CaptureFormat.encrypted_file_drop and inner_format not in allowed_inner:
            raise ValueError("encrypted file-drop requires a plaintext inner format")
        if format_ is not CaptureFormat.encrypted_file_drop and inner_format is not None:
            raise ValueError("inner_format is only valid for encrypted file-drop")
        checksum = hashlib.sha256(payload).hexdigest()
        cross_scope = self.store.captured_artifact_any_scope(source_id, checksum)
        if cross_scope is not None and cross_scope.evidence_scope is not evidence_scope:
            raise ValueError("captured artifact cannot be relabeled across evidence scopes")
        existing = self.store.captured_artifact_by_checksum(source_id, evidence_scope, checksum)
        if existing is not None:
            if self.vault.read(existing.vault_path) != payload:
                raise RuntimeError(
                    "captured artifact checksum conflicts with immutable vault bytes"
                )
            return existing
        vault_path = self.vault.store(payload, source_id=source_id, filename=filename, at=at)
        artifact = CapturedArtifact(
            receipt_id=f"capture-{uuid4()}",
            source_id=source_id,
            evidence_scope=evidence_scope,
            capture_format=format_,
            inner_format=inner_format,
            artifact_checksum=checksum,
            byte_count=len(payload),
            vault_path=vault_path,
            completeness=completeness,
            received_at=at,
        )
        return self.store.record_captured_artifact(artifact)

    def plaintext(
        self, artifact: CapturedArtifact, *, file_drop_key: str | bytes | None = None
    ) -> bytes:
        delivered = self.vault.read(artifact.vault_path)
        if hashlib.sha256(delivered).hexdigest() != artifact.artifact_checksum:
            raise RuntimeError("captured artifact checksum mismatch")
        if artifact.capture_format is CaptureFormat.encrypted_file_drop:
            drop_raw = (
                file_drop_key if file_drop_key is not None else os.getenv("MIP_FILE_DROP_KEY")
            )
            vault_raw = (
                self.vault._key if self.vault._key is not None else os.getenv("MIP_VAULT_KEY")
            )
            if drop_raw is not None and vault_raw is not None:
                drop_bytes = drop_raw.encode() if isinstance(drop_raw, str) else drop_raw
                vault_bytes = vault_raw.encode() if isinstance(vault_raw, str) else vault_raw
                if hmac.compare_digest(drop_bytes, vault_bytes):
                    raise FileDropKeyError(
                        "encrypted file-drop key must be distinct from vault key"
                    )
            return decrypt_file_drop(delivered, key=file_drop_key)
        return delivered

    def rows(
        self,
        artifact: CapturedArtifact,
        *,
        file_drop_key: str | bytes | None = None,
        bounds: StreamBounds = DEFAULT_STREAM_BOUNDS,
    ) -> Iterable[RawRow]:
        """Yield valid rows and raise with the complete diagnostic on a failed record.

        Vault artifacts use authenticated Fernet snapshots, whose current format must be
        authenticated in full before plaintext is released. The downstream parser is
        per-record bounded, but replacing that cryptographic snapshot format is outside the
        streaming-reader contract.
        """

        for outcome in self.events(
            artifact,
            file_drop_key=file_drop_key,
            bounds=bounds,
        ):
            if isinstance(outcome, RecordFailure):
                raise SourceRecordError(outcome)
            if isinstance(outcome, StreamCheckpoint):
                continue
            yield outcome

    def events(
        self,
        artifact: CapturedArtifact,
        *,
        file_drop_key: str | bytes | None = None,
        bounds: StreamBounds = DEFAULT_STREAM_BOUNDS,
        resume_from: ReplayCursor | None = None,
    ) -> Iterable[RecordOutcome | StreamCheckpoint]:
        """Yield every parsed outcome and deterministic durable parser checkpoint."""

        format_ = artifact.inner_format or artifact.capture_format
        stream_checkpoint = (
            StreamCheckpoint(
                records_read=resume_from.records_read,
                byte_offset=resume_from.byte_offset,
                chunk_ordinal=resume_from.chunk_ordinal,
            )
            if resume_from is not None
            else None
        )
        return iter_stream_events(
            self.plaintext(artifact, file_drop_key=file_drop_key),
            format_,
            bounds=bounds,
            resume_from=stream_checkpoint,
        )

    def profile(
        self,
        artifact: CapturedArtifact,
        *,
        file_drop_key: str | bytes | None = None,
        bounds: StreamBounds = DEFAULT_STREAM_BOUNDS,
    ) -> SourceProfile:
        # A cached success under wider bounds must not bypass a stricter parser, and a
        # custom permissive profile must not populate the default parser's cache key.
        parser_version = parser_version_for_bounds(bounds)
        existing = self.store.source_profile(artifact.artifact_checksum, parser_version)
        if existing is not None:
            return existing
        valid_rows = (
            event
            for event in self.events(
                artifact,
                file_drop_key=file_drop_key,
                bounds=bounds,
            )
            if not isinstance(event, (RecordFailure, StreamCheckpoint))
        )
        profile = profile_rows(
            valid_rows,
            artifact_checksum=artifact.artifact_checksum,
            parser_version=parser_version,
        )
        return self.store.record_profile(profile)


def approve_mapping(
    store: SourceChassisStore,
    proposal: MappingProposal,
    *,
    actor: str,
    decision_ref: str,
    expected_proposal_checksum: str,
    now: datetime | None = None,
) -> MappingApproval:
    if proposal.proposal_checksum != expected_proposal_checksum:
        raise ValueError("proposal checksum changed; approval refused")
    return store.approve_mapping(
        MappingApproval(
            approval_id=f"mapping-approval-{uuid4()}",
            mapping_id=proposal.mapping_id,
            expected_proposal_checksum=expected_proposal_checksum,
            actor=actor,
            decision_ref=decision_ref,
            approved_at=now or datetime.now(tz=UTC),
        )
    )


def _record_id(row: RawRow, mapping: MappingProposal) -> str | None:
    values = [
        str(row[path]).strip() for path in mapping.identity_paths if row.get(path) not in (None, "")
    ]
    return "|".join(values) if values else None


def _parse_observed_at(row: RawRow, mapping: MappingProposal) -> datetime | None:
    values = [row.get(path) for path in mapping.time_paths if row.get(path) not in (None, "")]
    if not values:
        return None
    parsed = datetime.fromisoformat(str(values[0]).replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("time lacks timezone")
    return parsed.astimezone(UTC)


def _canonical_fields(
    row: RawRow, mapping: MappingProposal, *, token_key: bytes | None
) -> tuple[dict[str, object], bool]:
    canonical = {
        target: row[path]
        for path, target in mapping.fields.items()
        if target is not None and row.get(path) is not None
    }
    unknown_value = False
    for paths, values in (
        (mapping.state_paths, mapping.state_values),
        (mapping.product_paths, mapping.product_values),
    ):
        for path in paths:
            if row.get(path) in (None, "", []):
                continue
            if token_key is None:
                raise ValueError(f"{MAPPING_TOKEN_KEY_ENV} is required for mapped source values")
            mapped = values.get(mapping_value_token(row[path], key=token_key))
            if mapped is None:
                unknown_value = True
                continue
            target = mapping.fields.get(path)
            if target is not None:
                canonical[target] = mapped
    return canonical, unknown_value


class ReplayService:
    """Deterministic replay without identity resolution or production effect ports."""

    def __init__(self, *, capture: CaptureService, store: SourceChassisStore) -> None:
        self.capture = capture
        self.store = store

    def replay(
        self,
        artifact: CapturedArtifact,
        *,
        mapping: MappingProposal,
        effective_cutoff: datetime,
        watermark: str,
        overlap: timedelta = timedelta(0),
        expected_checkpoint_generation: int = 0,
        file_drop_key: str | bytes | None = None,
        mapping_token_key: bytes | None = None,
        bounds: StreamBounds = DEFAULT_STREAM_BOUNDS,
    ) -> ReplayReceipt:
        stored = self.store.mapping_proposal(mapping.mapping_id)
        if stored is None:
            # A checksum-valid unknown mapping is recorded as an explicitly inert draft so
            # the replay can produce durable, full-row ``unknown_mapping_version`` evidence.
            # This never implies approval and immutable version conflicts still refuse.
            if mapping_proposal_checksum(mapping) != mapping.proposal_checksum:
                raise ValueError("unknown mapping proposal semantic checksum is invalid")
            stored = self.store.propose_mapping(mapping)
        stored_checksum = mapping_proposal_checksum(stored)
        if stored_checksum != stored.proposal_checksum:
            raise ValueError("stored mapping proposal semantic checksum is invalid")
        if mapping != stored:
            raise ValueError("caller mapping differs from the immutable stored proposal")
        parser_version = parser_version_for_bounds(bounds)
        if (
            stored.source_id != artifact.source_id
            or stored.evidence_scope is not artifact.evidence_scope
            or stored.parser_version != parser_version
        ):
            raise ValueError("mapping source, scope, or parser provenance mismatch")
        profile = self.store.source_profile(artifact.artifact_checksum, parser_version)
        if profile is None:
            raise ValueError("replay requires a previously persisted structural profile")
        if (
            stored.schema_fingerprint != profile.schema_fingerprint
            or stored.profile_checksum != source_profile_checksum(profile)
        ):
            mapping_approved = False
        else:
            approval = self.store.mapping_approval(stored.mapping_id)
            mapping_approved = (
                approval is not None and approval.expected_proposal_checksum == stored_checksum
            )
        resolved_mapping_token_key = mapping_token_key
        if mapping_approved and (stored.state_paths or stored.product_paths):
            if resolved_mapping_token_key is None:
                resolved_mapping_token_key = os.getenv("MIP_MAPPING_TOKEN_KEY", "").encode()
            if len(resolved_mapping_token_key) < 32:
                raise ValueError(f"{MAPPING_TOKEN_KEY_ENV} must contain at least 32 bytes")
        key = ReplayKey(
            source_id=artifact.source_id,
            mapping_id=stored.mapping_id,
            approved_proposal_checksum=stored_checksum,
            artifact_checksum=artifact.artifact_checksum,
            parser_version=parser_version,
            mapping_version=stored.version,
            effective_cutoff=effective_cutoff,
            evidence_scope=artifact.evidence_scope,
        )
        existing = self.store.replay_receipt(key)
        if existing is not None and existing.state is ReplayState.complete:
            return existing
        now = datetime.now(tz=UTC)
        claimed = self.store.claim_replay(
            ReplayReceipt(
                replay_id=f"replay-{uuid4()}",
                key=key,
                mapping_id=stored.mapping_id,
                source_id=artifact.source_id,
                state=ReplayState.running,
                received_count=0,
                parsed_count=0,
                quarantined_count=0,
                canonicalized_count=0,
                schema_fingerprint=profile.schema_fingerprint,
                started_at=now,
                lease_expires_at=now + timedelta(minutes=15),
                checkpoint_generation=expected_checkpoint_generation,
                claim_token=uuid4().hex + uuid4().hex,
            )
        )
        if claimed.state is ReplayState.complete:
            return claimed
        quarantine_salt = os.urandom(32)
        drift = stored.schema_fingerprint != profile.schema_fingerprint
        quarantines: list[QuarantineRecord] = []
        observations: list[CanonicalObservation] = []
        parsed_in_chunk = 0
        pending_checkpoint: StreamCheckpoint | None = None

        def quarantine_record(
            *,
            ordinal: int,
            reason: QuarantineReason,
            source_record_id: str | None = None,
            diagnostic: str | None = None,
        ) -> QuarantineRecord:
            return QuarantineRecord(
                replay_id=claimed.replay_id,
                row_ordinal=ordinal,
                reason=reason,
                source_id=artifact.source_id,
                artifact_checksum=artifact.artifact_checksum,
                mapping_version=stored.version,
                evidence_scope=artifact.evidence_scope,
                diagnostic=diagnostic,
                source_record_token=(
                    hmac.new(
                        quarantine_salt,
                        source_record_id.encode(),
                        hashlib.sha256,
                    ).hexdigest()[:16]
                    if source_record_id
                    else None
                ),
            )

        def commit_chunk(stream_checkpoint: StreamCheckpoint, *, terminal: bool) -> None:
            nonlocal claimed, observations, quarantines, parsed_in_chunk
            cursor = ReplayCursor(
                records_read=stream_checkpoint.records_read,
                byte_offset=stream_checkpoint.byte_offset,
                chunk_ordinal=stream_checkpoint.chunk_ordinal,
            )
            commit_time = datetime.now(tz=UTC)
            source_checkpoint = None
            checkpoint_generation = claimed.checkpoint_generation
            if terminal and not drift and mapping_approved:
                checkpoint_generation += 1
                source_checkpoint = SourceCheckpoint(
                    replay_id=claimed.replay_id,
                    source_id=artifact.source_id,
                    evidence_scope=artifact.evidence_scope,
                    generation=checkpoint_generation,
                    watermark=watermark,
                    effective_cutoff=effective_cutoff,
                    overlap_start=effective_cutoff - overlap,
                    artifact_checksum=artifact.artifact_checksum,
                    schema_fingerprint=profile.schema_fingerprint,
                    advanced_at=commit_time,
                )
            target = claimed.model_copy(
                update={
                    "state": ReplayState.complete if terminal else ReplayState.running,
                    "received_count": cursor.records_read,
                    "parsed_count": claimed.parsed_count + parsed_in_chunk,
                    "quarantined_count": claimed.quarantined_count + len(quarantines),
                    "canonicalized_count": claimed.canonicalized_count + len(observations),
                    "input_checkpoint": cursor,
                    "checkpoint_generation": checkpoint_generation,
                    "completed_at": commit_time if terminal else None,
                    "lease_expires_at": commit_time + timedelta(minutes=15),
                }
            )
            claimed = self.store.complete_replay_chunk(
                target,
                tuple(observations),
                tuple(quarantines),
                expected_checkpoint_generation=claimed.checkpoint_generation,
                checkpoint=source_checkpoint,
            )
            observations = []
            quarantines = []
            parsed_in_chunk = 0

        events = self.capture.events(
            artifact,
            file_drop_key=file_drop_key,
            bounds=bounds,
            resume_from=claimed.input_checkpoint,
        )
        for event in events:
            if pending_checkpoint is not None:
                commit_chunk(pending_checkpoint, terminal=False)
                pending_checkpoint = None
            if isinstance(event, StreamCheckpoint):
                if event.records_read != claimed.received_count + len(observations) + len(
                    quarantines
                ):
                    raise ValueError("parser checkpoint does not cover pending replay input")
                pending_checkpoint = event
                continue
            ordinal = claimed.received_count + len(observations) + len(quarantines)
            if isinstance(event, RecordFailure):
                if event.ordinal != ordinal + 1:
                    raise ValueError("parser record ordinal is not contiguous")
                quarantines.append(
                    quarantine_record(
                        ordinal=ordinal,
                        reason=QuarantineReason.unparseable_record,
                        diagnostic=(f"{event.kind} at byte {event.byte_offset}: {event.detail}"),
                    )
                )
                continue
            row = event
            parsed_in_chunk += 1
            reason: QuarantineReason | None = None
            if drift:
                reason = QuarantineReason.schema_drift
            elif not mapping_approved:
                reason = QuarantineReason.unknown_mapping_version
            elif any(row.get(path) not in (None, "", []) for path in stored.prohibited_paths):
                reason = QuarantineReason.prohibited_field
            source_record_id = _record_id(row, stored)
            if reason is None and source_record_id is None:
                reason = QuarantineReason.missing_identity_key
            observed_at: datetime | None = None
            if reason is None:
                try:
                    observed_at = _parse_observed_at(row, stored)
                    if observed_at is not None and observed_at > effective_cutoff:
                        raise ValueError("time follows effective cutoff")
                except (TypeError, ValueError):
                    reason = QuarantineReason.invalid_time
            if reason is not None:
                quarantines.append(
                    quarantine_record(
                        ordinal=ordinal,
                        reason=reason,
                        source_record_id=source_record_id,
                    )
                )
                continue
            canonical, unknown_value = _canonical_fields(
                row, stored, token_key=resolved_mapping_token_key
            )
            if unknown_value:
                quarantines.append(
                    quarantine_record(
                        ordinal=ordinal,
                        reason=QuarantineReason.unknown_mapping_version,
                        source_record_id=source_record_id,
                    )
                )
                continue
            observation = CanonicalObservation(
                observation_id=observation_identity(
                    source_id=artifact.source_id,
                    evidence_scope=artifact.evidence_scope,
                    source_record_id=source_record_id or "",
                    mapping_version=stored.version,
                    canonical_fields=canonical,
                    observed_at=observed_at,
                ),
                replay_id=claimed.replay_id,
                source_id=artifact.source_id,
                source_record_id=source_record_id or "",
                artifact_checksum=artifact.artifact_checksum,
                row_ordinal=ordinal,
                mapping_version=stored.version,
                evidence_scope=artifact.evidence_scope,
                canonical_fields=canonical,
                observed_at=observed_at,
            )
            observations.append(observation)
        if pending_checkpoint is None:
            raise RuntimeError("parser ended without a durable input checkpoint")
        commit_chunk(pending_checkpoint, terminal=True)
        return claimed


__all__ = [
    "CaptureService",
    "FILE_DROP_KEY_ENV",
    "FileDropKeyError",
    "ReplayService",
    "approve_mapping",
    "decrypt_file_drop",
]
