"""Phase 7.3: budget ceilings derive from the durable rung-cost ledger."""

from __future__ import annotations

import os
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import pytest
from runner_fixtures import CountingStage, seeded_store, spec

from mip_contracts.domain import Person
from mip_contracts.enums import PersonKind, StageStatus
from mip_contracts.errors import BudgetExhausted
from mip_contracts.ids import HouseholdId, Money, PersonId
from mip_contracts.stages import StageContext, StageResult
from mip_orchestrator import BudgetBook, JsonFileRunStateStore, Runner, StageRegistry
from mip_orchestrator.run_state import RunStateStore, StoreRunStateStore

JANUARY = datetime(2026, 1, 31, 23, 30, tzinfo=UTC)
FEBRUARY = datetime(2026, 2, 1, 0, 30, tzinfo=UTC)


@dataclass
class DurableBudgetBackend:
    store: object
    records: tuple[HouseholdId, HouseholdId]
    open_run_state: Callable[[], RunStateStore]


def _add_household(store: object, household: HouseholdId, suffix: str) -> None:
    store.create_household(  # type: ignore[attr-defined]
        household,
        f"Budget Durability {suffix}",
        people=[
            Person(
                person_id=PersonId(f"person-{household}"),
                household_id=household,
                full_name=f"Budget Durability {suffix}",
                kind=PersonKind.candidate,
            )
        ],
    )


@pytest.fixture(params=("json", pytest.param("postgres", marks=pytest.mark.postgres)))
def durable_budget_backend(
    request: pytest.FixtureRequest, tmp_path: Path, destructive_postgres_guard
) -> Iterator[DurableBudgetBackend]:
    """The same derivation over the local fallback and the production store.

    No Postgres connection is attempted unless the caller supplied a test DSN. The Phase
    7 database-safety rule therefore remains structural, not dependent on a convention.
    """
    probe = uuid.uuid4().hex[:12]
    records = (
        HouseholdId(f"hh-budget-a-{probe}"),
        HouseholdId(f"hh-budget-b-{probe}"),
    )
    if request.param == "json":
        store = seeded_store(records[0])
        _add_household(store, records[1], "Second")
        path = tmp_path / "run_state.json"
        yield DurableBudgetBackend(
            store=store,
            records=records,
            open_run_state=lambda: JsonFileRunStateStore(path),
        )
        return

    dsn = os.environ.get("MIP_PG_DSN")
    if not dsn:
        pytest.skip("budget durability Postgres parity requires the isolated Postgres leg")
    from mip_store import PostgresStore

    migration_dsn = os.environ.get("MIP_PG_MIGRATE_DSN")
    store = destructive_postgres_guard.migrate(
        dsn,
        migration_dsn,
        lambda: PostgresStore.connect(dsn, migrate=True, migrate_dsn=migration_dsn),
        scope="primary",
    )
    for index, household in enumerate(records, start=1):
        _add_household(store, household, str(index))
    try:
        yield DurableBudgetBackend(
            store=store,
            records=records,
            open_run_state=lambda: StoreRunStateStore(store),
        )
    finally:
        store._conn.execute("DELETE FROM run_state WHERE record_id IN (%s, %s)", records)
        store._conn.execute("DELETE FROM household WHERE household_id IN (%s, %s)", records)
        store.close()


def _book(
    backend: DurableBudgetBackend,
    at: datetime,
    *,
    record_ceiling: str = "5.00",
    stage_ceiling: str = "5.00",
) -> BudgetBook:
    return BudgetBook.from_run_state(
        backend.open_run_state().rows(),
        at=at,
        per_record_ceiling=Money(record_ceiling),
        per_stage_monthly_ceiling=Money(stage_ceiling),
    )


def _runner(
    backend: DurableBudgetBackend,
    book: BudgetBook,
    stage: Callable[[StageContext], StageResult],
    at: datetime,
    *,
    estimate: str = "1.00",
) -> Runner:
    rung = spec("metered", budget=Money(estimate))
    registry = StageRegistry(overrides={rung.stage_fn_entrypoint: stage})
    return Runner(
        store=backend.store,
        run_state=backend.open_run_state(),
        registry=registry,
        ladder=[rung],
        budgets=book,
        now=lambda: at,
    )


def test_monthly_ceiling_holds_across_two_compositions(
    durable_budget_backend: DurableBudgetBackend,
) -> None:
    backend = durable_budget_backend
    stage = CountingStage("metered", cost=Money("4.50"))

    first = _runner(backend, _book(backend, JANUARY), stage, JANUARY).run_record(backend.records[0])
    assert first.stages[0].status is StageStatus.advanced

    fresh_book = _book(backend, JANUARY)
    second = _runner(backend, fresh_book, stage, JANUARY).run_record(backend.records[1])

    assert fresh_book.stage_spend == {"metered": Money("4.50")}
    assert second.stages[0].status is StageStatus.held_budget
    assert stage.calls == 1, "the persisted month-to-date spend must hold before another call"


def test_record_spend_survives_the_process(
    durable_budget_backend: DurableBudgetBackend,
) -> None:
    backend = durable_budget_backend
    stage = CountingStage("metered", cost=Money("4.50"))
    _runner(backend, _book(backend, JANUARY), stage, JANUARY).run_record(backend.records[0])

    fresh_book = _book(backend, JANUARY)
    record_budget = fresh_book.budget_for(backend.records[0])

    assert fresh_book.record_spend == {backend.records[0]: Money("4.50")}
    assert record_budget.remaining == Money("0.50")
    with pytest.raises(BudgetExhausted):
        record_budget.reserve(Money("0.51"))


def test_new_month_starts_a_fresh_ceiling(
    durable_budget_backend: DurableBudgetBackend,
) -> None:
    backend = durable_budget_backend
    stage = CountingStage("metered", cost=Money("4.50"))
    _runner(backend, _book(backend, JANUARY), stage, JANUARY).run_record(backend.records[0])

    fresh_book = _book(backend, FEBRUARY)
    report = _runner(backend, fresh_book, stage, FEBRUARY).run_record(backend.records[1])

    assert fresh_book.month_key == "2026-02"
    assert report.stages[0].status is StageStatus.advanced
    assert stage.calls == 2


def test_non_advanced_completed_spend_seeds_both_budget_dimensions(
    durable_budget_backend: DurableBudgetBackend,
) -> None:
    """Runner timestamps paid deferred work without treating the rung as idempotent."""
    backend = durable_budget_backend
    stage = CountingStage("metered", status=StageStatus.deferred, cost=Money("0.75"))

    report = _runner(backend, _book(backend, JANUARY), stage, JANUARY).run_record(
        backend.records[0]
    )
    (row,) = [
        candidate
        for candidate in backend.open_run_state().rows()
        if candidate.record_id == backend.records[0] and candidate.stage == "metered"
    ]

    assert report.stages[0].status is StageStatus.deferred
    assert row.status is StageStatus.deferred
    assert row.completed_at == JANUARY
    assert backend.open_run_state().completed(row.run_id, backend.records[0]) == set()

    fresh_book = _book(backend, JANUARY)

    assert fresh_book.stage_spend["metered"] == Money("0.75")
    assert fresh_book.record_spend[backend.records[0]] == Money("0.75")


class SelfMeteredStage:
    """One measured rung using the settlement shape introduced by Phase 7.1 Item 2."""

    def __init__(self, actual: Money) -> None:
        self.actual = actual
        self.contexts: list[StageContext] = []

    def __call__(self, ctx: StageContext) -> StageResult:
        self.contexts.append(ctx)
        assert ctx.budget is not None
        lease = ctx.budget.reserve(Money("2.00"))
        lease.commit(self.actual)
        # Phase 7.1 adds this additive field to the frozen contract. This test therefore
        # remains an explicit 7.1 dependency until the branches are integrated.
        return StageResult(
            status=StageStatus.advanced,
            cost=self.actual,
            self_metered=True,
        )


class AttemptSequenceStage:
    """Return one explicit result per retry under the runner's stable stage identity."""

    def __init__(self, *results: StageResult) -> None:
        self.results = results
        self.calls = 0

    def __call__(self, _ctx: StageContext) -> StageResult:
        result = self.results[self.calls]
        self.calls += 1
        return result


def test_seeded_spend_equals_measured_actuals_exactly_once(
    durable_budget_backend: DurableBudgetBackend,
) -> None:
    backend = durable_budget_backend
    stage = SelfMeteredStage(Money("1.25"))
    _runner(backend, _book(backend, JANUARY), stage, JANUARY, estimate="2.00").run_record(
        backend.records[0]
    )

    # This first assertion is intentionally dependent on 7.1's self-metered runner fix.
    # Before 7.1, the stage lease and runner lease both commit the same measured actual.
    assert stage.contexts[0].budget.committed == Money("1.25")
    fresh_book = _book(backend, JANUARY)
    assert fresh_book.stage_spend["metered"] == Money("1.25")
    assert fresh_book.record_spend[backend.records[0]] == Money("1.25")


def test_repeated_attempt_spend_is_append_only_and_completion_stays_advanced_only(
    durable_budget_backend: DurableBudgetBackend,
) -> None:
    """A zero-cost cached retry cannot erase the paid deferred attempt it reused."""
    backend = durable_budget_backend
    stage = AttemptSequenceStage(
        StageResult(status=StageStatus.deferred, cost=Money("0.75")),
        StageResult(
            status=StageStatus.advanced,
            cost=Money("0"),
            cached=True,
            cached_cost=Money("0.75"),
        ),
    )

    first = _runner(backend, _book(backend, JANUARY), stage, JANUARY).run_record(backend.records[0])
    assert first.stages[0].status is StageStatus.deferred
    assert backend.open_run_state().completed(first.run_id, backend.records[0]) == set()

    second = _runner(backend, _book(backend, JANUARY), stage, JANUARY).run_record(
        backend.records[0]
    )
    attempts = [
        row
        for row in backend.open_run_state().rows(second.run_id)
        if row.record_id == backend.records[0] and row.stage == "metered"
    ]

    assert [row.status for row in attempts] == [StageStatus.deferred, StageStatus.advanced]
    assert backend.open_run_state().completed(second.run_id, backend.records[0]) == {"metered"}
    fresh_book = _book(backend, JANUARY)
    assert fresh_book.stage_spend["metered"] == Money("0.75")
    assert fresh_book.record_spend[backend.records[0]] == Money("0.75")


def test_repeated_attempt_spend_keeps_utc_month_attribution(
    durable_budget_backend: DurableBudgetBackend,
) -> None:
    backend = durable_budget_backend
    stage = AttemptSequenceStage(
        StageResult(status=StageStatus.deferred, cost=Money("0.75")),
        StageResult(status=StageStatus.advanced, cost=Money("0.25")),
    )

    _runner(backend, _book(backend, JANUARY), stage, JANUARY).run_record(backend.records[0])
    _runner(backend, _book(backend, FEBRUARY), stage, FEBRUARY).run_record(backend.records[0])

    assert _book(backend, JANUARY).stage_spend["metered"] == Money("0.75")
    assert _book(backend, FEBRUARY).stage_spend["metered"] == Money("0.25")
