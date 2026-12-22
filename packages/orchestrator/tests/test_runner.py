"""The stage runner (MVP step 8).

The three AC clauses are named tests here:

* ``test_a_killed_run_resumes_without_re_running_a_completed_stage``
* ``test_the_per_run_cost_report_prints``
* ``test_reordering_the_ladder_in_config_changes_execution_order``
"""

from __future__ import annotations

from contextlib import contextmanager
from threading import Event, RLock, Thread

import pytest
from runner_fixtures import HH, CountingStage, make_runner, seeded_store, spec

from mip_contracts.enums import StageStatus
from mip_contracts.ids import Money
from mip_contracts.stages import PRE_RESERVATION_ADMISSION, StageResult
from mip_contracts.testing import FakeStageFn, InMemoryStore
from mip_contracts.testing.conformance import check_stage_fn_conformance
from mip_orchestrator import (
    BudgetBook,
    InMemoryRunStateStore,
    assemble,
    noop_stage,
    run_id_for,
)
from mip_orchestrator.runner import LegacyManualCandidateExecutionAdapter
from mip_orchestrator.stages import assemble as assemble_stage


class _ExactEffectClaimStore(InMemoryStore):
    """Small execution-boundary double; semantic correctness belongs to store tests."""

    effect_id = "candidate-admission-" + "a" * 64

    def __init__(self) -> None:
        seeded = seeded_store()
        self.__dict__.update(seeded.__dict__)
        self._claim_lock = RLock()
        self.spendable = True
        self.claimed: list[str] = []

    def candidate_execution_required(self, household_id: str) -> bool:
        return household_id == str(HH)

    def candidate_effect_for_execution(
        self, household_id: str, effect_id: str | None = None
    ) -> str | None:
        if household_id != str(HH):
            return None
        if effect_id is not None and effect_id != self.effect_id:
            raise PermissionError("wrong exact effect")
        return self.effect_id

    def validate_candidate_execution(self, household_id: str, effect_id: str | None) -> bool:
        return household_id == str(HH) and effect_id == self.effect_id and self.spendable

    @contextmanager
    def candidate_execution(self, household_id: str, effect_id: str | None = None):
        resolved = self.candidate_effect_for_execution(household_id, effect_id)
        with self._claim_lock:
            if not self.validate_candidate_execution(household_id, resolved):
                raise PermissionError("canonical candidate admission is no longer spendable")
            assert resolved is not None
            self.claimed.append(resolved)
            yield resolved

    def invalidate(self) -> None:
        with self._claim_lock:
            self.spendable = False


# --------------------------------------------------------------------------------------
# Conformance
# --------------------------------------------------------------------------------------


def test_the_orchestrator_owned_stage_is_conformant() -> None:
    check_stage_fn_conformance(assemble_stage, stage="assemble")


def test_the_noop_stage_defers_rather_than_claiming_work() -> None:
    check_stage_fn_conformance(noop_stage)


def test_a_fake_stage_fn_drives_the_runner_end_to_end(store: InMemoryStore) -> None:
    """``FakeStageFn`` from ``contracts.testing`` is a first-class runner input."""
    fake = FakeStageFn(name="score")
    runner = make_runner({}, ladder=[spec("score")], store=store)
    runner.registry.register("tests.fake:score", fake)
    report = runner.run_record(HH)
    assert report.completed
    assert fake.contexts[0].stage == "score"


def test_direct_provisional_household_resolves_and_carries_its_exact_effect() -> None:
    store = _ExactEffectClaimStore()
    stage = CountingStage("score", cost=Money("0.10"))
    report = make_runner({"score": stage}, store=store).run_record(HH)

    assert report.completed
    assert store.claimed == [store.effect_id]
    assert stage.contexts[0].candidate_effect_id == store.effect_id


def test_explicit_legacy_manual_adapter_refuses_an_exact_candidate_effect() -> None:
    runner = make_runner({"score": CountingStage("score")})
    runner.candidate_execution_store = LegacyManualCandidateExecutionAdapter()

    with pytest.raises(PermissionError, match="cannot authorize a candidate effect"):
        runner.run_record(HH, candidate_effect_id=_ExactEffectClaimStore.effect_id)


def test_direct_execution_linearizes_invalidation_before_or_after_its_claim() -> None:
    store = _ExactEffectClaimStore()
    stage_started = Event()
    release_stage = Event()
    invalidation_done = Event()

    def paid_stage(_ctx) -> None:
        stage_started.set()
        assert release_stage.wait(2)

    runner = make_runner(
        {"research": CountingStage("research", cost=Money("0.10"), on_call=paid_stage)},
        store=store,
    )
    execution = Thread(target=lambda: runner.run_record(HH))
    execution.start()
    assert stage_started.wait(2)

    def invalidate() -> None:
        store.invalidate()
        invalidation_done.set()

    mutation = Thread(target=invalidate)
    mutation.start()
    assert not invalidation_done.wait(0.05), "invalidation must wait behind the claimed effect"
    release_stage.set()
    execution.join(2)
    mutation.join(2)
    assert invalidation_done.is_set()

    with pytest.raises(PermissionError, match="no longer spendable"):
        make_runner({"research": CountingStage("research")}, store=store).run_record(HH)


# --------------------------------------------------------------------------------------
# The ladder is config
# --------------------------------------------------------------------------------------


def test_reordering_the_ladder_in_config_changes_execution_order() -> None:
    """The AC's third clause: reordering changes execution order with zero code edits."""
    order: list[str] = []
    stages = {
        name: CountingStage(name, on_call=lambda ctx: order.append(ctx.stage))
        for name in ("assemble", "research_deep", "score", "dossier")
    }
    forward = [spec(n) for n in ("assemble", "research_deep", "score", "dossier")]
    reversed_ladder = list(reversed(forward))

    make_runner(stages, ladder=forward).run_record(HH)
    assert order == ["assemble", "research_deep", "score", "dossier"]

    order.clear()
    make_runner(stages, ladder=reversed_ladder).run_record(HH)
    assert order == ["dossier", "score", "research_deep", "assemble"]


def test_inserting_a_rung_is_a_config_edit() -> None:
    """Stage 1.5 was inserted mid-spec; the runner must not notice that kind of change."""
    order: list[str] = []
    stages = {
        name: CountingStage(name, on_call=lambda ctx: order.append(ctx.stage))
        for name in ("assemble", "r1_triage", "score")
    }
    ladder = [spec("assemble"), spec("r1_triage", semantics="route"), spec("score")]
    make_runner(stages, ladder=ladder).run_record(HH)
    assert order == ["assemble", "r1_triage", "score"]


def test_the_runner_imports_no_component() -> None:
    """The rule the registry exists to keep. Asserted, because it is easy to break."""
    import mip_orchestrator.runner as runner_module

    source = runner_module.__file__
    with open(source) as handle:
        text = handle.read()
    for component in ("mip_ingest", "mip_entry", "mip_research", "mip_scoring", "mip_store"):
        assert component not in text, f"the runner must not import {component}"


# --------------------------------------------------------------------------------------
# run_state: resumability and idempotency
# --------------------------------------------------------------------------------------


def test_advanced_stages_are_written_to_run_state(run_state: InMemoryRunStateStore) -> None:
    stages = {"assemble": CountingStage("assemble"), "score": CountingStage("score")}
    make_runner(stages, run_state=run_state).run_record(HH)
    rows = run_state.rows(run_id_for(HH))
    assert [row.stage for row in rows] == ["assemble", "score"]
    assert all(row.completed_at is not None for row in rows)


def test_a_killed_run_resumes_without_re_running_a_completed_stage(
    store: InMemoryStore, run_state: InMemoryRunStateStore
) -> None:
    """The AC's first clause.

    The counter is the instrument: after the crash and the re-invocation, the first stage
    must have been entered exactly once. Combined with the research cache, this is the
    whole of "a resumed run never pays twice" (FR2).
    """
    stages = {
        "assemble": CountingStage("assemble"),
        "research_deep": CountingStage("research_deep", fail_times=1),
        "score": CountingStage("score"),
    }
    ladder = [spec("assemble"), spec("research_deep"), spec("score")]
    runner = make_runner(stages, ladder=ladder, store=store, run_state=run_state)

    first = runner.run_record(HH)
    assert [o.status for o in first.stages] == [StageStatus.advanced, StageStatus.error]
    assert not first.completed
    assert stages["score"].calls == 0, "the ladder stops at the failure"

    second = runner.run_record(HH)

    assert stages["assemble"].calls == 1, "a completed stage is never re-entered"
    assert stages["research_deep"].calls == 2, "the stage that died is owed and re-runs"
    assert stages["score"].calls == 1
    assert second.completed
    assert second.stages[0].skipped is True


def test_a_stage_that_deferred_is_owed_not_complete(run_state: InMemoryRunStateStore) -> None:
    """FR4: an unproven record defers to the next pass. Deferring is not finishing."""
    stages = {
        "assemble": CountingStage("assemble"),
        "score": CountingStage("score", status=StageStatus.deferred),
    }
    runner = make_runner(stages, run_state=run_state)
    runner.run_record(HH)
    runner.run_record(HH)
    assert stages["assemble"].calls == 1
    assert stages["score"].calls == 2


def test_a_cut_record_leaves_this_run(run_state: InMemoryRunStateStore) -> None:
    stages = {
        "screen": CountingStage("screen", status=StageStatus.cut),
        "score": CountingStage("score"),
    }
    report = make_runner(stages, ladder=[spec("screen"), spec("score")]).run_record(HH)
    assert [o.status for o in report.stages] == [StageStatus.cut]
    assert stages["score"].calls == 0


def test_resume_re_enters_every_record_of_a_run(run_state: InMemoryRunStateStore) -> None:
    stages = {"assemble": CountingStage("assemble"), "score": CountingStage("score", fail_times=1)}
    runner = make_runner(stages, run_state=run_state)
    runner.run_record(HH)

    reports = runner.resume(run_id_for(HH))

    assert [r.household for r in reports] == [HH]
    assert reports[0].completed
    assert stages["assemble"].calls == 1


def test_restart_starts_a_clean_run(run_state: InMemoryRunStateStore) -> None:
    stages = {"assemble": CountingStage("assemble"), "score": CountingStage("score")}
    runner = make_runner(stages, run_state=run_state)
    runner.run_record(HH)
    report = runner.run_record(HH, attempt=1)
    assert report.run_id != run_id_for(HH)
    assert stages["assemble"].calls == 2, "--restart deliberately re-does the work"


# --------------------------------------------------------------------------------------
# Budgets: reserve, then reconcile
# --------------------------------------------------------------------------------------


def test_a_metered_stage_reserves_a_ceiling_and_reconciles_to_actual() -> None:
    """Tech tenet 7: research charges a measured cost after the fact."""
    stages = {"research_deep": CountingStage("research_deep", cost=Money("0.41"))}
    budgets = BudgetBook()
    ladder = [spec("research_deep", budget=Money("0.75"))]
    report = make_runner(stages, ladder=ladder, budgets=budgets).run_record(HH)

    outcome = report.stages[0]
    assert outcome.reserved == Money("0.75"), "the ceiling was reserved before the call"
    assert outcome.cost == Money("0.41"), "and reconciled to what was actually spent"
    assert budgets.record_spend[HH] == Money("0.41")
    assert budgets.total() == Money("0.41")


def test_stage_and_budget_reservation_need_no_separate_permission_state() -> None:
    stage = CountingStage("research_deep", cost=Money("0.41"))
    budgets = BudgetBook()
    runner = make_runner(
        {"research_deep": stage},
        ladder=[spec("research_deep", budget=Money("0.75"))],
        budgets=budgets,
    )
    [outcome] = runner.run_record(HH).stages

    assert outcome.status is StageStatus.advanced
    assert outcome.reserved == Money("0.75")
    assert outcome.cost == Money("0.41")
    assert stage.calls == 1
    assert budgets.total() == Money("0.41")


def test_a_stage_may_reserve_for_itself() -> None:
    """A stage that knows its own cost shape holds its own lease."""
    stage = CountingStage(
        "research_deep", reserve=Money("0.75"), actual=Money("0.30"), cost=Money("0.30")
    )
    runner = make_runner({"research_deep": stage})
    runner.run_record(HH)
    lease = stage.leases[0]
    assert lease.reserved == Money("0.75")
    assert lease.actual == Money("0.30")


def test_profile_ladder_admission_opens_before_the_outer_lease_at_high_prior_spend() -> None:
    """#283's N× policy beats the fixed rail only for its self-metered profile lane.

    The regression needs Runner itself: with $18 already committed against the ordinary
    $18 record rail, its historical $2.40 outer lease would previously hold the household
    before a seven-adult R1+R2 ladder could preflight.  The stage-owned admission context
    opens first, includes that temporary lease, reserves every named profile before the
    first simulated call, and closes after Runner releases the temporary lease.
    """

    observed_outstanding: list[Money] = []

    def profile_ladder_stage(ctx):
        assert ctx.budget is not None
        subleases = [ctx.budget.reserve(Money("2.40")) for _ in range(7)]
        observed_outstanding.append(ctx.budget.outstanding)
        for sublease in subleases:
            sublease.release()
        return StageResult(status=StageStatus.advanced, self_metered=True)

    def profile_ladder_admission(ctx):
        assert ctx.budget is not None
        admission = getattr(ctx.budget, "profile_ladder_admission")  # noqa: B009 - protocol seam
        return admission(
            7,
            Money("2.40"),
            outer_reservation=ctx.config.budget or Money(0),
        )

    budgets = BudgetBook(
        per_record_ceiling=Money("18.00"),
        record_spend={HH: Money("18.00")},
    )
    runner = make_runner(
        {"research_deep": profile_ladder_stage},
        ladder=[spec("research_deep", budget=Money("2.40"))],
        budgets=budgets,
    )
    runner.stage_settings = {"research_deep": {PRE_RESERVATION_ADMISSION: profile_ladder_admission}}

    report = runner.run_record(HH)

    assert report.completed
    assert observed_outstanding == [Money("19.20")]
    assert report.stages[0].status is StageStatus.advanced


def test_result_sink_failure_retains_the_pre_admission_runner_semantics() -> None:
    """The optional pre-reservation context must not swallow post-stage sink failures."""

    budgets = BudgetBook()
    runner = make_runner(
        {"research_deep": CountingStage("research_deep", cost=Money("0.41"))},
        ladder=[spec("research_deep", budget=Money("0.75"))],
        budgets=budgets,
    )

    def failing_sink(_household, _stage, _result) -> None:
        raise RuntimeError("result sink unavailable")

    runner.on_result = failing_sink

    with pytest.raises(RuntimeError, match="result sink unavailable"):
        runner.run_record(HH)

    assert budgets.record_spend[HH] == Money("0.41")


def test_a_crashed_stage_releases_its_reservation() -> None:
    """A crashed run holding its reservation is how a month's budget vanishes."""
    stages = {"research_deep": CountingStage("research_deep", fail_times=1)}
    ladder = [spec("research_deep", budget=Money("0.75"))]
    runner = make_runner(stages, ladder=ladder, budgets=BudgetBook())

    report = runner.run_record(HH)
    assert report.stages[0].status is StageStatus.error

    budget = runner.budgets.budget_for(HH)
    assert budget.outstanding == Money(0)
    assert budget.remaining == budget.ceiling


def test_a_breach_holds_the_record_and_flags_insufficient_data() -> None:
    """F3.3: on breach the queue holds, ranked. It never force-enriches."""
    stages = {"research_deep": CountingStage("research_deep"), "score": CountingStage("score")}
    ladder = [spec("research_deep", budget=Money("9.00")), spec("score")]
    budgets = BudgetBook(per_record_ceiling=Money("5.00"))
    report = make_runner(stages, ladder=ladder, budgets=budgets).run_record(HH)

    assert report.stages[0].status is StageStatus.held_budget
    assert report.stages[0].detail["reason"] == "insufficient_data"
    assert stages["research_deep"].calls == 0, "the call is never made"
    assert stages["score"].calls == 0, "and the ladder holds"


def test_the_per_stage_monthly_ceiling_holds_too() -> None:
    stages = {"research_deep": CountingStage("research_deep", cost=Money("0.75"))}
    ladder = [spec("research_deep", budget=Money("0.75"))]
    budgets = BudgetBook(per_stage_monthly_ceiling=Money("1.00"))
    runner = make_runner(stages, ladder=ladder, budgets=budgets)

    runner.run_record(HH)
    second = runner.run_record("hh-other")

    assert second.stages[0].status is StageStatus.held_budget


# --------------------------------------------------------------------------------------
# The cost report
# --------------------------------------------------------------------------------------


def test_the_per_run_cost_report_prints() -> None:
    """The AC's second clause."""
    stages = {
        "assemble": CountingStage("assemble"),
        "research_deep": CountingStage("research_deep", cost=Money("0.41")),
    }
    ladder = [spec("assemble"), spec("research_deep", budget=Money("0.75"))]
    report = make_runner(stages, ladder=ladder).run_record(HH)

    text = report.cost_report()
    assert "cost report" in text
    assert "research_deep" in text
    assert "0.41" in text
    assert "TOTAL" in text
    assert report.total_cost == Money("0.41")


def test_a_cached_research_rung_prints_as_cached_at_zero_and_is_left_out_of_the_total() -> None:
    """Found in the Phase 2 §6 exit run: a cached deep-research rung re-reported the cached
    run's *original* price as this run's spend.

    The distinction the report has to keep is between what an answer cost and what this run
    spent to get it. A resumed household that paid nothing must read as having paid nothing
    — otherwise a pool run off warm cache reports thousands of dollars nobody spent — while
    the price of the reused work stays discoverable in the marker.
    """
    stages = {
        "assemble": CountingStage("assemble"),
        "research_deep": CountingStage(
            "research_deep", cost=Money(0), cached=True, cached_cost=Money("2.40")
        ),
        "score": CountingStage("score", cost=Money("0.10")),
    }
    ladder = [spec("assemble"), spec("research_deep", budget=Money("3.00")), spec("score")]
    report = make_runner(stages, ladder=ladder).run_record(HH)

    line = next(l for l in report.cost_report().splitlines() if "research_deep" in l)
    assert "cached" in line
    assert "0.00" in line
    assert "2.40" in line, "the cached run's original price stays discoverable in the marker"

    # The total is marginal spend only: the $2.40 is not in it.
    assert report.total_cost == Money("0.10")
    total_line = next(l for l in report.cost_report().splitlines() if "TOTAL" in l)
    assert "2.40" not in total_line


def test_the_cost_report_names_skipped_stages_as_skipped(
    run_state: InMemoryRunStateStore,
) -> None:
    stages = {"assemble": CountingStage("assemble"), "score": CountingStage("score", fail_times=1)}
    runner = make_runner(stages, run_state=run_state)
    runner.run_record(HH)
    text = runner.run_record(HH).cost_report()
    assert "skipped (already complete)" in text


# --------------------------------------------------------------------------------------
# Stage 0
# --------------------------------------------------------------------------------------


def test_assemble_reports_the_record_and_admits_it(store: InMemoryStore) -> None:
    from mip_contracts.stages import StageConfig, StageContext

    result = assemble(
        StageContext(
            record=store.snapshot(HH),
            stage="assemble",
            budget=None,
            config=StageConfig(name="assemble"),
        )
    )
    assert result.status is StageStatus.advanced
    assert result.detail["slots_applicable"] > 0
    assert result.detail["slots_unknown"] == result.detail["slots_applicable"]


def test_assemble_defers_a_household_nothing_was_ever_seeded_into() -> None:
    from mip_contracts.stages import StageConfig, StageContext

    result = assemble(
        StageContext(
            record=InMemoryStore().snapshot("hh-nobody"),
            stage="assemble",
            budget=None,
            config=StageConfig(name="assemble"),
        )
    )
    assert result.status is StageStatus.deferred
    assert "nothing has been seeded" in result.detail["reason"]
