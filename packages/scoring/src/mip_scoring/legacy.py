"""The legacy MVP scoring engine, moved here verbatim by #596 S1.

This is the generation stamped ``scoring-mvp-0.1.3``. It stays importable and unchanged so
that a before/after replay is two constructors rather than a git checkout: ``#493``'s
baseline rule, ``#622``'s comparison and rollback, and the S0 golden all instantiate
:class:`mip_scoring.legacy.ScoringEngine` directly. Nothing in this module may be
recalibrated; the rules #596 removes — the below-floor zero, the hard-coded breadth gate
and the multiplicative social boost — are removed from the *new* engine only, and remain
here so old rows stay explainable.

The scoring engine (Tech §4 pseudocode, Architecture B.9 / C.8).

Pure and deterministic: ``(snapshot, model_version, config)`` fully determine the
``ScoreRow``. There is no I/O, no clock read and no randomness anywhere below — which is
exactly what lets ``backtest`` replay an ``as_of`` snapshot through this same function with
zero code changes. ``computed_at`` is therefore left unset by the engine; stamping "now"
here would make the row a function of wall-clock time and break the replay property. The
writer that persists the row owns that timestamp.
"""

from __future__ import annotations

import math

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
from mip_contracts.ids import PersonId
from mip_contracts.slots import DEFAULT_SLOT_INVENTORY, SlotSpec

from .archetype import candidate_vector, lookalike_norm
from .evidence import (
    EvidenceView,
    build_evidence,
    capacity_norm,
    completeness,
    evidence_strength,
)
from .params import DEFAULT_PARAMS, EngineParams
from .reasons import ReasonCodeRegistry

#: Stamped on every row. Bumping it is how a scoring change becomes visible in the store —
#: and how ``backtest`` tells two generations of the model apart.
MODEL_VERSION = "scoring-mvp-0.1.3"

#: The same string under the name the new generation exports it by.
LEGACY_MODEL_VERSION = MODEL_VERSION

#: Worst to best. The territorial ceiling is a ``min`` over this order (Tech §4).
TIER_ORDER: tuple[Tier, ...] = (Tier.watch, Tier.C, Tier.B, Tier.A)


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
    """Evidence strength x picture completeness (Functional §4).

    The top-left cell — high E, low C — is the one the whole two-axis construction exists
    for: the least-researchable households skew wealthy, and a blended score would bury
    exactly the people the club most wants. Low-C records are deferred, never suppressed.
    """
    strong_evidence = evidence >= params.high_evidence
    full_picture = picture >= params.high_completeness
    if strong_evidence:
        return Quadrant.strong if full_picture else Quadrant.promising_thin
    return Quadrant.looked_not_there if full_picture else Quadrant.unknown


class ScoringEngine:
    """The MVP heuristic scorecard (Tech §4 maturity path, rung one).

    Two absences in :class:`~mip_contracts.domain.ScoreRow` are structural rather than
    pending: there is no recommended-action field (the system grades, the salesperson
    chooses — F7.5) and no eligibility field (rank never gates, so the output cannot
    become an FCRA consumer report — F9.1).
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

    # -- Protocol surface ---------------------------------------------------------------

    @property
    def scoring(self) -> ScoringConfig:
        return self.config.scoring

    @property
    def tier_bounds(self) -> TierBounds:
        return self.config.tier_bounds

    def score_household(
        self, snapshot: HouseholdSnapshot, *, include_research: bool = True
    ) -> ScoreRow:
        view = build_evidence(
            snapshot,
            self.params,
            include_research=include_research,
            inventory=self.inventory,
        )
        codes: list[ReasonCode] = []

        # --- The two axes, never blended ------------------------------------------------
        strength = evidence_strength(view, self.params)
        picture = completeness(view)
        quadrant = route(strength, picture, self.params)

        # --- Capacity: a floor and a saturating curve (F4.1) -----------------------------
        capacity = capacity_norm(view, self.params, k=self.scoring.capacity_saturation_k)
        below_floor = capacity < self.scoring.capacity_floor

        # --- Look-alike: similarity to the ONE seeded archetype (F4.3, MVP §5.3) ---------
        vector = candidate_vector(view, self.params)
        lookalike, _winner = lookalike_norm(vector, self.scoring.archetypes)

        # --- Social boost: only ever up, clamped (F4.4) ----------------------------------
        boost, referral = self._social_boost(snapshot)

        # --- Fit -------------------------------------------------------------------------
        if below_floor:
            # Prioritisation only, never eligibility (Functional §4).
            fit = 0.0
        else:
            fit = min(100.0, 100.0 * math.sqrt(capacity * lookalike) * (1.0 + boost))

        # --- Breadth gate + territorial ceiling ------------------------------------------
        confirmed_families = view.confirmed_families()
        families_evidenced = len(confirmed_families)
        tier = bucket(fit, self.tier_bounds)
        gate_passed = self._breadth_gate(confirmed_families)
        if not gate_passed and _tier_rank(tier) > _tier_rank(Tier.B):
            tier = Tier.B
            codes.append(self.reasons.make("breadth_gate_capped"))

        # A territorial entry cannot exceed the ceiling until behavioural evidence arrives.
        # The condition clears the day a linked person buys a ticket and ``entry`` fires a
        # stronger, behavioural entry (Functional §2, Architecture D.2) — nothing here has
        # to change for that crossover to work.
        entry = snapshot.entry
        ceiling_applied = bool(
            entry is not None
            and entry.territorial_ceiling_armed
            and not entry.crossed_into_behavioral
        )
        if ceiling_applied:
            ceiling = self.tier_bounds.territorial_ceiling
            if _tier_rank(tier) > _tier_rank(ceiling):
                tier = ceiling
            codes.append(self.reasons.make("territorial_ceiling"))

        exploration_eligible = (
            capacity >= self.params.exploration_capacity_min
            and lookalike < self.params.archetype_match_threshold
        )

        codes.extend(
            self._evidence_reasons(
                snapshot,
                view,
                capacity=capacity,
                below_floor=below_floor,
                lookalike=lookalike,
                boost=boost,
                quadrant=quadrant,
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
            capacity_norm=capacity,
            lookalike_norm=lookalike,
            social_boost=boost,
            families_evidenced=families_evidenced,
            reason_codes=codes,
            referral_route=referral,
            surfaced_by=entry.surfaced_by if entry is not None else None,
            model_version=self.model_version,
            include_research=include_research,
            exploration_eligible=exploration_eligible,
            territorial_ceiling_applied=ceiling_applied,
            computed_at=None,
        )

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

    def _breadth_gate(self, confirmed_families: frozenset[SignalFamily]) -> bool:
        """Tier A needs confirmed evidence across >= 3 families, >= 1 of them Engagement or
        Affinity (Functional §4). Capacity alone never reaches Tier A.

        In the MVP this should mostly *fail*, because Engagement comes from first-party
        behaviour the MVP does not ingest. Candidates landing B/C with strong top-left
        quadrants is the system working (MVP §6) — not a bound to retune.
        """
        bounds = self.tier_bounds
        if len(confirmed_families) < bounds.breadth_gate_families:
            return False
        if bounds.breadth_gate_requires_engagement_or_affinity:
            return bool(confirmed_families & {SignalFamily.engagement, SignalFamily.affinity})
        return True

    def _social_boost(self, snapshot: HouseholdSnapshot) -> tuple[float, PersonId | None]:
        """A detected tie boosts; an undetected tie is UNKNOWN, never a negative (F4.4).

        The MVP ``graph`` returns ``None`` for every household, so this reads 0.0 —
        no boost, and no penalty. The asymmetry is exercised for free.
        """
        tie = snapshot.graph.strongest_tie
        if tie is None:
            return 0.0, None
        boost = max(0.0, min(self.scoring.social_boost_max, tie.normalized_weight))
        return boost, tie.member_id

    def _evidence_reasons(
        self,
        snapshot: HouseholdSnapshot,
        evidence: EvidenceView,
        *,
        capacity: float,
        below_floor: bool,
        lookalike: float,
        boost: float,
        quadrant: Quadrant,
        exploration_eligible: bool,
    ) -> list[ReasonCode]:
        """Every score decomposes into named reasons (F4.6)."""
        codes: list[ReasonCode] = []

        capacity_slots = evidence.by_family(SignalFamily.capacity)
        if any(item.state is SlotState.CONFIRMED for item in capacity_slots):
            codes.append(self.reasons.make("capacity_confirmed", contribution=capacity))
        if any(item.state is SlotState.CONTRADICTED for item in capacity_slots):
            codes.append(self.reasons.make("capacity_contradicted"))
        if below_floor:
            codes.append(self.reasons.make("capacity_below_floor", contribution=capacity))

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
            codes.append(self.reasons.make("member_tie_detected", contribution=boost))
        else:
            # Named explicitly so the dossier says "unknown", not "no tie" (F4.4).
            codes.append(self.reasons.make("member_tie_unknown"))

        if lookalike >= self.params.archetype_match_threshold:
            codes.append(self.reasons.make("archetype_match", contribution=lookalike))
        else:
            codes.append(self.reasons.make("archetype_no_match", contribution=lookalike))

        if quadrant is Quadrant.promising_thin:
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
            codes.append(self.reasons.make("exploration_slice", contribution=capacity))

        return codes


__all__ = [
    "LEGACY_MODEL_VERSION",
    "MODEL_VERSION",
    "TIER_ORDER",
    "ScoringEngine",
    "bucket",
    "route",
]
