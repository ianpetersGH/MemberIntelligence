"""Phase 4.4 — completeness-triggered panel fan-out under the full research rails."""

from __future__ import annotations

import copy
import json
import os
import subprocess
import sys
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from mip_contracts.config import AppConfig, PanelConfig
from mip_contracts.domain import ResearchFlags, ScoreRow
from mip_contracts.enums import (
    CallSite,
    FootprintVerdict,
    IdentityStatus,
    Quadrant,
    RunKind,
    RunOutcome,
    SlotState,
    TaskKind,
    Tier,
)
from mip_contracts.errors import LLMRefused
from mip_contracts.ids import HouseholdId, ModelRef, Money, RunId
from mip_contracts.llm import CallLogEntry, CostReport
from mip_contracts.stages import StageConfig, StageContext
from mip_contracts.testing import (
    GOLDEN_RESEARCH_RUNS,
    GOLDEN_RESEARCH_SEED,
    FakeGates,
    InMemoryStore,
)
from mip_research import stages
from mip_research.panel import run_panel, should_run_panel

HH = HouseholdId("hh-panel")
MEMBER_A = ModelRef("anthropic/claude-opus-5")
MEMBER_B = ModelRef("google/gemini-2.5-pro")
SYNTHESIS = ModelRef("anthropic/claude-sonnet-5")
NOW = datetime(2026, 7, 31, 12, 0, tzinfo=UTC)


def _config(*, max_per_week: int = 2) -> AppConfig:
    return AppConfig(
        panel=PanelConfig(max_per_week=max_per_week),
    )


def _score(quadrant: Quadrant) -> ScoreRow:
    return ScoreRow(
        household_id=HH,
        fit=70,
        evidence_strength=80,
        completeness=0.2 if quadrant is Quadrant.promising_thin else 0.8,
        quadrant=quadrant,
        tier=Tier.B,
        model_version="fixture",
    )


def _parent(
    *,
    identity: IdentityStatus = IdentityStatus.CONFIRMED,
    footprint: FootprintVerdict = FootprintVerdict.thin,
) -> Any:
    return GOLDEN_RESEARCH_RUNS["confirmed_substantial"].record.model_copy(
        update={
            "run_id": RunId("run-panel-parent"),
            "household_id": HH,
            "identity_status": identity,
            "footprint_verdict": footprint,
            "cache_key": "panel-parent",
        }
    )


def _payload() -> dict[str, Any]:
    payload = copy.deepcopy(GOLDEN_RESEARCH_RUNS["confirmed_substantial"].payload)
    payload["claims"] = payload["claims"][:1]
    return payload


class ScriptedPanelLLM:
    def __init__(
        self,
        *,
        members: dict[ModelRef, dict[str, Any] | Exception] | None = None,
        synthesis: dict[str, Any] | None = None,
    ) -> None:
        self.members = members or {MEMBER_A: _payload(), MEMBER_B: _payload()}
        self.synthesis = synthesis or _payload()
        self.calls: list[tuple[TaskKind, Any, ModelRef, Any]] = []
        self._log: list[CallLogEntry] = []

    def complete(
        self,
        task: TaskKind,
        payload: Any,
        schema: Any,
        *,
        model: ModelRef,
        prompt: Any,
    ) -> Any:
        self.calls.append((task, payload, model, prompt))
        self._log.append(
            CallLogEntry(task=task, model=model, tokens_in=100, tokens_out=50, cost=Money("0.10"))
        )
        scripted: Any = self.synthesis if payload.mode == "panel_synthesis" else self.members[model]
        if isinstance(scripted, Exception):
            raise scripted
        return schema.model_validate(scripted)

    def cost_report(self) -> CostReport:
        return CostReport(calls=list(self._log), total_cost=Money("0.10") * len(self._log))


class AttributingPanelLLM(ScriptedPanelLLM):
    """``ScriptedPanelLLM`` plus the optional attribution scope the real service exposes.

    Implementing only the scope is the point: it records which run id was in force when
    each call was dispatched, without a provider or a database (issue #103).
    """

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.active: RunId | None = None
        self.attributed: list[tuple[ModelRef, RunId | None]] = []

    @contextmanager
    def attributed_to_research_run(self, run_id: Any) -> Iterator[None]:
        previous = self.active
        self.active = run_id
        try:
            yield
        finally:
            self.active = previous

    def complete(self, task: TaskKind, payload: Any, schema: Any, **kwargs: Any) -> Any:
        self.attributed.append((kwargs["model"], self.active))
        return super().complete(task, payload, schema, **kwargs)


class RecordingLease:
    def __init__(self, events: list[tuple[str, Money]], estimate: Money) -> None:
        self.lease_id = "panel-lease"
        self.reserved = estimate
        self.events = events

    def commit(self, actual: Money) -> None:
        self.events.append(("commit", actual))

    def release(self) -> None:
        self.events.append(("release", Money(0)))


class RecordingBudget:
    def __init__(self) -> None:
        self.events: list[tuple[str, Money]] = []

    def reserve(self, estimate: Money) -> RecordingLease:
        self.events.append(("reserve", estimate))
        return RecordingLease(self.events, estimate)


def _run(
    *,
    llm: ScriptedPanelLLM | None = None,
    parent: Any = None,
    score: ScoreRow | None = None,
    flags: ResearchFlags | None = None,
    store: InMemoryStore | None = None,
    budget: RecordingBudget | None = None,
    footprint_verdict: FootprintVerdict | None = None,
) -> tuple[Any, InMemoryStore, ScriptedPanelLLM, RecordingBudget]:
    store = store or InMemoryStore()
    store.create_household(HH, "Panel Household")
    llm = llm or ScriptedPanelLLM()
    budget = budget or RecordingBudget()
    ids = iter(RunId(f"run-panel-{index}") for index in range(1, 20))
    result = run_panel(
        GOLDEN_RESEARCH_SEED,
        HH,
        parent_run=parent or _parent(),
        score=score or _score(Quadrant.promising_thin),
        store=store,
        llm=llm,
        gates=FakeGates(),
        config=_config(),
        budget=budget,
        flags=flags,
        footprint_verdict=footprint_verdict,
        clock=lambda: NOW,
        run_id_factory=lambda: next(ids),
    )
    return result, store, llm, budget


@pytest.mark.parametrize(
    ("identity", "flags"),
    [
        (IdentityStatus.AMBIGUOUS, ResearchFlags()),
        (IdentityStatus.CONFIRMED, ResearchFlags(research_blocked_ambiguous=True)),
    ],
)
def test_a_panel_never_fires_on_an_ambiguous_household(
    identity: IdentityStatus, flags: ResearchFlags
) -> None:
    llm = ScriptedPanelLLM()
    store = InMemoryStore()
    result, store, llm, budget = _run(
        llm=llm,
        store=store,
        parent=_parent(identity=identity),
        flags=flags,
    )

    assert result.fired is False
    assert llm.calls == []
    assert store.research_runs == {}
    assert budget.events == []


@pytest.mark.parametrize(
    ("quadrant", "verdict", "expected"),
    [
        (Quadrant.promising_thin, FootprintVerdict.thin, True),
        (Quadrant.promising_thin, FootprintVerdict.substantial, True),
        (Quadrant.strong, FootprintVerdict.thin, True),
        (Quadrant.strong, FootprintVerdict.none_found, True),
        (Quadrant.strong, FootprintVerdict.ambiguous, False),
        (Quadrant.strong, FootprintVerdict.substantial, False),
    ],
)
def test_a_panel_fires_on_high_e_low_c_and_on_thin_footprint_and_on_nothing_else(
    quadrant: Quadrant, verdict: FootprintVerdict, expected: bool
) -> None:
    assert (
        should_run_panel(
            score=_score(quadrant),
            footprint_verdict=verdict,
            identity_status=IdentityStatus.CONFIRMED,
            flags=ResearchFlags(),
        )
        is expected
    )


def test_the_r1_footprint_can_trigger_a_panel_whose_r2_parent_has_no_verdict() -> None:
    parent = _parent(footprint=FootprintVerdict.thin).model_copy(update={"footprint_verdict": None})
    store = InMemoryStore()
    store.create_household(HH, "Panel Household")
    store.persist(
        _parent(footprint=FootprintVerdict.none_found).model_copy(
            update={
                "run_id": RunId("run-panel-r1"),
                "call_site": CallSite.R1,
                "cache_key": "panel-r1",
            }
        )
    )

    result, _store, llm, _budget = _run(
        store=store,
        parent=parent,
        score=_score(Quadrant.strong),
    )

    assert result.fired is True
    assert len(llm.calls) == 3


def test_two_members_landing_the_same_claim_and_url_increments_corroborating_models_even_when_quarantined() -> (
    None
):
    payload = _payload()
    payload["claims"][0].update({"category": "life_stage", "slot": None})
    llm = ScriptedPanelLLM(
        members={MEMBER_A: payload, MEMBER_B: payload},
        synthesis=payload,
    )

    result, _store, _llm, _budget = _run(llm=llm)

    claim = result.synthesis_run.claims[0]
    assert claim.corroborating_models == 2
    assert claim.mapped_slot is None
    assert claim.quarantine_reason == "category_ambiguous_without_slot"


def test_panel_corroboration_reaches_the_mapped_fact_and_elevates_confidence() -> None:
    payload = _payload()
    payload["claims"][0]["confidence"] = "medium"

    result, store, _llm, _budget = _run(
        llm=ScriptedPanelLLM(members={MEMBER_A: payload, MEMBER_B: payload}, synthesis=payload)
    )

    claim = result.synthesis_run.claims[0]
    fact = store.facts_for(HH)[0]
    assert claim.corroborating_models == 2
    assert fact.corroborating_runs == 1
    assert fact.confidence == 0.9


def test_member_disagreement_writes_a_contradiction_not_a_vote() -> None:
    first = _payload()
    second = _payload()
    synthesis = _payload()
    first["claims"][0].update(
        {"slot": "capacity_band", "category": "capacity", "claim": "Capacity is above $20m."}
    )
    second["claims"][0].update(
        {
            "slot": "capacity_band",
            "category": "capacity",
            "state": "CONTRADICTED",
            "claim": "Capacity is below $5m.",
        }
    )
    synthesis["claims"] = [first["claims"][0], second["claims"][0]]

    result, store, _llm, _budget = _run(
        llm=ScriptedPanelLLM(members={MEMBER_A: first, MEMBER_B: second}, synthesis=synthesis)
    )

    assert any(
        "panel disagreement on capacity_band" in item
        for item in result.synthesis_run.contradictions
    )
    assert result.synthesis_run.claims == []
    assert store.snapshot(HH).slot("capacity_band").state is SlotState.UNKNOWN


def test_the_synthesis_call_carries_no_search_tools() -> None:
    _result, _store, llm, _budget = _run()

    synthesis = next(call for call in llm.calls if call[1].mode == "panel_synthesis")
    assert synthesis[0] is TaskKind.research_r2_panel
    assert synthesis[1].max_searches == 0
    assert "do not search" in synthesis[3].user.lower()


def test_a_refusing_member_is_recorded_and_the_panel_proceeds() -> None:
    refusing = LLMRefused(str(MEMBER_A), "policy refusal (fixture)")
    result, store, _llm, _budget = _run(
        llm=ScriptedPanelLLM(members={MEMBER_A: refusing, MEMBER_B: _payload()})
    )

    assert result.synthesis_run is not None
    assert len(result.member_runs) == 2
    refused = next(run for run in result.member_runs if run.outcome is RunOutcome.refused)
    assert refused.refusal_reason == "policy refusal (fixture)"
    assert refused.run_kind is RunKind.panel_member
    assert {run.parent_run_id for run in [*result.member_runs, result.synthesis_run]} == {
        RunId("run-panel-parent")
    }
    assert len(store.research_runs) == 3


def test_every_panel_call_is_attributed_to_the_run_it_produced() -> None:
    """Issue 103. A panel is the most expensive research a household can trigger, so each
    of its calls must name the run it bought — including a refusing member's, whose run id
    is now minted before the call rather than after the answer that never came."""
    refusing = LLMRefused(str(MEMBER_A), "policy refusal (fixture)")
    llm = AttributingPanelLLM(members={MEMBER_A: refusing, MEMBER_B: _payload()})
    result, _store, _llm, _budget = _run(llm=llm)

    assert result.synthesis_run is not None
    expected = {run.model: run.run_id for run in result.member_runs}
    expected[SYNTHESIS] = result.synthesis_run.run_id
    assert dict(llm.attributed) == expected
    assert llm.active is None, "the scope must close behind the panel"


def test_panel_spend_reserves_before_and_reconciles_after() -> None:
    result, _store, _llm, budget = _run()

    assert budget.events == [("reserve", Money("6.00")), ("commit", result.cost)]
    assert Money(0) < result.cost <= Money("6.00")


def test_a_cached_panel_does_not_spend_or_consume_another_slot() -> None:
    store = InMemoryStore()
    first, store, _llm, _budget = _run(store=store)
    second_llm = ScriptedPanelLLM()
    second_budget = RecordingBudget()

    second, _store, second_llm, second_budget = _run(
        store=store,
        llm=second_llm,
        budget=second_budget,
    )

    assert first.cached is False
    assert second.cached is True
    assert second_llm.calls == []
    assert second_budget.events == []
    assert store.dials["panel_week:2026-W31"].value == 1


def test_the_weekly_ceiling_stops_before_any_model_call() -> None:
    store = InMemoryStore()
    assert store.reserve_panel_slot("2026-W31", 2) is True
    assert store.reserve_panel_slot("2026-W31", 2) is True

    result, store, llm, budget = _run(store=store)

    assert result.fired is False
    assert result.reason == "weekly panel ceiling reached"
    assert llm.calls == []
    assert store.research_runs == {}
    assert budget.events == [("reserve", Money("6.00")), ("release", Money(0))]
    assert result.self_metered is True


def test_the_registered_panel_stage_drives_the_trigger_and_fanout() -> None:
    store = InMemoryStore()
    store.create_household(HH, "Panel Household")
    store.persist(_parent(footprint=FootprintVerdict.thin))
    store.record_score(_score(Quadrant.strong))
    llm = ScriptedPanelLLM()
    budget = RecordingBudget()
    result = stages.research_panel(
        StageContext(
            record=store.snapshot(HH),
            stage="research_panel",
            budget=budget,
            config=StageConfig(
                name="research_panel",
                settings={
                    "store": store,
                    "llm": llm,
                    "gates": FakeGates(),
                    "app_config": _config(),
                },
            ),
        )
    )

    assert result.status.value == "advanced"
    assert result.detail["fired"] is True
    assert result.self_metered is True
    assert len(llm.calls) == 3
    assert len(store.research_runs) == 4, "one parent + two members + synthesis"


def test_the_registered_panel_stage_stops_an_ambiguous_parent_before_budget() -> None:
    store = InMemoryStore()
    store.create_household(HH, "Panel Household")
    ambiguous = GOLDEN_RESEARCH_RUNS["ambiguous_common_name"].record.model_copy(
        update={
            "run_id": RunId("run-panel-parent-ambiguous"),
            "household_id": HH,
            "cache_key": "panel-parent-ambiguous",
            "footprint_verdict": FootprintVerdict.thin,
        }
    )
    store.persist(ambiguous)
    store.record_score(_score(Quadrant.promising_thin))
    llm = ScriptedPanelLLM()
    budget = RecordingBudget()
    result = stages.research_panel(
        StageContext(
            record=store.snapshot(HH),
            stage="research_panel",
            budget=budget,
            config=StageConfig(
                name="research_panel",
                settings={
                    "store": store,
                    "llm": llm,
                    "gates": FakeGates(),
                    "app_config": _config(),
                },
            ),
        )
    )

    assert result.detail["fired"] is False
    assert llm.calls == []
    assert budget.events == []
    assert list(store.research_runs) == [RunId("run-panel-parent-ambiguous")]


@pytest.mark.postgres
@pytest.mark.skipif(
    not os.environ.get("MIP_PG_DSN"),
    reason="two-process panel counter requires CI's Postgres leg",
)
def test_panel_weekly_counter_survives_process_boundary() -> None:
    dsn = os.environ["MIP_PG_DSN"]
    from mip_store import PostgresStore

    store = PostgresStore.connect(dsn, migrate=False)
    try:
        store._conn.execute("DELETE FROM dial WHERE dial = 'panel_week:2099-W01'")
    finally:
        store.close()

    root = Path(__file__).resolve().parents[3]
    code = """
from datetime import UTC, datetime
from mip_contracts.config import AppConfig, PanelConfig
from mip_research.panel import reserve_weekly_panel_slot
from mip_store import PostgresStore
import os
s = PostgresStore.connect(os.environ['MIP_PG_DSN'], migrate=False)
try:
    c = AppConfig(panel=PanelConfig(max_per_week=1))
    print(reserve_weekly_panel_slot(s, c, now=datetime(2098, 12, 29, tzinfo=UTC)))
finally:
    s.close()
"""
    env = {**os.environ, "MIP_PG_DSN": dsn, "PYTHONPATH": str(root)}
    first = subprocess.run(
        [sys.executable, "-c", code], env=env, text=True, capture_output=True, check=True
    )
    second = subprocess.run(
        [sys.executable, "-c", code], env=env, text=True, capture_output=True, check=True
    )

    assert first.stdout.strip() == "True"
    assert second.stdout.strip() == "False", "the second OS process saw the first's counter"


def _run_process_panel_probe() -> dict[str, Any]:
    """One invocation of the full panel from a fresh interpreter and DB connection."""
    from mip_store import PostgresStore

    dsn = os.environ["MIP_PG_DSN"]
    probe = os.environ["MIP_PANEL_PROBE_ID"]
    household = HouseholdId(f"hh-panel-process-{probe}")
    parent_id = RunId(f"run-panel-process-parent-{probe}")
    store = PostgresStore.connect(dsn, migrate=False)
    try:
        parent = store.get_run(parent_id)
        assert parent is not None, "the parent process must seed the panel lineage"
        llm = ScriptedPanelLLM()
        budget = RecordingBudget()
        ids = iter(RunId(f"run-panel-process-{probe}-{index}") for index in range(1, 10))
        result = run_panel(
            GOLDEN_RESEARCH_SEED,
            household,
            parent_run=parent,
            score=_score(Quadrant.promising_thin).model_copy(update={"household_id": household}),
            store=store,
            llm=llm,
            gates=FakeGates(),
            config=_config(),
            budget=budget,
            clock=lambda: NOW,
            run_id_factory=lambda: next(ids),
        )
        return {
            "fired": result.fired,
            "cached": result.cached,
            "calls": len(llm.calls),
            "cost": str(result.cost),
            "budget": [[event, str(amount)] for event, amount in budget.events],
        }
    finally:
        store.close()


@pytest.mark.postgres
@pytest.mark.skipif(
    not os.environ.get("MIP_PG_DSN"),
    reason="two-process panel cache audit requires CI's Postgres leg",
)
def test_panel_cache_and_budget_survive_two_independent_os_processes() -> None:
    """A warm panel cache crosses the exact boundary production crosses (V4/V5)."""
    from mip_store import PostgresStore

    dsn = os.environ["MIP_PG_DSN"]
    probe = uuid.uuid4().hex[:12]
    household = HouseholdId(f"hh-panel-process-{probe}")
    parent_id = RunId(f"run-panel-process-parent-{probe}")
    parent = _parent().model_copy(
        update={
            "run_id": parent_id,
            "household_id": household,
            "cache_key": f"panel-process-parent-{probe}",
            "claims": [],
            "claims_returned": 0,
            "claims_mapped": 0,
        }
    )

    store = PostgresStore.connect(dsn, migrate=False)
    try:
        store.create_household(household, "Two-process panel cache probe")
        store.persist(parent)
        store._conn.execute("DELETE FROM dial WHERE dial = 'panel_week:2026-W31'")
    finally:
        store.close()

    root = Path(__file__).resolve().parents[3]
    env = {
        **os.environ,
        "MIP_PG_DSN": dsn,
        "MIP_PANEL_PROBE_ID": probe,
        "PYTHONPATH": str(root),
    }
    command = [sys.executable, str(Path(__file__).resolve()), "--panel-process-probe"]
    try:
        first = subprocess.run(command, env=env, text=True, capture_output=True, check=True)
        second = subprocess.run(command, env=env, text=True, capture_output=True, check=True)
        first_result = json.loads(first.stdout)
        second_result = json.loads(second.stdout)

        assert first_result == {
            "fired": True,
            "cached": False,
            "calls": 3,
            "cost": "0.30",
            "budget": [["reserve", "6.00"], ["commit", "0.30"]],
        }
        assert second_result == {
            "fired": True,
            "cached": True,
            "calls": 0,
            "cost": "0",
            "budget": [],
        }
    finally:
        cleanup = PostgresStore.connect(dsn, migrate=False)
        try:
            with cleanup._conn.transaction():
                cleanup._conn.execute("DELETE FROM household WHERE household_id = %s", (household,))
                cleanup._conn.execute(
                    "DELETE FROM research_run WHERE household_id = %s", (household,)
                )
                cleanup._conn.execute("DELETE FROM dial WHERE dial = 'panel_week:2026-W31'")
        finally:
            cleanup.close()


if __name__ == "__main__" and sys.argv[1:] == ["--panel-process-probe"]:
    print(json.dumps(_run_process_panel_probe(), sort_keys=True))
