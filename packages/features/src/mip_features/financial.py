"""Financial feature producers for #618's C17, C19, and C21 routes.

The registry is the production producer contract. It names three concrete objects in
``mip_features.capacity``; this module implements them and deliberately emits no new row
for C18 or C20, whose S1 disposition is ``keep_canonical``.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import date

from mip_contracts.assessment import AssessmentDimension, Attribution, MeasurementKind
from mip_contracts.evidence import (
    EvidenceRecord,
    EvidenceRecordKind,
    EvidenceSubjectAttribution,
    EvidenceTemporalStatus,
)
from mip_contracts.features import MeasurementAvailability, MeasurementUnit
from mip_contracts.financial import FinancialRecordDetail, FinancialRecordSubtype
from mip_contracts.financial_projection import (
    distinct_financial_events,
    may_be_considered_for_a_household_feature,
    may_be_considered_for_personal_capacity,
    named_holder_groundings,
    qualifiers_for,
    stated_amounts,
)
from mip_contracts.ids import PersonId
from mip_contracts.person_profile import PersonProfile, ProfileResearchPosture
from mip_contracts.regional import RegionalTieDetail
from mip_contracts.regional_projection import profiles_grounded_by

from .builder import BuilderInputs, DimensionMeasurement, Uncertainty

PERSONAL_FEATURE_KEYS = (
    "personal_capacity_estimate",
    "personal_liquidity_event_count",
)
AFFILIATED_FEATURE_KEYS = ("affiliated_entity_scale",)
PROPERTY_FEATURE_KEYS = ("owned_property_assessed_value",)
FINANCIAL_FEATURE_KEYS = PERSONAL_FEATURE_KEYS + AFFILIATED_FEATURE_KEYS + PROPERTY_FEATURE_KEYS

_PERSONAL_PRODUCER = "mip_features.capacity.PERSONAL_CAPACITY_ESTIMATE"
_AFFILIATED_PRODUCER = "mip_features.capacity.AFFILIATED_ENTITY_SCALE"
_PROPERTY_PRODUCER = "mip_features.capacity.OWNED_PROPERTY_ASSESSED_VALUE"


@dataclass(frozen=True)
class _FinancialProducer:
    """One registry-named financial producer over S2's injected input contract."""

    builder_id: str
    feature_keys: tuple[str, ...]
    _build_route: Callable[[BuilderInputs, str], tuple[DimensionMeasurement, ...]]
    dimension: AssessmentDimension = AssessmentDimension.capacity

    def build(self, inputs: BuilderInputs) -> tuple[DimensionMeasurement, ...]:
        return self._build_route(inputs, self.builder_id)


def _event_id(record: EvidenceRecord) -> str:
    return record.underlying_event_key or str(record.record_id)


def _eligible_profiles(inputs: BuilderInputs) -> tuple[PersonProfile, ...]:
    return tuple(
        profile
        for profile in inputs.profiles
        if profile.research_posture is not ProfileResearchPosture.ambiguous
    )


def _records_for_profile(
    records: Iterable[EvidenceRecord], profile: PersonProfile, *, legacy_unambiguous: bool
) -> tuple[EvidenceRecord, ...]:
    """Attach modern rows exactly and legacy person-less rows only for one-profile input."""
    return tuple(
        record
        for record in records
        if record.person_id == profile.person_id
        or (
            legacy_unambiguous
            and record.person_id is None
            and record.subject_attribution is EvidenceSubjectAttribution.primary_person
        )
    )


def _is_readable_assertion(record: EvidenceRecord) -> bool:
    return (
        record.record_kind is EvidenceRecordKind.assertion
        and record.temporal_status is not EvidenceTemporalStatus.contradicted
    )


def _dates(records: Iterable[EvidenceRecord]) -> tuple[date, ...]:
    return tuple(record.source_date for record in records if record.source_date is not None)


def _ordered_records(records: Iterable[EvidenceRecord]) -> tuple[EvidenceRecord, ...]:
    """Retain every source row while normalising event order through the landed projection."""
    rows = tuple(records)
    order = distinct_financial_events(rows)
    rank = {event_id: index for index, event_id in enumerate(order)}
    return tuple(sorted(rows, key=lambda row: (rank[_event_id(row)], str(row.record_id))))


def _bounds(records: Iterable[EvidenceRecord]) -> tuple[int | None, int | None, str | None]:
    amounts = stated_amounts(records)
    if not amounts:
        return None, None, None
    currencies = {amount.currency for amount in amounts}
    if len(currencies) != 1:
        return None, None, None
    lows: list[int] = []
    highs: list[int] = []
    for amount in amounts:
        low = amount.minor_units if amount.minor_units is not None else amount.band_low
        high = amount.minor_units if amount.minor_units is not None else amount.band_high
        if low is not None:
            lows.append(low)
        if high is not None:
            highs.append(high)
    return min(lows) if lows else None, max(highs) if highs else None, next(iter(currencies))


def _measurement(
    inputs: BuilderInputs,
    *,
    builder_id: str,
    key: str,
    attribution: Attribution,
    person_id: PersonId | None,
    unit: MeasurementUnit,
    status: MeasurementKind,
    explanation: str,
    records: Sequence[EvidenceRecord] = (),
    availability: MeasurementAvailability = MeasurementAvailability.available,
    value: float | None = None,
    band_low: int | None = None,
    band_high: int | None = None,
    currency: str | None = None,
) -> DimensionMeasurement:
    dates = _dates(records)
    return DimensionMeasurement(
        household_id=inputs.household_id,
        person_id=None if attribution is Attribution.household_joint else person_id,
        feature_key=key,
        feature_version=1,
        dimension=AssessmentDimension.capacity,
        unit=unit,
        value=value,
        band_low=band_low,
        band_high=band_high,
        currency=currency,
        attribution=attribution,
        source_interval_start=min(dates) if dates else None,
        source_interval_end=max(dates) if dates else None,
        as_of=inputs.as_of,
        uncertainty=Uncertainty(
            0.9 if availability is MeasurementAvailability.available else 0.0,
            (
                "Distinct source-grounded financial events."
                if availability is MeasurementAvailability.available
                else availability.value
            ),
        ),
        availability=availability,
        contributing_event_ids=(
            distinct_financial_events(records)
            if availability is MeasurementAvailability.available
            else ()
        ),
        contributing_record_ids=(
            tuple(dict.fromkeys(str(record.record_id) for record in records))
            if availability is MeasurementAvailability.available
            else ()
        ),
        status=status,
        builder_id=builder_id,
        explanation=explanation,
    )


def _unavailable_for_profile(
    inputs: BuilderInputs,
    *,
    profile: PersonProfile,
    builder_id: str,
    key: str,
    availability: MeasurementAvailability,
    unit: MeasurementUnit,
    status: MeasurementKind,
    attribution: Attribution = Attribution.personal,
) -> DimensionMeasurement:
    return _measurement(
        inputs,
        builder_id=builder_id,
        key=key,
        attribution=attribution,
        person_id=profile.person_id,
        unit=unit,
        status=status,
        availability=availability,
        explanation=f"No eligible sourced {key.replace('_', ' ')} is available for {profile.display_name}.",
    )


def _personal_reason(
    records: Iterable[EvidenceRecord], profile: PersonProfile, *, legacy_unambiguous: bool
) -> MeasurementAvailability:
    profile_rows = _records_for_profile(records, profile, legacy_unambiguous=legacy_unambiguous)
    if any(
        isinstance(record.detail, FinancialRecordDetail)
        and record.detail.personal_bridge_supported
        and record.subject_attribution is EvidenceSubjectAttribution.primary_person
        and record.temporal_status is EvidenceTemporalStatus.contradicted
        for record in profile_rows
    ):
        return MeasurementAvailability.contradicted
    return MeasurementAvailability.unavailable_no_source


def _build_personal(inputs: BuilderInputs, builder_id: str) -> tuple[DimensionMeasurement, ...]:
    output: list[DimensionMeasurement] = []
    legacy_unambiguous = len(inputs.profiles) == 1
    for profile in inputs.profiles:
        if profile.research_posture is ProfileResearchPosture.ambiguous:
            for key, unit in (
                ("personal_capacity_estimate", MeasurementUnit.minor_units),
                ("personal_liquidity_event_count", MeasurementUnit.item_count),
            ):
                output.append(
                    _unavailable_for_profile(
                        inputs,
                        profile=profile,
                        builder_id=builder_id,
                        key=key,
                        availability=MeasurementAvailability.unavailable_identity_unconfirmed,
                        unit=unit,
                        status=MeasurementKind.descriptive,
                    )
                )
            continue

        candidates = _ordered_records(
            record
            for record in _records_for_profile(
                inputs.records, profile, legacy_unambiguous=legacy_unambiguous
            )
            if may_be_considered_for_personal_capacity(record, others=inputs.records)
        )
        monetary = tuple(record for record in candidates if stated_amounts((record,)))
        low, high, currency = _bounds(monetary)
        if low is None and high is None:
            output.append(
                _unavailable_for_profile(
                    inputs,
                    profile=profile,
                    builder_id=builder_id,
                    key="personal_capacity_estimate",
                    availability=_personal_reason(
                        inputs.records, profile, legacy_unambiguous=legacy_unambiguous
                    ),
                    unit=MeasurementUnit.minor_units,
                    status=MeasurementKind.descriptive,
                )
            )
        else:
            output.append(
                _measurement(
                    inputs,
                    builder_id=builder_id,
                    key="personal_capacity_estimate",
                    attribution=Attribution.personal,
                    person_id=profile.person_id,
                    unit=MeasurementUnit.minor_units,
                    status=MeasurementKind.descriptive,
                    explanation=(
                        f"Sources explicitly attribute these financial interests to {profile.display_name}."
                    ),
                    records=monetary,
                    band_low=low,
                    band_high=high,
                    currency=currency,
                )
            )
        if candidates:
            output.append(
                _measurement(
                    inputs,
                    builder_id=builder_id,
                    key="personal_liquidity_event_count",
                    attribution=Attribution.personal,
                    person_id=profile.person_id,
                    unit=MeasurementUnit.item_count,
                    status=MeasurementKind.descriptive,
                    explanation=(
                        f"Distinct sourced personal financial events are attributed to {profile.display_name}."
                    ),
                    records=candidates,
                    value=float(min(3, len(distinct_financial_events(candidates)))),
                )
            )
        else:
            output.append(
                _unavailable_for_profile(
                    inputs,
                    profile=profile,
                    builder_id=builder_id,
                    key="personal_liquidity_event_count",
                    availability=_personal_reason(
                        inputs.records, profile, legacy_unambiguous=legacy_unambiguous
                    ),
                    unit=MeasurementUnit.item_count,
                    status=MeasurementKind.descriptive,
                )
            )
    return tuple(output)


def _entity_scale(record: EvidenceRecord) -> bool:
    return (
        isinstance(record.detail, FinancialRecordDetail)
        and record.detail.is_entity_scale
        and _is_readable_assertion(record)
        and record.subject_attribution
        in {
            EvidenceSubjectAttribution.primary_person,
            EvidenceSubjectAttribution.firm,
            EvidenceSubjectAttribution.fund,
        }
    )


def _build_affiliated(inputs: BuilderInputs, builder_id: str) -> tuple[DimensionMeasurement, ...]:
    output: list[DimensionMeasurement] = []
    for profile in inputs.profiles:
        if profile.research_posture is ProfileResearchPosture.ambiguous:
            output.append(
                _unavailable_for_profile(
                    inputs,
                    profile=profile,
                    builder_id=builder_id,
                    key="affiliated_entity_scale",
                    availability=MeasurementAvailability.unavailable_identity_unconfirmed,
                    unit=MeasurementUnit.minor_units,
                    status=MeasurementKind.descriptive,
                    attribution=Attribution.company_or_fund,
                )
            )
            continue
        records = _ordered_records(
            record
            for record in inputs.records
            if _entity_scale(record)
            and not qualifiers_for(record, inputs.records)
            and (
                record.person_id == profile.person_id
                or (
                    record.person_id is None
                    and len(inputs.profiles) == 1
                    and record.subject_attribution
                    in {
                        EvidenceSubjectAttribution.primary_person,
                        EvidenceSubjectAttribution.firm,
                        EvidenceSubjectAttribution.fund,
                    }
                )
            )
        )
        low, high, currency = _bounds(records)
        if low is None and high is None:
            output.append(
                _unavailable_for_profile(
                    inputs,
                    profile=profile,
                    builder_id=builder_id,
                    key="affiliated_entity_scale",
                    availability=MeasurementAvailability.unavailable_no_source,
                    unit=MeasurementUnit.minor_units,
                    status=MeasurementKind.descriptive,
                    attribution=Attribution.company_or_fund,
                )
            )
            continue
        output.append(
            _measurement(
                inputs,
                builder_id=builder_id,
                key="affiliated_entity_scale",
                attribution=Attribution.company_or_fund,
                person_id=profile.person_id,
                unit=MeasurementUnit.minor_units,
                status=MeasurementKind.descriptive,
                explanation=(
                    "A sourced company or fund figure associated with "
                    f"{profile.display_name} is context, not personal wealth."
                ),
                records=records,
                band_low=low,
                band_high=high,
                currency=currency,
            )
        )

    return tuple(output)


def _title_rows_by_event(inputs: BuilderInputs) -> dict[str, tuple[EvidenceRecord, ...]]:
    grouped: defaultdict[str, list[EvidenceRecord]] = defaultdict(list)
    for record in inputs.records:
        if (
            isinstance(record.detail, RegionalTieDetail)
            and record.detail.is_ownership
            and _is_readable_assertion(record)
            and record.subject_attribution
            in {
                EvidenceSubjectAttribution.primary_person,
                EvidenceSubjectAttribution.household,
            }
            and not qualifiers_for(record, inputs.records)
        ):
            grouped[_event_id(record)].append(record)
    return {key: tuple(rows) for key, rows in grouped.items()}


def _property_financial_record(record: EvidenceRecord) -> bool:
    return (
        isinstance(record.detail, FinancialRecordDetail)
        and record.detail.subtype is FinancialRecordSubtype.property_assessed_value
        and _is_readable_assertion(record)
        and record.subject_attribution
        in {
            EvidenceSubjectAttribution.primary_person,
            EvidenceSubjectAttribution.household,
        }
    )


def _build_property(inputs: BuilderInputs, builder_id: str) -> tuple[DimensionMeasurement, ...]:
    profiles = _eligible_profiles(inputs)
    profile_names = {profile.person_id: profile.display_name for profile in profiles}
    output = [
        _unavailable_for_profile(
            inputs,
            profile=profile,
            builder_id=builder_id,
            key="owned_property_assessed_value",
            availability=MeasurementAvailability.unavailable_identity_unconfirmed,
            unit=MeasurementUnit.minor_units,
            status=MeasurementKind.provisional_heuristic,
        )
        for profile in inputs.profiles
        if profile.research_posture is ProfileResearchPosture.ambiguous
    ]
    if not profiles:
        return tuple(output)

    title_rows = _title_rows_by_event(inputs)
    personal_claimed_events = {
        _event_id(record)
        for profile in profiles
        for record in _records_for_profile(
            inputs.records, profile, legacy_unambiguous=len(inputs.profiles) == 1
        )
        if may_be_considered_for_personal_capacity(record, others=inputs.records)
    }
    personal: defaultdict[PersonId, list[EvidenceRecord]] = defaultdict(list)
    joint: list[EvidenceRecord] = []
    grounding_records: defaultdict[str, list[EvidenceRecord]] = defaultdict(list)

    for financial in inputs.records:
        if not _property_financial_record(financial):
            continue
        event_id = _event_id(financial)
        if event_id in personal_claimed_events or qualifiers_for(financial, inputs.records):
            continue
        grounded = tuple(
            dict.fromkeys(
                person_id
                for title in title_rows.get(event_id, ())
                for person_id in profiles_grounded_by(title, profile_names)
            )
        )
        if not grounded:
            continue
        if financial.subject_attribution is EvidenceSubjectAttribution.primary_person:
            if financial.person_id not in grounded:
                continue
            personal[financial.person_id].append(financial)
        elif may_be_considered_for_a_household_feature(financial, others=inputs.records):
            if len(named_holder_groundings(financial, grounded)) < 2:
                continue
            joint.append(financial)
        grounding_records[event_id].extend(title_rows[event_id])

    for profile in profiles:
        records = _ordered_records(personal.get(profile.person_id, ()))
        low, high, currency = _bounds(records)
        if low is None and high is None:
            output.append(
                _unavailable_for_profile(
                    inputs,
                    profile=profile,
                    builder_id=builder_id,
                    key="owned_property_assessed_value",
                    availability=MeasurementAvailability.unavailable_no_source,
                    unit=MeasurementUnit.minor_units,
                    status=MeasurementKind.provisional_heuristic,
                )
            )
            continue
        provenance = records + tuple(
            title for record in records for title in grounding_records[_event_id(record)]
        )
        output.append(
            _measurement(
                inputs,
                builder_id=builder_id,
                key="owned_property_assessed_value",
                attribution=Attribution.personal,
                person_id=profile.person_id,
                unit=MeasurementUnit.minor_units,
                status=MeasurementKind.provisional_heuristic,
                explanation=(
                    f"A title-bearing source names {profile.display_name} as holder of this assessed property."
                ),
                records=provenance,
                band_low=low,
                band_high=high,
                currency=currency,
            )
        )

    joint_records = _ordered_records(joint)
    low, high, currency = _bounds(joint_records)
    if low is not None or high is not None:
        provenance = joint_records + tuple(
            title for record in joint_records for title in grounding_records[_event_id(record)]
        )
        holder_names = tuple(
            dict.fromkeys(
                profile_names[person_id]
                for record in joint_records
                for title in grounding_records[_event_id(record)]
                for person_id in profiles_grounded_by(title, profile_names)
            )
        )
        explanation = (
            "A title-bearing source names "
            f"{' and '.join(holder_names)} as joint holders of this assessed property."
        )
        output.append(
            _measurement(
                inputs,
                builder_id=builder_id,
                key="owned_property_assessed_value",
                attribution=Attribution.household_joint,
                person_id=None,
                unit=MeasurementUnit.minor_units,
                status=MeasurementKind.provisional_heuristic,
                explanation=explanation,
                records=provenance,
                band_low=low,
                band_high=high,
                currency=currency,
            )
        )
    return tuple(output)


PERSONAL_CAPACITY_ESTIMATE = _FinancialProducer(
    builder_id=_PERSONAL_PRODUCER,
    feature_keys=PERSONAL_FEATURE_KEYS,
    _build_route=_build_personal,
)
AFFILIATED_ENTITY_SCALE = _FinancialProducer(
    builder_id=_AFFILIATED_PRODUCER,
    feature_keys=AFFILIATED_FEATURE_KEYS,
    _build_route=_build_affiliated,
)
OWNED_PROPERTY_ASSESSED_VALUE = _FinancialProducer(
    builder_id=_PROPERTY_PRODUCER,
    feature_keys=PROPERTY_FEATURE_KEYS,
    _build_route=_build_property,
)
FINANCIAL_BUILDERS = (
    PERSONAL_CAPACITY_ESTIMATE,
    AFFILIATED_ENTITY_SCALE,
    OWNED_PROPERTY_ASSESSED_VALUE,
)


class FinancialBuilder:
    """Run the three S1-registered financial producers as one S4 builder."""

    builder_id = "mip_features.financial.FinancialBuilder"
    feature_keys = FINANCIAL_FEATURE_KEYS
    dimension = AssessmentDimension.capacity

    def build(self, inputs: BuilderInputs) -> tuple[DimensionMeasurement, ...]:
        return tuple(row for producer in FINANCIAL_BUILDERS for row in producer.build(inputs))


__all__ = [
    "AFFILIATED_ENTITY_SCALE",
    "FINANCIAL_BUILDERS",
    "FINANCIAL_FEATURE_KEYS",
    "FinancialBuilder",
    "OWNED_PROPERTY_ASSESSED_VALUE",
    "PERSONAL_CAPACITY_ESTIMATE",
]
