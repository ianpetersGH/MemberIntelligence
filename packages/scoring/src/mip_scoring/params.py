"""Engine calibration knobs owned by ``scoring`` (Architecture E.10).

``contracts`` freezes the *shared* scoring config — the capacity floor, the saturation
constant ``k``, the social-boost clamp, the archetype list, the tier bounds and the
breadth gate. Those are cross-component data: ``assembler`` and ``backtest`` read them too.

What lives here instead is the arithmetic nobody outside this component can observe: how
steeply a family saturates, what an ABSENT slot costs where presence was likely, which
slots feed which archetype dimension, and where the quadrant lines fall. Keeping them here
rather than in ``contracts`` means calibrating the curve is a one-package change, and it
keeps the frozen contract from growing knobs whose only consumer is this file. They are
still *data*: :class:`EngineParams` is a model, every field has a default, and every
default is a placeholder to be calibrated against real member data (Functional open Q7).

Nothing here may drift into policy. Tier bounds, the floor and the ceiling stay in
``contracts`` precisely because they *are* policy.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

from mip_contracts.enums import SignalFamily

#: Slots where a checked-and-genuinely-not-there answer is *informative* — presence was
#: likely, so ABSENT is neutral-to-slightly-negative rather than merely neutral
#: (Functional §4). Deliberately short: everywhere else, ABSENT costs nothing at all.
#:
#: ``public_profile_prominence`` is pointedly **not** here. A quiet public footprint is a
#: statement about the web, not the household, and the least-researchable households skew
#: wealthy — the whole reason the two axes never blend.
PRESENCE_LIKELY_SLOTS: tuple[str, ...] = (
    "regional_property_tie",
    "second_home_owner",
)


class DimensionSpec(BaseModel):
    """One archetype dimension and the slots that feed it.

    ``scale`` is the dimension's full-scale value, which is the scale the config archetype
    centroid is expressed on (MVP §5.3: ``capacity_band: 3.0`` is "band 3", so the band
    dimension runs 0–4). A candidate's value on a dimension is its saturated evidence mass
    over ``slots``, stretched onto that scale.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str
    slots: tuple[str, ...]
    scale: float = Field(default=1.0, gt=0.0)


#: Maps the placeholder slot inventory onto the MVP §5.3 archetype dimensions. A real
#: archetype calibrated at step 9 adds dimensions here and in the config centroid together;
#: a dimension with no mapping simply reads zero on every candidate, which is honest.
DEFAULT_DIMENSIONS: tuple[DimensionSpec, ...] = (
    DimensionSpec(
        name="capacity_band",
        slots=(
            "capacity_band",
            "liquidity_event",
            "exec_or_founder_role",
            "philanthropic_capacity",
        ),
        scale=4.0,
    ),
    DimensionSpec(
        name="regional_tie",
        slots=("regional_property_tie", "second_home_owner", "relocation_signal"),
    ),
    DimensionSpec(
        name="family_lifestage",
        slots=("household_has_children", "recent_life_milestone"),
    ),
    DimensionSpec(
        name="engagement",
        slots=(
            "visit_frequency",
            "pass_or_ticket_tier",
            "ancillary_spend_level",
            "member_social_tie",
        ),
    ),
)


class EngineParams(BaseModel):
    """Calibration for the heuristic scorecard (Tech §4 maturity path, day one)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    # -- Four-state semantics ----------------------------------------------------------
    #: What a CONTRADICTED slot subtracts, as a multiple of its value weight. A confident
    #: disconfirming read must pull a record down (Functional §4).
    contradicted_multiplier: float = Field(default=1.0, ge=0.0)
    #: What an ABSENT slot subtracts *where presence was likely*. Small on purpose:
    #: "neutral-to-slightly-negative". Everywhere else ABSENT contributes exactly zero.
    absent_multiplier: float = Field(default=0.15, ge=0.0)
    presence_likely_slots: tuple[str, ...] = PRESENCE_LIKELY_SLOTS

    # -- Evidence strength -------------------------------------------------------------
    #: ``k`` in the within-family diminishing-returns curve. The second confirmation in a
    #: family is worth less than the first (Tech §4 "sub-linear within family").
    family_saturation_k: float = Field(default=1.0, gt=0.0)
    #: Relative weight of each family in the aggregate.
    family_weights: dict[SignalFamily, float] = Field(
        default_factory=lambda: {family: 1.0 for family in SignalFamily}
    )
    #: How much saturated family evidence reads as E = 100. Three fully-evidenced families
    #: is full strength — the same breadth the Tier A gate asks for.
    evidence_full_scale: float = Field(default=3.0, gt=0.0)

    # -- Archetype similarity ----------------------------------------------------------
    dimensions: tuple[DimensionSpec, ...] = DEFAULT_DIMENSIONS
    #: ``k`` in the per-dimension saturation curve.
    dimension_saturation_k: float = Field(default=0.6, gt=0.0)
    #: Above this, the record reads as resembling a seeded archetype (a reason code, not a
    #: cut — nothing in this engine gates on it).
    archetype_match_threshold: float = Field(default=0.5, ge=0.0, le=1.0)

    # -- Quadrant routing --------------------------------------------------------------
    #: E at or above this is "high"; C at or above this is "high" (Functional §4 table).
    high_evidence: float = Field(default=50.0, ge=0.0, le=100.0)
    high_completeness: float = Field(default=0.5, ge=0.0, le=1.0)

    # -- Exploration labelling (F4.7) --------------------------------------------------
    #: A high-capacity record that does *not* look like the archetype is labelled
    #: exploration-eligible. ``assembler`` allocates the slots; this engine only labels.
    exploration_capacity_min: float = Field(default=0.7, ge=0.0, le=1.0)

    def family_weight(self, family: SignalFamily) -> float:
        return self.family_weights.get(family, 1.0)

    def presence_was_likely(self, slot_name: str) -> bool:
        return slot_name in self.presence_likely_slots


DEFAULT_PARAMS = EngineParams()

__all__ = [
    "DEFAULT_DIMENSIONS",
    "DEFAULT_PARAMS",
    "PRESENCE_LIKELY_SLOTS",
    "DimensionSpec",
    "EngineParams",
]
