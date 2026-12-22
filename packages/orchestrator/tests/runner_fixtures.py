"""Test doubles for the stage runner.

Everything runs against ``InMemoryStore`` and stage callables written here. No component is
imported to exercise the ladder — which is the point: if the runner needed one, the registry
would not be doing its job.

These live outside ``conftest`` because two ``conftest`` modules in one workspace collide
under pytest's prepend import mode, and a suite that only passes one package at a time is
not passing.
"""

from __future__ import annotations

from collections.abc import Callable

from mip_contracts.config import StageSpec
from mip_contracts.domain import Person
from mip_contracts.enums import PersonKind, StageSemantics, StageStatus
from mip_contracts.ids import HouseholdId, Money, PersonId
from mip_contracts.stages import StageContext, StageResult
from mip_contracts.testing import InMemoryStore
from mip_orchestrator import (
    BudgetBook,
    InMemoryRunStateStore,
    Runner,
    StageRegistry,
)

HH = HouseholdId("hh-jane-doe")


class CountingStage:
    """A stage that counts its invocations — the resumability test's whole instrument.

    ``fail_times`` makes the first N calls raise, which is how "killed mid-run" is
    expressed without actually killing a process.
    """

    def __init__(
        self,
        name: str,
        *,
        status: StageStatus = StageStatus.advanced,
        cost: Money = Money(0),
        fail_times: int = 0,
        reserve: Money | None = None,
        actual: Money | None = None,
        cached: bool = False,
        cached_cost: Money | None = None,
        on_call: Callable[[StageContext], None] | None = None,
    ) -> None:
        self.name = name
        self.status = status
        self.cost = cost
        self.cached = cached
        self.cached_cost = cached_cost
        self.fail_times = fail_times
        self.reserve = reserve
        self.actual = actual
        self.on_call = on_call
        self.calls = 0
        self.contexts: list[StageContext] = []
        self.leases: list[object] = []

    def __call__(self, ctx: StageContext) -> StageResult:
        self.calls += 1
        self.contexts.append(ctx)
        if self.on_call is not None:
            self.on_call(ctx)
        if self.fail_times >= self.calls:
            raise RuntimeError(f"{self.name} died mid-run (call {self.calls})")
        if self.reserve is not None and ctx.budget is not None:
            lease = ctx.budget.reserve(self.reserve)
            self.leases.append(lease)
            lease.commit(self.actual if self.actual is not None else self.cost)
        return StageResult(
            status=self.status,
            cost=self.cost,
            cached=self.cached,
            cached_cost=self.cached_cost,
            detail={"stage": self.name},
        )


def spec(name: str, *, budget: Money | None = None, semantics: str = "route") -> StageSpec:
    return StageSpec(
        name=name,
        stage_fn_entrypoint=f"tests.fake:{name}",
        semantics=StageSemantics(semantics),
        budget=budget,
    )


def make_runner(
    stages: dict[str, CountingStage],
    *,
    ladder: list[StageSpec] | None = None,
    store: InMemoryStore | None = None,
    run_state: InMemoryRunStateStore | None = None,
    budgets: BudgetBook | None = None,
) -> Runner:
    rungs = ladder or [spec(name) for name in stages]
    registry = StageRegistry()
    for rung in rungs:
        if rung.name in stages:
            registry.register(rung.stage_fn_entrypoint, stages[rung.name])
    return Runner(
        store=store or seeded_store(),
        run_state=run_state or InMemoryRunStateStore(),
        registry=registry,
        ladder=rungs,
        budgets=budgets or BudgetBook(),
    )


def seeded_store(household: HouseholdId = HH) -> InMemoryStore:
    store = InMemoryStore()
    store.create_household(
        household,
        "Jane Doe Household",
        people=[
            Person(
                person_id=PersonId("person-jane"),
                household_id=household,
                full_name="Jane Doe",
                kind=PersonKind.candidate,
                age_band="40s",
            )
        ],
    )
    return store
