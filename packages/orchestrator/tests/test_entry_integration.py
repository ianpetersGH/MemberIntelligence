"""Phase 4 territorial entry through the real ladder machinery."""

from __future__ import annotations

from datetime import UTC, date, datetime
from types import SimpleNamespace

from runner_fixtures import CountingStage

from mip_contracts.config import StageSpec
from mip_contracts.enums import StageSemantics, Tier
from mip_contracts.testing import InMemoryStore
from mip_entry import TerritorialDeedDetector
from mip_orchestrator import BudgetBook, InMemoryRunStateStore, Runner, StageRegistry
from mip_orchestrator.bridges import make_result_sink
from mip_scoring.examples import EXAMPLE_D


class _TerritorialStore(InMemoryStore):
    def __init__(self) -> None:
        super().__init__()
        self.deeds = [
            SimpleNamespace(
                deed_id="deed-phase4-ceiling",
                instrument_ref="instrument-phase4-ceiling",
                grantee_name="Hemlock Ridge Holdings Household",
                grantee_kind="person",
                household_id=EXAMPLE_D.household_id,
                person_id=None,
                municipality="Alderbrook",
                consideration_band="$5m-$10m",
                recorded_on=date(2026, 7, 2),
                parcel_ref="parcel-phase4-ceiling",
                ingested_at=datetime(2026, 7, 15, 12, tzinfo=UTC),
            )
        ]

    def read_territorial_deeds(self, *, since=None):  # noqa: ANN001, ANN201
        return [row for row in self.deeds if since is None or row.ingested_at >= since]


def test_a_territorial_household_scores_with_the_ceiling_armed_end_to_end() -> None:
    """Fixture deed -> detector -> queue -> runner -> persisted real score row."""
    store = _TerritorialStore()
    store.seed_from_snapshot(EXAMPLE_D.model_copy(update={"entry": None}))
    detector = TerritorialDeedDetector(store=store)
    for event in detector.detect(datetime(2026, 7, 1, tzinfo=UTC)):
        store.fire(event)

    assemble = CountingStage("assemble")
    registry = StageRegistry(overrides={"tests.fake:assemble": assemble})
    ladder = [
        StageSpec(
            name="assemble",
            stage_fn_entrypoint="tests.fake:assemble",
            semantics=StageSemantics.route,
        ),
        StageSpec(
            name="score",
            stage_fn_entrypoint="mip_scoring.stages:score",
            semantics=StageSemantics.route,
        ),
    ]
    runner = Runner(
        store=store,
        run_state=InMemoryRunStateStore(),
        registry=registry,
        ladder=ladder,
        budgets=BudgetBook(),
        on_result=make_result_sink(store),
    )

    report = runner.run_record(EXAMPLE_D.household_id)

    assert report.completed
    assert assemble.calls == 1
    (score,) = store.scores
    assert score.territorial_ceiling_applied is True
    assert (Tier.watch, Tier.C, Tier.B, Tier.A).index(score.tier) <= 1
