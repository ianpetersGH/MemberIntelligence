"""The slot inventory schema and the **placeholder** inventory (Architecture E.10).

Functional open Q7 leaves the real inventory undefined. What is frozen here is the
*schema*; the inventory itself is data, so the real list lands as a config edit touching
zero components. This placeholder set of fifteen slots is derived from the research pass's
six claim categories (`12` §3: career, capacity, regional, affiliation, life_stage,
public_profile) mapped into the five signal families (Functional §4), plus the three
first-party engagement slots the MVP cannot yet resolve (MVP §6: they stay UNKNOWN, and
that is the system working, not a bug).

Applicability is *declared*, never evaluated here: ``contracts`` holds no runtime logic, so
a predicate is a shape and ``scoring`` owns its evaluation.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .assessment import AssessmentDimension
from .enums import ClaimCategory, EntryKind, SignalFamily, SlotState


class PredicateKind(StrEnum):
    """A deliberately tiny predicate language (Architecture E.10 ASSUMPTION).

    If a slot ever needs computed applicability beyond this, that is a ``scoring``-only
    change — the assumption is flagged rather than hidden.
    """

    always = "always"
    attribute_true = "attribute_true"
    attribute_present = "attribute_present"
    attribute_equals = "attribute_equals"
    entry_kind_in = "entry_kind_in"


class ApplicabilityPredicate(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: PredicateKind = PredicateKind.always
    attribute: str | None = None
    value: Any = None
    entry_kinds: tuple[EntryKind, ...] = ()

    @model_validator(mode="after")
    def _shape(self) -> ApplicabilityPredicate:
        needs_attribute = {
            PredicateKind.attribute_true,
            PredicateKind.attribute_present,
            PredicateKind.attribute_equals,
        }
        if self.kind in needs_attribute and not self.attribute:
            raise ValueError(f"predicate kind {self.kind} requires an attribute name")
        if self.kind is PredicateKind.entry_kind_in and not self.entry_kinds:
            raise ValueError("predicate kind entry_kind_in requires at least one entry kind")
        return self


class BooleanSlotValue(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    kind: Literal["boolean"] = "boolean"


class TextSlotValue(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    kind: Literal["text"] = "text"
    max_length: int = Field(default=280, ge=1, le=1_000)


class ChoiceSlotValue(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    kind: Literal["choice"] = "choice"
    choices: tuple[str, ...] = Field(min_length=1)


class DateSlotValue(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    kind: Literal["date"] = "date"
    precision: Literal["day", "month", "year"] = "day"


class BandSlotValue(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    kind: Literal["band"] = "band"
    choices: tuple[str, ...] = Field(min_length=1)


SlotValueSchema = Annotated[
    BooleanSlotValue | TextSlotValue | ChoiceSlotValue | DateSlotValue | BandSlotValue,
    Field(discriminator="kind"),
]


class SlotUIMetadata(BaseModel):
    """The complete, config-owned form description for one inventory row.

    The browser never owns a parallel list of slots.  ``value_schema`` is deliberately a
    discriminated union so an untyped forged value cannot acquire a new shape at HTTP.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    label: str
    help_text: str
    display_order: int = Field(default=0, ge=0)
    allowed_states: tuple[SlotState, ...] = tuple(SlotState)
    allows_not_applicable: bool = True
    value_schema: SlotValueSchema = BooleanSlotValue()
    confidence_allowed: bool = True
    outbound_eligible: bool = False
    local_only: bool = True
    unit: str | None = None
    confidence_help: str = (
        "Confidence is preserved with provenance and does not change the current score."
    )

    @model_validator(mode="after")
    def _privacy_and_state_surface_is_closed(self) -> SlotUIMetadata:
        if not self.allowed_states:
            raise ValueError("slot UI metadata must declare at least one allowed state")
        if self.outbound_eligible and self.local_only:
            raise ValueError("a field cannot be both local-only and outbound-eligible")
        return self


ALWAYS = ApplicabilityPredicate(kind=PredicateKind.always)


class SlotSpec(BaseModel):
    """One row of the slot inventory: family, value weight, applicability predicate."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    slot_name: str
    family: SignalFamily
    dimension: AssessmentDimension
    #: Weight in the completeness denominator and the family aggregate.
    value_weight: float = Field(gt=0.0, le=1.0)
    applicability: ApplicabilityPredicate = ALWAYS
    description: str = ""
    #: Which `12` §3 claim categories the mapper may route into this slot (F3.17). Empty
    #: means no research category maps here — the slot waits on first-party data.
    research_categories: tuple[ClaimCategory, ...] = ()
    ui: SlotUIMetadata | None = None


#: ~15 placeholder slots across the five families. Weights and predicates are placeholders
#: to be calibrated (Functional open Q7 / Tech open Q8); the *shape* is what is frozen.
DEFAULT_SLOT_INVENTORY: tuple[SlotSpec, ...] = (
    # ---- Capacity (career + capacity claim categories) --------------------------------
    SlotSpec(
        slot_name="capacity_band",
        family=SignalFamily.capacity,
        dimension=AssessmentDimension.capacity,
        value_weight=1.0,
        description="Public financial-capacity band from sourced indicators. Never a guess.",
        research_categories=(ClaimCategory.capacity,),
        ui=SlotUIMetadata(
            label="Capacity band",
            help_text="Confirmed public capacity signal.",
            value_schema=BandSlotValue(choices=("emerging", "established", "high", "very_high")),
        ),
    ),
    SlotSpec(
        slot_name="liquidity_event",
        family=SignalFamily.capacity,
        dimension=AssessmentDimension.capacity,
        value_weight=0.8,
        description="A sourced exit, acquisition, funding event or reported transaction value.",
        research_categories=(ClaimCategory.capacity, ClaimCategory.career),
        ui=SlotUIMetadata(
            label="Liquidity event",
            help_text="Public transaction or exit; describe the event without private detail.",
            value_schema=TextSlotValue(max_length=280),
        ),
    ),
    SlotSpec(
        slot_name="exec_or_founder_role",
        family=SignalFamily.capacity,
        dimension=AssessmentDimension.capacity,
        value_weight=0.7,
        description="Current role, ownership stake, board seat or insider role.",
        research_categories=(ClaimCategory.career,),
        ui=SlotUIMetadata(label="Executive or founder role", help_text="Public role signal."),
    ),
    SlotSpec(
        slot_name="philanthropic_capacity",
        family=SignalFamily.capacity,
        dimension=AssessmentDimension.capacity,
        value_weight=0.5,
        description=(
            "FEC amounts/dates and 990 ties as financial-capacity evidence only — never "
            "characterised as affiliation or views (`12` §2 rule 2)."
        ),
        research_categories=(ClaimCategory.capacity,),
        ui=SlotUIMetadata(
            label="Philanthropic capacity",
            help_text="Public capacity evidence.",
            value_schema=BandSlotValue(choices=("modest", "established", "substantial")),
        ),
    ),
    # ---- Engagement (first-party behaviour; no research category maps here) -----------
    SlotSpec(
        slot_name="visit_frequency",
        family=SignalFamily.engagement,
        dimension=AssessmentDimension.engagement,
        value_weight=0.9,
        description="Visit frequency and recency from first-party behaviour.",
        ui=SlotUIMetadata(
            label="Visit frequency",
            help_text="First-party engagement signal; remains local only.",
            value_schema=BandSlotValue(choices=("occasional", "seasonal", "frequent")),
        ),
    ),
    SlotSpec(
        slot_name="pass_or_ticket_tier",
        family=SignalFamily.engagement,
        dimension=AssessmentDimension.engagement,
        value_weight=0.7,
        description="Pass type or premium ticket mix, per-person normalised.",
        ui=SlotUIMetadata(
            label="Pass or ticket tier",
            help_text="First-party engagement signal; remains local only.",
            value_schema=ChoiceSlotValue(choices=("day", "multi_day", "season", "premium")),
        ),
    ),
    SlotSpec(
        slot_name="ancillary_spend_level",
        family=SignalFamily.engagement,
        dimension=AssessmentDimension.engagement,
        value_weight=0.5,
        description="Lodging, lessons, F&B and retail spend level.",
        ui=SlotUIMetadata(
            label="Ancillary spend level",
            help_text="Local-only spend band; exact spend never leaves the box.",
            value_schema=BandSlotValue(choices=("low", "medium", "high")),
        ),
    ),
    # ---- Affinity (regional + affiliation + public_profile) ---------------------------
    SlotSpec(
        slot_name="regional_property_tie",
        family=SignalFamily.affinity,
        dimension=AssessmentDimension.regional_attachment,
        value_weight=0.9,
        description="Property, business or family connection to the Highlands / Larkspur County.",
        research_categories=(ClaimCategory.regional,),
        ui=SlotUIMetadata(
            label="Regional property tie",
            help_text="Public regional tie; use municipality/region, never an address.",
            value_schema=TextSlotValue(max_length=120),
        ),
    ),
    SlotSpec(
        slot_name="member_social_tie",
        family=SignalFamily.affinity,
        dimension=AssessmentDimension.member_relationships,
        value_weight=0.8,
        description=(
            "A detected tie to a member. Boosts only; an undetected tie is UNKNOWN, never "
            "a negative (F4.4)."
        ),
        ui=SlotUIMetadata(
            label="Member social tie",
            help_text="Confirmed member tie; relationship inference is not permitted.",
            value_schema=TextSlotValue(max_length=200),
        ),
    ),
    SlotSpec(
        slot_name="club_or_membership_affiliation",
        family=SignalFamily.affinity,
        dimension=AssessmentDimension.use_case_fit,
        value_weight=0.7,
        description="Club memberships, alumni bodies, institutional engagement.",
        research_categories=(ClaimCategory.affiliation,),
        ui=SlotUIMetadata(
            label="Club affiliation",
            help_text="Public organization or membership affiliation.",
            value_schema=TextSlotValue(max_length=200),
        ),
    ),
    SlotSpec(
        slot_name="public_profile_prominence",
        family=SignalFamily.affinity,
        dimension=AssessmentDimension.use_case_fit,
        value_weight=0.4,
        description=(
            "Volume and tone of business-press coverage. Low prominence is UNKNOWN, never "
            "a negative — the least-researchable households skew wealthy."
        ),
        research_categories=(ClaimCategory.public_profile,),
        ui=SlotUIMetadata(
            label="Public profile prominence",
            help_text="Public profile signal; low visibility is never negative evidence.",
            value_schema=BandSlotValue(choices=("limited", "established", "prominent")),
        ),
    ),
    # ---- Intent -----------------------------------------------------------------------
    SlotSpec(
        slot_name="second_home_owner",
        family=SignalFamily.intent,
        dimension=AssessmentDimension.regional_attachment,
        value_weight=0.9,
        description=(
            "Derived free at ingest from parcel tax-mailing address (F3.4), corroborated "
            "by regional research claims, or asserted by the operator at seed time."
        ),
        research_categories=(ClaimCategory.regional,),
        ui=SlotUIMetadata(label="Second-home owner", help_text="Public or operator-confirmed."),
    ),
    SlotSpec(
        slot_name="relocation_signal",
        family=SignalFamily.intent,
        dimension=AssessmentDimension.regional_attachment,
        value_weight=0.6,
        description="A publicly announced relocation or local move.",
        research_categories=(ClaimCategory.life_stage, ClaimCategory.regional),
        ui=SlotUIMetadata(
            label="Relocation signal",
            help_text="Public relocation region and announcement context.",
            value_schema=TextSlotValue(max_length=200),
        ),
    ),
    # ---- Life stage -------------------------------------------------------------------
    SlotSpec(
        slot_name="household_has_children",
        family=SignalFamily.life_stage,
        dimension=AssessmentDimension.use_case_fit,
        value_weight=0.8,
        description=(
            "Publicly evident family composition: presence/count and approximate age bands; "
            "never web-derived detail about an individual minor (`12` v2 §2 rule 2)."
        ),
        research_categories=(ClaimCategory.life_stage, ClaimCategory.family),
        ui=SlotUIMetadata(
            label="Household has children",
            help_text="Family shape only; individual-minor web detail is quarantined.",
        ),
    ),
    SlotSpec(
        slot_name="recent_life_milestone",
        family=SignalFamily.life_stage,
        dimension=AssessmentDimension.use_case_fit,
        value_weight=0.5,
        description=(
            "A publicly announced milestone: new venture, promotion, award. Never dated "
            "from an undated source (F3.18)."
        ),
        research_categories=(ClaimCategory.life_stage, ClaimCategory.career),
        ui=SlotUIMetadata(
            label="Recent life milestone",
            help_text="Publicly announced milestone and type.",
            value_schema=TextSlotValue(max_length=280),
        ),
    ),
)

#: Canonical slot-to-assessment projection. Public prominence remains context-only; its
#: dimension identifies the display row and does not grant opportunity weight.
DIMENSION_OF_SLOT: dict[str, AssessmentDimension] = {
    spec.slot_name: spec.dimension for spec in DEFAULT_SLOT_INVENTORY
}

#: Convenience view: category -> the slots the claim->slot mapper may route into (F3.17).
DEFAULT_CATEGORY_TO_SLOTS: dict[ClaimCategory, tuple[str, ...]] = {
    category: tuple(
        spec.slot_name for spec in DEFAULT_SLOT_INVENTORY if category in spec.research_categories
    )
    for category in ClaimCategory
}

__all__ = [
    "ALWAYS",
    "DEFAULT_CATEGORY_TO_SLOTS",
    "DEFAULT_SLOT_INVENTORY",
    "DIMENSION_OF_SLOT",
    "ApplicabilityPredicate",
    "BooleanSlotValue",
    "BandSlotValue",
    "ChoiceSlotValue",
    "DateSlotValue",
    "PredicateKind",
    "SlotUIMetadata",
    "SlotValueSchema",
    "TextSlotValue",
    "SlotSpec",
]
