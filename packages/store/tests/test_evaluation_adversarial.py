"""Adversarial Phase 6 exit cases that cross component and persistence boundaries."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from test_evaluation_modes import _scenario

from mip_contracts.enums import EvaluationRunMode, SlotState, TaskKind
from mip_contracts.evaluation import (
    BooleanAssertionValue,
    EvaluationAssertion,
    SeedIdentity,
    unknown_evaluation_assertions,
)
from mip_contracts.ids import EvaluationRunId, ModelRef, Money, ProviderCallId
from mip_contracts.llm import CallLogEntry
from mip_contracts.slots import DEFAULT_SLOT_INVENTORY
from mip_contracts.testing import InMemoryStore
from mip_ingest.evaluation import EvaluationSeedMaterializer
from mip_orchestrator.evaluation import EvaluationCallLogSink
from mip_scoring import ScoringEngine
from mip_store import PostgresStore
from mip_workbench.commands import WorkbenchCommands


def _assertions(*, confidence: float, applicable: bool = True, confirmed: bool = True):
    rows = list(unknown_evaluation_assertions(DEFAULT_SLOT_INVENTORY))
    executive = next(i for i, row in enumerate(rows) if row.slot == "exec_or_founder_role")
    rows[executive] = EvaluationAssertion(
        slot="exec_or_founder_role",
        state=SlotState.CONFIRMED,
        value=BooleanAssertionValue(value=True),
        confidence=0.70,
    )
    index = next(i for i, row in enumerate(rows) if row.slot == "household_has_children")
    rows[index] = EvaluationAssertion(
        slot="household_has_children",
        state=SlotState.CONFIRMED if applicable and confirmed else SlotState.UNKNOWN,
        value=BooleanAssertionValue(value=True) if applicable and confirmed else None,
        confidence=confidence,
        applicable=applicable,
    )
    return tuple(rows)


def _materialized_score(
    store, *, confidence: float, applicable: bool = True, confirmed: bool = True
):
    commands = WorkbenchCommands(store=store)
    subject = commands.create_subject(f"confidence {confidence} {applicable}")
    revision = commands.save_revision(
        subject_id=subject.subject_id,
        identity=SeedIdentity(name="Casey", municipality="Alderbrook", age_band="adult"),
        assertions=_assertions(confidence=confidence, applicable=applicable, confirmed=confirmed),
    )
    run_id = EvaluationRunId(str(uuid4()))
    sandbox = EvaluationSeedMaterializer(store=store).materialize(revision, run_id)
    snapshot = store.snapshot(sandbox.household_id)
    return revision, snapshot, ScoringEngine().score_household(snapshot)


def test_has_children_yes_at_point_six_is_provenance_only_and_keeps_full_confirmed_score_weight(
    pg_store: PostgresStore,
) -> None:
    for store in (InMemoryStore(), pg_store):
        low_revision, low_snapshot, low_score = _materialized_score(store, confidence=0.60)
        high_revision, high_snapshot, high_score = _materialized_score(store, confidence=1.0)
        low_slot = low_snapshot.slot("household_has_children")
        high_slot = high_snapshot.slot("household_has_children")
        low_assertion = next(
            row for row in low_revision.assertions if row.slot == "household_has_children"
        )
        assert low_assertion.confidence == 0.60
        assert low_slot is not None and high_slot is not None
        assert low_slot.state is high_slot.state is SlotState.CONFIRMED
        low_fact = next(fact for fact in low_snapshot.facts if fact.fact_id == low_slot.fact_ref)
        assert low_fact.confidence == 0.60
        assert low_fact.body["provenance"]["confidence"] == 0.60
        assert low_score.fit == high_score.fit
        assert low_score.evidence_strength == high_score.evidence_strength
        assert low_score.completeness == high_score.completeness


def test_not_applicable_is_distinct_from_unknown_and_uses_configured_completeness_semantics(
    pg_store: PostgresStore,
) -> None:
    for store in (InMemoryStore(), pg_store):
        _unknown_revision, unknown_snapshot, unknown_score = _materialized_score(
            store, confidence=0.60, confirmed=False
        )
        na_revision, na_snapshot, na_score = _materialized_score(
            store, confidence=0.60, applicable=False, confirmed=False
        )
        unknown_slot = unknown_snapshot.slot("household_has_children")
        assert unknown_slot is not None and unknown_slot.state is SlotState.UNKNOWN
        na_slot = na_snapshot.slot("household_has_children")
        assert na_slot is not None
        assert na_slot.applicable is False and na_slot.state is SlotState.UNKNOWN
        na_assertion = next(
            row for row in na_revision.assertions if row.slot == "household_has_children"
        )
        assert na_assertion.applicable is False and na_assertion.state is SlotState.UNKNOWN
        assert na_score.completeness > unknown_score.completeness


def test_same_name_overlap_and_legacy_rows_cannot_cross_attribute_any_run_artifact_or_cost(
    pg_store: PostgresStore,
    tmp_path: Path,
) -> None:
    first = _scenario(pg_store, tmp_path / "first")
    second = _scenario(pg_store, tmp_path / "second")
    left = first[EvaluationRunMode.full]
    right = second[EvaluationRunMode.reuse]
    overlap = datetime(2026, 8, 2, 12, tzinfo=UTC)
    pg_store._conn.execute(
        "UPDATE evaluation_run SET created_at=%s WHERE run_id=ANY(%s)",
        (overlap, [left.run.run_id, right.run.run_id]),
    )

    legacy_cost = Money("91.00")
    pg_store.record_call(
        CallLogEntry(
            task=TaskKind.research_r2,
            model=ModelRef("legacy/uncorrelated"),
            cost=legacy_cost,
            outcome="completed",
            provider_call_id=ProviderCallId(str(uuid4())),
        )
    )
    route = next(route for route in right.run.snapshot.routes if route.task is TaskKind.research_r2)
    ambiguous_id = ProviderCallId(str(uuid4()))
    EvaluationCallLogSink(store=pg_store).record_call_intent(
        CallLogEntry(
            task=TaskKind.research_r2,
            model=route.chain[0],
            evaluation_run_id=right.run.run_id,
            evaluation_stage="research_deep",
            evaluation_attempt=2,
            provider_call_id=ambiguous_id,
            outcome="intended",
        )
    )

    reopened_left = pg_store.run_detail(left.run.run_id)
    reopened_right = pg_store.run_detail(right.run.run_id)
    assert reopened_left is not None and reopened_right is not None
    assert reopened_left.run.sandbox != reopened_right.run.sandbox
    assert all(call.run_id == left.run.run_id for call in reopened_left.calls)
    assert all(call.run_id == right.run.run_id for call in reopened_right.calls)
    assert all(artifact.run_id == left.run.run_id for artifact in reopened_left.artifacts)
    assert all(artifact.run_id == right.run.run_id for artifact in reopened_right.artifacts)
    assert ambiguous_id not in {call.call_id for call in reopened_left.calls}
    assert ambiguous_id in {call.call_id for call in reopened_right.calls}
    assert legacy_cost not in {reopened_left.actual_cost, reopened_right.actual_cost}
    assert reopened_left.actual_cost == sum((call.cost for call in reopened_left.calls), Money(0))
    assert reopened_right.actual_cost == sum((call.cost for call in reopened_right.calls), Money(0))
