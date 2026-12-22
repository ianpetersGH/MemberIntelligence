"""Production named-feature stage and the persisted-measurement scoring handoff.

This module owns the sole production call to ``append_feature_measurements``.  The stage
reads already-grounded store projections, executes the fixed builder registry, applies
one-event credit and registry admission, then appends the lossless measurement history.
The score-stage callback reads that history under the current durable admission ledger.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import Any

from mip_contracts.assessment import AssessmentDimension, Attribution, MeasurementKind
from mip_contracts.birth_date import verified_birth_date_for
from mip_contracts.calibration import (
    CANDIDATE_FEATURE_REGISTRY,
    AdmissionState,
)
from mip_contracts.domain import HouseholdSnapshot
from mip_contracts.enums import StageStatus
from mip_contracts.features import MeasurementAvailability, MeasurementUnit
from mip_contracts.features import MeasurementSet as PersistedSet
from mip_contracts.ids import Money
from mip_contracts.regional_projection import active_records
from mip_contracts.relationships import first_party_edge, research_edge
from mip_contracts.stages import StageContext, StageResult
from mip_contracts.store import (
    FeatureAdmissionStore,
    FeatureMeasurementStore,
    TransactionalStore,
)

from .ablation import ablate
from .ablation import report as ablation_report
from .admission import admitted_measurements, sync_registry_admissions
from .builder import (
    BuilderInputs,
    DimensionMeasurement,
    FeatureBuilder,
    MeasurementSet,
    Uncertainty,
)
from .dedup import assign_events
from .life_stage import age_observation_from_verified_birth_date
from .projection import persisted_measurement, scoring_measurement

SETTING_STORE = "store"
SETTING_BUILDERS = "feature_builders"
SETTING_INSTITUTION_CHARACTERISTICS = "institution_characteristics"
SETTING_CLOCK = "clock"
SETTING_ABLATE_WITHOUT = "feature_ablation_without"

_CANDIDATE_BY_KEY = {
    row.measurement_key: row for row in CANDIDATE_FEATURE_REGISTRY if row.measurement_key
}


def _now(settings: dict[str, Any]) -> datetime:
    clock = settings.get(SETTING_CLOCK)
    value = clock() if callable(clock) else datetime.now(tz=UTC)
    if not isinstance(value, datetime):
        raise TypeError("feature-stage clock must return datetime")
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _relationships(store: Any, snapshot: HouseholdSnapshot) -> tuple[Any, ...]:
    """Resolve both relationship origins without guessing an endpoint by name."""

    rows: dict[str, Any] = {}
    research_reader = getattr(store, "research_relationships_for", None)
    if callable(research_reader):
        for fact in research_reader(snapshot.household_id):
            edge = research_edge(fact)
            rows[edge.edge_id] = edge

    node_reader = getattr(store, "subject_nodes_for_person", None)
    family_reader = getattr(store, "family_relationships", None)
    if callable(node_reader) and callable(family_reader):
        for person in snapshot.people:
            for node in node_reader(person.person_id):
                for fact in family_reader(node):
                    first_party = first_party_edge(fact)
                    if first_party is not None:
                        rows[first_party.edge_id] = first_party
    return tuple(rows[key] for key in sorted(rows))


def _builder_inputs(
    store: Any, snapshot: HouseholdSnapshot, *, as_of: date, source: Any
) -> BuilderInputs:
    profiles = tuple(store.profiles_for_household(snapshot.household_id))
    # BuilderInputs promises a live projection. Superseded rows remain in append-only
    # evidence history but cannot continue feeding a newly computed feature.
    records = active_records(tuple(store.evidence_records_for(snapshot.household_id)))
    observations = tuple(
        age_observation_from_verified_birth_date(birth_date, as_of=as_of)
        for person in snapshot.people
        if (birth_date := verified_birth_date_for(person, snapshot.facts)) is not None
    )
    path_reader = getattr(store, "affiliation_paths_for", None)
    paths = tuple(path_reader(snapshot.household_id)) if callable(path_reader) else ()
    return BuilderInputs(
        household_id=snapshot.household_id,
        profiles=profiles,
        records=records,
        relationship_edges=_relationships(store, snapshot),
        overlap_edges=paths,
        age_observations=observations,
        institution_characteristics=source,
        as_of=as_of,
    )


def _error_rows(
    builder: FeatureBuilder, inputs: BuilderInputs, error: Exception
) -> tuple[DimensionMeasurement, ...]:
    """Keep one failed builder local to one household and preserve unknown-not-zero."""

    rows: list[DimensionMeasurement] = []
    candidate_people = tuple(profile.person_id for profile in inputs.profiles)
    for key in builder.feature_keys:
        candidate = _CANDIDATE_BY_KEY.get(key)
        if key.startswith("family_") and not candidate_people:
            # A family lane cannot be fabricated without a confirmed subject profile.
            continue
        if key.startswith("family_"):
            attribution = Attribution.family_proxy
        elif key.startswith("affiliated_"):
            attribution = Attribution.company_or_fund
        elif "path" in key:
            attribution = Attribution.possible_path
        elif builder.dimension is AssessmentDimension.engagement or not candidate_people:
            attribution = Attribution.household_joint
        else:
            attribution = Attribution.personal
        people = (None,) if attribution is Attribution.household_joint else candidate_people
        rows.extend(
            (
                DimensionMeasurement(
                    feature_key=key,
                    feature_version=1 if candidate is None else candidate.version,
                    dimension=builder.dimension,
                    unit=MeasurementUnit.category,
                    attribution=attribution,
                    person_id=person_id,
                    household_id=inputs.household_id,
                    as_of=inputs.as_of,
                    uncertainty=Uncertainty(
                        confidence=0.0,
                        basis=f"builder_error:{type(error).__name__}",
                    ),
                    availability=MeasurementAvailability.unavailable_no_source,
                    status=MeasurementKind.provisional_heuristic,
                    admission_decision_ref=(
                        None if candidate is None else candidate.admission_decision_ref
                    ),
                    builder_id=(
                        builder.builder_id
                        if candidate is None or candidate.builder_id is None
                        else candidate.builder_id
                    ),
                    explanation="The feature builder failed for this household; no value was inferred.",
                )
                for person_id in people
            )
        )
    return tuple(rows)


def features(ctx: StageContext) -> StageResult:
    """Build, deduplicate, admission-filter and persist named features for one household."""

    settings = ctx.config.settings
    store = settings.get(SETTING_STORE)
    if (
        not isinstance(store, FeatureMeasurementStore)
        or not isinstance(store, FeatureAdmissionStore)
        or not isinstance(store, TransactionalStore)
    ):
        raise TypeError(
            "features stage requires feature measurement, admission, and transactional stores"
        )
    now = _now(settings)
    builders = settings.get(SETTING_BUILDERS)
    if builders is None:
        from . import DEFAULT_BUILDERS

        builders = DEFAULT_BUILDERS
    builder_inputs = _builder_inputs(
        store,
        ctx.record,
        as_of=(ctx.record.as_of.date() if ctx.record.as_of is not None else now.date()),
        source=settings.get(SETTING_INSTITUTION_CHARACTERISTICS),
    )
    raw_rows: list[DimensionMeasurement] = []
    errors: list[str] = []
    for builder in tuple(builders):
        try:
            raw_rows.extend(builder.build(builder_inputs))
        except Exception as error:  # noqa: BLE001 - isolate one builder, never the household
            errors.append(f"{builder.builder_id}:{type(error).__name__}")
            raw_rows.extend(_error_rows(builder, builder_inputs, error))

    assembled = assign_events(
        MeasurementSet(household_id=ctx.record.household_id, measurements=tuple(raw_rows))
    )
    without = frozenset(str(key) for key in settings.get(SETTING_ABLATE_WITHOUT, ()))
    receipt = ablation_report(assembled, without=without)
    assembled = ablate(assembled, without=without)
    admission = admitted_measurements(assembled)
    persisted = PersistedSet(
        household_id=assembled.household_id,
        measurements=tuple(persisted_measurement(row) for row in assembled.measurements),
    )
    # Sole production append path. Registry synchronization and the household's append are
    # one unit: an immutable-row conflict or database failure must not leave declarations
    # advanced without the corresponding feature history. The store makes same-day retries
    # idempotent and keeps changed-day or changed-version measurements append-only.
    with store.transaction():
        sync_registry_admissions(store, now)
        written = store.append_feature_measurements(persisted)
    return StageResult(
        status=StageStatus.advanced,
        cost=Money(0),
        detail={
            "stage": ctx.stage,
            "household": str(ctx.record.household_id),
            "measurements": len(written.measurements),
            "admitted": len(admission.admitted.measurements),
            "withheld": len(admission.withheld),
            "builder_errors": errors,
            "ablation": receipt.to_json(),
        },
    )


def load_scoring_measurements(store: Any, snapshot: HouseholdSnapshot) -> HouseholdSnapshot:
    """Load the current admitted feature set into #596's immutable snapshot seam."""

    if not isinstance(store, FeatureMeasurementStore) or not isinstance(
        store, FeatureAdmissionStore
    ):
        raise TypeError("feature score handoff requires feature measurement and admission stores")
    as_of = snapshot.as_of.date() if snapshot.as_of is not None else None
    persisted = store.feature_measurements_for(snapshot.household_id, as_of=as_of)
    current = store.current_feature_admissions()
    rows = []
    for row in persisted.measurements:
        candidate = _CANDIDATE_BY_KEY.get(row.feature_key)
        event = current.get(row.feature_key)
        state = (
            event.to_state
            if event is not None
            else (None if candidate is None else candidate.admission)
        )
        # An unregistered missing-only producer (today, engagement) may describe why a
        # value is absent, but can never carry a score.  Every value-bearing row requires
        # an admitted declaration or durable event.
        missing_only = (
            candidate is None and row.availability is not MeasurementAvailability.available
        )
        if state is not AdmissionState.admitted and not missing_only:
            continue
        if candidate is not None and (
            row.admission_decision_ref != candidate.admission_decision_ref
            or row.feature_version
            != (event.feature_version if event is not None else candidate.version)
        ):
            raise ValueError(
                f"persisted {row.feature_key} disagrees with its admission declaration"
            )
        projected = scoring_measurement(row)
        if projected is not None:
            rows.append(projected)
    return snapshot.model_copy(update={"measurements": tuple(rows)})


__all__ = ["features", "load_scoring_measurements"]
