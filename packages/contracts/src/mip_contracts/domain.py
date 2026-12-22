"""The domain model (Architecture C.1), lifted from the Tech §2 schema into pydantic.

Leakage-relevant field conventions are documented on the models themselves so that
``backtest`` and ``store`` cannot drift on their meaning: ``as_of`` is when a value was
true, ``source_date`` is the *source's* publication date (never the fetch date, F3.18),
and ``valid_from``/``valid_to`` carry supersession history so point-in-time
reconstruction is a query (Tech §7).
"""

from __future__ import annotations

from datetime import date, datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .assessment import DimensionMeasurement
from .enums import (
    DateStatus,
    EntryKind,
    PersonKind,
    PersonStatus,
    Quadrant,
    RenderKind,
    RenderStatus,
    ResolvedBy,
    Sensitivity,
    SignalFamily,
    SlotState,
    SourceKind,
    StageStatus,
    TieKind,
    Tier,
    TTLClass,
)
from .ids import (
    AuditId,
    EvaluationRunId,
    EventId,
    FactId,
    HouseholdId,
    Money,
    PersonId,
    ProfileId,
    RenderId,
    RunId,
)


class FactHalf(StrEnum):
    """Which half of the engine authored the fact (discovery vs. attentiveness)."""

    inside = "inside"
    outside = "outside"


class Provenance(BaseModel):
    """``{value, source, as_of, confidence}`` — on every fact (Tenet 4, F2.6)."""

    model_config = ConfigDict(frozen=True)

    value: Any
    source: str
    as_of: datetime | None = None
    confidence: float = Field(ge=0.0, le=1.0)


class NewFact(BaseModel):
    """A fact as proposed by a writer. ``store.FactWriter.append`` assigns the id."""

    model_config = ConfigDict(extra="forbid")

    person_id: PersonId | None = None
    household_id: HouseholdId | None = None
    half: FactHalf = FactHalf.inside
    category: str
    sensitivity: Sensitivity = Sensitivity.none
    body: dict[str, Any] = Field(default_factory=dict)
    source_kind: SourceKind
    source_url: str | None = None
    source_ref: str | None = None
    confidence: float = Field(default=0.5, ge=0.0, le=1.0)
    #: The SOURCE's publication date. ``None`` means undated — see ``date_status``.
    source_date: date | None = None
    date_status: DateStatus = DateStatus.dated
    #: Set for every ``source_kind='llm_research'`` row (Tech §2 CHECK).
    research_run_id: RunId | None = None
    created_by: str

    @model_validator(mode="after")
    def _structural_rules(self) -> NewFact:
        if self.source_kind is SourceKind.llm_research:
            if self.research_run_id is None or not self.source_url:
                raise ValueError(
                    "source_kind='llm_research' requires research_run_id AND source_url "
                    "(Tech §2 CHECK, FR7)"
                )
        if self.source_date is None and self.date_status is DateStatus.dated:
            raise ValueError(
                "a fact with no source_date must declare date_status='undated'; a missing "
                "date field is a broken run (F3.18)"
            )
        if self.person_id is None and self.household_id is None:
            raise ValueError("a fact must attach to a person or a household")
        return self


class Fact(NewFact):
    """A persisted fact. Supersession is expressed by ``valid_to``; rows never overwrite."""

    fact_id: FactId
    valid_from: datetime
    valid_to: datetime | None = None
    #: Independent runs landing the same claim + URL. Counted, not merged (Tech §2).
    corroborating_runs: int = 0
    retrieved_at: datetime


class Slot(BaseModel):
    """A signal slot.

    ``state`` defaults to :attr:`SlotState.UNKNOWN`. UNKNOWN rows exist from record
    creation; a slot is never implicitly empty and never implicitly zero — F2.6 calls the
    lapse of this rule "the most likely bug in the whole system".
    """

    model_config = ConfigDict(extra="forbid")

    household_id: HouseholdId
    #: ``None`` is reserved for legacy in-memory fixtures and household projection reads.
    #: Durable slot rows are person-addressed (a baseline rule).
    person_id: PersonId | None = None
    slot_name: str
    family: SignalFamily
    state: SlotState = SlotState.UNKNOWN
    fact_ref: FactId | None = None
    applicable: bool = True
    value_weight: float = Field(default=1.0, ge=0.0)
    cost: Money | None = None
    as_of: datetime | None = None
    #: How the slot was FIRST resolved (F4.9).
    resolved_by: ResolvedBy | None = None
    #: Sticky TRUE if research ever touched this slot, in any order (Tech §2).
    #: The research-free variant excludes on THIS, not on ``resolved_by``.
    research_contributed: bool = False

    @model_validator(mode="after")
    def _never_research_absent(self) -> Slot:
        if self.resolved_by is ResolvedBy.research and self.state is SlotState.ABSENT:
            raise ValueError(
                "research can never resolve ABSENT (FR8 / Core rail 1) — the CHECK "
                "constraint, the SlotResolver pre-check and this validator are three layers "
                "of the same rule"
            )
        return self


class ReasonCode(BaseModel):
    """A named, plain-language reason. A hard output, not a debug view (F4.6)."""

    model_config = ConfigDict(frozen=True)

    code: str
    phrase: str
    contribution: float | None = None


class ModelVersion(BaseModel):
    model_config = ConfigDict(frozen=True)

    version: str
    trained_at: datetime | None = None
    label_count: int | None = None


class TieEvidence(BaseModel):
    """Evidence counts only. There is no relationship-type field anywhere (F5.3)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    co_scans: int | None = None
    days: int | None = None
    seasons: int | None = None
    distance_band: str | None = None
    shared_employer_hash: str | None = None
    party_links: int | None = None


class TieSummary(BaseModel):
    """Architecture C.9. Carries normalised weight + evidence counts and **no
    relationship-type field** — unrepresentable, in the spec's own style (F5.3)."""

    model_config = ConfigDict(extra="forbid")

    member_id: PersonId
    kind: TieKind
    normalized_weight: float = Field(ge=0.0, le=1.0)
    evidence: TieEvidence
    #: Phase 8.6. A conservative phrase from a fixed per-kind template ("lives near
    #: [Member]"), never free text and never a relationship type. ``None`` on a row from
    #: before the graph engine existed, which reads as "no phrase", not "no tie".
    evidence_phrase: str | None = None
    #: The Phase 8.6 edge behind the phrase, for audit. A reference, never the evidence.
    edge_id: str | None = None


class GraphSummary(BaseModel):
    """The graph view carried on a snapshot. ``None`` tie means UNKNOWN, never a negative (F4.4)."""

    model_config = ConfigDict(extra="forbid")

    strongest_tie: TieSummary | None = None
    tie_count: int = 0


class GraphEdge(BaseModel):
    model_config = ConfigDict(extra="forbid")

    household_id: HouseholdId
    member_id: PersonId
    kind: TieKind
    normalized_weight: float = Field(ge=0.0, le=1.0)
    evidence: TieEvidence
    built_at: datetime
    #: Phase 8.6 projection fields, carried onto the ``TieSummary`` the snapshot exposes.
    evidence_phrase: str | None = None
    edge_id: str | None = None


class EntryContext(BaseModel):
    """What put this household in the pool, carried forward as a feature and printed on
    the dossier as "surfaced by" (Functional §2)."""

    model_config = ConfigDict(extra="forbid")

    kind: EntryKind
    strength: float = Field(ge=0.0, le=1.0)
    surfaced_by: str
    fired_at: datetime
    #: The profiled adult whose own trigger put this household into the queue. ``None``
    #: remains valid for legacy/manual entries that predate (or do not require) a profile.
    triggering_profile_id: ProfileId | None = None
    #: Armed by ``entry`` for territorial entries; enforced by ``scoring`` (F4 / Tech §4).
    territorial_ceiling_armed: bool = False
    crossed_into_behavioral: bool = False


class Person(BaseModel):
    model_config = ConfigDict(extra="forbid")

    person_id: PersonId
    household_id: HouseholdId
    full_name: str
    name_variants: list[str] = Field(default_factory=list)
    #: A spouse is separately represented by another ``Person``.  This optional value is
    #: only an incoming/source identity field used for conflict comparison; it is never an
    #: alias and must not be used by connector name matching.
    spouse_name: str | None = None
    kind: PersonKind
    tier: str | None = None
    join_date: date | None = None
    cohort: str | None = None
    crm_ref: str | None = None
    status: PersonStatus = PersonStatus.active
    #: Derived from a verified birth date when one exists; operator band otherwise.
    age_band: str | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None


class Household(BaseModel):
    model_config = ConfigDict(extra="forbid")

    household_id: HouseholdId
    label: str
    #: The primary residence parcel join key.
    primary_residence_parcel: str | None = None
    #: Geo anchors, including the sourced property address beside its join-key hash (ADR-0029).
    geo_anchors: dict[str, Any] = Field(default_factory=dict)
    municipality: str | None = None


class ResearchFlags(BaseModel):
    """The two research states a household can carry.

    ``research_blocked_ambiguous`` parks; NOT_FOUND deliberately sets *neither* flag —
    a household is never parked for being private (F3.12).
    """

    model_config = ConfigDict(extra="forbid")

    research_blocked_ambiguous: bool = False
    research_exhausted: bool = False
    last_run_id: RunId | None = None


class HouseholdSnapshot(BaseModel):
    """Slots + facts + graph summary + entry context, optionally ``as_of``.

    The scoring engine's only input. ``as_of`` set means the snapshot was reconstructed
    from supersession history — the backtest's point-in-time query (Tech §7).
    """

    model_config = ConfigDict(extra="forbid")

    household_id: HouseholdId
    label: str
    as_of: datetime | None = None
    people: list[Person] = Field(default_factory=list)
    slots: list[Slot] = Field(default_factory=list)
    facts: list[Fact] = Field(default_factory=list)
    graph: GraphSummary = Field(default_factory=GraphSummary)
    entry: EntryContext | None = None
    research: ResearchFlags = Field(default_factory=ResearchFlags)
    #: Six-dimension measurements (#601), filled by the composition root: #618's builders,
    #: or ``mip_scoring.legacy_measurements`` when nothing better exists yet. Optional and
    #: empty by default so the engine stays usable on a bare snapshot, and so the engine
    #: never reads evidence records itself (the #283 import rail stays true).
    measurements: tuple[DimensionMeasurement, ...] = ()
    #: Attributes an applicability predicate may be declared against (Architecture E.10).
    attributes: dict[str, Any] = Field(default_factory=dict)

    def slot(self, slot_name: str) -> Slot | None:
        for candidate in self.slots:
            if candidate.slot_name == slot_name:
                return candidate
        return None


class ScoreRow(BaseModel):
    """The scoring engine's output (Tech §2 ``score``).

    Two structural absences, both load-bearing:

    * **no recommended-action field** — the system grades, the salesperson chooses (F7.5);
    * **no eligibility field** — rank never gates, so the output structurally cannot
      become an FCRA consumer report (F9.1).

    ``extra="forbid"`` keeps both absences true at runtime as well as at type-check time.
    """

    model_config = ConfigDict(extra="forbid")

    household_id: HouseholdId
    run_id: RunId | None = None
    #: Evaluation ownership is additive: ordinary production scores remain uncorrelated.
    evaluation_run_id: EvaluationRunId | None = None
    fit: float = Field(ge=0.0, le=100.0)
    evidence_strength: float = Field(ge=0.0, le=100.0)
    completeness: float = Field(ge=0.0, le=1.0)
    quadrant: Quadrant
    tier: Tier
    capacity_norm: float = Field(default=0.0, ge=0.0, le=1.0)
    lookalike_norm: float = Field(default=0.0, ge=0.0, le=1.0)
    social_boost: float = Field(default=0.0, ge=0.0, le=0.5)
    families_evidenced: int = Field(default=0, ge=0)
    reason_codes: list[ReasonCode] = Field(default_factory=list)
    referral_route: PersonId | None = None
    surfaced_by: str | None = None
    model_version: str
    #: F4.9 variant flag — which denominator this row was computed under.
    include_research: bool = True
    #: Labelled, not allocated: ``assembler`` allocates exploration slots (F4.7).
    exploration_eligible: bool = False
    territorial_ceiling_applied: bool = False
    computed_at: datetime | None = None


class OutcomeLabel(BaseModel):
    """A training label with its as-of stamp — the leakage assertion's subject (Tech §7)."""

    model_config = ConfigDict(extra="forbid")

    household_id: HouseholdId
    label: bool
    label_event_at: datetime
    weight: float = 1.0
    source: str = "crm"


class DialValue(BaseModel):
    model_config = ConfigDict(extra="forbid")

    dial: str
    value: float | bool
    reason: str
    set_at: datetime


class CandidateQueueRow(BaseModel):
    model_config = ConfigDict(extra="forbid")

    household_id: HouseholdId
    person_id: PersonId | None = None
    triggering_profile_id: ProfileId | None = None
    entry: EntryKind
    entry_strength: float
    surfaced_by: str
    fired_at: datetime
    cooldown_until: datetime | None = None
    evidence_ref: str | None = None
    first_party_trigger: bool = False
    status: str = "queued"


class RunStateRow(BaseModel):
    model_config = ConfigDict(extra="forbid")

    run_id: RunId
    record_id: HouseholdId
    stage: str
    status: StageStatus
    cost: Money
    completed_at: datetime | None = None


class RenderRow(BaseModel):
    model_config = ConfigDict(extra="forbid")

    render_id: RenderId
    kind: RenderKind
    household_id: HouseholdId | None = None
    event_id: EventId | None = None
    status: RenderStatus = RenderStatus.draft
    body_ref: str | None = None
    reviewed_by: str | None = None
    reviewed_at: datetime | None = None
    delivered_at: datetime | None = None


class AuditRow(BaseModel):
    model_config = ConfigDict(extra="forbid")

    audit_id: AuditId
    actor: str
    action: str
    object_kind: str
    object_id: str
    at: datetime


class EnrichCacheRow(BaseModel):
    """One ``enrich_cache`` row (Tech §2, table live since migration 0001).

    Additive at Phase 2 step 2.0, when the table's first writer arrives.

    ``as_of`` is the **cache stamp** — when this answer was observed — and it is what the
    TTL is measured from. That is deliberately *not* the same thing as the source's
    publication date, which rides inside ``value`` alongside the rest of the provenance
    quartet: a 2019 deed is a perfectly fresh cache entry, and a TTL computed from the
    deed's date would re-buy it on every pass forever.
    """

    model_config = ConfigDict(extra="forbid")

    household_id: HouseholdId
    #: The slot name this entry answers.
    field_name: str
    #: The connector's ``source_id``.
    source: str
    #: The serialised ``FieldResult`` — a MISS caches too (Core logic 2: never pay twice).
    value: dict[str, Any] | None = None
    as_of: datetime
    ttl_class: TTLClass


class CanonicalRecord(BaseModel):
    """What a ``Connector`` is handed. Deliberately thin: enough to look a household up in
    a vendor API, with no behavioural payload."""

    model_config = ConfigDict(extra="forbid")

    household_id: HouseholdId
    label: str
    people: list[Person] = Field(default_factory=list)
    municipality: str | None = None
    attributes: dict[str, Any] = Field(default_factory=dict)


__all__ = [
    "AuditRow",
    "CandidateQueueRow",
    "CanonicalRecord",
    "DialValue",
    "EnrichCacheRow",
    "EntryContext",
    "Fact",
    "FactHalf",
    "GraphEdge",
    "GraphSummary",
    "Household",
    "HouseholdSnapshot",
    "ModelVersion",
    "NewFact",
    "OutcomeLabel",
    "Person",
    "Provenance",
    "ReasonCode",
    "RenderRow",
    "ResearchFlags",
    "RunStateRow",
    "ScoreRow",
    "Slot",
    "TieEvidence",
    "TieSummary",
]
