"""The six-dimension scoring engine and its legacy-row projection (#596 S1).

The generation before this one lives, unchanged, in :mod:`mip_scoring.legacy`.  Both are
importable at once on purpose: a before/after replay is two constructors rather than a git
checkout, which is what #493's baseline rule and #622's automatic comparison and rollback
need.

What this engine no longer does, each removal being one of the epic's fixed decisions:

* **No below-floor zero.**  A household with no resolved capacity evidence has an
  ``unknown`` capacity dimension.  It is excluded from the opportunity mean and the
  household is ranked on what *is* known.  Absence of evidence is not inability to pay.
* **No archetype similarity over unread dimensions.**  Opportunity is a weighted mean over
  the assessed dimensions only, so a quiet household reads as uncertain, not dissimilar.
* **No hard-coded breadth gate.**  Tier A and B require the *ranked lane* — enough assessed
  weight across enough dimensions — and never a named family, so a household with no
  engagement feed and no affinity evidence can still reach A on capacity, regional
  attachment and use-case fit.
* **No multiplicative social boost.**  Member relationships are a stated dimension weight;
  a detected tie lifts that dimension, an undetected one leaves it unknown and therefore
  excluded, which is neutral rather than a penalty.

The legacy :class:`~mip_contracts.domain.ScoreRow` is still written for every household so
that nothing downstream breaks and old rows stay comparable; ``model_version`` is what
tells the two generations apart.  ``fit`` is now the opportunity point.  The row's
``evidence_strength`` and ``completeness`` keep their MVP meaning — they are the two axes
the coverage panel, the integrity floor and the digest already read — while the richer
"how much of this household is actually known" numbers (``completeness``, ``confidence``,
``unavailable_share``, ``assessed_weight``) live on the :class:`HouseholdAssessment` that
``assess_household`` returns alongside the row.

Pure and deterministic: no clock, no I/O, no randomness.  ``computed_at`` stays unset.
"""

from __future__ import annotations

from mip_contracts.assessment import (
    ASSESSED_STATES,
    AssessmentDimension,
    AvailabilityState,
    DimensionAssessment,
    DimensionMeasurement,
    HouseholdAssessment,
    Lane,
    ProvisionalWeights,
)
from mip_contracts.config import AppConfig, ScoringConfig, TierBounds
from mip_contracts.domain import (
    HouseholdSnapshot,
    ModelVersion,
    OutcomeLabel,
    ReasonCode,
    ScoreRow,
)
from mip_contracts.enums import Quadrant, SignalFamily, SlotState, Tier
from mip_contracts.errors import NotInMVP
from mip_contracts.slots import DEFAULT_SLOT_INVENTORY, SlotSpec

from .assessment import MODEL_VERSION, AssessmentEngine
from .evidence import EvidenceView, build_evidence, completeness, evidence_strength
from .legacy import MODEL_VERSION as LEGACY_MODEL_VERSION
from .params import DEFAULT_PARAMS, EngineParams
from .reasons import ReasonCodeRegistry

#: Worst to best.  The territorial ceiling is still a ``min`` over this order (Tech §4).
TIER_ORDER: tuple[Tier, ...] = (Tier.watch, Tier.C, Tier.B, Tier.A)

#: Tier A and B are comparative claims, so they require a household that is actually
#: comparable — one in the ranked lane.  A thin-evidence household is labelled and
#: surfaced, never ranked against households that were measured on more.
RANKED_ONLY_TIERS: frozenset[Tier] = frozenset({Tier.A, Tier.B})

#: The legacy ``social_boost`` field's ceiling, kept so old and new rows read on one scale.
SOCIAL_BOOST_CAP = 0.5


def _tier_rank(tier: Tier) -> int:
    return TIER_ORDER.index(tier)


def bucket(fit: float, bounds: TierBounds) -> Tier:
    """``bucket(fit, A=65, B=45, C=25)`` (Tech §4). Below C is watch, never discarded."""
    if fit >= bounds.a_min:
        return Tier.A
    if fit >= bounds.b_min:
        return Tier.B
    if fit >= bounds.c_min:
        return Tier.C
    return Tier.watch


def route(evidence: float, picture: float, params: EngineParams) -> Quadrant:
    """Kept for the legacy row and for callers that still route on the two MVP axes."""
    strong_evidence = evidence >= params.high_evidence
    full_picture = picture >= params.high_completeness
    if strong_evidence:
        return Quadrant.strong if full_picture else Quadrant.promising_thin
    return Quadrant.looked_not_there if full_picture else Quadrant.unknown


def quadrant_for(
    assessment: HouseholdAssessment,
    evidence: float,
    picture: float,
    params: EngineParams,
) -> Quadrant:
    """The lane, then the two MVP axes.  Published here so nothing re-derives it.

    The lane decides first, because it is the new and more honest axis: a household with
    nothing assessed is ``unknown`` and one in the thin-evidence lane is ``promising_thin``
    whatever its slots say.  A *ranked* household still routes on evidence strength against
    picture completeness, which is deliberate: the top-left cell — strong evidence, thin
    picture — is the one the two-axis construction exists for, and collapsing it would bury
    exactly the least-researchable households the club most wants.
    """
    if assessment.lane is Lane.unassessed:
        return Quadrant.unknown
    if assessment.lane is Lane.thin_evidence:
        return Quadrant.promising_thin
    return route(evidence, picture, params)


def dimension_of(
    assessment: HouseholdAssessment, dimension: AssessmentDimension
) -> DimensionAssessment:
    for row in assessment.dimensions:
        if row.dimension is dimension:
            return row
    raise KeyError(dimension)  # pragma: no cover - the contract guarantees all six


def assessed_dimension_count(assessment: HouseholdAssessment) -> int:
    """How many opportunity dimensions carry evidence of any kind."""
    return sum(
        1
        for row in assessment.dimensions
        if row.dimension is not AssessmentDimension.buying_readiness
        and row.state in ASSESSED_STATES
    )


class ScoringEngine:
    """The six-dimension engine, wearing the legacy engine's protocol surface.

    Two absences in :class:`~mip_contracts.domain.ScoreRow` remain structural rather than
    pending: there is no recommended-action field (the system grades, the salesperson
    chooses — F7.5) and no eligibility field (rank never gates, so the output cannot become
    an FCRA consumer report — F9.1).
    """

    model_version = MODEL_VERSION

    def __init__(
        self,
        config: AppConfig | None = None,
        *,
        params: EngineParams | None = None,
        model_version: str = MODEL_VERSION,
        inventory: tuple[SlotSpec, ...] | None = None,
    ) -> None:
        self.config = config or AppConfig()
        self.params = params or DEFAULT_PARAMS
        self.model_version = model_version
        self.inventory = inventory or tuple(self.config.slot_inventory) or DEFAULT_SLOT_INVENTORY
        self.reasons = ReasonCodeRegistry(self.config.reason_codes)
        self.assessor = AssessmentEngine(
            self.config,
            params=self.params,
            model_version=model_version,
            inventory=self.inventory,
        )

    # -- Protocol surface ---------------------------------------------------------------

    @property
    def scoring(self) -> ScoringConfig:
        return self.config.scoring

    @property
    def tier_bounds(self) -> TierBounds:
        return self.config.tier_bounds

    @property
    def weights(self) -> ProvisionalWeights:
        """Return the exact stamped formula used by the assessment engine."""
        return self.assessor.weights

    def measurements_for(
        self, snapshot: HouseholdSnapshot, *, include_research: bool = True
    ) -> tuple[DimensionMeasurement, ...]:
        """Return the exact measurements the engine will assess for ``snapshot``.

        Household projection needs these inputs before it can combine multiple profiles.
        This delegate keeps that composition on the engine's supplied-measurement preference
        and legacy fallback without importing either implementation.
        """
        return self.assessor.measurements_for(snapshot, include_research=include_research)

    def assess_household(
        self, snapshot: HouseholdSnapshot, *, include_research: bool = True
    ) -> tuple[ScoreRow, HouseholdAssessment]:
        """The seam S2-S4 and #618 S11 consume: the row *and* what it was projected from.

        Persisting both together is what lets the assessment be audited against the row it
        produced, and what lets #622 compare two generations without re-deriving either.
        """
        caps = self._caps(snapshot)
        measurements = self.measurements_for(snapshot, include_research=include_research)
        assessment = self.assessor.assess(
            snapshot,
            include_research=include_research,
            caps=caps,
            measurements=measurements,
        )
        row = self.project_assessment(
            snapshot,
            assessment,
            include_research=include_research,
        )
        return row, assessment

    def score_household(
        self, snapshot: HouseholdSnapshot, *, include_research: bool = True
    ) -> ScoreRow:
        return self.assess_household(snapshot, include_research=include_research)[0]

    def score_batch(
        self, snapshots: list[HouseholdSnapshot], *, include_research: bool = True
    ) -> list[ScoreRow]:
        return [
            self.score_household(snapshot, include_research=include_research)
            for snapshot in snapshots
        ]

    def retrain(self, labels: list[OutcomeLabel]) -> ModelVersion:
        raise NotInMVP("scoring.retrain", "post-MVP on-ramp #5 (backtest harness)")

    def explain(self, row: ScoreRow) -> list[ReasonCode]:
        return list(row.reason_codes)

    # -- Internals ----------------------------------------------------------------------

    def _caps(self, snapshot: HouseholdSnapshot) -> tuple[str, ...]:
        entry = snapshot.entry
        if (
            entry is not None
            and entry.territorial_ceiling_armed
            and not entry.crossed_into_behavioral
        ):
            return ("territorial_ceiling",)
        return ()

    def project_assessment(
        self,
        snapshot: HouseholdSnapshot,
        assessment: HouseholdAssessment,
        *,
        include_research: bool = True,
    ) -> ScoreRow:
        """Project ``HouseholdAssessment`` to the compatible ``ScoreRow`` surface.

        The projection never re-derives a rank-bearing value.  ``fit`` is the assessment's
        opportunity point and nothing else, and the territorial ceiling caps the legacy
        ``tier`` only — it never touches ``opportunity_point`` (S06 stays a tier ceiling).
        """
        if assessment.household_id != snapshot.household_id:
            raise ValueError("assessment household must match projection snapshot")
        view = build_evidence(
            snapshot,
            self.params,
            include_research=include_research,
            inventory=self.inventory,
        )
        strength = evidence_strength(view, self.params)
        picture = completeness(view)
        capacity = dimension_of(assessment, AssessmentDimension.capacity)
        relationships = dimension_of(assessment, AssessmentDimension.member_relationships)
        use_case = dimension_of(assessment, AssessmentDimension.use_case_fit)

        fit = 0.0 if assessment.opportunity_point is None else assessment.opportunity_point
        quadrant = quadrant_for(assessment, strength, picture, self.params)
        tier = bucket(fit, self.tier_bounds)
        if assessment.lane is not Lane.ranked and tier in RANKED_ONLY_TIERS:
            # Not a penalty and not a filter: an unranked household simply has no
            # comparative claim to make, so it is labelled rather than ranked.
            tier = Tier.C
        ceiling_applied = "territorial_ceiling" in assessment.caps_applied
        if ceiling_applied:
            ceiling = self.tier_bounds.territorial_ceiling
            if _tier_rank(tier) > _tier_rank(ceiling):
                tier = ceiling

        capacity_value = capacity.value or 0.0
        exploration_eligible = self._exploration_eligible(capacity, use_case)
        tie = snapshot.graph.strongest_tie

        codes = [self.reasons.make(code) for code in assessment.reason_codes]
        codes.extend(
            self._descriptive_reasons(
                snapshot,
                view,
                assessment,
                capacity_value=capacity_value,
                ceiling_applied=ceiling_applied,
                exploration_eligible=exploration_eligible,
            )
        )

        return ScoreRow(
            household_id=snapshot.household_id,
            fit=fit,
            evidence_strength=strength,
            completeness=picture,
            quadrant=quadrant,
            tier=tier,
            capacity_norm=capacity_value,
            lookalike_norm=fit / 100.0,
            social_boost=min(SOCIAL_BOOST_CAP, relationships.value or 0.0),
            families_evidenced=assessed_dimension_count(assessment),
            reason_codes=codes,
            referral_route=tie.member_id if tie is not None else None,
            surfaced_by=snapshot.entry.surfaced_by if snapshot.entry is not None else None,
            model_version=self.model_version,
            include_research=include_research,
            exploration_eligible=exploration_eligible,
            territorial_ceiling_applied=ceiling_applied,
            computed_at=None,
        )

    def _exploration_eligible(
        self, capacity: DimensionAssessment, use_case: DimensionAssessment
    ) -> bool:
        """High observed capacity that the club has no use-case story for yet (F4.7).

        ``scoring`` labels; ``assembler`` allocates.  Unlike the archetype test it replaces,
        an *unread* use-case dimension counts — the household nobody has looked at properly
        is exactly the one an exploration slot is for.
        """
        if capacity.state is not AvailabilityState.observed or capacity.value is None:
            return False
        if capacity.value < self.params.exploration_capacity_min:
            return False
        if use_case.state not in ASSESSED_STATES or use_case.value is None:
            return True
        return use_case.value < self.params.archetype_match_threshold

    def _descriptive_reasons(
        self,
        snapshot: HouseholdSnapshot,
        evidence: EvidenceView,
        assessment: HouseholdAssessment,
        *,
        capacity_value: float,
        ceiling_applied: bool,
        exploration_eligible: bool,
    ) -> list[ReasonCode]:
        """The slot-level colour the assessment vocabulary does not carry (F4.6).

        Three legacy codes are deliberately absent from this generation and stay in the
        registry only so old rows still render: ``capacity_below_floor`` (the floor is
        gone), ``breadth_gate_capped`` (breadth is measured, not named) and
        ``archetype_match``/``archetype_no_match`` (there is no similarity term left).
        """
        codes: list[ReasonCode] = []

        capacity_slots = evidence.by_family(SignalFamily.capacity)
        if any(item.state is SlotState.CONFIRMED for item in capacity_slots):
            codes.append(self.reasons.make("capacity_confirmed", contribution=capacity_value))
        if any(item.state is SlotState.CONTRADICTED for item in capacity_slots):
            codes.append(self.reasons.make("capacity_contradicted"))

        regional = evidence.by_name("regional_property_tie")
        if regional is not None and regional.state is SlotState.CONFIRMED:
            codes.append(self.reasons.make("regional_tie_confirmed"))
        second_home = evidence.by_name("second_home_owner")
        if second_home is not None and second_home.state is SlotState.CONFIRMED:
            codes.append(self.reasons.make("second_home_derived"))

        if any(
            item.state is SlotState.CONFIRMED
            for item in evidence.by_family(SignalFamily.life_stage)
        ):
            codes.append(self.reasons.make("life_stage_confirmed"))

        if snapshot.graph.strongest_tie is not None:
            codes.append(self.reasons.make("member_tie_detected"))
        else:
            # Named explicitly so the dossier says "unknown", not "no tie" (F4.4).
            codes.append(self.reasons.make("member_tie_unknown"))

        if ceiling_applied:
            codes.append(self.reasons.make("territorial_ceiling"))
        if assessment.lane is Lane.thin_evidence:
            codes.append(self.reasons.make("thin_picture"))

        if snapshot.research.research_blocked_ambiguous:
            codes.append(self.reasons.make("research_blocked_ambiguous"))
        if snapshot.research.research_exhausted:
            codes.append(self.reasons.make("research_exhausted"))
        if snapshot.research.last_run_id is not None and not any(
            slot.research_contributed for slot in snapshot.slots
        ):
            # The research pass ran and landed nothing. A gap, not a finding (F7.10).
            codes.append(self.reasons.make("research_absent_run"))

        active_fact_ids = {
            slot.fact_ref
            for slot in snapshot.slots
            if slot.applicable and slot.state is not SlotState.UNKNOWN and slot.fact_ref is not None
        }
        if any(
            fact.fact_id in active_fact_ids and fact.source_kind.value == "operator_seed"
            for fact in snapshot.facts
        ):
            codes.append(self.reasons.make("operator_seeded"))

        if exploration_eligible:
            codes.append(self.reasons.make("exploration_slice", contribution=capacity_value))

        return codes


__all__ = [
    "LEGACY_MODEL_VERSION",
    "MODEL_VERSION",
    "RANKED_ONLY_TIERS",
    "SOCIAL_BOOST_CAP",
    "TIER_ORDER",
    "ScoringEngine",
    "assessed_dimension_count",
    "bucket",
    "dimension_of",
    "quadrant_for",
    "route",
]
