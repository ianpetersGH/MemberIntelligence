"""Digest inputs (Architecture C.13).

Owned by ``assembler`` and consumed only by itself; frozen because ``backtest`` and the
test suites replay it. ``assembler`` owns selection and ordering; ``scoring`` owns numbers
only (Architecture E.7).
"""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field, StrictInt, model_validator

from .assessment import HouseholdAssessment
from .connection_projection import NamedConnection
from .domain import DialValue, ScoreRow
from .enums import (
    AgeLabel,
    DevelopmentClass,
    DossierEmphasis,
    MemberFollowerSignalCategory,
    TimeBasis,
)
from .ids import HouseholdId
from .ingest import DateRange
from .learning import ExplorationPlan
from .person_profile import HouseholdProjection, ProfileContribution
from .render import FamilyContextLine, RenderDoc


class HouseholdCompositionMarker(StrEnum):
    """Compact, presentation-only profile contribution marker (Issue #283 ruling)."""

    one_strong = "one_strong"
    both_moderate = "both_moderate"


class CapacityBandEvidence(BaseModel):
    """One admitted C17 band carried into cohort ordering without a scalar projection.

    Bounds are strict integers because the financial producer persists currency in minor
    units.  Incomplete bands remain representable: the cohort policy treats them as
    incomparable instead of guessing the missing endpoint.  ``measurement_ref`` is audit
    identity only and is never an evidence tie-break.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    measurement_ref: str = Field(min_length=1)
    band_low_minor_units: StrictInt | None = Field(default=None, ge=0)
    band_high_minor_units: StrictInt | None = Field(default=None, ge=0)
    currency: str | None = Field(default=None, min_length=1)

    @model_validator(mode="after")
    def _ordered_bounds(self) -> "CapacityBandEvidence":
        if (
            self.band_low_minor_units is not None
            and self.band_high_minor_units is not None
            and self.band_low_minor_units > self.band_high_minor_units
        ):
            raise ValueError("capacity band low bound must not exceed high bound")
        return self


class ScoredRecordView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    household: HouseholdId
    label: str
    score: ScoreRow
    assessment: HouseholdAssessment | None = None
    #: One line, plain language, from reason codes. Never a recommended action (F7.5).
    why_surfaced: list[str] = Field(default_factory=list)
    family_context: list[FamilyContextLine] = Field(default_factory=list)
    #: The household-derived surface owns the completeness floor after #283.  It defaults
    #: absent so every pre-profile digest record keeps its signed/byte-compatible score
    #: reading, while a profiled household cannot accidentally use a per-person denominator.
    household_projection: HouseholdProjection | None = None
    profile_contributions: tuple[ProfileContribution, ...] = ()
    #: Compact presentation-only descriptor ruled for #283.  It carries no score and does
    #: not alter the ranking; #259 remains the only place a multi-profile bonus can enter.
    composition_marker: HouseholdCompositionMarker | None = None
    #: The single, deterministic member connection selected for the compact digest row.
    #: The full, sourced list belongs to the household dossier (#450 S6).
    connection: NamedConnection | None = None
    #: Raw, admitted C17 evidence.  The assembler may use it only through the versioned
    #: interval-native cohort order; it never becomes ``fit`` or a normalized dimension.
    capacity_bands: tuple[CapacityBandEvidence, ...] = ()

    @property
    def household_completeness(self) -> float:
        return (
            self.household_projection.completeness
            if self.household_projection is not None
            else self.score.completeness
        )


class AlertSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")

    event_id: str
    person_label: str
    pushed_at: datetime
    status: str
    category: MemberFollowerSignalCategory = MemberFollowerSignalCategory.sensitive
    priority: bool = True


class EventSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")

    event_id: str
    person_label: str
    kind: str
    summary: str
    occurred_at: datetime
    source_url: str = ""
    #: Monitor provenance labels are presentation-only: they make the time basis and
    #: delivery class explicit without changing event selection or scoring.
    age_label: AgeLabel | None = None
    time_basis: TimeBasis | None = None
    development_class: DevelopmentClass | None = None
    #: Kept separately from ``occurred_at`` so a source publication date is never
    #: presented as the date the monitor first encountered it.
    first_seen_at: datetime | None = None
    category: MemberFollowerSignalCategory | None = None
    priority: bool = False
    household: HouseholdId | None = None


class ChangeSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")

    household: HouseholdId
    label: str
    change: str
    at: datetime


class PreTourSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")

    household: HouseholdId
    label: str
    scheduled_at: datetime


class DigestInputs(BaseModel):
    """Section order is the digest's contract (Functional §7)."""

    model_config = ConfigDict(extra="forbid")

    period: DateRange
    #: Operational forward-looking items: scheduled tours without a rendered dossier.
    tours_needing_dossiers: list[PreTourSummary] = Field(default_factory=list)
    #: Subscribed candidates whose picture changed in the period.
    in_motion: list[ChangeSummary] = Field(default_factory=list)
    #: Net-new surfaced candidates.
    net_new: list[ScoredRecordView] = Field(default_factory=list)
    #: Territorial deed purchase entries.
    territorial: list[ScoredRecordView] = Field(default_factory=list)
    #: Every CRM lead. Rate discards nothing.
    rated_leads: list[ScoredRecordView] = Field(default_factory=list)
    #: The high-E / low-C quadrant — spend more, not a call list (Functional §4).
    promising_thin: list[ScoredRecordView] = Field(default_factory=list)
    #: Weekly ledger of signals, milestones, incidents, and pipeline flags.
    member_follower_signals: list[EventSummary] = Field(default_factory=list)
    #: Normally empty — real alerts bypassed the digest and were pushed (legacy field).
    priority_member_follower_signal_status: list[AlertSummary] = Field(default_factory=list)
    #: Legacy folio moments field retained for backwards-compatibility.
    folio_moments: list[EventSummary] = Field(default_factory=list)
    surfacing_bar: DialValue | None = None
    #: Filled by ``select``: the exploration slice (F4.7), appended under its own label
    #: and never reordering the ranked section.
    exploration: list[ScoredRecordView] = Field(default_factory=list)
    #: Filled by ``select``: the pool, the denominator, the draw and every row label. It
    #: is not reconstructible after the fact, which is why it is written at selection time.
    exploration_plan: ExplorationPlan | None = None


@runtime_checkable
class AssemblerService(Protocol):
    def assemble_digest(self, period: DateRange) -> RenderDoc: ...

    def assemble_dossier(self, household: HouseholdId, emphasis: DossierEmphasis) -> RenderDoc: ...


__all__ = [
    "AlertSummary",
    "AssemblerService",
    "CapacityBandEvidence",
    "ChangeSummary",
    "DigestInputs",
    "EventSummary",
    "HouseholdCompositionMarker",
    "PreTourSummary",
    "ScoredRecordView",
]
