"""Issue 186: the render-side provider calls record what they were spent on.

#103 correlated the research producers and the research reviewer. The two render-side task
kinds stayed uncorrelated, and their ``NULL`` rows were indistinguishable at a glance from
telemetry written before that cutover. The two halves get different parents, for a reason
these tests pin rather than restate:

* ``render_review`` gets its ``render_id``. ``assembler.review_dossier`` has already
  committed the render row and moved it to ``review_pending`` when the gate calls the
  reviewer, so the parent is durable before the money is spent.
* ``dossier_prose`` gets the ``research_run_id`` of the run it summarises. That call runs
  *before* ``store.create_draft``, so there is no render to point at.

They exercise the real :class:`MipLLMService`, not a fake, because the stamp is applied
inside its call-log record path — a fake would assert the test's own bookkeeping.
"""

from __future__ import annotations

import json
from typing import Any

from mip_assembler import assemble_dossier, review_dossier
from mip_contracts.config import AppConfig, RoutingEntry, RoutingTable
from mip_contracts.enums import IdentityStatus, TaskKind
from mip_contracts.ids import HouseholdId, ModelRef
from mip_contracts.llm import CallLogEntry
from mip_contracts.render import RenderDoc
from mip_contracts.testing.golden import HH_JORDAN, HH_PRIVATE
from mip_contracts.testing.memory_store import InMemoryStore
from mip_gates import RenderContext, ReviewGates
from mip_llm import MipLLMService
from mip_llm.providers import ProviderRequest, ProviderResponse
from mip_llm.settings import LLMConfig, ModelPricing
from mip_research.routing import mvp_routing_table

PROSE_MODEL = ModelRef("anthropic/claude-sonnet-4")
REVIEWER_MODEL = ModelRef("x-ai/grok-4.3")

#: Prose on implies the render gate on (MVP §6); contracts refuses any other pairing. The
#: research entries come along because ``LLMConfig`` refuses to start without the MVP
#: surface — this test is about the render half of a fully configured service.
RENDER_ON = AppConfig(
    dossier_prose_enabled=True,
    adversarial_render_review_enabled=True,
    routing=RoutingTable(
        entries=[
            *mvp_routing_table().entries,
            RoutingEntry(task=TaskKind.dossier_prose, chain=[PROSE_MODEL]),
            RoutingEntry(task=TaskKind.render_review, chain=[REVIEWER_MODEL]),
        ]
    ),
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


class UngroundedAdapter:
    """A producer whose sentence cites a slot the household has not resolved.

    The assembler rejects it as :class:`ProseUngrounded` and retries — a second provider
    call, and the reason both attempts have to be inside the attribution scope.
    """

    def __init__(self, name: str) -> None:
        self.name = name
        self.calls = 0

    def complete(self, request: ProviderRequest) -> ProviderResponse:
        self.calls += 1
        return ProviderResponse(
            text=json.dumps(
                {
                    "sentences": [
                        {"text": "An unresolved slot is asserted.", "slot_names": ["no_such_slot"]}
                    ]
                }
            ),
            tokens_in=10,
            tokens_out=5,
            reported_model=request.model,
            reported_provider=self.name,
        )


def _service(adapters: dict[str, Any], sink: RecordingSink) -> MipLLMService:
    pricing = {
        model: ModelPricing() for entry in RENDER_ON.routing.entries for model in entry.chain
    }
    return MipLLMService(
        LLMConfig(routing=RENDER_ON.routing, pricing=pricing),
        adapters=adapters,
        call_log=sink,
    )


class _ContextualGate:
    """What the composition root does, in miniature.

    ``assembler``'s ``RenderGate`` protocol is ``review_render(doc)`` — it does not know
    what the gate needs to judge a document — so the caller closes over the
    :class:`RenderContext` built from its own store reads and forwards. Without it the code
    assertions fail closed and the reviewer is never reached, which would make these tests
    assert nothing.
    """

    def __init__(self, gates: ReviewGates, context: RenderContext) -> None:
        self.gates = gates
        self.context = context

    def review_render(self, doc: RenderDoc) -> Any:
        return self.gates.review_render(doc, context=self.context)

    def persist_render_verdict(self, store: Any, render_id: Any, verdict: Any) -> Any:
        return self.gates.persist_render_verdict(store, render_id, verdict)


def _reviewing_gate(store: InMemoryStore, household: HouseholdId, llm: Any) -> _ContextualGate:
    snapshot = store.snapshot(household)
    return _ContextualGate(
        ReviewGates(llm, reviewer_model=REVIEWER_MODEL, config=RENDER_ON),
        RenderContext(
            slots=snapshot.slots,
            facts=snapshot.facts,
            identity_status=IdentityStatus.CONFIRMED,
        ),
    )


def _prose_payload(store: InMemoryStore, household: HouseholdId) -> str:
    from mip_contracts.enums import SlotState

    snapshot = store.snapshot(household)
    slot = next(
        s.slot_name for s in snapshot.slots if s.applicable and s.state is not SlotState.UNKNOWN
    )
    return json.dumps(
        {"sentences": [{"text": "A capacity indicator is on file.", "slot_names": [slot]}]}
    )


def _reviewer_payload() -> str:
    return json.dumps(
        {
            "passed": True,
            "grounding_ok": True,
            "identity_discipline_ok": True,
            "tone_ok": True,
            "unknowns_complete": True,
            "reasons": [],
            "notes": "",
        }
    )


# -- dossier_prose -> the research run it summarises -------------------------------------


def test_prose_is_billed_to_the_research_run_it_summarises(confirmed_store: Any) -> None:
    store = confirmed_store
    sink = RecordingSink()
    llm = _service(
        {"anthropic": AnsweringAdapter("anthropic", _prose_payload(store, HH_JORDAN))}, sink
    )
    runs = list(store.research_runs.values())

    doc = assemble_dossier(HH_JORDAN, store=store, llm=llm, config=RENDER_ON, runs=runs)

    assert any(section.name == "short_version" for section in doc.sections)
    assert [entry.task for entry in sink.entries] == [TaskKind.dossier_prose]
    assert [entry.research_run_id for entry in sink.entries] == [runs[-1].run_id]
    assert sink.entries[0].render_id is None, (
        "prose runs before the draft exists; a render id here would reference nothing"
    )


def test_both_prose_attempts_are_billed_to_the_same_run(confirmed_store: Any) -> None:
    """The retry is a second provider call at full price. Dropping its row would understate
    the run, so the scope covers the attempt that failed as well as the one that did not."""
    store = confirmed_store
    sink = RecordingSink()
    adapter = UngroundedAdapter("anthropic")
    llm = _service({"anthropic": adapter}, sink)
    runs = list(store.research_runs.values())

    doc = assemble_dossier(HH_JORDAN, store=store, llm=llm, config=RENDER_ON, runs=runs)

    assert adapter.calls == 2, "the ungrounded sentence must have been rejected and retried"
    assert not any(section.name == "short_version" for section in doc.sections)
    assert [entry.research_run_id for entry in sink.entries] == [runs[-1].run_id] * 2


def test_a_rejected_run_still_owns_the_prose_call_it_shaped(not_found_store: Any) -> None:
    """Sub-decision (a). A NOT_FOUND run's narrative never reaches the prompt, but the run
    is still the one in view — it suppressed its own facts from the resolved slots — and the
    call was made and paid for either way. Attributing only usable runs would leave
    per-household prose cost present for some households and absent for others."""
    store = not_found_store
    sink = RecordingSink()
    llm = _service(
        {"anthropic": AnsweringAdapter("anthropic", json.dumps({"sentences": []}))}, sink
    )
    runs = list(store.research_runs.values())
    assert runs[-1].identity_status.value == "NOT_FOUND"

    assemble_dossier(HH_PRIVATE, store=store, llm=llm, config=RENDER_ON, runs=runs)

    assert [entry.research_run_id for entry in sink.entries] == [runs[-1].run_id]


def test_prose_on_a_household_with_no_research_run_stays_unattributed(
    operator_only_store: Any,
) -> None:
    """The documented remainder, not a gap. A household researched by nobody has no parent
    to name, and manufacturing one would be a guess wearing a join key."""
    store = operator_only_store
    sink = RecordingSink()
    llm = _service(
        {"anthropic": AnsweringAdapter("anthropic", _prose_payload(store, HH_JORDAN))}, sink
    )

    assemble_dossier(HH_JORDAN, store=store, llm=llm, config=RENDER_ON, runs=())

    assert [entry.task for entry in sink.entries] == [TaskKind.dossier_prose]
    assert sink.entries[0].research_run_id is None
    assert sink.entries[0].render_id is None


# -- render_review -> the render it grades ------------------------------------------------


def test_the_render_reviewer_is_billed_to_the_render_it_grades(confirmed_store: Any) -> None:
    """The whole point of the render half: the parent is durable before the call, so the
    id carried here is one a foreign key will accept."""
    store = confirmed_store
    sink = RecordingSink()
    llm = _service(
        {
            "anthropic": AnsweringAdapter("anthropic", _prose_payload(store, HH_JORDAN)),
            "x-ai": AnsweringAdapter("x-ai", _reviewer_payload()),
        },
        sink,
    )
    doc = assemble_dossier(
        HH_JORDAN,
        store=store,
        llm=llm,
        config=RENDER_ON,
        runs=list(store.research_runs.values()),
    )

    review_dossier(doc, store=store, gates=_reviewing_gate(store, HH_JORDAN, llm))

    reviews = [entry for entry in sink.entries if entry.task is TaskKind.render_review]
    assert reviews, "the reviewer was not called; this test asserts nothing otherwise"
    assert [entry.render_id for entry in reviews] == [doc.render_id]
    assert [entry.research_run_id for entry in reviews] == [None], (
        "a render review grades a document, not a run — the two parents are not interchangeable"
    )


def test_the_render_scope_does_not_leak_into_later_calls(confirmed_store: Any) -> None:
    """The stamp is scoped, not sticky: a service that has finished reviewing one render
    must not bill the next household's prose to it."""
    store = confirmed_store
    sink = RecordingSink()
    llm = _service(
        {
            "anthropic": AnsweringAdapter("anthropic", _prose_payload(store, HH_JORDAN)),
            "x-ai": AnsweringAdapter("x-ai", _reviewer_payload()),
        },
        sink,
    )
    runs = list(store.research_runs.values())

    doc = assemble_dossier(HH_JORDAN, store=store, llm=llm, config=RENDER_ON, runs=runs)
    review_dossier(doc, store=store, gates=_reviewing_gate(store, HH_JORDAN, llm))
    assemble_dossier(HH_JORDAN, store=store, llm=llm, config=RENDER_ON, runs=runs)

    assert llm._render_id is None
    assert sink.entries[-1].task is TaskKind.dossier_prose
    assert sink.entries[-1].render_id is None
    assert sink.entries[-1].research_run_id == runs[-1].run_id


def test_a_document_reviewed_without_a_draft_row_stays_unattributed(confirmed_store: Any) -> None:
    """``gates`` is callable directly, and a doc with no ``render_id`` has no parent. The
    row stays NULL rather than carrying an id the foreign key would reject."""
    store = confirmed_store
    sink = RecordingSink()
    llm = _service(
        {
            "anthropic": AnsweringAdapter("anthropic", _prose_payload(store, HH_JORDAN)),
            "x-ai": AnsweringAdapter("x-ai", _reviewer_payload()),
        },
        sink,
    )
    doc = assemble_dossier(
        HH_JORDAN,
        store=store,
        llm=llm,
        config=RENDER_ON,
        runs=list(store.research_runs.values()),
    ).model_copy(update={"render_id": None})

    _reviewing_gate(store, HH_JORDAN, llm).review_render(doc)

    reviews = [entry for entry in sink.entries if entry.task is TaskKind.render_review]
    assert reviews, "the reviewer was not called; this test asserts nothing otherwise"
    assert [entry.render_id for entry in reviews] == [None]


def test_a_service_without_the_render_scope_still_reviews(confirmed_store: Any) -> None:
    """The seam is optional by construction, like #103's. A gate handed an ``LLMService``
    that predates it loses the correlation, not the verdict."""
    from mip_contracts.render_review import RenderReviewResponse
    from mip_contracts.testing.fakes import FakeLLMService

    store = confirmed_store
    llm = FakeLLMService()
    llm.register(TaskKind.render_review, lambda req: RenderReviewResponse(passed=True))
    doc = assemble_dossier(
        HH_JORDAN, store=store, config=RENDER_ON, runs=list(store.research_runs.values())
    )

    verdict = review_dossier(doc, store=store, gates=_reviewing_gate(store, HH_JORDAN, llm))
    assert verdict.passed is True, [reason.detail for reason in verdict.reasons]


def test_the_two_scopes_do_not_overwrite_each_other(confirmed_store: Any) -> None:
    """Nesting restores rather than clears, the same rule #103 pinned for the research
    scope. A render review that happened to run inside a research scope must not disown the
    run's remaining calls."""
    from mip_contracts.ids import RenderId, RunId

    sink = RecordingSink()
    llm = _service({}, sink)

    with llm.attributed_to_research_run(RunId("run-outer")):
        with llm.attributed_to_render(RenderId("render-inner")):
            assert llm._research_run_id == "run-outer"
            assert llm._render_id == "render-inner"
        assert llm._render_id is None
        assert llm._research_run_id == "run-outer"
    assert llm._research_run_id is None
