"""Proposition-aware confidence caps for undated evidence (issue #616 E22)."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from math import isfinite
from types import MappingProxyType
from typing import Mapping

from .enums import ClaimCategory
from .slots import DEFAULT_SLOT_INVENTORY


class PropositionClass(StrEnum):
    enduring_affiliation = "enduring_affiliation"
    standing_role = "standing_role"
    recent_event = "recent_event"


@dataclass(frozen=True)
class UndatedConfidencePolicy:
    caps: Mapping[PropositionClass, float] = field(
        default_factory=lambda: MappingProxyType(
            {
                PropositionClass.enduring_affiliation: 0.85,
                PropositionClass.standing_role: 0.70,
                PropositionClass.recent_event: 0.50,
            }
        )
    )
    version: str = "e22-v1"

    def __post_init__(self) -> None:
        copied = {PropositionClass(key): float(value) for key, value in self.caps.items()}
        if set(copied) != set(PropositionClass):
            raise ValueError("undated confidence policy must cover every proposition class")
        if any(not isfinite(cap) or cap <= 0 or cap > 1 for cap in copied.values()):
            raise ValueError("undated confidence caps must be in (0, 1]")
        object.__setattr__(self, "caps", MappingProxyType(copied))


DEFAULT_UNDATED_POLICY = UndatedConfidencePolicy()

_SLOT_CLASSES = {
    "capacity_band": PropositionClass.standing_role,
    "liquidity_event": PropositionClass.recent_event,
    "exec_or_founder_role": PropositionClass.standing_role,
    "philanthropic_capacity": PropositionClass.standing_role,
    "visit_frequency": PropositionClass.standing_role,
    "pass_or_ticket_tier": PropositionClass.standing_role,
    "ancillary_spend_level": PropositionClass.standing_role,
    "regional_property_tie": PropositionClass.enduring_affiliation,
    "member_social_tie": PropositionClass.enduring_affiliation,
    "club_or_membership_affiliation": PropositionClass.enduring_affiliation,
    "public_profile_prominence": PropositionClass.standing_role,
    "second_home_owner": PropositionClass.enduring_affiliation,
    "relocation_signal": PropositionClass.recent_event,
    "household_has_children": PropositionClass.enduring_affiliation,
    "recent_life_milestone": PropositionClass.recent_event,
}

_CATEGORY_CLASSES = {
    ClaimCategory.career: PropositionClass.standing_role,
    ClaimCategory.capacity: PropositionClass.standing_role,
    ClaimCategory.regional: PropositionClass.recent_event,
    ClaimCategory.affiliation: PropositionClass.enduring_affiliation,
    ClaimCategory.life_stage: PropositionClass.recent_event,
    ClaimCategory.family: PropositionClass.enduring_affiliation,
    ClaimCategory.public_profile: PropositionClass.standing_role,
    ClaimCategory.education: PropositionClass.enduring_affiliation,
    ClaimCategory.contact: PropositionClass.standing_role,
    ClaimCategory.sourced_staff_note: PropositionClass.recent_event,
}

if set(_SLOT_CLASSES) != {spec.slot_name for spec in DEFAULT_SLOT_INVENTORY}:
    raise RuntimeError("undated confidence slot table must cover DEFAULT_SLOT_INVENTORY")
if set(_CATEGORY_CLASSES) != set(ClaimCategory):
    raise RuntimeError("undated confidence category table must cover ClaimCategory")


def proposition_class_for(
    category: ClaimCategory | str, slot: str | None = None
) -> PropositionClass:
    """Classify a known slot/category; unknown inputs take the conservative recent cap."""
    if slot is not None:
        return _SLOT_CLASSES.get(slot, PropositionClass.recent_event)
    if isinstance(category, str) and category in _SLOT_CLASSES:
        return _SLOT_CLASSES[category]
    try:
        return _CATEGORY_CLASSES[ClaimCategory(category)]
    except (KeyError, ValueError):
        return PropositionClass.recent_event


def undated_confidence_cap(category: ClaimCategory | str, slot: str | None = None) -> float:
    return DEFAULT_UNDATED_POLICY.caps[proposition_class_for(category, slot)]


__all__ = [
    "DEFAULT_UNDATED_POLICY",
    "PropositionClass",
    "UndatedConfidencePolicy",
    "proposition_class_for",
    "undated_confidence_cap",
]
