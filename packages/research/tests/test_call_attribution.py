"""Issue 103: a provider call records the research run it was spent on.

`call_log` already recorded what a call cost. Its only correlation column was
``evaluation_run_id`` — the workbench spine — so a call made by a normal ``mip run``
recorded a price and nothing about what it bought. These tests pin the correlation at the
seam that actually matters: the real :class:`MipLLMService`, not a fake, because the stamp
is applied inside its call-log record path.
"""

from __future__ import annotations

import json
import os
import uuid
from typing import Any

import pytest
from research_doubles import seeded_store

from mip_contracts.config import ResearchBounds
from mip_contracts.enums import TaskKind
from mip_contracts.errors import LLMRefused
from mip_contracts.ids import HouseholdId, Money, RunId
from mip_contracts.llm import CallLogEntry
from mip_contracts.research import ResearchSeed
from mip_contracts.testing.golden import GOLDEN_RESEARCH_RUNS, HH_JORDAN
from mip_gates import ReviewGates
from mip_llm import MipLLMService
from mip_llm.providers import ProviderRequest, ProviderResponse
from mip_llm.settings import LLMConfig, ModelPricing
from mip_research import DeepResearchConnector, mvp_research_config

SEED = ResearchSeed(
    name="Jordan Vale",
    spouse_name=None,
    municipality="Alderbrook, NY",
    age_band="40s",
    occupation_hint=None,
)


class RecordingSink:
    """The durable call-log sink, minus the database. ``llm`` binds to it by name."""

    def __init__(self) -> None:
        self.entries: list[CallLogEntry] = []

    def record_call(self, entry: CallLogEntry) -> None:
        self.entries.append(entry)


class AnsweringAdapter:
    def __init__(self, name: str, payload: str) -> None:
        self.name = name
        self.payload = payload
        self.calls = 0

    def complete(self, request: ProviderRequest) -> ProviderResponse:
        self.calls += 1
        return ProviderResponse(
            text=self.payload,
            tokens_in=100,
            tokens_out=50,
            reported_model=request.model,
            reported_provider=self.name,
        )


class RefusingAdapter:
    def __init__(self, name: str) -> None:
        self.name = name
        self.calls = 0

    def complete(self, request: ProviderRequest) -> ProviderResponse:
        self.calls += 1
        raise LLMRefused(self.name, "policy")


def _service(config: Any, adapters: dict[str, Any], sink: RecordingSink) -> MipLLMService:
    pricing = {model: ModelPricing() for entry in config.routing.entries for model in entry.chain}
    return MipLLMService(
        LLMConfig(routing=config.routing, pricing=pricing),
        adapters=adapters,
        call_log=sink,
    )


def _payload(key: str = "confirmed_substantial") -> str:
    payload = dict(GOLDEN_RESEARCH_RUNS[key].payload)
    payload["narrative"] = ""
    return json.dumps(payload)


def _connector(store: Any, llm: MipLLMService, config: Any) -> DeepResearchConnector:
    return DeepResearchConnector(household=HH_JORDAN, llm=llm, runs=store, config=config)


def test_a_deep_pass_stamps_its_run_id_on_every_call_it_makes() -> None:
    store = seeded_store()
    config = mvp_research_config()
    sink = RecordingSink()
    llm = _service(config, {"anthropic": AnsweringAdapter("anthropic", _payload())}, sink)
    connector = _connector(store, llm, config)

    run = connector.research(SEED, "2026-H2")

    assert connector.last_calls_attributed is True
    assert [entry.research_run_id for entry in sink.entries] == [run.run_id]


def test_the_attempts_a_refusal_burned_are_billed_to_the_same_run() -> None:
    """The point of stamping before dispatch. A refused tier costs money, lands a call-log
    row, and is exactly the row that would otherwise be unattributable."""
    store = seeded_store()
    config = mvp_research_config()
    sink = RecordingSink()
    llm = _service(
        config,
        {"anthropic": RefusingAdapter("anthropic"), "x-ai": AnsweringAdapter("x-ai", _payload())},
        sink,
    )
    connector = _connector(store, llm, config)

    run = connector.research(SEED, "2026-H2")

    assert [entry.outcome for entry in sink.entries] == ["refused", "completed"]
    assert {entry.research_run_id for entry in sink.entries} == {run.run_id}


def test_a_chain_that_never_answers_still_attributes_what_it_spent() -> None:
    store = seeded_store()
    config = mvp_research_config()
    sink = RecordingSink()
    llm = _service(
        config,
        {"anthropic": RefusingAdapter("anthropic"), "x-ai": RefusingAdapter("x-ai")},
        sink,
    )
    connector = _connector(store, llm, config)

    run = connector.research(SEED, "2026-H2")

    assert len(sink.entries) == 2
    assert {entry.research_run_id for entry in sink.entries} == {run.run_id}


def test_the_reviewer_call_is_billed_to_the_run_it_grades() -> None:
    """The adversarial half of a research pass is spend on that run, and the gate is the
    only place that holds both halves of the join."""
    config = mvp_research_config()
    sink = RecordingSink()
    reviewer_payload = json.dumps(
        {
            "findings": [],
            "grounding_ok": True,
            "identity_discipline_ok": True,
            "tone_ok": True,
            "unknowns_complete": True,
            "notes": "",
        }
    )
    llm = _service(config, {"x-ai": AnsweringAdapter("x-ai", reviewer_payload)}, sink)
    gates = ReviewGates(
        llm,
        reviewer_model=config.routing.chain_for(TaskKind.research_review)[0],
        config=config,
    )
    run = GOLDEN_RESEARCH_RUNS["confirmed_substantial"].record

    gates.review_research(run, list(run.claims))

    assert sink.entries, "the reviewer was not called; this test asserts nothing otherwise"
    assert [entry.task for entry in sink.entries] == [TaskKind.research_review]
    assert [entry.research_run_id for entry in sink.entries] == [run.run_id]


def test_the_r3_entity_pass_attributes_its_calls_too() -> None:
    """R3 persists a deed-bound run carrying no person. Its spend is still spend, and the
    join stays honest precisely because the run it points at has no household."""
    from mip_contracts.ids import DeedId
    from mip_research.hypotheses import EntityHypothesisRunner

    store = seeded_store()
    config = mvp_research_config()
    sink = RecordingSink()
    payload = json.dumps(
        {
            "hypotheses": [
                {
                    "entity_name": "Hemlock Ridge Holdings LLC",
                    "hypothesized_link": "Ridge family",
                    "rationale": "Test this naming link in deterministic records.",
                }
            ]
        }
    )
    llm = _service(config, {"google": AnsweringAdapter("google", payload)}, sink)

    EntityHypothesisRunner(llm=llm, runs=store, config=config).hypothesize(
        "Hemlock Ridge Holdings LLC", DeedId("deed-hemlock")
    )

    (run,) = store.research_runs.values()
    assert run.household_id is None, "R3 carries a deed, not a person"
    assert [entry.research_run_id for entry in sink.entries] == [run.run_id]


def test_calls_outside_a_research_scope_stay_unattributed() -> None:
    """The stamp is scoped, not sticky. A service that has finished a pass must not bill
    the next caller's calls to the pass that just ended."""
    config = mvp_research_config()
    sink = RecordingSink()
    llm = _service(config, {"anthropic": AnsweringAdapter("anthropic", _payload())}, sink)

    with llm.attributed_to_research_run(RunId("run-outer")):
        with llm.attributed_to_research_run(RunId("run-inner")):
            pass
        assert llm._research_run_id == "run-outer", "a nested scope must restore, not clear"

    connector = _connector(seeded_store(), llm, config)
    run = connector.research(SEED, "2026-H2")
    assert sink.entries[-1].research_run_id == run.run_id
    assert llm._research_run_id is None


def test_a_service_without_the_scope_still_researches_and_still_logs() -> None:
    """The seam is optional by construction. A connector handed an ``LLMService`` that
    predates it loses the correlation, not the run."""
    from mip_contracts.testing import FakeLLMService

    store = seeded_store()
    config = mvp_research_config()
    connector = _connector(store, FakeLLMService(), config)  # type: ignore[arg-type]

    run = connector.research(SEED, "2026-H2")

    assert connector.last_calls_attributed is False
    assert store.lookup(run.cache_key) is not None


@pytest.mark.postgres
@pytest.mark.skipif(
    not os.environ.get("MIP_PG_DSN"),
    reason="the durable attribution join requires CI's Postgres leg",
)
def test_a_live_path_research_call_lands_a_row_joinable_to_its_run() -> None:
    """The acceptance criterion, end to end and against the real store: a provider call
    made by an ordinary research pass can be joined to its owning run — and through the run
    to its household, which telemetry itself never carries."""
    from mip_llm import sink_for_store
    from mip_store import PostgresStore

    dsn = os.environ["MIP_PG_DSN"]
    household = HouseholdId(f"hh-attribution-{uuid.uuid4().hex[:12]}")
    config = mvp_research_config(research=ResearchBounds(r2_max_searches=5, r2_max_tokens=60_000))
    store = PostgresStore.connect(dsn, migrate=False)
    try:
        store.create_household(household, "Issue 103 attribution probe")
        pricing = {
            model: ModelPricing(input_per_mtok=Money("1.00"))
            for entry in config.routing.entries
            for model in entry.chain
        }
        llm = MipLLMService(
            LLMConfig(routing=config.routing, pricing=pricing),
            adapters={"anthropic": AnsweringAdapter("anthropic", _payload())},
            call_log=sink_for_store(store),
        )
        connector = DeepResearchConnector(household=household, llm=llm, runs=store, config=config)

        run = connector.research(SEED, f"attribution-{uuid.uuid4().hex[:8]}")

        joined = store._fetchall(
            """
            SELECT c.task, c.cost, r.household_id
              FROM call_log c
              JOIN research_run r ON r.run_id = c.research_run_id
             WHERE c.research_run_id = %s
            """,
            (run.run_id,),
        )
        assert [row["household_id"] for row in joined] == [household]
        assert [row["task"] for row in joined] == ["research_r2"]
        assert sum(row["cost"] for row in joined) == run.cost, (
            "the run's reported cost must be the sum of the calls now attributed to it"
        )
    finally:
        with store._conn.transaction():
            store._conn.execute(
                "DELETE FROM call_log WHERE research_run_id IN "
                "(SELECT run_id FROM research_run WHERE household_id = %s)",
                (household,),
            )
            store._conn.execute("DELETE FROM research_run WHERE household_id = %s", (household,))
            store._conn.execute("DELETE FROM household WHERE household_id = %s", (household,))
        store.close()
