"""Possible member-connection measurements from #257 affiliation paths.

The builder consumes the durable :class:`mip_contracts.affiliation.AffiliationPath`
read model directly.  A path remains a lead: this module has no slot writer and cannot
turn shared attendance or affiliation into a confirmed relationship.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from datetime import date

from mip_contracts.affiliation import (
    AffiliationOrganizationKind,
    AffiliationPath,
    OverlapClass,
)
from mip_contracts.assessment import AssessmentDimension, Attribution, MeasurementKind
from mip_contracts.features import MeasurementAvailability, MeasurementUnit
from mip_contracts.person_profile import PersonProfile, ProfileResearchPosture

from .builder import BuilderInputs, DimensionMeasurement, Uncertainty

POSSIBLE_PATH_SCHOOL_OVERLAP = "possible_path_school_overlap"
# S1's admitted C35 registry key.  The S8 plan calls the non-school projection
# ``possible_path_affiliation_overlap``; the persisted name stays the merged registry
# contract so admission and rollback keep addressing the same feature.
GENERALIZED_CONNECTION_PATH = "generalized_connection_path"
POSSIBLE_PATH_AFFILIATION_OVERLAP = GENERALIZED_CONNECTION_PATH
CONNECTION_FEATURE_KEYS = (
    POSSIBLE_PATH_SCHOOL_OVERLAP,
    POSSIBLE_PATH_AFFILIATION_OVERLAP,
)

_DECISION_REFS = {
    POSSIBLE_PATH_SCHOOL_OVERLAP: ("LOG.md:2026-09-09:#618:education-overlap-with-members"),
    GENERALIZED_CONNECTION_PATH: "LOG.md:2026-09-09:#618:generalized-connection-path",
}
_BUILDER_IDS = {
    POSSIBLE_PATH_SCHOOL_OVERLAP: "mip_features.education.POSSIBLE_PATH_SCHOOL_OVERLAP",
    GENERALIZED_CONNECTION_PATH: "mip_features.paths.GENERALIZED_CONNECTION_PATH",
}

_OVERLAP_CONFIDENCE = {
    OverlapClass.confirmed_overlap: 0.9,
    OverlapClass.possible_overlap: 0.65,
    OverlapClass.unknown: 0.35,
    OverlapClass.no_overlap: 0.2,
}


def _dilution_factor(path: AffiliationPath) -> float:
    """Convert #257's production population signal into a bounded path credit."""

    if not path.common_organization:
        return 1.0
    if path.organization_population < 20:
        return 0.5
    return 0.25


def _eligible_paths(
    inputs: BuilderInputs,
    profile: PersonProfile,
    paths: Iterable[AffiliationPath],
) -> tuple[AffiliationPath, ...]:
    """Keep only same-person paths whose member endpoint is not ambiguous."""

    return tuple(
        path
        for path in paths
        if path.subject_household_id == inputs.household_id
        and path.subject_person_id == profile.person_id
        and path.as_of.date() <= inputs.as_of
        and path.counterpart_posture != ProfileResearchPosture.ambiguous.value
    )


def _best_path_per_pair(paths: Iterable[AffiliationPath]) -> tuple[AffiliationPath, ...]:
    """One strongest path per subject/member pair, regardless of organization count."""

    by_pair: dict[tuple[str, str], list[AffiliationPath]] = defaultdict(list)
    for path in paths:
        by_pair[(str(path.counterpart_household_id), str(path.counterpart_person_id))].append(path)
    representatives = (
        min(
            group,
            key=lambda path: (
                -_dilution_factor(path),
                -_OVERLAP_CONFIDENCE[path.overlap],
                path.path_id,
            ),
        )
        for group in by_pair.values()
    )
    return tuple(
        sorted(
            representatives,
            key=lambda path: (
                -_dilution_factor(path),
                -_OVERLAP_CONFIDENCE[path.overlap],
                str(path.counterpart_person_id),
                path.path_id,
            ),
        )[:3]
    )


def _source_interval(paths: Iterable[AffiliationPath]) -> tuple[date | None, date | None]:
    intervals = tuple(path.overlap_interval for path in paths if path.overlap_interval is not None)
    starts = tuple(interval.start for interval in intervals if interval.start is not None)
    ends = tuple(interval.end for interval in intervals if interval.end is not None)
    return (min(starts) if starts else None, max(ends) if ends else None)


class ConnectionBuilder:
    """Build boost-only possible-path measurements for confirmed subject profiles."""

    builder_id = "mip_features.connections.CONNECTION_BUILDER"
    feature_keys = CONNECTION_FEATURE_KEYS
    dimension = AssessmentDimension.member_relationships

    def build(self, inputs: BuilderInputs) -> tuple[DimensionMeasurement, ...]:
        paths = tuple(path for path in inputs.overlap_edges if isinstance(path, AffiliationPath))
        return tuple(
            measurement
            for profile in inputs.profiles
            for measurement in self._measurements_for_profile(inputs, profile, paths)
        )

    def _measurements_for_profile(
        self,
        inputs: BuilderInputs,
        profile: PersonProfile,
        paths: tuple[AffiliationPath, ...],
    ) -> tuple[DimensionMeasurement, DimensionMeasurement]:
        if profile.research_posture is ProfileResearchPosture.ambiguous:
            explanation = "The subject identity is ambiguous, so no possible path is credited."
            return (
                self._unavailable(
                    inputs,
                    profile,
                    POSSIBLE_PATH_SCHOOL_OVERLAP,
                    MeasurementAvailability.unavailable_identity_unconfirmed,
                    explanation,
                ),
                self._unavailable(
                    inputs,
                    profile,
                    GENERALIZED_CONNECTION_PATH,
                    MeasurementAvailability.unavailable_identity_unconfirmed,
                    explanation,
                ),
            )

        eligible = _eligible_paths(inputs, profile, paths)
        return (
            self._measurement(
                inputs,
                profile,
                POSSIBLE_PATH_SCHOOL_OVERLAP,
                tuple(
                    path
                    for path in eligible
                    if path.organization_kind is AffiliationOrganizationKind.school
                ),
            ),
            # C35 is the generalized projection over every #257 organization kind.
            # In particular, school paths participate in its pair-level deduplication
            # with employer, board and club paths; excluding them would let a school
            # and a non-school path to the same member evade that contract.
            self._measurement(inputs, profile, GENERALIZED_CONNECTION_PATH, eligible),
        )

    def _measurement(
        self,
        inputs: BuilderInputs,
        profile: PersonProfile,
        key: str,
        paths: tuple[AffiliationPath, ...],
    ) -> DimensionMeasurement:
        selected = _best_path_per_pair(paths)
        if not selected:
            return self._unavailable(
                inputs,
                profile,
                key,
                MeasurementAvailability.unavailable_no_source,
                "No sourced member affiliation path is available.",
            )

        selected_pairs = {
            (path.counterpart_household_id, path.counterpart_person_id) for path in selected
        }
        supporting = tuple(
            path
            for path in paths
            if (path.counterpart_household_id, path.counterpart_person_id) in selected_pairs
        )
        source_start, source_end = _source_interval(selected)
        value = min(3.0, sum(_dilution_factor(path) for path in selected))
        confidence = sum(_OVERLAP_CONFIDENCE[path.overlap] for path in selected) / len(selected)
        common_count = sum(path.common_organization for path in selected)
        path_summaries = "; ".join(
            f"{path.organization_name} with member {path.counterpart_person_id}"
            for path in selected
        )
        return DimensionMeasurement(
            household_id=inputs.household_id,
            person_id=str(profile.person_id),
            feature_key=key,
            feature_version=1,
            dimension=self.dimension,
            unit=MeasurementUnit.item_count,
            value=value,
            attribution=Attribution.possible_path,
            as_of=inputs.as_of,
            source_interval_start=source_start,
            source_interval_end=source_end,
            uncertainty=Uncertainty(
                confidence=confidence,
                basis=(
                    f"{len(selected)} distinct member pair(s), capped at 3; "
                    f"{common_count} common-organization path(s) diluted."
                ),
            ),
            availability=MeasurementAvailability.available,
            contributing_event_ids=tuple(
                f"affiliation-pair:{profile.person_id}:{path.counterpart_person_id}"
                for path in selected
            ),
            contributing_record_ids=tuple(
                sorted(
                    {path.path_id for path in supporting}
                    | {edge for path in supporting for edge in path.edge_ids}
                )
            ),
            status=MeasurementKind.provisional_heuristic,
            admission_decision_ref=_DECISION_REFS[key],
            builder_id=_BUILDER_IDS[key],
            explanation=(
                f"{path_summaries}: possible introduction path, not a known relationship."
            ),
        )

    def _unavailable(
        self,
        inputs: BuilderInputs,
        profile: PersonProfile,
        key: str,
        availability: MeasurementAvailability,
        explanation: str,
    ) -> DimensionMeasurement:
        return DimensionMeasurement(
            household_id=inputs.household_id,
            person_id=str(profile.person_id),
            feature_key=key,
            feature_version=1,
            dimension=self.dimension,
            unit=MeasurementUnit.item_count,
            attribution=Attribution.possible_path,
            as_of=inputs.as_of,
            uncertainty=Uncertainty(confidence=0.0, basis=explanation),
            availability=availability,
            status=MeasurementKind.provisional_heuristic,
            admission_decision_ref=_DECISION_REFS[key],
            builder_id=_BUILDER_IDS[key],
            explanation=explanation,
        )


CONNECTION_BUILDER = ConnectionBuilder()


__all__ = [
    "CONNECTION_BUILDER",
    "CONNECTION_FEATURE_KEYS",
    "GENERALIZED_CONNECTION_PATH",
    "POSSIBLE_PATH_AFFILIATION_OVERLAP",
    "POSSIBLE_PATH_SCHOOL_OVERLAP",
    "ConnectionBuilder",
]
