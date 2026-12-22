"""Phase 7.1 regressions for durable cross-process resume."""

from __future__ import annotations

import pytest
from runner_fixtures import HH, CountingStage, seeded_store, spec

from mip_contracts.domain import RunStateRow
from mip_contracts.ids import HouseholdId, RunId
from mip_orchestrator import Runner, StageRegistry, run_id_for
from mip_orchestrator.run_state import StoreRunStateStore


class DurableRunStateStore:
    def __init__(self) -> None:
        self.domain = seeded_store()
        self.state_rows: list[RunStateRow] = []

    def snapshot(self, household: HouseholdId):
        return self.domain.snapshot(household)

    def record_run_state(self, row: RunStateRow) -> None:
        self.state_rows.append(row)

    def run_state_for(self, run_id: RunId, record_id: HouseholdId) -> list[RunStateRow]:
        return [
            row for row in self.state_rows if row.run_id == run_id and row.record_id == record_id
        ]

    def run_state_rows(self) -> list[RunStateRow]:
        return list(self.state_rows)


def _runner(store: DurableRunStateStore, run_state: StoreRunStateStore, stages) -> Runner:
    ladder = [spec("assemble"), spec("score")]
    registry = StageRegistry()
    registry.register(ladder[0].stage_fn_entrypoint, stages["assemble"])
    registry.register(ladder[1].stage_fn_entrypoint, stages["score"])
    return Runner(store=store, run_state=run_state, registry=registry, ladder=ladder)


def test_resume_processes_rows_written_by_a_previous_process() -> None:
    store = DurableRunStateStore()
    stages = {
        "assemble": CountingStage("assemble"),
        "score": CountingStage("score", fail_times=1),
    }
    first = _runner(store, StoreRunStateStore(store), stages)
    first.run_record(HH)

    second = _runner(store, StoreRunStateStore(store), stages)
    [report] = second.resume(run_id_for(HH))

    assert report.completed
    assert stages["assemble"].calls == 1
    assert stages["score"].calls == 2


def test_resume_of_an_unknown_run_raises() -> None:
    store = DurableRunStateStore()
    stages = {"assemble": CountingStage("assemble"), "score": CountingStage("score")}
    runner = _runner(store, StoreRunStateStore(store), stages)

    with pytest.raises(ValueError, match="run run-unknown has no recorded rows"):
        runner.resume(RunId("run-unknown"))
