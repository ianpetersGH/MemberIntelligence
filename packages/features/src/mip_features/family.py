"""Family-context builders that preserve the relative-attribution boundary.

The three measurements in this module are deliberately context lanes.  They never
write a relative's financial or regional fact into a subject lane, and they retain
the source event identifiers so the assembly layer can apply its ordinary one-event
deduplication rule.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import date
from typing import cast

from mip_contracts.assessment import AssessmentDimension, Attribution, MeasurementKind
from mip_contracts.evidence import (
    EvidenceRecord,
    EvidenceRecordKind,
    EvidenceScoringEligibility,
    EvidenceSubjectAttribution,
    EvidenceTemporalStatus,
)
from mip_contracts.features import MeasurementAvailability, MeasurementUnit
from mip_contracts.financial import FinancialRecordDetail
from mip_contracts.person_profile import PersonProfile, ProfileResearchPosture
from mip_contracts.regional import RegionalTieDetail
from mip_contracts.regional_projection import active_records, family_regional_records
from mip_contracts.relationships import (
    RelationshipConfidence,
    RelationshipEdge,
    RelationshipOrigin,
    RelationshipType,
)

from .builder import BuilderInputs, DimensionMeasurement, Uncertainty

FAMILY_RESOURCE_CONTEXT = "family_resource_context"
FAMILY_REGIONAL_CONTEXT = "family_regional_context"
LINEAGE_SUCCESSION_RELEVANCE = "lineage_succession_relevance"
FAMILY_FEATURE_KEYS = (
    FAMILY_RESOURCE_CONTEXT,
    FAMILY_REGIONAL_CONTEXT,
    LINEAGE_SUCCESSION_RELEVANCE,
)

_FAMILY_ATTRIBUTIONS = frozenset(
    {EvidenceSubjectAttribution.parent, EvidenceSubjectAttribution.adult_child}
)
_LINEAGE_TYPES = frozenset(
    {RelationshipType.PARENT, RelationshipType.CHILD, RelationshipType.CHILD_IN_LAW}
)
_CONFIDENCE = {
    RelationshipConfidence.confirmed: 1.0,
    RelationshipConfidence.probable: 0.6,
}
_BUILDER_IDS = {
    FAMILY_RESOURCE_CONTEXT: "mip_features.family.FAMILY_RESOURCE_CONTEXT",
    FAMILY_REGIONAL_CONTEXT: "mip_features.family.FAMILY_REGIONAL_CONTEXT",
    LINEAGE_SUCCESSION_RELEVANCE: "mip_features.family.LINEAGE_SUCCESSION_RELEVANCE",
}
_DECISION_REFS = {
    FAMILY_RESOURCE_CONTEXT: "LOG.md:2026-09-09:#618:relative-capacity-evidence",
    FAMILY_REGIONAL_CONTEXT: "LOG.md:2026-09-09:#618:family-regional-embeddedness",
    LINEAGE_SUCCESSION_RELEVANCE: "LOG.md:2026-09-09:#618:lineage-edge",
}


def _event_id(record: EvidenceRecord) -> str:
    return record.underlying_event_key or str(record.record_id)


def _unique_events(records: Iterable[EvidenceRecord]) -> tuple[EvidenceRecord, ...]:
    """Retain the first sourced record for each underlying event."""

    by_event: dict[str, EvidenceRecord] = {}
    for record in records:
        by_event.setdefault(_event_id(record), record)
    return tuple(by_event.values())


def _is_readable_assertion(record: EvidenceRecord) -> bool:
    """Keep unresolved qualifiers and contradicted evidence out of positive context."""

    return (
        record.record_kind is EvidenceRecordKind.assertion
        and record.temporal_status is not EvidenceTemporalStatus.contradicted
        and record.scoring_eligibility is EvidenceScoringEligibility.non_scoring
    )


def _source_interval(
    records: Iterable[EvidenceRecord],
) -> tuple[date | None, date | None]:
    dates = tuple(record.source_date for record in records if record.source_date is not None)
    return (min(dates), max(dates)) if dates else (None, None)


def _unavailable(
    inputs: BuilderInputs,
    profile: PersonProfile,
    *,
    key: str,
    basis: str,
    explanation: str,
    availability: MeasurementAvailability = MeasurementAvailability.unavailable_no_source,
) -> DimensionMeasurement:
    return DimensionMeasurement(
        household_id=inputs.household_id,
        person_id=str(profile.person_id),
        feature_key=key,
        feature_version=1,
        dimension=(
            AssessmentDimension.regional_attachment
            if key == FAMILY_REGIONAL_CONTEXT
            else (
                AssessmentDimension.member_relationships
                if key == LINEAGE_SUCCESSION_RELEVANCE
                else AssessmentDimension.capacity
            )
        ),
        unit=(
            MeasurementUnit.minor_units
            if key == FAMILY_RESOURCE_CONTEXT
            else MeasurementUnit.item_count
        ),
        attribution=(
            Attribution.confirmed_direct
            if key == LINEAGE_SUCCESSION_RELEVANCE
            else Attribution.family_proxy
        ),
        availability=availability,
        status=MeasurementKind.descriptive,
        as_of=inputs.as_of,
        uncertainty=Uncertainty(confidence=0.0, basis=basis),
        builder_id=_BUILDER_IDS[key],
        admission_decision_ref=_DECISION_REFS[key],
        explanation=explanation,
    )


def _resource_measurement(
    inputs: BuilderInputs, profile: PersonProfile, records: tuple[EvidenceRecord, ...]
) -> DimensionMeasurement:
    eligible = _unique_events(
        record
        for record in records
        if record.subject_attribution in _FAMILY_ATTRIBUTIONS
        and _is_readable_assertion(record)
        and isinstance(record.detail, FinancialRecordDetail)
        and (
            record.detail.amount_minor_units is not None
            or record.detail.band_low is not None
            or record.detail.band_high is not None
        )
    )
    if not eligible:
        return _unavailable(
            inputs,
            profile,
            key=FAMILY_RESOURCE_CONTEXT,
            basis="No parent- or adult-child-attributed stated amount is available.",
            explanation="No sourced relative financial context is available.",
        )

    details = tuple(cast(FinancialRecordDetail, record.detail) for record in eligible)
    currencies = {detail.currency for detail in details}
    if len(currencies) != 1 or None in currencies:
        source_start, source_end = _source_interval(eligible)
        return DimensionMeasurement(
            household_id=inputs.household_id,
            person_id=str(profile.person_id),
            feature_key=FAMILY_RESOURCE_CONTEXT,
            feature_version=1,
            dimension=AssessmentDimension.capacity,
            unit=MeasurementUnit.minor_units,
            attribution=Attribution.family_proxy,
            availability=MeasurementAvailability.contradicted,
            status=MeasurementKind.descriptive,
            as_of=inputs.as_of,
            source_interval_start=source_start,
            source_interval_end=source_end,
            uncertainty=Uncertainty(
                confidence=0.0,
                basis="Relative amounts have incompatible stated currencies and are not compared.",
            ),
            contributing_event_ids=tuple(_event_id(record) for record in eligible),
            contributing_record_ids=tuple(str(record.record_id) for record in eligible),
            builder_id=_BUILDER_IDS[FAMILY_RESOURCE_CONTEXT],
            admission_decision_ref=_DECISION_REFS[FAMILY_RESOURCE_CONTEXT],
            explanation="Relative financial context remains separate because its currencies differ.",
        )

    lows = [
        detail.amount_minor_units if detail.amount_minor_units is not None else detail.band_low
        for detail in details
    ]
    highs = [
        detail.amount_minor_units if detail.amount_minor_units is not None else detail.band_high
        for detail in details
    ]
    low_values = [value for value in lows if value is not None]
    high_values = [value for value in highs if value is not None]
    source_start, source_end = _source_interval(eligible)
    return DimensionMeasurement(
        household_id=inputs.household_id,
        person_id=str(profile.person_id),
        feature_key=FAMILY_RESOURCE_CONTEXT,
        feature_version=1,
        dimension=AssessmentDimension.capacity,
        unit=MeasurementUnit.minor_units,
        band_low=min(low_values) if low_values else None,
        band_high=max(high_values) if high_values else None,
        currency=next(iter(currencies)),
        attribution=Attribution.family_proxy,
        availability=MeasurementAvailability.available,
        status=MeasurementKind.descriptive,
        as_of=inputs.as_of,
        source_interval_start=source_start,
        source_interval_end=source_end,
        uncertainty=Uncertainty(
            confidence=0.6,
            basis="Typed parent/adult-child attribution; amounts remain relative context.",
        ),
        contributing_event_ids=tuple(_event_id(record) for record in eligible),
        contributing_record_ids=tuple(str(record.record_id) for record in eligible),
        builder_id=_BUILDER_IDS[FAMILY_RESOURCE_CONTEXT],
        admission_decision_ref=_DECISION_REFS[FAMILY_RESOURCE_CONTEXT],
        explanation="Sourced parent/adult-child amounts are family context, not the subject's wealth.",
    )


def _regional_measurement(
    inputs: BuilderInputs, profile: PersonProfile, records: tuple[EvidenceRecord, ...]
) -> DimensionMeasurement:
    eligible = _unique_events(
        record
        for record in family_regional_records(records)
        if _is_readable_assertion(record)
        and isinstance(record.detail, RegionalTieDetail)
        and record.detail.in_target_region
    )
    if not eligible:
        return _unavailable(
            inputs,
            profile,
            key=FAMILY_REGIONAL_CONTEXT,
            basis="No in-target parent- or adult-child regional event is available.",
            explanation="No sourced relative regional context is available.",
        )
    source_start, source_end = _source_interval(eligible)
    return DimensionMeasurement(
        household_id=inputs.household_id,
        person_id=str(profile.person_id),
        feature_key=FAMILY_REGIONAL_CONTEXT,
        feature_version=1,
        dimension=AssessmentDimension.regional_attachment,
        unit=MeasurementUnit.item_count,
        value=float(len(eligible)),
        attribution=Attribution.family_proxy,
        availability=MeasurementAvailability.available,
        status=MeasurementKind.descriptive,
        as_of=inputs.as_of,
        source_interval_start=source_start,
        source_interval_end=source_end,
        uncertainty=Uncertainty(
            confidence=0.6,
            basis="Typed parent/adult-child regional records remain relative context.",
        ),
        contributing_event_ids=tuple(_event_id(record) for record in eligible),
        contributing_record_ids=tuple(str(record.record_id) for record in eligible),
        builder_id=_BUILDER_IDS[FAMILY_REGIONAL_CONTEXT],
        admission_decision_ref=_DECISION_REFS[FAMILY_REGIONAL_CONTEXT],
        explanation="Distinct in-target relative events are context, never the subject's regional tie.",
    )


def _lineage_measurement(
    inputs: BuilderInputs, profile: PersonProfile, edges: tuple[RelationshipEdge, ...]
) -> DimensionMeasurement:
    relevant = tuple(
        edge
        for edge in edges
        if not edge.superseded
        and (edge.valid_from is None or edge.valid_from.date() <= inputs.as_of)
        and (edge.valid_to is None or edge.valid_to.date() >= inputs.as_of)
        and str(profile.person_id) in edge.pair
        and edge.relationship_type in _LINEAGE_TYPES
        and edge.confidence in _CONFIDENCE
    )
    if not relevant:
        return _unavailable(
            inputs,
            profile,
            key=LINEAGE_SUCCESSION_RELEVANCE,
            basis="No live confirmed or probable parent/child lineage edge is available.",
            explanation="No sourced live lineage context is available.",
        )
    by_pair: dict[tuple[str, str], RelationshipEdge] = {}
    for edge in relevant:
        current = by_pair.get(edge.pair)
        if (
            current is None
            or (
                edge.origin is RelationshipOrigin.first_party
                and current.origin is not RelationshipOrigin.first_party
            )
            or (
                edge.origin is current.origin
                and _CONFIDENCE[edge.confidence] > _CONFIDENCE[current.confidence]
            )
        ):
            by_pair[edge.pair] = edge
    selected = tuple(by_pair.values())[:2]
    valid_from = tuple(edge.valid_from.date() for edge in selected if edge.valid_from is not None)
    valid_to = tuple(edge.valid_to.date() for edge in selected if edge.valid_to is not None)
    return DimensionMeasurement(
        household_id=inputs.household_id,
        person_id=str(profile.person_id),
        feature_key=LINEAGE_SUCCESSION_RELEVANCE,
        feature_version=1,
        dimension=AssessmentDimension.member_relationships,
        unit=MeasurementUnit.item_count,
        value=float(len(selected)),
        attribution=Attribution.confirmed_direct,
        availability=MeasurementAvailability.available,
        status=MeasurementKind.descriptive,
        as_of=inputs.as_of,
        source_interval_start=min(valid_from) if valid_from else None,
        source_interval_end=max(valid_to) if valid_to else None,
        uncertainty=Uncertainty(
            confidence=max(_CONFIDENCE[edge.confidence] for edge in selected),
            basis="Live confirmed/probable lineage edges, with first-party precedence supplied upstream.",
        ),
        contributing_event_ids=tuple(edge.edge_id for edge in selected),
        contributing_record_ids=tuple(edge.edge_id for edge in selected),
        builder_id=_BUILDER_IDS[LINEAGE_SUCCESSION_RELEVANCE],
        admission_decision_ref=_DECISION_REFS[LINEAGE_SUCCESSION_RELEVANCE],
        explanation="Live parent/child lineage edges are succession context, capped at two.",
    )


class FamilyBuilder:
    """Build family context only for already-confirmed profiled subjects."""

    builder_id = "mip_features.family.FAMILY_BUILDER"
    feature_keys = FAMILY_FEATURE_KEYS
    dimension = AssessmentDimension.member_relationships

    def build(self, inputs: BuilderInputs) -> tuple[DimensionMeasurement, ...]:
        records = active_records(inputs.records)
        return tuple(
            measurement
            for profile in inputs.profiles
            for measurement in (
                tuple(
                    _unavailable(
                        inputs,
                        profile,
                        key=key,
                        basis="The subject identity is ambiguous.",
                        explanation="Family context is unavailable until identity is confirmed.",
                        availability=(MeasurementAvailability.unavailable_identity_unconfirmed),
                    )
                    for key in FAMILY_FEATURE_KEYS
                )
                if profile.research_posture is ProfileResearchPosture.ambiguous
                else (
                    _resource_measurement(inputs, profile, records),
                    _regional_measurement(inputs, profile, records),
                    _lineage_measurement(inputs, profile, inputs.relationship_edges),
                )
            )
        )


__all__ = [
    "FAMILY_FEATURE_KEYS",
    "FAMILY_REGIONAL_CONTEXT",
    "FAMILY_RESOURCE_CONTEXT",
    "LINEAGE_SUCCESSION_RELEVANCE",
    "FamilyBuilder",
]
