"""Immutable source-record identity and explicit person-merge evidence.

Identity is a decision over durable source records, never an incidental consequence of a
derived name key.  These models are additive Phase 7.4 contracts; operator resolution is
intentionally deferred to Phase 7.5.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .enums import IdentitySourceKind, MergeDecisionMethod
from .ids import PersonId


class SourceRecordRef(BaseModel):
    """An immutable upstream record identity plus its observed payload fingerprint."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    source_kind: IdentitySourceKind
    upstream_id: str = Field(min_length=1)
    observed_at: datetime
    payload_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")

    @field_validator("observed_at")
    @classmethod
    def _observed_at_is_aware(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("source-record observed_at must be timezone-aware")
        return value


ComparedFields = dict[str, tuple[str | None, str | None]]


class IdentityHold(BaseModel):
    """An unresolved conflict between two separately persisted candidate people."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    hold_id: str = Field(min_length=1)
    existing_person_id: PersonId
    incoming_person_id: PersonId
    conflicting_fields: ComparedFields
    created_at: datetime
    status: Literal["open", "closed"] = "open"
    closed_at: datetime | None = None
    closed_by: str | None = None
    resolution_reason: str | None = None

    @field_validator("created_at")
    @classmethod
    def _created_at_is_aware(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("identity-hold created_at must be timezone-aware")
        return value

    @model_validator(mode="after")
    def _closed_holds_name_the_operator_reason(self) -> IdentityHold:
        if self.status == "open" and any((self.closed_at, self.closed_by, self.resolution_reason)):
            raise ValueError("an open identity hold cannot carry closure metadata")
        if self.status == "closed" and (
            self.closed_at is None or not self.closed_by or not self.resolution_reason
        ):
            raise ValueError("a closed identity hold needs closure time, operator, and reason")
        return self


class MergeDecision(BaseModel):
    """Evidence for an allowed attachment; no merge is ever an unrecorded side effect."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    person_id: PersonId
    attached_source: SourceRecordRef
    method: MergeDecisionMethod
    compared_fields: ComparedFields
    decided_at: datetime
    decided_by: str = Field(min_length=1)
    #: Phase 7.5 operator repairs must name a human reason.  Source-resolution decisions
    #: remain valid with this field absent so the Phase 7.4 contract stays additive.
    reason: str | None = Field(default=None, min_length=1)

    @field_validator("decided_at")
    @classmethod
    def _decided_at_is_aware(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("merge-decision decided_at must be timezone-aware")
        return value


class IdentityRepairResult(BaseModel):
    """A dry-run/apply report for an operator merge or source-traceable split.

    This is deliberately a report, not mutable state: the durable evidence is held by the
    append-only identity repair tables and the existing source/decision provenance.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    action: Literal["merge", "split"]
    applied: bool
    idempotent: bool = False
    primary_person_id: PersonId
    secondary_person_id: PersonId | None = None
    household_id: str | None = None
    moved_sources: tuple[str, ...] = ()
    moved_fact_ids: tuple[str, ...] = ()
    moved_slots: tuple[str, ...] = ()
    mixed_provenance_fact_ids: tuple[str, ...] = ()
    refusal: str | None = None
    #: ADR-0024 slice 3.  Absent unless the operator supplied a disposition reference *and*
    #: a profile was actually involved, so a repair in an unprofiled household reports
    #: exactly what it reported before.  The successor is deterministic, which is what lets
    #: a plan name it before it exists and a retry be a no-op.
    superseded_profile_id: str | None = None
    successor_profile_id: str | None = None
    reprojected_household_ids: tuple[str, ...] = ()
    restored_slots: tuple[str, ...] = ()
    restoration_conflicts: tuple[str, ...] = ()


__all__ = [
    "ComparedFields",
    "IdentityHold",
    "IdentityRepairResult",
    "MergeDecision",
    "SourceRecordRef",
]
