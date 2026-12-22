"""Project persisted household assessments onto the dossier render contract.

This module intentionally contains no scoring arithmetic.  The assessment engine owns all
numeric values; the composition root only changes their representation into reader-facing
labels and state explanations.
"""

from __future__ import annotations

from mip_contracts.assessment import (
    AssessmentDimension,
    AvailabilityState,
    HouseholdAssessment,
    MeasurementKind,
)
from mip_contracts.render import RenderAssessment, RenderDimension

_DIMENSION_TITLES = {
    AssessmentDimension.capacity: "Capacity",
    AssessmentDimension.engagement: "Engagement",
    AssessmentDimension.use_case_fit: "Membership use-case fit",
    AssessmentDimension.regional_attachment: "Regional attachment/access",
    AssessmentDimension.member_relationships: "Member relationships",
    AssessmentDimension.buying_readiness: "Buying readiness",
}
_DIMENSION_ORDER = {dimension: index for index, dimension in enumerate(AssessmentDimension)}

_STATE_STATEMENTS = {
    AvailabilityState.observed: "Recorded evidence supports this dimension.",
    AvailabilityState.sparse_positive: "Recorded evidence shows a limited positive signal.",
    AvailabilityState.confirmed_low: "Recorded evidence confirms a low reading.",
    AvailabilityState.conflicting: "Recorded evidence contains conflicting signals.",
    AvailabilityState.unknown: "This dimension is not yet known.",
    AvailabilityState.unavailable: "This input is unavailable.",
}

_UNAVAILABLE_REASONS = {
    "engagement_unavailable": "Club systems not connected.",
}


def _measurement_kind(assessment: HouseholdAssessment) -> MeasurementKind:
    """Return the persisted measurement kind without ranking or averaging it.

    The present assessment schema stamps kind on each contributing measurement rather than
    duplicating it on the household roll-up.  The released engine emits one kind per
    assessment.  An all-missing assessment has no contributing measurement and therefore
    uses the engine's frozen provisional default.
    """

    kinds = {
        measurement.kind
        for dimension in assessment.dimensions
        for measurement in dimension.measurements
    }
    if not kinds:
        return MeasurementKind.provisional_heuristic
    if len(kinds) != 1:
        raise ValueError("persisted assessment has multiple measurement kinds")
    return next(iter(kinds))


def _unavailable_reason(dimension: object) -> str | None:
    reason_codes = {
        code
        for measurement in getattr(dimension, "measurements", ())
        for code in measurement.reason_codes
    }
    for code in sorted(reason_codes):
        if code in _UNAVAILABLE_REASONS:
            return _UNAVAILABLE_REASONS[code]
    return "No source is available for this input."


def render_assessment_for(assessment: HouseholdAssessment | None) -> RenderAssessment | None:
    """Map a persisted assessment field-for-field onto :class:`RenderAssessment`.

    ``None`` deliberately remains absent: no current assessment is not a zero opportunity.
    """

    if assessment is None:
        return None
    return RenderAssessment(
        weights_version=assessment.weights_version,
        kind=_measurement_kind(assessment).value,
        opportunity_point=assessment.opportunity_point,
        ranking_opportunity_point=assessment.ranking_opportunity_point,
        readiness_state=assessment.readiness_state.value,
        readiness_point=assessment.readiness_point,
        confidence=assessment.confidence,
        completeness=assessment.completeness,
        unavailable_share=assessment.unavailable_share,
        assessment_state=assessment.assessment_state.value,
        lane=assessment.lane.value,
        dimensions=tuple(
            RenderDimension(
                dimension=dimension.dimension.value,
                title=_DIMENSION_TITLES[dimension.dimension],
                state=dimension.state.value,
                value=dimension.value,
                confidence=dimension.confidence,
                unavailable_reason=(
                    _unavailable_reason(dimension)
                    if dimension.state is AvailabilityState.unavailable
                    else None
                ),
                statement=_STATE_STATEMENTS[dimension.state],
                contributing_event_keys=dimension.deduplicated_event_keys,
            )
            # ``HouseholdAssessment`` guarantees totality but deliberately does not make
            # persistence order part of its contract.  The render contract does: keep the
            # reader-facing declaration order without changing any scored value.
            for dimension in sorted(
                assessment.dimensions, key=lambda row: _DIMENSION_ORDER[row.dimension]
            )
        ),
        caps_applied=assessment.caps_applied,
        as_of=assessment.as_of.isoformat() if assessment.as_of is not None else None,
    )


__all__ = ["render_assessment_for"]
