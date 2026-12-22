"""Immutable bootstrap-member research batches and append-only attempt history.

Issue #369 deliberately keeps this ledger separate from ``research_run``.  A research run
records what one model call produced; this surface records why a reviewed roster profile was
scheduled, whether the batch reached it, whether a cache avoided spend, and how a killed batch
resumes.  The result points at ordinary R1/R2 runs rather than copying their evidence.
"""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import ContextManager, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .enums import IdentityStatus, ReviewState
from .ids import HouseholdId, Money, PersonId, ProfileId, RunId
from .person_profile import AwareDatetime

BATCH_SCHEMA_VERSION: Literal["bootstrap-research-batch-v1"] = "bootstrap-research-batch-v1"


class BootstrapBatchKind(StrEnum):
    initial = "initial"
    rerun = "rerun"


class RerunReason(StrEnum):
    """The durable reason a parked profile receives another research attempt."""

    new_anchor = "new_anchor"
    deliberate = "deliberate"
    freshness = "freshness"
    material_change = "material_change"


class BootstrapAttemptOutcome(StrEnum):
    confirmed = "confirmed"
    ambiguous = "ambiguous"
    not_found = "not_found"
    refused = "refused"
    failed = "failed"
    cached = "cached"


class BootstrapResearchBatchProfile(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    ordinal: int = Field(ge=1)
    household_id: HouseholdId
    person_id: PersonId
    profile_id: ProfileId
    anchor_digest: str | None = Field(default=None, pattern=r"^[0-9a-f]{12}$")


class BootstrapResearchBatch(BaseModel):
    """PII-safe immutable execution manifest; names remain in the selection worksheet."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["bootstrap-research-batch-v1"] = BATCH_SCHEMA_VERSION
    batch_id: str = Field(pattern=r"^bootstrap-batch-[0-9a-f]{24}$")
    batch_checksum: str = Field(pattern=r"^[0-9a-f]{64}$")
    kind: BootstrapBatchKind = BootstrapBatchKind.initial
    source_manifest_checksum: str = Field(pattern=r"^[0-9a-f]{64}$")
    source_content_checksum: str = Field(pattern=r"^[0-9a-f]{64}$")
    planned_by: str = Field(min_length=1)
    decision_ref: str = Field(min_length=1)
    reason: RerunReason | None = None
    generation: int = Field(default=0, ge=0)
    profiles: tuple[BootstrapResearchBatchProfile, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _profile_scope_is_unique_and_ordered(self) -> BootstrapResearchBatch:
        ordinals = [row.ordinal for row in self.profiles]
        if ordinals != list(range(1, len(self.profiles) + 1)):
            raise ValueError("bootstrap batch ordinals must be contiguous and one-based")
        profile_ids = [row.profile_id for row in self.profiles]
        if len(profile_ids) != len(set(profile_ids)):
            raise ValueError("bootstrap batch cannot contain a profile twice")
        if self.kind is BootstrapBatchKind.initial:
            if any(row.anchor_digest is not None for row in self.profiles):
                raise ValueError("initial bootstrap batch profiles cannot carry anchor digests")
            if self.reason is not None or self.generation != 0:
                raise ValueError("initial bootstrap batches cannot carry a rerun identity")
        elif any(row.anchor_digest is None for row in self.profiles):
            raise ValueError("rerun bootstrap batch profiles require anchor digests")
        elif self.reason is None and self.generation != 0:
            raise ValueError("legacy rerun batches cannot carry a generation")
        return self


class BootstrapResearchAttemptResult(BaseModel):
    """One immutable terminal observation for a started batch/profile attempt."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    outcome: BootstrapAttemptOutcome
    identity_status: IdentityStatus | None = None
    r1_run_id: RunId | None = None
    r2_run_id: RunId | None = None
    r1_cached: bool = False
    r2_cached: bool = False
    marginal_spend: Money = Field(default=Money(0), ge=0)
    review_state: ReviewState | None = None
    review_reasons: tuple[str, ...] = ()
    failure_type: str | None = None
    completed_at: AwareDatetime

    @model_validator(mode="after")
    def _outcome_shape_is_honest(self) -> BootstrapResearchAttemptResult:
        research_outcomes = {
            BootstrapAttemptOutcome.confirmed,
            BootstrapAttemptOutcome.ambiguous,
            BootstrapAttemptOutcome.not_found,
            BootstrapAttemptOutcome.refused,
            BootstrapAttemptOutcome.cached,
        }
        if self.outcome in research_outcomes and (self.r1_run_id is None or self.r2_run_id is None):
            raise ValueError("a research attempt result requires both R1 and R2 run IDs")
        if self.outcome is BootstrapAttemptOutcome.failed:
            if not self.failure_type:
                raise ValueError("a failed bootstrap attempt requires a stable failure type")
        elif self.failure_type is not None:
            raise ValueError("only a failed bootstrap attempt may carry a failure type")
        if self.outcome is BootstrapAttemptOutcome.cached and not (
            self.r1_cached and self.r2_cached and self.marginal_spend == 0
        ):
            raise ValueError("a cached outcome requires two cache hits and zero marginal spend")
        expected_identity = {
            BootstrapAttemptOutcome.confirmed: IdentityStatus.CONFIRMED,
            BootstrapAttemptOutcome.ambiguous: IdentityStatus.AMBIGUOUS,
            BootstrapAttemptOutcome.not_found: IdentityStatus.NOT_FOUND,
        }.get(self.outcome)
        if expected_identity is not None and self.identity_status is not expected_identity:
            raise ValueError("bootstrap attempt outcome disagrees with identity status")
        return self


class BootstrapResearchAttempt(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    attempt_id: str = Field(pattern=r"^bootstrap-attempt-[0-9a-f]{24}$")
    batch_id: str = Field(pattern=r"^bootstrap-batch-[0-9a-f]{24}$")
    profile_id: ProfileId
    attempt_number: int = Field(ge=1)
    started_at: AwareDatetime
    result: BootstrapResearchAttemptResult | None = None


class BootstrapResearchBatchStore(Protocol):
    def register_bootstrap_research_batch(
        self, batch: BootstrapResearchBatch
    ) -> BootstrapResearchBatch: ...

    def bootstrap_research_batch(self, batch_id: str) -> BootstrapResearchBatch | None: ...

    def start_bootstrap_research_attempt(
        self,
        batch_id: str,
        profile_id: ProfileId,
        *,
        started_at: datetime,
        retry_failed: bool = False,
    ) -> BootstrapResearchAttempt: ...

    def complete_bootstrap_research_attempt(
        self,
        attempt_id: str,
        result: BootstrapResearchAttemptResult,
    ) -> BootstrapResearchAttempt: ...

    def bootstrap_research_attempts(
        self, batch_id: str
    ) -> tuple[BootstrapResearchAttempt, ...]: ...

    def bootstrap_research_spend(self, *, since: datetime) -> dict[HouseholdId, Money]: ...

    def lock_bootstrap_batch(self, batch_id: str) -> ContextManager[None]: ...

    def in_flight_bootstrap_research_attempt(self, profile_id: ProfileId) -> bool: ...


__all__ = [
    "BATCH_SCHEMA_VERSION",
    "BootstrapAttemptOutcome",
    "BootstrapBatchKind",
    "BootstrapResearchAttempt",
    "BootstrapResearchAttemptResult",
    "BootstrapResearchBatch",
    "BootstrapResearchBatchProfile",
    "BootstrapResearchBatchStore",
    "RerunReason",
]
