"""Source-neutral Phase 8.2 receiving contracts.

Raw external rows deliberately do not cross this module. Only immutable receipts,
structural metadata, mapping controls, replay outcomes, and source health do.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from datetime import UTC, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Annotated, Literal, Protocol, runtime_checkable

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StrictBool,
    StrictFloat,
    StrictInt,
    field_validator,
    model_validator,
)

from .timeutil import require_aware


def _microsecond_precision(value: object) -> object:
    if isinstance(value, str) and re.search(r"\.[0-9]{7,}", value):
        raise ValueError("timestamps support at most six fractional digits")
    return value


ContractTimestamp = Annotated[datetime, BeforeValidator(_microsecond_precision)]

_CONTRACT_WHITESPACE = (
    "\u0009\u000a\u000b\u000c\u000d\u0020\u0085\u00a0\u1680"
    "\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a"
    "\u2028\u2029\u202f\u205f\u3000"
)


def _nonblank_text(value: str) -> str:
    if not value or not value.strip(_CONTRACT_WHITESPACE):
        raise ValueError("text must contain a non-whitespace character")
    return value


NonBlankText = Annotated[str, Field(min_length=1), AfterValidator(_nonblank_text)]


class EvidenceScope(StrEnum):
    fixture = "fixture"
    shadow = "shadow"
    production = "production"


class CaptureFormat(StrEnum):
    csv = "csv"
    json = "json"
    ndjson = "ndjson"
    encrypted_file_drop = "encrypted_file_drop"


class QuarantineReason(StrEnum):
    schema_drift = "schema_drift"
    unknown_mapping_version = "unknown_mapping_version"
    invalid_time = "invalid_time"
    missing_identity_key = "missing_identity_key"
    ambiguous_identity = "ambiguous_identity"
    reversal_inconsistency = "reversal_inconsistency"
    prohibited_field = "prohibited_field"
    unparseable_record = "unparseable_record"


class ReplayState(StrEnum):
    running = "running"
    complete = "complete"
    failed = "failed"


class CardinalityBand(StrEnum):
    zero = "zero"
    one = "one"
    few = "few"
    many = "many"
    high = "high"


class CapturedArtifact(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    receipt_id: NonBlankText
    source_id: NonBlankText
    evidence_scope: EvidenceScope
    capture_format: CaptureFormat
    inner_format: CaptureFormat | None = None
    artifact_checksum: str = Field(pattern=r"^[0-9a-f]{64}$")
    byte_count: StrictInt = Field(ge=0)
    vault_path: NonBlankText
    completeness: Literal["complete", "unestablished"]
    received_at: ContractTimestamp

    @field_validator("received_at")
    @classmethod
    def _aware_received_at(cls, value: datetime) -> datetime:
        return require_aware(value)

    @model_validator(mode="after")
    def _inner_format_rule(self) -> CapturedArtifact:
        allowed = {CaptureFormat.csv, CaptureFormat.json, CaptureFormat.ndjson}
        if self.capture_format is CaptureFormat.encrypted_file_drop:
            if self.inner_format not in allowed:
                raise ValueError("encrypted file-drop requires a plaintext inner format")
        elif self.inner_format is not None:
            raise ValueError("inner_format is only valid for encrypted file-drop")
        return self


class FieldProfile(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    path: NonBlankText
    types: tuple[str, ...]
    null_count: StrictInt = Field(ge=0)
    fill_count: StrictInt = Field(ge=0)
    fill_rate: StrictFloat = Field(ge=0, le=1)
    cardinality_band: CardinalityBand
    duplicate_rate: StrictFloat | None = Field(default=None, ge=0, le=1)
    duplicate_rate_lower_bound: StrictFloat | None = Field(default=None, ge=0, le=1)
    duplicate_rate_upper_bound: StrictFloat | None = Field(default=None, ge=0, le=1)
    candidate_key_unique: StrictBool
    time_min: ContractTimestamp | None = None
    time_max: ContractTimestamp | None = None
    redacted_samples: tuple[str, ...] = ()

    @field_validator("time_min", "time_max")
    @classmethod
    def _aware_time(cls, value: datetime | None) -> datetime | None:
        return require_aware(value) if value is not None else None

    @model_validator(mode="after")
    def _duplicate_bounds_are_coherent(self) -> FieldProfile:
        if self.duplicate_rate is not None:
            if self.duplicate_rate_lower_bound is None:
                object.__setattr__(self, "duplicate_rate_lower_bound", self.duplicate_rate)
            if self.duplicate_rate_upper_bound is None:
                object.__setattr__(self, "duplicate_rate_upper_bound", self.duplicate_rate)
        if self.duplicate_rate_lower_bound is None or self.duplicate_rate_upper_bound is None:
            raise ValueError("unknown duplicate rate requires explicit conservative bounds")
        if self.duplicate_rate_lower_bound > self.duplicate_rate_upper_bound:
            raise ValueError("duplicate-rate lower bound exceeds upper bound")
        if self.duplicate_rate is not None and not (
            self.duplicate_rate_lower_bound
            == self.duplicate_rate
            == self.duplicate_rate_upper_bound
        ):
            raise ValueError("exact duplicate rate must equal both bounds")
        return self


class SourceProfile(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    artifact_checksum: str = Field(pattern=r"^[0-9a-f]{64}$")
    parser_version: NonBlankText
    schema_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    row_count: StrictInt = Field(ge=0)
    duplicate_row_rate: StrictFloat | None = Field(default=None, ge=0, le=1)
    duplicate_row_rate_lower_bound: StrictFloat | None = Field(default=None, ge=0, le=1)
    duplicate_row_rate_upper_bound: StrictFloat | None = Field(default=None, ge=0, le=1)
    fields: tuple[FieldProfile, ...]

    @model_validator(mode="after")
    def _duplicate_bounds_are_coherent(self) -> SourceProfile:
        if self.duplicate_row_rate is not None:
            if self.duplicate_row_rate_lower_bound is None:
                object.__setattr__(self, "duplicate_row_rate_lower_bound", self.duplicate_row_rate)
            if self.duplicate_row_rate_upper_bound is None:
                object.__setattr__(self, "duplicate_row_rate_upper_bound", self.duplicate_row_rate)
        if (
            self.duplicate_row_rate_lower_bound is None
            or self.duplicate_row_rate_upper_bound is None
        ):
            raise ValueError("unknown duplicate row rate requires explicit conservative bounds")
        if self.duplicate_row_rate_lower_bound > self.duplicate_row_rate_upper_bound:
            raise ValueError("duplicate-row-rate lower bound exceeds upper bound")
        if self.duplicate_row_rate is not None and not (
            self.duplicate_row_rate_lower_bound
            == self.duplicate_row_rate
            == self.duplicate_row_rate_upper_bound
        ):
            raise ValueError("exact duplicate row rate must equal both bounds")
        return self


class MappingProposal(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    mapping_id: NonBlankText
    source_id: NonBlankText
    evidence_scope: EvidenceScope
    version: NonBlankText
    schema_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    parser_version: NonBlankText
    profile_checksum: str = Field(pattern=r"^[0-9a-f]{64}$")
    fields: dict[str, str | None] = Field(default_factory=dict)
    state_paths: tuple[str, ...] = ()
    product_paths: tuple[str, ...] = ()
    identity_paths: tuple[str, ...] = ()
    time_paths: tuple[str, ...] = ()
    prohibited_paths: tuple[str, ...] = ()
    state_values: dict[str, str] = Field(default_factory=dict)
    product_values: dict[str, str] = Field(default_factory=dict)
    proposal_checksum: str = Field(pattern=r"^[0-9a-f]{64}$")
    proposed_at: ContractTimestamp

    @field_validator("proposed_at")
    @classmethod
    def _aware_proposed_at(cls, value: datetime) -> datetime:
        return require_aware(value)


class MappingApproval(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    approval_id: NonBlankText
    mapping_id: NonBlankText
    expected_proposal_checksum: str = Field(pattern=r"^[0-9a-f]{64}$")
    actor: NonBlankText
    decision_ref: NonBlankText
    approved_at: ContractTimestamp

    @field_validator("approved_at")
    @classmethod
    def _aware_approved_at(cls, value: datetime) -> datetime:
        return require_aware(value)


class MappingApprovalPrincipalPosture(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    principal: str
    mapping_authority_allowed: StrictBool
    runtime_authority_allowed: StrictBool
    activation_authority_allowed: StrictBool


class MappingLint(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    mapping_id: str
    content_checksum: str = Field(pattern=r"^[0-9a-f]{64}$")
    unmapped_fields: tuple[str, ...]
    missing_fields: tuple[str, ...]
    duplicate_targets: dict[str, tuple[str, ...]]
    unmapped_states: tuple[str, ...]
    unmapped_products: tuple[str, ...]
    mapped_fill_rates: dict[str, float]
    quarantine_impact: dict[QuarantineReason, tuple[int, ...]]


class MappingDiff(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    from_mapping_id: str
    to_mapping_id: str
    added: dict[str, str | None]
    removed: dict[str, str | None]
    changed: dict[str, tuple[str | None, str | None]]
    semantic_changes: dict[str, tuple[object, object]]


class ReplayKey(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    source_id: NonBlankText
    mapping_id: NonBlankText
    approved_proposal_checksum: str = Field(pattern=r"^[0-9a-f]{64}$")
    artifact_checksum: str = Field(pattern=r"^[0-9a-f]{64}$")
    parser_version: NonBlankText
    mapping_version: NonBlankText
    effective_cutoff: ContractTimestamp
    evidence_scope: EvidenceScope

    @field_validator("effective_cutoff")
    @classmethod
    def _aware_cutoff(cls, value: datetime) -> datetime:
        return require_aware(value)

    def fingerprint(self) -> str:
        return _length_prefixed_hash(
            self.source_id,
            self.mapping_id,
            self.approved_proposal_checksum,
            self.artifact_checksum,
            self.parser_version,
            self.mapping_version,
            str(_epoch_microseconds(self.effective_cutoff)),
            self.evidence_scope.value,
        )


class QuarantineRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    replay_id: NonBlankText
    row_ordinal: StrictInt = Field(ge=0)
    reason: QuarantineReason
    source_record_token: str | None = Field(default=None, pattern=r"^[0-9a-f]{16}$")
    source_id: NonBlankText
    artifact_checksum: str = Field(pattern=r"^[0-9a-f]{64}$")
    mapping_version: NonBlankText
    evidence_scope: EvidenceScope
    diagnostic: NonBlankText | None = Field(default=None, max_length=2048)

    @model_validator(mode="after")
    def _parser_failure_diagnostic_is_scoped(self) -> QuarantineRecord:
        if self.reason is QuarantineReason.unparseable_record:
            if self.diagnostic is None:
                raise ValueError("unparseable record quarantine requires a redacted diagnostic")
            if self.source_record_token is not None:
                raise ValueError("unparseable record quarantine cannot carry a source token")
        elif self.diagnostic is not None:
            raise ValueError("diagnostic is reserved for unparseable record quarantine")
        return self


class CanonicalObservation(BaseModel):
    """Source-neutral provenance handed to Phase 8.3; never an external raw row."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    observation_id: NonBlankText
    replay_id: NonBlankText
    source_id: NonBlankText
    source_record_id: NonBlankText
    artifact_checksum: str = Field(pattern=r"^[0-9a-f]{64}$")
    row_ordinal: StrictInt = Field(ge=0)
    mapping_version: NonBlankText
    evidence_scope: EvidenceScope
    canonical_fields: dict[str, object]
    observed_at: ContractTimestamp | None = None

    @field_validator("observed_at")
    @classmethod
    def _aware_observed_at(cls, value: datetime | None) -> datetime | None:
        return require_aware(value) if value is not None else None

    @field_validator("canonical_fields")
    @classmethod
    def _canonical_fields_are_json(cls, value: dict[str, object]) -> dict[str, object]:
        canonical_json(value)
        return value


class SourceCheckpoint(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    replay_id: NonBlankText
    source_id: NonBlankText
    evidence_scope: EvidenceScope
    generation: StrictInt = Field(ge=1)
    watermark: NonBlankText
    effective_cutoff: ContractTimestamp
    overlap_start: ContractTimestamp
    artifact_checksum: str = Field(pattern=r"^[0-9a-f]{64}$")
    schema_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    advanced_at: ContractTimestamp

    @field_validator("effective_cutoff", "overlap_start", "advanced_at")
    @classmethod
    def _aware_checkpoint_time(cls, value: datetime) -> datetime:
        return require_aware(value)

    @model_validator(mode="after")
    def _overlap_precedes_cutoff(self) -> SourceCheckpoint:
        if self.overlap_start > self.effective_cutoff:
            raise ValueError("overlap_start must not follow effective_cutoff")
        return self


class ReplayCursor(BaseModel):
    """Durable parser position after a committed logical input record."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    records_read: StrictInt = Field(ge=0)
    byte_offset: StrictInt = Field(ge=0)
    chunk_ordinal: StrictInt = Field(ge=0)


class ReplayReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    replay_id: NonBlankText
    key: ReplayKey
    mapping_id: NonBlankText
    source_id: NonBlankText
    state: ReplayState
    received_count: StrictInt = Field(ge=0)
    parsed_count: StrictInt = Field(ge=0)
    quarantined_count: StrictInt = Field(ge=0)
    canonicalized_count: StrictInt = Field(ge=0)
    deduplicated_count: StrictInt = Field(default=0, ge=0)
    schema_fingerprint: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    started_at: ContractTimestamp
    completed_at: ContractTimestamp | None = None
    lease_expires_at: ContractTimestamp | None = None
    attempt: StrictInt = Field(default=1, ge=1)
    input_checkpoint: ReplayCursor | None = None
    checkpoint_generation: StrictInt = Field(default=0, ge=0)
    claim_token: str | None = Field(
        default=None, pattern=r"^[0-9a-f]{64}$", exclude=True, repr=False
    )

    @field_validator("started_at", "completed_at", "lease_expires_at")
    @classmethod
    def _aware_replay_time(cls, value: datetime | None) -> datetime | None:
        return require_aware(value) if value is not None else None

    @model_validator(mode="after")
    def _receipt_identity_and_terminal_time(self) -> ReplayReceipt:
        if self.source_id != self.key.source_id or self.mapping_id != self.key.mapping_id:
            raise ValueError("replay receipt identity must match its replay key")
        if (self.state is ReplayState.complete) != (self.completed_at is not None):
            raise ValueError("only a complete replay has a completion time")
        if (
            self.input_checkpoint is not None
            and self.input_checkpoint.records_read != self.received_count
        ):
            raise ValueError("replay input checkpoint must equal the received count")
        return self


class SourceHealth(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    source_id: NonBlankText
    evidence_scope: EvidenceScope
    received_count: int = Field(ge=0)
    parsed_count: int = Field(ge=0)
    quarantined_count: int = Field(ge=0)
    canonicalized_count: int = Field(ge=0)
    fill_rates: dict[str, float]
    lag_seconds: float | None = Field(default=None, ge=0)
    schema_fingerprint: str | None = None
    completeness: Literal["complete", "unestablished"]
    last_good_checkpoint: SourceCheckpoint | None = None
    last_success_at: datetime | None = None
    last_success_ref: str | None = None
    last_attempt_at: datetime | None = None
    last_attempt_ref: str | None = None


def mapping_checksum(document: dict[str, object]) -> str:
    return hashlib.sha256(canonical_json(document).encode()).hexdigest()


def mapping_proposal_checksum(proposal: MappingProposal) -> str:
    """Recompute the checksum over the editable semantic mapping document."""

    return mapping_checksum(
        {
            "source_id": proposal.source_id,
            "evidence_scope": proposal.evidence_scope.value,
            "version": proposal.version,
            "schema_fingerprint": proposal.schema_fingerprint,
            "parser_version": proposal.parser_version,
            "profile_checksum": proposal.profile_checksum,
            "fields": proposal.fields,
            "state_paths": list(proposal.state_paths),
            "product_paths": list(proposal.product_paths),
            "identity_paths": list(proposal.identity_paths),
            "time_paths": list(proposal.time_paths),
            "prohibited_paths": list(proposal.prohibited_paths),
            "state_values": proposal.state_values,
            "product_values": proposal.product_values,
        }
    )


def source_profile_checksum(profile: SourceProfile) -> str:
    return hashlib.sha256(
        canonical_json(
            [
                {"path": field.path, "types": list(field.types)}
                for field in sorted(profile.fields, key=lambda row: row.path)
            ]
        ).encode()
    ).hexdigest()


def _canonical_number(value: int | float) -> str:
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError("canonical JSON forbids non-finite numbers")
    number = Decimal(str(value))
    if number.is_zero():
        return "0"
    rendered = format(number, "f")
    if "." in rendered:
        rendered = rendered.rstrip("0").rstrip(".")
    return rendered


def canonical_json(value: object) -> str:
    """Canonical JSON shared with PostgreSQL integrity and identity functions.

    Numbers use finite fixed decimal notation and collapse signed zero; object keys use
    Unicode/code-point order, which is identical to UTF-8 byte order for valid JSON text.
    """

    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return _canonical_number(value)
    if isinstance(value, str):
        if "\x00" in value:
            raise ValueError(
                "canonical JSON forbids U+0000 because PostgreSQL JSONB cannot store it"
            )
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    if isinstance(value, (list, tuple)):
        return "[" + ",".join(canonical_json(item) for item in value) + "]"
    if isinstance(value, dict):
        if not all(isinstance(key, str) for key in value):
            raise ValueError("canonical JSON object keys must be strings")
        return (
            "{"
            + ",".join(
                f"{canonical_json(key)}:{canonical_json(value[key])}" for key in sorted(value)
            )
            + "}"
        )
    raise ValueError(f"unsupported canonical JSON value type: {type(value).__name__}")


def _epoch_microseconds(value: datetime) -> int:
    utc = value.astimezone(UTC)
    epoch = datetime(1970, 1, 1, tzinfo=UTC)
    delta = utc - epoch
    return (delta.days * 86_400 + delta.seconds) * 1_000_000 + delta.microseconds


def _length_prefixed_hash(*parts: str) -> str:
    document = "".join(f"{len(part.encode('utf-8'))}:{part};" for part in parts)
    return hashlib.sha256(document.encode()).hexdigest()


def observation_identity(
    *,
    source_id: str,
    evidence_scope: EvidenceScope,
    source_record_id: str,
    mapping_version: str,
    canonical_fields: dict[str, object],
    observed_at: datetime | None,
) -> str:
    canonical = canonical_json(canonical_fields)
    observed = "-" if observed_at is None else str(_epoch_microseconds(observed_at))
    return "observation-" + _length_prefixed_hash(
        source_id,
        evidence_scope.value,
        source_record_id,
        mapping_version,
        observed,
        canonical,
    )


@runtime_checkable
class SourceChassisStore(Protocol):
    def mapping_approval_target_identity(self) -> tuple[str, str, int | None]: ...
    def mapping_approval_principal_posture(self) -> MappingApprovalPrincipalPosture: ...
    def require_mapping_approver(self) -> None: ...
    def record_captured_artifact(self, artifact: CapturedArtifact) -> CapturedArtifact: ...
    def captured_artifact(self, receipt_id: str) -> CapturedArtifact | None: ...
    def captured_artifact_by_checksum(
        self, source_id: str, scope: EvidenceScope, checksum: str
    ) -> CapturedArtifact | None: ...
    def captured_artifact_any_scope(
        self, source_id: str, checksum: str
    ) -> CapturedArtifact | None: ...
    def record_profile(self, profile: SourceProfile) -> SourceProfile: ...
    def source_profile(
        self, artifact_checksum: str, parser_version: str
    ) -> SourceProfile | None: ...
    def propose_mapping(self, proposal: MappingProposal) -> MappingProposal: ...
    def approve_mapping(self, approval: MappingApproval) -> MappingApproval: ...
    def mapping_proposal(self, mapping_id: str) -> MappingProposal | None: ...
    def mapping_approval(self, mapping_id: str) -> MappingApproval | None: ...
    def claim_replay(self, receipt: ReplayReceipt) -> ReplayReceipt: ...
    def replay_receipt(self, key: ReplayKey) -> ReplayReceipt | None: ...
    def replay_receipt_by_id(self, replay_id: str) -> ReplayReceipt | None: ...
    def complete_replay(
        self,
        receipt: ReplayReceipt,
        observations: tuple[CanonicalObservation, ...],
        quarantines: tuple[QuarantineRecord, ...],
        *,
        expected_checkpoint_generation: int,
        checkpoint: SourceCheckpoint | None,
    ) -> ReplayReceipt: ...
    def complete_replay_chunk(
        self,
        receipt: ReplayReceipt,
        observations: tuple[CanonicalObservation, ...],
        quarantines: tuple[QuarantineRecord, ...],
        *,
        expected_checkpoint_generation: int,
        checkpoint: SourceCheckpoint | None,
    ) -> ReplayReceipt: ...
    def source_checkpoint(
        self, source_id: str, scope: EvidenceScope
    ) -> SourceCheckpoint | None: ...
    def canonical_observation(self, observation_id: str) -> CanonicalObservation | None: ...
    def observations_for_source(
        self, source_id: str, scope: EvidenceScope
    ) -> tuple[CanonicalObservation, ...]: ...
    def observations_for_replay(self, replay_id: str) -> tuple[CanonicalObservation, ...]: ...
    def source_quarantines_for_replay(self, replay_id: str) -> tuple[QuarantineRecord, ...]: ...
    def source_health(self, source_id: str, scope: EvidenceScope) -> SourceHealth: ...


__all__ = [name for name in globals() if not name.startswith("_") and name != "Literal"]
