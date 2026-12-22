"""Test doubles for the research pass.

Everything here is built on the ``contracts`` fakes and golden fixtures — the point of
Architecture F.2 is that this component never needs ``mip_store``, ``mip_llm`` or
``mip_gates`` to be tested honestly. The three doubles below are the small things the
generic fakes cannot express: a store that can roll back, a chain that refuses only its
first tier, and a service that reports having spent its search budget.
"""

from __future__ import annotations

import copy
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from mip_contracts.enums import TaskKind
from mip_contracts.errors import LLMRefused, LLMUnavailable
from mip_contracts.ids import HouseholdId, ModelRef
from mip_contracts.testing import GOLDEN_RESEARCH_RUNS, FakeGates, FakeLLMService, InMemoryStore
from mip_contracts.testing.golden import HH_COMMON, HH_JORDAN, HH_PRIVATE

HOUSEHOLDS = {
    "jordan": (HH_JORDAN, "Jordan Vale Household"),
    "common": (HH_COMMON, "Common Name Household"),
    "private": (HH_PRIVATE, "Private Family"),
}


class RecordingTransactionalStore(InMemoryStore):
    """An ``InMemoryStore`` that can bracket a unit of work.

    Step 1's Postgres store will offer ``transaction()``; this double is how the research
    pass's transaction boundary is tested before it exists. It also records the order of
    events, which is what lets a test assert that the gate ran *inside* the transaction and
    the mapper's first write came *after* the verdict.
    """

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.events: list[str] = []
        self.transaction_depth = 0
        self.rollbacks = 0

    @contextmanager
    def transaction(self) -> Iterator[None]:
        snapshot = (
            copy.deepcopy(self.facts),
            copy.deepcopy(self.slots),
            copy.deepcopy(self.research_runs),
            copy.deepcopy(self.research_flags),
        )
        self.transaction_depth += 1
        self.events.append("txn:begin")
        try:
            yield
        except Exception:
            self.facts, self.slots, self.research_runs, self.research_flags = snapshot
            self.rollbacks += 1
            self.events.append("txn:rollback")
            raise
        finally:
            self.transaction_depth -= 1
        self.events.append("txn:commit")

    def append(self, fact: Any) -> Any:
        self.events.append("write:fact")
        return super().append(fact)

    def resolve(self, *args: Any, **kwargs: Any) -> None:
        self.events.append("write:slot")
        super().resolve(*args, **kwargs)

    def corroborate(self, *args: Any, **kwargs: Any) -> None:
        self.events.append("write:corroborate")
        super().corroborate(*args, **kwargs)


class RecordingGates(FakeGates):
    """``FakeGates`` that notes when it was consulted, on the store's own event log."""

    def __init__(self, store: RecordingTransactionalStore, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._store = store

    def review_research(self, run: Any, claims: Any) -> Any:
        self._store.events.append("gate:review_research")
        return super().review_research(run, claims)


class ChainLLM:
    """One LLM per tier of a routing chain, consumed in order.

    ``FakeLLMService`` refuses per *task*, which cannot express "tier 1 declined and tier 2
    answered" — the exact behaviour F3.13 is about. This double hands out one scripted
    response per attempt and counts them, so "one attempt per tier, never retry-hammer" is
    an assertion about a number rather than a hope.
    """

    def __init__(self, script: list[Any], *, model: ModelRef | None = None) -> None:
        self.script = list(script)
        self.attempts = 0
        self._inner = FakeLLMService(model=model or ModelRef("anthropic/claude-sonnet-4"))

    def complete(
        self,
        task: TaskKind,
        payload: Any,
        schema: Any,
        *,
        model: ModelRef | None = None,
        prompt: Any = None,
    ) -> Any:
        if self.attempts >= len(self.script):
            raise AssertionError(
                f"attempt {self.attempts + 1} exceeds the scripted chain of "
                f"{len(self.script)} tiers — a refusing model was retried (F3.13)"
            )
        step = self.script[self.attempts]
        self.attempts += 1
        if isinstance(step, Exception):
            raise step
        if step is not None:
            self._inner.responses[task] = step
        return self._inner.complete(task, payload, schema, model=model, prompt=prompt)

    def cost_report(self) -> Any:
        return self._inner.cost_report()


def refusal(provider: str = "anthropic/claude-sonnet-4") -> LLMRefused:
    return LLMRefused(provider, "policy refusal (scripted)")


def outage(provider: str = "x-ai/grok-4") -> LLMUnavailable:
    return LLMUnavailable(provider, "transport failure (scripted)")


def seeded_store() -> RecordingTransactionalStore:
    """A store with the three golden households created and every slot UNKNOWN."""
    store = RecordingTransactionalStore()
    for household, label in HOUSEHOLDS.values():
        store.create_household(HouseholdId(household), label)
    store.events.clear()
    return store


def golden_payload(name: str) -> dict[str, Any]:
    return copy.deepcopy(GOLDEN_RESEARCH_RUNS[name].payload)


def serving(name: str, **kwargs: Any) -> FakeLLMService:
    """A ``FakeLLMService`` serving one named golden research payload for R2."""
    return FakeLLMService(responses={TaskKind.research_r2: golden_payload(name)}, **kwargs)
