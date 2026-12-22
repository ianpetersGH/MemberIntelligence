"""The #618 named-feature contract: persisted measurement rows, not #601's dimension roll-up.

:mod:`mip_contracts.assessment` (issue #601) carries ``DimensionMeasurement`` — one
producer's *dimension-level* reading, with no feature key and no feature version. #618
builds many *named* features (``family_resource_context``, ``organization_prestige_band``,
…) that roll up into a dimension; each one needs its own persisted identity so a builder
can be re-run, re-versioned, and admitted independently of its neighbours. That row shape
is what this module owns.

Per the #614 epic body's name reconciliation (``618-six-dimension-feature-layer.md`` §3.1):
``MeasurementUnit`` and ``MeasurementSet`` are #618-owned names living here, not in
``assessment.py``. The *reason* enum a measurement carries — why a value is or is not
present — is ``MeasurementAvailability``, projected onto #601's dimension-level
``AvailabilityState`` by :data:`AVAILABILITY_PROJECTION` rather than reused directly: a
dimension's roll-up state and one feature's own reason for being missing are different
questions answered at different layers.

This module is deliberately narrow (Store surface only, #618 S3): it holds the persisted
row and the pure selection helper both stores share, and nothing else. Builders, the
weight table, and dedup policy are other #618 slices' files.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable
from datetime import UTC, date, datetime
from enum import StrEnum
from types import MappingProxyType
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from .assessment import AssessmentDimension, Attribution, AvailabilityState, MeasurementKind
from .ids import FeatureMeasurementId, HouseholdId, PersonId

NonEmpty = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


def feature_measurement_id(
    household_id: HouseholdId,
    person_id: PersonId | None,
    feature_key: str,
    feature_version: int,
    computed_as_of: date,
) -> FeatureMeasurementId:
    """Derive a measurement's identity from its idempotency key.

    Deterministic rather than allocated, exactly as
    :func:`mip_contracts.evidence.evidence_record_id` is: recomputing the same feature for
    the same household/person/version/date writes the same row, so the store's append can
    be an idempotent no-op instead of a duplicate.
    """
    digest = hashlib.sha256(
        "\x1f".join(
            (
                str(household_id),
                "" if person_id is None else str(person_id),
                feature_key,
                str(feature_version),
                computed_as_of.isoformat(),
            )
        ).encode("utf-8")
    ).hexdigest()
    return FeatureMeasurementId(f"featmeas-{digest}")


class MeasurementAvailability(StrEnum):
    """Measurement-level reason a #618 feature does or does not carry a value.

    Distinct from #601's dimension-level :class:`~mip_contracts.assessment.AvailabilityState`
    (§3.1 name reconciliation): a dimension's roll-up asks "what do we know about this
    dimension"; this asks "why does this one named feature have — or lack — a value".
    """

    available = "available"
    unavailable_no_source = "unavailable_no_source"
    unavailable_no_producer = "unavailable_no_producer"
    unavailable_identity_unconfirmed = "unavailable_identity_unconfirmed"
    contradicted = "contradicted"


#: unavailable_* -> unavailable, available -> observed|sparse_positive|confirmed_low (by
#: value, resolved by the caller), contradicted -> conflicting (§3.1).
AVAILABILITY_PROJECTION: MappingProxyType[MeasurementAvailability, AvailabilityState] = (
    MappingProxyType(
        {
            MeasurementAvailability.available: AvailabilityState.observed,
            MeasurementAvailability.unavailable_no_source: AvailabilityState.unavailable,
            MeasurementAvailability.unavailable_no_producer: AvailabilityState.unavailable,
            MeasurementAvailability.unavailable_identity_unconfirmed: (
                AvailabilityState.unavailable
            ),
            MeasurementAvailability.contradicted: AvailabilityState.conflicting,
        }
    )
)

_UNAVAILABLE_REASONS = frozenset(
    {
        MeasurementAvailability.unavailable_no_source,
        MeasurementAvailability.unavailable_no_producer,
        MeasurementAvailability.unavailable_identity_unconfirmed,
    }
)

#: Feature-key prefixes the relative/company lane is restricted to (migration CHECK
#: ``feature_relative_lane``; plan §3.2 point 4 — family lane weights default to zero).
RELATIVE_LANE_PREFIXES: tuple[str, ...] = ("family_", "affiliated_")


class MeasurementUnit(StrEnum):
    """What a #618 feature's numeric ``value`` is denominated in."""

    minor_units = "minor_units"
    #: Named ``item_count`` rather than ``count`` — a ``StrEnum`` member literally named
    #: ``count`` collides with ``str.count`` under mypy while the *value* stays "count".
    item_count = "count"
    ratio = "ratio"
    years = "years"
    boolean = "boolean"
    category = "category"


class FeatureMeasurement(BaseModel):
    """One persisted, append-only row for one named #618 feature.

    Identity for idempotent re-append is ``(household_id, person_id, feature_key,
    feature_version, computed_as_of)``: a recompute on the same day for the same feature
    version is a no-op, a changed ``computed_as_of`` or ``feature_version`` is a new row,
    and different content under the same identity is refused
    (:class:`~mip_contracts.errors.FeatureMeasurementImmutable`).
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    measurement_id: NonEmpty
    household_id: HouseholdId
    person_id: PersonId | None
    feature_key: NonEmpty
    feature_version: int = Field(ge=1)
    dimension: AssessmentDimension
    attribution: Attribution
    availability: MeasurementAvailability
    unit: MeasurementUnit | None = None
    value: float | None = None
    # Financial builders supply exact integer minor units while life-stage and sourced
    # characteristic builders supply continuous bounds. Keep both representations:
    # coercing every band to float would lose the integer contract for money, while an
    # integer-only boundary rejects valid fractional-year intervals.
    band_low: int | float | None = Field(default=None)
    band_high: int | float | None = Field(default=None)
    currency: str | None = None
    #: Renamed from #259/#601's ``FeatureStatus`` per §3.1; three values (descriptive,
    #: provisional_heuristic, fitted).
    status: MeasurementKind
    admission_decision_ref: str | None = None
    computed_as_of: date
    recorded_at: datetime | None = None
    #: Builder provenance is kept in the append-only document even though the original
    #: S3 table did not need separately indexed columns for it.  These fields let a later
    #: score replay consume exactly what the production builder emitted rather than
    #: reconstructing a lossy surrogate from the typed SQL columns.
    source_interval_start: date | None = None
    source_interval_end: date | None = None
    uncertainty_confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    uncertainty_basis: str | None = None
    contributing_event_ids: tuple[str, ...] = ()
    contributing_record_ids: tuple[str, ...] = ()
    builder_id: str | None = None
    explanation: str | None = None

    @model_validator(mode="after")
    def _validate_semantics(self) -> FeatureMeasurement:
        if (self.availability is MeasurementAvailability.available) == (
            self.value is None and self.band_low is None and self.band_high is None
        ):
            raise ValueError(
                "value/band_low/band_high must be present exactly when availability is "
                "'available' (feature_unknown_has_no_value)"
            )
        if self.attribution is Attribution.household_joint:
            if self.person_id is not None:
                raise ValueError("household_joint measurements require person_id=None")
        elif self.person_id is None:
            raise ValueError("person_id=None is reserved for household_joint measurements")
        if self.attribution in {Attribution.family_proxy, Attribution.company_or_fund} and (
            not self.feature_key.startswith(RELATIVE_LANE_PREFIXES)
        ):
            raise ValueError(
                "a relative's or company's fact may only feed a "
                f"{RELATIVE_LANE_PREFIXES!r}-prefixed feature key (feature_relative_lane)"
            )
        if (
            self.band_low is not None
            and self.band_high is not None
            and (self.band_low > self.band_high)
        ):
            raise ValueError("band_low must not exceed band_high")
        if self.currency is not None and (self.band_low is None and self.band_high is None):
            raise ValueError("currency is meaningful only alongside a band")
        if (
            self.source_interval_start is not None
            and self.source_interval_end is not None
            and self.source_interval_start > self.source_interval_end
        ):
            raise ValueError("source interval start must not exceed its end")
        if len(set(self.contributing_event_ids)) != len(self.contributing_event_ids):
            raise ValueError("contributing_event_ids must be unique")
        if len(set(self.contributing_record_ids)) != len(self.contributing_record_ids):
            raise ValueError("contributing_record_ids must be unique")
        return self


class MeasurementSet(BaseModel):
    """A batch of :class:`FeatureMeasurement` rows for one household, one append call."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    household_id: HouseholdId
    measurements: tuple[FeatureMeasurement, ...] = ()

    @model_validator(mode="after")
    def _validate_household(self) -> MeasurementSet:
        if any(row.household_id != self.household_id for row in self.measurements):
            raise ValueError("every measurement must belong to the set's household")
        return self


def select_live_measurements(
    measurements: Iterable[FeatureMeasurement],
    *,
    as_of: date | None = None,
    feature_version: int | None = None,
) -> tuple[FeatureMeasurement, ...]:
    """The measurement "live" for each ``(person_id, feature_key)`` at one point in time.

    Rows are append-only over ``computed_as_of`` within one ``feature_version``. Within a
    ``(person_id, feature_key, feature_version)`` group this returns the row with the
    greatest ``computed_as_of`` at or before ``as_of`` (or, with ``as_of=None``, the
    greatest ``computed_as_of`` of any); across ``feature_version``s for one feature_key it
    keeps only the newest version present, unless ``feature_version`` narrows the read to
    one exact version. Both stores share this one selection so a Postgres round trip and
    the in-memory fake can never answer an as-of read differently.
    """
    by_group: dict[tuple[PersonId | None, str, int], list[FeatureMeasurement]] = {}
    for row in measurements:
        if feature_version is not None and row.feature_version != feature_version:
            continue
        if as_of is not None and row.computed_as_of > as_of:
            continue
        by_group.setdefault((row.person_id, row.feature_key, row.feature_version), []).append(row)

    if feature_version is None:
        newest_version: dict[tuple[PersonId | None, str], int] = {}
        for person_id, feature_key, version in by_group:
            key = (person_id, feature_key)
            if version > newest_version.get(key, -1):
                newest_version[key] = version
        by_group = {
            group_key: rows
            for group_key, rows in by_group.items()
            if newest_version[(group_key[0], group_key[1])] == group_key[2]
        }

    epoch = datetime.min.replace(tzinfo=UTC)
    live = [
        max(rows, key=lambda row: (row.computed_as_of, row.recorded_at or epoch))
        for rows in by_group.values()
    ]
    return tuple(
        sorted(
            live, key=lambda row: (str(row.person_id or ""), row.feature_key, row.feature_version)
        )
    )


__all__ = [
    "AVAILABILITY_PROJECTION",
    "RELATIVE_LANE_PREFIXES",
    "FeatureMeasurement",
    "MeasurementAvailability",
    "MeasurementSet",
    "MeasurementUnit",
    "feature_measurement_id",
    "select_live_measurements",
]
