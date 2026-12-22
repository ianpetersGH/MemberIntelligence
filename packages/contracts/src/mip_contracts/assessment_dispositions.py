"""Canonical Issue #601 dispositions for slots and calibration candidates.

This module is deliberately data-only.  A disposition describes how a source measure
may be used by a future producer; it is not an admission decision and it does not
change the calibration registry.  Keeping the tables here also lets feature producers
and renderers consume one frozen vocabulary without importing a domain layer.
"""

from __future__ import annotations

from enum import StrEnum
from types import MappingProxyType
from typing import Literal, TypeAlias

from pydantic import BaseModel, ConfigDict, StringConstraints, model_validator
from typing_extensions import Annotated

from .assessment import AssessmentDimension

NonEmpty = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
DimensionScope: TypeAlias = AssessmentDimension | Literal["all"] | tuple[AssessmentDimension, ...]


class DispositionAction(StrEnum):
    """How a current slot or candidate relates to the six-dimension contract."""

    keep = "keep"
    move = "move"
    split = "split"  # type: ignore[assignment]
    replace = "replace"  # type: ignore[assignment]
    context = "context"
    remove = "remove"  # type: ignore[assignment]


class DispositionKind(StrEnum):
    """The producer class implied by a disposition."""

    descriptive = "descriptive"
    provisional_heuristic = "provisional_heuristic"
    needs_fitted_evidence = "needs_fitted_evidence"


# A producer class is the same vocabulary as the row's ``kind``.  The alias is useful
# to callers that refer to the column by its implementation meaning.
ProducerClass = DispositionKind


class Disposition(BaseModel):
    """One immutable row in either disposition matrix."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    key: NonEmpty
    action: DispositionAction
    dimension: DimensionScope | None = None
    kind: DispositionKind | None = None
    reason: NonEmpty

    @model_validator(mode="after")
    def _validate_row_invariants(self) -> Disposition:
        if self.action is DispositionAction.remove and (
            self.dimension is not None or self.kind is not None
        ):
            raise ValueError("removed dispositions cannot name a dimension or producer class")
        if (
            self.action not in {DispositionAction.remove, DispositionAction.context}
            and self.kind is None
        ):
            raise ValueError("non-removed dispositions must name a producer class")
        return self


def _row(
    key: str,
    action: DispositionAction,
    dimension: DimensionScope | None,
    kind: DispositionKind | None,
    reason: str,
) -> Disposition:
    return Disposition(key=key, action=action, dimension=dimension, kind=kind, reason=reason)


_DESCRIPTIVE = DispositionKind.descriptive
_HEURISTIC = DispositionKind.provisional_heuristic
_FITTED = DispositionKind.needs_fitted_evidence
_ALL: Literal["all"] = "all"


_SLOT_ROWS = (
    _row(
        "capacity_band",
        DispositionAction.keep,
        AssessmentDimension.capacity,
        _HEURISTIC,
        "legacy band until #618's affordability band replaces its producer; values 0.25/0.50/0.75/1.00 by band.",
    ),
    _row(
        "liquidity_event",
        DispositionAction.split,
        AssessmentDimension.capacity,
        _DESCRIPTIVE,
        "personal-attributed events may feed capacity; company financing is company_scale_context_only.",
    ),
    _row(
        "exec_or_founder_role",
        DispositionAction.keep,
        AssessmentDimension.capacity,
        _HEURISTIC,
        "role proxy capped at 0.50 of capacity value; never entity scale.",
    ),
    _row(
        "philanthropic_capacity",
        DispositionAction.keep,
        AssessmentDimension.capacity,
        _DESCRIPTIVE,
        "amount ranges remain ranges; source-use restrictions are upstream constraints, not a weight.",
    ),
    _row(
        "visit_frequency",
        DispositionAction.keep,
        AssessmentDimension.engagement,
        _DESCRIPTIVE,
        "unavailable until a working behavioral producer; future field is visits_per_season.",
    ),
    _row(
        "pass_or_ticket_tier",
        DispositionAction.keep,
        AssessmentDimension.engagement,
        _DESCRIPTIVE,
        "sparse current source via season_pass or premium_ticket; otherwise unavailable.",
    ),
    _row(
        "ancillary_spend_level",
        DispositionAction.keep,
        AssessmentDimension.engagement,
        _DESCRIPTIVE,
        "unavailable until a working RETAIL producer.",
    ),
    _row(
        "regional_property_tie",
        DispositionAction.move,
        AssessmentDimension.regional_attachment,
        _DESCRIPTIVE,
        "moved from affinity; a joint instrument deduplicates by event key.",
    ),
    _row(
        "member_social_tie",
        DispositionAction.split,
        AssessmentDimension.member_relationships,
        _DESCRIPTIVE,
        "confirmed direct ties use normalized weight; possible introduction paths are separately labelled and capped.",
    ),
    _row(
        "club_or_membership_affiliation",
        DispositionAction.move,
        AssessmentDimension.use_case_fit,
        _HEURISTIC,
        "moved from affinity; relevance-weighted by #618.",
    ),
    _row(
        "public_profile_prominence",
        DispositionAction.context,
        AssessmentDimension.use_case_fit,
        _DESCRIPTIVE,
        "render-only context excluded from every dimension weight.",
    ),
    _row(
        "second_home_owner",
        DispositionAction.move,
        AssessmentDimension.regional_attachment,
        _DESCRIPTIVE,
        "moved from intent; never readiness.",
    ),
    _row(
        "relocation_signal",
        DispositionAction.move,
        AssessmentDimension.regional_attachment,
        _DESCRIPTIVE,
        "dated move into the target region; recency is context for readiness and has zero readiness weight.",
    ),
    _row(
        "household_has_children",
        DispositionAction.move,
        AssessmentDimension.use_case_fit,
        _DESCRIPTIVE,
        "household use-case context; never authorizes creation of another profile.",
    ),
    _row(
        "recent_life_milestone",
        DispositionAction.move,
        AssessmentDimension.use_case_fit,
        _HEURISTIC,
        "low weight inside use_case_fit; undated evidence never counts as recent.",
    ),
)


_CANDIDATE_ROWS = (
    _row(
        "evidence-record-count",
        DispositionAction.remove,
        None,
        None,
        "stored report count is never a feature.",
    ),
    _row(
        "distinct-underlying-event-count",
        DispositionAction.keep,
        (AssessmentDimension.capacity, AssessmentDimension.regional_attachment),
        _FITTED,
        "bounded and deduplicated by event key; #618 may test it per producer.",
    ),
    _row(
        "contradiction-state-as-penalty",
        DispositionAction.remove,
        None,
        None,
        "a dispute is not a negative fact about a household.",
    ),
    _row(
        "confidence-and-recency-qualification",
        DispositionAction.keep,
        _ALL,
        _DESCRIPTIVE,
        "qualifies measurement confidence and freshness_days; claim-type calibration belongs upstream.",
    ),
    _row(
        "regional-property-tie-from-joint-instrument",
        DispositionAction.keep,
        AssessmentDimension.regional_attachment,
        _DESCRIPTIVE,
        "one instrument receives one credit across profiles.",
    ),
    _row(
        "additional-support-raises-slot-confidence",
        DispositionAction.keep,
        _ALL,
        _HEURISTIC,
        "additional support may raise confidence, never value by citation count.",
    ),
    _row(
        "human-resolution-confers-eligibility",
        DispositionAction.remove,
        None,
        None,
        "factual resolution is not scoring admission.",
    ),
    _row(
        "relationship-graph-edge",
        DispositionAction.move,
        AssessmentDimension.member_relationships,
        _FITTED,
        "a verified edge may become confirmed_direct; a research-only edge stays context.",
    ),
    _row(
        "narrative-audit-record",
        DispositionAction.context,
        None,
        None,
        "unmapped narrative does not score.",
    ),
    _row(
        "role-timeline",
        DispositionAction.context,
        AssessmentDimension.capacity,
        _FITTED,
        "display now; test career patterns only under #618/#622.",
    ),
    _row(
        "exec-or-founder-role-slot",
        DispositionAction.keep,
        AssessmentDimension.capacity,
        _HEURISTIC,
        "one dimension, with no copies for additional roles.",
    ),
    _row(
        "governance-portfolio-breadth",
        DispositionAction.keep,
        AssessmentDimension.capacity,
        _FITTED,
        "bounded count of independent roles, capped and evaluated before admission.",
    ),
    _row(
        "role-tenure-longevity",
        DispositionAction.context,
        AssessmentDimension.capacity,
        _FITTED,
        "test only.",
    ),
    _row(
        "award-fellowship-prominence",
        DispositionAction.context,
        AssessmentDimension.use_case_fit,
        _FITTED,
        "sourced achievement context; no publicity reward.",
    ),
    _row(
        "institutional-membership-affinity",
        DispositionAction.keep,
        AssessmentDimension.use_case_fit,
        _HEURISTIC,
        "relevant club or institution memberships; boost-only semantics cannot move below unknown.",
    ),
    _row(
        "career-transition-milestone",
        DispositionAction.context,
        AssessmentDimension.use_case_fit,
        _FITTED,
        "dated changes only.",
    ),
    _row(
        "personal-capacity-indicator",
        DispositionAction.keep,
        AssessmentDimension.capacity,
        _DESCRIPTIVE,
        "attributed amounts or ranges produce an affordability band; #618 implements.",
    ),
    _row(
        "liquidity-event-slot",
        DispositionAction.keep,
        AssessmentDimension.capacity,
        _DESCRIPTIVE,
        "personal-attributed events only; company financing never fills it.",
    ),
    _row(
        "entity-scale-as-capacity",
        DispositionAction.context,
        AssessmentDimension.capacity,
        _DESCRIPTIVE,
        "render as company_scale_context_only with attribution and weight 0.0; never personal wealth.",
    ),
    _row(
        "philanthropic-capacity-from-donor-band",
        DispositionAction.keep,
        AssessmentDimension.capacity,
        _DESCRIPTIVE,
        "a range stays a range.",
    ),
    _row(
        "property-assessed-value-as-capacity",
        DispositionAction.replace,
        AssessmentDimension.capacity,
        _FITTED,
        "ownership-adjusted and holder-named value only; default weight zero until tested.",
    ),
    _row(
        "regional-embeddedness-breadth",
        DispositionAction.keep,
        AssessmentDimension.regional_attachment,
        _HEURISTIC,
        "bounded breadth of target-region ties.",
    ),
    _row(
        "family-regional-embeddedness",
        DispositionAction.context,
        AssessmentDimension.regional_attachment,
        _FITTED,
        "a relative's tie is family_proxy context unless separately admitted.",
    ),
    _row(
        "second-home-owner-slot",
        DispositionAction.keep,
        AssessmentDimension.regional_attachment,
        _DESCRIPTIVE,
        "one dimension; repeat reports do not multiply it.",
    ),
    _row(
        "relocation-signal-slot",
        DispositionAction.keep,
        AssessmentDimension.regional_attachment,
        _DESCRIPTIVE,
        "an undated residence never fills it.",
    ),
    _row(
        "regional-tie-region-count",
        DispositionAction.remove,
        None,
        None,
        "region count is not regional attachment.",
    ),
    _row(
        "spouse-affinity-evidence",
        DispositionAction.move,
        AssessmentDimension.use_case_fit,
        _FITTED,
        "verified partner affinity rolls up from that person's profile, not as a proxy.",
    ),
    _row(
        "relative-capacity-evidence",
        DispositionAction.replace,
        AssessmentDimension.capacity,
        _FITTED,
        "family_proxy context is capped at family_proxy_max and never attributed as personal.",
    ),
    _row(
        "lineage-edge",
        DispositionAction.move,
        AssessmentDimension.use_case_fit,
        _FITTED,
        "test a multigenerational use case; no automatic capacity transfer.",
    ),
    _row(
        "age-or-life-stage-band",
        DispositionAction.move,
        AssessmentDimension.use_case_fit,
        _FITTED,
        "continuous life-stage context with no eligibility cliff.",
    ),
    _row(
        "household-has-children-slot",
        DispositionAction.keep,
        AssessmentDimension.use_case_fit,
        _DESCRIPTIVE,
        "never authorizes another person's profile.",
    ),
    _row(
        "education-attendance-record",
        DispositionAction.move,
        AssessmentDimension.use_case_fit,
        _FITTED,
        "person-anchored attendance only.",
    ),
    _row(
        "school-prestige",
        DispositionAction.replace,
        AssessmentDimension.use_case_fit,
        _FITTED,
        "test a declared institution characteristic; never fabricate prestige; default weight zero.",
    ),
    _row(
        "education-overlap-with-members",
        DispositionAction.move,
        AssessmentDimension.member_relationships,
        _DESCRIPTIVE,
        "possible_path attribution is capped; #257 derives and #450 renders.",
    ),
    _row(
        "generalized-connection-path",
        DispositionAction.move,
        AssessmentDimension.member_relationships,
        _FITTED,
        "bounded, labelled possible-path experiments.",
    ),
    _row(
        "member-social-tie-slot",
        DispositionAction.keep,
        AssessmentDimension.member_relationships,
        _DESCRIPTIVE,
        "confirmed_direct only; institutional overlap never resolves it.",
    ),
    _row("public-profile-prominence-slot", DispositionAction.context, None, None, "weight zero."),
    _row("press-coverage-volume", DispositionAction.remove, None, None, "no publicity reward."),
    _row(
        "both-strong-bonus",
        DispositionAction.replace,
        None,
        _FITTED,
        "superseded by max-based roll-up; a household bonus is a #622 experiment, not a default.",
    ),
    _row(
        "profile-count",
        DispositionAction.remove,
        None,
        None,
        "more profiles is not more opportunity.",
    ),
    _row(
        "monotone-household-projection",
        DispositionAction.keep,
        _ALL,
        _DESCRIPTIVE,
        "the max/OR household aggregation rule itself.",
    ),
)


SLOT_DISPOSITIONS = MappingProxyType({row.key: row for row in _SLOT_ROWS})
CANDIDATE_DISPOSITIONS = MappingProxyType({row.key: row for row in _CANDIDATE_ROWS})


def disposition_for(key: str) -> Disposition:
    """Return the canonical row for a slot or candidate key."""

    try:
        return SLOT_DISPOSITIONS[key]
    except KeyError:
        try:
            return CANDIDATE_DISPOSITIONS[key]
        except KeyError:
            raise KeyError(key) from None


__all__ = [
    "CANDIDATE_DISPOSITIONS",
    "DimensionScope",
    "Disposition",
    "DispositionAction",
    "DispositionKind",
    "ProducerClass",
    "SLOT_DISPOSITIONS",
    "disposition_for",
]
