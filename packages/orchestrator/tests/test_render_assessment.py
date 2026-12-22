"""The dossier assessment bridge maps persisted #596 assessments without a second model."""

from __future__ import annotations

import inspect
from pathlib import Path

from mip_contracts.assessment import AssessmentDimension, MeasurementKind
from mip_contracts.testing import GOLDEN_RESEARCH_RUNS, GOLDEN_SNAPSHOTS, InMemoryStore
from mip_orchestrator.bridges import render_dossier
from mip_orchestrator.render_assessment import render_assessment_for
from mip_scoring import ScoringEngine
from mip_scoring.fixtures import SIXDIM_COHORT


def test_render_assessment_for_maps_the_persisted_assessment_field_for_field() -> None:
    _, persisted = ScoringEngine().assess_household(SIXDIM_COHORT["A_full"])

    rendered = render_assessment_for(persisted)

    assert rendered is not None
    assert rendered.weights_version == persisted.weights_version
    assert rendered.opportunity_point == persisted.opportunity_point
    assert rendered.ranking_opportunity_point == persisted.ranking_opportunity_point
    assert rendered.readiness_state == persisted.readiness_state.value
    assert rendered.readiness_point == persisted.readiness_point
    assert rendered.confidence == persisted.confidence
    assert rendered.completeness == persisted.completeness
    assert rendered.unavailable_share == persisted.unavailable_share
    assert rendered.assessment_state == persisted.assessment_state.value
    assert rendered.lane == persisted.lane.value
    assert [row.dimension for row in rendered.dimensions] == [
        dimension.value for dimension in AssessmentDimension
    ]
    assert [row.value for row in rendered.dimensions] == [row.value for row in persisted.dimensions]
    assert [row.contributing_event_keys for row in rendered.dimensions] == [
        row.deduplicated_event_keys for row in persisted.dimensions
    ]
    assert rendered.kind == MeasurementKind.provisional_heuristic.value


def test_render_assessment_for_orders_a_valid_persisted_assessment_for_the_client() -> None:
    _, persisted = ScoringEngine().assess_household(SIXDIM_COHORT["A_full"])
    unordered = persisted.model_copy(update={"dimensions": tuple(reversed(persisted.dimensions))})

    rendered = render_assessment_for(unordered)

    assert rendered is not None
    assert [row.dimension for row in rendered.dimensions] == [
        dimension.value for dimension in AssessmentDimension
    ]
    assert [row.value for row in rendered.dimensions] == [
        next(
            source.value
            for source in unordered.dimensions
            if source.dimension.value == row.dimension
        )
        for row in rendered.dimensions
    ]


def test_render_assessment_for_preserves_a_mutated_persisted_point_without_arithmetic() -> None:
    _, persisted = ScoringEngine().assess_household(SIXDIM_COHORT["A_full"])
    assert persisted.opportunity_point is not None
    replacement = persisted.model_copy(
        update={"opportunity_point": persisted.opportunity_point + 1}
    )

    rendered = render_assessment_for(replacement)

    assert rendered is not None
    assert rendered.opportunity_point == replacement.opportunity_point
    assert rendered.opportunity_point != persisted.opportunity_point


def test_render_assessment_for_keeps_absent_assessment_absent() -> None:
    assert render_assessment_for(None) is None


def test_production_render_path_reads_the_persisted_assessment_once_and_threads_it_to_retries() -> (
    None
):
    """The CLI/ladder's shared render path cannot silently omit the new projection."""

    source = inspect.getsource(render_dossier)

    assert "render_assessment_for(latest_assessment(store, household))" in source
    assert source.count("assessment=assessment") == 2


def test_production_render_path_persists_the_mapped_assessment_on_the_render_doc(
    tmp_path: Path,
) -> None:
    """The normal dossier path carries the stored assessment into the client render document."""

    store = InMemoryStore()
    snapshot = GOLDEN_SNAPSHOTS["researched_thin"]
    store.seed_from_snapshot(snapshot)
    store.persist(GOLDEN_RESEARCH_RUNS["confirmed_substantial"].record)
    score, persisted = ScoringEngine().assess_household(store.snapshot(snapshot.household_id))
    store.record_assessment(persisted, score)

    outcome = render_dossier(
        snapshot.household_id,
        store.snapshot(snapshot.household_id),
        store=store,
        out_dir=tmp_path,
        settings={"gates_entrypoint": "fixture_gates:ScriptedGates"},
    )

    assert outcome.passed is True, outcome.reasons
    assert outcome.render_id is not None
    assert store.renders[outcome.render_id][0].assessment == render_assessment_for(persisted)
